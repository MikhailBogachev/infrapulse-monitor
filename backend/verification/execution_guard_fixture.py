"""Disposable prefork and PostgreSQL exercise over a controlled TLS endpoint."""

import asyncio
import json
import os
import select
import signal
import socketserver
import ssl
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from ipaddress import ip_network
from pathlib import Path
from threading import Lock
from unittest.mock import patch
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from infrapulse import worker
from infrapulse.config import Settings
from infrapulse.database import make_async_sessions, make_sync_sessions
from infrapulse.egress.dns import Resolver
from infrapulse.egress.policy import DestinationPolicy
from infrapulse.egress.transport import HTTPProbe, Observation, _DeadlineStream, _PinnedDial
from infrapulse.execution.guard import (
    HARD_LIMIT_SECONDS,
    SOFT_LIMIT_SECONDS,
    Attempt,
    CheckIdentity,
    ExecutionGuard,
)
from infrapulse.execution.identity import Owner, generation, process_birth
from infrapulse.execution.locks import LockUnavailable, try_lock
from infrapulse.execution.models import ExecutionClaim
from infrapulse.messaging.topology import work_queue
from infrapulse.monitors.models import Monitor
from infrapulse.monitors.schemas import MonitorCreate, MonitorPatch
from infrapulse.monitors.service import create_owned, edit_owned, set_paused
from infrapulse.workspaces.service import WorkspaceScope
from sqlalchemy import select as query
from sqlalchemy import text

ROOT = Path("/locks")
FILES = ROOT / "ip014"
DATA = Path("/ip014-data")
TASK = "ip014.fixture.guard"
SUCCESSOR = "ip014-successor"
ADDRESS = "10.214.14.20"
PORT = 18443
URL = f"https://{ADDRESS}:{PORT}"
OWNER = UUID(int=141)
WORKSPACE = UUID(int=142)


def emit(label, value=""):
    path = FILES / label
    staged = path.with_suffix(f".{os.getpid()}.tmp")
    staged.write_text(str(value))
    staged.replace(path)


def wait(label, seconds=20):
    end = time.monotonic() + seconds
    while True:
        try:
            return (FILES / label).read_text()
        except FileNotFoundError:
            if time.monotonic() >= end:
                raise TimeoutError(label) from None
            time.sleep(0.02)


def evidence(label, expected):
    actual = wait(label)
    print(f"{label}={actual}", flush=True)
    assert actual == expected, (label, expected, actual)


def settlement(label):
    def record(session, execution_id, observation):
        assert observation.status_code == 204, observation
        session.execute(
            text("INSERT INTO ip014_fixture_result VALUES (:label, :id, :status)"),
            {"label": label, "id": execution_id, "status": observation.status_code},
        )

    return record


def policy():
    return DestinationPolicy(frozenset({PORT}), (ip_network(f"{ADDRESS}/32"),))


app = worker.app
app.conf.task_queues += (work_queue(SUCCESSOR),)


@app.task(
    name=TASK, acks_late=False, soft_time_limit=SOFT_LIMIT_SECONDS, time_limit=HARD_LIMIT_SECONDS
)
def execute(label, monitor, version, epoch, mode):
    assert worker.sessions is not None and worker.engine is not None
    owner = Owner.current()
    emit(f"{label}.owner", json.dumps(asdict(owner)))
    if label == "cross-live":
        identities = {}
        for kind in ("execution", "start"):
            lock_file = (ROOT / f"{UUID(monitor)}.{kind}.lock").stat()
            identities[kind] = f"{lock_file.st_dev}:{lock_file.st_ino}"
        emit("cross-live.inodes", json.dumps(identities))

    def idle():
        assert worker.engine.pool.checkedout() == 0

    class FixtureProbe(HTTPProbe):
        def prepare(self, *args):
            idle()
            prepared = super().prepare(*args)
            if mode == "prepare":
                emit(f"{label}.prepared")
                wait(f"{label}.continue")
            return prepared

        def send(self, prepared, *, request_written=None):
            def written():
                idle()
                request_written()
                emit(f"{label}.written")
                if mode == "kill":
                    wait(f"{label}.kill")
                    os.kill(os.getpid(), signal.SIGKILL)
                if mode == "deadline":
                    try:
                        wait(f"{label}.never")
                    except SoftTimeLimitExceeded:
                        emit(f"{label}.soft")
                        wait(f"{label}.never")

            return super().send(prepared, request_written=written)

    original_connect = _PinnedDial.connect_tcp
    original_write = _DeadlineStream.write

    def connect(dial, *args, **kwargs):
        idle()
        with worker.sessions() as session:
            pid = session.scalar(text("SELECT pg_backend_pid()"))
        idle()
        emit(f"{label}.db", pid)
        emit(f"{label}.dial")
        if mode == "phases":
            wait(f"{label}.connect")
        return original_connect(dial, *args, **kwargs)

    def write(stream, buffer, timeout=None):
        if not (FILES / f"{label}.write").exists():
            emit(f"{label}.write")
            if mode == "phases":
                wait(f"{label}.send")
        return original_write(stream, buffer, timeout)

    # This task is loaded only by the fixture. Production settlement is disabled pending IP-016.
    guard = ExecutionGuard(worker.sessions, ROOT, owner)
    probe = FixtureProbe(policy(), Resolver("10.214.14.21"), ca_file=DATA / "cert.pem")
    with (
        patch.object(_PinnedDial, "connect_tcp", connect),
        patch.object(_DeadlineStream, "write", write),
    ):
        verdict = guard.run(
            CheckIdentity(WORKSPACE, UUID(monitor), version, UUID(epoch)), probe, settlement(label)
        )
    emit(f"{label}.outcome", verdict)


