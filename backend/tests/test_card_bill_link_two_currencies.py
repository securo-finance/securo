"""A card can have two bills on one due date, one per currency (a BRL card with a
USD bill). Filing a row on that date links it to the bill in its own currency,
whatever order the bills were stored in, instead of failing.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User
from app.models.account import Account
from app.models.credit_card_bill import CreditCardBill
from app.schemas.transaction import TransactionCreate, TransactionUpdate
from app.services.transaction_service import create_transaction, update_transaction

DUE = date(2026, 12, 12)
LOW = uuid.UUID(int=1)
HIGH = uuid.UUID(int=2)


@pytest_asyncio.fixture
async def card(session: AsyncSession, test_user: User, test_workspace) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Two-currency card", type="credit_card", balance=Decimal("0"),
        currency="BRL", statement_close_day=5, payment_due_day=12,
    )
    session.add(account)
    await session.commit()
    return account


async def _bills(session, user, workspace, card, brl_id, usd_id) -> dict[str, CreditCardBill]:
    bills = {
        currency: CreditCardBill(
            id=bill_id, user_id=user.id, workspace_id=workspace.id, account_id=card.id,
            external_id=f"bill-{currency}", due_date=DUE, total_amount=total, currency=currency,
        )
        for currency, bill_id, total in (("BRL", brl_id, Decimal("1000")), ("USD", usd_id, Decimal("80")))
    }
    session.add_all(bills.values())
    await session.commit()
    return bills


@pytest.mark.parametrize("brl_id,usd_id", [(LOW, HIGH), (HIGH, LOW)])
async def test_moving_a_row_to_a_due_date_with_two_bills_links_its_currency(
    session, test_user, test_workspace, card, brl_id, usd_id,
):
    bills = await _bills(session, test_user, test_workspace, card, brl_id, usd_id)
    tx = await create_transaction(session, test_workspace.id, test_user.id, TransactionCreate(
        account_id=card.id, description="Card payment", amount=Decimal("1000"),
        date=date(2026, 12, 8), type="credit",
    ))

    updated = await update_transaction(
        session, tx.id, test_workspace.id, test_user.id, TransactionUpdate(effective_bill_date=DUE),
    )

    assert updated is not None
    assert updated.bill_id == bills["BRL"].id
    assert updated.effective_date == DUE


@pytest.mark.parametrize("brl_id,usd_id", [(LOW, HIGH), (HIGH, LOW)])
async def test_a_row_in_the_other_currency_links_that_bill(
    session, test_user, test_workspace, card, brl_id, usd_id,
):
    bills = await _bills(session, test_user, test_workspace, card, brl_id, usd_id)

    tx = await create_transaction(session, test_workspace.id, test_user.id, TransactionCreate(
        account_id=card.id, description="Streaming", amount=Decimal("20"), currency="USD",
        date=date(2026, 12, 1), type="debit", effective_bill_date=DUE,
    ))

    assert tx.bill_id == bills["USD"].id
    assert tx.effective_date == DUE


async def test_a_row_in_a_third_currency_links_the_accounts_bill(session, test_user, test_workspace, card):
    bills = await _bills(session, test_user, test_workspace, card, HIGH, LOW)

    tx = await create_transaction(session, test_workspace.id, test_user.id, TransactionCreate(
        account_id=card.id, description="Hotel", amount=Decimal("50"), currency="EUR",
        date=date(2026, 12, 1), type="debit", effective_bill_date=DUE,
    ))

    assert tx.bill_id == bills["BRL"].id


async def test_changing_the_currency_of_a_filed_row_moves_it_to_that_bill(
    session, test_user, test_workspace, card,
):
    bills = await _bills(session, test_user, test_workspace, card, LOW, HIGH)
    tx = await create_transaction(session, test_workspace.id, test_user.id, TransactionCreate(
        account_id=card.id, description="Streaming", amount=Decimal("20"), currency="USD",
        date=date(2026, 12, 1), type="debit", effective_bill_date=DUE,
    ))
    assert tx.bill_id == bills["USD"].id

    updated = await update_transaction(
        session, tx.id, test_workspace.id, test_user.id, TransactionUpdate(currency="BRL"),
    )

    assert updated is not None
    assert updated.currency == "BRL"
    assert updated.bill_id == bills["BRL"].id
    assert updated.effective_date == DUE


async def test_a_bill_stored_in_lower_case_still_matches_its_currency(
    session, test_user, test_workspace, card,
):
    bills = await _bills(session, test_user, test_workspace, card, LOW, HIGH)
    for bill in bills.values():
        bill.currency = bill.currency.lower()
    await session.commit()

    tx = await create_transaction(session, test_workspace.id, test_user.id, TransactionCreate(
        account_id=card.id, description="Streaming", amount=Decimal("20"), currency="USD",
        date=date(2026, 12, 1), type="debit", effective_bill_date=DUE,
    ))

    assert tx.bill_id == bills["USD"].id


async def test_a_row_stored_in_lower_case_still_links_its_currency(
    session, test_user, test_workspace, card,
):
    bills = await _bills(session, test_user, test_workspace, card, LOW, HIGH)
    tx = await create_transaction(session, test_workspace.id, test_user.id, TransactionCreate(
        account_id=card.id, description="Streaming", amount=Decimal("20"), currency="USD",
        date=date(2026, 12, 1), type="debit",
    ))
    tx.currency = "usd"
    await session.commit()

    updated = await update_transaction(
        session, tx.id, test_workspace.id, test_user.id, TransactionUpdate(effective_bill_date=DUE),
    )

    assert updated is not None
    assert updated.bill_id == bills["USD"].id
