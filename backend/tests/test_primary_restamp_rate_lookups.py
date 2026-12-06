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
from typing import Optional

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.money import as_stored_amount, quantize_bounded_conversion
from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User
from app.services.fx_rate_service import _resolve_rate
from app.services.primary_restamp_service import (
    RATE_SCALE,
    RestampStats,
    _charged_in_primary,
    restamp_user_primary_amounts,
    typed_primary_amount,
)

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


async def _row_by_row(
    session: AsyncSession, tx: Transaction, account_currency: str, target: str
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """What the per-object restamp wrote for one row before #438."""
    charged = typed_primary_amount(tx, target) or _charged_in_primary(
        RestampStats(currency=target), tx, account_currency
    )
    if charged is not None:
        return charged
    if tx.currency == target:
        return as_stored_amount(tx.amount), Decimal("1")
    rate = await _resolve_rate(session, tx.currency, target, tx.date, allow_fetch=False)
    if rate is None:
        return None, None
    return quantize_bounded_conversion(tx.amount * rate), rate.quantize(RATE_SCALE)


@pytest.mark.asyncio
async def test_restamp_writes_rows_in_bulk_with_the_row_by_row_amounts(
    session: AsyncSession, clean_db, test_user: User, test_account: Account
):
    """Rows are read as columns and written in one bulk update (#438), with
    the amounts the per-object path wrote: conversion, rate 1, the account's
    charge, a typed amount, no rate, and a row that is already right."""
    for n in range(0, 60, 3):
        on = START + timedelta(days=n)
        session.add(FxRate(base_currency="USD", quote_currency="EUR", date=on,
                           rate=Decimal("0.91") + Decimal(n) / 1000, source="test"))
        session.add(FxRate(base_currency="USD", quote_currency="BRL", date=on,
                           rate=Decimal("5.07") + Decimal(n) / 100, source="test"))
    rows = []
    for n in range(60):
        on = START + timedelta(days=n)
        rows.append(_tx(test_user, test_account, f"{10 + n}.37", "EUR", on))
        rows.append(_tx(test_user, test_account, f"{3 + n}.01", "USD", on))
        brl = _tx(test_user, test_account, f"{70 + n}.49", "BRL", on)
        # Stamped while the display currency was USD.
        brl.amount_primary, brl.fx_rate_used = Decimal(f"{14 + n}.10"), Decimal("0.2")
        rows.append(brl)
    charged = _tx(test_user, test_account, "100.00", "EUR", START)
    charged.amount_account = Decimal("612.34")
    typed = _tx(test_user, test_account, "20.00", "USD", START)
    typed.amount_primary_typed, typed.amount_primary_typed_currency = Decimal("111.11"), "BRL"
    no_rate = _tx(test_user, test_account, "5000", "JPY", START)
    already_right = _tx(test_user, test_account, "42.00", "BRL", START)
    rows += [charged, typed, no_rate, already_right]
    session.add_all(rows)
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    await session.commit()

    expected = {tx.id: await _row_by_row(session, tx, "BRL", "BRL") for tx in rows}
    changed = sum(
        (tx.amount_primary, tx.fx_rate_used) != expected[tx.id] for tx in rows
    )
    assert changed == len(rows) - 1  # all but `already_right`
    names = {tx.id: tx.description for tx in rows}

    # Only one row stays in the session, as a caller may hold one.
    session.expunge_all()
    held = await session.get(Transaction, typed.id)
    assert held is not None

    loaded: list[object] = []

    def on_load(target, context):
        loaded.append(target)

    event.listen(Transaction, "load", on_load)
    try:
        stats = await restamp_user_primary_amounts(session, test_user.id)
    finally:
        event.remove(Transaction, "load", on_load)

    # No transaction is built as an ORM object; the per-object path loaded
    # every row before writing each change.
    assert loaded == []
    assert stats["transactions"] == changed
    assert stats["unconverted"] == 1
    # The row the session holds reads the new value with nothing to flush.
    assert held.amount_primary == Decimal("111.11")
    assert not session.dirty
    await session.commit()

    stored = {
        tx.id: (tx.amount_primary, tx.fx_rate_used)
        for tx in (
            await session.execute(
                select(Transaction).where(Transaction.user_id == test_user.id)
            )
        ).scalars()
    }
    for tx_id, values in expected.items():
        assert stored[tx_id] == values, names[tx_id]

    # Idempotent: a second run finds nothing to change.
    again = await restamp_user_primary_amounts(session, test_user.id)
    assert again["transactions"] == 0
