"""Controlled IP-015 settlement, loaded only by the isolated guard fixture."""

import asyncio
import os
import signal
import time
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from execution_guard_fixture import (
    DATA,
    FILES,
    OWNER,
    ROOT,
    URL,
    WORKSPACE,
    Fixture,
    app,
    emit,
    evidence,
    lifecycle,
    policy,
    unlimited,
    wait,
)
from infrapulse import worker
from infrapulse.config import Settings
from infrapulse.database import make_async_sessions
from infrapulse.egress.dns import Resolver
from infrapulse.egress.transport import HTTPProbe
from infrapulse.execution.consumer import consume
from infrapulse.execution.dispatch import (
    current_envelope,
    dispatch_due,
    monitor_identity,
    reference,
    review_queued,
)
from infrapulse.execution.guard import HARD_LIMIT_SECONDS, SOFT_LIMIT_SECONDS, ExecutionGuard
from infrapulse.execution.identity import Owner
from infrapulse.execution.manual import accept_manual
from infrapulse.execution.models import ExecutionClaim
from infrapulse.execution.reservations import CheckExecution
from infrapulse.messaging.envelope import Envelope, Kind
from infrapulse.messaging.outbox import Relay
from infrapulse.messaging.publisher import RabbitPublisher, Route
from infrapulse.monitors.models import Monitor
from infrapulse.monitors.schemas import MonitorCreate
from infrapulse.monitors.service import create_owned
from infrapulse.workspaces.service import WorkspaceScope
from sqlalchemy import func, select, text, update

TASK = "ip015.fixture.check"
RECOVERY = "ip015.fixture.recover"


@app.task(name=TASK, bind=True, soft_time_limit=SOFT_LIMIT_SECONDS, time_limit=HARD_LIMIT_SECONDS)
def execute(task, wire):
    wakeup = Envelope.from_wire(wire)
    execution_id = wakeup.work.reference_id
    owner = Owner.current()
    label = f"{execution_id}.{wakeup.generation}"

    class Probe(HTTPProbe):
        def prepare(self, *args):
            assert worker.engine.pool.checkedout() == 0
            if (FILES / f"{label}.kill-prestart").exists():
                emit(f"{label}.prestart")
                os.kill(os.getpid(), signal.SIGKILL)
            return super().prepare(*args)

        def send(self, prepared, *, request_written=None):
            def written():
                request_written()
                emit(f"{label}.written")

            assert worker.engine.pool.checkedout() == 0
            return super().send(prepared, request_written=written)

    def settle(session, check):
        assert check.execution_id == execution_id and check.workspace_id == WORKSPACE
        assert check.attempt_id != execution_id and check.sequence == 1
        assert check.configuration_version == 1 and check.completed_at.utcoffset() == timedelta(0)
        assert check.preparation_seconds >= 0
        assert check.observation.dial_started_monotonic is not None
        assert check.observation.latency_seconds > 0 and check.observation.status_code == 204
        assert check.observation.outcome == "SUCCESS"
        session.execute(
            text("INSERT INTO ip015_fixture_effect VALUES (:id, :origin)"),
            {"id": execution_id, "origin": check.origin},
        )
        if (FILES / f"{label}.fail-settlement").exists():
            backend = session.scalar(text("SELECT pg_backend_pid()"))
            emit(f"{label}.settlement", backend)
            wait(f"{label}.fail-now")
            session.execute(text("SELECT 1"))

    result = consume(
        ExecutionGuard(worker.child_sessions(), ROOT, owner),
        Probe(policy(), Resolver("10.214.14.21"), ca_file=DATA / "cert.pem"),
        wakeup,
        settle,
    )
    emit(f"{label}.return", result)
    if task.request.delivery_info.get("redelivered"):
        emit(f"{label}.redelivered", result)
    if result == "settled" and (FILES / f"{label}.lose-ack").exists():
        os.kill(os.getpid(), signal.SIGKILL)


@app.task(name=RECOVERY)
def recover(identifier, iteration):
    sessions = worker.child_sessions()
    owner = Owner.current()
    with sessions() as session:
        row = session.get(CheckExecution, UUID(identifier))
        claim = session.get(ExecutionClaim, (row.workspace_id, row.monitor_id))
        previous = Owner(claim.owner_generation, claim.owner_pid, claim.owner_birth)
        check = monitor_identity(row)
    result = ExecutionGuard(sessions, ROOT, owner).recover(check, row.id)
    if result == "settled":
        assert previous.exited(owner, Path("/run/infrapulse-guard-exits"))
        emit(f"{identifier}.exited", f"{previous.pid}/{previous.birth}")
    emit(f"{identifier}.recovery-{iteration}", result)


async def create_monitor(name, *, manual=False):
    settings = Settings.load()
    engine, sessions = make_async_sessions(settings)
    try:
        async with sessions() as session:
            monitor = await create_owned(
                session,
                WorkspaceScope(OWNER),
                MonitorCreate(
                    name=name, workspace_id=WORKSPACE, url=f"{URL}/{name}", timeout_seconds=12
                ),
                unlimited,
                policy(),
            )
            if manual:
                return await accept_manual(
                    session,
                    WorkspaceScope(OWNER),
                    monitor.id,
                    unlimited,
                    settings,
                    settlement_ready=True,
                )
            return monitor
    finally:
        await engine.dispose()


