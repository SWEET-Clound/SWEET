"""Allow the scoped API role to read background consolidation drafts."""

from alembic import op

revision = "20261113_0036"
down_revision = "20261113_0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                GRANT SELECT (drafts, source_digest) ON memory_consolidation_run TO memory_app;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                REVOKE SELECT (drafts, source_digest) ON memory_consolidation_run FROM memory_app;
            END IF;
        END $$;
    """)
