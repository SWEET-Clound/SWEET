"""Backfill same-subject L3 conflict markers across producer kinds."""

from alembic import op

revision = "20261121_0045"
down_revision = "20261121_0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX ix_memory_item_active_l3_subject
        ON memory_item (tenant_id, user_id, agent_id, subject_key)
        WHERE status='active' AND layer='L3' AND subject_key IS NOT NULL
    """)
    op.execute(r"""
        INSERT INTO memory_relation (
            tenant_id, user_id, agent_id, from_memory_id, to_memory_id, relation, confidence
        )
        SELECT a.tenant_id, a.user_id, a.agent_id, a.id, b.id,
               'contradicts', LEAST(a.confidence, b.confidence)
        FROM memory_item a
        JOIN memory_item b ON (a.tenant_id, a.user_id, a.agent_id, a.subject_key)
                            = (b.tenant_id, b.user_id, b.agent_id, b.subject_key)
                          AND a.id<b.id
        WHERE a.layer='L3' AND b.layer='L3' AND a.status='active' AND b.status='active'
          AND a.subject_key <> '' AND a.kind <> b.kind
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
    # A relation may have received a user decision since upgrade.
    op.drop_index("ix_memory_item_active_l3_subject", table_name="memory_item")
