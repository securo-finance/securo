"""credit_card_bills.payments: the payments the provider lists on a bill

Revision ID: 166
Revises: 165

Null for every existing bill (ADR 0084): the next sync that lists the bill
fills it, and until then the payment credits on the card settle it.
"""
import sqlalchemy as sa

from alembic import op

revision = "166"
down_revision = "165"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("credit_card_bills", sa.Column("payments", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("credit_card_bills", "payments")
