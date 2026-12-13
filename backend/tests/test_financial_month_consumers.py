"""Readers that pick a month for themselves pick the financial one (ADR 0094)."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.models.account import Account
from app.models.budget import Budget
from app.models.transaction import Transaction
from app.services import budget_service, dashboard_service, onboarding_discovery_service


def _rule(workspace, day: int) -> None:
    workspace.financial_month_mode = "fixed_day"
    workspace.financial_month_day = day


@pytest.mark.asyncio
async def test_the_reserve_leaves_out_the_financial_month_under_way(
    session, test_user, test_workspace, monkeypatch
):
    for module in (dashboard_service, onboarding_discovery_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 10, 25))
    _rule(test_workspace, 21)
    account = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Conta",
                      type="checking", balance=Decimal("0"), currency="BRL")
    session.add(account)
    await session.flush()
    # August, September and October in full, then November a few days old.
    for on, amount in (
        (date(2026, 7, 25), "100.00"),
        (date(2026, 8, 25), "100.00"),
        (date(2026, 9, 25), "100.00"),
        (date(2026, 10, 22), "10.00"),
    ):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
            description="Gasto", amount=Decimal(amount), date=on, type="debit", source="manual",
            currency="BRL", created_at=datetime.now(timezone.utc),
        ))
    test_workspace.onboarding = {"audience": "personal", "intents": ["reserve"], "branch": {"months": "6"}}
    await session.commit()

    result = await onboarding_discovery_service.discover(session, test_workspace, test_user.id)

    assert result["finding"]["average_expenses"] == pytest.approx(100.0)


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
        return amount

    monkeypatch.setattr(budget_service, "amount_in_currency", convert)

    await budget_service.get_budget_vs_actual(session, test_workspace.id, test_user.id, date(2026, 10, 1))

    assert converted_on == [date(2026, 10, 1)]


@pytest.mark.asyncio
async def test_holiday_calendars_are_listed_beside_the_spans(client: AsyncClient, auth_headers):
    response = await client.get("/api/financial-months/holiday-calendars", headers=auth_headers)

    assert response.status_code == 200
    assert "FI" in {row["country"] for row in response.json()}
