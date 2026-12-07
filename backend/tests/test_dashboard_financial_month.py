"""The dashboard's single-month views follow the workspace's financial month (ADR 0086)."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.models.transaction import Transaction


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
