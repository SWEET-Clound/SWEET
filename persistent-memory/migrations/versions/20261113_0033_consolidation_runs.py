"""Deduplicate completed background consolidation runs per consent scope."""

from alembic import op

revision = "20261113_0033"
down_revision = "20261113_0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE memory_consolidation_run (
            tenant_id text NOT NULL,
            user_id text NOT NULL,
            agent_id text NOT NULL,
            source_digest text NOT NULL,
            PRIMARY KEY (tenant_id, user_id, agent_id, source_digest),
            FOREIGN KEY (tenant_id, user_id, agent_id)
                REFERENCES memory_consolidation_opt_in ON DELETE CASCADE
        );
        ALTER TABLE memory_consolidation_run ENABLE ROW LEVEL SECURITY;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                GRANT UPDATE (enabled_at) ON memory_consolidation_opt_in TO memory_worker;
                CREATE POLICY memory_consolidation_run_worker ON memory_consolidation_run
                    TO memory_worker USING (true);
                GRANT SELECT, INSERT ON memory_consolidation_run TO memory_worker;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.drop_table("memory_consolidation_run")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                REVOKE UPDATE (enabled_at) ON memory_consolidation_opt_in FROM memory_worker;
            END IF;
        END $$;
    """)
