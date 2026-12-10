"""Restore medium sensitivity from retained decisions for merged memories."""

from alembic import op

revision = "20261126_0051"
down_revision = "20261125_0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE memory_item m
        SET sensitivity='medium'
        WHERE m.sensitivity='low' AND m.status<>'deleting'
          AND EXISTS (
              SELECT 1 FROM memory_candidate_decision d
              WHERE d.stored_memory_id=m.id AND d.sensitivity='medium'
                AND (d.tenant_id,d.user_id,d.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
          )
    """)


def downgrade() -> None:
    # Keep the restored privacy label when rolling back the schema revision.
    pass
