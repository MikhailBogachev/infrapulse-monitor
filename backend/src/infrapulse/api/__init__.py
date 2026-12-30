import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Literal, cast

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from infrapulse.api.correlation import RequestCorrelation
from infrapulse.api.dependencies import database_session as database_session
from infrapulse.api.problems import (
    ApplicationError,
    ProblemDetails,
    application_error,
    http_error,
    validation_error,
)
from infrapulse.api.proxy import TrustedProxy
from infrapulse.auth.passwords import Passwords
from infrapulse.auth.tokens import Tokens
from infrapulse.config import Settings
from infrapulse.database import SCHEMA_HEAD, make_async_sessions
from infrapulse.egress.installation import Installation
from infrapulse.egress.policy import DestinationPolicy
from infrapulse.workspaces.pagination import WorkspacePagination

log = structlog.get_logger()


class ReadyStatus(BaseModel):
    status: Literal["ready"]


class NotReadyStatus(BaseModel):
    status: Literal["not_ready"]


def create_app(settings: Settings | None = None) -> FastAPI:
    from infrapulse.api.v1 import create_router
    from infrapulse.api.v1.auth import router as auth_router
    from infrapulse.api.v1.monitors import router as monitor_router
    from infrapulse.api.v1.workspaces import router as workspace_router
    from infrapulse.auth.service import Authentication

    config = settings or Settings.load()
    config.require("api")
    origin = config.browser_origin()
    tokens = Tokens(config.auth_keys(), origin)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as resources:
            engine, sessions = make_async_sessions(config)
            resources.push_async_callback(engine.dispose)
            cache = Redis.from_url(
                config.redis_url,
                socket_connect_timeout=config.readiness_timeout,
                socket_timeout=config.readiness_timeout,
            )
            resources.push_async_callback(cache.aclose)
            passwords = Passwords()
            await passwords.initialize()
            app.state.sessions = sessions
            app.state.cache = cache
            app.state.authentication = Authentication(
                tokens, passwords, config.registration_enabled
            )
            try:
                yield
            finally:
                del app.state.sessions
                del app.state.cache
                del app.state.authentication

    app = FastAPI(title="InfraPulse", version="0.1.0", lifespan=lifespan)
    try:
        app.state.destination_policy = (
            Installation.read(config.egress_policy_file).policy
            if config.egress_policy_file
            else DestinationPolicy()
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeError("Invalid installation egress policy") from None
    app.state.settings = config
    app.state.pagination_key = config.pagination_key()
    app.state.workspace_pagination = WorkspacePagination(app.state.pagination_key)
    app.state.public_origin = origin
    app.add_middleware(RequestCorrelation)
    if config.trusted_proxy is not None:
        app.add_middleware(TrustedProxy, address=config.trusted_proxy)
    app.add_exception_handler(HTTPException, http_error)  # type: ignore[arg-type]
    app.add_exception_handler(ApplicationError, application_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error)  # type: ignore[arg-type]
    router = create_router()
    router.include_router(auth_router)
    router.include_router(workspace_router)
    router.include_router(monitor_router)
    app.include_router(router)
    original_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = original_openapi()
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        details = ProblemDetails.model_json_schema(ref_template="#/components/schemas/{model}")
        components.update(details.pop("$defs", {}))
        components.setdefault("ProblemDetails", details)
        return schema

    app.openapi = openapi  # type: ignore[method-assign]

    @app.get("/health/live")
    async def live() -> dict[str, Literal["live"]]:
        return {"status": "live"}

    @app.get(
        "/health/ready",
        response_model=ReadyStatus,
        responses={503: {"model": NotReadyStatus, "description": "Required services unavailable"}},
    )
    async def ready(request: Request, response: Response) -> ReadyStatus | Response:
        response.headers["Cache-Control"] = "no-store"
        dependency = "postgres"
        try:
            async with asyncio.timeout(config.readiness_timeout):
                async with request.app.state.sessions() as session:
                    versions = (
                        await session.scalars(text("SELECT version_num FROM alembic_version"))
                    ).all()
                dependency = "schema"
                if versions == [SCHEMA_HEAD]:
                    dependency = "redis"
                    if await cast("Awaitable[bool]", request.app.state.cache.ping()):
                        return ReadyStatus(status="ready")
        except (SQLAlchemyError, RedisError, TimeoutError, OSError):
            pass
        log.warning("readiness_failed", dependency=dependency)
        return JSONResponse(
            NotReadyStatus(status="not_ready").model_dump(),
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    return app
