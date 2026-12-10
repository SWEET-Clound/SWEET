"""Reject cross-scope affect observation writes."""

from alembic import op

revision = "20261113_0028"
down_revision = "20261113_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION check_memory_affect_source_scope() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM 1 FROM memory_item m
            JOIN memory_event e ON e.id=NEW.event_id
            WHERE m.id=NEW.memory_id
              AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id);
            IF NOT FOUND THEN
                RAISE foreign_key_violation USING MESSAGE='memory_affect_source_scope';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER memory_affect_source_scope
        BEFORE INSERT OR UPDATE OF memory_id, event_id ON memory_affect_observation
        FOR EACH ROW EXECUTE FUNCTION check_memory_affect_source_scope()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER memory_affect_source_scope ON memory_affect_observation")
    op.execute("DROP FUNCTION check_memory_affect_source_scope()")
