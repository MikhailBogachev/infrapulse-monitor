import json
import multiprocessing
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import pika
import pytest
from amqp import Channel, spec
from celery import Celery
from infrapulse.config import Settings
from infrapulse.database import SCHEMA_HEAD, make_sync_sessions
from infrapulse.execution.dispatch import current_envelope, dispatch_due, reference
from infrapulse.execution.reservations import CheckExecution
from infrapulse.messaging import outbox
from infrapulse.messaging.envelope import Envelope, Kind, WorkRef
from infrapulse.messaging.models import Outbox, PublicationBudget
from infrapulse.messaging.outbox import Claim, Failure, Relay
from infrapulse.messaging.publisher import RabbitPublisher, Route
from infrapulse.messaging.topology import DEAD_EXCHANGE, WORK_EXCHANGE, dead_queue, work_queue
from infrapulse.monitors.models import Monitor
from pydantic import SecretStr
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

pytestmark = pytest.mark.integration
LANE = "control"
TASK = "ip012.consume"
ROOT = Path(__file__).resolve().parents[2]


def compose(*args: str) -> str:
    project = os.environ.get("IP012_COMPOSE_PROJECT", "")
    if not project.startswith("ip012-"):
        raise RuntimeError("Run via make test-outbox-compose")
    return subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            project,
            "-f",
            "compose.yaml",
            "-f",
            "backend/verification/outbox.compose.yaml",
            *args,
        ],
        cwd=ROOT,
        text=True,
        timeout=70,
    ).strip()


def db_settings(host: str, user: str, secret: str, directory: Path) -> Settings:
    return Settings.model_validate(
        {
            "db_host": host,
            "db_user": user,
            "environment": "testing",
            "db_password": SecretStr(
                (directory / f"infrapulse_{secret}_password").read_text().strip()
            ),
            "outbox_batch_size": 1,
        }
    )


def migrate(settings: Settings, *args: str) -> None:
    assert settings.db_password is not None
    env = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("INFRAPULSE_")
    }
    env.update(
        INFRAPULSE_ENVIRONMENT="testing",
        INFRAPULSE_DB_HOST=settings.db_host,
        INFRAPULSE_DB_USER=settings.db_user,
        INFRAPULSE_DB_PASSWORD=settings.db_password.get_secret_value(),
    )
    subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, check=True, timeout=30
    )


def snapshots(session: Session) -> tuple[object, ...]:
    return (
        session.execute(text("SELECT * FROM user_account")).all(),
        session.execute(text("SELECT * FROM workspace ORDER BY id")).all(),
        session.execute(
            text(
                "SELECT id, workspace_id, name, url, method, interval_seconds, timeout_seconds, "
                "failure_threshold, recovery_threshold, state, configuration_version, "
                "failure_streak, recovery_streak, schedule_epoch_id, next_check_at, "
                "created_at, updated_at, deleted_at "
                "FROM monitor"
            )
        ).all(),
        session.execute(text("SELECT * FROM schedule_epoch")).all(),
        session.execute(text("SELECT * FROM refresh_family")).all(),
        session.execute(text("SELECT * FROM refresh_token")).all(),
    )


def baseline(session: Session, workspace_id: UUID) -> None:
    ids = {key: uuid4() for key in ("account", "monitor", "epoch", "family", "other")}
    ids["workspace"] = workspace_id
    statements = (
        "INSERT INTO user_account VALUES (:account, 'fixture@example.test', 'fixture-hash', now())",
        "INSERT INTO workspace (id, owner_user_id, name, created_at, updated_at) VALUES "
        "(:workspace, :account, 'Fixture workspace', now(), now()), "
        "(:other, :account, 'Other fixture workspace', now(), now())",
        "INSERT INTO refresh_family (id, user_id, created_at, current_generation) "
        "VALUES (:family, :account, now(), 1)",
        "INSERT INTO refresh_token (family_id, generation, digest, issued_at, expires_at) "
        "VALUES (:family, 1, decode(repeat('00', 32), 'hex'), now(), now() + interval '7 days')",
        "INSERT INTO monitor (id, workspace_id, name, url, method, interval_seconds, "
        "timeout_seconds, failure_threshold, recovery_threshold, state, configuration_version, "
        "failure_streak, recovery_streak, schedule_epoch_id, next_check_at, "
        "created_at, updated_at) "
        "VALUES (:monitor, :workspace, 'Fixture', 'https://fixture.test/', 'GET', 60, 10, 3, 2, "
        "'PENDING', 1, 0, 0, :epoch, now() + interval '60 seconds', now(), now())",
        "INSERT INTO schedule_epoch (workspace_id, monitor_id, id, phase, interval_seconds, "
        "started_at, first_due_at) "
        "VALUES (:workspace, :monitor, :epoch, 'ACTIVE', 60, now(), now() + interval '60 seconds')",
    )
    for statement in statements:
        session.execute(text(statement), ids)


