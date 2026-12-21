"""Add scoped monitor configuration and schedule epochs."""

import sqlalchemy as sa
from alembic import op

revision = "0004_monitor_management"
down_revision = "0003_workspace_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monitor",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workspace_id",
            sa.Uuid(),
            sa.ForeignKey("workspace.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("failure_threshold", sa.BigInteger(), nullable=False),
        sa.Column("recovery_threshold", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("configuration_version", sa.BigInteger(), nullable=False),
        sa.Column("failure_streak", sa.BigInteger(), nullable=False),
        sa.Column("recovery_streak", sa.BigInteger(), nullable=False),
        sa.Column("schedule_epoch_id", sa.Uuid(), nullable=False),
        sa.Column("next_check_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("workspace_id", "id"),
        sa.CheckConstraint("method IN ('GET', 'HEAD')", name="method"),
        sa.CheckConstraint("interval_seconds BETWEEN 30 AND 86400", name="interval"),
        sa.CheckConstraint(
            "timeout_seconds BETWEEN 1 AND 30 AND timeout_seconds <= interval_seconds",
            name="timeout",
        ),
        sa.CheckConstraint("failure_threshold > 0 AND recovery_threshold > 0", name="thresholds"),
        sa.CheckConstraint("configuration_version > 0", name="version"),
        sa.CheckConstraint("failure_streak >= 0 AND recovery_streak >= 0", name="streaks"),
        sa.CheckConstraint("state IN ('PENDING', 'UP', 'DOWN', 'PAUSED')", name="state"),
        sa.CheckConstraint(
            "(next_check_at IS NULL) = (state = 'PAUSED' OR deleted_at IS NOT NULL)",
            name="next_due",
        ),
    )
    op.create_index(
        "ix_monitor_due",
        "monitor",
        ["next_check_at", "id"],
        postgresql_where=sa.text("deleted_at IS NULL AND state <> 'PAUSED'"),
    )
    op.create_table(
        "schedule_epoch",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("monitor_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("phase", sa.Text(), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("first_due_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ("workspace_id", "monitor_id"), ("monitor.workspace_id", "monitor.id")
        ),
        sa.CheckConstraint("phase IN ('ACTIVE', 'PAUSED')", name="phase"),
        sa.CheckConstraint("interval_seconds BETWEEN 30 AND 86400", name="interval"),
        sa.CheckConstraint(
            "(phase = 'PAUSED' AND first_due_at IS NULL) OR "
            "(phase = 'ACTIVE' AND first_due_at IS NOT NULL AND first_due_at > started_at "
            "AND first_due_at <= started_at + interval_seconds * interval '1 second')",
            name="first_due",
        ),
        sa.CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ended_at"),
    )
    op.create_index(
        "uq_schedule_epoch_current",
        "schedule_epoch",
        ["workspace_id", "monitor_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "ix_schedule_epoch_workspace_id_monitor_id_started_at",
        "schedule_epoch",
        ["workspace_id", "monitor_id", "started_at"],
    )
    op.create_foreign_key(
        "fk_monitor_current_schedule_epoch",
        "monitor",
        "schedule_epoch",
        ["workspace_id", "id", "schedule_epoch_id"],
        ["workspace_id", "monitor_id", "id"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.execute(
        "GRANT SELECT, INSERT (id, workspace_id, name, url, method, interval_seconds, "
        "timeout_seconds, failure_threshold, recovery_threshold, state, configuration_version, "
        "failure_streak, recovery_streak, schedule_epoch_id, next_check_at, "
        "created_at, updated_at), "
        "UPDATE (name, url, method, interval_seconds, timeout_seconds, failure_threshold, "
        "recovery_threshold, state, configuration_version, failure_streak, recovery_streak, "
        "schedule_epoch_id, next_check_at, updated_at) ON monitor TO infrapulse_app"
    )
    op.execute(
        "GRANT SELECT (workspace_id, monitor_id, id), UPDATE (ended_at), "
        "INSERT (workspace_id, monitor_id, id, phase, interval_seconds, started_at, first_due_at) "
        "ON schedule_epoch TO infrapulse_app"
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM monitor) THEN
                RAISE EXCEPTION 'Cannot downgrade a populated monitor schema';
            END IF;
        END $$;
        """)
    op.drop_constraint("fk_monitor_current_schedule_epoch", "monitor", type_="foreignkey")
    op.drop_table("schedule_epoch")
    op.drop_table("monitor")
