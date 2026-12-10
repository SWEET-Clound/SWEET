"""Remove structured affect from longer-lived memory layers."""

from alembic import op

revision = "20261113_0026"
down_revision = "20261113_0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE memory_item, memory_affect_observation IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        """
        DELETE FROM memory_affect_observation o USING memory_item m
        WHERE m.id=o.memory_id AND m.layer<>'L1'
        """
    )
    op.execute("UPDATE memory_item SET affect=NULL WHERE layer<>'L1' AND affect IS NOT NULL")
    op.create_check_constraint(
        "ck_memory_item_affect_l1", "memory_item", "layer='L1' OR affect IS NULL"
    )


def downgrade() -> None:
    op.drop_constraint("ck_memory_item_affect_l1", "memory_item", type_="check")
