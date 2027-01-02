"""AD-014 guard for one synchronous, disposable check in its owning prefork child."""

import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

import structlog
from sqlalchemy.orm import Session, sessionmaker

from infrapulse.egress.transport import HTTPProbe, Observation
from infrapulse.execution.dispatch import (
    current_envelope,
    end,
    lock_execution,
    lock_monitor,
    monitor_identity,
    reference,
    skip_reason,
)
from infrapulse.execution.identity import PROOFS, Owner
from infrapulse.execution.locks import LockUnavailable, matches_start_lock, try_lock
from infrapulse.execution.models import CheckIdentity as CheckIdentity
from infrapulse.execution.models import ExecutionClaim, database_now
from infrapulse.execution.reservations import CheckExecution
from infrapulse.execution.settlement import CheckSettlement, CompletedCheck
from infrapulse.messaging.envelope import Envelope
from infrapulse.messaging.outbox import enqueue_business_retry
from infrapulse.monitors.models import Monitor

SOFT_LIMIT_SECONDS = 36
HARD_LIMIT_SECONDS = 42
LEASE_SECONDS = 45

Decision = Literal["settled", "stale", "busy", "leased", "unconfirmed"]
Settlement = Callable[[Session, UUID, Observation], None]


@dataclass(frozen=True)
class Attempt:
    check: CheckIdentity
    execution_id: UUID
    owner: Owner
    execution_lock: str
    wakeup: Envelope | None = None

    @property
    def reservation_id(self) -> UUID | None:
        return self.wakeup.work.reference_id if self.wakeup else None

    def owns(self, claim: ExecutionClaim | None) -> bool:
        return (
            claim is not None
            and claim.lease_until is not None
            and claim.execution_id == self.execution_id
            and claim.reservation_id == self.reservation_id
            and claim.configuration_version == self.check.configuration_version
            and claim.schedule_epoch_id == self.check.schedule_epoch_id
            and claim.owner_generation == self.owner.generation
            and claim.owner_pid == self.owner.pid
            and claim.owner_birth == self.owner.birth
            and claim.execution_lock == self.execution_lock
        )


def locked_rows(
    session: Session, check: CheckIdentity
) -> tuple[Monitor | None, ExecutionClaim | None]:
    monitor = lock_monitor(session, check.workspace_id, check.monitor_id)
    if monitor is None:
        return None, None
    claim = session.get(
        ExecutionClaim, (check.workspace_id, check.monitor_id), with_for_update=True
    )
    return monitor, claim


