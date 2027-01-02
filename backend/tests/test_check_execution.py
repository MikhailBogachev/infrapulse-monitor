import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from infrapulse.database import make_sync_sessions
from infrapulse.execution import dispatch, manual, settlement
from infrapulse.execution.models import ExecutionClaim
from infrapulse.execution.reservations import CheckExecution, ScheduleGap
from infrapulse.messaging.models import Outbox, PublicationBudget
from infrapulse.messaging.outbox import enqueue_business_retry
from infrapulse.monitors.models import Monitor
from infrapulse.monitors.service import initial_due
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from test_auth_integration import (
    access_headers,
    auth_database,
    browser,
    database,
    invoke,
    login,
    login_second,
    problem,
    register_second,
    seeded,
    settings,
)
from test_monitor_integration import create, workspace_id

__all__ = ["auth_database", "database", "settings"]
pytestmark = pytest.mark.integration


def due(admin, *ids, seconds=100):
    with admin.begin() as session:
        now = dispatch.database_now(session)
        cursor = now - timedelta(seconds=seconds)
        session.execute(update(Monitor).where(Monitor.id.in_(ids)).values(next_check_at=cursor))
        return cursor


def snapshots(admin, monitor_id):
    with admin() as session:
        return (
            session.get(Monitor, monitor_id).next_check_at,
            session.scalar(select(func.count()).select_from(CheckExecution)),
            session.scalar(select(func.count()).select_from(Outbox)),
            session.scalar(select(func.count()).select_from(PublicationBudget)),
            session.scalar(select(func.count()).select_from(ScheduleGap)),
        )


async def sample(client, *, count=1):
    owner = access_headers(await login(client))
    workspace = await workspace_id(client, owner)
    return owner, [
        await create(client, owner, workspace, name=f"Check fixture {i}") for i in range(count)
    ]


@pytest.fixture
def stores(settings, database, database_env):
    seeded(database_env)
    runtime_engine, runtime = make_sync_sessions(settings)
    admin_engine, admin = make_sync_sessions(database)
    try:
        yield runtime, admin
    finally:
        runtime_engine.dispose()
        admin_engine.dispose()


