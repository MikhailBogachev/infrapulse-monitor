"""AD-014 guard for one synchronous, disposable check in its owning prefork child."""

import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from infrapulse.egress.transport import HTTPProbe, Observation
from infrapulse.execution.identity import PROOFS, Owner
from infrapulse.execution.locks import LockUnavailable, matches_start_lock, try_lock
from infrapulse.execution.models import ExecutionClaim
from infrapulse.monitors.models import Monitor

# The future check task must set these limits explicitly. Existing smoke limits are separate.
SOFT_LIMIT_SECONDS = 36
HARD_LIMIT_SECONDS = 42
LEASE_SECONDS = 45

Decision = Literal["settled", "stale", "busy", "leased", "unconfirmed"]
Settlement = Callable[[Session, UUID, Observation], None]


@dataclass(frozen=True)
class CheckIdentity:
    workspace_id: UUID
    monitor_id: UUID
    configuration_version: int
    schedule_epoch_id: UUID

    def eligible(self, monitor: Monitor | None) -> bool:
        return (
            monitor is not None
            and monitor.deleted_at is None
            and monitor.state != "PAUSED"
            and self.configuration_version == monitor.configuration_version
            and self.schedule_epoch_id == monitor.schedule_epoch_id
        )


@dataclass(frozen=True)
class Attempt:
    check: CheckIdentity
    execution_id: UUID
    owner: Owner
    execution_lock: str

    def owns(self, claim: ExecutionClaim | None) -> bool:
        return (
            claim is not None
            and claim.lease_until is not None
            and claim.execution_id == self.execution_id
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
    monitor = session.scalar(
        select(Monitor)
        .where(Monitor.workspace_id == check.workspace_id, Monitor.id == check.monitor_id)
        .with_for_update()
    )
    if monitor is None:
        return None, None
    claim = session.get(
        ExecutionClaim, (check.workspace_id, check.monitor_id), with_for_update=True
    )
    return monitor, claim


def database_now(session: Session) -> datetime:
    now = session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now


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

            attempt = Attempt(check, uuid4(), self.owner, execution.identity)
            try:
                claimed = self._claim(attempt)
                if isinstance(claimed, str):
                    if claimed == "unconfirmed":
                        structlog.get_logger().warning(
                            "execution_owner_unconfirmed", monitor_id=str(check.monitor_id)
                        )
                    return claimed
                prepared = probe.prepare(*claimed)
                if isinstance(prepared, Observation):
                    return self._finish(attempt, prepared, settle)

                try:
                    start = locks.enter_context(try_lock(self.root, check.monitor_id, "start"))
                except LockUnavailable:
                    self._finish(attempt, None, settle)
                    return "busy"
                if not self._mark(attempt, start.identity):
                    start.close()
                    self._finish(attempt, None, settle)
                    return "stale"
                observed = probe.send(prepared, request_written=start.close)
                # send() has closed the transport even when the initial write failed.
                start.close()
                return self._finish(attempt, observed, settle)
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
                if claim.lease_until > now:
                    return "leased"
                previous = Owner(claim.owner_generation, claim.owner_pid, claim.owner_birth)
                if (
                    claim.execution_lock != attempt.execution_lock
                    or not matches_start_lock(self.root, check.monitor_id, claim.start_lock)
                    or not previous.exited(self.owner, self.proofs)
                ):
                    return "unconfirmed"

            if not check.eligible(monitor):
                if claim is not None:
                    claim.lease_until = None
                return "stale"

            if claim is None:
                claim = ExecutionClaim(workspace_id=check.workspace_id, monitor_id=check.monitor_id)
                session.add(claim)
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
            claim.start_lock = start_lock
            claim.network_start_marked_at = now
            return True

    def _finish(
        self, attempt: Attempt, observed: Observation | None, settle: Settlement
    ) -> Decision:
        with self.sessions.begin() as session:
            monitor, claim = locked_rows(session, attempt.check)
            if claim is None or not attempt.owns(claim):
                return "stale"
            claim.lease_until = None
            if observed is None or not attempt.check.eligible(monitor):
                return "stale"
            settle(session, attempt.execution_id, observed)
            return "settled"