class Target(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(DATA / "cert.pem", DATA / "key.pem")
        self.sequence = {}
        self.lock = Lock()
        super().__init__(("0.0.0.0", PORT), Handler)

    def shutdown_request(self, request):
        super().shutdown_request(request[0])

    def get_request(self):
        client, peer = super().get_request()
        return (client, time.monotonic_ns()), peer


class Handler(socketserver.BaseRequestHandler):
    def setup(self):
        self.client, self.accepted = self.request

    def handle(self):
        self.client.settimeout(15)
        with self.server.tls.wrap_socket(self.client, server_side=True) as tls:
            headers = b""
            while b"\r\n\r\n" not in headers:
                block = tls.recv(4096)
                if not block:
                    return
                headers += block
            path = headers.split(b" ", 2)[1].decode().removeprefix("/")
            assert path in {"primary", "other", "edited", "ip015-retry", "ip015-manual"}
            with self.server.lock:
                sequence = self.server.sequence.get(path, 0) + 1
                self.server.sequence[path] = sequence
            label = f"{path}-{sequence}"
            emit(f"{label}.request", self.accepted)
            try:
                reply = FILES / f"{label}.reply"
                end = time.monotonic() + 30
                while time.monotonic() < end:
                    if reply.exists():
                        tls.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                        assert tls.recv(1) == b""
                        break
                    if select.select([tls], [], [], 0.03)[0]:
                        assert tls.recv(1) == b""
                        break
                else:
                    raise TimeoutError(label)
            except ConnectionResetError:
                closure = "reset"
            else:
                closure = "eof"
            emit(f"{label}.closed", time.monotonic_ns())
            emit(f"{label}.close-kind", closure)

    def finish(self):
        self.client.close()


def target():
    with Target() as server:
        print("TLS fixture ready", flush=True)
        server.serve_forever()


async def unlimited(_workspace):
    return None


async def seed():
    FILES.mkdir(exist_ok=True)
    engine, sessions = make_async_sessions(Settings.load())
    try:
        async with sessions() as session:
            for name in ("primary", "other"):
                await create_owned(
                    session,
                    WorkspaceScope(OWNER),
                    MonitorCreate(
                        name=name, workspace_id=WORKSPACE, url=f"{URL}/{name}", timeout_seconds=30
                    ),
                    unlimited,
                    policy(),
                )
    finally:
        await engine.dispose()


async def lifecycle(monitor, operation):
    engine, sessions = make_async_sessions(Settings.load())
    try:
        async with sessions() as session:
            if operation in {"edit", "version"}:
                result = await edit_owned(
                    session,
                    WorkspaceScope(OWNER),
                    monitor.id,
                    MonitorPatch(
                        expected_configuration_version=monitor.configuration_version,
                        **(
                            {"url": f"{URL}/edited"}
                            if operation == "edit"
                            else {"timeout_seconds": 29}
                        ),
                    ),
                    unlimited,
                    policy(),
                    lock_root=ROOT,
                )
            else:
                result = await set_paused(
                    session,
                    WorkspaceScope(OWNER),
                    monitor.id,
                    paused=operation == "pause",
                    rate=unlimited,
                    lock_root=ROOT,
                )
            return result
    finally:
        await engine.dispose()


class Fixture:
    def __init__(self):
        self.engine, self.sessions = make_sync_sessions(Settings.load())

    def monitor(self, name="primary"):
        with self.sessions() as session:
            return session.scalar(query(Monitor).where(Monitor.name == name))

    def claim(self, monitor):
        with self.sessions() as session:
            claim = session.get(ExecutionClaim, (WORKSPACE, monitor.id))
            assert claim is not None
            return claim

    def expire(self, monitor):
        with self.sessions.begin() as session:
            session.execute(
                text(
                    "UPDATE execution_claim SET lease_until = now() - interval '1 second' "
                    "WHERE monitor_id = :id"
                ),
                {"id": monitor.id},
            )

    def send(self, label, monitor, mode="", *, queue="check", **options):
        with app.connection_for_write() as connection:
            app.send_task(
                TASK,
                args=(
                    label,
                    str(monitor.id),
                    monitor.configuration_version,
                    str(monitor.schedule_epoch_id),
                    mode,
                ),
                queue=queue,
                connection=connection,
                **options,
            )

    def settle_connection(self, label, target_label, verdict="settled"):
        wait(f"{target_label}.request")
        emit(f"{target_label}.reply")
        evidence(f"{label}.outcome", verdict)
        wait(f"{target_label}.closed")

    def main_races(self):
        primary, other = self.monitor(), self.monitor("other")
        with self.sessions() as session:
            outbox_before = session.scalars(text("SELECT id FROM outbox ORDER BY id")).all()
        self.send("first", primary, "phases")
        wait("first.dial")
        before = self.claim(primary)
        assert before.network_start_marked_at is not None and before.start_lock is not None
        print(f"first execution={before.execution_lock} start={before.start_lock}", flush=True)

        for kind in ("execution", "start"):
            try:
                with try_lock(ROOT, primary.id, kind):
                    raise AssertionError(f"observer acquired held {kind} lock")
            except LockUnavailable:
                pass
        self.send("contender", primary)
        evidence("contender.outcome", "busy")
        first_owner, contender = (
            json.loads(wait(f"{label}.owner")) for label in ("first", "contender")
        )
        assert first_owner["pid"] != contender["pid"]
        print(f"independent prefork PIDs {first_owner['pid']} and {contender['pid']}", flush=True)
        self.send("other", other)
        self.settle_connection("other", "other-1")

        for op, barrier in (("pause", "first.connect"), ("edit", "first.send")):
            try:
                asyncio.run(lifecycle(primary, op))
            except LockUnavailable:
                assert self.monitor().state == primary.state
                assert self.monitor().configuration_version == primary.configuration_version
                print(f"{op} refused before {barrier}", flush=True)
            else:
                raise AssertionError(f"{op} committed during guarded start")
            emit(barrier)
            wait("first.write" if op == "pause" else "first.written")

        self.expire(primary)
        with self.sessions.begin() as session:
            pid = int(wait("first.db"))
            state = session.execute(
                text("SELECT state, xact_start FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid},
            ).one()
            assert state == ("idle", None), state
            assert session.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        self.send("expired-live", primary)
        evidence("expired-live.outcome", "busy")
        self.settle_connection("first", "primary-1")
        assert self.claim(primary).lease_until is None

        # Inject stale durability while the exact owner is still alive but no
        # longer holds its descriptor. An expired lease and a free inode alone
        # must still leave the old claim fenced.
        self.expire(primary)
        self.send("expired-unconfirmed", primary)
        evidence("expired-unconfirmed.outcome", "unconfirmed")
        assert not (FILES / "expired-unconfirmed.dial").exists()
        with self.sessions.begin() as session:
            session.execute(
                text("UPDATE execution_claim SET lease_until = NULL WHERE monitor_id = :id"),
                {"id": primary.id},
            )

        self.send("pre-pause", primary, "prepare")
        wait("pre-pause.prepared")
        assert asyncio.run(lifecycle(primary, "pause")).state == "PAUSED"
        emit("pre-pause.continue")
        evidence("pre-pause.outcome", "stale")
        assert not (FILES / "pre-pause.dial").exists()

        paused = self.monitor()
        resumed = asyncio.run(lifecycle(paused, "resume"))
        assert resumed.state == "PENDING"
        assert resumed.configuration_version == primary.configuration_version
        self.send("pre-resume-epoch", primary)
        evidence("pre-resume-epoch.outcome", "stale")
        assert not (FILES / "pre-resume-epoch.dial").exists()

        assert asyncio.run(lifecycle(self.monitor(), "pause")).state == "PAUSED"
        edited = asyncio.run(lifecycle(self.monitor(), "edit"))
        assert edited.state == "PAUSED" and edited.next_check_at is None
        assert asyncio.run(lifecycle(self.monitor(), "resume")).state == "PENDING"

        primary = self.monitor()
        self.send("pre-edit", primary, "prepare")
        wait("pre-edit.prepared")
        changed = asyncio.run(lifecycle(primary, "version"))
        assert changed.configuration_version == primary.configuration_version + 1
        emit("pre-edit.continue")
        evidence("pre-edit.outcome", "stale")
        assert not (FILES / "pre-edit.dial").exists()
        assert asyncio.run(lifecycle(self.monitor(), "resume")).state == "PENDING"

        self.send("post-write-edit", self.monitor())
        wait("post-write-edit.written")
        wait("edited-1.request")
        assert asyncio.run(lifecycle(self.monitor(), "pause")).state == "PAUSED"
        assert not (FILES / "edited-1.closed").exists()
        self.settle_connection("post-write-edit", "edited-1", "stale")
        assert asyncio.run(lifecycle(self.monitor(), "resume")).state == "PENDING"
        with self.sessions() as session:
            assert session.scalars(
                text("SELECT label FROM ip014_fixture_result ORDER BY label")
            ).all() == ["first", "other"]
            assert session.scalars(text("SELECT id FROM outbox ORDER BY id")).all() == outbox_before

    def stop_child(self, mode, sequence):
        monitor = self.monitor()
        options = {"soft_time_limit": 4, "time_limit": 9} if mode == "deadline" else {}
        self.send(mode, monitor, mode, **options)
        wait(f"{mode}.written")
        start = wait(f"edited-{sequence}.request")
        if mode == "kill":
            emit("kill.kill")
        else:
            wait("deadline.soft", 10)
            assert not (FILES / f"edited-{sequence}.closed").exists()
        closed = wait(f"edited-{sequence}.closed")
        assert int(closed) > int(start)
        if mode == "deadline":
            assert 5 < (int(closed) - int(start)) / 1e9 < 14
        closure = wait(f"edited-{sequence}.close-kind")
        print(f"{mode} TCP interval {start}..{closed} peer={closure}", flush=True)
        emit("verify-child", wait(f"{mode}.owner"))

    def after_child(self, mode, sequence):
        monitor = self.monitor()
        previous = self.claim(monitor)
        self.send(f"before-expiry-{mode}", monitor)
        evidence(f"before-expiry-{mode}.outcome", "leased")
        assert not (FILES / f"before-expiry-{mode}.dial").exists()
        self.expire(monitor)
        self.send(f"after-{mode}", monitor)
        wait(f"after-{mode}.written")
        self.reject_stale(monitor, previous)
        self.settle_connection(f"after-{mode}", f"edited-{sequence}")
        assert int(wait(f"edited-{sequence}.request")) > int(wait(f"edited-{sequence - 1}.closed"))

    def reject_stale(self, monitor, previous):
        owner = Owner(previous.owner_generation, previous.owner_pid, previous.owner_birth)
        check = CheckIdentity(
            WORKSPACE, monitor.id, previous.configuration_version, previous.schedule_epoch_id
        )
        stale = Attempt(check, previous.execution_id, owner, previous.execution_lock)
        current = self.claim(monitor)
        assert current.execution_id != stale.execution_id
        observed = Observation("SUCCESS", "fixture", datetime.now(UTC), status_code=204)
        guard = ExecutionGuard(self.sessions, ROOT, owner)
        assert (
            guard._finish(
                stale, observed, 0, None, settlement("stale-generation"), start_busy=False
            )
            == "stale"
        )
        assert self.claim(monitor).execution_id == current.execution_id
        with self.sessions() as session:
            assert (
                session.scalar(
                    text(
                        "SELECT count(*) FROM ip014_fixture_result WHERE label = 'stale-generation'"
                    )
                )
                == 0
            )
        print(f"stale execution {stale.execution_id} fenced by {current.execution_id}", flush=True)

    def replace_start(self):
        monitor = self.monitor()
        self.send("old-generation", monitor)
        wait("old-generation.written")
        wait("edited-6.request")
        self.expire(monitor)
        claim = self.claim(monitor)
        emit(
            "old-attempt",
            json.dumps(
                {
                    "id": str(claim.execution_id),
                    "execution": claim.execution_lock,
                    "start": claim.start_lock,
                    "owner": asdict(
                        Owner(claim.owner_generation, claim.owner_pid, claim.owner_birth)
                    ),
                }
            ),
        )

    def cross_live(self):
        monitor = self.monitor()
        self.send("cross-live", monitor, queue=SUCCESSOR)
        evidence("cross-live.outcome", "busy")
        contender = json.loads(wait("cross-live.owner"))
        previous = self.claim(monitor)
        assert contender["generation"] != previous.owner_generation
        inodes = json.loads(wait("cross-live.inodes"))
        assert inodes == {"execution": previous.execution_lock, "start": previous.start_lock}
        print(
            f"cross-container execution={inodes['execution']} start={inodes['start']}", flush=True
        )
        assert not (FILES / "cross-live.dial").exists()
        assert not (FILES / "edited-6.closed").exists()

    def no_proof(self, label):
        closed = wait("edited-6.closed")
        print(f"old-generation TCP closed={closed}", flush=True)
        self.send(label, self.monitor(), queue=SUCCESSOR)
        evidence(f"{label}.outcome", "unconfirmed")
        assert not (FILES / f"{label}.dial").exists()

    def replacement(self):
        old = json.loads(wait("old-attempt"))
        monitor = self.monitor()
        self.send("new-generation", monitor, queue=SUCCESSOR)
        wait("new-generation.written")
        new = self.claim(monitor)
        assert (new.execution_lock, new.start_lock) == (old["execution"], old["start"])
        assert new.owner_generation != old["owner"]["generation"]
        assert str(new.execution_id) != old["id"]
        stale = Attempt(
            CheckIdentity(
                WORKSPACE, monitor.id, monitor.configuration_version, monitor.schedule_epoch_id
            ),
            UUID(old["id"]),
            Owner(**old["owner"]),
            old["execution"],
        )
        guard = ExecutionGuard(self.sessions, ROOT, stale.owner)
        observed = Observation("SUCCESS", "fixture", datetime.now(UTC), status_code=204)
        assert (
            guard._finish(
                stale, observed, 0, None, settlement("stale-generation"), start_busy=False
            )
            == "stale"
        )
        assert self.claim(monitor).execution_id == new.execution_id
        self.settle_connection("new-generation", "edited-7")
        assert int(wait("edited-7.request")) > int(wait("edited-6.closed"))
        print(f"replacement kept execution={new.execution_lock} start={new.start_lock}", flush=True)
        with self.sessions() as session:
            assert (
                session.scalar(
                    text(
                        "SELECT count(*) FROM ip014_fixture_result WHERE label = 'stale-generation'"
                    )
                )
                == 0
            )


def main():
    mode, *arguments = sys.argv[1:]
    if mode == "target":
        target()
    elif mode == "seed":
        asyncio.run(seed())
    elif mode == "wait-child":
        owner = Owner(**json.loads(wait("verify-child")))
        current = Owner(generation(), os.getpid(), process_birth(os.getpid()))
        end = time.monotonic() + 10
        while not owner.exited(current, DATA):
            assert time.monotonic() < end, owner
            time.sleep(0.02)
        print(f"exact child exited and was reaped: {owner}", flush=True)
    elif mode == "generation":
        print(json.loads(wait("old-attempt"))["owner"]["generation"])
    else:
        fixture = Fixture()
        try:
            if mode == "races":
                fixture.main_races()
            elif mode in ("kill", "deadline"):
                fixture.stop_child(mode, int(arguments[0]))
            elif mode == "after-child":
                fixture.after_child(arguments[0], int(arguments[1]))
            elif mode == "replace-start":
                fixture.replace_start()
            elif mode == "cross-live":
                fixture.cross_live()
            elif mode == "no-proof":
                fixture.no_proof(arguments[0])
            elif mode == "replacement":
                fixture.replacement()
            else:
                raise ValueError(mode)
        finally:
            fixture.engine.dispose()


if __name__ == "__main__":
    main()
