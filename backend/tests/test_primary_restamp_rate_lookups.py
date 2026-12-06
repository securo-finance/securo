"""A display currency switch reads each currency's stored rates once (#438).

The restamp used to resolve every distinct (currency, date) with two to four
queries on `fx_rates`, so a long history spent most of a switch on rate
lookups. It now reads each currency's quotes once and picks the date in
memory, with the same fallback `_resolve_rate` uses: that date, else the
closest before, else the closest after, and a future date reads today's.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.money import quantize_bounded_conversion
from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User
from app.services.fx_rate_service import _resolve_rate
from app.services.primary_restamp_service import restamp_user_primary_amounts

START = date(2025, 1, 1)
DAYS = 120


def _tx(user: User, account: Account, amount: str, currency: str, on: date) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description=f"{currency} {amount}",
        amount=Decimal(amount),
        currency=currency,
        date=on,
        type="debit",
        source="manual",
        amount_primary=Decimal(amount),
        fx_rate_used=Decimal("1"),
    )


@pytest.mark.asyncio
async def test_restamp_reads_each_currency_rates_once_with_the_same_result(
    session: AsyncSession, clean_db, test_user: User, test_account: Account
):
    # Quotes every other day from the 10th, so rows land on an exact date,
    # between two dates (closest before) and before the first (closest after).
    for n in range(10, DAYS, 2):
        on = START + timedelta(days=n)
        session.add(FxRate(base_currency="USD", quote_currency="EUR", date=on,
                           rate=Decimal("0.9") + Decimal(n) / 1000, source="test"))
        session.add(FxRate(base_currency="USD", quote_currency="BRL", date=on,
                           rate=Decimal("5") + Decimal(n) / 100, source="test"))
    rows = []
    for n in range(DAYS):
        on = START + timedelta(days=n)
        rows.append(_tx(test_user, test_account, f"{10 + n}.37", "EUR", on))
        rows.append(_tx(test_user, test_account, f"{50 + n}.11", "BRL", on))
    # A future row converts at the latest real rate.
    rows.append(_tx(test_user, test_account, "33.33", "EUR", app_today() + timedelta(days=30)))
    session.add_all(rows)
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM fx_rates" in statement:
            statements.append(statement)

    bind = session.sync_session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        stats = await restamp_user_primary_amounts(session, test_user.id)
    finally:
        event.remove(bind, "before_cursor_execute", record)
    await session.commit()

    assert stats["unconverted"] == 0
    # One read per foreign currency (EUR, BRL), however many dates.
    assert len(statements) <= 2, len(statements)

    for tx in rows:
        await session.refresh(tx)
        rate = await _resolve_rate(session, tx.currency, "USD", tx.date, allow_fetch=False)
        assert rate is not None
        assert tx.amount_primary == quantize_bounded_conversion(tx.amount * rate), tx.date