def test_bounded_cadence_order_and_rollback(settings, stores, monkeypatch):
    runtime, admin = stores

    async def setup():
        async with browser(settings) as (client, state):
            return await sample(client, count=2)

    _, items = asyncio.run(setup())
    ids = sorted(UUID(data["id"]) for _, data in items)
    first = due(admin, *ids, seconds=125)

    def rollback(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise RuntimeError("roll back after reserving and staging outbox")

    enqueue = dispatch.enqueue
    monkeypatch.setattr(dispatch, "enqueue", rollback)
    with pytest.raises(RuntimeError, match="roll back"), runtime.begin() as session:
        dispatch.dispatch_due(session, settings)
    assert snapshots(admin, ids[0]) == (first, 0, 0, 0, 0)

    monkeypatch.setattr(dispatch, "enqueue", enqueue)
    # A fixture-sized batch exposes ordering without waiting for API rate buckets.
    monkeypatch.setattr(dispatch, "DISPATCH_BATCH", 1)
    with runtime.begin() as session:
        assert dispatch.dispatch_due(session, settings) == 1
        row = session.scalars(select(CheckExecution)).one()
        gap = session.scalars(select(ScheduleGap)).one()
        assert row.monitor_id == ids[0] and row.due_at == first + timedelta(seconds=120)
        assert row.deadline == first + timedelta(seconds=180)
        assert gap.first_due_at == first and gap.last_due_at == first + timedelta(seconds=60)
        assert gap.slot_count == 2 and gap.reason == "missed"
        assert session.get(Monitor, ids[0]).next_check_at == row.deadline
    assert snapshots(admin, ids[1]) == (first, 1, 1, 1, 1)
    with runtime.begin() as session:
        assert dispatch.dispatch_due(session, settings) == 1
    with runtime.begin() as session:
        assert dispatch.dispatch_due(session, settings) == 0
        rows = session.scalars(select(CheckExecution).order_by(CheckExecution.id)).all()
        # A controlled expired lease per row exercises the bounded scan only.
        for row in rows:
            row.status = "RUNNING"
            row.claims = 1
            row.recovery_at = dispatch.database_now(session) - timedelta(seconds=1)
    monkeypatch.setattr(dispatch, "RECOVERY_BATCH", 1)
    scan = dispatch.RecoveryScan()
    with runtime() as session:
        assert [identifier for _, identifier in scan.candidates(session)] == [rows[0].id]
        assert [identifier for _, identifier in scan.candidates(session)] == [rows[1].id]
        assert scan.candidates(session) == []
        assert [identifier for _, identifier in scan.candidates(session)] == [rows[0].id]


def test_parallel_dispatchers_skip_locked_and_replay_tick(settings, stores):
    runtime, admin = stores

    async def setup():
        async with browser(settings) as (client, _):
            return await sample(client, count=2)

    _, items = asyncio.run(setup())
    first, second = sorted(UUID(data["id"]) for _, data in items)
    due(admin, first, second, seconds=5)
    ready = Barrier(2, timeout=5)
    release = Event()

    def hold_first():
        with runtime.begin() as session:
            assert dispatch.dispatch_due(session, settings) == 1
            ready.wait()
            assert release.wait(5)

    # The per-process production pool holds one connection. Independent dispatchers
    # use independent pools while targeting the same database.
    engine, other = make_sync_sessions(settings)
    try:
        with ThreadPoolExecutor(max_workers=1) as runners, admin.begin() as gate:
            gate.scalar(select(Monitor).where(Monitor.id == second).with_for_update())
            pending = runners.submit(hold_first)
            ready.wait()
            gate.commit()
            try:
                with other.begin() as session:
                    assert dispatch.dispatch_due(session, settings) == 1
            finally:
                release.set()
            pending.result(5)
        with runtime.begin() as session:
            assert dispatch.dispatch_due(session, settings) == 0
            assert set(session.scalars(select(CheckExecution.monitor_id))) == {first, second}
            assert session.scalar(select(func.count()).select_from(Outbox)) == 2
    finally:
        engine.dispose()


@pytest.fixture
def queued_at_slot_boundary(settings, stores, monkeypatch):
    runtime, _ = stores

    async def setup():
        async with browser(settings) as (client, _):
            return await sample(client)

    _, [(_, data)] = asyncio.run(setup())
    with runtime.begin() as session:
        monitor = session.get(Monitor, UUID(data["id"]), with_for_update=True)
        boundary = dispatch.database_now(session)
        interval = timedelta(seconds=monitor.interval_seconds)
        previous_slot = boundary - interval
        monitor.next_check_at = boundary
        old = dispatch.reserve(
            session, monitor, previous_slot, boundary, settings, due_at=previous_slot
        )
    # Pin dispatch and recovery decisions to the exact DB-sourced deadline.
    monkeypatch.setattr(dispatch, "database_now", lambda _: boundary)
    return old, boundary, boundary + interval


@pytest.mark.parametrize(
    "recovery_first", [False, True], ids=["dispatch-then-recovery", "recovery-then-dispatch"]
)
def test_scheduled_slot_boundary_is_independent_of_tick_order(
    settings, stores, queued_at_slot_boundary, recovery_first
):
    runtime, admin = stores
    old, boundary, following_slot = queued_at_slot_boundary
    if recovery_first:
        assert dispatch.review_queued(runtime, settings) == 1
    with runtime.begin() as session:
        assert dispatch.dispatch_due(session, settings) == 1
    if not recovery_first:
        dispatch.review_queued(runtime, settings)

    with runtime() as session:
        expired = session.get(CheckExecution, old.id)
        assert (expired.status, expired.diagnostic_code, expired.ended_at) == (
            "SKIPPED",
            "queue_deadline",
            boundary,
        )
        new = session.scalars(
            select(CheckExecution).where(
                CheckExecution.workspace_id == old.workspace_id,
                CheckExecution.monitor_id == old.monitor_id,
                CheckExecution.schedule_epoch_id == old.schedule_epoch_id,
                CheckExecution.due_at == boundary,
            )
        ).one_or_none()
        assert new is not None, "The due slot must have a reservation in either tick order"
        assert (new.status, new.deadline) == ("QUEUED", following_slot)
        wakeup = session.scalars(
            select(Outbox).where(
                Outbox.workspace_id == new.workspace_id, Outbox.execution_id == new.id
            )
        ).one()
        assert (wakeup.kind, wakeup.generation, wakeup.deadline) == ("check", 0, following_slot)
    assert snapshots(admin, old.monitor_id) == (following_slot, 2, 2, 2, 0)


def test_scheduled_slot_boundary_rolls_back_expiry_with_reservation(
    settings, stores, queued_at_slot_boundary, monkeypatch
):
    runtime, admin = stores
    old, boundary, following_slot = queued_at_slot_boundary
    enqueue = dispatch.enqueue

    def abort_after_outbox(session, work, *, deadline):
        enqueue(session, work, deadline=deadline)
        expired = session.get(CheckExecution, old.id)
        successor = session.get(CheckExecution, work.reference_id)
        assert (expired.status, expired.diagnostic_code) == ("SKIPPED", "queue_deadline")
        assert successor.due_at == boundary
        assert session.get(Monitor, old.monitor_id).next_check_at == following_slot
        raise RuntimeError("abort slot rollover after outbox")

    monkeypatch.setattr(dispatch, "enqueue", abort_after_outbox)
    with pytest.raises(RuntimeError, match="abort slot rollover after outbox"):
        with runtime.begin() as session:
            dispatch.dispatch_due(session, settings)
    assert snapshots(admin, old.monitor_id) == (boundary, 1, 1, 1, 0)
    with runtime() as session:
        pending = session.get(CheckExecution, old.id)
        assert (pending.status, pending.diagnostic_code, pending.ended_at) == ("QUEUED", None, None)


def test_manual_scope_deadline_overlap_and_limit(settings, stores, monkeypatch):
    runtime, admin = stores

    async def exercise():
        config = settings.model_copy(update={"registration_enabled": True})
        async with browser(config) as (client, _):
            await register_second(client)
            owner, items = await sample(client, count=2)
            outsider = access_headers(await login_second(client))
            (path, monitor), (other_path, other) = items
            due(admin, UUID(other["id"]), seconds=-60)
            endpoint = f"{path}/checks"
            mid = UUID(monitor["id"])
            original = snapshots(admin, mid)

            problem(await client.post(endpoint, json={}), 401, "invalid_access_token")
            problem(
                await client.post(endpoint, headers=outsider, json={}), 404, "monitor_not_found"
            )
            problem(
                await client.post(endpoint, headers=owner, json={}), 503, "dependency_unavailable"
            )
            assert snapshots(admin, mid) == original
            monkeypatch.setattr(settlement, "PRODUCTION_SETTLEMENT", lambda *_: None)
            assert (
                await client.post(endpoint, headers=owner, json={"fixture": True})
            ).status_code == 422
            accepted = await client.post(endpoint, headers=owner, json={})
            assert accepted.status_code == 202, accepted.text
            assert accepted.headers["cache-control"] == "no-store"
            payload = accepted.json()
            assert set(payload) == {
                "id",
                "monitor_id",
                "origin",
                "status",
                "accepted_at",
                "due_at",
                "started_at",
                "ended_at",
                "diagnostic_code",
                "result",
            }
            assert payload["origin"] == "MANUAL" and payload["status"] == "QUEUED"
            assert payload["due_at"] is payload["result"] is None
            detail = accepted.headers["location"]
            assert (await client.get(detail, headers=owner)).json() == payload
            assert (await client.get(path, headers=owner)).json()[
                "latest_manual_execution"
            ] == payload
            listing = await client.get(
                "/api/v1/monitors", headers=owner, params={"workspace_id": monitor["workspace_id"]}
            )
            listed = {item["id"]: item for item in listing.json()["items"]}
            assert listed[monitor["id"]]["latest_manual_execution"] == payload
            problem(await client.get(detail, headers=outsider), 404, "monitor_not_found")
            problem(
                await client.get(f"{other_path}/checks/{payload['id']}", headers=owner),
                404,
                "execution_not_found",
            )
            problem(
                await client.get(f"{endpoint}/{uuid4()}", headers=owner), 404, "execution_not_found"
            )
            problem(await client.post(endpoint, headers=owner, json={}), 409, "monitor_busy")
            assert snapshots(admin, mid) == (original[0], 1, 1, 1, 0)
            eid = UUID(payload["id"])
            with runtime.begin() as session:
                row = session.get(CheckExecution, eid)
                assert row.deadline == row.accepted_at + timedelta(minutes=2)
                monitor_row = session.get(Monitor, mid)
                assert monitor_row.last_manual_accepted_at == row.accepted_at
                # Put a due slot inside the reservation interval, then settle before dispatch.
                monitor_row.next_check_at = row.accepted_at
                now = dispatch.database_now(session)
                row.completed_at = now
                dispatch.end(row, "COMPLETED", "fixture", now)
            rejected = await client.post(endpoint, headers=owner, json={})
            problem(rejected, 429, "rate_limited")
            assert 0 < int(rejected.headers["retry-after"]) <= 30
            assert snapshots(admin, mid)[0] == datetime.fromisoformat(payload["accepted_at"])
            with runtime.begin() as session:
                assert dispatch.dispatch_due(session, settings) == 1
                assert session.scalars(select(ScheduleGap)).one().reason == "busy"
                assert session.scalar(select(func.count()).select_from(CheckExecution)) == 1
            # A different monitor stays eligible inside the first monitor's limit.
            independent = await client.post(f"{other_path}/checks", headers=owner, json={})
            assert independent.status_code == 202
            with admin.begin() as session:
                session.execute(
                    update(Monitor)
                    .where(Monitor.id == mid)
                    .values(last_manual_accepted_at=func.clock_timestamp() - timedelta(seconds=30))
                )
            at_boundary = await client.post(endpoint, headers=owner, json={})
            assert at_boundary.status_code == 202

    asyncio.run(exercise())


def test_manual_dispatch_race_lifecycle_and_expiry(settings, stores, monkeypatch):
    runtime, admin = stores
    monkeypatch.setattr(settlement, "PRODUCTION_SETTLEMENT", lambda *_: None)

    async def exercise():
        async with browser(settings) as (client, _):
            owner, items = await sample(client, count=2)
            (path, monitor), (other_path, other) = items
            mid = UUID(monitor["id"])
            due(admin, UUID(other["id"]), seconds=-60)
            cursor = due(admin, mid, seconds=5)
            with runtime.begin() as session:
                assert dispatch.dispatch_due(session, settings) == 1
                attempt = asyncio.create_task(client.post(f"{path}/checks", headers=owner, json={}))
                await asyncio.sleep(0.05)
                assert not attempt.done()
            problem(await attempt, 409, "monitor_busy")
            assert snapshots(admin, mid)[0] == cursor + timedelta(seconds=60)
            assert (await client.post(f"{path}/pause", headers=owner, json={})).status_code == 200
            problem(
                await client.post(f"{path}/checks", headers=owner, json={}), 409, "monitor_paused"
            )
            assert (
                await client.patch(
                    path,
                    headers=owner,
                    json={
                        "name": "Edited while paused",
                        "expected_configuration_version": 1,
                    },
                )
            ).status_code == 200
            resumed = await client.post(f"{path}/resume", headers=owner, json={})
            assert resumed.status_code == 200
            due_time = datetime.fromisoformat(resumed.json()["next_check_at"])
            with runtime.begin() as session:
                queued = session.scalars(select(CheckExecution)).one()
                assert queued.status == "SKIPPED" and queued.completed_at is None
                assert queued.schedule_epoch_id != session.get(Monitor, mid).schedule_epoch_id
            assert due_time > cursor
            assert (await client.post(f"{path}/pause", headers=owner, json={})).status_code == 200
            original_reserve = manual.reserve
            # Hold the manual transaction open after staging the reservation. The
            # dispatcher must skip its locked due monitor until manual commit.
            other_id = UUID(other["id"])
            other_cursor = due(admin, other_id, seconds=5)

            def stage_manual(*args, **kwargs):
                row = original_reserve(*args, **kwargs)
                with runtime.begin() as competing:
                    assert dispatch.dispatch_due(competing, settings) == 0
                return row

            monkeypatch.setattr(manual, "reserve", stage_manual)
            accepted = await client.post(f"{other_path}/checks", headers=owner, json={})
            assert accepted.status_code == 202
            execution_id = UUID(accepted.json()["id"])
            with runtime.begin() as session:
                assert dispatch.dispatch_due(session, settings) == 1
                assert session.scalars(select(ScheduleGap)).one().reason == "busy"
            # Move fixture timestamps together to preserve the deadline invariant.
            with admin.begin() as session:
                session.execute(
                    update(CheckExecution)
                    .where(CheckExecution.id == execution_id)
                    .values(
                        accepted_at=func.now() - timedelta(minutes=3),
                        deadline=func.now() - timedelta(minutes=1),
                        review_at=func.now() - timedelta(minutes=1),
                    )
                )
            assert dispatch.review_queued(runtime, settings) == 1
            progress = (await client.get(accepted.headers["location"], headers=owner)).json()
            assert (
                progress["status"] == "SKIPPED" and progress["diagnostic_code"] == "queue_deadline"
            )
            assert progress["result"] is None
            next_due = (await client.get(other_path, headers=owner)).json()["next_check_at"]
            assert datetime.fromisoformat(next_due) == other_cursor + timedelta(seconds=60)

    asyncio.run(exercise())


def test_upgrade_with_legacy_claim_grants_and_scoped_constraints(settings, stores, database_env):
    runtime, admin = stores

    async def setup():
        async with browser(settings) as (client, _):
            return await sample(client)

    _, [(_, monitor)] = asyncio.run(setup())
    mid, workspace = UUID(monitor["id"]), UUID(monitor["workspace_id"])

    def migrate(*args):
        result = invoke(database_env, "alembic", *args)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    migrate("downgrade", "0006_execution_guard")
    attempt = uuid4()
    with admin.begin() as session:
        session.execute(
            text("""
            INSERT INTO execution_claim (
                workspace_id, monitor_id, execution_id, configuration_version,
                schedule_epoch_id, owner_generation, owner_pid, owner_birth,
                execution_lock, start_lock, lease_until, network_start_marked_at
            )
            SELECT workspace_id, id, :attempt, configuration_version, schedule_epoch_id,
                   'legacy-fenced', 100, 1, '1:2', '1:3', now(), now()
            FROM monitor WHERE id = :monitor
        """),
            {"attempt": attempt, "monitor": mid},
        )
    assert migrate("heads") == "0007_check_execution (head)"
    migrate("upgrade", "head")
    assert "No new upgrade operations detected" in migrate("check")
    with runtime() as session:
        claim = session.get(ExecutionClaim, (workspace, mid))
        assert claim.execution_id == attempt and claim.network_start_marked_at is not None
        assert claim.reservation_id is None and claim.start_lock == "1:3"
        assert dispatch.occupied(session, session.get(Monitor, mid))
    for sql in (
        "DELETE FROM check_execution",
        "UPDATE check_execution SET workspace_id = workspace_id",
        "UPDATE check_execution SET deadline = deadline",
        "UPDATE schedule_gap SET reason = reason",
        "DELETE FROM schedule_gap",
    ):
        with pytest.raises(DBAPIError) as error, runtime.begin() as session:
            session.execute(text(sql))
        assert error.value.orig.sqlstate == "42501"
    with admin.begin() as session:
        session.execute(update(ExecutionClaim).values(lease_until=None))
    due(admin, mid, seconds=1)
    with runtime.begin() as session:
        assert dispatch.dispatch_due(session, settings) == 1
        row = session.scalars(select(CheckExecution)).one()
        wakeup = dispatch.current_envelope(session, dispatch.reference(row))
        assert wakeup is not None and wakeup.generation == 0
        successor = enqueue_business_retry(
            session, wakeup, available_at=dispatch.database_now(session)
        )
        assert successor is not None and successor.generation == 1
        assert dispatch.current_envelope(session, dispatch.reference(row)) == successor

    for changes, state, constraint in (
        ({}, "QUEUED", "uq_check_execution_active"),
        ({}, "SKIPPED", "uq_check_execution_workspace_id_monitor_id_schedule_epo"),
        (
            {"schedule_epoch_id": uuid4()},
            "SKIPPED",
            "fk_check_execution_workspace_id_monitor_id_schedule_epo",
        ),
    ):
        with pytest.raises(DBAPIError) as error, runtime.begin() as session:
            duplicate = {
                attr.key: getattr(row, attr.key) for attr in CheckExecution.__mapper__.column_attrs
            }
            duplicate.update(id=uuid4(), sequence=2, status=state)
            if state == "QUEUED":
                duplicate["due_at"] += timedelta(seconds=60)
            else:
                duplicate["ended_at"] = dispatch.database_now(session)
            session.add(CheckExecution(**(duplicate | changes)))
        assert error.value.orig.diag.constraint_name.startswith(constraint)


def test_initial_due_spreads_first_slot_without_exceeding_epoch():
    from datetime import UTC

    monitor = Monitor(state="PENDING", interval_seconds=60)
    now = datetime.now(UTC)
    slots = set()
    for i in range(120):
        monitor.id = UUID(int=i * 500)
        delta = initial_due(monitor, now) - now
        assert timedelta() < delta <= timedelta(seconds=60)
        slots.add(delta.total_seconds() // 10)
    assert slots == {0, 1, 2, 3, 4, 5}
