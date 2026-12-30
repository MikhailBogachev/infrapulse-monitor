"""Create the scoped publication budget and transactional outbox."""

import sqlalchemy as sa
from alembic import op

revision = "0005_transactional_outbox"
down_revision = "0004_monitor_management"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outbox_budget",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspace.id"), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("reference_id", sa.Uuid(), primary_key=True),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("automated_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_attempts", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint("kind IN ('check', 'transition', 'delivery')", name="kind"),
        sa.CheckConstraint(
            "automated_attempts BETWEEN 0 AND 5 AND total_attempts >= automated_attempts "
            "AND generation >= 0",
            name="counters",
        ),
    )
    op.create_table(
        "outbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("execution_id", sa.Uuid()),
        sa.Column("transition_id", sa.Uuid()),
        sa.Column("delivery_id", sa.Uuid()),
        sa.Column(
            "reference_id",
            sa.Uuid(),
            sa.Computed("coalesce(execution_id, transition_id, delivery_id)", persisted=True),
            nullable=False,
        ),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True)),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("claim_until", sa.DateTime(timezone=True)),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("disposition_at", sa.DateTime(timezone=True)),
        sa.Column("failure_code", sa.String()),
        sa.Column("attempt_count", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("operator_retry", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("operator_replayed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ("workspace_id", "kind", "reference_id"),
            ("outbox_budget.workspace_id", "outbox_budget.kind", "outbox_budget.reference_id"),
            name="fk_outbox_budget",
        ),
        sa.CheckConstraint(
            "num_nonnulls(execution_id, transition_id, delivery_id) = 1 AND "
            "CASE kind WHEN 'check' THEN execution_id IS NOT NULL "
            "WHEN 'transition' THEN transition_id IS NOT NULL "
            "WHEN 'delivery' THEN delivery_id IS NOT NULL ELSE false END",
            name="reference",
        ),
        sa.CheckConstraint("generation >= 0 AND attempt_count >= 0", name="counters"),
        sa.CheckConstraint(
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
        sa.CheckConstraint(
            "(deadline IS NULL OR available_at <= deadline) "
            "AND (claim_until IS NULL OR claim_until > claimed_at)",
            name="timing",
        ),
    )
    for kind, column in (
        ("check", "execution_id"),
        ("transition", "transition_id"),
        ("delivery", "delivery_id"),
    ):
        op.create_index(
            f"uq_outbox_{kind}_generation",
            "outbox",
            ["workspace_id", column, "generation"],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.create_index("ix_outbox_budget", "outbox", ["workspace_id", "kind", "reference_id"])
    op.create_index(
        "ix_outbox_pending_due",
        "outbox",
        ["available_at", "id"],
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_index(
        "ix_outbox_claim_expiry",
        "outbox",
        ["claim_until", "id"],
        postgresql_where=sa.text("state = 'claimed'"),
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (generation, automated_attempts, total_attempts) "
        "ON outbox_budget TO infrapulse_app"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (state, available_at, claimed_at, claim_until, "
        "claim_token, published_at, disposition_at, failure_code, attempt_count, "
        "operator_retry, operator_replayed_at) ON outbox TO infrapulse_app"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE outbox, outbox_budget IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM outbox_budget) THEN
                RAISE EXCEPTION 'Cannot downgrade a populated outbox';
            END IF;
        END $$;
        """)
    op.drop_table("outbox")
    op.drop_table("outbox_budget")
