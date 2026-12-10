"""Keep background source eligibility independent of extraction job retention."""

from alembic import op

revision = "20261113_0032"
down_revision = "20261113_0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_event ADD COLUMN background_eligible_at timestamptz")
    op.execute(
        "ALTER TABLE memory_consolidation_opt_in ALTER COLUMN enabled_at SET DEFAULT clock_timestamp()"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE memory_consolidation_opt_in ALTER COLUMN enabled_at SET DEFAULT now()"
    )
    op.drop_column("memory_event", "background_eligible_at")
