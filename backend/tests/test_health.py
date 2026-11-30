import asyncio
import subprocess
import sys

import pytest
from httpx import ASGITransport, AsyncClient
from infrapulse.api import create_app
from infrapulse.config import Settings
from pydantic import SecretStr


def test_liveness_is_independent_of_dependencies() -> None:
    settings = Settings(
        db_host="127.0.0.1:1",
        redis_host="127.0.0.1",
        db_password=SecretStr("synthetic-db"),
        redis_password=SecretStr("synthetic-cache"),
        readiness_timeout=0.3,
    )
    app = create_app(settings)

    async def check() -> None:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client,
        ):
            assert (await client.get("/health/live")).json() == {"status": "live"}
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert response.json() == {"status": "not_ready"}
            assert "synthetic" not in response.text

    asyncio.run(check())


def test_configuration_errors_hide_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFRAPULSE_DB_PASSWORD", "synthetic-do-not-log")
    monkeypatch.setenv("INFRAPULSE_READINESS_TIMEOUT", "synthetic-do-not-log")
    with pytest.raises(RuntimeError, match="^Invalid InfraPulse service configuration$"):
        Settings.load()


def test_foreign_log_message_and_exception_are_filtered() -> None:
    check = """
import logging
import structlog
from infrapulse.logging import configure_logging
configure_logging("INFO")
structlog.get_logger().warning(
    "synthetic-structured-message",
    payload={"headers": {"Cookie": "synthetic-cookie", "Authorization": "synthetic-bearer"}},
    db_url="postgresql://fixture:synthetic-db@localhost/infrapulse",
)
try:
    raise RuntimeError("synthetic-exception-marker")
except RuntimeError:
    logging.getLogger("foreign").exception("synthetic-log-marker")
"""
    result = subprocess.run(
        [sys.executable, "-c", check], capture_output=True, text=True, check=True, timeout=5
    )
    assert result.stdout.count('"event": "runtime_event"') == 2
    assert '"exception_line"' in result.stdout
    assert "synthetic" not in result.stdout + result.stderr


def test_lifespan_defers_resources_and_disposes_after_startup_failure(
    monkeypatch: pytest.MonkeyPatch, api_settings: Settings
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    engine = SimpleNamespace(dispose=AsyncMock())
    make_sessions = Mock(return_value=(engine, Mock()))
    make_cache = Mock(side_effect=RuntimeError("fixture startup failure"))
    monkeypatch.setattr("infrapulse.api.make_async_sessions", make_sessions)
    monkeypatch.setattr("infrapulse.api.Redis.from_url", make_cache)
    app = create_app(api_settings)
    make_sessions.assert_not_called()
    make_cache.assert_not_called()

    async def check() -> None:
        with pytest.raises(RuntimeError, match="fixture startup failure"):
            async with app.router.lifespan_context(app):
                pytest.fail("Lifespan yielded after resource initialization failed")
        engine.dispose.assert_awaited_once()
        assert not hasattr(app.state, "sessions")
        assert not hasattr(app.state, "cache")

    asyncio.run(check())


def test_readiness_checks_schema_and_cache_within_budget_and_recovers(
    monkeypatch: pytest.MonkeyPatch, api_settings: Settings
) -> None:
    from time import monotonic
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, Mock

    async def stalled_cache() -> bool:
        await asyncio.sleep(10)
        return True

    from infrapulse.database import SCHEMA_HEAD
    from redis.exceptions import ConnectionError

    settings = api_settings.model_copy(update={"readiness_timeout": 0.1})
    engine = SimpleNamespace(dispose=AsyncMock())
    cache = SimpleNamespace(ping=AsyncMock(), aclose=AsyncMock())
    session = MagicMock()
    versions = Mock()
    session.return_value.__aenter__.return_value.scalars = AsyncMock(return_value=versions)
    monkeypatch.setattr("infrapulse.api.make_async_sessions", lambda _: (engine, session))
    monkeypatch.setattr("infrapulse.api.Redis.from_url", lambda *args, **kwargs: cache)

    async def check() -> None:
        app = create_app(settings)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client,
        ):
            versions.all.return_value = ["wrong_revision"]
            assert (await client.get("/health/ready")).status_code == 503
            cache.ping.assert_not_awaited()
            versions.all.return_value = [SCHEMA_HEAD]
            cache.ping.side_effect = ConnectionError("synthetic-redis-password")
            unavailable = await client.get("/health/ready")
            assert unavailable.status_code == 503
            assert unavailable.headers["cache-control"] == "no-store"
            assert unavailable.json() == {"status": "not_ready"}
            assert (await client.get("/health/live")).json() == {"status": "live"}

            cache.ping.side_effect = stalled_cache
            start = monotonic()
            assert (await client.get("/health/ready")).status_code == 503
            assert monotonic() - start < 1

            cache.ping.side_effect = None
            cache.ping.return_value = True
            ready = await client.get("/health/ready")
            assert ready.status_code == 200
            assert ready.json() == {"status": "ready"}
            assert ready.headers["cache-control"] == "no-store"
        engine.dispose.assert_awaited_once()
        cache.aclose.assert_awaited_once()
        assert not hasattr(app.state, "sessions")
        assert not hasattr(app.state, "cache")

    asyncio.run(check())
