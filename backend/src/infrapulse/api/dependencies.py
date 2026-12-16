from collections.abc import AsyncIterator
from http import HTTPStatus
from typing import Annotated, cast

import structlog
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from infrapulse.api.problems import ApplicationError

log = structlog.get_logger()


def database_unavailable(event: str) -> ApplicationError:
    log.warning(event)
    return ApplicationError(
        HTTPStatus.SERVICE_UNAVAILABLE, "dependency_unavailable", "Try again later."
    )


async def database_session(request: Request) -> AsyncIterator[AsyncSession]:
    sessions = cast("async_sessionmaker[AsyncSession]", request.app.state.sessions)
    async with sessions() as session:
        yield session


DatabaseSession = Annotated[AsyncSession, Depends(database_session)]
