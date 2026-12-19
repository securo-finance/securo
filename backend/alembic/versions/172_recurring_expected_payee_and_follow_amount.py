"""Expected payee and last confirmed amount (and when it was paid) for recurring bills.

Revision ID: 172
Revises: 171
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "172"
down_revision = "171"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recurring_transactions", sa.Column("payee_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key("fk_recurring_transactions_payee_id", "recurring_transactions", "payees", ["payee_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_recurring_transactions_payee_id", "recurring_transactions", ["payee_id"])
    op.add_column("recurring_transactions", sa.Column("follow_last_amount", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("recurring_transactions", sa.Column("last_followed_on", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("recurring_transactions", "last_followed_on")
    op.drop_column("recurring_transactions", "follow_last_amount")
    op.drop_index("ix_recurring_transactions_payee_id", table_name="recurring_transactions")
    op.drop_constraint("fk_recurring_transactions_payee_id", "recurring_transactions", type_="foreignkey")
    op.drop_column("recurring_transactions", "payee_id")
