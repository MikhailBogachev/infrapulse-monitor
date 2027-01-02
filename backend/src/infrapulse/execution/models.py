from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKeyConstraint, Text
from sqlalchemy.orm import Mapped, mapped_column

from infrapulse.database import Base


class ExecutionClaim(Base):
    __tablename__ = "execution_claim"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id"),
            ("monitor.workspace_id", "monitor.id"),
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
