"""recurring detected on new transactions: source and import of a recurring
record, dismissed patterns and the detection's debounce state (ADR 0076)

Revision ID: 159
Revises: 158
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "159"
down_revision: Union[str, None] = "158"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("recurring_transactions", sa.Column("source", sa.String(20), nullable=True))
    op.add_column(
        "recurring_transactions",
        sa.Column(
            "import_log_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "import_logs.id",
                ondelete="SET NULL",
                name="recurring_transactions_import_log_id_fkey",
            ),
            nullable=True,
        ),
    )
    op.add_column("recurring_transactions", sa.Column("detected_key", sa.String(255), nullable=True))
    op.create_index(
        "ix_recurring_transactions_import_log_id", "recurring_transactions", ["import_log_id"]
    )
    op.create_unique_constraint(
        "uq_recurring_tx_detected_key",
        "recurring_transactions",
        ["workspace_id", "detected_key", "type"],
    )

    op.create_table(
        "recurring_dismissals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("merchant_key", sa.String(255), nullable=False),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "workspace_id", "merchant_key", "direction", name="uq_recurring_dismissals_key"
        ),
    )
    op.create_index("ix_recurring_dismissals_workspace_id", "recurring_dismissals", ["workspace_id"])

    op.create_table(
        "recurring_detection_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_account_ids", sa.JSON(), nullable=True),
    )
    op.create_index(
        "ix_recurring_detection_states_workspace_id",
        "recurring_detection_states",
        ["workspace_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_recurring_detection_states_workspace_id", table_name="recurring_detection_states"
    )
    op.drop_table("recurring_detection_states")
    op.drop_index("ix_recurring_dismissals_workspace_id", table_name="recurring_dismissals")
    op.drop_table("recurring_dismissals")
    op.drop_constraint("uq_recurring_tx_detected_key", "recurring_transactions", type_="unique")
    op.drop_index("ix_recurring_transactions_import_log_id", table_name="recurring_transactions")
    op.drop_column("recurring_transactions", "detected_key")
    op.drop_column("recurring_transactions", "import_log_id")
    op.drop_column("recurring_transactions", "source")