class CheckFixture(Fixture):
    def __init__(self):
        super().__init__()
        self.settings = Settings.load()
        self.relay = Relay(self.sessions, self.settings, kinds=(Kind.CHECK,))
        self.publisher = RabbitPublisher(app, {Kind.CHECK: Route("check", TASK)})

    def execution(self, identifier):
        with self.sessions() as session:
            return session.get(CheckExecution, identifier)

    def envelope(self, execution):
        with self.sessions() as session:
            return current_envelope(session, reference(execution))

    def effect(self, identifier):
        with self.sessions() as session:
            return session.scalar(
                text("SELECT origin FROM ip015_fixture_effect WHERE execution_id = :id"),
                {"id": identifier},
            )

    def recover_expired(self, row, *, marked):
        with self.sessions.begin() as session:
            claim = session.get(ExecutionClaim, (row.workspace_id, row.monitor_id))
            assert (claim.network_start_marked_at is not None) == marked
            claim.lease_until = func.now() - timedelta(seconds=1)
            session.get(CheckExecution, row.id).recovery_at = claim.lease_until
        for iteration in range(10):
            app.send_task(RECOVERY, args=(str(row.id), iteration), queue="check")
            verdict = wait(f"{row.id}.recovery-{iteration}", 5)
            if verdict == "settled":
                print(f"guarded recovery marked={marked} exact owner={wait(f'{row.id}.exited')}")
                return
            assert verdict in {"busy", "unconfirmed"}
            time.sleep(0.15)
        raise AssertionError("Previous worker did not retire")

    def scheduled(self):
        monitor = asyncio.run(create_monitor("ip015-retry"))
        with self.sessions.begin() as session:
            session.execute(
                update(Monitor)
                .where(Monitor.id == monitor.id)
                .values(next_check_at=func.now() - timedelta(seconds=1))
            )
            assert dispatch_due(session, self.settings) >= 1
            row = session.scalars(
                select(CheckExecution).where(CheckExecution.monitor_id == monitor.id)
            ).one()
        wakeup = self.envelope(row)
        label = f"{row.id}.{wakeup.generation}"
        emit(f"{label}.kill-prestart")
        # Commit a confirmed wakeup without routing it to a consumer, then let
        # DB reconciliation create a new generation for the lost wakeup.
        assert self.relay.run_batch(lambda _: None) >= 1
        with self.sessions.begin() as session:
            session.execute(
                text("UPDATE outbox SET published_at = now() - interval '40 seconds' WHERE id=:id"),
                {"id": wakeup.outbox_id},
            )
            session.get(CheckExecution, row.id).review_at = func.now() - timedelta(seconds=1)
        assert review_queued(self.sessions, self.settings) >= 1
        generation_one = self.envelope(row)
        assert generation_one.generation == 1
        assert self.publisher.publish(wakeup) is None
        evidence(f"{label}.return", "stale")
        assert not (FILES / f"{label}.prestart").exists()
        label = f"{row.id}.{generation_one.generation}"
        emit(f"{label}.kill-prestart")
        assert self.relay.run_batch(self.publisher.publish) >= 1
        wait(f"{label}.prestart")
        assert self.execution(row.id).status == "RUNNING"
        self.recover_expired(row, marked=False)
        retried = self.execution(row.id)
        assert retried.status == "QUEUED" and retried.claims == 1
        successor = self.envelope(row)
        assert successor.generation == 2
        label = f"{row.id}.{successor.generation}"
        emit(f"{label}.lose-ack")
        time.sleep(1.1)
        assert self.relay.run_batch(self.publisher.publish) >= 1
        wait("ip015-retry-1.request")
        wait(f"{label}.written")
        paused = asyncio.run(lifecycle(self.monitor("ip015-retry"), "pause"))
        assert paused.state == "PAUSED"
        assert self.execution(row.id).status == "RUNNING"
        emit("ip015-retry-1.reply")
        wait("ip015-retry-1.closed")
        evidence(f"{label}.redelivered", "stale")  # After commit and before ACK.
        assert self.execution(row.id).status == "COMPLETED"
        assert self.execution(row.id).claims == 2
        assert self.effect(row.id) == "SCHEDULED"
        assert not (FILES / "ip015-retry-2.request").exists()
        print(
            "scheduled: stale wakeup, guarded pre-start retry, pause after write, "
            "replay after commit"
        )

    def manual_failure(self):
        execution = asyncio.run(create_monitor("ip015-manual", manual=True))
        row = self.execution(execution.id)
        wakeup = self.envelope(row)
        label = f"{row.id}.{wakeup.generation}"
        emit(f"{label}.fail-settlement")
        assert self.relay.run_batch(self.publisher.publish) >= 1
        wait("ip015-manual-1.request")
        emit("ip015-manual-1.reply")
        wait("ip015-manual-1.closed")
        backend = int(wait(f"{label}.settlement"))
        assert self.effect(row.id) is None and self.execution(row.id).status == "RUNNING"
        with self.sessions.begin() as session:
            assert session.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": backend})
        emit(f"{label}.fail-now")
        evidence(f"{label}.redelivered", "stale")  # The failed child never returned.
        assert self.effect(row.id) is None
        self.recover_expired(row, marked=True)
        recovered = self.execution(row.id)
        assert recovered.status == "INTERRUPTED" and recovered.completed_at is None
        assert recovered.claims == 1 and self.effect(row.id) is None
        (FILES / f"{label}.return").unlink()
        assert self.publisher.publish(wakeup) is None
        evidence(f"{label}.return", "stale")
        assert not (FILES / "ip015-manual-2.request").exists()
        print(
            "manual: socket closed, settlement DB loss rolled back, exact owner exited, no replay"
        )


if __name__ == "__main__":
    fixture = CheckFixture()
    try:
        fixture.scheduled()
        fixture.manual_failure()
    finally:
        fixture.engine.dispose()
