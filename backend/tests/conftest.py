import os
from pathlib import Path

import pytest
from infrapulse.config import Settings
from pydantic import SecretStr


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in os.environ:
        if key.upper().startswith("INFRAPULSE_"):
            monkeypatch.delenv(key)
    monkeypatch.setitem(Settings.model_config, "secrets_dir", tmp_path)
    monkeypatch.setenv("INFRAPULSE_ENVIRONMENT", "testing")


@pytest.fixture
def api_settings(isolated_env: None) -> Settings:
    return Settings(
        db_password=SecretStr("synthetic-db"),
        redis_password=SecretStr("synthetic-cache"),
    )
