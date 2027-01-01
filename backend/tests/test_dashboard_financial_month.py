"""The dashboard's single-month views follow the workspace's financial month (ADR 0105)."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.transaction import Transaction
from app.services import budget_service, dashboard_service
from tests.test_net_worth_future_installments import _card, _charge


async def _spend(session, user, account, day: str, amount: str, category_id=None):
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=account.id,
            category_id=category_id,
            description=f"spend {day}",
            amount=Decimal(amount),
            date=datetime.strptime(day, "%Y-%m-%d").date(),
            type="debit",
            source="manual",
            currency=account.currency,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_summary_and_categories_use_the_financial_month(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories
):
    cat = test_categories[0].id
    await _spend(session, test_user, test_account, "2026-09-20", "100.00", cat)  # key 2026-09
    await _spend(session, test_user, test_account, "2026-09-21", "30.00", cat)  # key 2026-10
    await _spend(session, test_user, test_account, "2026-10-20", "20.00", cat)  # key 2026-10
    await _spend(session, test_user, test_account, "2026-10-21", "7.00", cat)  # key 2026-11

    # Default rule: the calendar month.
    resp = await client.get(
        "/api/dashboard/summary", params={"month": "2026-10-01"}, headers=auth_headers
    )
    assert resp.json()["monthly_expenses"] == 27.0

    # Day 21: October is Sep 21 - Oct 20.
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}",
        headers=auth_headers,
        json={"financial_month_mode": "fixed_day", "financial_month_day": 21},
    )
    assert resp.status_code == 200, resp.text

    resp = await client.get(
        "/api/dashboard/summary", params={"month": "2026-10-01"}, headers=auth_headers
    )
    assert resp.json()["monthly_expenses"] == 50.0

    resp = await client.get(
        "/api/dashboard/spending-by-category", params={"month": "2026-10-01"}, headers=auth_headers
    )
    assert sum(row["total"] for row in resp.json()) == 50.0


@pytest.mark.asyncio
async def test_budget_comparison_uses_the_financial_month(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories
):
    cat = test_categories[0].id
    await _spend(session, test_user, test_account, "2026-08-25", "11.00", cat)  # key 2026-09 under day 21
    await _spend(session, test_user, test_account, "2026-09-21", "30.00", cat)  # key 2026-10
    await _spend(session, test_user, test_account, "2026-10-21", "7.00", cat)  # key 2026-11

    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}",
        headers=auth_headers,
        json={"financial_month_mode": "fixed_day", "financial_month_day": 21},
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post(
        "/api/budgets",
        headers=auth_headers,
        json={"category_id": str(cat), "amount": "100.00", "month": "2026-10-01"},
    )
    assert resp.status_code == 201, resp.text

    resp = await client.get(
        "/api/budgets/comparison", params={"month": "2026-10-01"}, headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    row = next(r for r in resp.json() if r["category_id"] == str(cat))
    assert Decimal(row["budget_amount"]) == Decimal("100.00")
    assert Decimal(row["actual_amount"]) == Decimal("30.00")
    assert Decimal(row["prev_month_amount"]) == Decimal("11.00")


async def _day21(client, auth_headers, workspace):
    resp = await client.patch(
        f"/api/workspaces/{workspace.id}",
        headers=auth_headers,
        json={"financial_month_mode": "fixed_day", "financial_month_day": 21},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_trend_and_months_with_data_group_by_financial_month(
    client, auth_headers, session, test_user, test_workspace, test_account, monkeypatch
):
    monkeypatch.setattr(dashboard_service, "app_today", lambda: date(2026, 10, 25))
    await _spend(session, test_user, test_account, "2026-09-20", "100.00")  # key 2026-09
    await _spend(session, test_user, test_account, "2026-09-21", "30.00")  # key 2026-10
    await _spend(session, test_user, test_account, "2026-10-20", "20.00")  # key 2026-10
    await _spend(session, test_user, test_account, "2026-10-21", "7.00")  # key 2026-11
    await _day21(client, auth_headers, test_workspace)

    resp = await client.get("/api/dashboard/monthly-trend", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert {r["month"]: r["expenses"] for r in resp.json()} == {
        "2026-09": 100.0,
        "2026-10": 50.0,
        "2026-11": 7.0,
    }

    resp = await client.get("/api/dashboard/balance-history/months", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == ["2026-09", "2026-10", "2026-11"]


@pytest.mark.asyncio
async def test_balance_history_runs_over_the_financial_month(
    client, auth_headers, session, test_user, test_workspace, test_account, monkeypatch
):
    monkeypatch.setattr(dashboard_service, "app_today", lambda: date(2026, 11, 30))
    await _spend(session, test_user, test_account, "2026-08-21", "1.00")  # day 1 of 2026-09
    await _spend(session, test_user, test_account, "2026-09-21", "30.00")  # day 1 of 2026-10
    await _spend(session, test_user, test_account, "2026-10-20", "20.00")  # last day of 2026-10
    await _day21(client, auth_headers, test_workspace)

    resp = await client.get(
        "/api/dashboard/balance-history",
        params={"month": "2026-10-01", "comparison_months": "2026-09-01"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    current = body["current"]
    assert len(current) == 30  # 21 Sep - 20 Oct
    opening = body["opening_balance"]
    assert current[0]["balance"] == opening - 30.0
    assert current[-1]["balance"] == opening - 50.0
    assert body["comparison_month"] == "2026-09"
    assert len(body["comparison"]) == 31  # 21 Aug - 20 Sep
    assert body["comparison"][0]["balance"] == body["comparison_opening_balance"] - 1.0


@pytest.mark.asyncio
async def test_balance_history_takes_a_held_installment_on_its_day_within_the_span(
    session, test_user, test_workspace, monkeypatch
):
    """A connected card's provider balance holds its installments: over a
    financial month the curve takes the purchase on its day and every day ends
    on that day's snapshot (#2280, ADR 0105)."""
    today = date(2026, 11, 30)
    monkeypatch.setattr(dashboard_service, "app_today", lambda: today)
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    card = await _card(session, test_user, test_workspace, balance="400", credit_limit="5000")
    purchased = date(2026, 9, 25)  # day 5 of the month keyed 2026-10
    for number, billed in ((2, date(2026, 12, 25)), (3, date(2027, 1, 25))):
        await _charge(session, card, 200, billed, purchased=purchased, number=number)

    history = await dashboard_service.get_balance_history(
        session,
        test_workspace.id,
        test_user.id,
        month=date(2026, 10, 1),
        comparison_months=[date(2026, 9, 1)],
    )

    by_day = {point.day: point.balance for point in history.current}
    assert (by_day[4], by_day[5]) == (pytest.approx(0.0), pytest.approx(-400.0))
    for day, balance in by_day.items():
        on = date(2026, 9, 21) + timedelta(days=day - 1)
        snapshot = await dashboard_service._balance_at(session, test_workspace.id, on)
        assert balance == pytest.approx(snapshot), on


