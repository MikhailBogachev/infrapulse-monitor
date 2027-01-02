from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import Select, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from infrapulse.api.problems import ApplicationError
from infrapulse.auth.models import Workspace
from infrapulse.database import bounded_transaction
from infrapulse.egress.policy import DestinationPolicy
from infrapulse.execution.dispatch import scoped_execution
from infrapulse.execution.locks import lifecycle_lock
from infrapulse.execution.reservations import CheckExecution
from infrapulse.execution.schemas import ExecutionView
from infrapulse.monitors.models import Monitor, ScheduleEpoch
from infrapulse.monitors.schemas import (
    MonitorCreate,
    MonitorInput,
    MonitorPatch,
    MonitorState,
    MonitorSummary,
    MonitorView,
)
from infrapulse.workspaces.service import WorkspaceScope, workspace_missing

WriteLimit = Callable[[str], Awaitable[None]]


def scoped_monitors(scope: WorkspaceScope) -> Select[tuple[Monitor]]:
    return select(Monitor).where(Monitor.deleted_at.is_(None), scope.owns(Monitor.workspace_id))


def monitor_missing() -> ApplicationError:
    return ApplicationError(HTTPStatus.NOT_FOUND, "monitor_not_found", "Monitor not found.")


async def permit_monitor_write(
    session: AsyncSession, scope: WorkspaceScope, monitor_id: UUID, rate: WriteLimit
) -> UUID:
    query = scoped_monitors(scope).with_only_columns(Monitor.workspace_id)
    async with bounded_transaction(session):
        workspace_id = await session.scalar(query.where(Monitor.id == monitor_id))
        if workspace_id is None:
            raise monitor_missing()
    await rate(str(workspace_id))
    return workspace_id


async def find_monitor(
    session: AsyncSession,
    scope: WorkspaceScope,
    monitor_id: UUID,
    *,
    lock_in_workspace: UUID | None = None,
) -> Monitor:
    query = scoped_monitors(scope).where(Monitor.id == monitor_id)
    if lock_in_workspace is not None:
        query = query.where(Monitor.workspace_id == lock_in_workspace).with_for_update(of=Monitor)
    monitor = await session.scalar(query)
    if monitor is None:
        raise monitor_missing()
    return monitor


async def require_workspace(
    session: AsyncSession, scope: WorkspaceScope, workspace_id: UUID, *, lock: bool = False
) -> None:
    query = select(Workspace.id).where(
        Workspace.id == workspace_id, Workspace.owner_user_id == scope.owner_id
    )
    if lock:
        query = query.with_for_update(read=True, key_share=True)
    if await session.scalar(query) is None:
        raise workspace_missing()


async def list_owned(
    session: AsyncSession,
    scope: WorkspaceScope,
    workspace_id: UUID,
    *,
    state: MonitorState | None,
    as_of: datetime,
    after: UUID | None,
    limit: int,
) -> list[MonitorSummary]:
    query = (
        scoped_monitors(scope)
        .where(Monitor.workspace_id == workspace_id, Monitor.created_at <= as_of)
        .order_by(Monitor.id)
        .limit(limit + 1)
    )
    if state is not None:
        query = query.where(Monitor.state == state)
    if after is not None:
        query = query.where(Monitor.id > after)
    async with bounded_transaction(session):
        await require_workspace(session, scope, workspace_id)
        rows = (await session.scalars(query)).all()
        latest = (
            (
                await session.scalars(
                    select(CheckExecution)
                    .where(
                        CheckExecution.workspace_id == workspace_id,
                        CheckExecution.origin == "MANUAL",
                        CheckExecution.monitor_id.in_([row.id for row in rows]),
                    )
                    .distinct(CheckExecution.monitor_id)
                    .order_by(
                        CheckExecution.monitor_id,
                        CheckExecution.accepted_at.desc(),
                        CheckExecution.id.desc(),
                    )
                )
            ).all()
            if rows
            else []
        )
    by_monitor = {row.monitor_id: ExecutionView.model_validate(row) for row in latest}
    return [
        MonitorSummary.model_validate(row).model_copy(
            update={"latest_manual_execution": by_monitor.get(row.id)}
        )
        for row in rows
    ]


async def get_owned(session: AsyncSession, scope: WorkspaceScope, monitor_id: UUID) -> MonitorView:
    async with bounded_transaction(session):
        return await monitor_view(session, await find_monitor(session, scope, monitor_id))


async def monitor_view(session: AsyncSession, monitor: Monitor) -> MonitorView:
    view = MonitorView.model_validate(monitor)
    if monitor.last_manual_accepted_at is None:
        return view
    latest = await session.scalar(
        scoped_execution(monitor)
        .where(CheckExecution.origin == "MANUAL")
        .order_by(CheckExecution.accepted_at.desc(), CheckExecution.id.desc())
        .limit(1)
    )
    if latest is not None:
        view.latest_manual_execution = ExecutionView.model_validate(latest)
    return view


