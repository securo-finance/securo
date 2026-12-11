"""Account figures that say "this month" use the financial month (ADR 0086)."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.api import accounts as accounts_api
from app.models.account import Account
from app.models.transaction import Transaction
from app.services import account_service

TODAY = date(2026, 10, 25)  # financial month 2026-11 starts 21 Oct


@pytest.mark.asyncio
async def test_previous_balance_and_default_windows(
    client, auth_headers, session, test_user, test_workspace, monkeypatch
):
    for module in (account_service, accounts_api):
        monkeypatch.setattr(module, "app_today", lambda: TODAY)
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Cash",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(account)
    for day, amount in ((date(2026, 10, 20), "100"), (date(2026, 10, 21), "7")):
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=account.id,
                description="row",
                amount=Decimal(amount),
                date=day,
                type="credit",
                source="manual",
                currency="BRL",
                created_at=datetime.now(timezone.utc),
            )
        )
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    url = f"/api/accounts/{account.id}"

    resp = await client.get(url, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["previous_balance"] == 100.0  # at the end of 20 Oct

    resp = await client.get(f"{url}/summary", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["monthly_income"] == 7.0

    for path in ("balance-history", "running-balance"):
        resp = await client.get(f"{url}/{path}", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        series = body if isinstance(body, list) else body["series"]
        assert series[0]["date"] == "2026-10-21", path
