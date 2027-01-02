from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from infrapulse.database import Base

Origin = Literal["SCHEDULED", "MANUAL"]
Status = Literal["QUEUED", "RUNNING", "COMPLETED", "SKIPPED", "INTERRUPTED"]
ACTIVE = ("QUEUED", "RUNNING")


class CheckExecution(Base):
    __tablename__ = "check_execution"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id"),
            ("monitor.workspace_id", "monitor.id"),
        ),
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id", "schedule_epoch_id"),
            ("schedule_epoch.workspace_id", "schedule_epoch.monitor_id", "schedule_epoch.id"),
        ),
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "monitor_id", "id"),
        UniqueConstraint("workspace_id", "monitor_id", "sequence"),
        UniqueConstraint("workspace_id", "monitor_id", "schedule_epoch_id", "due_at"),
        CheckConstraint(
            "(origin = 'SCHEDULED' AND due_at IS NOT NULL AND requester_id IS NULL) OR "
            "(origin = 'MANUAL' AND due_at IS NULL AND requester_id IS NOT NULL)",
            name="origin",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'SKIPPED', 'INTERRUPTED') "
            "AND (status IN ('QUEUED', 'RUNNING')) = (ended_at IS NULL) "
            "AND (status = 'COMPLETED') = (completed_at IS NOT NULL) "
            "AND (status = 'RUNNING') = (recovery_at IS NOT NULL)",
            name="status",
        ),
        CheckConstraint(
            "sequence > 0 AND configuration_version > 0 AND claims BETWEEN 0 AND 2 "
            "AND deadline > accepted_at",
            name="bounds",
        ),
        Index(
            "uq_check_execution_active",
            "workspace_id",
            "monitor_id",
            unique=True,
            postgresql_where=text("status IN ('QUEUED', 'RUNNING')"),
        ),
        Index(
            "ix_check_execution_manual",
            "workspace_id",
            "monitor_id",
            text("accepted_at DESC"),
            text("id DESC"),
            postgresql_where=text("origin = 'MANUAL'"),
        ),
        Index(
            "ix_check_execution_queue",
            "review_at",
            "id",
            postgresql_where=text("status = 'QUEUED'"),
        ),
        Index(
            "ix_check_execution_recovery",
            "recovery_at",
            "id",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        Index(
            "ix_check_execution_terminal",
            "ended_at",
            "id",
            postgresql_where=text("ended_at IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID]
    monitor_id: Mapped[UUID]
    schedule_epoch_id: Mapped[UUID]
    requester_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id"))
    sequence: Mapped[int] = mapped_column(BigInteger)
    configuration_version: Mapped[int] = mapped_column(BigInteger)
    origin: Mapped[Origin] = mapped_column(Text)
    status: Mapped[Status] = mapped_column(Text)
    claims: Mapped[int]
    diagnostic_code: Mapped[str | None] = mapped_column(Text)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    review_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recovery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ScheduleGap(Base):
    __tablename__ = "schedule_gap"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id", "schedule_epoch_id"),
            ("schedule_epoch.workspace_id", "schedule_epoch.monitor_id", "schedule_epoch.id"),
        ),
        CheckConstraint("first_due_at <= last_due_at AND slot_count > 0", name="range"),
        CheckConstraint("reason IN ('missed', 'busy')", name="reason"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    monitor_id: Mapped[UUID] = mapped_column(primary_key=True)
    schedule_epoch_id: Mapped[UUID] = mapped_column(primary_key=True)
    first_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    last_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    slot_count: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(Text)
