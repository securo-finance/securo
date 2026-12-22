"""deleted_synced_transactions: the provider ids of synced rows a person
deleted, so the bank sync does not import them again (#2277)

Revision ID: 176
Revises: 175
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "176"
down_revision: Union[str, None] = "175"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "deleted_synced_transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "account_id", "external_id", name="uq_deleted_synced_transactions_key"
        ),
    )
    op.create_index(
        "ix_deleted_synced_transactions_workspace_id",
        "deleted_synced_transactions",
        ["workspace_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_deleted_synced_transactions_workspace_id", table_name="deleted_synced_transactions"
    )
    op.drop_table("deleted_synced_transactions")