@dataclass
class Fixture:
    engine: Engine
    sessions: sessionmaker[Session]
    admin: sessionmaker[Session]
    settings: Settings
    workspace_id: UUID
    broker: str = field(repr=False)

    def relay(self) -> Relay:
        return Relay(self.sessions, self.settings)

    def publish(self, envelope: Envelope) -> Failure | None:
        return publish(self.broker, envelope)

    def create(self) -> Envelope:
        work = WorkRef(self.workspace_id, Kind.TRANSITION, uuid4())
        with self.sessions.begin() as session:
            insert_job(session, work)
            return outbox.enqueue(session, work)


@pytest.fixture(scope="module")
def infrastructure() -> Iterator[Fixture]:
    directory = Path(os.environ["INFRAPULSE_SECRETS_DIR"])
    host = compose("port", "postgres", "5432")
    admin_engine, admin = make_sync_sessions(
        db_settings(host, "infrapulse_admin", "admin", directory)
    )
    migrator = db_settings(host, "infrapulse_migrate", "migration", directory)
    settings = db_settings(host, "infrapulse_app", "db", directory)
    engine, sessions = make_sync_sessions(settings)
    host = compose("port", "rabbitmq", "5672")
    broker_password = (directory / "infrapulse_broker_password").read_text().strip()
    fixture = Fixture(
        engine, sessions, admin, settings, uuid4(), f"amqp://infrapulse:{broker_password}@{host}//"
    )
    try:
        # Exercise the exact migration chain from empty, then seed the previous head.
        with admin() as session:
            assert session.execute(text("SELECT current_database(), current_user")).one() == (
                "infrapulse",
                "infrapulse_admin",
            )
            assert session.scalar(text("SELECT to_regclass('public.alembic_version')")) is None
        migrate(migrator, "upgrade", "head")
        with sessions() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_HEAD
            assert session.scalar(select(Outbox.id)) is None
        migrate(migrator, "downgrade", "0004_monitor_management")
        with admin.begin() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == (
                "0004_monitor_management"
            )
            baseline(session, fixture.workspace_id)
            before = snapshots(session)
        assert all(before)
        migrate(migrator, "upgrade", "head")
        with admin.begin() as session:
            assert snapshots(session) == before
            session.execute(
                text("""
                CREATE TABLE fixture_job (
                    workspace_id uuid REFERENCES workspace(id), id uuid, value integer NOT NULL,
                    handled boolean NOT NULL DEFAULT false, PRIMARY KEY (workspace_id, id)
                )
                """)
            )
            session.execute(
                text("""
                CREATE TABLE fixture_effect (workspace_id uuid, id uuid, value integer NOT NULL)
                """)
            )
            session.execute(
                text("""
                GRANT SELECT, INSERT, UPDATE (handled) ON fixture_job TO infrapulse_app
                """)
            )
            session.execute(text("GRANT SELECT, INSERT ON fixture_effect TO infrapulse_app"))
        with Celery("ip012.topology", broker=fixture.broker).connection_for_write() as connection:
            with connection.channel() as channel:
                for queue in (dead_queue(LANE), work_queue(LANE)):
                    queue(channel).declare()
        yield fixture
    finally:
        engine.dispose()
        admin_engine.dispose()


@pytest.fixture
def fixture(infrastructure: Fixture) -> Iterator[Fixture]:
    with infrastructure.admin.begin() as session:
        session.execute(text("TRUNCATE outbox, outbox_budget, fixture_job, fixture_effect"))
    with broker_channel(infrastructure.broker) as channel:
        channel.queue_purge(LANE)
        channel.queue_purge(f"{LANE}.dead")
    yield infrastructure


def parameters(work: WorkRef) -> dict[str, UUID]:
    return {"workspace": work.workspace_id, "id": work.reference_id}


def insert_job(session: Session, work: WorkRef) -> None:
    session.execute(
        text("INSERT INTO fixture_job (workspace_id, id, value) VALUES (:workspace, :id, 19)"),
        parameters(work),
    )


