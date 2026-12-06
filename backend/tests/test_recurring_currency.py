"""A recurring transaction's currency follows the transaction rule (#497).

An explicit null on PATCH reached the NOT NULL column and answered 500, and
"", "ZZ", "ZZZ" and "brl" were stored as typed. A code is now trimmed and
upper-cased, and must be supported unless it is the account's (on create) or
the bill's own (on edit).
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401
from app.models.account import Account
from app.models.recurring_transaction import RecurringTransaction
from app.models.user import User
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

INVALID = ["", "   ", "ZZ", "ZZZ", "US1", "BRLX"]


async def _count(session: AsyncSession) -> int:
    return (
        await session.execute(select(func.count()).select_from(RecurringTransaction))
    ).scalar_one()


def _body(account: Account, **overrides) -> dict:
    body = {
        "description": "Rent",
        "amount": "100.00",
        "currency": "BRL",
        "type": "debit",
        "frequency": "monthly",
        "day_of_month": 10,
        "start_date": "2026-01-10",
        "account_id": str(account.id),
    }
    body.update(overrides)
    return body


async def _create(client: AsyncClient, auth_headers: dict, account: Account, **overrides):
    return await client.post(
        "/api/recurring-transactions", json=_body(account, **overrides), headers=auth_headers
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", [*INVALID, None])
async def test_create_refuses_an_invalid_currency(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_account: Account,
    currency,
):
    response = await _create(client, auth_headers, test_account, currency=currency)
    assert response.status_code == 422, response.text
    assert await _count(session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("typed,stored", [("brl", "BRL"), (" eur ", "EUR"), ("USD", "USD")])
async def test_create_stores_the_currency_trimmed_and_upper_case(
    client: AsyncClient, auth_headers: dict, test_account: Account, typed: str, stored: str
):
    response = await _create(client, auth_headers, test_account, currency=typed)
    assert response.status_code == 201, response.text
    assert response.json()["currency"] == stored


@pytest.mark.asyncio
async def test_create_checks_the_default_currency_too(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_account: Account,
    monkeypatch,
):
    """An omitted currency defaults to USD; an instance without USD refuses
    it (the account is BRL) instead of storing it."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "supported_currencies", "EUR")
    body = _body(test_account)
    del body["currency"]
    response = await client.post(
        "/api/recurring-transactions", json=body, headers=auth_headers
    )
    assert response.status_code == 422, response.text
    assert "unsupported currency code" in response.text
    assert await _count(session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", [*INVALID, None])
async def test_update_refuses_an_invalid_currency(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_account: Account,
    currency,
):
    rid = (await _create(client, auth_headers, test_account)).json()["id"]
    response = await client.patch(
        f"/api/recurring-transactions/{rid}", json={"currency": currency}, headers=auth_headers
    )
    assert response.status_code == 422, response.text
    row = await session.get(RecurringTransaction, uuid.UUID(rid))
    assert row is not None
    await session.refresh(row)
    assert row.currency == "BRL"


@pytest.mark.asyncio
async def test_update_with_null_currency_and_amount_is_a_422(
    client: AsyncClient, auth_headers: dict, test_account: Account
):
    rid = (await _create(client, auth_headers, test_account)).json()["id"]
    response = await client.patch(
        f"/api/recurring-transactions/{rid}",
        json={"currency": None, "amount": "120.00"},
        headers=auth_headers,
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_update_stores_a_lower_case_code_upper_case(
    client: AsyncClient, auth_headers: dict, test_account: Account
):
    rid = (await _create(client, auth_headers, test_account)).json()["id"]
    response = await client.patch(
        f"/api/recurring-transactions/{rid}", json={"currency": "usd"}, headers=auth_headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "USD"


@pytest.mark.asyncio
async def test_a_bill_stored_with_an_invalid_currency_still_lists_and_edits(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user: User,
    test_workspace, test_account: Account,
):
    row = RecurringTransaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Legacy",
        amount=Decimal("100.00"),
        currency="ZZ",
        type="debit",
        frequency="monthly",
        day_of_month=10,
        start_date=date(2026, 1, 10),
        next_occurrence=date(2026, 1, 10),
    )
    session.add(row)
    await session.commit()

    listed = await client.get("/api/recurring-transactions", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    assert [r["currency"] for r in listed.json()] == ["ZZ"]
    history = await client.get(
        f"/api/recurring-transactions/{row.id}/price-changes", headers=auth_headers
    )
    assert history.status_code == 200, history.text

    # The form sends the stored code back with the other fields: it is kept.
    renamed = await client.patch(
        f"/api/recurring-transactions/{row.id}",
        json={"description": "Renamed", "currency": "ZZ"},
        headers=auth_headers,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["currency"] == "ZZ"
    fixed = await client.patch(
        f"/api/recurring-transactions/{row.id}", json={"currency": "BRL"}, headers=auth_headers
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["currency"] == "BRL"


@pytest.mark.asyncio
async def test_update_rechecks_the_currency_against_the_locked_bill(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user: User,
    test_workspace, test_account: Account, monkeypatch,
):
    """An edit that fixed the bill's code while this one waited for the lock
    means the old unsupported code is no longer the bill's own: refused."""
    from app.services import recurring_transaction_service as service

    row = RecurringTransaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Legacy",
        amount=Decimal("100.00"),
        currency="ZZ",
        type="debit",
        frequency="monthly",
        day_of_month=10,
        start_date=date(2026, 1, 10),
        next_occurrence=date(2026, 1, 10),
    )
    session.add(row)
    await session.commit()

    original = service.get_recurring_transaction

    async def fixed_while_waiting(*args, for_update: bool = False, **kwargs):
        recurring = await original(*args, for_update=for_update, **kwargs)
        if for_update and recurring is not None:
            recurring.currency = "BRL"
        return recurring

    monkeypatch.setattr(service, "get_recurring_transaction", fixed_while_waiting)
    response = await client.patch(
        f"/api/recurring-transactions/{row.id}",
        json={"description": "Renamed", "currency": "ZZ"},
        headers=auth_headers,
    )
    assert response.status_code == 422, response.text
    assert "unsupported currency code" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("currency", ["ZZZ", "", "  "])
async def test_propose_create_recurring_refuses_an_invalid_currency(
    session: AsyncSession, test_user: User, test_account: Account, apply: bool, currency: str
):
    handler = REGISTRY["propose_create_recurring_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)
    result = await handler(
        session=session, ctx=ctx, description="Rent", amount=100.0, type="debit",
        frequency="monthly", day_of_month=10, account_id=str(test_account.id),
        currency=currency, apply=apply,
    )
    assert "currency" in result["error"]
    assert await _count(session) == 0


@pytest.mark.asyncio
async def test_propose_create_recurring_uses_the_account_currency_when_none_is_sent(
    session: AsyncSession, test_user: User, test_account: Account
):
    handler = REGISTRY["propose_create_recurring_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)
    omitted = await handler(
        session=session, ctx=ctx, description="Rent", amount=100.0, type="debit",
        frequency="monthly", day_of_month=10, account_id=str(test_account.id),
    )
    assert omitted["proposed"]["currency"] == "BRL"
    lower = await handler(
        session=session, ctx=ctx, description="Rent", amount=100.0, type="debit",
        frequency="monthly", day_of_month=10, account_id=str(test_account.id),
        currency="eur",
    )
    assert lower["proposed"]["currency"] == "EUR"
