"""Keep opted-in trace state with pending extraction jobs."""

from alembic import op

revision = "20261121_0044"
down_revision = "20261120_0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE memory_outbox ADD COLUMN tracestate varchar(512)")
    op.execute(
        "CREATE INDEX ix_memory_outbox_tracestate ON memory_outbox (created_at) "
        "WHERE tracestate IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_memory_outbox_tracestate", table_name="memory_outbox")
    op.drop_column("memory_outbox", "tracestate")
