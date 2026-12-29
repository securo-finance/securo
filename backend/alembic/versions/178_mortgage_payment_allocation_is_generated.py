"""track whether a mortgage payment allocation was created automatically by
past loan payment generation (so loan deletion can detach generated breakdowns
while keeping hand-entered breakdowns protected) and support bundled fees
(insurance/escrow) on mortgage payment allocations

Revision ID: 178
Revises: 177
"""

import sqlalchemy as sa

from alembic import op

revision = "178"
down_revision = "177"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "mortgage_payment_allocations",
        sa.Column(
            "is_generated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "mortgage_payment_allocations",
        sa.Column(
            "fees_amount",
            sa.Numeric(15, 2),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_mortgage_payment_fees_nonnegative",
        "mortgage_payment_allocations",
        "fees_amount >= 0",
    )
    op.execute(
        sa.text(
            "UPDATE mortgage_payment_allocations "
            "SET is_generated = true "
            "FROM transactions "
            "WHERE mortgage_payment_allocations.payment_transaction_id = transactions.id "
            "AND transactions.source = 'loan_generated'"
        )
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_mortgage_payment_fees_nonnegative",
        "mortgage_payment_allocations",
        type_="check",
    )
    op.drop_column("mortgage_payment_allocations", "fees_amount")
    op.drop_column("mortgage_payment_allocations", "is_generated")
