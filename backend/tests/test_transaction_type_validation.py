"""A transaction's type is debit or credit, nothing else.

The API took any string, so "expense" or "banana" was stored. Such a row
counted as an outflow in the balance but in no income or expense total, and
once linked to a refund it broke reports and budgets with a KeyError.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest

import mcp_server.tools  # noqa: F401 -- registers the MCP handlers
from app.core.app_clock import app_today
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

INVALID_TYPES = ["expense", "income", "", "banana"]


def _payload(account_id, type_):
    return {
        "account_id": str(account_id),
        "description": "Lunch",
        "amount": "10.00",
        "date": str(date(2026, 1, 15)),
        "type": type_,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("type_", INVALID_TYPES)
async def test_create_refuses_a_type_other_than_debit_or_credit(
    client, auth_headers, test_account, type_
):
    response = await client.post(
        "/api/transactions", json=_payload(test_account.id, type_), headers=auth_headers
    )

    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("type_", INVALID_TYPES)
async def test_update_refuses_a_type_other_than_debit_or_credit(
    client, auth_headers, test_account, type_
):
    created = await client.post(
        "/api/transactions", json=_payload(test_account.id, "debit"), headers=auth_headers
    )
    assert created.status_code == 201

    response = await client.patch(
        f"/api/transactions/{created.json()['id']}",
        json={"type": type_},
        headers=auth_headers,
    )

    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("type_", ["debit", "credit"])
async def test_create_accepts_debit_and_credit(client, auth_headers, test_account, type_):
    response = await client.post(
        "/api/transactions", json=_payload(test_account.id, type_), headers=auth_headers
    )

    assert response.status_code == 201
    assert response.json()["type"] == type_


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", ["propose_create_transaction", "propose_create_recurring_transaction"]
)
async def test_mcp_proposals_refuse_a_type_other_than_debit_or_credit(
    session, test_user, test_account, tool
):
    result = await REGISTRY[tool].handler(
        session=session, ctx=CallContext(user_id=test_user.id, external=True),
        description="Lunch", amount=10, type="expense", account_id=str(test_account.id),
        apply=True,
        **({"frequency": "monthly", "day_of_month": 5} if "recurring" in tool else {}),
    )

    assert result == {"error": "type must be 'debit' or 'credit'"}


@pytest.mark.asyncio
async def test_reports_and_budgets_survive_an_old_row_with_an_invalid_type(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    """Rows stored before the check keep loading: a refund linked to one is
    left out of the netting, like the row is left out of the totals."""
    month = app_today().replace(day=1)

    def row(type_, amount):
        return Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description="Row", amount=Decimal(amount),
            currency=test_account.currency, date=month, type=type_, source="manual",
        )

    anchor, refund = row("expense", "100"), row("credit", "40")
    session.add_all([anchor, refund])
    await session.flush()
    session.add(
        ReimbursementAllocation(
            workspace_id=test_workspace.id, anchor_id=anchor.id,
            counterpart_id=refund.id, amount=Decimal("40"),
        )
    )
    await session.commit()

    start, end = month.isoformat(), app_today().isoformat()
    for url in [
        f"/api/reports/income-expenses?start_date={start}&end_date={end}",
        f"/api/reports/cash-flow?start_date={start}&end_date={end}",
        f"/api/reports/category-statement?start_date={start}&end_date={end}",
        f"/api/budgets/comparison?month={month.isoformat()}",
        "/api/dashboard/summary",
        "/api/dashboard/spending-by-category",
        "/api/transactions",
    ]:
        response = await client.get(url, headers=auth_headers)
        assert response.status_code == 200, (url, response.text[:300])
