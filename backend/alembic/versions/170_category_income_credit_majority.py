"""Mark as income the categories whose credits outweigh their debits (#1177)

Migration 169 marked a category the person made for income only when all of
its transactions were credits. A salary category with a single fee charged
to it was left out, and on the upgrade every salary in it turned into money
back on that category: income fell to nothing and expenses went negative.
A category whose credits add up to more than its debits holds income, so it
gets the flag too. The sums read what the totals count: amounts in the
primary currency, without transfers, ignored rows or settlement debits. One whose refunds only offset part of its spending, or
all of it, stays money back. Categories that already have the flag keep it.

Revision ID: 170
Revises: 169
"""

import sqlalchemy as sa
from alembic import op

revision = "170"
down_revision = "169"
branch_labels = None
depends_on = None


def upgrade() -> None:
    categories = sa.table(
        "categories", sa.column("id"), sa.column("is_income", sa.Boolean)
    )
    transactions = sa.table(
        "transactions",
        sa.column("id"),
        sa.column("category_id"),
        sa.column("type", sa.String),
        sa.column("amount", sa.Numeric),
        sa.column("amount_primary", sa.Numeric),
        sa.column("has_category_lines", sa.Boolean),
        sa.column("is_ignored", sa.Boolean),
        sa.column("exclude_from_pnl", sa.Boolean),
        sa.column("transfer_pair_id"),
        sa.column("source", sa.String),
    )
    lines = sa.table(
        "transaction_category_lines",
        sa.column("transaction_id"),
        sa.column("category_id"),
        sa.column("amount", sa.Numeric),
    )

    def signed(amount: sa.ColumnElement) -> sa.ColumnElement:
        """A credit adds, a debit takes away."""
        return sa.case(
            (transactions.c.type == "credit", sa.func.abs(amount)),
            (transactions.c.type == "debit", -sa.func.abs(amount)),
            else_=0,
        )

    # The rows the totals count (`counts_as_user_pnl`): no transfers, ignored
    # rows or settlement debits.
    counted = (
        transactions.c.transfer_pair_id.is_(None),
        transactions.c.is_ignored.is_(sa.false()),
        transactions.c.exclude_from_pnl.is_(sa.false()),
        ~sa.and_(transactions.c.source == "settlement", transactions.c.type == "debit"),
    )
    # In the primary currency, as the totals read it; a line by its share of
    # its row. The amount as typed only where the row has no primary amount.
    row_amount = sa.func.coalesce(transactions.c.amount_primary, transactions.c.amount)
    line_amount = sa.func.coalesce(
        lines.c.amount * transactions.c.amount_primary / sa.func.nullif(transactions.c.amount, 0),
        lines.c.amount,
    )

    # Every categorised amount once: a split row through its lines.
    amounts = sa.union_all(
        sa.select(
            transactions.c.category_id.label("category_id"),
            signed(row_amount).label("amount"),
        ).where(
            transactions.c.category_id.is_not(None),
            transactions.c.has_category_lines.is_(sa.false()),
            *counted,
        ),
        sa.select(
            lines.c.category_id.label("category_id"),
            signed(line_amount).label("amount"),
        )
        .join(transactions, transactions.c.id == lines.c.transaction_id)
        .where(*counted),
    ).subquery()
    mostly_credits = (
        sa.select(amounts.c.category_id)
        .group_by(amounts.c.category_id)
        .having(sa.func.sum(amounts.c.amount) > 0)
    )

    op.execute(
        categories.update()
        .where(categories.c.is_income.is_(sa.false()), categories.c.id.in_(mostly_credits))
        .values(is_income=True)
    )


def downgrade() -> None:
    # Which categories 169 had marked is not kept apart, and the flag is the
    # person's to change from here on.
    pass
