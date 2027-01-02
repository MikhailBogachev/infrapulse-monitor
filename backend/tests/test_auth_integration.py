import asyncio
import logging
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi import Depends
from httpx import ASGITransport, AsyncClient, Response
from infrapulse.api import create_app
from infrapulse.api.v1.auth import COOKIE, CSRF_HEADER, CSRF_VALUE, current_user
from infrapulse.api.v1.workspaces import pagination_clock
from infrapulse.auth.models import RefreshFamily
from infrapulse.auth.passwords import HASHER
from infrapulse.auth.schemas import Account
from infrapulse.config import Settings
from infrapulse.database import SCHEMA_HEAD, make_async_sessions, make_sync_sessions
from infrapulse.logging import configure_logging
from infrapulse.workspaces.pagination import CURSOR_TTL
from infrapulse.workspaces.service import WorkspaceScope
from pydantic import SecretStr
from sqlalchemy import Uuid, column, select, table, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import State
from testcontainers.core.container import DockerContainer

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
AUTH = "/api/v1/auth"
ORIGIN = "https://fixture"
TRUSTED_EDGE = "192.0.2.1"
PASSWORD = "synthetic-bootstrap-password"
OWNER = "first@example.com"
HEADERS = {"Origin": ORIGIN, CSRF_HEADER: CSRF_VALUE}


def invoke(
    env: dict[str, str], *args: str, secret_input: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", *args],
        cwd=ROOT,
        env=env,
        input=secret_input,
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.fixture(scope="module")
def auth_database(postgres: Settings) -> Settings:
    assert postgres.db_password is not None
    env = {
        "INFRAPULSE_DB_HOST": postgres.db_host,
        "INFRAPULSE_DB_USER": postgres.db_user,
        "INFRAPULSE_DB_PASSWORD": postgres.db_password.get_secret_value(),
    }
    engine, sessions = make_sync_sessions(postgres)
    try:
        with sessions.begin() as session:
            session.execute(text("DROP TABLE test_transactions"))
        for args in (("upgrade", "head"), ("check",)):
            result = invoke(env, "alembic", *args)
            assert result.returncode == 0, result.stdout + result.stderr
    finally:
        engine.dispose()
    return postgres


@pytest.fixture
def database(auth_database: Settings) -> Iterator[Settings]:
    engine, sessions = make_sync_sessions(auth_database)
    try:
        with sessions.begin() as session:
            session.execute(
                text(
                    "TRUNCATE user_account, workspace, refresh_family, refresh_token, "
                    "monitor, schedule_epoch, schedule_gap, outbox, outbox_budget, "
                    "execution_claim, check_execution"
                )
            )
            session.execute(
                text(
                    "UPDATE installation_state SET initialized_at = NULL, "
                    "bootstrap_completed = false"
                )
            )
        yield auth_database
    finally:
        engine.dispose()


@pytest.fixture
def settings(
    database: Settings,
    redis_server: DockerContainer,
    auth_config: dict[str, str | SecretStr],
    tmp_path: Path,
) -> Settings:
    return database.model_copy(
        update={
            **auth_config,
            "db_user": "infrapulse_app",
            "db_password": SecretStr("synthetic-runtime"),
            "redis_host": f"127.0.0.1:{redis_server.get_exposed_port(6379)}",
            "redis_password": SecretStr("synthetic-redis"),
            "registration_enabled": False,
            "trusted_proxy": ip_address(TRUSTED_EDGE),
            "readiness_timeout": 0.4,
            "execution_lock_dir": tmp_path,
        }
    )


def bootstrap_command(
    database_env: dict[str, str], email: str = OWNER
) -> subprocess.CompletedProcess[str]:
    return invoke(
        database_env,
        "infrapulse.auth.bootstrap",
        "--email",
        email,
        "--password-stdin",
        secret_input=PASSWORD + "\n",
    )


def seeded(database_env: dict[str, str]) -> None:
    result = bootstrap_command(database_env)
    assert result.returncode == 0, result.stderr
    assert "auth_bootstrap_completed" in result.stdout
    assert PASSWORD not in result.stdout + result.stderr


@asynccontextmanager
async def browser(
    config: Settings, clock: Callable[[], datetime] | None = None
) -> AsyncIterator[tuple[AsyncClient, State]]:
    app = create_app(config)
    if clock is not None:
        app.dependency_overrides[pagination_clock] = clock

    @app.get("/fixture/protected")
    async def protected(user: Annotated[Account, Depends(current_user)]) -> Account:
        return user

    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app, client=(TRUSTED_EDGE, 12345)),
            base_url=config.browser_origin(),
        ) as client,
    ):
        # The Redis container is private to this module. Reset buckets between scenarios.
        await app.state.cache.flushdb()
        yield client, app.state


def source(number: int, subnet: str = "198.51.100") -> dict[str, str]:
    return {"X-Forwarded-For": f"{subnet}.{number}"}


async def request(
    client: AsyncClient,
    endpoint: str,
    *,
    data: dict[str, str] | None = None,
    refresh: str = "",
    ip: int = 1,
) -> Response:
    # Explicit cookies allow independent credentials in concurrent requests.
    headers = HEADERS | source(ip) | {"Cookie": f"{COOKIE}={refresh}"}
    return await client.post(f"{AUTH}/{endpoint}", headers=headers, json=data or {})


async def login(client: AsyncClient, ip: int = 1) -> Response:
    return await request(client, "login", data={"email": OWNER, "password": PASSWORD}, ip=ip)


