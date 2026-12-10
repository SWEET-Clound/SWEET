"""Track when evidence was linked and the expiry supplied by each L1 source."""

from alembic import op

revision = "20261201_0052"
down_revision = "20261126_0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_evidence ADD COLUMN linked_at timestamptz, "
               "ADD COLUMN working_expires_at timestamptz")
    # Old links have no trustworthy insertion timestamp.
    op.execute("ALTER TABLE memory_evidence ALTER COLUMN linked_at SET DEFAULT clock_timestamp()")
    op.execute("ALTER TABLE memory_affect_observation ALTER COLUMN recorded_at SET DEFAULT clock_timestamp()")


def downgrade() -> None:
    op.execute("ALTER TABLE memory_affect_observation ALTER COLUMN recorded_at SET DEFAULT now()")
    op.execute("ALTER TABLE memory_evidence DROP COLUMN linked_at, DROP COLUMN working_expires_at")
