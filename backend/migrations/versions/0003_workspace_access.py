"""Allow scoped workspace reads and updates with the runtime role."""

from alembic import op

revision = "0003_workspace_access"
down_revision = "0002_authentication"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "GRANT SELECT (id, owner_user_id, name, created_at, updated_at), "
        "UPDATE (name, updated_at) ON workspace TO infrapulse_app"
    )


def downgrade() -> None:
    op.execute(
        "REVOKE SELECT (id, owner_user_id, name, created_at, updated_at), "
        "UPDATE (name, updated_at) ON workspace FROM infrapulse_app"
    )
