"""A rate fetched on demand is stored by the write's own commit (#2549).

When a create or an edit needs a rate that is not stored yet, the FX service
fetches it. It used to commit the request's session right there, so a write
that failed after the fetch left its row (or its new currency) behind. These
tests fetch a rate so large that the conversion overflows the column: the
request answers 422 and must leave nothing of itself stored.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction

# A real rate fits Numeric(15, 2) for any amount a person types; this one
# turns USD 100 into more than the column holds.
_HUGE_BRL_RATE = Decimal("1000000000000")


def _provider(rate: Decimal) -> MagicMock:
    provider = MagicMock()
    provider.name = "test_provider"
    provider.fetch_latest = AsyncMock(return_value={"USD": Decimal("1"), "BRL": rate})
    provider.fetch_historical = AsyncMock(return_value={"USD": Decimal("1"), "BRL": rate})
    return provider


async def _may_fetch(*_args) -> bool:
    return True


def _fetching(rate: Decimal):
    return (
        patch("app.services.fx_rate_service.OpenExchangeRatesProvider", return_value=_provider(rate)),
        patch("app.services.fx_rate_service._may_fetch", _may_fetch),
    )


async def _rows(session: AsyncSession, account_id: uuid.UUID) -> int:
    return await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.account_id == account_id)
    ) or 0


@pytest.mark.asyncio
async def test_a_create_that_fails_after_fetching_a_rate_leaves_no_row(
    client: AsyncClient, session: AsyncSession, auth_headers: dict, test_account: Account
):
    account_id = test_account.id
    before = await _rows(session, account_id)
    day = app_today() - timedelta(days=2)
    provider_patch, may_fetch_patch = _fetching(_HUGE_BRL_RATE)

    with provider_patch, may_fetch_patch:
        response = await client.post(
            "/api/transactions",
            json={
                "account_id": str(test_account.id),
                "description": "Hotel",
                "amount": "100.00",
                "currency": "USD",
                "date": day.isoformat(),
                "type": "debit",
            },
            headers=auth_headers,
        )

    assert response.status_code == 422, response.text
    session.expire_all()
    assert await _rows(session, account_id) == before
    # The fetched rates go with the failed write.
    assert await session.scalar(select(func.count()).select_from(FxRate).where(FxRate.date == day)) == 0


@pytest.mark.asyncio
async def test_a_retry_after_a_failed_write_reuses_the_fetched_rate(
    client: AsyncClient, session: AsyncSession, auth_headers: dict, test_account: Account
):
    # The rollback drops the fetched rate, but the provider's quota is the
    # instance's: retrying the same failing write must not call it again.
    day = app_today() - timedelta(days=2)
    provider = _provider(_HUGE_BRL_RATE)
    body = {
        "account_id": str(test_account.id),
        "description": "Hotel",
        "amount": "100.00",
        "currency": "USD",
        "date": day.isoformat(),
        "type": "debit",
    }

    with (
        patch("app.services.fx_rate_service.OpenExchangeRatesProvider", return_value=provider),
        patch("app.services.fx_rate_service._may_fetch", _may_fetch),
    ):
        first = await client.post("/api/transactions", json=body, headers=auth_headers)
        second = await client.post("/api/transactions", json=body, headers=auth_headers)

    assert first.status_code == 422, first.text
    assert second.status_code == 422, second.text
    assert provider.fetch_historical.await_count == 1


@pytest.mark.asyncio
async def test_a_currency_edit_that_fails_after_fetching_a_rate_keeps_the_old_currency(
    client: AsyncClient, session: AsyncSession, auth_headers: dict, test_account: Account
):
    day = app_today() - timedelta(days=2)
    created = await client.post(
        "/api/transactions",
        json={
            "account_id": str(test_account.id),
            "description": "Hotel",
            "amount": "100.00",
            "date": day.isoformat(),
            "type": "debit",
        },
        headers=auth_headers,
    )
    assert created.status_code in (200, 201), created.text
    tx_id = created.json()["id"]
    provider_patch, may_fetch_patch = _fetching(_HUGE_BRL_RATE)

    with provider_patch, may_fetch_patch:
        response = await client.patch(
            f"/api/transactions/{tx_id}", json={"currency": "USD"}, headers=auth_headers
        )

    assert response.status_code == 422, response.text
    session.expire_all()
    row = await session.get(Transaction, uuid.UUID(tx_id))
    assert row is not None
    assert row.currency == "BRL"


@pytest.mark.asyncio
async def test_a_create_that_fetches_a_rate_stores_it_with_the_row(
    client: AsyncClient, session: AsyncSession, auth_headers: dict, test_account: Account
):
    day = app_today() - timedelta(days=2)
    provider_patch, may_fetch_patch = _fetching(Decimal("5"))

    with provider_patch, may_fetch_patch:
        response = await client.post(
            "/api/transactions",
            json={
                "account_id": str(test_account.id),
                "description": "Hotel",
                "amount": "100.00",
                "currency": "USD",
                "date": day.isoformat(),
                "type": "debit",
            },
            headers=auth_headers,
        )

    assert response.status_code in (200, 201), response.text
    assert Decimal(response.json()["amount_primary"]) == Decimal("500.00")
    session.expire_all()
    stored = await session.scalar(
        select(FxRate.rate).where(FxRate.date == day, FxRate.quote_currency == "BRL")
    )
    assert stored == Decimal("5")
