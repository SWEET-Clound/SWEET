"""Require affect observations to reference working memory."""

from alembic import op

revision = "20261113_0027"
down_revision = "20261113_0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_memory_item_id_layer", "memory_item", ["id", "layer"])
    op.execute(
        """
        ALTER TABLE memory_affect_observation
            ADD COLUMN memory_layer text GENERATED ALWAYS AS ('L1'::text) STORED,
            ADD CONSTRAINT fk_memory_affect_working_layer
                FOREIGN KEY (memory_id, memory_layer) REFERENCES memory_item (id, layer)
                ON DELETE CASCADE,
            DROP CONSTRAINT memory_affect_observation_memory_id_fkey
        """
    )


def downgrade() -> None:
    op.create_foreign_key(
        "memory_affect_observation_memory_id_fkey", "memory_affect_observation",
        "memory_item", ["memory_id"], ["id"], ondelete="CASCADE",
    )
    op.drop_constraint(
        "fk_memory_affect_working_layer", "memory_affect_observation", type_="foreignkey"
    )
    op.drop_column("memory_affect_observation", "memory_layer")
    op.drop_constraint("uq_memory_item_id_layer", "memory_item", type_="unique")