def job(session: Session, work: WorkRef) -> tuple[int, bool] | None:
    row = session.execute(
        text(
            "SELECT value, handled FROM fixture_job WHERE workspace_id=:workspace AND id=:id "
            "FOR UPDATE"
        ),
        parameters(work),
    ).one_or_none()
    return None if row is None else (row.value, row.handled)


def eligible(session: Session, work: WorkRef) -> bool:
    row = job(session, work)
    return row is not None and not row[1]


def inspect(fixture: Fixture, envelope: Envelope) -> tuple[str, int, str | None]:
    with fixture.sessions() as session:
        row = session.get(Outbox, envelope.outbox_id)
        assert row is not None
        return row.state, row.attempt_count, row.failure_code


def budget(fixture: Fixture, envelope: Envelope) -> tuple[int, int, int]:
    work = envelope.work
    with fixture.sessions() as session:
        row = session.get(
            PublicationBudget, (work.workspace_id, work.kind.value, work.reference_id)
        )
        assert row is not None
        return row.automated_attempts, row.total_attempts, row.generation


def adjust(fixture: Fixture, envelope: Envelope, *assignments: str) -> None:
    # Drive DB clock boundaries directly, and keep the production checks intact.
    with fixture.admin.begin() as session:
        session.execute(
            text(f"UPDATE outbox SET {', '.join(assignments)} WHERE id = :id"),
            {"id": envelope.outbox_id},
        )


def due(fixture: Fixture, envelope: Envelope) -> None:
    adjust(fixture, envelope, "available_at = clock_timestamp() - interval '1 second'")


def expire_claim(fixture: Fixture, envelope: Envelope) -> None:
    adjust(
        fixture,
        envelope,
        "claimed_at = clock_timestamp() - interval '2 seconds'",
        "claim_until = clock_timestamp() - interval '1 second'",
    )


@contextmanager
def broker_channel(url: str) -> Iterator[pika.adapters.blocking_connection.BlockingChannel]:
    config = pika.URLParameters(url)
    config.virtual_host = "/"
    config.socket_timeout = 3
    config.stack_timeout = 6
    config.blocked_connection_timeout = 3
    with pika.BlockingConnection(config) as connection:
        yield connection.channel()


def receive(channel: pika.adapters.blocking_connection.BlockingChannel, queue: str = LANE) -> tuple:
    until = time.monotonic() + 8
    while time.monotonic() < until:
        method, properties, body = channel.basic_get(queue)
        if method is not None:
            return method, properties, body
        time.sleep(0.05)
    pytest.fail(f"No delivery arrived on {queue}")


def decode(delivery: tuple, *, task: str = TASK) -> Envelope:
    _, properties, body = delivery
    args, kwargs, callbacks = json.loads(body)
    assert not kwargs and not any(callbacks.values())
    assert len(args) == 1
    envelope = Envelope.from_wire(args[0])
    assert properties.message_id == properties.headers["id"] == str(envelope.outbox_id)
    assert properties.headers["task"] == task and properties.delivery_mode == 2
    return envelope


def publish(url: str, envelope: Envelope) -> Failure | None:
    with Celery("ip012.publisher", broker=url) as app:
        return RabbitPublisher(app, {Kind.TRANSITION: Route(LANE, TASK)}).publish(envelope)


def consume_effect(
    channel: pika.adapters.blocking_connection.BlockingChannel,
    sessions: sessionmaker[Session],
    delivery: tuple,
    *,
    before_commit: Callable[[], None] | None = None,
    after_commit: Callable[[], None] | None = None,
) -> None:
    try:
        envelope = decode(delivery)
    except ValueError:
        channel.basic_reject(delivery[0].delivery_tag, requeue=False)
        return
    work = envelope.work
    with sessions.begin() as session:
        record = job(session, work)
        if record is not None and not record[1]:
            session.execute(
                text("INSERT INTO fixture_effect VALUES (:workspace, :id, :value)"),
                parameters(work) | {"value": record[0]},
            )
            session.execute(
                text(
                    "UPDATE fixture_job SET handled = true WHERE workspace_id=:workspace AND id=:id"
                ),
                parameters(work),
            )
        if before_commit is not None:
            before_commit()
    if after_commit is not None:
        after_commit()
    channel.basic_ack(delivery[0].delivery_tag)


