from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from random import uniform
from uuid import UUID, uuid4

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from infrapulse.config import Settings
from infrapulse.messaging.envelope import Envelope, Kind, WorkRef
from infrapulse.messaging.models import REFERENCE_COLUMNS, Outbox, PublicationBudget

MAX_AUTOMATED_ATTEMPTS = 5
log = structlog.get_logger(__name__)
# The callback locks the scoped authoritative row in the caller's transaction.
Eligibility = Callable[[Session, WorkRef], bool]


class Failure(StrEnum):
    UNROUTABLE = "unroutable"
    NACK = "nack"
    TIMEOUT = "timeout"
    BROKER_ERROR = "broker_error"
    CLAIM_EXPIRED = "claim_expired"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_ELAPSED = "deadline_elapsed"


@dataclass(frozen=True)
class Claim:
    envelope: Envelope
    token: UUID


def _db_now(session: Session) -> datetime:
    now = session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now


def _work(row: Outbox) -> WorkRef:
    return WorkRef(row.workspace_id, Kind(row.kind), row.reference_id)


def _envelope(row: Outbox) -> Envelope:
    return Envelope(row.id, _work(row), row.generation)


def _lock_budget(session: Session, work: WorkRef) -> PublicationBudget:
    budget = session.get(
        PublicationBudget,
        (work.workspace_id, work.kind.value, work.reference_id),
        with_for_update={"key_share": True},
        populate_existing=True,
    )
    assert budget is not None
    return budget


def _new_row(
    work: WorkRef, generation: int, available_at: datetime, deadline: datetime | None
) -> Outbox:
    return Outbox(
        id=uuid4(),
        workspace_id=work.workspace_id,
        kind=work.kind.value,
        **{REFERENCE_COLUMNS[work.kind]: work.reference_id},
        generation=generation,
        state="pending",
        available_at=available_at,
        deadline=deadline,
    )


def enqueue(session: Session, work: WorkRef, *, deadline: datetime | None = None) -> Envelope:
    """Stage generation zero in the business transaction. Async callers can use run_sync."""
    inserted = session.scalar(
        insert(PublicationBudget)
        .values(
            workspace_id=work.workspace_id, kind=work.kind.value, reference_id=work.reference_id
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "kind", "reference_id"])
        .returning(PublicationBudget.reference_id)
    )
    if inserted is None:
        existing = session.scalars(
            select(Outbox).where(
                Outbox.workspace_id == work.workspace_id,
                Outbox.kind == work.kind.value,
                Outbox.reference_id == work.reference_id,
                Outbox.generation == 0,
            )
        ).one()
        return _envelope(existing)
    now = _db_now(session)
    row = _new_row(work, 0, min(now, deadline) if deadline is not None else now, deadline)
    session.add(row)
    session.flush()
    return _envelope(row)


def _clear_claim(row: Outbox) -> None:
    row.claim_token = None
    row.claimed_at = None
    row.claim_until = None
    row.operator_retry = False


def _dispose(row: Outbox, state: str, now: datetime, failure: Failure | None = None) -> None:
    _clear_claim(row)
    row.state = state
    row.published_at = None
    row.disposition_at = now
    row.failure_code = failure


def _lock_source(session: Session, source: Envelope) -> Outbox | None:
    row = session.get(
        Outbox,
        source.outbox_id,
        with_for_update=True,
        populate_existing=True,
    )
    return row if row is not None and _envelope(row) == source else None


def _deadline_elapsed(row: Outbox, now: datetime) -> bool:
    return row.deadline is not None and row.deadline <= now


def _advance(
    session: Session, row: Outbox, now: datetime, available_at: datetime
) -> Envelope | None:
    budget = _lock_budget(session, _work(row))
    if row.generation != budget.generation or _deadline_elapsed(row, now):
        return None
    budget.generation += 1
    if row.state in {"pending", "claimed"}:
        # A delivered envelope can reach its consumer before the relay settles its confirm.
        _dispose(row, "superseded", now)
    if row.deadline is not None:
        available_at = min(available_at, row.deadline)
    successor = _new_row(_work(row), budget.generation, available_at, row.deadline)
    if budget.automated_attempts == MAX_AUTOMATED_ATTEMPTS:
        _dispose(successor, "quarantined", now, Failure.BUDGET_EXHAUSTED)
    session.add(successor)
    session.flush()
    return _envelope(successor)


def enqueue_business_retry(
    session: Session, source: Envelope, *, available_at: datetime
) -> Envelope | None:
    """Advance a delivered job in the same transaction as its eligible business retry decision."""
    row = _lock_source(session, source)
    if row is None:
        return None
    now = _db_now(session)
    return _advance(session, row, now, max(now, available_at))


def reconcile_missing(
    session: Session, source: Envelope, settings: Settings, *, eligible: Eligibility
) -> Envelope | None:
    """Recover an old confirmed wakeup for an authoritative, still eligible job."""
    if not eligible(session, source.work):
        return None
    row = _lock_source(session, source)
    if row is None or row.published_at is None:
        return None
    now = _db_now(session)
    if row.published_at + timedelta(seconds=settings.outbox_reconciliation_age_seconds) > now:
        return None
    return _advance(session, row, now, now)


