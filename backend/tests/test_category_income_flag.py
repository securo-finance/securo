"""The category decides whether a credit is income or money back (#1177).

A month with a salary of 1000 in an income category, a grocery run of 100,
a refund of 30 filed under Groceries and a gift of 50 with no category: the
refund nets Groceries (70 of spending), the salary and the uncategorised
gift stay income (1050), in every view that shows income and expenses.
"""

import uuid
from decimal import Decimal

import pytest

from app.core.app_clock import app_today
from app.models.category import Category
from app.models.transaction import Transaction
from app.services import budget_service, dashboard_service
from app.services.report_service import get_income_expenses_report

MONTH = app_today().replace(day=1)


@pytest.fixture
async def month(session, test_user, test_account, test_workspace):
    async def category(name, is_income=False):
        cat = Category(
            user_id=test_user.id, workspace_id=test_workspace.id,
            name=name, icon="x", color="#000000", is_income=is_income,
        )
        session.add(cat)
        await session.flush()
        return cat

    async def tx(amount, type_, category_id):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description="Row", amount=Decimal(amount),
            currency=test_account.currency, date=MONTH, type=type_,
            source="manual", category_id=category_id,
        ))
        await session.flush()

    salary = await category("Salary", is_income=True)
    groceries = await category("Groceries")
    await tx("1000", "credit", salary.id)
    await tx("100", "debit", groceries.id)
    await tx("30", "credit", groceries.id)
    await tx("50", "credit", None)
    await session.commit()
    return {"salary": salary, "groceries": groceries}


@pytest.mark.asyncio
async def test_dashboard_summary_nets_the_refund(session, test_user, test_workspace, month):
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert summary.monthly_income == pytest.approx(1050.0)
    assert summary.monthly_expenses == pytest.approx(70.0)
    assert summary.monthly_income_primary == pytest.approx(1050.0)
    assert summary.monthly_expenses_primary == pytest.approx(70.0)


@pytest.mark.asyncio
async def test_spending_by_category_nets_the_refund(session, test_user, test_workspace, month):
    spending = await dashboard_service.get_spending_by_category(
        session, test_workspace.id, test_user.id
    )

    assert {row.category_id: row.total for row in spending} == {
        str(month["groceries"].id): pytest.approx(70.0)
    }


@pytest.mark.asyncio
async def test_monthly_trend_nets_the_refund(session, test_user, test_workspace, month):
    trend = await dashboard_service.get_monthly_trend(
        session, test_workspace.id, test_user.id, months=1
    )

    current = next(row for row in trend if row.month == MONTH.strftime("%Y-%m"))
    assert (current.income, current.expenses) == (pytest.approx(1050.0), pytest.approx(70.0))


@pytest.mark.asyncio
async def test_report_nets_the_refund_in_its_category(session, test_user, test_workspace, month):
    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)

    current = next(p for p in report.trend if p.date == MONTH.strftime("%Y-%m"))
    assert current.breakdowns["income"] == pytest.approx(1050.0)
    assert current.breakdowns["expenses"] == pytest.approx(70.0)
    trend = {(item.key, item.group): item.total for item in report.category_trend}
    assert trend[(str(month["groceries"].id), "expenses")] == pytest.approx(70.0)
    assert (str(month["groceries"].id), "income") not in trend


@pytest.mark.asyncio
async def test_budget_nets_only_money_back(session, test_user, test_workspace, month):
    actual = {
        row.category_id: row.actual_amount
        for row in await budget_service.get_budget_vs_actual(session, test_workspace.id, test_user.id)
    }

    assert actual[month["groceries"].id] == Decimal("70")
    # A salary is not a refund on the salary category.
    assert actual.get(month["salary"].id, Decimal("0")) == Decimal("0")


@pytest.mark.asyncio
async def test_list_totals_net_the_refund(client, auth_headers, month):
    response = await client.get("/api/transactions", headers=auth_headers)

    assert response.status_code == 200
    summary = response.json()["summary"]
    assert summary["income"] == pytest.approx(1050.0)
    assert summary["expense"] == pytest.approx(70.0)
    assert summary["net"] == pytest.approx(980.0)


@pytest.mark.asyncio
async def test_flagging_the_category_as_income_turns_the_refund_back_into_income(
    session, test_user, test_workspace, month
):
    month["groceries"].is_income = True
    await session.commit()

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)

    assert summary.monthly_income == pytest.approx(1080.0)
    assert summary.monthly_expenses == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_the_flag_is_read_and_written_through_the_api(client, auth_headers):
    created = await client.post(
        "/api/categories", headers=auth_headers,
        json={"name": "Freelance", "icon": "x", "color": "#000000", "is_income": True},
    )
    assert created.status_code in (200, 201), created.text
    assert created.json()["is_income"] is True

    updated = await client.patch(
        f"/api/categories/{created.json()['id']}", headers=auth_headers, json={"is_income": False},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["is_income"] is False


@pytest.mark.asyncio
async def test_default_income_categories_carry_the_flag(session, test_user, test_workspace):
    from app.services.category_service import create_default_categories

    categories = await create_default_categories(
        session, test_user.id, "en", workspace_id=test_workspace.id
    )

    flagged = {cat.name for cat in categories if cat.is_income}
    assert flagged == {"Salary & Income"}
