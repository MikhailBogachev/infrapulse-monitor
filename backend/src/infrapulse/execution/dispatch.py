from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Select, exists, func, or_, select, tuple_
from sqlalchemy.orm import Session, sessionmaker

from infrapulse.config import Settings
from infrapulse.execution.models import CheckIdentity, ExecutionClaim, database_now
from infrapulse.execution.reservations import ACTIVE, CheckExecution, ScheduleGap, Status
from infrapulse.messaging.envelope import Envelope, Kind, WorkRef
from infrapulse.messaging.models import Outbox, PublicationBudget
from infrapulse.messaging.outbox import enqueue, reconcile_missing
from infrapulse.monitors.models import Monitor

DISPATCH_BATCH = 32
RECOVERY_BATCH = 16
LEGACY_RECOVERY_BATCH = 4
MANUAL_DEADLINE = timedelta(minutes=2)


def scoped_execution(monitor: Monitor) -> Select[tuple[CheckExecution]]:
    return select(CheckExecution).where(
        CheckExecution.workspace_id == monitor.workspace_id,
        CheckExecution.monitor_id == monitor.id,
    )


def occupied(session: Session, monitor: Monitor) -> bool:
    pending = scoped_execution(monitor).where(CheckExecution.status.in_(ACTIVE))
    # Preserve the fence from a populated 0006 installation.
    legacy = select(ExecutionClaim).where(
        ExecutionClaim.workspace_id == monitor.workspace_id,
        ExecutionClaim.monitor_id == monitor.id,
        ExecutionClaim.reservation_id.is_(None),
        ExecutionClaim.lease_until.is_not(None),
    )
    return bool(session.scalar(select(or_(exists(pending), exists(legacy)))))


def reserve(
    session: Session,
    monitor: Monitor,
    now: datetime,
    deadline: datetime,
    settings: Settings,
    *,
    due_at: datetime | None = None,
    requester_id: UUID | None = None,
) -> CheckExecution:
    monitor.check_sequence += 1
    row = CheckExecution(
        id=uuid4(),
        workspace_id=monitor.workspace_id,
        monitor_id=monitor.id,
        schedule_epoch_id=monitor.schedule_epoch_id,
        configuration_version=monitor.configuration_version,
        sequence=monitor.check_sequence,
        status="QUEUED",
        claims=0,
        origin="MANUAL" if requester_id else "SCHEDULED",
        requester_id=requester_id,
        accepted_at=now,
        due_at=due_at,
        deadline=deadline,
        review_at=min(
            deadline, now + timedelta(seconds=settings.outbox_reconciliation_age_seconds)
        ),
    )
    session.add(row)
    session.flush()
    enqueue(session, reference(row), deadline=deadline)
    return row


def reference(row: CheckExecution) -> WorkRef:
    return WorkRef(row.workspace_id, Kind.CHECK, row.id)


def monitor_identity(row: CheckExecution) -> CheckIdentity:
    return CheckIdentity(
        row.workspace_id, row.monitor_id, row.configuration_version, row.schedule_epoch_id
    )


def end(row: CheckExecution, status: Status, code: str, now: datetime) -> None:
    row.status = status
    row.diagnostic_code = code
    row.ended_at = now
    row.recovery_at = None


def skip_reason(row: CheckExecution, monitor: Monitor, now: datetime) -> str | None:
    if not monitor_identity(row).eligible(monitor):
        return "configuration_changed"
    if row.deadline <= now:
        return "queue_deadline"
    return None


def expire_queued_scheduled(session: Session, monitor: Monitor, now: datetime) -> None:
    expired = session.scalar(
        scoped_execution(monitor)
        .where(
            CheckExecution.origin == "SCHEDULED",
            CheckExecution.status == "QUEUED",
            CheckExecution.deadline <= now,
        )
        .with_for_update()
    )
    if expired is not None:
        end(expired, "SKIPPED", "queue_deadline", now)
        # Release the unique active key before inserting the successor in this transaction.
        session.flush()


def dispatch_due(session: Session, settings: Settings) -> int:
    cutoff = database_now(session)
    monitors = session.scalars(
        select(Monitor)
        .where(
            Monitor.deleted_at.is_(None), Monitor.state != "PAUSED", Monitor.next_check_at <= cutoff
        )
        .order_by(Monitor.next_check_at, Monitor.id)
        .limit(DISPATCH_BATCH)
        .with_for_update(skip_locked=True)
    ).all()
    for monitor in monitors:
        cursor = monitor.next_check_at
        assert cursor is not None
        now = database_now(session)
        expire_queued_scheduled(session, monitor, now)
        interval = timedelta(seconds=monitor.interval_seconds)
        older = (now - cursor) // interval
        slot = cursor + older * interval
        monitor.next_check_at = slot + interval
        if older:
            record_gap(session, monitor, cursor, slot - interval, older, "missed")

        if occupied(session, monitor) or manual_covered_slot(session, monitor, slot):
            record_gap(session, monitor, slot, slot, 1, "busy")
        else:
            reserve(session, monitor, now, monitor.next_check_at, settings, due_at=slot)
    return len(monitors)


def manual_covered_slot(session: Session, monitor: Monitor, slot: datetime) -> bool:
    # Reservations cannot overlap. Only the latest one accepted by the slot can cover it.
    settled_at = session.scalar(
        scoped_execution(monitor)
        .with_only_columns(CheckExecution.ended_at)
        .where(CheckExecution.origin == "MANUAL", CheckExecution.accepted_at <= slot)
        .order_by(CheckExecution.accepted_at.desc(), CheckExecution.id.desc())
        .limit(1)
    )
    return settled_at is not None and settled_at >= slot


