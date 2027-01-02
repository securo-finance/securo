"""A transaction's type is debit or credit, nothing else.

The API took any string, so "expense" or "banana" was stored. Such a row
counted as an outflow in the balance but in no income or expense total, and
once linked to a refund it broke reports and budgets with a KeyError.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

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


def _stored_row(test_user, test_workspace, test_account, type_, amount):
    return Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Row", amount=Decimal(amount),
        currency=test_account.currency, date=date(2026, 1, 15), type=type_,
        source="manual",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("old_end", ["anchor", "counterpart"])
async def test_a_link_with_an_old_row_of_another_type_is_refused(
    client, session, auth_headers, test_user, test_workspace, test_account, old_end
):
    """Neither end of a link may be a row stored as "expense": the netting
    places only debits and credits, so such a link would count nowhere."""
    old = _stored_row(test_user, test_workspace, test_account, "expense", "100")
    other = _stored_row(
        test_user, test_workspace, test_account,
        "credit" if old_end == "anchor" else "debit", "40",
    )
    session.add_all([old, other])
    await session.commit()
    anchor, counterpart = (old, other) if old_end == "anchor" else (other, old)

    response = await client.put(
        f"/api/transactions/{anchor.id}/reimbursements",
        json={"allocations": [{"counterpart_id": str(counterpart.id), "amount": "40.00"}]},
        headers=auth_headers,
    )

    assert response.status_code == 422, response.text
    links = await session.scalar(select(func.count()).select_from(ReimbursementAllocation))
    assert links == 0


@pytest.mark.asyncio
async def test_an_old_link_on_a_row_of_another_type_can_still_be_undone(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    anchor = _stored_row(test_user, test_workspace, test_account, "expense", "100")
    refund = _stored_row(test_user, test_workspace, test_account, "credit", "40")
    session.add_all([anchor, refund])
    await session.flush()
    session.add(
        ReimbursementAllocation(
            workspace_id=test_workspace.id, anchor_id=anchor.id,
            counterpart_id=refund.id, amount=Decimal("40"),
        )
    )
    await session.commit()

    response = await client.put(
        f"/api/transactions/{anchor.id}/reimbursements",
        json={"allocations": []},
        headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    session.expire_all()
    links = await session.scalar(select(func.count()).select_from(ReimbursementAllocation))
    assert links == 0


@pytest.mark.asyncio
async def test_an_old_row_that_already_has_refunds_is_refused_as_a_type_error(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    """The type is checked before the chain rules, so an "expense" row with a
    link of its own still gets the 422, not the chain's 400."""
    old = _stored_row(test_user, test_workspace, test_account, "expense", "100")
    its_refund = _stored_row(test_user, test_workspace, test_account, "credit", "10")
    anchor = _stored_row(test_user, test_workspace, test_account, "credit", "50")
    session.add_all([old, its_refund, anchor])
    await session.flush()
    session.add(
        ReimbursementAllocation(
            workspace_id=test_workspace.id, anchor_id=old.id,
            counterpart_id=its_refund.id, amount=Decimal("10"),
        )
    )
    await session.commit()

    response = await client.put(
        f"/api/transactions/{anchor.id}/reimbursements",
        json={"allocations": [{"counterpart_id": str(old.id), "amount": "40.00"}]},
        headers=auth_headers,
    )

    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_an_old_row_of_another_type_is_never_offered_for_a_link(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    debit = _stored_row(test_user, test_workspace, test_account, "debit", "100")
    refund = _stored_row(test_user, test_workspace, test_account, "credit", "40")
    old = _stored_row(test_user, test_workspace, test_account, "expense", "40")
    session.add_all([debit, refund, old])
    await session.commit()

    offered = await client.get(
        f"/api/transactions/{debit.id}/reimbursement-candidates", headers=auth_headers
    )
    from_old = await client.get(
        f"/api/transactions/{old.id}/reimbursement-candidates", headers=auth_headers
    )

    assert offered.status_code == 200, offered.text
    assert [row["id"] for row in offered.json()] == [str(refund.id)]
    assert from_old.status_code == 200, from_old.text
    assert from_old.json() == []


def _recurring_payload(account_id, type_):
    return {
        "account_id": str(account_id),
        "description": "Rent",
        "amount": "1000.00",
        "frequency": "monthly",
        "start_date": str(date(2026, 1, 5)),
        "type": type_,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("type_", INVALID_TYPES)
async def test_recurring_create_and_update_refuse_a_type_other_than_debit_or_credit(
    client, auth_headers, test_account, type_
):
    created = await client.post(
        "/api/recurring-transactions",
        json=_recurring_payload(test_account.id, type_),
        headers=auth_headers,
    )
    assert created.status_code == 422, created.text

    valid = await client.post(
        "/api/recurring-transactions",
        json=_recurring_payload(test_account.id, "debit"),
        headers=auth_headers,
    )
    assert valid.status_code == 201, valid.text
    updated = await client.patch(
        f"/api/recurring-transactions/{valid.json()['id']}",
        json={"type": type_},
        headers=auth_headers,
    )
    assert updated.status_code == 422, updated.text


@pytest.mark.asyncio
@pytest.mark.parametrize("type_", INVALID_TYPES)
async def test_import_confirm_refuses_a_type_other_than_debit_or_credit(
    client, session, auth_headers, test_account, type_
):
    response = await client.post(
        "/api/transactions/import",
        json={
            "account_id": str(test_account.id),
            "transactions": [_payload(test_account.id, type_)],
        },
        headers=auth_headers,
    )

    assert response.status_code == 422, response.text
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 0
