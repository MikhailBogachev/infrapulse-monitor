"""Add the installation, account, owned workspace and refresh family schema."""

import sqlalchemy as sa
from alembic import op

revision = "0002_authentication"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "installation_state",
        sa.Column("id", sa.Integer(), autoincrement=False, primary_key=True),
        sa.Column("initialized_at", sa.DateTime(timezone=True)),
        sa.Column("bootstrap_completed", sa.Boolean(), nullable=False),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint(
            "bootstrap_completed = (initialized_at IS NOT NULL)", name="bootstrap_state"
        ),
    )
    op.execute("INSERT INTO installation_state (id, bootstrap_completed) VALUES (1, false)")
    op.create_table(
        "user_account",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "workspace",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.Uuid(),
            sa.ForeignKey("user_account.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_workspace_owner_user_id_id", "workspace", ["owner_user_id", "id"])
    op.create_table(
        "refresh_family",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("user_account.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("current_generation", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoke_reason", sa.String(16)),
        sa.CheckConstraint("current_generation >= 1", name="generation"),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND revoke_reason IS NULL) OR "
            "(revoked_at IS NOT NULL AND revoke_reason IS NOT NULL "
            "AND revoke_reason IN ('logout', 'reuse', 'key_rotation') "
            "AND revoked_at >= created_at)",
            name="revocation",
        ),
    )
    op.create_index("ix_refresh_family_user_id", "refresh_family", ["user_id"])
    op.create_table(
        "refresh_token",
        sa.Column(
            "family_id",
            sa.Uuid(),
            sa.ForeignKey("refresh_family.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("generation", sa.BigInteger(), primary_key=True),
        sa.Column("digest", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("generation >= 1", name="generation"),
        sa.CheckConstraint("octet_length(digest) = 32", name="digest_length"),
        sa.CheckConstraint("expires_at > issued_at", name="expiry"),
        sa.CheckConstraint(
            "consumed_at IS NULL OR (consumed_at >= issued_at AND consumed_at < expires_at)",
            name="consumption",
        ),
    )
    op.create_index("ix_refresh_token_expires_at", "refresh_token", ["expires_at"])
    op.execute("GRANT SELECT ON installation_state TO infrapulse_app")
    op.execute(
        "GRANT SELECT, INSERT ON user_account, refresh_family, refresh_token TO infrapulse_app"
    )
    op.execute("GRANT INSERT ON workspace TO infrapulse_app")
    op.execute("GRANT UPDATE (password_hash) ON user_account TO infrapulse_app")
    op.execute(
        "GRANT UPDATE (current_generation, revoked_at, revoke_reason) "
        "ON refresh_family TO infrapulse_app"
    )
    op.execute("GRANT UPDATE (consumed_at) ON refresh_token TO infrapulse_app")


def downgrade() -> None:
    # Preserve accounts and the permanent bootstrap marker on an initialized installation.
    op.execute("LOCK TABLE installation_state, user_account IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM installation_state WHERE bootstrap_completed
                UNION ALL SELECT 1 FROM user_account
            ) THEN
                RAISE EXCEPTION 'Authentication downgrade requires an empty installation';
            END IF;
        END $$;
        """)
    op.drop_table("refresh_token")
    op.drop_table("refresh_family")
    op.drop_table("workspace")
    op.drop_table("user_account")
    op.drop_table("installation_state")
