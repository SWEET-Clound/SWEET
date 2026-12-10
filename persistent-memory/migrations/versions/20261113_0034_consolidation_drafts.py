"""Store review drafts atomically with their background run."""

from alembic import op

revision = "20261113_0034"
down_revision = "20261113_0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_consolidation_run ADD COLUMN drafts jsonb NOT NULL DEFAULT '[]'")


def downgrade() -> None:
    op.drop_column("memory_consolidation_run", "drafts")
