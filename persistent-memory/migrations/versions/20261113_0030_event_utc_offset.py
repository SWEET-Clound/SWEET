"""Keep the original offset for interpreting relative event times."""

from alembic import op

revision = "20261113_0030"
down_revision = "20261113_0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE memory_event ADD COLUMN occurred_utc_offset_seconds integer "
        "CHECK (occurred_utc_offset_seconds BETWEEN -86399 AND 86399)"
    )


def downgrade() -> None:
    op.drop_column("memory_event", "occurred_utc_offset_seconds")
