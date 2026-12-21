"""asset_incomes: payouts a holding made, optionally backed by a credit

Revision ID: 172
Revises: 171
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "172"
down_revision = "171"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_incomes",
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
        sa.Column("income_type", sa.String(24), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("tax_withheld", sa.Numeric(15, 2), nullable=False),
        # NULL on a payout linked to a credit: it is paid on the credit's date.
        sa.Column("date", sa.Date(), nullable=True),
        sa.Column("ex_date", sa.Date(), nullable=True),
        sa.Column(
            "cash_transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("cash_amount", sa.Numeric(15, 2), nullable=True),
        sa.Column("cash_basis", sa.String(5), nullable=False, server_default="net"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("cash_transaction_id", "asset_id", name="uq_asset_incomes_cash_asset"),
        sa.CheckConstraint(
            "income_type IN ('dividend', 'interest_on_equity', 'interest', 'distribution',"
            " 'return_of_capital', 'other')",
            name="ck_asset_incomes_type",
        ),
        sa.CheckConstraint(
            "amount > 0 AND tax_withheld >= 0 AND tax_withheld < amount",
            name="ck_asset_incomes_amounts",
        ),
        sa.CheckConstraint(
            "(cash_transaction_id IS NULL AND cash_amount IS NULL AND date IS NOT NULL)"
            " OR (cash_transaction_id IS NOT NULL AND cash_amount IS NOT NULL AND cash_amount > 0"
            " AND date IS NULL)",
            name="ck_asset_incomes_cash_link",
        ),
        sa.CheckConstraint("cash_basis IN ('net', 'gross')", name="ck_asset_incomes_cash_basis"),
    )
    op.create_index("ix_asset_incomes_workspace_id", "asset_incomes", ["workspace_id"])
    op.create_index("ix_asset_incomes_asset_id", "asset_incomes", ["asset_id"])
    op.create_index("ix_asset_incomes_cash_transaction_id", "asset_incomes", ["cash_transaction_id"])


def downgrade() -> None:
    op.drop_table("asset_incomes")
