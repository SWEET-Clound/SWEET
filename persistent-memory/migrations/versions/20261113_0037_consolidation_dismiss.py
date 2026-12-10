"""Allow the scoped API role to dismiss consolidation drafts."""

from alembic import op

revision = "20261113_0037"
down_revision = "20261113_0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                GRANT UPDATE (drafts) ON memory_consolidation_run TO memory_app;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                REVOKE UPDATE (drafts) ON memory_consolidation_run FROM memory_app;
            END IF;
        END $$;
    """)
