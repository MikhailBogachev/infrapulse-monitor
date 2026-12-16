import base64
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from infrapulse.config import Settings
from infrapulse.database import make_sync_sessions
from pydantic import SecretStr
from sqlalchemy import text
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy
from testcontainers.postgres import PostgresContainer


def fixture_key(offset: int) -> str:
    return base64.urlsafe_b64encode(bytes(range(offset, offset + 32))).rstrip(b"=").decode()


@pytest.fixture
def auth_config() -> dict[str, str | SecretStr]:
    return {
        "public_origin": "https://fixture",
        "jwt_keyring": SecretStr(
            json.dumps({"active": "fixture", "keys": {"fixture": fixture_key(0)}})
        ),
        "refresh_key": SecretStr(fixture_key(32)),
        "cursor_key": SecretStr(fixture_key(64)),
    }


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in os.environ:
        if key.upper().startswith("INFRAPULSE_"):
            monkeypatch.delenv(key)
    monkeypatch.setitem(Settings.model_config, "secrets_dir", tmp_path)
    monkeypatch.setenv("INFRAPULSE_ENVIRONMENT", "testing")


@pytest.fixture
def api_settings(isolated_env: None, auth_config: dict[str, str | SecretStr]) -> Settings:
    return Settings(
        db_password=SecretStr("synthetic-db"),
        redis_password=SecretStr("synthetic-cache"),
        **auth_config,
    )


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
                session.execute(
                    text("CREATE ROLE infrapulse_app LOGIN PASSWORD 'synthetic-runtime'")
                )
                session.execute(text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
                session.execute(text("GRANT USAGE ON SCHEMA public TO infrapulse_app"))
                session.execute(text("CREATE TABLE test_transactions (id integer PRIMARY KEY)"))
        finally:
            engine.dispose()
        yield settings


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


@pytest.fixture(scope="module")
def redis_server() -> Iterator[DockerContainer]:
    if not shutil.which("docker"):
        pytest.skip("Docker CLI unavailable")
    with (
        DockerContainer("redis:8.6.2-alpine")
        .with_bind_ports(6379, ("127.0.0.1", None))
        .with_command(["redis-server", "--save", "", "--requirepass", "synthetic-redis"])
        .waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
    ) as container:
        assert container.get_container_host_ip() in {"localhost", "127.0.0.1"}
        yield container
