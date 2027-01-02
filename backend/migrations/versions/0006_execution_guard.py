"""Add the check worker's scoped execution coordination claim."""

import sqlalchemy as sa
from alembic import op

revision = "0006_execution_guard"
down_revision = "0005_transactional_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "execution_claim",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("monitor_id", sa.Uuid(), primary_key=True),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("configuration_version", sa.BigInteger(), nullable=False),
        sa.Column("schedule_epoch_id", sa.Uuid(), nullable=False),
        sa.Column("owner_generation", sa.Text(), nullable=False),
        sa.Column("owner_pid", sa.Integer(), nullable=False),
        sa.Column("owner_birth", sa.BigInteger(), nullable=False),
        sa.Column("execution_lock", sa.Text(), nullable=False),
        sa.Column("start_lock", sa.Text()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("network_start_marked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ("workspace_id", "monitor_id"),
            ("monitor.workspace_id", "monitor.id"),
        ),
        sa.CheckConstraint(
            "configuration_version > 0 AND owner_pid > 1 AND owner_birth >= 0",
            name="identity",
        ),
        sa.CheckConstraint(
            "(network_start_marked_at IS NULL) = (start_lock IS NULL)",
            name="start_marker",
        ),
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (execution_id, configuration_version, schedule_epoch_id, "
        "owner_generation, owner_pid, owner_birth, execution_lock, start_lock, lease_until, "
        "network_start_marked_at) ON execution_claim TO infrapulse_app"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE execution_claim IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM execution_claim WHERE lease_until IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade with unresolved execution claims';
            END IF;
        END $$;
        """)
    op.drop_table("execution_claim")