async def invalidate_queued(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    await session.execute(
        update(CheckExecution)
        .where(
            CheckExecution.workspace_id == monitor.workspace_id,
            CheckExecution.monitor_id == monitor.id,
            CheckExecution.status == "QUEUED",
        )
        .values(status="SKIPPED", ended_at=now, diagnostic_code="configuration_changed")
    )


async def transition_time(session: AsyncSession, previous: datetime | None = None) -> datetime:
    now = await session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    if previous is not None:
        return max(now, previous + timedelta(microseconds=1))
    return now


def initial_due(monitor: Monitor, now: datetime) -> datetime | None:
    if monitor.state == "PAUSED":
        return None
    # Spread the first due time across the configured interval using the monitor UUID.
    milliseconds = 1 + monitor.id.int % (monitor.interval_seconds * 1000)
    return now + timedelta(milliseconds=milliseconds)


async def write_epoch(
    session: AsyncSession, monitor: Monitor, now: datetime, *, initial: bool = False
) -> None:
    if not initial:
        previous_epoch = monitor.schedule_epoch_id
        monitor.schedule_epoch_id = uuid4()
        monitor.next_check_at = initial_due(monitor, now)
        await session.execute(
            update(ScheduleEpoch)
            .where(
                ScheduleEpoch.workspace_id == monitor.workspace_id,
                ScheduleEpoch.monitor_id == monitor.id,
                ScheduleEpoch.id == previous_epoch,
            )
            .values(ended_at=now)
        )
    await session.execute(
        insert(ScheduleEpoch).values(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            id=monitor.schedule_epoch_id,
            phase="PAUSED" if monitor.state == "PAUSED" else "ACTIVE",
            interval_seconds=monitor.interval_seconds,
            started_at=now,
            first_due_at=monitor.next_check_at,
        )
    )


async def create_owned(
    session: AsyncSession,
    scope: WorkspaceScope,
    data: MonitorCreate,
    rate: WriteLimit,
    policy: DestinationPolicy | None = None,
) -> MonitorView:
    configuration = validate_monitor_configuration(
        data.model_dump(exclude={"workspace_id"}), policy
    )
    async with bounded_transaction(session):
        await require_workspace(session, scope, data.workspace_id)
    await rate(str(data.workspace_id))
    async with bounded_transaction(session):
        await require_workspace(session, scope, data.workspace_id, lock=True)
        now = await transition_time(session)
        monitor = Monitor(
            **configuration,
            workspace_id=data.workspace_id,
            id=uuid4(),
            state="PENDING",
            configuration_version=1,
            failure_streak=0,
            recovery_streak=0,
            schedule_epoch_id=uuid4(),
            created_at=now,
            updated_at=now,
        )
        monitor.next_check_at = initial_due(monitor, now)
        session.add(monitor)
        await session.flush()
        await write_epoch(session, monitor, now, initial=True)
        result = MonitorView.model_validate(monitor)
    return result


class InvalidMonitorConfiguration(Exception):
    def __init__(self, error: ValidationError) -> None:
        super().__init__("Invalid monitor configuration")
        self.error = error


def validate_monitor_configuration(
    values: dict[str, Any], policy: DestinationPolicy | None
) -> dict[str, Any]:
    try:
        return MonitorInput.model_validate(values, context=policy).model_dump()
    except ValidationError as exc:
        raise InvalidMonitorConfiguration(exc) from None


async def edit_owned(
    session: AsyncSession,
    scope: WorkspaceScope,
    monitor_id: UUID,
    data: MonitorPatch,
    rate: WriteLimit,
    policy: DestinationPolicy | None = None,
    *,
    lock_root: Path,
) -> MonitorView:
    workspace_id = await permit_monitor_write(session, scope, monitor_id, rate)
    async with lifecycle_lock(lock_root, monitor_id), bounded_transaction(session):
        monitor = await find_monitor(session, scope, monitor_id, lock_in_workspace=workspace_id)
        if monitor.configuration_version != data["expected_configuration_version"]:
            raise ApplicationError(
                HTTPStatus.CONFLICT,
                "stale_configuration",
                "Reload the monitor and retry with its current configuration version.",
            )
        current = {name: getattr(monitor, name) for name in MonitorInput.model_fields}
        changes = {name: value for name, value in data.items() if name in current}
        accepted = validate_monitor_configuration(current | changes, policy)

        if accepted != current:
            now = await transition_time(session, monitor.updated_at)
            interval_changed = accepted["interval_seconds"] != monitor.interval_seconds
            if accepted["url"] != monitor.url and monitor.state != "PAUSED":
                monitor.state = "PENDING"
            for name, value in accepted.items():
                setattr(monitor, name, value)
            monitor.configuration_version += 1
            monitor.failure_streak = monitor.recovery_streak = 0
            monitor.updated_at = now
            if interval_changed:
                await write_epoch(session, monitor, now)
            await invalidate_queued(session, monitor, now)
        result = await monitor_view(session, monitor)
    return result


async def set_paused(
    session: AsyncSession,
    scope: WorkspaceScope,
    monitor_id: UUID,
    *,
    paused: bool,
    rate: WriteLimit,
    lock_root: Path,
) -> MonitorView:
    workspace_id = await permit_monitor_write(session, scope, monitor_id, rate)
    async with lifecycle_lock(lock_root, monitor_id), bounded_transaction(session):
        monitor = await find_monitor(session, scope, monitor_id, lock_in_workspace=workspace_id)
        if paused != (monitor.state == "PAUSED"):
            now = await transition_time(session, monitor.updated_at)
            monitor.state = "PAUSED" if paused else "PENDING"
            monitor.failure_streak = monitor.recovery_streak = 0
            monitor.updated_at = now
            await write_epoch(session, monitor, now)
            await invalidate_queued(session, monitor, now)
        result = await monitor_view(session, monitor)
    return result
