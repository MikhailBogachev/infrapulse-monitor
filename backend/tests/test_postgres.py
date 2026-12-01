import asyncio
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Depends
from httpx import ASGITransport, AsyncClient
from infrapulse.api import create_app, database_session
from infrapulse.api.v1 import create_router
from infrapulse.config import Settings
from infrapulse.database import SCHEMA_HEAD, make_async_sessions, make_sync_sessions
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from testcontainers.postgres import PostgresContainer

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def postgres() -> Iterator[Settings]:
    if not shutil.which("docker"):
        pytest.skip("Docker CLI unavailable")
    user = f"fixture_{uuid4().hex}"
    password = "synthetic-fixture"
    with PostgresContainer(
        "postgres:17.9-bookworm",
        username=user,
        password=password,
        dbname="infrapulse",
    ).with_bind_ports(5432, ("127.0.0.1", None)) as container:
        host = container.get_container_host_ip()
        assert host in {"127.0.0.1", "localhost"}
        settings = Settings(
            _secrets_dir=None,
            environment="testing",
            db_host=f"{host}:{container.get_exposed_port(5432)}",
            db_user=user,
            db_password=SecretStr(password),
        )
        engine, sessions = make_sync_sessions(settings)
        try:
            with sessions.begin() as session:
                assert session.execute(text("SELECT current_database(), current_user")).one() == (
                    "infrapulse",
                    user,
                )
                assert session.scalar(text("SELECT to_regclass('public.alembic_version')")) is None
                session.execute(text("CREATE ROLE infrapulse_app NOLOGIN"))
                session.execute(text("CREATE TABLE test_transactions (id integer PRIMARY KEY)"))
        finally:
            engine.dispose()
        yield settings


def test_postgres_sessions(postgres: Settings) -> None:
    engine, sessions = make_sync_sessions(postgres)
    try:

        async def rollback() -> None:
            async_engine, async_sessions = make_async_sessions(postgres)
            try:
                async with async_sessions() as session:
                    await session.execute(text("INSERT INTO test_transactions VALUES (1)"))
                    await session.rollback()
            finally:
                await async_engine.dispose()

        asyncio.run(rollback())
        with sessions() as session:
            assert session.scalar(text("SELECT count(*) FROM test_transactions")) == 0
    finally:
        engine.dispose()


def test_sync_transaction_commit_rollback_isolation_and_cleanup(postgres: Settings) -> None:
    engine, sessions = make_sync_sessions(postgres)
    observer_engine, observers = make_sync_sessions(postgres)
    try:
        with sessions() as session, session.begin():
            session.execute(text("INSERT INTO test_transactions VALUES (10)"))
            session.execute(text("INSERT INTO test_transactions VALUES (11)"))
            with observers() as observer:
                assert (
                    observer.scalar(text("SELECT count(*) FROM test_transactions WHERE id=10")) == 0
                )
        assert engine.pool.checkedout() == 0
        with (
            pytest.raises(ValueError, match="fixture abort"),
            sessions() as session,
            session.begin(),
        ):
            session.execute(text("INSERT INTO test_transactions VALUES (12)"))
            session.execute(text("INSERT INTO test_transactions VALUES (13)"))
            raise ValueError("fixture abort")
        assert engine.pool.checkedout() == 0
        with observers() as observer:
            assert observer.scalars(
                text("SELECT id FROM test_transactions WHERE id BETWEEN 10 AND 13 ORDER BY id")
            ).all() == [10, 11]
        assert observer_engine.pool.checkedout() == 0
    finally:
        observer_engine.dispose()
        engine.dispose()


def test_async_transaction_commit_rollback_isolation_and_cleanup(postgres: Settings) -> None:
    async def check() -> None:
        engine, sessions = make_async_sessions(postgres)
        try:
            async with sessions() as session, session.begin():
                await session.execute(text("INSERT INTO test_transactions VALUES (20)"))
                await session.execute(text("INSERT INTO test_transactions VALUES (21)"))
                async with sessions() as observer:
                    assert (
                        await observer.scalar(
                            text("SELECT count(*) FROM test_transactions WHERE id=20")
                        )
                        == 0
                    )
            assert engine.pool.checkedout() == 0
            with pytest.raises(ValueError, match="fixture abort"):
                async with sessions() as session, session.begin():
                    await session.execute(text("INSERT INTO test_transactions VALUES (22)"))
                    await session.execute(text("INSERT INTO test_transactions VALUES (23)"))
                    raise ValueError("fixture abort")
            assert engine.pool.checkedout() == 0
            async with sessions() as observer:
                assert (
                    await observer.scalars(
                        text(
                            "SELECT id FROM test_transactions "
                            "WHERE id BETWEEN 20 AND 23 ORDER BY id"
                        )
                    )
                ).all() == [20, 21]
            assert engine.pool.checkedout() == 0
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_async_session_rolls_back_and_releases_connection_on_cancellation(
    postgres: Settings,
) -> None:
    async def check() -> None:
        engine, sessions = make_async_sessions(postgres)
        try:
            inserted = asyncio.Event()

            async def operation() -> None:
                async with sessions() as session, session.begin():
                    await session.execute(text("INSERT INTO test_transactions VALUES (30)"))
                    inserted.set()
                    await session.execute(text("SELECT pg_sleep(10)"))

            task = asyncio.create_task(operation())
            try:
                await asyncio.wait_for(inserted.wait(), timeout=3)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=3)
            assert engine.pool.checkedout() == 0
            async with sessions() as observer:
                assert (
                    await observer.scalar(
                        text("SELECT count(*) FROM test_transactions WHERE id=30")
                    )
                    == 0
                )
        finally:
            await engine.dispose()

    asyncio.run(check())


