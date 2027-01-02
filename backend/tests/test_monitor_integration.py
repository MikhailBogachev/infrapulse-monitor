import asyncio
import json
import socket
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from infrapulse.config import Settings
from infrapulse.database import SCHEMA_HEAD, make_sync_sessions
from infrapulse.egress.dns import Resolver
from infrapulse.egress.transport import HTTPProbe
from infrapulse.execution.locks import try_lock
from infrapulse.messaging import outbox
from kombu import Producer
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_auth_integration import (
    access_headers,
    auth_database,
    browser,
    cookie,
    database,
    invoke,
    login,
    login_second,
    problem,
    register_second,
    request,
    seeded,
    settings,
)

__all__ = ["auth_database", "database", "settings"]
pytestmark = pytest.mark.integration
MONITORS = "/api/v1/monitors"
WORKSPACES = "/api/v1/workspaces"
DEFAULT_INPUT = {"name": "Fixture", "url": "https://service.example/"}


async def workspace_id(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    page = await client.get(WORKSPACES, headers=headers)
    assert page.status_code == 200
    return page.json()["items"][0]["id"]


async def create(client: httpx.AsyncClient, headers: dict[str, str], workspace: str, **fields):
    result = await client.post(
        MONITORS, headers=headers, json=DEFAULT_INPUT | {"workspace_id": workspace} | fields
    )
    assert result.status_code == 201, result.text
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["location"] == f"{MONITORS}/{result.json()['id']}"
    return result.headers["location"], result.json()


def test_monitor_owner_matrix_and_cursor_context(
    settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings.model_copy(update={"registration_enabled": True})) as (
            client,
            _,
        ):
            await register_second(client)
            first = access_headers(await login(client))
            second = access_headers(await login_second(client))
            a, b = await workspace_id(client, first), await workspace_id(client, second)
            one, monitor = await create(client, first, a)
            _, another = await create(client, first, a, name="Second monitor")
            _, private = await create(client, second, b)
            absent = f"{MONITORS}/{uuid4()}"
            for path in (one, absent):
                problem(await client.get(path), 401, "invalid_access_token")
                problem(await client.get(path, headers=second), 404, "monitor_not_found")
                problem(
                    await client.patch(
                        path,
                        headers=second,
                        json={"name": "Denied", "expected_configuration_version": 1},
                    ),
                    404,
                    "monitor_not_found",
                )
                for action in ("pause", "resume"):
                    problem(
                        await client.post(f"{path}/{action}", headers=second, json={}),
                        404,
                        "monitor_not_found",
                    )
            for workspace in (a, str(uuid4())):
                problem(
                    await client.get(MONITORS, headers=second, params={"workspace_id": workspace}),
                    404,
                    "workspace_not_found",
                )
                problem(
                    await client.post(
                        MONITORS, headers=second, json=DEFAULT_INPUT | {"workspace_id": workspace}
                    ),
                    404,
                    "workspace_not_found",
                )
            params = {"workspace_id": a, "state": "PENDING", "limit": 1}
            page = (await client.get(MONITORS, headers=first, params=params)).json()
            assert len(page["items"]) == 1
            cursor = page["next_cursor"]
            await create(client, first, a, name="New after first page")
            continued = await client.get(
                MONITORS, headers=first, params=params | {"cursor": cursor, "limit": 100}
            )
            assert continued.status_code == 200
            assert continued.json()["next_cursor"] is None
            assert [page["items"][0]["id"], continued.json()["items"][0]["id"]] == sorted(
                (monitor["id"], another["id"])
            )
            for headers, filters in (
                (second, params),
                (second, params | {"workspace_id": b}),
                (first, params | {"workspace_id": b}),
                (first, params | {"state": "PAUSED"}),
            ):
                problem(
                    await client.get(
                        MONITORS, headers=headers, params=filters | {"cursor": cursor}
                    ),
                    400,
                    "invalid_cursor",
                )
            problem(
                await client.get(WORKSPACES, headers=first, params={"cursor": cursor}),
                400,
                "invalid_cursor",
            )
            second_list = await client.get(MONITORS, headers=second, params={"workspace_id": b})
            assert [item["id"] for item in second_list.json()["items"]] == [private["id"]]
            assert (await client.delete(one, headers=first)).status_code == 405
            assert (await client.get(one, headers=first)).json() == monitor

    asyncio.run(exercise())


def test_monitor_write_rate_is_scoped_and_preserves_saved_data(
    settings: Settings, database_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings.model_copy(update={"registration_enabled": True})) as (
            client,
            state,
        ):
            await register_second(client)
            owner = access_headers(await login(client))
            other = access_headers(await login_second(client))
            workspace = await workspace_id(client, owner)
            other_workspace = await workspace_id(client, other)
            path, before = await create(client, owner, workspace)

            seconds, _ = await state.cache.time()
            key = f"infrapulse:auth:monitor:workspace:{workspace}"
            await state.cache.hset(key, mapping={"tokens": 0, "at": (seconds + 30) * 1000})
            rejected = await client.post(f"{path}/pause", headers=owner, json={})
            problem(rejected, 429, "rate_limit_exceeded")
            assert int(rejected.headers["retry-after"]) >= 1
            assert (await client.get(path, headers=owner)).json() == before
            problem(
                await client.post(f"{path}/pause", headers=other, json={}),
                404,
                "monitor_not_found",
            )
            await create(client, other, other_workspace)
            await state.cache.delete(key)
            original_eval = state.cache.eval

            async def fail_workspace_rate(*args: object) -> int:
                if str(args[2]).startswith("infrapulse:auth:monitor:workspace:"):
                    raise RedisConnectionError("Synthetic workspace limiter outage")
                return await original_eval(*args)

            with monkeypatch.context() as patch:
                patch.setattr(state.cache, "eval", fail_workspace_rate)
                problem(
                    await client.post(f"{path}/pause", headers=owner, json={}),
                    503,
                    "dependency_unavailable",
                )
                assert (await client.get(path, headers=owner)).json() == before
                for target in (path, f"{MONITORS}/{uuid4()}"):
                    problem(
                        await client.post(f"{target}/pause", headers=other, json={}),
                        404,
                        "monitor_not_found",
                    )
                for target in (workspace, str(uuid4())):
                    problem(
                        await client.post(
                            MONITORS, headers=other, json=DEFAULT_INPUT | {"workspace_id": target}
                        ),
                        404,
                        "workspace_not_found",
                    )
            assert (await client.post(f"{path}/pause", headers=owner, json={})).status_code == 200

    asyncio.run(exercise())


@pytest.mark.parametrize("operation", ["create", "patch", "pause", "resume"])
def test_monitor_write_releases_connection_before_workspace_rate(
    operation: str,
    database: Settings,
    settings: Settings,
    database_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(database_env)
    engine, admin = make_sync_sessions(database)

    async def exercise() -> None:
        async with browser(settings.model_copy(update={"readiness_timeout": 1.0})) as (
            client,
            state,
        ):
            owner = access_headers(await login(client))
            workspace = await workspace_id(client, owner)
            path, before = await create(client, owner, workspace)
            if operation == "resume":
                assert (
                    await client.post(f"{path}/pause", headers=owner, json={})
                ).status_code == 200

            entered = asyncio.Event()
            release = asyncio.Event()
            original_eval = state.cache.eval
            workspace_key = f"infrapulse:auth:monitor:workspace:{workspace}"

            async def wait_for_release(*args: object) -> int:
                if args[2] == workspace_key:
                    entered.set()
                    await release.wait()
                return await original_eval(*args)

            async def write() -> httpx.Response:
                if operation == "create":
                    return await client.post(
                        MONITORS, headers=owner, json=DEFAULT_INPUT | {"workspace_id": workspace}
                    )
                if operation == "patch":
                    return await client.patch(
                        path,
                        headers=owner,
                        json={"name": "Waiting edit", "expected_configuration_version": 1},
                    )
                return await client.post(f"{path}/{operation}", headers=owner, json={})

            with admin() as independent, monkeypatch.context() as patch:
                assert independent.scalar(text("SELECT 1")) == 1
                patch.setattr(state.cache, "eval", wait_for_release)
                pending = asyncio.create_task(write())
                try:
                    await asyncio.wait_for(entered.wait(), timeout=3)
                    assert not pending.done()
                    assert state.sessions.kw["bind"].pool.checkedout() == 0
                    if operation == "create":
                        assert (
                            independent.scalar(
                                text("SELECT id FROM workspace WHERE id=:id FOR UPDATE NOWAIT"),
                                {"id": workspace},
                            )
                            is not None
                        )
                    else:
                        assert (
                            independent.scalar(
                                text("SELECT id FROM monitor WHERE id=:id FOR UPDATE NOWAIT"),
                                {"id": before["id"]},
                            )
                            is not None
                        )
                    if operation == "patch":
                        independent.execute(
                            text(
                                "UPDATE monitor SET name='Concurrent edit', "
                                "configuration_version=2 WHERE id=:id"
                            ),
                            {"id": before["id"]},
                        )
                    independent.commit()
                finally:
                    release.set()
                    response = await pending

            if operation == "patch":
                problem(response, 409, "stale_configuration")
                saved = (await client.get(path, headers=owner)).json()
                assert saved == before | {"name": "Concurrent edit", "configuration_version": 2}
            else:
                assert response.status_code == (201 if operation == "create" else 200)
                assert response.json()["state"] == ("PAUSED" if operation == "pause" else "PENDING")

    try:
        asyncio.run(exercise())
    finally:
        engine.dispose()


def test_validation_and_concurrent_versioned_edits(
    settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings) as (client, _):
            headers = access_headers(await login(client))
            workspace = await workspace_id(client, headers)
            for invalid in (
                {"url": "http://127.0.0.1"},
                {"interval_seconds": 86401},
                {"timeout_seconds": 31},
                {"failure_threshold": 0},
                {"method": "POST"},
            ):
                rejected = await client.post(
                    MONITORS,
                    headers=headers,
                    json=DEFAULT_INPUT | {"workspace_id": workspace} | invalid,
                )
                problem(rejected, 422, "validation_error")
            empty = await client.get(MONITORS, headers=headers, params={"workspace_id": workspace})
            assert empty.json() == {"items": [], "next_cursor": None}

            path, before = await create(
                client, headers, workspace, interval_seconds=86400, timeout_seconds=30
            )
            for invalid in (
                {"interval_seconds": 29},
                {"interval_seconds": 30, "timeout_seconds": 31},
                {"url": "https://user:marker@example.com"},
                {"timeout_seconds": None},
                {"state": "PAUSED"},
                {"workspace_id": str(uuid4())},
            ):
                result = await client.patch(
                    path, headers=headers, json={"expected_configuration_version": 1} | invalid
                )
                problem(result, 422, "validation_error")
                assert "marker" not in result.text
                assert (await client.get(path, headers=headers)).json() == before

            one, two = await asyncio.gather(
                client.patch(
                    path,
                    headers=headers,
                    json={"expected_configuration_version": 1, "name": "Concurrent name"},
                ),
                client.patch(
                    path,
                    headers=headers,
                    json={"expected_configuration_version": 1, "interval_seconds": 30},
                ),
            )
            successful, rejected = sorted((one, two), key=lambda response: response.status_code)
            assert successful.status_code == 200
            problem(rejected, 409, "stale_configuration")
            saved = (await client.get(path, headers=headers)).json()
            assert saved == successful.json()
            assert saved["configuration_version"] == 2
            assert (saved["name"] != before["name"]) != (saved["interval_seconds"] != 86400)
            retry = await client.patch(
                path,
                headers=headers,
                json={"expected_configuration_version": 2, "interval_seconds": 30},
            )
            assert retry.status_code == 200 and retry.json()["timeout_seconds"] == 30

    asyncio.run(exercise())


def test_lifecycle_and_save_paths_have_no_target_io(
    database: Settings,
    settings: Settings,
    database_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded(database_env)
    policy = json.loads(Path("infra/egress-policy.example.json").read_text())
    policy.update(
        extra_ports=[8443],
        internal=["10.245.1.0/24", "fd53:245:1::/64"],
        protected=["10.245.1.3/32"],
    )
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy))
    settings = settings.model_copy(update={"egress_policy_file": path})
    engine, admin = make_sync_sessions(database)

    def simulate_result(monitor_id: str) -> None:
        with admin.begin() as session:
            session.execute(
                text(
                    "UPDATE monitor SET state='DOWN', failure_streak=3, recovery_streak=1 "
                    "WHERE id=:id"
                ),
                {"id": monitor_id},
            )

    def cadence(monitor_id: str):
        with admin() as session:
            return session.execute(
                text(
                    "SELECT e.phase,e.interval_seconds,e.started_at,e.ended_at,e.first_due_at, "
                    "m.failure_streak,m.recovery_streak "
                    "FROM schedule_epoch e JOIN monitor m ON (m.workspace_id,m.id)="
                    "(e.workspace_id,e.monitor_id) WHERE m.id=:id ORDER BY e.started_at"
                ),
                {"id": monitor_id},
            ).all()

    original_connect = socket.socket.connect

    def forbid_network(*args, **kwargs):
        pytest.fail("The monitor path attempted target network I/O")

    def allow_fixture_connection(sock, address):
        assert address in (
            ("127.0.0.1", int(settings.redis_host.split(":")[-1])),
            ("127.0.0.1", int(settings.db_host.split(":")[-1])),
        )
        return original_connect(sock, address)

    async def exercise() -> None:
        async with browser(settings) as (client, _):
            headers = access_headers(await login(client))
            workspace = await workspace_id(client, headers)
            with admin() as session:
                assert session.scalar(text("SELECT 1")) == 1
            monkeypatch.setattr(socket, "getaddrinfo", forbid_network)
            monkeypatch.setattr(Resolver, "resolve", forbid_network)
            monkeypatch.setattr(HTTPProbe, "observe", forbid_network)
            monkeypatch.setattr(outbox, "enqueue", forbid_network)
            monkeypatch.setattr(Producer, "publish", forbid_network)
            monkeypatch.setattr(socket.socket, "connect", allow_fixture_connection)
            monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid_network)
            override = await client.post(
                MONITORS,
                headers=headers,
                json=DEFAULT_INPUT | {"workspace_id": workspace, "extra_ports": [8444]},
            )
            assert override.status_code == 422
            path, original = await create(client, headers, workspace)
            assert (
                original["method"],
                original["interval_seconds"],
                original["timeout_seconds"],
                original["failure_threshold"],
                original["recovery_threshold"],
            ) == ("GET", 60, 10, 3, 2)
            assert original["state"] == "PENDING" and original["configuration_version"] == 1
            assert original["latest_manual_execution"] is None
            monitor_id = original["id"]
            simulate_result(monitor_id)

            async def edit(version, **changes):
                response = await client.patch(
                    path,
                    headers=headers,
                    json={"expected_configuration_version": version} | changes,
                )
                assert response.status_code == 200, response.text
                return response.json()

            async def action(name):
                response = await client.post(f"{path}/{name}", headers=headers, json={})
                assert response.status_code == 200, response.text
                return response.json()

            ordinary = await edit(1, name="Renamed", method="HEAD", failure_threshold=4)
            assert ordinary["state"] == "DOWN" and ordinary["configuration_version"] == 2
            assert ordinary["next_check_at"] == original["next_check_at"]
            assert cadence(monitor_id)[0][-2:] == (0, 0)
            assert await edit(2, name="Renamed") == ordinary
            simulate_result(monitor_id)
            rejected = await client.patch(
                path,
                headers=headers,
                json={"expected_configuration_version": 2, "url": "https://10.245.1.3:8443"},
            )
            assert rejected.status_code == 422
            active_target = await edit(2, url="https://10.245.1.2:8443")
            assert active_target["url"] == "https://10.245.1.2:8443/"
            assert (
                active_target["state"] == "PENDING" and active_target["configuration_version"] == 3
            )
            assert active_target["next_check_at"] == original["next_check_at"]
            assert cadence(monitor_id)[0][-2:] == (0, 0)

            simulate_result(monitor_id)
            paused = await action("pause")
            assert paused["state"] == "PAUSED" and paused["next_check_at"] is None
            assert paused["configuration_version"] == 3
            assert await action("pause") == paused
            assert cadence(monitor_id)[-1][-2:] == (0, 0)
            paused_target = await edit(3, url="https://[fd53:245:1::2]:8443")
            assert paused_target["url"] == "https://[fd53:245:1::2]:8443/"
            assert paused_target["state"] == "PAUSED" and paused_target["next_check_at"] is None
            assert paused_target["configuration_version"] == 4
            assert len(cadence(monitor_id)) == 2
            paused_interval = await edit(4, interval_seconds=30)
            assert paused_interval["next_check_at"] is None and paused_interval["state"] == "PAUSED"

            resumed = await action("resume")
            assert resumed["state"] == "PENDING" and resumed["configuration_version"] == 5
            assert await action("resume") == resumed
            faster = await edit(5, interval_seconds=45)
            assert faster["state"] == "PENDING" and faster["configuration_version"] == 6
            epochs = cadence(monitor_id)
            assert [epoch.phase for epoch in epochs] == [
                "ACTIVE",
                "PAUSED",
                "PAUSED",
                "ACTIVE",
                "ACTIVE",
            ]
            assert all(
                old.ended_at == new.started_at for old, new in zip(epochs, epochs[1:], strict=False)
            )
            assert epochs[-1].ended_at is None
            for epoch in epochs:
                if epoch.phase == "ACTIVE":
                    assert (
                        timedelta(0)
                        < epoch.first_due_at - epoch.started_at
                        <= timedelta(seconds=epoch.interval_seconds)
                    )
                else:
                    assert epoch.first_due_at is None
            assert epochs[-1].first_due_at == datetime.fromisoformat(faster["next_check_at"])

    try:
        asyncio.run(exercise())
        with admin() as session:
            assert session.scalar(text("SELECT count(*) FROM outbox")) == 0
    finally:
        engine.dispose()


