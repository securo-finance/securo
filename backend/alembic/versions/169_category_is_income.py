"""categories.is_income (#1177)

A credit in a category with the flag is income; a credit in any other
category is money back on that category's spending. Categories in the
default income group, and the default salary category, get the flag, in
every language the defaults were seeded in. So does a category whose
transactions are all credits, such as one the person made for freelance
work: without the flag its income would turn into negative spending on the
upgrade. A category that mixes credits and debits is left for the person
to mark.

Revision ID: 169
Revises: 168
"""

import sqlalchemy as sa
from alembic import op

revision = "169"
down_revision = "168"
branch_labels = None
depends_on = None

# The default salary category's names, and the default income group's, as
# app/data/default_categories.json had them when this ran.
_INCOME_CATEGORY_NAMES = (
    'Fizetés és bevételek',
    'Gehalt & Einnahmen',
    'Mzda a príjmy',
    'Mzda a příjmy',
    'Salaire & Revenus',
    'Salario e Ingresos',
    'Salaris & Inkomen',
    'Salary & Income',
    'Salário & Renda',
    'Salário & Rendimentos',
    'Stipendio e Entrate',
    'Wynagrodzenie i Przychody',
    'Μισθός & Εισοδήματα',
    'Зарплата и доходы',
    'Зарплата та доходи',
    'משכורת והכנסות',
    'वेतन और आय',
    '給与・収入',
    '薪资收入',
    '薪金及收入',
)
_INCOME_GROUP_NAMES = (
    'Bevételek',
    'Einkommen',
    'Entrate',
    'Income',
    'Ingresos',
    'Inkomen',
    'Przychody',
    'Príjmy',
    'Příjmy',
    'Renda',
    'Rendimentos',
    'Revenus',
    'Εισόδημα',
    'Доходи',
    'Доходы',
    'הכנסות',
    'आय',
    '収入',
    '收入',
)


def upgrade() -> None:
    op.add_column(
        "categories",
        sa.Column("is_income", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    categories = sa.table(
        "categories",
        sa.column("id"),
        sa.column("name", sa.String),
        sa.column("group_id"),
        sa.column("is_income", sa.Boolean),
    )
    groups = sa.table("category_groups", sa.column("id"), sa.column("name", sa.String))
    in_income_group = sa.select(groups.c.id).where(groups.c.name.in_(_INCOME_GROUP_NAMES))
    transactions = sa.table(
        "transactions",
        sa.column("id"),
        sa.column("category_id"),
        sa.column("type", sa.String),
        sa.column("has_category_lines", sa.Boolean),
    )
    lines = sa.table(
        "transaction_category_lines", sa.column("transaction_id"), sa.column("category_id")
    )

    # The category of every credit and debit row, a split row's through its
    # lines. Read once and grouped: a NOT IN over this union cannot be hashed
    # in Postgres's default work_mem on a large database, and then costs
    # categories x transactions (#2472).
    typed_rows = sa.union_all(
        sa.select(transactions.c.category_id, transactions.c.type).where(
            transactions.c.type.in_(("credit", "debit")),
            transactions.c.category_id.is_not(None),
            transactions.c.has_category_lines.is_(sa.false()),
        ),
        sa.select(lines.c.category_id, transactions.c.type)
        .join(transactions, transactions.c.id == lines.c.transaction_id)
        .where(transactions.c.type.in_(("credit", "debit"))),
    ).subquery("typed_rows")
    # Categories with rows and no debit among them: only credits.
    credit_only = (
        sa.select(typed_rows.c.category_id)
        .group_by(typed_rows.c.category_id)
        .having(sa.func.sum(sa.case((typed_rows.c.type == "debit", 1), else_=0)) == 0)
    )

    op.execute(
        categories.update()
        .where(
            sa.or_(
                categories.c.name.in_(_INCOME_CATEGORY_NAMES),
                categories.c.group_id.in_(in_income_group),
                categories.c.id.in_(credit_only),
            )
        )
        .values(is_income=True)
    )


def downgrade() -> None:
    op.drop_column("categories", "is_income")
