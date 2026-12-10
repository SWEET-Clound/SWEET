"""Index the oldest unfinished deletion for worker monitoring."""

import sqlalchemy as sa
from alembic import op

revision = "20261122_0048"
down_revision = "20261122_0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_deletion_job_unfinished_created",
        "deletion_job",
        ["created_at"],
        postgresql_where=sa.text("status IN ('pending','retry','processing')"),
    )


def downgrade() -> None:
    op.drop_index("ix_deletion_job_unfinished_created", table_name="deletion_job")
