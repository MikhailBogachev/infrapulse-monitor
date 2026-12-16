import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from conftest import fixture_key
from infrapulse.api import create_app
from infrapulse.api.problems import ApplicationError
from infrapulse.config import Settings
from infrapulse.workspaces.pagination import CURSOR_TTL, WorkspacePagination, encode_segment
from infrapulse.workspaces.schemas import WorkspaceRename
from pydantic import SecretStr, ValidationError

OWNER = UUID(int=1)
AFTER = UUID(int=2)
NOW = datetime(2026, 12, 14, tzinfo=UTC)


def test_cursor_round_trip_and_fixed_expiry(api_settings: Settings) -> None:
    pagination = WorkspacePagination(api_settings.pagination_key())
    token = pagination.issue(OWNER, NOW, AFTER)
    first = pagination.read(token, OWNER, NOW)
    assert first.after == (AFTER,)
    assert first.as_of == NOW
    next_token = pagination.issue(OWNER, first.as_of, UUID(int=3))
    assert pagination.read(next_token, OWNER, NOW + CURSOR_TTL - timedelta(microseconds=1))
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        pagination.read(next_token, OWNER, NOW + CURSOR_TTL)
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        pagination.read(token, UUID(int=3), NOW)
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        WorkspacePagination(b"rotation-fixture" * 2).read(token, OWNER, NOW)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("version", 2),
        ("version", True),
        ("endpoint", "GET /api/v1/monitors"),
        ("tenant", "owner:other"),
        ("resource", "other"),
        ("filters", "other"),
        ("after", []),
        ("after", [str(AFTER), str(AFTER)]),
        ("as_of", "2099-12-14T00:00:00Z"),
        ("expires_at", "2099-12-14T00:00:00Z"),
        ("unknown", "extra"),
        ("subject", "bad-uuid"),
    ],
)
def test_signed_incompatible_cursor(
    api_settings: Settings, field: str, replacement: object
) -> None:
    key = api_settings.pagination_key()
    pagination = WorkspacePagination(key)
    valid = pagination.read(pagination.issue(OWNER, NOW, AFTER), OWNER, NOW)
    payload = valid.model_dump(mode="json") | {field: replacement}
    data = json.dumps(payload, separators=(",", ":")).encode()
    token = f"{encode_segment(data)}.{encode_segment(hmac.digest(key, data, 'sha256'))}"
    with pytest.raises(ApplicationError, match="invalid_cursor") as result:
        pagination.read(token, OWNER, NOW)
    assert result.value.status == 400
    assert result.value.detail == "Provide a valid pagination cursor."


@pytest.mark.parametrize("value", ["", " ", "z" * 1025, "a.b.c", "A.A", "abc=.xyz"])
def test_malformed_cursor(api_settings: Settings, value: str) -> None:
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        WorkspacePagination(api_settings.pagination_key()).read(value, OWNER, NOW)


def test_modified_mac_and_incomplete_cursor(api_settings: Settings) -> None:
    key = api_settings.pagination_key()
    pagination = WorkspacePagination(key)
    token = pagination.issue(OWNER, NOW, AFTER)
    head, signature = token.split(".")
    modified = "A" if signature[0] != "A" else "B"
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        pagination.read(f"{head}.{modified}{signature[1:]}", OWNER, NOW)

    payload = pagination.read(token, OWNER, NOW).model_dump(mode="json")
    del payload["filters"]
    data = json.dumps(payload, separators=(",", ":")).encode()
    signed = f"{encode_segment(data)}.{encode_segment(hmac.digest(key, data, 'sha256'))}"
    with pytest.raises(ApplicationError, match="invalid_cursor"):
        pagination.read(signed, OWNER, NOW)


@pytest.mark.parametrize("value", [None, "bad-secret", fixture_key(0), fixture_key(32)])
def test_api_rejects_missing_invalid_or_shared_cursor_key(
    api_settings: Settings, value: str | None
) -> None:
    settings = api_settings.model_copy(update={"cursor_key": SecretStr(value) if value else None})
    with pytest.raises(RuntimeError, match="CURSOR_KEY|Invalid cursor key material"):
        create_app(settings)


@pytest.mark.parametrize("name", ["\t\n", "\x00", "\ud800", 42, None])
def test_unrepresentable_or_blank_names(name: object) -> None:
    with pytest.raises(ValidationError):
        WorkspaceRename.model_validate({"name": name})


def test_name_preserves_supported_text() -> None:
    name = "  Production 🚦 " * 400
    assert WorkspaceRename(name=name).name == name


def test_openapi_contract(api_settings: Settings) -> None:
    document = create_app(api_settings).openapi()
    components = document["components"]
    assert components["securitySchemes"]["HTTPBearer"] == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
    }
    schemas = components["schemas"]
    for schema_name, fields in {
        "Account": {"id", "email", "created_at"},
        "WorkspaceView": {"id", "name", "created_at", "updated_at"},
        "WorkspacePage": {"items", "next_cursor"},
        "WorkspaceRename": {"name"},
    }.items():
        assert schemas[schema_name]["properties"].keys() == fields
    assert schemas["WorkspaceRename"]["additionalProperties"] is False
    assert schemas["WorkspaceRename"]["required"] == ["name"]
    assert schemas["WorkspaceRename"]["properties"]["name"]["minLength"] == 1

    paths = document["paths"]
    for path, method, result, additional in (
        ("/users/me", "get", "Account", set()),
        ("/workspaces", "get", "WorkspacePage", {"400"}),
        ("/workspaces/{id}", "get", "WorkspaceView", {"404"}),
        ("/workspaces/{id}", "patch", "WorkspaceView", {"404", "413"}),
    ):
        operation = paths[f"/api/v1{path}"][method]
        assert operation["security"] == [{"HTTPBearer": []}]
        responses = operation["responses"]
        assert responses.keys() == {"200", "401", "422", "429", "500", "503"} | additional
        assert responses["200"]["content"]["application/json"]["schema"]["$ref"].endswith(result)
        assert "Cache-Control" in responses["200"]["headers"]
        assert "WWW-Authenticate" in responses["401"]["headers"]
        assert "Retry-After" in responses["429"]["headers"]
        for code in responses.keys() - {"200"}:
            assert set(responses[code]["content"]) == {"application/problem+json"}
    params = paths["/api/v1/workspaces"]["get"]["parameters"]
    assert {param["name"] for param in params} == {"limit", "cursor"}
    limit = next(param["schema"] for param in params if param["name"] == "limit")
    assert (limit["minimum"], limit["maximum"], limit["default"]) == (1, 100, 50)
    patch = paths["/api/v1/workspaces/{id}"]["patch"]
    oversized = patch["responses"]["413"]
    assert oversized["content"]["application/problem+json"]["schema"] == {
        "$ref": "#/components/schemas/ProblemDetails"
    }
    assert oversized["headers"]["Cache-Control"]["schema"]["const"] == "no-store"
    assert patch["parameters"][0]["schema"]["format"] == "uuid"
    assert patch["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "WorkspaceRename"
    )