def observed_effect(fixture: Fixture, work: WorkRef) -> tuple[list[int], bool | None]:
    with fixture.sessions() as session:
        values = session.scalars(
            text("SELECT value FROM fixture_effect WHERE workspace_id=:workspace AND id=:id"),
            parameters(work),
        ).all()
        handled = session.scalar(
            text("SELECT handled FROM fixture_job WHERE workspace_id=:workspace AND id=:id"),
            parameters(work),
        )
        return list(values), handled


def crash_consumer(settings: Settings, url: str, stage: str, boundary: Connection) -> None:
    _, sessions = make_sync_sessions(settings)

    def hold() -> None:
        boundary.send(stage)
        boundary.recv()

    with broker_channel(url) as channel:
        consume_effect(
            channel,
            sessions,
            receive(channel),
            before_commit=hold if stage == "before" else None,
            after_commit=hold if stage == "after" else None,
        )


def crash_publisher(settings: Settings, url: str, boundary: Connection) -> None:
    engine, sessions = make_sync_sessions(settings)
    relay = Relay(sessions, settings)

    def hold_after_confirm(envelope: Envelope) -> Failure | None:
        assert engine.pool.checkedout() == 0
        assert publish(url, envelope) is None
        boundary.send(envelope)
        boundary.recv()
        return None

    relay.run_batch(hold_after_confirm)


@contextmanager
def child_at_boundary(target: Callable, *args: object) -> Iterator[Connection]:
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=target, args=(*args, child))
    process.start()
    child.close()
    try:
        assert parent.poll(15), "Child failed to reach the crash boundary"
        yield parent
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=10)
        parent.close()
        assert process.exitcode == -9
        process.close()


def test_clean_head_upgrade_preserves_baseline_and_runtime_grants(fixture: Fixture) -> None:
    with fixture.sessions() as session:
        assert session.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_HEAD
        assert session.scalar(text("SELECT count(*) FROM monitor")) == 1
        assert session.scalar(text("SELECT count(*) FROM workspace")) == 2
    envelope = fixture.create()
    for statement in (
        "DELETE FROM outbox",
        "UPDATE outbox SET workspace_id = workspace_id",
        "UPDATE outbox_budget SET reference_id = reference_id",
    ):
        with pytest.raises(DBAPIError) as error, fixture.sessions.begin() as session:
            session.execute(text(statement))
        assert error.value.orig.sqlstate == "42501"
    with fixture.sessions() as session:
        assert session.get(Outbox, envelope.outbox_id) is not None


def test_commit_and_rollback_are_atomic(fixture: Fixture) -> None:
    committed = fixture.create()
    with fixture.sessions.begin() as session:
        assert outbox.enqueue(session, committed.work) == committed
    assert observed_effect(fixture, committed.work) == ([], False)
    assert inspect(fixture, committed) == ("pending", 0, None)
    work = WorkRef(fixture.workspace_id, Kind.TRANSITION, uuid4())
    with pytest.raises(RuntimeError, match="abort fixture"), fixture.sessions.begin() as session:
        insert_job(session, work)
        rolled_back = outbox.enqueue(session, work)
        raise RuntimeError("abort fixture")
    assert observed_effect(fixture, work) == ([], None)
    with fixture.sessions() as session:
        assert session.get(Outbox, rolled_back.outbox_id) is None
        assert (
            session.get(PublicationBudget, (work.workspace_id, work.kind.value, work.reference_id))
            is None
        )


def claim_one(relay: Relay) -> Claim:
    claim = next(relay._iter_claims(), None)
    assert claim is not None
    return claim


