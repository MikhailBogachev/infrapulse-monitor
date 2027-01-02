from datetime import timedelta
from http import HTTPStatus
from math import ceil
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from infrapulse.api.dependencies import database_unavailable
from infrapulse.api.problems import ApplicationError
from infrapulse.config import Settings
from infrapulse.database import bounded_transaction
from infrapulse.execution.dispatch import MANUAL_DEADLINE, occupied, reserve, scoped_execution
from infrapulse.execution.models import database_now
from infrapulse.execution.reservations import CheckExecution
from infrapulse.execution.schemas import ExecutionView
from infrapulse.monitors.service import WriteLimit, find_monitor, permit_monitor_write
from infrapulse.workspaces.service import WorkspaceScope

MANUAL_INTERVAL = timedelta(seconds=30)


async def accept_manual(
    session: AsyncSession,
    scope: WorkspaceScope,
    monitor_id: UUID,
    rate: WriteLimit,
    settings: Settings,
    *,
    settlement_ready: bool,
) -> ExecutionView:
    workspace_id = await permit_monitor_write(session, scope, monitor_id, rate)
    async with bounded_transaction(session):
        monitor = await find_monitor(session, scope, monitor_id, lock_in_workspace=workspace_id)
        if monitor.state == "PAUSED":
            raise ApplicationError(HTTPStatus.CONFLICT, "monitor_paused", "Monitor is paused.")
        if await session.run_sync(occupied, monitor):
            raise ApplicationError(HTTPStatus.CONFLICT, "monitor_busy", "Monitor is busy.")
        now = await session.run_sync(database_now)
        if monitor.last_manual_accepted_at is not None:
            remaining = monitor.last_manual_accepted_at + MANUAL_INTERVAL - now
            if remaining > timedelta():
                raise ApplicationError(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    "rate_limited",
                    "Wait before requesting another manual check.",
                    headers={"Retry-After": str(ceil(remaining.total_seconds()))},
                )
        if not settlement_ready:
            raise database_unavailable("check_settlement_unavailable")

        monitor.last_manual_accepted_at = now
        row = await session.run_sync(
            reserve,
            monitor,
            now,
            now + MANUAL_DEADLINE,
            settings,
            requester_id=scope.owner_id,
        )
        return ExecutionView.model_validate(row)


async def progress(
    session: AsyncSession, scope: WorkspaceScope, monitor_id: UUID, execution_id: UUID
) -> ExecutionView:
    async with bounded_transaction(session):
        monitor = await find_monitor(session, scope, monitor_id)
        row = await session.scalar(
            scoped_execution(monitor).where(CheckExecution.id == execution_id)
        )
        if row is None:
            raise ApplicationError(
                HTTPStatus.NOT_FOUND, "execution_not_found", "Check execution not found."
            )
        return ExecutionView.model_validate(row)
