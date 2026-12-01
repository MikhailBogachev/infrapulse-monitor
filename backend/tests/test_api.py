import asyncio
import json
import logging
from http import HTTPStatus
from uuid import UUID

import pytest
from fastapi import Depends, HTTPException, Request
from httpx import ASGITransport, AsyncClient, Response
from infrapulse.api import create_app
from infrapulse.api.problems import ApplicationError, problem_response
from infrapulse.api.v1 import create_router
from infrapulse.config import Settings
from infrapulse.logging import configure_logging
from pydantic import BaseModel, ConfigDict
from structlog.contextvars import get_contextvars
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int


def assert_problem(response: Response, status: int, code: str) -> str:
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    data = response.json()
    assert data["status"] == status
    assert data["type"] == f"/problems/{code}"
    assert data["code"] == code
    assert data["title"] and data["detail"]
    assert data["instance"].startswith("urn:uuid:")
    return str(UUID(data["instance"].removeprefix("urn:uuid:")))


def test_api_problem_contract_and_openapi(api_settings: Settings) -> None:
    app = create_app(api_settings)
    router = create_router()

    def guard() -> None:
        raise HTTPException(
            401,
            detail="synthetic-raw-http-detail",
            headers={"WWW-Authenticate": "Bearer", "Authorization": "synthetic-credential"},
        )

    @router.post("/fixture")
    async def create(payload: Payload) -> Payload:
        return payload

    @router.get(
        "/protocol", dependencies=[Depends(guard)], responses={401: problem_response("Denied")}
    )
    async def protocol() -> None:
        return None

    @router.get("/expected")
    async def expected() -> None:
        raise ApplicationError(HTTPStatus.CONFLICT, "fixture_conflict", "Try another value.")

    app.include_router(router)

    async def check() -> None:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            bad = await client.post(
                "/api/v1/fixture", json={"count": "synthetic-input", "synthetic-key": 3}
            )
            assert_problem(bad, 422, "validation_error")
            assert bad.json()["errors"] == [
                {"field": "body.count", "code": "invalid", "message": "Provide a valid value."},
                {
                    "field": "body",
                    "code": "unexpected_field",
                    "message": "This field is not supported.",
                },
            ]
            assert "synthetic" not in bad.text
            malformed = await client.post(
                "/api/v1/fixture", content=b"{", headers={"Content-Type": "application/json"}
            )
            assert_problem(malformed, 422, "validation_error")
            assert malformed.json()["errors"][0]["code"] == "invalid_json"
            assert_problem(await client.get("/api/v1/unknown"), 404, "not_found")
            method_error = await client.get("/api/v1/fixture")
            assert_problem(method_error, 405, "method_not_allowed")
            assert method_error.headers["allow"] == "POST"
            denied = await client.get("/api/v1/protocol")
            assert_problem(denied, 401, "unauthorized")
            assert denied.headers["www-authenticate"] == "Bearer"
            assert "authorization" not in denied.headers
            assert "synthetic" not in denied.text
            conflict = await client.get("/api/v1/expected")
            assert_problem(conflict, 409, "fixture_conflict")
            assert conflict.json()["detail"] == "Try another value."
            assert (await client.post("/api/v1/fixture", json={"count": 2})).json() == {"count": 2}
            schema = (await client.get("/openapi.json")).json()
            responses = schema["paths"]["/api/v1/fixture"]["post"]["responses"]
            assert set(responses["422"]["content"]) == {"application/problem+json"}
            assert set(responses["500"]["content"]) == {"application/problem+json"}
            assert set(responses["200"]["content"]) == {"application/json"}
            assert responses["422"]["content"]["application/problem+json"]["schema"] == {
                "$ref": "#/components/schemas/ProblemDetails"
            }
            assert schema["components"]["schemas"]["ProblemDetails"]["properties"]["errors"]
            assert schema["components"]["schemas"]["FieldError"]["required"] == [
                "field",
                "code",
                "message",
            ]

    asyncio.run(check())


def test_concurrent_requests_correlate_and_clear_context(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, api_settings: Settings
) -> None:
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", root.handlers.copy())
    monkeypatch.setattr(root, "level", root.level)
    configure_logging("DEBUG")
    configure_logging("DEBUG")
    assert len(root.handlers) == 1
    app = create_app(api_settings)
    router = create_router()
    entered = asyncio.Event()
    release = asyncio.Event()

    @router.get("/correlated")
    async def correlated(request: Request, fail: bool = False) -> dict[str, str]:
        if fail:
            entered.set()
            await release.wait()
            try:
                raise ValueError("synthetic-secret-in-exception")
            finally:
                logging.getLogger("fixture").warning(
                    "synthetic-standard-record url=?password=synthetic-query"
                )
        await entered.wait()
        assert get_contextvars()["request_id"] == request.state.request_id
        release.set()
        return {"id": request.state.request_id}

    app.include_router(router)

    async def check() -> tuple[str, str]:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            failure, success = await asyncio.gather(
                client.get(
                    "/api/v1/correlated",
                    params={"fail": "true"},
                    headers={"X-Request-ID": "synthetic-untrusted"},
                ),
                client.get("/api/v1/correlated"),
            )
            failure_id = assert_problem(failure, 500, "internal_server_error")
            assert "synthetic" not in failure.text
            assert get_contextvars() == {}
            # Run an error in this task as well, so a leaked context cannot hide in a child task.
            assert_problem(
                await client.get("/api/v1/correlated?fail=true"), 500, "internal_server_error"
            )
            assert get_contextvars() == {}
            return failure_id, success.json()["id"]

    failed_id, success_id = asyncio.run(check())
    logging.getLogger("fixture").info("synthetic-outside-request")
    logs = capsys.readouterr()
    assert "synthetic" not in logs.out + logs.err
    records = [json.loads(line) for line in logs.out.splitlines()]
    assert failed_id != success_id
    assert any(
        r["event"] == "request_failed" and r["request_id"] == failed_id and r["exception_line"] > 0
        for r in records
    )
    assert sum(r.get("request_id") == success_id and r.get("status") == 200 for r in records) == 1
    assert any(r["event"] == "runtime_event" and r.get("request_id") == failed_id for r in records)
    assert "request_id" not in records[-1]
    assert all(r["timestamp"].endswith("Z") for r in records)


@pytest.mark.parametrize(
    ("peer", "expected"), [("10.2.0.3", "198.51.100.4"), ("10.2.0.4", "10.2.0.4")]
)
def test_forwarded_headers_are_used_only_for_configured_proxy(
    peer: str, expected: str, api_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INFRAPULSE_TRUSTED_PROXY", "10.2.0.3")
    config = Settings(
        db_password=api_settings.db_password,
        redis_password=api_settings.redis_password,
    )
    app = create_app(config)
    router = create_router()

    @router.get("/peer")
    async def peer_address(request: Request) -> str:
        assert request.client is not None
        return request.client.host

    app.include_router(router)

    async def check() -> None:
        middleware = ProxyHeadersMiddleware(app, trusted_hosts=str(config.trusted_proxy))
        transport = ASGITransport(app=middleware, client=(peer, 12345))
        async with AsyncClient(transport=transport, base_url="http://fixture") as client:
            response = await client.get("/api/v1/peer", headers={"X-Forwarded-For": "198.51.100.4"})
            assert response.json() == expected

    asyncio.run(check())
