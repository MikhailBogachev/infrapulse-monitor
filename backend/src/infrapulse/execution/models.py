from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Text,
    func,
    select,
    text,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from infrapulse.database import Base
from infrapulse.monitors.models import Monitor


class ExecutionClaim(Base):
    __tablename__ = "execution_claim"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id"),
            ("monitor.workspace_id", "monitor.id"),
        ),
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id", "reservation_id"),
            ("check_execution.workspace_id", "check_execution.monitor_id", "check_execution.id"),
            name="fk_execution_claim_reservation",
        ),
        Index(
            "ix_execution_claim_legacy_lease",
            "lease_until",
            "monitor_id",
            postgresql_where=text("reservation_id IS NULL AND lease_until IS NOT NULL"),
        ),
        CheckConstraint(
            "configuration_version > 0 AND owner_pid > 1 AND owner_birth >= 0",
            name="identity",
        ),
        CheckConstraint(
            "(network_start_marked_at IS NULL) = (start_lock IS NULL)",
            name="start_marker",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    monitor_id: Mapped[UUID] = mapped_column(primary_key=True)
    reservation_id: Mapped[UUID | None]
    execution_id: Mapped[UUID]
    configuration_version: Mapped[int] = mapped_column(BigInteger)
    schedule_epoch_id: Mapped[UUID]
    owner_generation: Mapped[str] = mapped_column(Text)
    owner_pid: Mapped[int]
    owner_birth: Mapped[int] = mapped_column(BigInteger)
    execution_lock: Mapped[str] = mapped_column(Text)
    start_lock: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    network_start_marked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


@dataclass(frozen=True)
class CheckIdentity:
    workspace_id: UUID
    monitor_id: UUID
    configuration_version: int
    schedule_epoch_id: UUID

    def eligible(self, monitor: Monitor | None) -> bool:
        return (
            monitor is not None
            and monitor.deleted_at is None
            and monitor.state != "PAUSED"
            and self.configuration_version == monitor.configuration_version
            and self.schedule_epoch_id == monitor.schedule_epoch_id
        )


def database_now(session: Session) -> datetime:
    now = session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now