@pytest.mark.asyncio
async def test_budget_suggestions_and_rollover_use_financial_months(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories,
    monkeypatch,
):
    monkeypatch.setattr(budget_service, "app_today", lambda: date(2026, 10, 25))
    cat = test_categories[0].id
    await _spend(session, test_user, test_account, "2026-08-21", "10.00", cat)  # key 2026-09
    await _spend(session, test_user, test_account, "2026-09-20", "20.00", cat)  # key 2026-09
    await _spend(session, test_user, test_account, "2026-09-21", "60.00", cat)  # key 2026-10
    await _day21(client, auth_headers, test_workspace)

    # November (21 Oct - 20 Nov) is current; September and October are finished.
    resp = await client.get(
        "/api/budgets/suggestions",
        params={"month": "2026-11-01", "months": 2},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["months_analyzed"] == 2
    row = next(r for r in body["suggestions"] if r["category_id"] == str(cat))
    assert Decimal(row["total_spent"]) == Decimal("90.00")
    assert row["months_with_data"] == 2

    resp = await client.post(
        "/api/budgets",
        headers=auth_headers,
        json={"category_id": str(cat), "amount": "100.00", "month": "2026-10-01"},
    )
    assert resp.status_code == 201, resp.text
    resp = await client.get(
        "/api/budgets/rollover-summary", params={"month": "2026-10-01"}, headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["total_spent"]) == Decimal("60.00")


@pytest.mark.asyncio
async def test_a_row_of_another_account_does_not_bound_the_months_listed(
    session, test_user, test_workspace, test_account, test_categories
):
    """A date no month can be named for, on an account the read leaves out."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    other = Account(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Old",
                    type="checking", balance=Decimal("0"), currency="BRL")
    session.add(other)
    await session.flush()
    for account, on in ((other, date(1, 1, 1)), (test_account, date(2026, 1, 5))):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
            description="row", amount=Decimal("5"), date=on, effective_date=on, type="debit",
            source="manual", status="posted", currency="BRL", created_at=datetime.now(timezone.utc),
        ))
    await session.commit()
    only = [test_account.id]

    trend = await dashboard_service.get_monthly_trend(session, test_workspace.id, test_user.id, account_ids=only)
    months = await dashboard_service.get_balance_history_months(session, test_workspace.id, account_ids=only)

    assert trend and months