def problem(response: Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["code"] == code
    assert response.json()["instance"].startswith("urn:uuid:")
    assert PASSWORD not in response.text
    assert "set-cookie" not in response.headers


def cookie(response: Response, *, secure: bool = True) -> str:
    fields = response.headers["set-cookie"].lower()
    assert all(value in fields for value in ("httponly", "samesite=strict", "path=/api/v1/auth"))
    assert "domain=" not in fields
    assert ("secure" in fields) is secure
    if response.status_code == 204:
        assert "max-age=0" in fields and "expires=" in fields
        assert response.content == b""
        return ""
    assert "max-age=604800" in fields
    assert response.headers["cache-control"] == "no-store"
    value = response.cookies[COOKIE]
    assert len(value) == 43
    assert value not in response.text
    assert set(response.json()) == {"access_token", "token_type", "expires_in"}
    assert response.json()["token_type"] == "bearer" and response.json()["expires_in"] == 900
    return value


async def bearer(client: AsyncClient, access: str) -> Response:
    return await client.get("/fixture/protected", headers={"Authorization": f"Bearer {access}"})


def snapshot(database: Settings) -> tuple[int, int, bool]:
    engine, sessions = make_sync_sessions(database)
    try:
        with sessions() as session:
            return tuple(
                session.execute(
                    text("""
                SELECT (SELECT count(*) FROM user_account),
                       (SELECT count(*) FROM workspace),
                       (SELECT bootstrap_completed FROM installation_state WHERE id = 1)
            """)
                ).one()
            )
    finally:
        engine.dispose()


def test_bootstrap_one_time_runtime_role_refused_and_parallel(
    database: Settings, database_env: dict[str, str]
) -> None:
    rejected = invoke(
        database_env,
        "infrapulse.auth.bootstrap",
        "--email",
        OWNER,
        "--password-stdin",
        secret_input="short\n",
    )
    assert rejected.returncode == 1 and snapshot(database) == (0, 0, False)
    assert "short" not in rejected.stdout + rejected.stderr
    unprivileged = bootstrap_command(
        database_env
        | {
            "INFRAPULSE_DB_USER": "infrapulse_app",
            "INFRAPULSE_DB_PASSWORD": "synthetic-runtime",
        }
    )
    assert unprivileged.returncode == 1 and snapshot(database) == (0, 0, False)

    async def run() -> list[subprocess.CompletedProcess[str]]:
        return await asyncio.gather(
            asyncio.to_thread(bootstrap_command, database_env),
            asyncio.to_thread(bootstrap_command, database_env, "second@example.com"),
        )

    results = asyncio.run(run())
    assert sorted(result.returncode for result in results) == [0, 1]
    assert any("already initialized" in result.stderr for result in results)
    assert all(PASSWORD not in result.stdout + result.stderr for result in results)
    assert snapshot(database) == (1, 1, True)
    engine, sessions = make_sync_sessions(database)
    try:
        with sessions.begin() as session:
            session.execute(text("DELETE FROM workspace"))
            session.execute(text("DELETE FROM user_account"))
        assert bootstrap_command(database_env).returncode == 1
        assert snapshot(database) == (0, 0, True)
    finally:
        engine.dispose()


def test_bootstrap_and_registration_rollback_on_workspace_failure(
    database: Settings, database_env: dict[str, str], settings: Settings
) -> None:
    engine, sessions = make_sync_sessions(database)
    try:
        with sessions.begin() as session:
            session.execute(
                text("ALTER TABLE workspace ADD CONSTRAINT fixture_failure CHECK (false)")
            )
        result = bootstrap_command(database_env)
        assert result.returncode == 1 and "fixture_failure" not in result.stdout + result.stderr
        assert snapshot(database) == (0, 0, False)
        with sessions.begin() as session:
            session.execute(text("ALTER TABLE workspace DROP CONSTRAINT fixture_failure"))
        seeded(database_env)
        with sessions.begin() as session:
            session.execute(
                text("ALTER TABLE workspace ADD CONSTRAINT fixture_failure CHECK (false) NOT VALID")
            )

        async def register() -> None:
            async with browser(settings.model_copy(update={"registration_enabled": True})) as (
                client,
                state,
            ):
                result = await request(
                    client, "register", data={"email": "next@example.com", "password": PASSWORD}
                )
                problem(result, 500, "internal_server_error")
                assert "fixture_failure" not in result.text
                assert state.sessions.kw["bind"].pool.checkedout() == 0

        asyncio.run(register())
        assert snapshot(database) == (1, 1, True)
    finally:
        with sessions.begin() as session:
            session.execute(text("ALTER TABLE workspace DROP CONSTRAINT IF EXISTS fixture_failure"))
        engine.dispose()


def test_registration_policy_conflicts_and_database_ownership(
    database: Settings, database_env: dict[str, str], settings: Settings
) -> None:
    enabled = settings.model_copy(update={"registration_enabled": True})
    signup = {"email": "  A.B+TAG@Example.com ", "password": PASSWORD}

    async def availability(config: Settings) -> None:
        async with browser(config) as (client, _):
            status = await client.get(f"{AUTH}/registration")
            assert status.status_code == 200 and status.json() == {"enabled": False}
            problem(await request(client, "register", data=signup), 403, "registration_disabled")

    asyncio.run(availability(enabled))
    seeded(database_env)
    asyncio.run(availability(settings))

    async def open_registration() -> None:
        async with browser(enabled) as (client, _):
            assert (await client.get(f"{AUTH}/registration")).json() == {"enabled": True}
            invalid = await request(client, "register", data=signup | {"email": "invalid"})
            problem(invalid, 422, "validation_error")
            invalid = await request(client, "register", data=signup | {"password": "short"})
            problem(invalid, 422, "validation_error")
            results = await asyncio.gather(
                request(client, "register", data=signup, ip=1),
                request(client, "register", data=signup | {"email": "a.b+tag@example.com"}, ip=2),
            )
            conflict, success = sorted(results, key=lambda response: -response.status_code)
            problem(conflict, 409, "account_conflict")
            assert success.status_code == 201 and "set-cookie" not in success.headers
            account = success.json()
            assert set(account) == {"id", "email", "created_at"}
            assert account["email"] == "a.b+tag@example.com"

    asyncio.run(open_registration())
    asyncio.run(availability(settings))
    assert snapshot(database) == (2, 2, True)
    engine, sessions = make_sync_sessions(database)
    try:
        with sessions() as session:
            rows = session.execute(
                text("""
                SELECT email, password_hash
                FROM user_account JOIN workspace ON owner_user_id = user_account.id
                ORDER BY email
            """)
            ).all()
            assert [row.email for row in rows] == ["a.b+tag@example.com", OWNER]
            assert all(HASHER.verify(row.password_hash, PASSWORD) for row in rows)
            assert all(PASSWORD not in row.password_hash for row in rows)
    finally:
        engine.dispose()


def test_login_refresh_reuse_logout_dependency_and_secret_safe_diagnostics(
    database: Settings,
    database_env: dict[str, str],
    settings: Settings,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(database_env)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", root.handlers.copy())
    monkeypatch.setattr(root, "level", root.level)
    configure_logging("INFO")

    async def exercise() -> list[str]:
        async with browser(settings) as (client, state):
            bad = await request(client, "login", data={"email": OWNER, "password": "incorrect"})
            unknown = await request(
                client, "login", data={"email": "unknown@example.com", "password": "incorrect"}
            )
            problem(bad, 401, "invalid_credentials")
            problem(unknown, 401, "invalid_credentials")
            assert bad.json()["detail"] == unknown.json()["detail"]
            for headers in (
                {},
                {"Authorization": "Basic synthetic"},
                {"Authorization": "Bearer malformed"},
            ):
                result = await client.get("/fixture/protected", headers=headers)
                problem(result, 401, "invalid_access_token")
                assert result.headers["www-authenticate"] == "Bearer"
            first = await login(client)
            assert first.status_code == 200
            original = cookie(first)
            access = first.json()["access_token"]
            authenticated = await bearer(client, access)
            assert authenticated.json()["email"] == OWNER
            assert set(authenticated.json()) == {"id", "email", "created_at"}
            assert authenticated.headers["cache-control"] == "no-store"
            assert (
                await client.get("/fixture/protected", headers={"Cookie": f"{COOKIE}={original}"})
            ).status_code == 401
            tokens = state.authentication.tokens
            claims = jwt.decode(access, options={"verify_signature": False})
            expired = tokens.issue_access(
                UUID(claims["sub"]), UUID(claims["sid"]), datetime.now(UTC) - timedelta(minutes=16)
            )
            for rejected in (
                expired,
                tokens.issue_access(uuid4(), UUID(claims["sid"]), datetime.now(UTC)),
                jwt.encode(claims, None, "none", {"kid": tokens.keys.active}),
                jwt.encode(claims, bytes(range(32, 64)), "HS256", {"kid": tokens.keys.active}),
            ):
                problem(await bearer(client, rejected), 401, "invalid_access_token")

            class AdvancedClock(datetime):
                @classmethod
                def now(cls, tz: tzinfo | None = None) -> datetime:
                    return datetime.fromtimestamp(claims["exp"] + 1, tz)

            monkeypatch.setattr("infrapulse.api.v1.auth.datetime", AdvancedClock)
            monkeypatch.setattr("infrapulse.auth.service.datetime", AdvancedClock)
            problem(await bearer(client, access), 401, "invalid_access_token")
            second = await request(client, "refresh", refresh=original)
            assert second.status_code == 200
            successor = cookie(second)
            assert successor != original
            newer_access = second.json()["access_token"]
            assert newer_access != access
            renewed = await bearer(client, newer_access)
            assert renewed.status_code == 200 and renewed.json()["email"] == OWNER
            # Replaying the committed predecessor revokes the family.
            reuse = await request(client, "refresh", refresh=original)
            problem(reuse, 401, "invalid_refresh_token")
            problem(
                await request(client, "refresh", refresh=successor), 401, "invalid_refresh_token"
            )
            problem(await bearer(client, newer_access), 401, "invalid_access_token")
            again = await login(client, ip=2)
            fresh = cookie(again)
            assert fresh != successor
            for value in (fresh, fresh, "", "Z" * 43):
                logout = await request(client, "logout", refresh=value)
                assert logout.status_code == 204 and logout.headers["cache-control"] == "no-store"
                cookie(logout)
            problem(await request(client, "refresh", refresh=fresh), 401, "invalid_refresh_token")
            problem(await bearer(client, again.json()["access_token"]), 401, "invalid_access_token")
            await client.get(f"{AUTH}/registration?credential=synthetic-query-marker")
            rejects = await request(
                client,
                "register",
                data={"email": "invalid", "password": PASSWORD, PASSWORD: PASSWORD},
            )
            problem(rejects, 422, "validation_error")
            async with state.sessions() as observer:
                records = (
                    await observer.execute(
                        text("""
                    SELECT digest, expires_at - issued_at AS duration, consumed_at, revoke_reason
                    FROM refresh_token JOIN refresh_family ON refresh_family.id = family_id
                """)
                    )
                ).all()
                assert {row.revoke_reason for row in records} == {"reuse", "logout"}
                assert (
                    len(records) == 3 and sum(row.consumed_at is not None for row in records) == 1
                )
                assert all(
                    row.duration == timedelta(days=7) and len(row.digest) == 32 for row in records
                )
                assert {tokens.refresh_digest(v) for v in (original, successor, fresh)} == {
                    row.digest for row in records
                }
            assert state.sessions.kw["bind"].pool.checkedout() == 0
            return [original, successor, fresh, access, newer_access, reuse.json()["instance"][9:]]

    original, successor, fresh, access, newer_access, request_id = asyncio.run(exercise())
    output = capsys.readouterr()
    logs = output.out + output.err
    for secret in (
        original,
        successor,
        fresh,
        access,
        newer_access,
        PASSWORD,
        "synthetic-query-marker",
    ):
        assert secret not in logs
    assert '"event": "auth_refresh_reuse"' in logs and request_id in logs


def test_expired_unknown_refresh_and_login_persistence_failure(
    database: Settings,
    database_env: dict[str, str],
    settings: Settings,
) -> None:
    seeded(database_env)
    engine, sessions = make_sync_sessions(database)
    try:

        async def exercise() -> None:
            async with browser(settings) as (client, state):
                signed = await login(client)
                value = cookie(signed)
                with sessions.begin() as admin:
                    admin.execute(
                        text("""
                        UPDATE refresh_token SET issued_at = now() - interval '8 days',
                                                expires_at = now() - interval '1 day'
                    """)
                    )
                for candidate in (value, "A" * 43, "", "malformed"):
                    problem(
                        await request(client, "refresh", refresh=candidate),
                        401,
                        "invalid_refresh_token",
                    )
                with sessions.begin() as admin:
                    admin.execute(
                        text("""
                        ALTER TABLE refresh_token ADD CONSTRAINT fixture_session_failure
                        CHECK (false) NOT VALID
                    """)
                    )
                failed = await login(client, ip=2)
                problem(failed, 500, "internal_server_error")
                assert "fixture_session_failure" not in failed.text
                async with state.sessions() as observer:
                    assert await observer.scalar(text("SELECT count(*) FROM refresh_family")) == 1
                assert state.sessions.kw["bind"].pool.checkedout() == 0

        asyncio.run(exercise())
    finally:
        with sessions.begin() as session:
            session.execute(
                text("ALTER TABLE refresh_token DROP CONSTRAINT IF EXISTS fixture_session_failure")
            )
        engine.dispose()


@pytest.mark.parametrize("second_operation", ["refresh", "logout"])
def test_concurrent_refresh_and_revocation_in_postgresql(
    database: Settings, database_env: dict[str, str], settings: Settings, second_operation: str
) -> None:
    seeded(database_env)

    async def race() -> None:
        engine, sessions = make_async_sessions(database)
        try:
            async with browser(settings) as (client, state):
                original = cookie(await login(client))
                async with sessions() as blocker, blocker.begin():
                    await blocker.execute(text("SELECT id FROM refresh_family FOR UPDATE"))
                    contenders = [
                        asyncio.create_task(request(client, operation, refresh=original, ip=ip))
                        for ip, operation in enumerate(("refresh", second_operation), 1)
                    ]
                    try:
                        # Both requests must use distinct connections and wait on the family lock.
                        async with asyncio.timeout(5):
                            while True:
                                async with sessions() as observer:
                                    waiting = await observer.scalar(
                                        text("""
                                        SELECT count(DISTINCT pid) FROM pg_stat_activity
                                        WHERE datname = current_database()
                                                  AND usename = 'infrapulse_app'
                                          AND wait_event_type = 'Lock' AND query LIKE '%FOR UPDATE%'
                                    """)
                                    )
                                if waiting == 2:
                                    break
                                await asyncio.sleep(0.01)
                    except BaseException:
                        for task in contenders:
                            task.cancel()
                        await asyncio.gather(*contenders, return_exceptions=True)
                        raise
                responses = await asyncio.gather(*contenders)
                statuses = sorted(result.status_code for result in responses)
                if second_operation == "refresh":
                    assert statuses == [200, 401]
                else:
                    assert statuses in ([200, 204], [204, 401])
                responses_with_new_token = [
                    response for response in responses if response.status_code == 200
                ]
                for response in responses_with_new_token:
                    problem(
                        await request(client, "refresh", refresh=cookie(response)),
                        401,
                        "invalid_refresh_token",
                    )
                    problem(
                        await bearer(client, response.json()["access_token"]),
                        401,
                        "invalid_access_token",
                    )
                async with state.sessions() as observer:
                    family = (
                        await observer.execute(
                            text("""
                        SELECT current_generation, revoke_reason FROM refresh_family
                    """)
                        )
                    ).one()
                    tokens = (
                        await observer.execute(
                            text("""
                        SELECT generation, consumed_at FROM refresh_token ORDER BY generation
                    """)
                        )
                    ).all()
                    assert family.revoke_reason == (
                        "reuse" if second_operation == "refresh" else "logout"
                    )
                    assert (
                        len(tokens)
                        == family.current_generation
                        == 1 + len(responses_with_new_token)
                    )
                    assert sum(row.consumed_at is not None for row in tokens) == len(
                        responses_with_new_token
                    )
        finally:
            await engine.dispose()

    asyncio.run(race())


def test_auth_schema_privileges_and_constraints(database: Settings, settings: Settings) -> None:
    engine, sessions = make_sync_sessions(settings)
    try:
        with sessions() as session:
            permissions = session.execute(
                text("""
                SELECT has_schema_privilege('public', 'CREATE'),
                       has_table_privilege('installation_state', 'UPDATE'),
                       has_table_privilege('workspace', 'INSERT'),
                       has_table_privilege('user_account', 'DELETE'),
                       has_column_privilege('refresh_family', 'revoked_at', 'UPDATE'),
                       has_column_privilege('refresh_family', 'user_id', 'UPDATE')
            """)
            ).one()
        assert tuple(permissions) == (False, False, True, False, True, False)
        with pytest.raises(DBAPIError) as fk, sessions.begin() as session:
            session.execute(
                text("INSERT INTO workspace VALUES (:id, :owner, 'fixture', now(), now())"),
                {"id": uuid4(), "owner": uuid4()},
            )
        assert fk.value.orig.sqlstate == "23503"
    finally:
        engine.dispose()


def test_initialized_schema_refuses_downgrade(
    database: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)
    downgrade = invoke(database_env, "alembic", "downgrade", "0001_foundation")
    assert downgrade.returncode != 0
    assert snapshot(database) == (1, 1, True)
    assert SCHEMA_HEAD in invoke(database_env, "alembic", "current").stdout


@pytest.mark.parametrize("operation", ["login", "refresh", "logout"])
def test_locked_auth_write(
    database: Settings, database_env: dict[str, str], settings: Settings, operation: str
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        engine, sessions = make_async_sessions(database)
        try:
            async with browser(settings) as (client, state):
                original = cookie(await login(client))

                async def attempt() -> Response:
                    if operation == "login":
                        return await login(client)
                    return await request(client, operation, refresh=original)

                locks = {
                    "login": "SELECT id FROM user_account FOR UPDATE",
                    "refresh": "SELECT generation FROM refresh_token FOR UPDATE",
                    "logout": "SELECT id FROM refresh_family FOR UPDATE",
                }
                async with sessions.begin() as blocker:
                    (await blocker.execute(text(locks[operation]))).one()
                    start = asyncio.get_running_loop().time()
                    async with asyncio.timeout(3):
                        result = await attempt()
                    elapsed = asyncio.get_running_loop().time() - start
                    print(f"{operation} lock response: {elapsed:.3f}s")
                    assert 0.6 <= elapsed < 1.25
                    problem(result, 503, "dependency_unavailable")
                    assert result.json()["status"] == 503
                    assert state.sessions.kw["bind"].pool.checkedout() == 0
                    assert (
                        await blocker.execute(
                            text("SELECT current_generation, revoked_at FROM refresh_family")
                        )
                    ).one() == (1, None)
                    assert (
                        await blocker.execute(
                            text("SELECT generation, consumed_at FROM refresh_token")
                        )
                    ).one() == (1, None)
                assert (await attempt()).status_code == (204 if operation == "logout" else 200)
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize("delays", [(3.0,), (0.7, 0.7)])
def test_auth_statement_and_transaction_deadlines(
    settings: Settings,
    database_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    delays: tuple[float, ...],
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings) as (client, state):
            original = cookie(await login(client))
            service = state.authentication
            lock = service.lock_family

            async def slow_lock(session: AsyncSession, digest: bytes) -> RefreshFamily | None:
                family = await lock(session, digest)
                for delay in delays:
                    await session.execute(text("SELECT pg_sleep(:delay)"), {"delay": delay})
                return family

            with monkeypatch.context() as patch:
                patch.setattr(service, "lock_family", slow_lock)
                start = asyncio.get_running_loop().time()
                result = await request(client, "refresh", refresh=original)
                elapsed = asyncio.get_running_loop().time() - start
                print(f"{len(delays)} delayed statements: {elapsed:.3f}s")
                problem(result, 503, "dependency_unavailable")
                assert 0.9 <= elapsed < 2
                assert state.sessions.kw["bind"].pool.checkedout() == 0
            assert (await request(client, "refresh", refresh=original)).status_code == 200

    asyncio.run(exercise())


SELF = "/api/v1/users/me"
WORKSPACES = "/api/v1/workspaces"
OTHER = "second@example.com"


def access_headers(response: Response) -> dict[str, str]:
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def register_second(client: AsyncClient) -> None:
    result = await request(client, "register", data={"email": OTHER, "password": PASSWORD})
    assert result.status_code == 201


async def login_second(client: AsyncClient) -> Response:
    return await request(client, "login", data={"email": OTHER, "password": PASSWORD}, ip=2)


def test_current_account_session_lifecycle(
    settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings) as (client, state):
            signed_in = await login(client)
            refresh = cookie(signed_in)
            access = access_headers(signed_in)
            account = await client.get(SELF, headers=access, params={"user_id": str(uuid4())})
            assert account.status_code == 200 and account.json()["email"] == OWNER
            assert set(account.json()) == {"id", "email", "created_at"}
            assert account.headers["cache-control"] == "no-store"
            assert datetime.fromisoformat(account.json()["created_at"]).utcoffset() == timedelta(0)
            claims = jwt.decode(
                signed_in.json()["access_token"], options={"verify_signature": False}
            )
            expired = state.authentication.tokens.issue_access(
                UUID(claims["sub"]), UUID(claims["sid"]), datetime.now(UTC) - timedelta(minutes=16)
            )
            for headers in (
                {},
                {"Authorization": "Bearer synthetic-invalid-jwt"},
                {"Authorization": f"Bearer {expired}"},
                {"Cookie": f"{COOKIE}={refresh}"},
            ):
                denied = await client.get(SELF, headers=headers)
                problem(denied, 401, "invalid_access_token")
                assert denied.headers["www-authenticate"] == "Bearer"
            workspace = (await client.get(WORKSPACES, headers=access)).json()["items"][0]
            renewed = await request(client, "refresh", refresh=refresh)
            renewed_headers = access_headers(renewed)
            assert (await client.get(SELF, headers=renewed_headers)).json() == account.json()
            problem(await request(client, "refresh", refresh=refresh), 401, "invalid_refresh_token")
            for path in (SELF, WORKSPACES, f"{WORKSPACES}/{workspace['id']}"):
                denied = await client.get(path, headers=renewed_headers)
                problem(denied, 401, "invalid_access_token")
                assert denied.headers["www-authenticate"] == "Bearer"
            denied_patch = await client.patch(
                f"{WORKSPACES}/{workspace['id']}", headers=renewed_headers, json={"name": "Revoked"}
            )
            problem(denied_patch, 401, "invalid_access_token")

    asyncio.run(exercise())


def test_workspace_owner_matrix_and_scoped_child_query(
    database: Settings, settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)
    engine, sessions = make_async_sessions(database)

    async def exercise() -> None:
        try:
            async with browser(settings.model_copy(update={"registration_enabled": True})) as (
                client,
                _,
            ):
                await register_second(client)
                headers_a = access_headers(await login(client))
                headers_b = access_headers(await login_second(client))
                records = []
                for headers in (headers_a, headers_b):
                    account = (await client.get(SELF, headers=headers)).json()
                    response = await client.get(WORKSPACES, headers=headers)
                    assert (
                        response.status_code == 200
                        and response.headers["cache-control"] == "no-store"
                    )
                    page = response.json()
                    assert page["next_cursor"] is None and len(page["items"]) == 1
                    workspace = page["items"][0]
                    assert set(workspace) == {"id", "name", "created_at", "updated_at"}
                    records.append((UUID(account["id"]), workspace))
                for index, headers in enumerate((headers_a, headers_b)):
                    owner, workspace = records[index]
                    _, foreign = records[1 - index]
                    own_path = f"{WORKSPACES}/{workspace['id']}"
                    foreign_path = f"{WORKSPACES}/{foreign['id']}"
                    missing_path = f"{WORKSPACES}/{uuid4()}"
                    own = await client.get(own_path, headers=headers)
                    assert own.status_code == 200 and own.json() == workspace
                    for method in ("GET", "PATCH"):
                        extra = {"json": {"name": "Unauthorized"}} if method == "PATCH" else {}
                        foreign_response = await client.request(
                            method, foreign_path, headers=headers, **extra
                        )
                        absent_response = await client.request(
                            method, missing_path, headers=headers, **extra
                        )
                        for result in (foreign_response, absent_response):
                            problem(result, 404, "workspace_not_found")
                            UUID(result.json()["instance"].removeprefix("urn:uuid:"))
                        assert {
                            key: value
                            for key, value in foreign_response.json().items()
                            if key != "instance"
                        } == {
                            key: value
                            for key, value in absent_response.json().items()
                            if key != "instance"
                        }
                    async with sessions() as observer:
                        persisted = (
                            await observer.execute(
                                text("SELECT name, owner_user_id FROM workspace WHERE id = :id"),
                                {"id": foreign["id"]},
                            )
                        ).one()
                        assert persisted == (foreign["name"], records[1 - index][0])
                    rename = await client.patch(
                        own_path, headers=headers, json={"name": f"Owner {index}"}
                    )
                    assert rename.status_code == 200 and rename.json()["name"] == f"Owner {index}"
                    assert rename.json()["created_at"] == workspace["created_at"]
                    assert datetime.fromisoformat(
                        rename.json()["updated_at"]
                    ) > datetime.fromisoformat(workspace["updated_at"])
                    assert (
                        await client.patch(
                            own_path, headers=headers, json={"name": f"Owner {index}"}
                        )
                    ).json() == rename.json()
                    async with sessions.begin() as observer:
                        row = (
                            await observer.execute(
                                text(
                                    "SELECT name, owner_user_id, created_at, updated_at "
                                    "FROM workspace WHERE id = :id"
                                ),
                                {"id": workspace["id"]},
                            )
                        ).one()
                        assert row == (
                            f"Owner {index}",
                            owner,
                            datetime.fromisoformat(workspace["created_at"]),
                            datetime.fromisoformat(rename.json()["updated_at"]),
                        )
                        records[index] = (owner, rename.json())
                        child = table(
                            "fixture_child", column("id", Uuid), column("workspace_id", Uuid)
                        )
                        own_child, foreign_child = uuid4(), uuid4()
                        await observer.execute(
                            text(
                                "CREATE TEMP TABLE fixture_child (id uuid, workspace_id uuid) "
                                "ON COMMIT DROP"
                            )
                        )
                        await observer.execute(
                            child.insert(),
                            [
                                {"id": own_child, "workspace_id": UUID(workspace["id"])},
                                {"id": foreign_child, "workspace_id": UUID(foreign["id"])},
                            ],
                        )
                        for child_id, expected in ((own_child, own_child), (foreign_child, None)):
                            query = select(child.c.id).where(
                                child.c.id == child_id,
                                WorkspaceScope(owner).owns(child.c.workspace_id),
                            )
                            assert await observer.scalar(query) == expected
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_workspace_validation_leaves_settings_and_name_intact(
    settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings) as (client, _):
            headers = access_headers(await login(client))
            workspace = (await client.get(WORKSPACES, headers=headers)).json()["items"][0]
            path = f"{WORKSPACES}/{workspace['id']}"
            for method in ("GET", "PATCH"):
                result = await client.request(
                    method, f"{WORKSPACES}/invalid-uuid", headers=headers, json={"name": "Valid"}
                )
                problem(result, 422, "validation_error")
                assert result.json()["errors"][0]["field"] == "path.id"
            malicious_key = "synthetic-private-name-marker"
            for body in (
                {},
                {"name": ""},
                {"name": " \t"},
                {"name": 42},
                {"name": None},
                {"name": "Valid", malicious_key: malicious_key},
                {"name": "Valid", "owner_user_id": str(uuid4())},
                {"name": "Valid", "id": str(uuid4())},
                {"name": "Valid", "created_at": workspace["created_at"]},
                {"name": "Valid", "updated_at": workspace["updated_at"]},
                {"name": "Valid", "registration_enabled": True},
                {"name": "Valid", "network_policy": {}},
            ):
                result = await client.patch(path, headers=headers, json=body)
                problem(result, 422, "validation_error")
                assert malicious_key not in result.text
            assert (await client.get(path, headers=headers)).json() == workspace
            assert (await client.get(f"{AUTH}/registration")).json() == {"enabled": False}

    asyncio.run(exercise())


def test_workspace_pagination(
    database: Settings, settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)
    now = datetime.now(UTC)
    engine, sessions = make_async_sessions(database)

    async def exercise() -> None:
        nonlocal now
        try:
            async with browser(
                settings.model_copy(update={"registration_enabled": True}), clock=lambda: now
            ) as (client, _):
                await register_second(client)
                headers = access_headers(await login(client))
                foreign = access_headers(await login_second(client))
                owner = (await client.get(SELF, headers=headers)).json()["id"]
                ids = [UUID(int=index * 10) for index in range(1, 106)]
                async with sessions.begin() as session:
                    await session.execute(
                        text("DELETE FROM workspace WHERE owner_user_id = :owner"), {"owner": owner}
                    )
                empty = await client.get(WORKSPACES, headers=headers)
                assert empty.status_code == 200 and empty.json() == {
                    "items": [],
                    "next_cursor": None,
                }

                async with sessions.begin() as session:
                    await session.execute(
                        text(
                            "INSERT INTO workspace VALUES "
                            "(:id, :owner, 'fixture', :created, :created)"
                        ),
                        [
                            {
                                "id": workspace_id,
                                "owner": owner,
                                "created": now - timedelta(seconds=1),
                            }
                            for workspace_id in reversed(ids)
                        ],
                    )
                default_page = (await client.get(WORKSPACES, headers=headers)).json()
                assert [item["id"] for item in default_page["items"]] == list(map(str, ids[:50]))
                maximum = (
                    await client.get(WORKSPACES, headers=headers, params={"limit": 100})
                ).json()
                assert [item["id"] for item in maximum["items"]] == list(map(str, ids[:100]))
                final = (
                    await client.get(
                        WORKSPACES, headers=headers, params={"cursor": maximum["next_cursor"]}
                    )
                ).json()
                assert [item["id"] for item in final["items"]] == list(map(str, ids[100:]))
                assert final["next_cursor"] is None
                for invalid_limit in (0, 101, "bad"):
                    problem(
                        await client.get(
                            WORKSPACES, headers=headers, params={"limit": invalid_limit}
                        ),
                        422,
                        "validation_error",
                    )

                first = (await client.get(WORKSPACES, headers=headers, params={"limit": 1})).json()
                token = first["next_cursor"]
                assert [item["id"] for item in first["items"]] == [str(ids[0])]
                for auth, invalid in ((foreign, token), (headers, ""), (headers, token + "x")):
                    rejected = await client.get(
                        WORKSPACES, headers=auth, params={"cursor": invalid}
                    )
                    problem(rejected, 400, "invalid_cursor")
                    assert token not in rejected.text
                now += timedelta(seconds=1)
                new_id = UUID(int=15)
                async with sessions.begin() as session:
                    await session.execute(
                        text(
                            "INSERT INTO workspace VALUES (:id, :owner, 'new', :created, :created)"
                        ),
                        {"id": new_id, "owner": owner, "created": now},
                    )
                fresh = (await client.get(WORKSPACES, headers=headers, params={"limit": 2})).json()
                assert [item["id"] for item in fresh["items"]] == [str(ids[0]), str(new_id)]
                remaining = []
                current = token
                while current:
                    page = (
                        await client.get(
                            WORKSPACES, headers=headers, params={"limit": 23, "cursor": current}
                        )
                    ).json()
                    remaining.extend(item["id"] for item in page["items"])
                    current = page["next_cursor"]
                assert remaining == list(map(str, ids[1:]))
                async with sessions.begin() as session:
                    await session.execute(
                        text("DELETE FROM workspace WHERE owner_user_id = :owner AND id > :first"),
                        {"owner": owner, "first": ids[0]},
                    )
                assert (
                    await client.get(WORKSPACES, headers=headers, params={"cursor": token})
                ).json() == {"items": [], "next_cursor": None}
                now += CURSOR_TTL
                problem(
                    await client.get(WORKSPACES, headers=headers, params={"cursor": token}),
                    400,
                    "invalid_cursor",
                )
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_workspace_rename_concurrency_timeout_and_cancellation(
    database: Settings, settings: Settings, database_env: dict[str, str]
) -> None:
    seeded(database_env)
    engine, sessions = make_async_sessions(database)

    async def exercise() -> None:
        try:
            async with browser(settings) as (client, state):
                headers = access_headers(await login(client))
                original = (await client.get(WORKSPACES, headers=headers)).json()["items"][0]
                path = f"{WORKSPACES}/{original['id']}"
                pool = state.sessions.kw["bind"].pool
                async with sessions.begin() as blocker:
                    await blocker.execute(text("SELECT id FROM workspace FOR UPDATE"))
                    started = asyncio.get_running_loop().time()
                    result = await client.patch(path, headers=headers, json={"name": "Timeout"})
                    elapsed = asyncio.get_running_loop().time() - started
                    problem(result, 503, "dependency_unavailable")
                    assert 0.6 <= elapsed < 1.8
                    assert pool.checkedout() == 0
                    assert (await client.get(path, headers=headers)).json() == original

                    pending = asyncio.create_task(
                        client.patch(path, headers=headers, json={"name": "Cancelled"})
                    )
                    async with sessions() as observer, asyncio.timeout(0.55):
                        while not await observer.scalar(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE usename = 'infrapulse_app' AND wait_event_type = 'Lock')"
                            )
                        ):
                            await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                            await asyncio.sleep(0.01)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    assert pool.checkedout() == 0
                assert (await client.get(path, headers=headers)).json() == original

                first, second = await asyncio.gather(
                    client.patch(path, headers=headers, json={"name": "Race A"}),
                    client.patch(path, headers=headers, json={"name": "Race B"}),
                )
                assert first.status_code == second.status_code == 200
                assert {first.json()["name"], second.json()["name"]} == {"Race A", "Race B"}
                assert (
                    first.json()["created_at"]
                    == second.json()["created_at"]
                    == original["created_at"]
                )
                earlier, later = sorted(
                    (first.json(), second.json()),
                    key=lambda row: datetime.fromisoformat(row["updated_at"]),
                )
                assert (
                    datetime.fromisoformat(original["updated_at"])
                    < datetime.fromisoformat(earlier["updated_at"])
                    < datetime.fromisoformat(later["updated_at"])
                )
                assert (await client.get(path, headers=headers)).json() == later
                assert pool.checkedout() == 0
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_workspace_rename_commit_failure_rolls_back(
    database: Settings,
    settings: Settings,
    database_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seeded(database_env)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", root.handlers.copy())
    monkeypatch.setattr(root, "level", root.level)
    configure_logging("INFO")
    engine, sessions = make_async_sessions(database)
    private_name = "synthetic-private-workspace-name"
    private_db_error = "synthetic-private-postgres-error"
    private_cursor = "synthetic-private-workspace-cursor"

    async def exercise() -> None:
        try:
            async with browser(settings) as (client, state):
                issued = await login(client)
                headers = access_headers(issued)
                refresh = cookie(issued)
                account = (await client.get(SELF, headers=headers)).json()
                workspace = (await client.get(WORKSPACES, headers=headers)).json()["items"][0]
                path = f"{WORKSPACES}/{workspace['id']}"
                async with sessions.begin() as session:
                    await session.execute(
                        text(f"""
                            CREATE FUNCTION fixture_workspace_failure() RETURNS trigger
                            LANGUAGE plpgsql AS $$
                            BEGIN
                                RAISE EXCEPTION '{private_db_error}' USING ERRCODE = '23514';
                            END
                            $$
                        """)
                    )
                    await session.execute(
                        text("""
                            CREATE CONSTRAINT TRIGGER fixture_workspace_failure
                            AFTER UPDATE ON workspace DEFERRABLE INITIALLY DEFERRED
                            FOR EACH ROW EXECUTE FUNCTION fixture_workspace_failure()
                        """)
                    )
                try:
                    failed = await client.patch(path, headers=headers, json={"name": private_name})
                    problem(failed, 500, "internal_server_error")
                    rejected = await client.get(
                        WORKSPACES, headers=headers, params={"cursor": private_cursor}
                    )
                    problem(rejected, 400, "invalid_cursor")
                    raw_cursor = state.workspace_pagination.issue(
                        UUID(account["id"]), datetime.now(UTC), UUID(int=0)
                    )
                    continued = await client.get(
                        WORKSPACES, headers=headers, params={"cursor": raw_cursor}
                    )
                    assert continued.status_code == 200
                    logs = capsys.readouterr().out
                    for response in (failed, rejected):
                        request_id = response.json()["instance"].removeprefix("urn:uuid:")
                        UUID(request_id)
                        assert request_id in logs
                    for marker in (
                        private_name,
                        private_db_error,
                        private_cursor,
                        raw_cursor,
                        raw_cursor.split(".")[1],
                        refresh,
                        headers["Authorization"].removeprefix("Bearer "),
                    ):
                        assert marker not in logs + failed.text + rejected.text
                    assert state.sessions.kw["bind"].pool.checkedout() == 0
                    assert (await client.get(path, headers=headers)).json() == workspace
                finally:
                    async with sessions.begin() as session:
                        await session.execute(
                            text("DROP TRIGGER fixture_workspace_failure ON workspace")
                        )
                        await session.execute(text("DROP FUNCTION fixture_workspace_failure()"))
                assert (
                    await client.patch(path, headers=headers, json={"name": "Recovered"})
                ).status_code == 200
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_workspace_protected_rate_and_redis_failure(
    settings: Settings, database_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(database_env)

    async def exercise() -> None:
        async with browser(settings) as (client, state):
            headers = access_headers(await login(client))
            account = (await client.get(SELF, headers=headers)).json()
            workspace = (await client.get(WORKSPACES, headers=headers)).json()["items"][0]
            path = f"{WORKSPACES}/{workspace['id']}"
            rate_key = f"infrapulse:auth:protected:user:{account['id']}"
            calls = 0
            redis_eval = state.cache.eval

            async def count_rate(*args: object) -> int:
                nonlocal calls
                calls += 1
                return await redis_eval(*args)

            with monkeypatch.context() as patch:
                patch.setattr(state.cache, "eval", count_rate)
                for method, route in (
                    ("GET", SELF),
                    ("GET", WORKSPACES),
                    ("GET", path),
                    ("PATCH", path),
                ):
                    result = await client.request(
                        method, route, headers=headers, json={"name": workspace["name"]}
                    )
                    assert result.status_code == 200
                assert calls == 4

            seconds, _ = await state.cache.time()
            await state.cache.hset(rate_key, mapping={"tokens": 0, "at": (seconds + 60) * 1000})
            denied = await client.patch(path, headers=headers, json={"name": "Throttled"})
            problem(denied, 429, "rate_limit_exceeded")
            assert int(denied.headers["retry-after"]) >= 1
            await state.cache.delete(rate_key)

            async def stalled_redis(*args: object) -> int:
                assert state.sessions.kw["bind"].pool.checkedout() == 0
                await asyncio.Event().wait()
                raise AssertionError("The Redis call should time out")

            with monkeypatch.context() as patch:
                patch.setattr(state.cache, "eval", stalled_redis)
                started = asyncio.get_running_loop().time()
                unavailable = await client.patch(
                    path, headers=headers, json={"name": "Unavailable"}
                )
                elapsed = asyncio.get_running_loop().time() - started
            problem(unavailable, 503, "dependency_unavailable")
            assert settings.readiness_timeout <= elapsed < 1.5
            assert state.sessions.kw["bind"].pool.checkedout() == 0
            assert (await client.get(path, headers=headers)).json() == workspace
            assert (
                await client.patch(path, headers=headers, json={"name": "Recovered"})
            ).status_code == 200

    asyncio.run(exercise())


def test_workspace_grants_upgrade_downgrade_and_existing_sessions(
    database: Settings, settings: Settings, database_env: dict[str, str]
) -> None:
    prior = "0002_authentication"
    admin_engine, admin = make_sync_sessions(database)
    runtime_engine, runtime = make_sync_sessions(settings)

    def migration(*args: str) -> str:
        result = invoke(database_env, "alembic", *args)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def snapshot_tables() -> dict[str, list[str]]:
        with admin() as session:
            return {
                name: session.scalars(
                    text(f"SELECT CAST(row_to_json(record) AS text) FROM {name} record ORDER BY 1")
                ).all()
                for name in ("user_account", "workspace", "refresh_family", "refresh_token")
            }

    def assert_forbidden(sql: str, code: str = "42501") -> None:
        with pytest.raises(DBAPIError) as rejected, runtime.begin() as session:
            session.execute(text(sql))
        assert rejected.value.orig.sqlstate == code

    async def exercise() -> None:
        async with browser(settings.model_copy(update={"registration_enabled": True})) as (
            client,
            _,
        ):
            await register_second(client)
            issued = await login(client)
            existing_headers, refresh = access_headers(issued), cookie(issued)
            before = snapshot_tables()
            assert [len(before[name]) for name in before] == [2, 2, 1, 1]

            assert_forbidden("SELECT id FROM workspace")
            assert_forbidden("UPDATE workspace SET name = 'forbidden'")
            assert migration("heads").splitlines() == [f"{SCHEMA_HEAD} (head)"]
            migration("upgrade", "head")
            migration("upgrade", "head")
            assert "No new upgrade operations detected" in migration("check")
            assert snapshot_tables() == before

            with runtime.begin() as session:
                assert (
                    session.execute(
                        text(
                            "SELECT id, owner_user_id, name, created_at, updated_at FROM workspace"
                        )
                    ).rowcount
                    == 2
                )
                assert (
                    session.execute(
                        text(
                            "UPDATE workspace SET name = 'Allowed', updated_at = clock_timestamp()"
                        )
                    ).rowcount
                    == 2
                )
                session.rollback()
            for statement in (
                "UPDATE workspace SET owner_user_id = owner_user_id",
                "UPDATE workspace SET id = id",
                "UPDATE workspace SET created_at = created_at",
                "DELETE FROM workspace",
                "CREATE TABLE forbidden (id integer)",
                "ALTER TABLE workspace ADD COLUMN forbidden integer",
            ):
                assert_forbidden(statement)

            migration("downgrade", prior)
            assert prior in migration("current")
            assert_forbidden("SELECT id FROM workspace")
            assert_forbidden("UPDATE workspace SET updated_at = now()")
            assert snapshot_tables() == before
            migration("upgrade", "head")
            assert snapshot_tables() == before

            assert (await client.get(SELF, headers=existing_headers)).status_code == 200
            renewed = await request(client, "refresh", refresh=refresh)
            assert (
                await client.get(WORKSPACES, headers=access_headers(renewed))
            ).status_code == 200
            result = await request(
                client,
                "register",
                data={"email": "after-upgrade@example.com", "password": PASSWORD},
                ip=3,
            )
            assert result.status_code == 201
            assert (await login_second(client)).status_code == 200

    try:
        migration("downgrade", prior)
        seeded(database_env)
        asyncio.run(exercise())
    finally:
        migration("upgrade", "head")
        runtime_engine.dispose()
        admin_engine.dispose()
