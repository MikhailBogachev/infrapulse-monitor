from datetime import UTC, datetime
from uuid import uuid4

import pytest
from infrapulse.api import create_app
from infrapulse.api.problems import ApplicationError
from infrapulse.config import Settings
from infrapulse.monitors.pagination import MonitorListing
from infrapulse.monitors.schemas import MonitorInput
from infrapulse.monitors.targets import normalize_target
from infrapulse.workspaces.pagination import CURSOR_TTL, WorkspacePagination
from pydantic import ValidationError


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com",
        "//example.com",
        "https://a.example:8080/",
        "http://example.com:",
        "http://user:secret@example.com",
        "http://example.com\\@other.example",
        "http://%65xample.com",
        "http://example.com/%n",
        " http://example.com",
        "http://example.com/\n",
        "http://a_b.example",
        "http://a..example",
        "http://localhost.",
        "http://api.localhost",
        "http://127.0.0.1",
        "http://127.1",
        "http://0177.0.0.1",
        "http://2130706433",
        "http://0x7f000001",
        "http://169.254.169.254",
        "http://10.1.1.1",
        "http://224.0.0.1",
        "http://[::1]",
        "http://[fc00::1]",
        "http://[ff02::1]",
        "http://[::ffff:127.0.0.1]",
        "http://[fe80::1%25eth0]",
        "http://[::]bad",
    ],
)
def test_invalid_or_denied_targets(url: str) -> None:
    with pytest.raises(ValueError):
        normalize_target(url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "HTTPS://BÜCHER.example.:443/a?q=✓#ignored",
            "https://xn--bcher-kva.example/a?q=%E2%9C%93",
        ),
        ("http://example.com:443", "http://example.com:443/"),
        ("https://8.8.8.8", "https://8.8.8.8/"),
        ("https://[2606:4700:0:0::1111]", "https://[2606:4700::1111]/"),
    ],
)
def test_target_normalization(url: str, expected: str) -> None:
    assert normalize_target(url) == expected
    assert normalize_target(expected) == expected


@pytest.mark.parametrize(
    "invalid",
    [
        {"method": "POST"},
        {"interval_seconds": 29},
        {"interval_seconds": 86401},
        {"timeout_seconds": 0},
        {"timeout_seconds": 31},
        {"failure_threshold": 0},
        {"recovery_threshold": -1},
        {"recovery_threshold": 2**63},
        {"interval_seconds": "60"},
        {"failure_threshold": True},
        {"name": "\x00"},
        {"name": "  "},
        {"method": None},
        {"body": "unsupported"},
        {"verify_tls": False},
    ],
)
def test_monitor_input_bounds(invalid: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MonitorInput.model_validate({"name": "Example", "url": "https://example.com"} | invalid)


def test_cursor_scope_and_expiry() -> None:
    key = b"synthetic monitor pagination key"
    owner, workspace, after = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    listing = MonitorListing(owner, workspace, "PENDING")
    token = listing.issue(key, now, after)
    assert listing.read(key, token, now).after == (after,)
    for other, value, clock in (
        (MonitorListing(uuid4(), workspace, "PENDING"), token, now),
        (MonitorListing(owner, uuid4(), "PENDING"), token, now),
        (MonitorListing(owner, workspace, None), token, now),
        (listing, token, now + CURSOR_TTL),
        (listing, token + "a", now),
        (listing, WorkspacePagination(key).issue(owner, now, after), now),
    ):
        with pytest.raises(ApplicationError, match="invalid_cursor"):
            other.read(key, value, clock)
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        WorkspacePagination(key).read(token, owner, now)


def test_openapi_exposes_monitor_routes(api_settings: Settings) -> None:
    paths = create_app(api_settings).openapi()["paths"]
    root = "/api/v1/monitors"
    assert set(paths[root]) == {"get", "post"}
    assert set(paths[root + "/{id}"]) == {"get", "patch"}
    for path, method in (
        (root, "post"),
        (root + "/{id}", "patch"),
        (root + "/{id}/pause", "post"),
        (root + "/{id}/resume", "post"),
    ):
        route = paths[path][method]
        assert route["security"] == [{"HTTPBearer": []}]
        assert "application/problem+json" in route["responses"]["422"]["content"]
        oversized = route["responses"]["413"]
        assert oversized["content"] == {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        }
        assert oversized["headers"]["Cache-Control"]["schema"]["const"] == "no-store"
    for path in (root, root + "/{id}"):
        assert "413" not in paths[path]["get"]["responses"]
