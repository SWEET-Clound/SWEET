"""Index recent terminal deletion failures for worker monitoring."""

import sqlalchemy as sa
from alembic import op

revision = "20261122_0049"
down_revision = "20261122_0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_deletion_job_failed_completed",
        "deletion_job",
        ["completed_at"],
        postgresql_where=sa.text("status='failed' AND completed_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_deletion_job_failed_completed", table_name="deletion_job")
