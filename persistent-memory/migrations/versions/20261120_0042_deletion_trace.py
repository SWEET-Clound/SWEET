"""Preserve request correlation for asynchronous deletion attempts."""

from alembic import op

revision = "20261120_0042"
down_revision = "20261120_0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE deletion_job ADD COLUMN traceparent varchar(55)")


def downgrade() -> None:
    op.drop_column("deletion_job", "traceparent")
