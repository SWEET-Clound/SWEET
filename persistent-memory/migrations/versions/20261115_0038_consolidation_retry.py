"""Persist background consolidation retry times."""

from alembic import op

revision = "20261115_0038"
down_revision = "20261113_0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_consolidation_run ADD COLUMN retry_at timestamptz")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                GRANT UPDATE (retry_at, drafts) ON memory_consolidation_run TO memory_worker;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("DELETE FROM memory_consolidation_run WHERE retry_at IS NOT NULL")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                REVOKE UPDATE (retry_at, drafts) ON memory_consolidation_run FROM memory_worker;
            END IF;
        END $$;
    """)
    op.drop_column("memory_consolidation_run", "retry_at")
