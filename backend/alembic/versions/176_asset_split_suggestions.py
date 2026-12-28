"""asset_split_suggestions: splits a price refresh suggests, for the person to confirm

Revision ID: 176
Revises: 175
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "176"
down_revision = "175"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_split_suggestions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("assets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ticker", sa.String(32), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("old_units", sa.Integer(), nullable=False),
        sa.Column("new_units", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("price_before", sa.Numeric(18, 6), nullable=False),
        sa.Column("price_after", sa.Numeric(18, 6), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "split_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("asset_transactions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("undo", sa.JSON(), nullable=True),
        sa.UniqueConstraint("asset_id", "ticker", "date", name="uq_asset_split_suggestions_asset_ticker_date"),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'dismissed')", name="ck_asset_split_suggestions_status"
        ),
        sa.CheckConstraint("source IN ('listed', 'estimated')", name="ck_asset_split_suggestions_source"),
        sa.CheckConstraint(
            "old_units > 0 AND new_units > 0 AND old_units <> new_units",
            name="ck_asset_split_suggestions_units",
        ),
    )
    op.create_index("ix_asset_split_suggestions_workspace_id", "asset_split_suggestions", ["workspace_id"])


def downgrade() -> None:
    op.drop_table("asset_split_suggestions")