def record_gap(
    session: Session, monitor: Monitor, first: datetime, last: datetime, count: int, reason: str
) -> None:
    previous = session.scalar(
        select(ScheduleGap)
        .where(
            ScheduleGap.workspace_id == monitor.workspace_id,
            ScheduleGap.monitor_id == monitor.id,
            ScheduleGap.schedule_epoch_id == monitor.schedule_epoch_id,
        )
        .order_by(ScheduleGap.first_due_at.desc())
        .limit(1)
    )
    if (
        previous is not None
        and previous.reason == reason
        and previous.last_due_at + timedelta(seconds=monitor.interval_seconds) == first
    ):
        previous.last_due_at = last
        previous.slot_count += count
        return
    session.add(
        ScheduleGap(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            schedule_epoch_id=monitor.schedule_epoch_id,
            first_due_at=first,
            last_due_at=last,
            slot_count=count,
            reason=reason,
        )
    )


def lock_execution(session: Session, monitor: Monitor, execution_id: UUID) -> CheckExecution | None:
    return session.scalar(
        scoped_execution(monitor).where(CheckExecution.id == execution_id).with_for_update()
    )


def lock_monitor(
    session: Session, workspace_id: UUID, monitor_id: UUID, *, skip_locked: bool = False
) -> Monitor | None:
    return session.scalar(
        select(Monitor)
        .where(Monitor.workspace_id == workspace_id, Monitor.id == monitor_id)
        .with_for_update(skip_locked=skip_locked)
    )


def current_envelope(session: Session, work: WorkRef) -> Envelope | None:
    owner = session.get(PublicationBudget, (work.workspace_id, work.kind.value, work.reference_id))
    if owner is None:
        return None
    outbox_id = session.scalar(
        select(Outbox.id).where(
            Outbox.workspace_id == work.workspace_id,
            Outbox.execution_id == work.reference_id,
            Outbox.kind == work.kind.value,
            Outbox.generation == owner.generation,
        )
    )
    return Envelope(outbox_id, work, owner.generation) if outbox_id is not None else None


def review_queued(sessions: sessionmaker[Session], settings: Settings) -> int:
    # Select candidates without locking rows. All mutations take the monitor first.
    with sessions.begin() as session:
        candidates = session.execute(
            select(CheckExecution.workspace_id, CheckExecution.monitor_id, CheckExecution.id)
            .where(CheckExecution.status == "QUEUED", CheckExecution.review_at <= func.now())
            .order_by(CheckExecution.review_at, CheckExecution.id)
            .limit(RECOVERY_BATCH)
        ).all()
    for workspace_id, monitor_id, execution_id in candidates:
        with sessions.begin() as session:
            monitor = lock_monitor(session, workspace_id, monitor_id, skip_locked=True)
            if monitor is None:
                continue
            row = lock_execution(session, monitor, execution_id)
            now = database_now(session)
            if row is None or row.status != "QUEUED" or row.review_at > now:
                continue
            if reason := skip_reason(row, monitor, now):
                end(row, "SKIPPED", reason, now)
                continue
            if source := current_envelope(session, reference(row)):
                # Business eligibility was established under the two scoped row locks.
                reconcile_missing(session, source, settings, eligible=lambda *_: True)
            row.review_at = min(
                row.deadline, now + timedelta(seconds=settings.outbox_reconciliation_age_seconds)
            )
    return len(candidates)


class RecoveryScan:
    """Rotate through bounded pages so unconfirmed owners cannot monopolize a pass."""

    def __init__(self) -> None:
        self.after: tuple[datetime, UUID] | None = None
        self.legacy_after: tuple[datetime, UUID] | None = None

    def candidates(self, session: Session) -> list[tuple[CheckIdentity, UUID | None]]:
        legacy = self._legacy_candidates(session)
        limit = RECOVERY_BATCH - len(legacy)
        query = select(CheckExecution).where(
            CheckExecution.status == "RUNNING", CheckExecution.recovery_at <= func.now()
        )
        if self.after is not None:
            query = query.where(tuple_(CheckExecution.recovery_at, CheckExecution.id) > self.after)
        rows = session.scalars(
            query.order_by(CheckExecution.recovery_at, CheckExecution.id).limit(limit)
        ).all()
        self.after = None
        if len(rows) == limit:
            last = rows[-1]
            assert last.recovery_at is not None
            self.after = (last.recovery_at, last.id)
        return legacy + [(monitor_identity(row), row.id) for row in rows]

    def _legacy_candidates(self, session: Session) -> list[tuple[CheckIdentity, UUID | None]]:
        query = select(ExecutionClaim).where(
            ExecutionClaim.reservation_id.is_(None), ExecutionClaim.lease_until <= func.now()
        )
        if self.legacy_after is not None:
            query = query.where(
                tuple_(ExecutionClaim.lease_until, ExecutionClaim.monitor_id) > self.legacy_after
            )
        rows = session.scalars(
            query.order_by(ExecutionClaim.lease_until, ExecutionClaim.monitor_id).limit(
                LEGACY_RECOVERY_BATCH
            )
        ).all()
        self.legacy_after = None
        if len(rows) == LEGACY_RECOVERY_BATCH:
            last = rows[-1]
            assert last.lease_until is not None
            self.legacy_after = (last.lease_until, last.monitor_id)
        return [
            (
                CheckIdentity(
                    row.workspace_id,
                    row.monitor_id,
                    row.configuration_version,
                    row.schedule_epoch_id,
                ),
                None,
            )
            for row in rows
        ]
