"""A split another member of the workspace paid, read in another currency.

Ana pays in reais and displays reais; Bruno is in the split and displays
euros. What comes off Ana's row for Bruno is converted at the row's own
ratio, which leaves a fraction of a cent. Each report has to take the same
cents off: summed exactly, the statement (rounded per category) read one
cent below the dashboard (rounded once) and budgets returned values like
208.36417.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.budget import Budget
from app.models.fx_rate import FxRate
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import WorkspaceMember

MONTH = date(2025, 2, 1)


def _cents(value) -> bool:
    return Decimal(str(value)) == Decimal(str(value)).quantize(Decimal("0.01"))


async def _seed(session: AsyncSession, test_user, test_workspace, test_categories):
    """Two R$ 10.03 rows Ana paid, in two categories, split R$ 5.02 to her
    and R$ 5.01 to Bruno. At 5 BRL and 1 EUR per dollar each row reads
    2.01 € to Bruno; the R$ 5.02 that comes off is 1.00598 €, so 1.01 €,
    and Bruno keeps 1.00 € of each row."""
    bruno = test_user
    bruno.preferences = {**(bruno.preferences or {}), "currency_display": "EUR"}
    ana = User(
        id=uuid.uuid4(), email="ana@example.com", hashed_password="x",
        is_active=True, is_superuser=False, is_verified=True,
        preferences={"currency_display": "BRL"},
    )
    session.add(ana)
    await session.flush()
    session.add(WorkspaceMember(
        id=uuid.uuid4(), workspace_id=test_workspace.id, user_id=ana.id, role="editor",
    ))
    for quote, rate in (("BRL", "5"), ("EUR", "1")):
        session.add(FxRate(
            id=uuid.uuid4(), base_currency="USD", quote_currency=quote,
            rate=Decimal(rate), date=MONTH, source="test",
        ))
    group = Group(id=uuid.uuid4(), user_id=ana.id, workspace_id=test_workspace.id, name="Casa")
    account = Account(
        id=uuid.uuid4(), user_id=ana.id, workspace_id=test_workspace.id, name="Ana",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add_all([group, account])
    await session.flush()
    ana_member = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        name="Ana", is_self=True,
    )
    bruno_member = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        name="Bruno", linked_user_id=bruno.id,
    )
    session.add_all([ana_member, bruno_member])
    categories = test_categories[:2]
    for category in categories:
        tx = Transaction(
            id=uuid.uuid4(), user_id=ana.id, workspace_id=test_workspace.id,
            account_id=account.id, category_id=category.id, description="Mercado",
            amount=Decimal("10.03"), amount_primary=Decimal("10.03"), currency="BRL",
            date=date(2025, 2, 10), type="debit", source="manual", status="posted",
            created_at=datetime.now(timezone.utc),
        )
        session.add(tx)
        await session.flush()
        session.add_all([
            TransactionSplit(
                id=uuid.uuid4(), transaction_id=tx.id, workspace_id=test_workspace.id,
                group_member_id=ana_member.id, share_amount=Decimal("5.02"),
            ),
            TransactionSplit(
                id=uuid.uuid4(), transaction_id=tx.id, workspace_id=test_workspace.id,
                group_member_id=bruno_member.id, share_amount=Decimal("5.01"),
            ),
        ])
        session.add(Budget(
            id=uuid.uuid4(), user_id=bruno.id, workspace_id=test_workspace.id,
            category_id=category.id, amount=Decimal("50"), month=MONTH, currency="EUR",
        ))
    await session.commit()
    return categories


@pytest.mark.asyncio
async def test_a_converted_member_split_counts_in_cents_alike_in_every_view(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace,
    test_categories,
):
    categories = await _seed(session, test_user, test_workspace, test_categories)

    summary = await client.get(
        "/api/dashboard/summary", headers=auth_headers, params={"month": MONTH.isoformat()},
    )
    assert summary.status_code == 200, summary.text
    statement = await client.get(
        "/api/reports/category-statement", headers=auth_headers,
        params={"month": "2025-02", "months": 1},
    )
    assert statement.status_code == 200, statement.text
    budgets = await client.get(
        "/api/budgets/comparison", headers=auth_headers, params={"month": MONTH.isoformat()},
    )
    assert budgets.status_code == 200, budgets.text

    # Bruno keeps 1.00 € of each row: the statement's two category lines
    # and the dashboard's one total agree on 2.00.
    assert summary.json()["monthly_expenses_primary"] == 2.0
    assert statement.json()["expenses"]["totals"] == [-2.0]

    by_category = {row["category_id"]: row for row in budgets.json()}
    for category in categories:
        row = by_category[str(category.id)]
        assert Decimal(str(row["actual_amount"])) == Decimal("1.00")
        for field in ("actual_amount", "projected_amount", "prev_month_amount"):
            assert _cents(row[field]), (field, row[field])

    if session.bind.dialect.name == "postgresql":
        # Income vs Expenses groups by month with to_char(), Postgres only.
        report = await client.get(
            "/api/reports/income-expenses", headers=auth_headers,
            params={
                "start_date": MONTH.isoformat(), "end_date": "2025-02-28",
                "interval": "monthly",
            },
        )
        assert report.status_code == 200, report.text
        breakdowns = {b["key"]: b["value"] for b in report.json()["summary"]["breakdowns"]}
        assert breakdowns["expenses"] == 2.0


@pytest.mark.asyncio
async def test_a_converted_settled_credit_counts_in_cents_alike_in_every_view(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace,
    test_categories,
):
    """Two € 10.03 credits stamped R$ 2.01, each settling € 5.02 of a group
    debt. The settled part of each is R$ 1.00598, so R$ 1.01, and R$ 1.00 of
    each credit stays income. Summed exactly, the two parts came to R$ 2.012
    and the statement read 2.01 where the dashboard read 2.00."""
    from app.services.category_statement_service import _settled_credit_offset_by_category

    group = Group(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Casa")
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Euro",
        type="checking", balance=Decimal("0"), currency="EUR",
    )
    session.add_all([group, account])
    await session.flush()
    me = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        name="Me", is_self=True,
    )
    friend = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id, name="Friend",
    )
    session.add_all([me, friend])
    # An income category: what is under test is the settled-income cents,
    # not the income/offset rule (ADR 0087).
    category = test_categories[0]
    category.is_income = True
    for day in (10, 12):
        credit = Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account.id, category_id=category.id, description="Payback",
            amount=Decimal("10.03"), amount_primary=Decimal("2.01"), currency="EUR",
            date=date(2025, 2, day), type="credit", source="manual", status="posted",
            created_at=datetime.now(timezone.utc),
        )
        session.add(credit)
        await session.flush()
        session.add(GroupSettlement(
            id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
            from_member_id=friend.id, to_member_id=me.id, amount=Decimal("5.02"),
            currency="EUR", date=date(2025, 2, day), receiver_transaction_id=credit.id,
        ))
    await session.commit()

    summary = await client.get(
        "/api/dashboard/summary", headers=auth_headers, params={"month": MONTH.isoformat()},
    )
    assert summary.status_code == 200, summary.text
    statement = await client.get(
        "/api/reports/category-statement", headers=auth_headers,
        params={"month": "2025-02", "months": 1},
    )
    assert statement.status_code == 200, statement.text

    assert summary.json()["monthly_income_primary"] == 2.0
    assert statement.json()["income"]["totals"] == [2.0]

    # The lifetime section is decided by the same offset, read over all time.
    lifetime = await _settled_credit_offset_by_category(
        session, test_user.id,
        [Transaction.workspace_id == test_workspace.id, Transaction.date < date(2025, 3, 1)],
    )
    assert lifetime == {category.id: 2.02}


@pytest.mark.asyncio
async def test_a_settled_credit_split_across_categories_keeps_the_dashboard_cents(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace,
    test_categories,
):
    """A R$ 10.00 credit split 5.01 / 4.99 across two categories settles
    R$ 5.00. Rounded line by line the settled parts were 2.51 and 2.50, and
    the statement kept 4.99 of income where the dashboard kept 5.00: the
    credit's 5.00 is rounded once and its cents shared across the lines."""
    from app.models.transaction_category_line import TransactionCategoryLine

    group = Group(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Casa")
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add_all([group, account])
    await session.flush()
    me = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        name="Me", is_self=True,
    )
    friend = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id, name="Friend",
    )
    session.add_all([me, friend])
    credit = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="Payback", has_category_lines=True,
        amount=Decimal("10.00"), amount_primary=Decimal("10.00"), currency="BRL",
        date=date(2025, 2, 10), type="credit", source="manual", status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add(credit)
    await session.flush()
    # Income categories: what is under test is the settled-income cents,
    # not the income/offset rule (ADR 0087).
    for category in test_categories[:2]:
        category.is_income = True
    for position, (category, amount) in enumerate(zip(test_categories[:2], ("5.01", "4.99"))):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=credit.id,
            category_id=category.id, amount=Decimal(amount), position=position,
        ))
    session.add(GroupSettlement(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        from_member_id=friend.id, to_member_id=me.id, amount=Decimal("5.00"),
        currency="BRL", date=date(2025, 2, 10), receiver_transaction_id=credit.id,
    ))
    await session.commit()

    summary = await client.get(
        "/api/dashboard/summary", headers=auth_headers, params={"month": MONTH.isoformat()},
    )
    assert summary.status_code == 200, summary.text
    statement = await client.get(
        "/api/reports/category-statement", headers=auth_headers,
        params={"month": "2025-02", "months": 1},
    )
    assert statement.status_code == 200, statement.text

    assert summary.json()["monthly_income_primary"] == 5.0
    assert statement.json()["income"]["totals"] == [5.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("full", "lines"),
    [
        # Lines reading 0.336, 0.336 and 0.327 in the stamp: sharing the
        # settled 1.00 out in cents (0.34 / 0.33 / 0.33) left one line 0.006
        # that rounded to 0.01 of income.
        ("5.56", ("1.87", "1.87", "1.82")),
        # Lines reading 0.093, 0.013 and 0.894 at their exact share, or
        # 0.09, 0.02 and 0.89 once each line reads in cents (#2183): taking
        # the exact share off a line read in cents left 0.007 of income.
        ("10.00", ("0.93", "0.13", "8.94")),
    ],
)
async def test_a_fully_settled_converted_credit_across_categories_leaves_no_income(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace,
    test_categories, full, lines,
):
    """A credit stamped 1.00, split across three categories and settled in
    full, reads 0.00 of income in the statement, as on the dashboard."""
    from sqlalchemy import func, select

    from app.models.transaction_category_line import TransactionCategoryLine
    from app.services._query_filters import (
        line_category_id,
        line_primary_or_amount,
        with_category_lines,
    )
    from app.services.category_statement_service import _settled_credit_offset_by_category

    group = Group(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Casa")
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Reais",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add_all([group, account])
    await session.flush()
    me = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        name="Me", is_self=True,
    )
    friend = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id, name="Friend",
    )
    session.add_all([me, friend])
    credit = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="Payback", has_category_lines=True,
        amount=Decimal(full), amount_primary=Decimal("1.00"), currency="BRL",
        date=date(2025, 2, 10), type="credit", source="manual", status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add(credit)
    await session.flush()
    # Income categories: what is under test is the settled-income cents, not
    # the income/offset rule (ADR 0087).
    categories = test_categories[:3]
    for category in categories:
        category.is_income = True
    for position, (category, amount) in enumerate(zip(categories, lines)):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=credit.id,
            category_id=category.id, amount=Decimal(amount), position=position,
        ))
    session.add(GroupSettlement(
        id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
        from_member_id=friend.id, to_member_id=me.id, amount=Decimal(full),
        currency="BRL", date=date(2025, 2, 10), receiver_transaction_id=credit.id,
    ))
    await session.commit()

    summary = await client.get(
        "/api/dashboard/summary", headers=auth_headers, params={"month": MONTH.isoformat()},
    )
    assert summary.status_code == 200, summary.text
    statement = await client.get(
        "/api/reports/category-statement", headers=auth_headers,
        params={"month": "2025-02", "months": 1},
    )
    assert statement.status_code == 200, statement.text

    assert summary.json()["monthly_income_primary"] == 0.0
    assert statement.json()["income"]["totals"] == [0.0]
    values = [
        value
        for section in ("income", "expenses")
        for row in statement.json()[section]["rows"]
        for value in row["values"]
    ]
    assert all(value == 0.0 for value in values), values

    # Each line gives up exactly what the statement reads for it, so the
    # lifetime net that picks the section is zero too, not a cent of income
    # in one category.
    filters = [Transaction.workspace_id == test_workspace.id, Transaction.date < date(2025, 3, 1)]
    lifetime = await _settled_credit_offset_by_category(session, test_user.id, filters)
    rows = await session.execute(
        with_category_lines(
            select(line_category_id(), func.abs(line_primary_or_amount())).select_from(Transaction)
        ).where(*filters)
    )
    reads = {cat_id: read for cat_id, read in rows.all()}
    assert round(sum(lifetime.values()), 2) == 1.0
    for category in categories:
        assert lifetime[category.id] == pytest.approx(float(reads[category.id]))


