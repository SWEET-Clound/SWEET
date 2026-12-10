"""Backfill missing conflict markers for bounded L3 validity windows."""

from alembic import op

revision = "20261120_0043"
down_revision = "20261120_0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
        INSERT INTO memory_relation (
            tenant_id, user_id, agent_id, from_memory_id, to_memory_id, relation, confidence
        )
        SELECT a.tenant_id, a.user_id, a.agent_id, a.id, b.id,
               'contradicts', LEAST(a.confidence, b.confidence)
        FROM memory_item a
        JOIN memory_item b ON (a.tenant_id, a.user_id, a.agent_id, a.subject_key, a.kind)
                            = (b.tenant_id, b.user_id, b.agent_id, b.subject_key, b.kind)
                          AND a.id < b.id
        WHERE a.layer='L3' AND b.layer='L3' AND a.status='active' AND b.status='active'
          AND a.subject_key <> ''
          AND (a.valid_to IS NOT NULL OR b.valid_to IS NOT NULL)
          AND GREATEST(COALESCE(a.valid_from, '-infinity'), COALESCE(b.valid_from, '-infinity'))
              < LEAST(COALESCE(a.valid_to, 'infinity'), COALESCE(b.valid_to, 'infinity'),
                      COALESCE(a.expires_at, 'infinity'), COALESCE(b.expires_at, 'infinity'))
          AND rtrim(lower(regexp_replace(trim(a.statement), '\s+', ' ', 'g')), '。！!. ')
              <> rtrim(lower(regexp_replace(trim(b.statement), '\s+', ' ', 'g')), '。！!. ')
          AND NOT EXISTS (
              SELECT 1 FROM memory_relation r WHERE r.relation='contradicts'
                AND ((r.from_memory_id=a.id AND r.to_memory_id=b.id)
                  OR (r.from_memory_id=b.id AND r.to_memory_id=a.id))
          )
        ON CONFLICT DO NOTHING
    """)


def downgrade() -> None:
    # A backfilled marker may already carry a user decision. Keep it on rollback.
    pass
