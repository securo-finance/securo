"""Category statement, budget alerts and MCP tools under a financial month (ADR 0105)."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.budget import Budget
from app.models.notification import Notification
from app.models.transaction import Transaction
from app.services import budget_service, category_statement_service, notification_service
from mcp_server.auth import CallContext
from mcp_server.tools import aggregate as aggregate_tool
from mcp_server.tools import budgets as budget_tool

TODAY = date(2026, 10, 25)  # financial month 2026-11 (21 Oct - 20 Nov)


async def _day21(session, workspace):
    workspace.financial_month_mode = "fixed_day"
    workspace.financial_month_day = 21
    await session.commit()


async def _spend(session, user, account, day: date, amount: str, category_id):
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=account.id,
            category_id=category_id,
            description="row",
            amount=Decimal(amount),
            date=day,
            type="debit",
            source="manual",
            currency=account.currency,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_category_statement_columns_are_financial_months(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories,
    monkeypatch,
):
    monkeypatch.setattr(category_statement_service, "app_today", lambda: TODAY)
    cat = test_categories[0].id
    await _spend(session, test_user, test_account, date(2026, 10, 20), "20", cat)  # 2026-10
    await _spend(session, test_user, test_account, date(2026, 10, 21), "7", cat)  # 2026-11
    await _day21(session, test_workspace)

    resp = await client.get(
        "/api/reports/category-statement", params={"months": 2}, headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["months"] == ["2026-11", "2026-10"]
    assert body["expenses"]["totals"] == [-7.0, -20.0]


@pytest.mark.asyncio
async def test_mcp_tools_use_financial_months(
    session, test_user, test_workspace, test_account, test_categories, monkeypatch
):
    monkeypatch.setattr(budget_tool, "app_today", lambda: TODAY)
    cat = test_categories[0].id
    await _spend(session, test_user, test_account, date(2026, 10, 20), "20", cat)
    await _spend(session, test_user, test_account, date(2026, 10, 21), "7", cat)
    session.add(
        Budget(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            category_id=cat,
            amount=Decimal("100"),
            month=date(2026, 11, 1),
        )
    )
    await _day21(session, test_workspace)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    result = await budget_tool.get_budget_vs_actual(session=session, ctx=ctx)
    assert (result["month"], result["from"], result["to"]) == (
        "2026-11-01",
        "2026-10-21",
        "2026-11-20",
    )

    grouped = await aggregate_tool.aggregate(session=session, ctx=ctx, group_by="month")
    assert {row["bucket"]: row["value"] for row in grouped["items"]} == {
        "2026-10": 20.0,
        "2026-11": 7.0,
    }


@pytest.mark.asyncio
async def test_budget_alerts_check_the_current_financial_month(
    session, test_user, test_workspace, test_account, test_categories, monkeypatch
):
    for module in (notification_service, budget_service):
        monkeypatch.setattr(module, "app_today", lambda: TODAY)
    cat = test_categories[0].id
    # Spent on 21 Oct, which belongs to November's financial month.
    await _spend(session, test_user, test_account, date(2026, 10, 21), "100", cat)
    session.add(
        Budget(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            category_id=cat,
            amount=Decimal("100"),
            month=date(2026, 11, 1),
        )
    )
    await _day21(session, test_workspace)

    await notification_service.evaluate_workspace(session, test_workspace.id)

    rows = (
        await session.execute(select(Notification).where(Notification.kind == "budget_threshold"))
    ).scalars().all()
    assert [(row.data["month"], row.data["threshold"]) for row in rows] == [("2026-11-01", 100)]


@pytest.mark.asyncio
async def test_mcp_month_groups_leave_out_a_row_added_after_the_bounds_were_read(
    session, test_user, test_workspace, test_account, test_categories, monkeypatch
):
    cat = test_categories[0].id
    await _spend(session, test_user, test_account, date(2026, 10, 20), "20", cat)
    await _day21(session, test_workspace)
    build = aggregate_tool.financial_month.key_expression

    def import_lands_first(*args, **kwargs):
        # Pending until the aggregation query flushes it, past the bounds read.
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, category_id=cat, description="late", amount=Decimal("5"),
            date=date(2026, 10, 21), type="debit", source="manual", currency=test_account.currency,
            created_at=datetime.now(timezone.utc),
        ))
        return build(*args, **kwargs)

    monkeypatch.setattr(aggregate_tool.financial_month, "key_expression", import_lands_first)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    grouped = await aggregate_tool.aggregate(session=session, ctx=ctx, group_by="month")

    assert [(row["bucket"], row["value"]) for row in grouped["items"]] == [("2026-10", 20.0)]


@pytest.mark.asyncio
async def test_mcp_month_groups_of_an_empty_ledger_are_empty_for_any_dates(
    session, test_user, test_workspace
):
    await _day21(session, test_workspace)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    grouped = await aggregate_tool.aggregate(
        session=session, ctx=ctx, group_by="month", from_date="9999-12-01", to_date="9999-12-31"
    )

    assert grouped["items"] == []


@pytest.mark.asyncio
async def test_mcp_month_groups_leave_out_a_date_centuries_ahead(
    session, test_user, test_workspace, test_account
):
    await _day21(session, test_workspace)
    await _spend(session, test_user, test_account, date(2026, 10, 21), "7", None)
    await _spend(session, test_user, test_account, date(9999, 12, 31), "1", None)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    grouped = await aggregate_tool.aggregate(session=session, ctx=ctx, group_by="month")

    assert [(row["bucket"], row["value"]) for row in grouped["items"]] == [("2026-11", 7.0)]


@pytest.mark.asyncio
async def test_mcp_month_groups_take_their_bounds_from_the_rows_asked_for(
    session, test_user, test_workspace, test_account
):
    await _day21(session, test_workspace)
    other = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Old",
        type="checking", balance=Decimal("0"), currency=test_account.currency,
    )
    session.add(other)
    await session.commit()
    # A date no financial month can be named for, on an account left out.
    await _spend(session, test_user, other, date(1, 1, 1), "1", None)
    await _spend(session, test_user, test_account, date(2026, 10, 21), "7", None)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    grouped = await aggregate_tool.aggregate(
        session=session, ctx=ctx, group_by="month", account_ids=[str(test_account.id)]
    )

    assert [(row["bucket"], row["value"]) for row in grouped["items"]] == [("2026-11", 7.0)]


@pytest.mark.asyncio
async def test_mcp_month_groups_leave_out_a_date_typed_centuries_back(
    session, test_user, test_workspace, test_account
):
    await _day21(session, test_workspace)
    await _spend(session, test_user, test_account, date(1, 1, 5), "1", None)
    await _spend(session, test_user, test_account, date(2026, 10, 21), "7", None)
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)

    grouped = await aggregate_tool.aggregate(session=session, ctx=ctx, group_by="month")

    assert [(row["bucket"], row["value"]) for row in grouped["items"]] == [("2026-11", 7.0)]
