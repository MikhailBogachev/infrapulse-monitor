import subprocess
import sys
from pathlib import Path

import pytest
from infrapulse.config import Role, Settings
from pydantic import SecretStr


@pytest.mark.parametrize(
    ("role", "credentials"),
    [
        ("api", ("DB_PASSWORD", "REDIS_PASSWORD", "JWT_KEYRING", "REFRESH_KEY", "CURSOR_KEY")),
        ("worker", ("DB_PASSWORD", "BROKER_PASSWORD")),
        ("scheduler", ("DB_PASSWORD", "BROKER_PASSWORD")),
        ("broker", ("BROKER_PASSWORD",)),
        ("migration", ("DB_PASSWORD",)),
        ("bootstrap", ("DB_PASSWORD",)),
    ],
)
def test_role_configuration(
    isolated_env: None,
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    credentials: tuple[str, ...],
    auth_config: dict[str, str | SecretStr],
) -> None:
    for key in credentials:
        with pytest.raises(RuntimeError, match=f"INFRAPULSE_{key}"):
            Settings.load(role)
        value = auth_config.get(key.lower(), "synthetic-password-marker")
        monkeypatch.setenv(
            f"INFRAPULSE_{key}", value.get_secret_value() if isinstance(value, SecretStr) else value
        )
    monkeypatch.setenv("INFRAPULSE_PUBLIC_ORIGIN", "https://fixture")
    config = Settings.load(role)
    assert config.environment == "testing"
    assert "synthetic-password-marker" not in repr(config) + config.model_dump_json()
    if role != "api":
        assert config.jwt_keyring is config.refresh_key is config.cursor_key is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("READINESS_TIMEOUT", "synthetic-not-a-number"),
        ("READINESS_TIMEOUT", "0"),
        ("READINESS_TIMEOUT", "nan"),
        ("LOG_LEVEL", "bad"),
        ("ENVIRONMENT", "bad"),
        ("TRUSTED_PROXY", "*"),
        ("TRUSTED_PROXY", "10.0.0.0/24"),
        ("DB_HOST", "remote:99999"),
        ("DB_HOST", "user:pass@remote"),
        ("REDIS_HOST", "remote/path"),
    ],
)
def test_malformed_settings_fail_safely(
    isolated_env: None, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(f"INFRAPULSE_{key}", value)
    with pytest.raises(RuntimeError, match="^Invalid InfraPulse service configuration$"):
        Settings.load()


def test_environment_and_secret_file_sources(
    isolated_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "infrapulse_db_password").write_text("synthetic-file\n")
    monkeypatch.setenv("INFRAPULSE_DB_HOST", "[::1]:5433")
    monkeypatch.setenv("INFRAPULSE_ENVIRONMENT", "production")
    assert Settings.load("migration").db_password == SecretStr("synthetic-file")
    monkeypatch.setenv("INFRAPULSE_DB_PASSWORD", "synthetic-punctuation!@")
    settings = Settings.load("migration")
    assert settings.environment == "production"
    assert settings.database_url.endswith(":synthetic-punctuation%21%40@[::1]:5433/infrapulse")
    assert settings.broker_password is settings.redis_password is None


@pytest.mark.parametrize(
    "command", [["infrapulse"], ["infrapulse.scheduler"], ["alembic", "upgrade", "head"]]
)
def test_process_with_missing_configuration_fails_safely(
    isolated_env: None, command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INFRAPULSE_DB_PASSWORD", "")
    result = subprocess.run(
        [sys.executable, "-m", *command], capture_output=True, text=True, timeout=10
    )
    assert result.returncode != 0
    assert "INFRAPULSE_DB_PASSWORD" in result.stderr


def test_celery_worker_refuses_startup_with_broker_only(
    isolated_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INFRAPULSE_DB_PASSWORD", "")
    monkeypatch.setenv("INFRAPULSE_BROKER_PASSWORD", "synthetic-broker-marker")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "infrapulse.worker:app",
            "worker",
            "--concurrency=1",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "INFRAPULSE_DB_PASSWORD" in result.stderr
    assert "synthetic-broker-marker" not in result.stdout + result.stderr