def operator_replay(
    session: Session,
    source: Envelope,
    *,
    eligible: Eligibility,
    expected_attempt_count: int,
    from_dlq: bool = False,
) -> bool:
    """Grant one explicit publish after repair and a locked business eligibility check."""
    if not eligible(session, source.work):
        return False
    row = _lock_source(session, source)
    if row is None or row.attempt_count != expected_attempt_count:
        return False
    if row.state != "quarantined" and not (from_dlq and row.state == "published"):
        return False
    budget = _lock_budget(session, source.work)
    now = _db_now(session)
    if row.generation != budget.generation or _deadline_elapsed(row, now):
        return False
    row.state = "pending"
    row.available_at = now
    row.operator_retry = True
    row.operator_replayed_at = now
    row.disposition_at = None
    row.published_at = None
    return True


def _failed(row: Outbox, budget: PublicationBudget, now: datetime, failure: Failure) -> None:
    if _deadline_elapsed(row, now):
        _dispose(row, "expired", now, Failure.DEADLINE_ELAPSED)
    elif row.operator_retry or budget.automated_attempts == MAX_AUTOMATED_ATTEMPTS:
        _dispose(row, "quarantined", now, failure)
    else:
        delay = 2 ** (budget.automated_attempts - 1) * uniform(0.8, 1.2)
        available = now + timedelta(seconds=delay)
        _clear_claim(row)
        row.state = "pending"
        row.failure_code = failure
        row.available_at = min(available, row.deadline) if row.deadline is not None else available


class Relay:
    def __init__(
        self, sessions: sessionmaker[Session], settings: Settings, *, kinds: tuple[Kind, ...] = ()
    ) -> None:
        self.sessions = sessions
        self.kinds = kinds
        self.batch_size = settings.outbox_batch_size
        self.claim_ttl = timedelta(seconds=settings.outbox_claim_ttl_seconds)

    def _iter_claims(self) -> Iterator[Claim]:
        # A retry that becomes due during publication belongs to a later pass.
        with self.sessions() as session:
            due_before = _db_now(session)
        for _ in range(self.batch_size):
            with self.sessions.begin() as session:
                query = (
                    select(Outbox)
                    .where(Outbox.state == "pending", Outbox.available_at <= due_before)
                    .order_by(Outbox.available_at, Outbox.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                row = session.scalar(
                    query.where(Outbox.kind.in_(self.kinds)) if self.kinds else query
                )
                if row is None:
                    return
                budget = _lock_budget(session, _work(row))
                now = _db_now(session)
                if _deadline_elapsed(row, now):
                    _dispose(row, "expired", now, Failure.DEADLINE_ELAPSED)
                    continue
                if not row.operator_retry and budget.automated_attempts == MAX_AUTOMATED_ATTEMPTS:
                    _dispose(row, "quarantined", now, Failure.BUDGET_EXHAUSTED)
                    continue
                budget.total_attempts += 1
                if not row.operator_retry:
                    budget.automated_attempts += 1
                claim_until = now + self.claim_ttl
                row.state = "claimed"
                row.claimed_at = now
                row.claim_until = min(claim_until, row.deadline) if row.deadline else claim_until
                row.claim_token = uuid4()
                row.attempt_count += 1
                claim = Claim(_envelope(row), row.claim_token)
            # The caller publishes this claim before advancing to the next row.
            yield claim

    def _active(self, session: Session, claim: Claim, *, lock: bool = False) -> Outbox | None:
        row = (
            _lock_source(session, claim.envelope)
            if lock
            else session.get(Outbox, claim.envelope.outbox_id)
        )
        if (
            row is None
            or row.claim_token != claim.token
            or row.claim_until is None
            or row.claim_until <= _db_now(session)
        ):
            return None
        return row

    def finish(self, claim: Claim, failure: Failure | None) -> bool:
        with self.sessions.begin() as session:
            row = self._active(session, claim, lock=True)
            if row is None:
                return False
            now = _db_now(session)
            assert row.claim_until is not None
            if row.claim_until <= now:
                return False
            if failure is None:
                _clear_claim(row)
                row.state = "published"
                row.published_at = now
                row.failure_code = None
            else:
                _failed(row, _lock_budget(session, claim.envelope.work), now, failure)
            quarantined = row.state == "quarantined"
        if quarantined:
            log.warning("outbox_quarantined", outbox_id=str(claim.envelope.outbox_id), code=failure)
        return True

    def recover_expired(self) -> int:
        quarantined: list[UUID] = []
        with self.sessions.begin() as session:
            query = (
                select(Outbox)
                .where(Outbox.state == "claimed", Outbox.claim_until <= func.statement_timestamp())
                .order_by(Outbox.claim_until, Outbox.id)
                .limit(self.batch_size)
                .with_for_update(skip_locked=True)
            )
            rows = session.scalars(
                query.where(Outbox.kind.in_(self.kinds)) if self.kinds else query
            ).all()
            for row in rows:
                budget = _lock_budget(session, _work(row))
                _failed(row, budget, _db_now(session), Failure.CLAIM_EXPIRED)
                if row.state == "quarantined":
                    quarantined.append(row.id)
        for outbox_id in quarantined:
            log.warning("outbox_quarantined", outbox_id=str(outbox_id), code=Failure.CLAIM_EXPIRED)
        return len(rows)

    def run_batch(self, publish: Callable[[Envelope], Failure | None]) -> int:
        """Publish with no checked-out database connection, then settle each attempt."""
        settled = 0
        for claim in self._iter_claims():
            with self.sessions() as session:
                active = self._active(session, claim) is not None
            if active and self.finish(claim, publish(claim.envelope)):
                settled += 1
        return settled
