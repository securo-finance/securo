"""the financial month rule on the workspace: which span it groups as one month
(issue #969, ADR 0094)

All four columns null is the calendar month.

Revision ID: 172
Revises: 171
"""

import sqlalchemy as sa

from alembic import op

revision = "172"
down_revision = "171"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("financial_month_mode", sa.String(24), nullable=True))
    op.add_column("workspaces", sa.Column("financial_month_day", sa.Integer(), nullable=True))
    op.add_column(
        "workspaces", sa.Column("financial_month_shift_to_banking_day", sa.Boolean(), nullable=True)
    )
    op.add_column(
        "workspaces", sa.Column("financial_month_holiday_calendar", sa.String(32), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("workspaces", "financial_month_holiday_calendar")
    op.drop_column("workspaces", "financial_month_shift_to_banking_day")
    op.drop_column("workspaces", "financial_month_day")
    op.drop_column("workspaces", "financial_month_mode")
