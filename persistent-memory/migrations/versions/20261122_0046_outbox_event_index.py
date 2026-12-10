"""Index lookup of extraction jobs by source event."""

from alembic import op

revision = "20261122_0046"
down_revision = "20261121_0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_memory_outbox_event_id_job_id", "memory_outbox", ["event_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_memory_outbox_event_id_job_id", table_name="memory_outbox")
