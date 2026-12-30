import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import Engine, MetaData, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from infrapulse.config import Settings

SCHEMA_HEAD = "0005_transactional_outbox"


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


def make_async_sessions(settings: Settings) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=5,
        max_overflow=0,
        pool_timeout=2,
        connect_args={"connect_timeout": 3, "options": "-c timezone=UTC"},
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def make_sync_sessions(settings: Settings) -> tuple[Engine, sessionmaker[Session]]:
    engine = create_engine(
        settings.database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
        connect_args={"connect_timeout": 3, "options": "-c statement_timeout=3000 -c timezone=UTC"},
    )
    return engine, sessionmaker(engine, expire_on_commit=False)


# Bound each transaction independently. Monitor writes release the connection between
# ownership preflight and the write transaction while awaiting workspace rate admission.
TRANSACTION_SECONDS = 1.25


@asynccontextmanager
async def bounded_transaction(session: AsyncSession) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(TRANSACTION_SECONDS), session.begin():
            await session.execute(
                text(
                    "SELECT set_config('lock_timeout', '650ms', true), "
                    "set_config('statement_timeout', '950ms', true)"
                )
            )
            yield
    except TimeoutError:
        raise DatabaseTimeout("Database transaction timed out") from None
    except DBAPIError as exc:
        # lock_not_available and query_canceled may arrive via different DBAPI wrappers.
        if getattr(exc.orig, "sqlstate", None) not in {"55P03", "57014"}:
            raise
        raise DatabaseTimeout("Database statement timed out") from None
