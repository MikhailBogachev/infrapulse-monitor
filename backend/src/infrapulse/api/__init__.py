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
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException

from infrapulse.api.correlation import RequestCorrelation
from infrapulse.api.problems import (
    ApplicationError,
    ProblemDetails,
    application_error,
    http_error,
    validation_error,
)
from infrapulse.api.v1 import create_router
from infrapulse.config import Settings
from infrapulse.database import SCHEMA_HEAD, make_async_sessions

log = structlog.get_logger()


class ReadyStatus(BaseModel):
    status: Literal["ready"]


class NotReadyStatus(BaseModel):
    status: Literal["not_ready"]


async def database_session(request: Request) -> AsyncIterator[AsyncSession]:
    sessions = cast("async_sessionmaker[AsyncSession]", request.app.state.sessions)
    async with sessions() as session:
        yield session


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings.load()
    config.require("api")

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
            app.state.sessions = sessions
            app.state.cache = cache
            try:
                yield
            finally:
                del app.state.sessions
                del app.state.cache

    app = FastAPI(title="InfraPulse", version="0.1.0", lifespan=lifespan)
    app.add_middleware(RequestCorrelation)
    app.add_exception_handler(HTTPException, http_error)  # type: ignore[arg-type]
    app.add_exception_handler(ApplicationError, application_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error)  # type: ignore[arg-type]
    app.include_router(create_router())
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