def test_a_converted_part_of_half_a_cent_rounds_away_from_zero():
    """Half a cent rounds up, as the money columns store it, not to the
    even cent: R$ 1.00 of a R$ 2.00 row stamped 0.01 is 0.005, so 0.01."""
    from app.services._query_filters import others_in_stamp

    assert others_in_stamp(Decimal("1.00"), Decimal("2.00"), Decimal("0.01")) == Decimal("0.01")
    assert others_in_stamp(Decimal("1.00"), Decimal("-2.00"), Decimal("-0.05")) == Decimal("0.03")


@pytest.mark.asyncio
async def test_a_part_converted_at_the_day_rate_rounds_half_a_cent_away_from_zero(
    session: AsyncSession,
):
    """A row with no stored conversion goes through the day's rate; half a
    cent there rounds up too (0.01 at 0.5 is 0.005, so 0.01)."""
    from app.services._query_filters import _others_share_in_primary

    day = date(2025, 2, 10)
    row = (uuid.uuid4(), None, "debit", "BRL", Decimal("3.00"), None, day, Decimal("0.01"))
    rates: dict[tuple[str, date], Decimal | None] = {("BRL", day): Decimal("0.5")}
    assert await _others_share_in_primary(session, row, "EUR", rates) == Decimal("0.01")