def test_lifecycle_routes_refuse_a_held_start_lock(
    settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings) as (client, _):
            headers = access_headers(await login(client))
            workspace = await workspace_id(client, headers)
            path, monitor = await create(client, headers, workspace)
            with try_lock(settings.execution_lock_dir, UUID(monitor["id"]), "start"):
                paused = await client.post(f"{path}/pause", headers=headers, json={})
                problem(paused, 503, "dependency_unavailable")
                edited = await client.patch(
                    path,
                    headers=headers,
                    json={"name": "Blocked", "expected_configuration_version": 1},
                )
                problem(edited, 503, "dependency_unavailable")
                assert (await client.get(path, headers=headers)).json() == monitor
            paused = await client.post(f"{path}/pause", headers=headers, json={})
            assert paused.status_code == 200 and paused.json()["state"] == "PAUSED"

    asyncio.run(exercise())


def test_monitor_migration_and_runtime_grants(
    database: Settings, settings: Settings, database_env: dict[str, str]
) -> None:
    admin_engine, admin = make_sync_sessions(database)
    runtime_engine, runtime = make_sync_sessions(settings)

    def migrate(*args):
        return invoke(database_env, "alembic", *args)

    def snapshot():
        with admin() as session:
            return [
                session.scalars(
                    text(f"SELECT row_to_json(row)::text FROM {table} row ORDER BY 1")
                ).all()
                for table in ("user_account", "workspace", "refresh_family", "refresh_token")
            ]

    async def exercise():
        async with browser(settings) as (client, _):
            issued = await login(client)
            refresh = cookie(issued)
            before = snapshot()
            assert all(before)
            with admin() as session:
                assert session.scalar(text("SELECT to_regclass('monitor')")) is None
            for args in (("upgrade", "head"), ("upgrade", "head"), ("check",)):
                result = migrate(*args)
                assert result.returncode == 0, result.stderr
            assert SCHEMA_HEAD in migrate("current").stdout
            assert snapshot() == before
            assert (await client.get(WORKSPACES, headers=access_headers(issued))).status_code == 200
            renewed = await request(client, "refresh", refresh=refresh)
            assert renewed.status_code == 200
            workspace = await workspace_id(client, access_headers(renewed))
            path, monitor = await create(client, access_headers(renewed), workspace)
            for sql in (
                "DELETE FROM monitor",
                "DELETE FROM schedule_epoch",
                "UPDATE monitor SET deleted_at=now()",
                "UPDATE monitor SET id=id",
                "UPDATE monitor SET created_at=now()",
                "UPDATE monitor SET workspace_id=workspace_id",
                "UPDATE schedule_epoch SET phase='PAUSED'",
                "ALTER TABLE monitor ADD COLUMN nope int",
            ):
                with pytest.raises(DBAPIError) as rejected, runtime.begin() as session:
                    session.execute(text(sql))
                assert rejected.value.orig.sqlstate == "42501"
            for sql, code in (
                ("UPDATE monitor SET timeout_seconds=31", "23514"),
                ("UPDATE monitor SET schedule_epoch_id=gen_random_uuid()", "23503"),
            ):
                with pytest.raises(DBAPIError) as rejected, runtime.begin() as session:
                    session.execute(text(sql))
                assert rejected.value.orig.sqlstate == code
            assert migrate("downgrade", "0003_workspace_access").returncode != 0
            assert (await client.get(path, headers=access_headers(renewed))).json() == monitor

            with admin() as session:
                before_guard = session.execute(
                    text(
                        "SELECT row_to_json(m), row_to_json(e) FROM monitor m "
                        "JOIN schedule_epoch e ON e.monitor_id = m.id"
                    )
                ).one()
            for args in (
                ("downgrade", "0005_transactional_outbox"),
                ("upgrade", "head"),
                ("check",),
            ):
                migrated = migrate(*args)
                assert migrated.returncode == 0, migrated.stdout + migrated.stderr
            with admin() as session:
                assert (
                    session.execute(
                        text(
                            "SELECT row_to_json(m), row_to_json(e) FROM monitor m "
                            "JOIN schedule_epoch e ON e.monitor_id = m.id"
                        )
                    ).one()
                    == before_guard
                )
                assert session.scalar(text("SELECT count(*) FROM execution_claim")) == 0
            for sql in (
                "DELETE FROM execution_claim",
                "UPDATE execution_claim SET monitor_id=monitor_id",
                "UPDATE execution_claim SET workspace_id=workspace_id",
                "ALTER TABLE execution_claim ADD COLUMN nope int",
            ):
                with pytest.raises(DBAPIError) as rejected, runtime.begin() as session:
                    session.execute(text(sql))
                assert rejected.value.orig.sqlstate == "42501"

    try:
        initial = migrate("downgrade", "0003_workspace_access")
        assert initial.returncode == 0, initial.stderr
        seeded(database_env)
        asyncio.run(exercise())
    finally:
        result = migrate("upgrade", "head")
        assert result.returncode == 0, result.stderr
        runtime_engine.dispose()
        admin_engine.dispose()
