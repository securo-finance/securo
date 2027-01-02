"""The net worth report says when it counted a currency 1:1.

Issue #1165 made the dashboard flag a total that had to add a balance with no
exchange rate to the primary currency at face value. Reports › Net worth read
the same balances through ``DatedRateBook`` and summed them 1:1 with no flag,
so a mixed-currency total passed for a converted one. The report now carries
``summary.fx_fallback`` for the same case, and only for it: a real rate, or a
foreign account at zero, is not an estimate.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.services.report_service import get_net_worth_report


async def _account(session, user, workspace, currency, opening):
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name=f"{currency} account", type="checking", currency=currency,
        balance=Decimal(opening),
    )
    session.add(account)
    await session.flush()
    if Decimal(opening):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
            account_id=account.id, description="Opening",
            amount=Decimal(opening), currency=currency,
            date=app_today() - timedelta(days=60), type="credit",
            source="opening_balance", status="posted",
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()
    return account


async def _rate(session, quote, rate):
    session.add(FxRate(
        base_currency="USD", quote_currency=quote, date=app_today(),
        rate=Decimal(rate), source="test",
    ))
    await session.commit()


@pytest.mark.asyncio
async def test_a_currency_without_a_rate_marks_the_report_an_estimate(
    session: AsyncSession, test_user, test_workspace,
):
    # The user's primary currency is BRL; no USD -> BRL rate exists.
    await _account(session, test_user, test_workspace, "BRL", "100")
    await _account(session, test_user, test_workspace, "USD", "20")

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=3,
    )

    assert report.summary.primary_value == 120.0
    assert report.summary.fx_fallback is True


@pytest.mark.asyncio
async def test_a_real_rate_is_not_an_estimate(
    session: AsyncSession, test_user, test_workspace,
):
    await _rate(session, "BRL", "5")
    await _account(session, test_user, test_workspace, "BRL", "100")
    await _account(session, test_user, test_workspace, "USD", "20")

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=3,
    )

    assert report.summary.primary_value == 200.0
    assert report.summary.fx_fallback is False


@pytest.mark.asyncio
async def test_a_foreign_account_at_zero_needs_no_rate(
    session: AsyncSession, test_user, test_workspace,
):
    await _account(session, test_user, test_workspace, "BRL", "100")
    await _account(session, test_user, test_workspace, "USD", "0")

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=3,
    )

    assert report.summary.primary_value == 100.0
    assert report.summary.fx_fallback is False


@pytest.mark.asyncio
async def test_the_route_returns_the_flag(
    client, auth_headers, session: AsyncSession, test_user, test_workspace,
):
    await _account(session, test_user, test_workspace, "BRL", "100")
    await _account(session, test_user, test_workspace, "USD", "20")

    response = await client.get(
        "/api/reports/net-worth", params={"months": 3}, headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["summary"]["fx_fallback"] is True


@pytest.mark.asyncio
async def test_a_fallback_on_an_earlier_point_does_not_flag_the_headline(
    session: AsyncSession, test_user, test_workspace,
):
    # The USD account held 20 for months (counted 1:1 on those points) and was
    # emptied today: the headline only adds BRL, so it is exact.
    await _account(session, test_user, test_workspace, "BRL", "100")
    usd = await _account(session, test_user, test_workspace, "USD", "20")
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=usd.id, description="Emptied", amount=Decimal("20"),
        currency="USD", date=app_today(), type="debit", source="manual",
        status="posted",
        created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=3,
    )

    assert report.trend[-2].value == 120.0
    assert report.summary.primary_value == 100.0
    assert report.summary.fx_fallback is False
