"""Track bounded retrieval reinforcement independently of memory utility."""

from alembic import op

revision = "20261115_0039"
down_revision = "20261115_0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_item ADD COLUMN last_reinforced_at timestamptz")


def downgrade() -> None:
    op.drop_column("memory_item", "last_reinforced_at")
