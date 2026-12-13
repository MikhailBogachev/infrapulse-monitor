from collections.abc import AsyncIterator
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def database_session(request: Request) -> AsyncIterator[AsyncSession]:
    sessions = cast("async_sessionmaker[AsyncSession]", request.app.state.sessions)
    async with sessions() as session:
        yield session


DatabaseSession = Annotated[AsyncSession, Depends(database_session)]
