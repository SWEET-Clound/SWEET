"""Store scope-specific consent for background consolidation."""

from alembic import op

revision = "20261113_0031"
down_revision = "20261113_0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE memory_consolidation_opt_in (
            tenant_id text NOT NULL,
            user_id text NOT NULL,
            agent_id text NOT NULL,
            enabled_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, user_id, agent_id)
        );
        ALTER TABLE memory_consolidation_opt_in ENABLE ROW LEVEL SECURITY;
        CREATE POLICY memory_consolidation_opt_in_scope ON memory_consolidation_opt_in
        USING (
            tenant_id=current_setting('app.tenant_id', true)
            AND user_id=current_setting('app.user_id', true)
            AND agent_id=current_setting('app.agent_id', true)
        );
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                GRANT SELECT, INSERT, DELETE ON memory_consolidation_opt_in TO memory_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                GRANT SELECT ON memory_consolidation_opt_in TO memory_worker;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.drop_table("memory_consolidation_opt_in")
