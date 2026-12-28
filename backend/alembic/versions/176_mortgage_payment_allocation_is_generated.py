"""track whether a mortgage payment allocation was created automatically by
past loan payment generation so loan deletion can detach generated breakdowns
while keeping hand-entered breakdowns protected

Revision ID: 176
Revises: 175
"""

import sqlalchemy as sa

from alembic import op

revision = "176"
down_revision = "175"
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
    op.drop_column("mortgage_payment_allocations", "is_generated")
