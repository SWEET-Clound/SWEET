"""Index eligible user events in conversation order."""

from alembic import op

revision = "20261113_0025"
down_revision = "20261111_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX ix_memory_event_consolidation_sources
        ON memory_event (tenant_id, user_id, agent_id, thread_id, occurred_at DESC, id DESC)
        WHERE source='user' AND NOT prohibited_from_memory AND redacted_at IS NULL
        """
    )


def downgrade() -> None:
    op.drop_index("ix_memory_event_consolidation_sources", table_name="memory_event")