def test_concurrent_claim_and_stale_owner(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = fixture.create(), fixture.create()
    entered, release = Event(), Event()
    lock_budget = outbox._lock_budget

    def hold_first(session: Session, work: WorkRef) -> PublicationBudget:
        if work == first.work and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return lock_budget(session, work)

    monkeypatch.setattr(outbox, "_lock_budget", hold_first)
    engine, another_pool = make_sync_sessions(fixture.settings)
    relay, other = fixture.relay(), Relay(another_pool, fixture.settings)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            claiming = executor.submit(claim_one, relay)
            try:
                assert entered.wait(5)
                other_claim = claim_one(other)
                assert other_claim.envelope == second
            finally:
                release.set()
            old_claim = claiming.result(timeout=5)
        assert old_claim.envelope == first
        assert next(other._iter_claims(), None) is None
        assert budget(fixture, first) == (1, 1, 0)
        expire_claim(fixture, first)
        assert not relay.finish(old_claim, None)
        assert other.recover_expired() == 1
        due(fixture, first)
        new_claim = claim_one(other)
        assert new_claim.envelope == first and new_claim.token != old_claim.token
        assert not relay.finish(old_claim, Failure.NACK)
        assert other.finish(new_claim, None)
        assert not relay.finish(old_claim, Failure.BROKER_ERROR)
        assert inspect(fixture, first) == ("published", 2, None)
    finally:
        engine.dispose()


def test_outage_and_unroutable_confirm(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    compose("exec", "-T", "rabbitmq", "rabbitmqctl", "-q", "stop_app")
    try:
        assert relay.run_batch(fixture.publish) == 1
        assert inspect(fixture, envelope) == ("pending", 1, Failure.BROKER_ERROR)
    finally:
        compose("exec", "-T", "rabbitmq", "rabbitmqctl", "-q", "start_app")
        compose("exec", "-T", "rabbitmq", "rabbitmq-diagnostics", "-q", "check_port_connectivity")
    with broker_channel(fixture.broker) as channel:
        assert channel.queue_declare(LANE, passive=True).method.message_count == 0
        channel.queue_unbind(LANE, WORK_EXCHANGE.name, LANE)
        try:
            due(fixture, envelope)
            assert relay.run_batch(fixture.publish) == 1
            assert inspect(fixture, envelope) == ("pending", 2, Failure.UNROUTABLE)
            assert channel.queue_declare(LANE, passive=True).method.message_count == 0
        finally:
            channel.queue_bind(LANE, WORK_EXCHANGE.name, LANE)
        due(fixture, envelope)
        assert relay.run_batch(fixture.publish) == 1
        assert inspect(fixture, envelope) == ("published", 3, None)
        consume_effect(channel, fixture.sessions, receive(channel))
    assert observed_effect(fixture, envelope.work) == ([19], True)


def test_confirm_then_publisher_crash_delivers_duplicate(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    with child_at_boundary(crash_publisher, fixture.settings, fixture.broker) as boundary:
        assert boundary.recv() == envelope
        assert inspect(fixture, envelope) == ("claimed", 1, None)
        with fixture.admin.begin() as session:
            assert (
                session.scalar(
                    select(Outbox.id)
                    .where(Outbox.id == envelope.outbox_id)
                    .with_for_update(nowait=True)
                )
                == envelope.outbox_id
            )
    expire_claim(fixture, envelope)
    assert relay.recover_expired() == 1
    due(fixture, envelope)
    assert relay.run_batch(fixture.publish) == 1
    assert inspect(fixture, envelope) == ("published", 2, None)
    with broker_channel(fixture.broker) as channel:
        for _ in range(2):
            delivery = receive(channel)
            assert decode(delivery) == envelope and not delivery[0].redelivered
            consume_effect(channel, fixture.sessions, delivery)
        assert channel.basic_get(LANE)[0] is None
    assert observed_effect(fixture, envelope.work) == ([19], True)


def test_publisher_crash_leaves_unattempted_rows_due(fixture: Fixture) -> None:
    settings = fixture.settings.model_copy(update={"outbox_batch_size": 2})
    first, second, third, fourth = (fixture.create() for _ in range(4))
    with child_at_boundary(crash_publisher, settings, fixture.broker) as boundary:
        assert boundary.recv() == first

    assert inspect(fixture, first) == ("claimed", 1, None)
    assert budget(fixture, first) == (1, 1, 0)
    for envelope in (second, third, fourth):
        assert inspect(fixture, envelope) == ("pending", 0, None)
        assert budget(fixture, envelope) == (0, 0, 0)

    relay = Relay(fixture.sessions, settings)
    assert relay.run_batch(fixture.publish) == 2
    for envelope in (second, third):
        assert inspect(fixture, envelope) == ("published", 1, None)
        assert budget(fixture, envelope) == (1, 1, 0)
    assert inspect(fixture, fourth) == ("pending", 0, None)
    assert budget(fixture, fourth) == (0, 0, 0)
    assert relay.run_batch(fixture.publish) == 1
    assert inspect(fixture, fourth) == ("published", 1, None)
    assert budget(fixture, fourth) == (1, 1, 0)
    assert inspect(fixture, first) == ("claimed", 1, None)


@pytest.mark.parametrize("stage", ["before", "after"])
def test_consumer_crash_orders_database_commit_before_ack(fixture: Fixture, stage: str) -> None:
    envelope = fixture.create()
    assert fixture.relay().run_batch(fixture.publish) == 1
    expected = ([], False) if stage == "before" else ([19], True)
    with child_at_boundary(crash_consumer, fixture.settings, fixture.broker, stage) as boundary:
        assert boundary.recv() == stage
        assert observed_effect(fixture, envelope.work) == expected
    assert observed_effect(fixture, envelope.work) == expected
    with broker_channel(fixture.broker) as channel:
        redelivery = receive(channel)
        assert decode(redelivery) == envelope and redelivery[0].redelivered
        consume_effect(channel, fixture.sessions, redelivery)
        assert channel.basic_get(LANE)[0] is None
    assert observed_effect(fixture, envelope.work) == ([19], True)


def test_budget_survives_claims_and_wakeup_generations_and_replay(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    claim = claim_one(relay)
    expire_claim(fixture, envelope)
    assert relay.recover_expired() == 1
    assert inspect(fixture, envelope) == ("pending", 1, Failure.CLAIM_EXPIRED)
    due(fixture, envelope)
    assert relay.run_batch(fixture.publish) == 1
    with fixture.sessions.begin() as session:
        assert (
            outbox.reconcile_missing(session, envelope, fixture.settings, eligible=eligible) is None
        )
    adjust(fixture, envelope, "published_at = clock_timestamp() - interval '60 seconds'")
    with fixture.sessions.begin() as session:
        next_wakeup = outbox.reconcile_missing(
            session, envelope, fixture.settings, eligible=eligible
        )
        assert next_wakeup is not None and next_wakeup.generation == 1
    assert budget(fixture, next_wakeup) == (2, 2, 1)
    assert relay.run_batch(fixture.publish) == 1
    with fixture.sessions.begin() as session:
        assert eligible(session, next_wakeup.work)
        retry = outbox.enqueue_business_retry(
            session, next_wakeup, available_at=datetime.now().astimezone()
        )
        assert retry is not None and retry.generation == 2
        assert (
            outbox.enqueue_business_retry(
                session, next_wakeup, available_at=datetime.now().astimezone()
            )
            is None
        )
    claim = claim_one(relay)
    assert claim.envelope == retry and relay.finish(claim, Failure.NACK)
    assert budget(fixture, retry) == (4, 4, 2)
    assert inspect(fixture, retry) == ("pending", 1, Failure.NACK)
    due(fixture, retry)
    claim = claim_one(relay)
    expire_claim(fixture, retry)
    assert relay.recover_expired() == 1
    assert next(relay._iter_claims(), None) is None
    assert not relay.finish(claim, None)
    assert inspect(fixture, retry) == ("quarantined", 2, Failure.CLAIM_EXPIRED)
    assert budget(fixture, retry) == (5, 5, 2)
    with fixture.sessions.begin() as session:
        assert not outbox.operator_replay(
            session, retry, eligible=eligible, expected_attempt_count=1
        )
        assert outbox.operator_replay(session, retry, eligible=eligible, expected_attempt_count=2)
        assert not outbox.operator_replay(
            session, retry, eligible=eligible, expected_attempt_count=2
        )
    claim = claim_one(relay)
    assert claim.envelope == retry and relay.finish(claim, Failure.UNROUTABLE)
    assert budget(fixture, retry) == (5, 6, 2)
    assert inspect(fixture, retry) == ("quarantined", 3, Failure.UNROUTABLE)
    assert next(relay._iter_claims(), None) is None


def test_finite_redelivery_and_dlq_replay_rechecks_authoritative_state(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    assert relay.run_batch(fixture.publish) == 1
    with broker_channel(fixture.broker) as channel:
        observed = []
        for attempt in range(4):
            delivery = receive(channel)
            assert decode(delivery) == envelope
            observed.append((delivery[1].headers or {}).get("x-delivery-count", 0))
            assert delivery[0].redelivered == (attempt > 0)
            channel.basic_reject(delivery[0].delivery_tag, requeue=True)
        assert observed == [0, 1, 2, 3]
        dead = receive(channel, f"{LANE}.dead")
        assert decode(dead) == envelope
        assert any(
            item["queue"] == LANE and item["reason"] == "delivery_limit"
            for item in dead[1].headers["x-death"]
        )
        assert budget(fixture, envelope) == (1, 1, 0)
        assert channel.basic_get(LANE)[0] is None
        with fixture.sessions.begin() as session:
            assert not outbox.operator_replay(
                session, envelope, eligible=eligible, expected_attempt_count=1
            )
            assert outbox.operator_replay(
                session, envelope, eligible=eligible, expected_attempt_count=1, from_dlq=True
            )
        channel.basic_ack(dead[0].delivery_tag)
        assert relay.run_batch(fixture.publish) == 1
        replay = receive(channel)
        assert decode(replay) == envelope
        consume_effect(channel, fixture.sessions, replay)
        with fixture.sessions.begin() as session:
            assert not outbox.operator_replay(
                session, envelope, eligible=eligible, expected_attempt_count=2, from_dlq=True
            )
        assert channel.basic_get(LANE)[0] is None
        channel.basic_publish(
            WORK_EXCHANGE.name,
            LANE,
            json.dumps([[envelope.to_wire() | {"v": 2}], {}, {}]).encode(),
            properties=pika.BasicProperties(delivery_mode=2),
        )
        consume_effect(channel, fixture.sessions, receive(channel))
        rejected = receive(channel, f"{LANE}.dead")
        assert any(item["reason"] == "rejected" for item in rejected[1].headers["x-death"])
        channel.basic_ack(rejected[0].delivery_tag)
    assert observed_effect(fixture, envelope.work) == ([19], True)
    assert budget(fixture, envelope) == (1, 2, 0)


def test_confirm_nack_on_disposable_control_queue(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    with broker_channel(fixture.broker) as channel:
        channel.queue_delete(LANE)
        try:
            arguments = work_queue(LANE).queue_arguments | {
                "x-max-length": 1,
                "x-overflow": "reject-publish",
            }
            channel.queue_declare(LANE, durable=True, arguments=arguments)
            channel.queue_bind(LANE, WORK_EXCHANGE.name, LANE)
            # Quorum queues can accept a small overshoot before rejecting publishers.
            accepted = 0
            for _ in range(7):
                result = fixture.publish(envelope)
                if result is Failure.NACK:
                    break
                assert result is None
                accepted += 1
            else:
                pytest.fail("The bounded quorum queue did not return Basic.Nack")
            assert accepted >= 1
            assert relay.run_batch(fixture.publish) == 1
            assert inspect(fixture, envelope) == ("pending", 1, Failure.NACK)
            assert channel.queue_declare(LANE, passive=True).method.message_count == accepted
        finally:
            channel.queue_delete(LANE)
            channel.queue_declare(LANE, durable=True, arguments=work_queue(LANE).queue_arguments)
            channel.queue_bind(LANE, WORK_EXCHANGE.name, LANE)


@pytest.mark.parametrize(
    ("error", "failure"),
    [(TimeoutError, Failure.TIMEOUT), (ConnectionResetError, Failure.BROKER_ERROR)],
)
def test_lost_confirm_leaves_a_retryable_claim(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch, error: type[OSError], failure: Failure
) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    original_wait = Channel.wait

    def lose_confirm(self: Channel, method: object, *args: object, **kwargs: object) -> object:
        result = original_wait(self, method, *args, **kwargs)
        if method == [spec.Basic.Ack, spec.Basic.Nack]:
            raise error("fixture dropped the confirm before the publisher could settle it")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Channel, "wait", lose_confirm)
        assert relay.run_batch(fixture.publish) == 1
    assert inspect(fixture, envelope) == ("pending", 1, failure)
    with broker_channel(fixture.broker) as channel:
        delivery = receive(channel)
        assert decode(delivery) == envelope
        consume_effect(channel, fixture.sessions, delivery)
    assert observed_effect(fixture, envelope.work) == ([19], True)


def test_missing_dlq_route_reconciles_from_postgres(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    assert relay.run_batch(fixture.publish) == 1
    dead_lane = f"{LANE}.dead"
    with broker_channel(fixture.broker) as channel:
        channel.queue_unbind(dead_lane, DEAD_EXCHANGE.name, LANE)
        try:
            channel.basic_reject(receive(channel)[0].delivery_tag, requeue=False)
            assert channel.basic_get(LANE)[0] is None
            assert channel.basic_get(dead_lane)[0] is None
            adjust(fixture, envelope, "published_at = clock_timestamp() - interval '60 seconds'")
            with fixture.sessions.begin() as session:
                recovered = outbox.reconcile_missing(
                    session,
                    envelope,
                    fixture.settings,
                    eligible=eligible,
                )
                assert recovered is not None and recovered.generation == 1
            assert relay.run_batch(fixture.publish) == 1
            recovered_delivery = receive(channel)
            assert decode(recovered_delivery) == recovered
            consume_effect(channel, fixture.sessions, recovered_delivery)
            assert channel.basic_get(dead_lane)[0] is None
        finally:
            channel.queue_bind(dead_lane, DEAD_EXCHANGE.name, LANE)
    assert observed_effect(fixture, envelope.work) == ([19], True)
    assert budget(fixture, envelope) == (2, 2, 1)


def test_retry_decision_before_relay_settlement_fences_old_claim(fixture: Fixture) -> None:
    envelope, relay = fixture.create(), fixture.relay()
    claim = claim_one(relay)
    assert fixture.publish(envelope) is None
    with fixture.sessions.begin() as session:
        assert eligible(session, envelope.work)
        retry = outbox.enqueue_business_retry(
            session, envelope, available_at=datetime.now().astimezone()
        )
        assert retry is not None and retry.generation == 1
    assert inspect(fixture, envelope) == ("superseded", 1, None)
    assert not relay.finish(claim, None)
    assert relay.run_batch(fixture.publish) == 1
    assert budget(fixture, retry) == (2, 2, 1)


def test_expired_deadline_spends_no_publish_attempt(fixture: Fixture) -> None:
    settings = fixture.settings.model_copy(update={"outbox_batch_size": 2})
    relay = Relay(fixture.sessions, settings)
    envelope, due_first, due_later = (fixture.create() for _ in range(3))
    adjust(
        fixture,
        envelope,
        "deadline = clock_timestamp() - interval '1 second'",
        "available_at = clock_timestamp() - interval '2 seconds'",
    )
    assert relay.run_batch(fixture.publish) == 1
    assert inspect(fixture, envelope) == ("expired", 0, Failure.DEADLINE_ELAPSED)
    assert inspect(fixture, due_first) == ("published", 1, None)
    assert inspect(fixture, due_later) == ("pending", 0, None)
    assert budget(fixture, envelope) == (0, 0, 0)
    with fixture.sessions.begin() as session:
        assert not outbox.operator_replay(
            session, envelope, eligible=eligible, expected_attempt_count=0
        )


def test_check_reservation_survives_broker_loss(fixture: Fixture) -> None:
    with Celery("ip015.outage", broker=fixture.broker).connection_for_write() as connection:
        with connection.channel() as channel:
            for queue in (dead_queue("check"), work_queue("check")):
                queue(channel).declare()
    with fixture.sessions.begin() as session:
        monitor = session.scalars(select(Monitor)).one()
        monitor.next_check_at = session.scalar(text("SELECT now() - interval '1 second'"))
        assert dispatch_due(session, fixture.settings) == 1
        check = session.scalars(select(CheckExecution)).one()
        envelope = current_envelope(session, reference(check))
        assert envelope is not None
        cursor = monitor.next_check_at

    task_name = "infrapulse.check.execute"
    publisher = RabbitPublisher(
        Celery("ip015.publisher", broker=fixture.broker), {Kind.CHECK: Route("check", task_name)}
    )
    relay = Relay(fixture.sessions, fixture.settings, kinds=(Kind.CHECK,))
    compose("exec", "-T", "rabbitmq", "rabbitmqctl", "-q", "stop_app")
    try:
        assert relay.run_batch(publisher.publish) == 1
        assert inspect(fixture, envelope) == ("pending", 1, Failure.BROKER_ERROR)
    finally:
        compose("exec", "-T", "rabbitmq", "rabbitmqctl", "-q", "start_app")
        compose("exec", "-T", "rabbitmq", "rabbitmq-diagnostics", "-q", "check_port_connectivity")
    with fixture.sessions() as session:
        current = session.get(CheckExecution, check.id)
        assert current is not None and current.status == "QUEUED" and current.claims == 0
        assert current_envelope(session, reference(current)) == envelope
        assert session.get(Monitor, monitor.id).next_check_at == cursor
    due(fixture, envelope)
    assert relay.run_batch(publisher.publish) == 1
    assert inspect(fixture, envelope) == ("published", 2, None)
    with broker_channel(fixture.broker) as channel:
        delivery = receive(channel, "check")
        assert decode(delivery, task=task_name) == envelope
        channel.basic_ack(delivery[0].delivery_tag)
