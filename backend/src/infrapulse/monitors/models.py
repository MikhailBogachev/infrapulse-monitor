from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    FetchedValue,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from infrapulse.database import Base
from infrapulse.monitors.schemas import Method, MonitorState


class Monitor(Base):
    __tablename__ = "monitor"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        ForeignKeyConstraint(
            ("workspace_id", "id", "schedule_epoch_id"),
            ("schedule_epoch.workspace_id", "schedule_epoch.monitor_id", "schedule_epoch.id"),
            name="fk_monitor_current_schedule_epoch",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("method IN ('GET', 'HEAD')", name="method"),
        CheckConstraint("interval_seconds BETWEEN 30 AND 86400", name="interval"),
        CheckConstraint(
            "timeout_seconds BETWEEN 1 AND 30 AND timeout_seconds <= interval_seconds",
            name="timeout",
        ),
        CheckConstraint("failure_threshold > 0 AND recovery_threshold > 0", name="thresholds"),
        CheckConstraint("configuration_version > 0", name="version"),
        CheckConstraint("failure_streak >= 0 AND recovery_streak >= 0", name="streaks"),
        CheckConstraint("state IN ('PENDING', 'UP', 'DOWN', 'PAUSED')", name="state"),
        CheckConstraint(
            "(next_check_at IS NULL) = (state = 'PAUSED' OR deleted_at IS NOT NULL)",
            name="next_due",
        ),
        Index(
            "ix_monitor_due",
            "next_check_at",
            "id",
            postgresql_where=text("deleted_at IS NULL AND state <> 'PAUSED'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspace.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    method: Mapped[Method] = mapped_column(Text)
    interval_seconds: Mapped[int]
    timeout_seconds: Mapped[int]
    failure_threshold: Mapped[int] = mapped_column(BigInteger)
    recovery_threshold: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[MonitorState] = mapped_column(Text)
    configuration_version: Mapped[int] = mapped_column(BigInteger)
    failure_streak: Mapped[int] = mapped_column(BigInteger)
    recovery_streak: Mapped[int] = mapped_column(BigInteger)
    schedule_epoch_id: Mapped[UUID]
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_sequence: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    last_manual_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=FetchedValue()
    )


class ScheduleEpoch(Base):
    __tablename__ = "schedule_epoch"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "monitor_id"),
            ("monitor.workspace_id", "monitor.id"),
        ),
        CheckConstraint("phase IN ('ACTIVE', 'PAUSED')", name="phase"),
        CheckConstraint("interval_seconds BETWEEN 30 AND 86400", name="interval"),
        CheckConstraint(
            "(phase = 'PAUSED' AND first_due_at IS NULL) OR "
            "(phase = 'ACTIVE' AND first_due_at IS NOT NULL AND first_due_at > started_at "
            "AND first_due_at <= started_at + interval_seconds * interval '1 second')",
            name="first_due",
        ),
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ended_at"),
        Index(
            "uq_schedule_epoch_current",
            "workspace_id",
            "monitor_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(None, "workspace_id", "monitor_id", "started_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    monitor_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    phase: Mapped[str] = mapped_column(Text)
    interval_seconds: Mapped[int]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
