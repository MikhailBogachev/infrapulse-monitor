from alembic import context
from infrapulse.auth import models  # noqa: F401
from infrapulse.config import Settings
from infrapulse.database import Base
from infrapulse.execution import models as execution_models  # noqa: F401
from infrapulse.execution import reservations  # noqa: F401
from infrapulse.messaging import models as messaging_models  # noqa: F401
from infrapulse.monitors import models as monitor_models  # noqa: F401
from sqlalchemy import create_engine, pool, text
from sqlalchemy.exc import SQLAlchemyError


def run_migrations() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Run this migration against a live PostgreSQL database")
    engine = create_engine(
        Settings.load("migration").database_url,
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args={"connect_timeout": 5},
    )
    try:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '10s'"))
            connection.execute(text("SELECT pg_advisory_xact_lock(487342601)"))
            context.configure(connection=connection, target_metadata=Base.metadata)
            context.run_migrations()
    except SQLAlchemyError:
        raise RuntimeError("PostgreSQL migration failed") from None
    finally:
        engine.dispose()


run_migrations()
