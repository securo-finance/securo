"""A same-currency stamp rounds a half cent the way the amount column does.

`amount` is `Numeric(15, 2)`, which stores a half cent away from zero
(`as_stored_amount`). The same-currency stamp of `amount_primary` used
`Decimal.quantize` with its default, half to even, so an imported -0.025 was
stored as amount -0.03 and amount_primary -0.02: the account balance and the
dashboard disagreed by one cent.
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.money import as_stored_amount
from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionImport
from app.services.fx_rate_service import resolve_primary_stamp
from app.services.import_service import import_transactions

HALF_CENTS = ["-0.025", "-0.005", "0.025", "0.005", "10.005", "-10.015"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", HALF_CENTS)
async def test_same_currency_stamp_rounds_like_the_amount_column(session, raw):
    amount = Decimal(raw)
    stamp = await resolve_primary_stamp(session, "BRL", amount, "BRL", date(2026, 4, 1))
    assert stamp.amount_primary == as_stored_amount(amount)
    assert stamp.fx_rate_used == Decimal("1")


@pytest.mark.asyncio
async def test_imported_half_cent_stamps_the_amount_it_stores(
    session, test_user, test_workspace,
):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Statement", type="checking", balance=Decimal("0.00"), currency="BRL",
    )
    session.add(account)
    await session.commit()

    rows = [
        TransactionImport(
            description=f"HALF {raw}", amount=Decimal(raw), date=date(2026, 4, 1),
            type="debit" if raw.startswith("-") else "credit",
        )
        for raw in ("-0.025", "-0.005")
    ]
    imported, _, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, account.id, rows, "import",
        filename="statement.csv", detected_format="csv",
    )
    assert imported == 2

    stored = (await session.execute(
        select(Transaction.amount, Transaction.amount_primary)
        .where(Transaction.account_id == account.id)
    )).all()
    for amount, primary in stored:
        assert primary == as_stored_amount(Decimal(str(amount)))
