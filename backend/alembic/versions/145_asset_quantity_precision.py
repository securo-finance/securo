"""Preserve eight decimal places in holding and trade quantities.

Revision ID: 145
Revises: 144
"""

import sqlalchemy as sa
from alembic import op

revision = "145"
down_revision = "144"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "assets", "units", type_=sa.Numeric(17, 8),
        existing_type=sa.Numeric(15, 6), existing_nullable=True,
    )
    op.alter_column(
        "asset_transactions", "quantity", type_=sa.Numeric(20, 8),
        existing_type=sa.Numeric(18, 6), existing_nullable=False,
    )
    # The first default stamps all existing rows. Only new rows use the
    # default installed by the second statement.
    op.add_column(
        "asset_transactions",
        sa.Column("legacy_quantity_precision", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column(
        "asset_transactions", "legacy_quantity_precision",
        existing_type=sa.Boolean(), server_default=sa.false(),
    )


def downgrade() -> None:
    op.alter_column(
        "asset_transactions", "quantity", type_=sa.Numeric(18, 6),
        existing_type=sa.Numeric(20, 8), existing_nullable=False,
    )
    op.alter_column(
        "assets", "units", type_=sa.Numeric(15, 6),
        existing_type=sa.Numeric(17, 8), existing_nullable=True,
    )
    op.drop_column("asset_transactions", "legacy_quantity_precision")
