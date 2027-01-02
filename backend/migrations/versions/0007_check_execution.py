"""Add durable check reservations and schedule gaps."""

import sqlalchemy as sa
from alembic import op

revision = "0007_check_execution"
down_revision = "0006_execution_guard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "monitor",
        sa.Column("check_sequence", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("monitor", sa.Column("last_manual_accepted_at", sa.DateTime(timezone=True)))
    op.create_table(
        "check_execution",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("monitor_id", sa.Uuid(), nullable=False),
        sa.Column("schedule_epoch_id", sa.Uuid(), nullable=False),
        sa.Column("requester_id", sa.Uuid(), nullable=True),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("configuration_version", sa.BigInteger(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("claims", sa.Integer(), nullable=False),
        sa.Column("diagnostic_code", sa.Text(), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("review_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recovery_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(origin = 'SCHEDULED' AND "
            "due_at IS NOT NULL AND "
            "requester_id IS NULL) OR (origin = 'MANUAL' AND "
            "due_at IS NULL AND "
            "requester_id IS NOT NULL)",
            name=op.f("ck_check_execution_origin"),
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'SKIPPED', 'INTERRUPTED') AND "
            "(status IN ('QUEUED', 'RUNNING')) = (ended_at IS NULL) AND "
            "(status = 'COMPLETED') = (completed_at IS NOT NULL) AND "
            "(status = 'RUNNING') = (recovery_at IS NOT NULL)",
            name=op.f("ck_check_execution_status"),
        ),
        sa.CheckConstraint(
            "sequence > 0 AND configuration_version > 0 AND claims BETWEEN 0 AND 2 "
            "AND deadline > accepted_at",
            name=op.f("ck_check_execution_bounds"),
        ),
        sa.ForeignKeyConstraint(
            ["requester_id"],
            ["user_account.id"],
            name=op.f("fk_check_execution_requester_id_user_account"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "monitor_id", "schedule_epoch_id"],
            ["schedule_epoch.workspace_id", "schedule_epoch.monitor_id", "schedule_epoch.id"],
            name=op.f(
                "fk_check_execution_workspace_id_monitor_id_schedule_epoch_id_schedule_epoch"
            ),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "monitor_id"],
            ["monitor.workspace_id", "monitor.id"],
            name=op.f("fk_check_execution_workspace_id_monitor_id_monitor"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_check_execution")),
        sa.UniqueConstraint("workspace_id", "id", name=op.f("uq_check_execution_workspace_id_id")),
        sa.UniqueConstraint(
            "workspace_id",
            "monitor_id",
            "id",
            name=op.f("uq_check_execution_workspace_id_monitor_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "monitor_id",
            "schedule_epoch_id",
            "due_at",
            name=op.f("uq_check_execution_workspace_id_monitor_id_schedule_epoch_id_due_at"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "monitor_id",
            "sequence",
            name=op.f("uq_check_execution_workspace_id_monitor_id_sequence"),
        ),
    )
    op.create_index(
        "ix_check_execution_manual",
        "check_execution",
        [
            "workspace_id",
            "monitor_id",
            sa.literal_column("accepted_at DESC"),
            sa.literal_column("id DESC"),
        ],
        unique=False,
        postgresql_where=sa.text("origin = 'MANUAL'"),
    )
    op.create_index(
        "ix_check_execution_queue",
        "check_execution",
        ["review_at", "id"],
        unique=False,
        postgresql_where=sa.text("status = 'QUEUED'"),
    )
    op.create_index(
        "ix_check_execution_recovery",
        "check_execution",
        ["recovery_at", "id"],
        unique=False,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.create_index(
        "ix_check_execution_terminal",
        "check_execution",
        ["ended_at", "id"],
        unique=False,
        postgresql_where=sa.text("ended_at IS NOT NULL"),
    )
    op.create_index(
        "uq_check_execution_active",
        "check_execution",
        ["workspace_id", "monitor_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('QUEUED', 'RUNNING')"),
    )
    op.create_table(
        "schedule_gap",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("monitor_id", sa.Uuid(), nullable=False),
        sa.Column("schedule_epoch_id", sa.Uuid(), nullable=False),
        sa.Column("first_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("slot_count", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.CheckConstraint("reason IN ('missed', 'busy')", name=op.f("ck_schedule_gap_reason")),
        sa.CheckConstraint(
            "first_due_at <= last_due_at AND slot_count > 0", name=op.f("ck_schedule_gap_range")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "monitor_id", "schedule_epoch_id"],
            ["schedule_epoch.workspace_id", "schedule_epoch.monitor_id", "schedule_epoch.id"],
            name=op.f("fk_schedule_gap_workspace_id_monitor_id_schedule_epoch_id_schedule_epoch"),
        ),
        sa.PrimaryKeyConstraint(
            "workspace_id",
            "monitor_id",
            "schedule_epoch_id",
            "first_due_at",
            name=op.f("pk_schedule_gap"),
        ),
    )
    op.add_column("execution_claim", sa.Column("reservation_id", sa.Uuid()))
    op.create_index(
        "ix_execution_claim_legacy_lease",
        "execution_claim",
        ["lease_until", "monitor_id"],
        postgresql_where=sa.text("reservation_id IS NULL AND lease_until IS NOT NULL"),
    )
    op.create_foreign_key(
        "fk_execution_claim_reservation",
        "execution_claim",
        "check_execution",
        ["workspace_id", "monitor_id", "reservation_id"],
        ["workspace_id", "monitor_id", "id"],
    )
    op.create_foreign_key(
        "fk_outbox_check_execution",
        "outbox",
        "check_execution",
        ["workspace_id", "execution_id"],
        ["workspace_id", "id"],
    )
    op.execute(
        "GRANT UPDATE (check_sequence, last_manual_accepted_at) ON monitor TO infrapulse_app"
    )
    op.execute("GRANT UPDATE (reservation_id) ON execution_claim TO infrapulse_app")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (last_due_at, slot_count) ON schedule_gap TO infrapulse_app"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (status, claims, diagnostic_code, started_at, ended_at, "
        "completed_at, review_at, recovery_at) ON check_execution TO infrapulse_app"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE monitor, schedule_gap, check_execution IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM check_execution) OR EXISTS (SELECT 1 FROM schedule_gap) THEN
                RAISE EXCEPTION 'Cannot downgrade a populated check execution ledger';
            END IF;
        END $$;
        """)
    op.drop_constraint("fk_outbox_check_execution", "outbox", type_="foreignkey")
    op.drop_column("execution_claim", "reservation_id")
    op.drop_table("schedule_gap")
    op.drop_table("check_execution")
    op.drop_column("monitor", "last_manual_accepted_at")
    op.drop_column("monitor", "check_sequence")
