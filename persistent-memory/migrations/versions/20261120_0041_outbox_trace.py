"""Carry request trace correlation across extraction queue delivery."""

from alembic import op

revision = "20261120_0041"
down_revision = "20261115_0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_outbox ADD COLUMN traceparent varchar(55)")


def downgrade() -> None:
    op.drop_column("memory_outbox", "traceparent")
