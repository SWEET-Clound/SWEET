"""Remove background drafts when a source is withdrawn."""

from alembic import op

revision = "20261113_0035"
down_revision = "20261113_0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DELETE FROM memory_consolidation_run;
        ALTER TABLE memory_consolidation_run ADD COLUMN source_ids uuid[] NOT NULL;
        CREATE INDEX ix_consolidation_run_source_ids
            ON memory_consolidation_run USING gin (source_ids);
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                GRANT SELECT (tenant_id, user_id, agent_id, source_ids), DELETE
                    ON memory_consolidation_run TO memory_app;
                CREATE POLICY memory_consolidation_run_app ON memory_consolidation_run
                TO memory_app USING (
                    tenant_id=current_setting('app.tenant_id', true)
                    AND user_id=current_setting('app.user_id', true)
                    AND agent_id=current_setting('app.agent_id', true)
                );
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                GRANT DELETE ON memory_consolidation_run TO memory_worker;
            END IF;
        END $$;
        CREATE FUNCTION clear_withdrawn_consolidation_runs() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
            DELETE FROM memory_consolidation_run
            WHERE tenant_id=OLD.tenant_id AND user_id=OLD.user_id AND agent_id=OLD.agent_id
              AND source_ids @> ARRAY[OLD.id];
            RETURN NULL;
        END $$;
        CREATE TRIGGER clear_consolidation_runs_on_redaction
            AFTER UPDATE ON memory_event FOR EACH ROW
            WHEN (OLD.background_eligible_at IS NOT NULL AND
                (NEW.prohibited_from_memory OR NEW.redacted_at IS NOT NULL
                 OR NEW.background_eligible_at IS NULL))
            EXECUTE FUNCTION clear_withdrawn_consolidation_runs();
        CREATE TRIGGER clear_consolidation_runs_on_delete
            AFTER DELETE ON memory_event FOR EACH ROW
            WHEN (OLD.background_eligible_at IS NOT NULL)
            EXECUTE FUNCTION clear_withdrawn_consolidation_runs();
    """)


def downgrade() -> None:
    op.execute("""
        DROP TRIGGER clear_consolidation_runs_on_delete ON memory_event;
        DROP TRIGGER clear_consolidation_runs_on_redaction ON memory_event;
        DROP FUNCTION clear_withdrawn_consolidation_runs();
        DROP POLICY IF EXISTS memory_consolidation_run_app ON memory_consolidation_run;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_app') THEN
                REVOKE SELECT (tenant_id, user_id, agent_id, source_ids), DELETE
                    ON memory_consolidation_run FROM memory_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='memory_worker') THEN
                REVOKE DELETE ON memory_consolidation_run FROM memory_worker;
            END IF;
        END $$;
        ALTER TABLE memory_consolidation_run DROP COLUMN source_ids;
    """)
