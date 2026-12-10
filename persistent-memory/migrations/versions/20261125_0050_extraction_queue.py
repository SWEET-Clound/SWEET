"""Bound extraction queue observations to indexed job states."""

import sqlalchemy as sa
from alembic import op

revision = "20261125_0050"
down_revision = "20261122_0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_memory_outbox_extract_unfinished_created",
        "memory_outbox",
        ["created_at"],
        postgresql_where=sa.text("kind='extract' AND status IN ('pending','retry','processing')"),
    )
    op.create_index(
        "ix_memory_outbox_extract_failed_completed",
        "memory_outbox",
        ["completed_at"],
        postgresql_where=sa.text("""
            kind='extract' AND status='failed' AND completed_at IS NOT NULL
            AND (error_code IS NULL OR error_code NOT IN ('prohibited_from_memory','source_unavailable'))
        """),
    )


def downgrade() -> None:
    op.drop_index("ix_memory_outbox_extract_failed_completed", table_name="memory_outbox")
    op.drop_index("ix_memory_outbox_extract_unfinished_created", table_name="memory_outbox")
