import asyncio
import logging
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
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
from infrapulse.auth.models import RefreshFamily
from infrapulse.auth.passwords import HASHER
from infrapulse.auth.schemas import Account
from infrapulse.config import Settings
from infrapulse.database import make_async_sessions, make_sync_sessions
from infrapulse.logging import configure_logging
from pydantic import SecretStr
from sqlalchemy import text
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
            session.execute(text("TRUNCATE user_account, workspace, refresh_family, refresh_token"))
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
    database: Settings, redis_server: DockerContainer, auth_config: dict[str, str | SecretStr]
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
async def browser(config: Settings) -> AsyncIterator[tuple[AsyncClient, State]]:
    app = create_app(config)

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
    assert "0002_authentication" in invoke(database_env, "alembic", "current").stdout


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
