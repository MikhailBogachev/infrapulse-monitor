from sqlalchemy import select

from infrapulse.egress.transport import HTTPProbe
from infrapulse.execution.dispatch import monitor_identity
from infrapulse.execution.guard import Decision, ExecutionGuard
from infrapulse.execution.reservations import CheckExecution
from infrapulse.execution.settlement import CheckSettlement
from infrapulse.messaging.envelope import Envelope, Kind


def consume(
    guard: ExecutionGuard, probe: HTTPProbe, wakeup: Envelope, settle: CheckSettlement
) -> Decision:
    if wakeup.work.kind != Kind.CHECK:
        return "stale"
    # This lookup only selects the lock key. The guard reloads authoritative
    # state, including the publication generation, under the scoped row locks.
    with guard.sessions() as session:
        row = session.scalar(
            select(CheckExecution).where(
                CheckExecution.workspace_id == wakeup.work.workspace_id,
                CheckExecution.id == wakeup.work.reference_id,
            )
        )
        if row is None or row.status != "QUEUED":
            return "stale"
        check = monitor_identity(row)
    return guard.run_reserved(check, wakeup, probe, settle)