@pytest.fixture
def database_env(postgres: Settings) -> dict[str, str]:
    password = postgres.db_password
    assert password is not None
    env = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("INFRAPULSE_")
    }
    env.update(
        INFRAPULSE_DB_HOST=postgres.db_host,
        INFRAPULSE_DB_USER=postgres.db_user,
        INFRAPULSE_DB_PASSWORD=password.get_secret_value(),
        INFRAPULSE_ENVIRONMENT="testing",
    )

    return env


def test_alembic_upgrade_and_repeat_use_existing_single_head(
    postgres: Settings, database_env: dict[str, str]
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    assert ScriptDirectory.from_config(config).get_heads() == [SCHEMA_HEAD]
    password = postgres.db_password
    assert password is not None

    def alembic(*args: str) -> str:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), *args],
            cwd=ROOT,
            env=database_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert password.get_secret_value() not in result.stdout + result.stderr
        assert result.returncode == 0, result.stderr
        return result.stdout

    for _ in range(2):
        alembic("upgrade", "head")
        assert SCHEMA_HEAD in alembic("current")
        engine, sessions = make_sync_sessions(postgres)
        try:
            with sessions.begin() as session:
                session.execute(text("SET LOCAL ROLE infrapulse_app"))
                assert session.scalars(text("SELECT version_num FROM alembic_version")).all() == [
                    SCHEMA_HEAD
                ]
        finally:
            engine.dispose()


def test_api_dependency_rolls_back_on_error_and_releases_session(postgres: Settings) -> None:
    app = create_app(postgres.model_copy(update={"redis_password": SecretStr("unused-fixture")}))
    router = create_router()

    @router.post("/fixture/{fail}")
    async def write(
        fail: bool, session: Annotated[AsyncSession, Depends(database_session)]
    ) -> None:
        async with session.begin():
            value = 40 if fail else 41
            await session.execute(
                text("INSERT INTO test_transactions VALUES (:value)"), {"value": value}
            )
            if fail:
                raise ValueError("fixture abort")

    app.include_router(router)

    async def check() -> None:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client,
        ):
            sessions = app.state.sessions
            engine = sessions.kw["bind"]
            assert (await client.post("/api/v1/fixture/true")).status_code == 500
            assert engine.pool.checkedout() == 0
            assert (await client.post("/api/v1/fixture/false")).status_code == 200
            assert engine.pool.checkedout() == 0
            async with sessions() as observer:
                assert (
                    await observer.scalars(
                        text("SELECT id FROM test_transactions WHERE id IN (40, 41)")
                    )
                ).all() == [41]

    asyncio.run(check())


def test_worker_signals_create_and_close_independent_postfork_resources(
    database_env: dict[str, str],
) -> None:
    script = """
from multiprocessing import get_context

from celery import signals
from sqlalchemy import text

from infrapulse import worker


def child(result):
    assert worker.engine is None and worker.sessions is None
    signals.worker_process_init.send(sender=None)
    assert worker.engine is not None and worker.sessions is not None
    engine = worker.engine
    with worker.sessions() as session, session.begin():
        backend_pid = session.scalar(text("SELECT pg_backend_pid()"))
    assert engine.pool.checkedout() == 0
    signals.worker_process_shutdown.send(sender=None)
    assert worker.engine is None and worker.sessions is None
    assert engine.pool.checkedin() == 0
    result.send(backend_pid)


if __name__ == "__main__":
    assert worker.engine is None and worker.sessions is None
    context = get_context("fork")
    pids = []
    for _ in range(2):
        receive, send = context.Pipe(duplex=False)
        with receive, send:
            process = context.Process(target=child, args=(send,))
            process.start()
            try:
                assert receive.poll(5)
                pids.append(receive.recv())
                process.join(timeout=5)
                assert process.exitcode == 0
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=1)
    assert len(set(pids)) == 2
    assert worker.engine is None and worker.sessions is None
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**database_env, "INFRAPULSE_BROKER_PASSWORD": "synthetic-unused-broker"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
