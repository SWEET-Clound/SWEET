"""Index global recall diagnostic expiry for bounded cleanup."""

from alembic import op

revision = "20261209_0053"
down_revision = "20261201_0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_recall_diagnostic_expiry", "memory_recall_diagnostic", ["created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_recall_diagnostic_expiry", table_name="memory_recall_diagnostic")
