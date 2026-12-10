"""Remove legacy cross-scope observations and rebuild affected summaries."""

from alembic import op

revision = "20261113_0029"
down_revision = "20261113_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE memory_item, memory_affect_observation IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        """
        WITH removed AS (
            DELETE FROM memory_affect_observation o USING memory_item m, memory_event e
            WHERE m.id=o.memory_id AND e.id=o.event_id
              AND (e.tenant_id,e.user_id,e.agent_id)<>(m.tenant_id,m.user_id,m.agent_id)
            RETURNING o.memory_id
        )
        UPDATE memory_item m SET (affect, expires_at)=(
            SELECT remaining.affect, LEAST(m.expires_at, remaining.expires_at)
            FROM (SELECT 1) seed
            LEFT JOIN LATERAL (
                SELECT o.affect, max(o.expires_at) OVER () AS expires_at
                FROM memory_affect_observation o
                JOIN memory_event e ON e.id=o.event_id
                WHERE o.memory_id=m.id AND NOT e.prohibited_from_memory
                  AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
                ORDER BY o.observed_at DESC, o.recorded_at DESC, o.event_id LIMIT 1
            ) remaining ON true
        )
        WHERE m.id IN (SELECT memory_id FROM removed)
        """
    )


def downgrade() -> None:
    """Cleared cross-scope data cannot be restored."""
