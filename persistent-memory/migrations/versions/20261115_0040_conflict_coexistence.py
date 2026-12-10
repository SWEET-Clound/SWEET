"""Persist user decisions that two memories can coexist."""

from alembic import op

revision = "20261115_0040"
down_revision = "20261115_0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_relation ADD COLUMN resolved_at timestamptz")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                GRANT UPDATE (resolved_at) ON memory_relation TO memory_app;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_column("memory_relation", "resolved_at")
