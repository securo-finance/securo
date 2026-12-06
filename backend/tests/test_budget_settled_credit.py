"""Budgets read a credit a group payback settled the way the Statement does (#798).

The settled part of a credit is a friend paying back their share of a group
expense. The split offset already takes that share off the expense, so it is
not a refund: the budget used to subtract it from the category a second time,
and a category the Statement showed with spending could read 0.00 there.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.services import budget_service, dashboard_service
from app.services.category_statement_service import get_category_statement

MONTH = app_today().replace(day=1)

# A USD account in a BRL workspace at 0.37: the expense and the credit are
# both converted and split across the same three categories.
EXPENSE = ("81.17", "30.03", ["33.00", "4.70", "43.47"])
CREDIT = ("28.22", "10.44", ["9.00", "4.70", "14.52"])


async def _scene(session, user, workspace, settled, day=MONTH):
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Dollars",
        type="checking", balance=Decimal("0"), currency="USD",
    )
    categories = [
        Category(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
            name=name, icon="x", color="#000000",
        )
        for name in ("Food", "Subscriptions", "Shopping")
    ]
    group = Group(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Home")
    session.add_all([account, *categories, group])
    await session.flush()
    me = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=workspace.id, name="Me", is_self=True,
    )
    friend = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=workspace.id, name="Friend")
    session.add_all([me, friend])

    rows = []
    for type_, (amount, primary, lines) in (("debit", EXPENSE), ("credit", CREDIT)):
        row = Transaction(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=account.id,
            description=type_, amount=Decimal(amount), amount_primary=Decimal(primary),
            currency="USD", date=day, type=type_, source="manual",
            has_category_lines=True, created_at=datetime.now(timezone.utc),
        )
        session.add(row)
        await session.flush()
        for position, (category, line) in enumerate(zip(categories, lines)):
            session.add(TransactionCategoryLine(
                workspace_id=workspace.id, transaction_id=row.id, category_id=category.id,
                amount=Decimal(line), position=position,
            ))
        rows.append(row)
    session.add(GroupSettlement(
        id=uuid.uuid4(), group_id=group.id, workspace_id=workspace.id,
        from_member_id=friend.id, to_member_id=me.id, amount=Decimal(settled),
        currency="USD", date=day, receiver_transaction_id=rows[1].id,
    ))
    await session.commit()
    return categories


async def _statement_spending(session, user, workspace) -> dict[str, Decimal]:
    statement = await get_category_statement(
        session, workspace.id, user.id, MONTH, months=1, primary_currency="BRL",
    )
    assert statement.income.rows == []
    return {row.key: -Decimal(str(row.values[0])) for row in statement.expenses.rows}


async def _budget_spending(session, user, workspace) -> dict[str, Decimal]:
    rows = await budget_service.get_budget_vs_actual(session, workspace.id, user.id, MONTH)
    # SQLite sums the cents as floats (16.079999...); Postgres keeps them exact.
    return {
        str(row.category_id): row.actual_amount.quantize(Decimal("0.01"))
        for row in rows
        if row.actual_amount
    }


@pytest.mark.asyncio
async def test_a_credit_settled_in_full_leaves_the_budget_as_the_statement_reads_it(
    session, test_user, test_workspace
):
    categories = await _scene(session, test_user, test_workspace, settled=CREDIT[0])

    statement = await _statement_spending(session, test_user, test_workspace)
    budget = await _budget_spending(session, test_user, test_workspace)

    # The credit is paid back in full, so every category keeps its whole spending.
    assert statement == {
        str(categories[0].id): Decimal("12.21"),
        str(categories[1].id): Decimal("1.74"),
        str(categories[2].id): Decimal("16.08"),
    }
    assert budget == statement
    spending = await dashboard_service.get_spending_by_category(
        session, test_workspace.id, test_user.id, MONTH
    )
    assert {row.category_id: Decimal(str(row.total)) for row in spending} == statement


@pytest.mark.asyncio
async def test_a_credit_settled_in_part_leaves_only_its_remainder_off_the_budget(
    session, test_user, test_workspace
):
    await _scene(session, test_user, test_workspace, settled="14.11")

    statement = await _statement_spending(session, test_user, test_workspace)
    budget = await _budget_spending(session, test_user, test_workspace)

    assert budget == statement
    assert all(amount > 0 for amount in budget.values())
    # Half the credit stays a refund: 30.03 of spending less 5.22 of it.
    assert sum(budget.values()) == Decimal("24.81")


@pytest.mark.asyncio
async def test_suggestions_average_the_same_spending_the_budget_reads(
    session, test_user, test_workspace
):
    last_month = (MONTH - timedelta(days=1)).replace(day=1)
    categories = await _scene(session, test_user, test_workspace, settled=CREDIT[0], day=last_month)

    response = await budget_service.get_budget_suggestions(
        session, test_workspace.id, test_user.id, MONTH, months=1
    )

    assert {
        row.category_id: row.total_spent.quantize(Decimal("0.01"))
        for row in response.suggestions
    } == {
        categories[0].id: Decimal("12.21"),
        categories[1].id: Decimal("1.74"),
        categories[2].id: Decimal("16.08"),
    }