class ExecutionGuard:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        root: Path,
        owner: Owner,
        *,
        proofs: Path = PROOFS,
    ) -> None:
        self.sessions = sessions
        self.root = root
        self.owner = owner
        self.proofs = proofs

    def run(self, check: CheckIdentity, probe: HTTPProbe, settle: Settlement) -> Decision:
        return self._run(check, probe, legacy_settlement=settle)

    def run_reserved(
        self, check: CheckIdentity, wakeup: Envelope, probe: HTTPProbe, settle: CheckSettlement
    ) -> Decision:
        if wakeup.work.workspace_id != check.workspace_id:
            return "stale"
        return self._run(check, probe, wakeup=wakeup, settlement=settle)

    def _run(
        self,
        check: CheckIdentity,
        probe: HTTPProbe,
        *,
        wakeup: Envelope | None = None,
        settlement: CheckSettlement | None = None,
        legacy_settlement: Settlement | None = None,
    ) -> Decision:
        try:
            if self.owner != Owner.current():
                return "unconfirmed"
        except (OSError, ValueError, IndexError):
            return "unconfirmed"
        with ExitStack() as locks:
            try:
                execution = locks.enter_context(try_lock(self.root, check.monitor_id, "execution"))
            except LockUnavailable:
                return "busy"

            attempt = Attempt(check, uuid4(), self.owner, execution.identity, wakeup)
            try:
                claimed = self._claim(attempt)
                if isinstance(claimed, str):
                    if claimed == "unconfirmed":
                        structlog.get_logger().warning(
                            "execution_owner_unconfirmed", monitor_id=str(check.monitor_id)
                        )
                    return claimed
                preparing = monotonic()
                prepared = probe.prepare(*claimed)
                preparation_seconds = monotonic() - preparing

                def finish(observed: Observation | None, *, start_busy: bool = False) -> Decision:
                    return self._finish(
                        attempt,
                        observed,
                        preparation_seconds,
                        settlement,
                        legacy_settlement,
                        start_busy=start_busy,
                    )

                if isinstance(prepared, Observation):
                    return finish(prepared)

                try:
                    start = locks.enter_context(try_lock(self.root, check.monitor_id, "start"))
                except LockUnavailable:
                    finish(None, start_busy=True)
                    return "busy"
                if not self._mark(attempt, start.identity):
                    start.close()
                    return finish(None)
                observed = probe.send(prepared, request_written=start.close)
                # send() has closed the transport even when the initial write failed.
                start.close()
                return finish(observed)
            except BaseException:
                # An uncertain DB commit or interrupted transport must leave exact
                # exit evidence. Retire the actual socket owner before unwinding locks.
                try:
                    structlog.get_logger().error(
                        "execution_child_retired", execution_id=str(attempt.execution_id)
                    )
                finally:
                    os._exit(1)

    def _claim(self, attempt: Attempt) -> tuple[str, str, int] | Decision:
        check = attempt.check
        with self.sessions.begin() as session:
            monitor, claim = locked_rows(session, check)
            if monitor is None:
                return "stale"
            now = database_now(session)
            if claim is not None and claim.lease_until is not None:
                if claim.reservation_id is not None or attempt.wakeup is not None:
                    # Only the guarded sweep can retire an active reservation.
                    return "leased"
                if failure := self._fence(claim, attempt.execution_lock, now):
                    return failure

            if attempt.wakeup is not None:
                row = self._reservation(session, monitor, attempt)
                if row is None or row.status != "QUEUED":
                    return "stale"
                if reason := skip_reason(row, monitor, now):
                    end(row, "SKIPPED", reason, now)
                    return "stale"
                row.status = "RUNNING"
                row.claims += 1
                row.started_at = now
                row.recovery_at = now + timedelta(seconds=LEASE_SECONDS)

            elif not check.eligible(monitor):
                if claim is not None:
                    claim.lease_until = None
                return "stale"

            if claim is None:
                claim = ExecutionClaim(workspace_id=check.workspace_id, monitor_id=check.monitor_id)
                session.add(claim)
            claim.reservation_id = attempt.reservation_id
            claim.execution_id = attempt.execution_id
            claim.configuration_version = check.configuration_version
            claim.schedule_epoch_id = check.schedule_epoch_id
            claim.owner_generation = self.owner.generation
            claim.owner_pid = self.owner.pid
            claim.owner_birth = self.owner.birth
            claim.execution_lock = attempt.execution_lock
            claim.start_lock = None
            claim.network_start_marked_at = None
            claim.lease_until = now + timedelta(seconds=LEASE_SECONDS)
            return monitor.url, monitor.method, monitor.timeout_seconds

    def _mark(self, attempt: Attempt, start_lock: str) -> bool:
        with self.sessions.begin() as session:
            monitor, claim = locked_rows(session, attempt.check)
            now = database_now(session)
            if (
                claim is None
                or not attempt.owns(claim)
                or not attempt.check.eligible(monitor)
                or claim.lease_until is None
                or claim.lease_until <= now
                or claim.network_start_marked_at is not None
            ):
                return False
            if attempt.wakeup is not None:
                assert monitor is not None
                row = self._reservation(session, monitor, attempt)
                if row is None or row.status != "RUNNING" or skip_reason(row, monitor, now):
                    return False
            claim.start_lock = start_lock
            claim.network_start_marked_at = now
            return True

    def _reservation(
        self, session: Session, monitor: Monitor, attempt: Attempt
    ) -> CheckExecution | None:
        assert attempt.reservation_id is not None
        row = lock_execution(session, monitor, attempt.reservation_id)
        if (
            row is None
            or monitor_identity(row) != attempt.check
            or current_envelope(session, reference(row)) != attempt.wakeup
        ):
            return None
        return row

    def _finish(
        self,
        attempt: Attempt,
        observed: Observation | None,
        preparation_seconds: float,
        settlement: CheckSettlement | None,
        legacy_settlement: Settlement | None,
        *,
        start_busy: bool,
    ) -> Decision:
        with self.sessions.begin() as session:
            monitor, claim = locked_rows(session, attempt.check)
            if claim is None or monitor is None or not attempt.owns(claim):
                return "stale"
            claim.lease_until = None
            if attempt.wakeup is None:
                if observed is None or not attempt.check.eligible(monitor):
                    return "stale"
                assert legacy_settlement is not None
                legacy_settlement(session, attempt.execution_id, observed)
                return "settled"

            row = self._reservation(session, monitor, attempt)
            if row is None or row.status != "RUNNING":
                raise RuntimeError("Execution reservation changed during attempt")
            now = database_now(session)
            if observed is None:
                if start_busy and not skip_reason(row, monitor, now):
                    self._retry(session, row, now, "start_lock_busy")
                else:
                    end(row, "SKIPPED", skip_reason(row, monitor, now) or "start_rejected", now)
                return "stale"
            if claim.network_start_marked_at is None:
                if reason := skip_reason(row, monitor, now):
                    end(row, "SKIPPED", reason, now)
                    return "stale"

            assert settlement is not None
            completed = observed.finished_at.astimezone(UTC)
            row.completed_at = completed
            end(row, "COMPLETED", observed.code, now)
            session.flush()
            settlement(
                session,
                CompletedCheck(
                    row.workspace_id,
                    row.monitor_id,
                    row.id,
                    attempt.execution_id,
                    row.configuration_version,
                    row.schedule_epoch_id,
                    row.sequence,
                    row.origin,
                    completed,
                    observed,
                    preparation_seconds,
                ),
            )
            return "settled"

    def _fence(self, claim: ExecutionClaim, lock: str, now: datetime) -> Decision | None:
        assert claim.lease_until is not None
        if claim.lease_until > now:
            return "leased"
        owner = Owner(claim.owner_generation, claim.owner_pid, claim.owner_birth)
        if (
            claim.execution_lock != lock
            or not matches_start_lock(self.root, claim.monitor_id, claim.start_lock)
            or not owner.exited(self.owner, self.proofs)
        ):
            return "unconfirmed"
        return None

    def _retry(self, session: Session, row: CheckExecution, now: datetime, code: str) -> None:
        source = current_envelope(session, reference(row))
        available_at = now + timedelta(seconds=1)
        if (
            row.claims < 2
            and available_at < row.deadline
            and source is not None
            and enqueue_business_retry(session, source, available_at=available_at) is not None
        ):
            row.status = "QUEUED"
            row.recovery_at = None
            row.started_at = None
            row.review_at = min(row.deadline, available_at)
        else:
            end(row, "INTERRUPTED", code, now)

    def recover(self, check: CheckIdentity, reservation_id: UUID | None) -> Decision:
        try:
            if self.owner != Owner.current():
                return "unconfirmed"
        except (OSError, ValueError, IndexError):
            return "unconfirmed"
        try:
            with try_lock(self.root, check.monitor_id, "execution") as lock:
                with self.sessions.begin() as session:
                    monitor, claim = locked_rows(session, check)
                    if (
                        monitor is None
                        or claim is None
                        or claim.lease_until is None
                        or claim.reservation_id != reservation_id
                    ):
                        return "stale"
                    now = database_now(session)
                    if failure := self._fence(claim, lock.identity, now):
                        if failure == "unconfirmed":
                            structlog.get_logger().warning(
                                "execution_owner_unconfirmed", monitor_id=str(check.monitor_id)
                            )
                        return failure
                    if reservation_id is not None:
                        row = lock_execution(session, monitor, reservation_id)
                        if row is None or row.status != "RUNNING":
                            raise RuntimeError("Active execution claim has no running reservation")
                        if claim.network_start_marked_at is not None:
                            end(row, "INTERRUPTED", "worker_interrupted", now)
                        elif reason := skip_reason(row, monitor, now):
                            end(row, "SKIPPED", reason, now)
                        else:
                            self._retry(session, row, now, "worker_interrupted")
                    claim.lease_until = None
                    return "settled"
        except LockUnavailable:
            return "busy"
