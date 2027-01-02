from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from infrapulse.auth.models import Workspace
from infrapulse.database import Base
from infrapulse.execution.reservations import CheckExecution

WORK_KEY = ("workspace_id", "kind", "reference_id")
REFERENCE_COLUMNS = {
    "check": "execution_id",
    "transition": "transition_id",
    "delivery": "delivery_id",
}


class PublicationBudget(Base):
    __tablename__ = "outbox_budget"
    __table_args__ = (
        CheckConstraint("kind IN ('check', 'transition', 'delivery')", name="kind"),
        CheckConstraint(
            "automated_attempts BETWEEN 0 AND 5 AND total_attempts >= automated_attempts "
            "AND generation >= 0",
            name="counters",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey(Workspace.__table__.c.id), primary_key=True
    )
    kind: Mapped[str] = mapped_column(primary_key=True)
    reference_id: Mapped[UUID] = mapped_column(primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    automated_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    total_attempts: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            WORK_KEY,
            [f"outbox_budget.{column}" for column in WORK_KEY],
            name="fk_outbox_budget",
        ),
        ForeignKeyConstraint(
            ("workspace_id", "execution_id"),
            (CheckExecution.__table__.c.workspace_id, CheckExecution.__table__.c.id),
            name="fk_outbox_check_execution",
        ),
        CheckConstraint(
            "num_nonnulls(execution_id, transition_id, delivery_id) = 1 AND "
            "CASE kind WHEN 'check' THEN execution_id IS NOT NULL "
            "WHEN 'transition' THEN transition_id IS NOT NULL "
            "WHEN 'delivery' THEN delivery_id IS NOT NULL ELSE false END",
            name="reference",
        ),
        CheckConstraint("generation >= 0 AND attempt_count >= 0", name="counters"),
        CheckConstraint(
            "state IN ('pending', 'claimed', 'published', 'quarantined', 'expired', 'superseded') "
            "AND (state = 'claimed') = (claim_token IS NOT NULL) "
            "AND (state = 'claimed') = (claimed_at IS NOT NULL) "
            "AND (state = 'claimed') = (claim_until IS NOT NULL) "
            "AND (state = 'published') = (published_at IS NOT NULL) "
            "AND (state IN ('quarantined', 'expired', 'superseded')) "
            "= (disposition_at IS NOT NULL) "
            "AND (NOT operator_retry OR state IN ('pending', 'claimed'))",
            name="lifecycle",
        ),
        CheckConstraint(
            "(deadline IS NULL OR available_at <= deadline) "
            "AND (claim_until IS NULL OR claim_until > claimed_at)",
            name="timing",
        ),
        Index(
            "ix_outbox_pending_due",
            "available_at",
            "id",
            postgresql_where=text("state = 'pending'"),
        ),
        Index(
            "ix_outbox_claim_expiry",
            "claim_until",
            "id",
            postgresql_where=text("state = 'claimed'"),
        ),
        Index("ix_outbox_budget", *WORK_KEY),
        *(
            Index(
                f"uq_outbox_{kind}_generation",
                "workspace_id",
                column,
                "generation",
                unique=True,
                postgresql_where=text(f"{column} IS NOT NULL"),
            )
            for kind, column in REFERENCE_COLUMNS.items()
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID]
    kind: Mapped[str]
    execution_id: Mapped[UUID | None]
    transition_id: Mapped[UUID | None]
    delivery_id: Mapped[UUID | None]
    reference_id: Mapped[UUID] = mapped_column(
        Computed("coalesce(execution_id, transition_id, delivery_id)", persisted=True)
    )
    generation: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[UUID | None]
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disposition_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None]
    attempt_count: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    operator_retry: Mapped[bool] = mapped_column(server_default=text("false"))
    operator_replayed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
