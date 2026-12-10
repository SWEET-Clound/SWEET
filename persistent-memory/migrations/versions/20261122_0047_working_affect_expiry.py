"""Align current L1 expiry with the newest surviving affect observation."""

from alembic import op

revision = "20261122_0047"
down_revision = "20261122_0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        WITH latest AS (
            SELECT DISTINCT ON (o.memory_id) o.memory_id, o.affect, o.expires_at
            FROM memory_affect_observation o
            JOIN memory_item m ON m.id=o.memory_id
            JOIN memory_event e ON e.id=o.event_id
            WHERE m.layer='L1' AND m.status IN ('active','expired','quarantined')
              AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
              AND e.prohibited_from_memory=false
            ORDER BY o.memory_id, o.observed_at DESC, o.recorded_at DESC, o.event_id
        )
        UPDATE memory_item m
        SET affect=latest.affect, expires_at=latest.expires_at,
            status=CASE WHEN m.status IN ('active','expired') THEN
                CASE WHEN latest.expires_at <= now() THEN 'expired' ELSE 'active' END
                ELSE m.status END
        FROM latest WHERE m.id=latest.memory_id
    """)


def downgrade() -> None:
    # Keep the repaired projection and its original observations on rollback.
    pass
