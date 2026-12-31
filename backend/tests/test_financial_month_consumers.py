"""Readers that pick a month for themselves pick the financial one (ADR 0105)."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.agents.services import first_look_service
from app.models.account import Account
from app.models.budget import Budget
from app.models.transaction import Transaction
from app.services import (
    admin_service,
    budget_service,
    dashboard_service,
    onboarding_discovery_service,
)
from mcp_server.auth import CallContext
from mcp_server.tools import budgets as budget_tool
from mcp_server.tools import reports as report_tool


def _rule(workspace, day: int) -> None:
    workspace.financial_month_mode = "fixed_day"
    workspace.financial_month_day = day


async def _spend(session, user, workspace, spending, category=None) -> None:
    account = Account(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Conta",
                      type="checking", balance=Decimal("0"), currency="BRL")
    session.add(account)
    await session.flush()
    for on, amount in spending:
        session.add(Transaction(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=account.id,
            category_id=category.id if category else None, description="Gasto", amount=Decimal(amount),
            date=on, type="debit", source="manual", currency="BRL", created_at=datetime.now(timezone.utc),
        ))


@pytest.mark.asyncio
async def test_the_reserve_leaves_out_the_financial_month_under_way(
    session, test_user, test_workspace, monkeypatch
):
    for module in (dashboard_service, onboarding_discovery_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 10, 25))
    _rule(test_workspace, 21)
    # August, September and October in full, then November a few days old.
    await _spend(session, test_user, test_workspace, [
        (date(2026, 7, 25), "100.00"),
        (date(2026, 8, 25), "100.00"),
        (date(2026, 9, 25), "100.00"),
        (date(2026, 10, 22), "10.00"),
    ])
    test_workspace.onboarding = {"audience": "personal", "intents": ["reserve"], "branch": {"months": "6"}}
    await session.commit()

    result = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)

    assert result["finding"]["average_expenses"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_the_first_look_tells_the_financial_months(
    session, test_user, test_workspace, test_categories, monkeypatch
):
    for module in (dashboard_service, first_look_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 10, 25))
    _rule(test_workspace, 21)
    # October's money, then November's, both inside the calendar month of October.
    await _spend(session, test_user, test_workspace, [
        (date(2026, 9, 25), "100.00"),
        (date(2026, 10, 22), "10.00"),
    ], test_categories[0])
    await session.commit()

    facts = await first_look_service.facts(session, test_workspace, test_user.id)

    assert facts["average_month"]["expenses"] == pytest.approx(100.0)
    assert facts["top_categories"]["month"] == "2026-11"
    assert [row["amount"] for row in facts["top_categories"]["rows"]] == [10.0]


@pytest.mark.asyncio
async def test_the_proposed_budget_starts_on_the_financial_month_under_way(
    session, test_user, test_workspace, test_categories, monkeypatch
):
    for module in (dashboard_service, onboarding_discovery_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 10, 25))
    _rule(test_workspace, 21)
    await _spend(session, test_user, test_workspace, [(date(2026, 10, 22), "50.00")], test_categories[0])
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"], "branch": {}}
    await session.commit()

    result = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)
    [proposal] = onboarding_discovery_service.proposals(result, "en")

    assert result["finding"]["month"] == "2026-11"
    assert proposal["proposed"]["month"] == "2026-11-01"


@pytest.mark.asyncio
async def test_a_budget_limit_is_converted_as_of_its_key_month(
    session, test_user, test_workspace, test_categories, monkeypatch
):
    _rule(test_workspace, 21)
    session.add(Budget(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        category_id=test_categories[0].id, amount=Decimal("100.00"), currency="EUR",
        month=date(2026, 10, 1), is_recurring=False,
    ))
    await session.commit()
    converted_on = []

    async def convert(_session, amount, _currency, _target, on):
        converted_on.append(on)
        return Decimal("123.00")

    monkeypatch.setattr(budget_service, "amount_in_currency", convert)

    rows = await budget_service.get_budget_vs_actual(session, test_workspace.id, test_user.id, date(2026, 10, 1))

    [row] = [r for r in rows if r.category_id == test_categories[0].id]
    assert row.budget_amount == Decimal("123.00")
    assert converted_on == [date(2026, 10, 1)]


@pytest.mark.asyncio
async def test_holiday_calendars_are_listed_beside_the_spans(client: AsyncClient, auth_headers):
    response = await client.get("/api/financial-months/holiday-calendars", headers=auth_headers)

    assert response.status_code == 200
    assert "FI" in {row["country"] for row in response.json()}


@pytest.mark.asyncio
async def test_the_comparable_months_reach_back_in_accrual_mode_without_categories(
    session, test_user, test_workspace, monkeypatch
):
    monkeypatch.setattr(dashboard_service, "app_today", lambda: date(2026, 10, 25))
    _rule(test_workspace, 21)
    await admin_service.set_app_setting(session, "credit_card_accounting_mode", "accrual")
    await _spend(session, test_user, test_workspace, [(date(2026, 7, 25), "1.00"), (date(2026, 10, 22), "2.00")])
    await session.commit()

    months = await dashboard_service.get_balance_history_months(session, test_workspace.id)

    assert months == ["2026-08", "2026-11"]


@pytest.mark.asyncio
async def test_suggestions_for_the_last_year_of_the_calendar_are_empty(session, test_user, test_workspace):
    _rule(test_workspace, 21)
    await session.commit()

    result = await budget_service.get_budget_suggestions(
        session, test_workspace.id, test_user.id, date(9999, 12, 1)
    )

    assert result.suggestions == []


@pytest.mark.asyncio
async def test_a_month_before_the_first_date_is_refused(client: AsyncClient, session, test_workspace, auth_headers):
    _rule(test_workspace, 21)
    await session.commit()

    response = await client.get(
        "/api/dashboard/spending-by-category", params={"month": "0001-01-01"}, headers=auth_headers
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_trend_is_empty_when_every_row_is_dated_ahead(
    session, test_user, test_workspace, monkeypatch
):
    monkeypatch.setattr(dashboard_service, "app_today", lambda: date(2026, 10, 5))
    _rule(test_workspace, 21)
    await _spend(session, test_user, test_workspace, [(date(2027, 3, 1), "100.00")])
    await session.commit()

    assert await dashboard_service.get_monthly_trend(session, test_workspace.id, test_user.id) == []
    assert await dashboard_service.get_balance_history_months(session, test_workspace.id) == []


@pytest.mark.asyncio
async def test_the_mcp_tools_default_to_the_financial_month_under_way(
    session, test_user, test_workspace, monkeypatch
):
    # 25 October, with months starting on day 21: the month keyed November.
    for module in (budget_tool, report_tool, dashboard_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 10, 25))
    _rule(test_workspace, 21)
    await session.commit()
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    budgets = await budget_tool.get_budget_vs_actual(session=session, ctx=ctx)
    snapshot = await report_tool.get_dashboard_snapshot(session=session, ctx=ctx)

    assert (budgets["month"], budgets["from"], budgets["to"]) == ("2026-11-01", "2026-10-21", "2026-11-20")
    assert (snapshot["from"], snapshot["to"]) == ("2026-10-21", "2026-11-20")
