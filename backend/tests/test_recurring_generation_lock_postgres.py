"""Generation takes the bill's lock without waiting on a settlement under way."""
import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.services.recurring_transaction_service import generate_pending


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The shared fixtures use this test's fresh PostgreSQL schema."""


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["bill", "charge"])
async def test_generation_skips_a_bill_being_settled(
    session, postgres_sessions, test_user, test_workspace, test_account, held,
):
    day = date(2026, 9, 5)
    bill = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency=test_account.currency, type="debit", frequency="monthly", start_date=day,
        next_occurrence=day, auto_generate=True,
    )
    charge = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency=test_account.currency, type="debit", date=day, source="manual", status="posted",
    )
    session.add_all([bill, charge])
    await session.commit()

    async def rows():
        async with postgres_sessions() as check:
            placeholders = (await check.execute(select(Transaction.id).where(
                Transaction.recurring_transaction_id == bill.id, Transaction.source == "recurring",
            ))).all()
            linked = await check.scalar(select(Transaction.recurring_transaction_id).where(
                Transaction.id == charge.id))
            pointer = await check.scalar(select(RecurringTransaction.next_occurrence).where(
                RecurringTransaction.id == bill.id))
            return len(placeholders), linked, pointer

    # A request settling the bill holds it, or holds the charge it is linking.
    async with postgres_sessions() as other:
        target = RecurringTransaction if held == "bill" else Transaction
        target_id = bill.id if held == "bill" else charge.id
        await other.execute(select(target).where(target.id == target_id).with_for_update(of=target))
        async with postgres_sessions() as generating:
            await asyncio.wait_for(
                generate_pending(generating, test_user.id, up_to=day, workspace_id=test_workspace.id), 5
            )
        assert await rows() == (0, None, day)
        await other.rollback()

    async with postgres_sessions() as generating:
        await generate_pending(generating, test_user.id, up_to=day, workspace_id=test_workspace.id)
    placeholders, linked, pointer = await rows()
    assert (placeholders, linked) == (0, bill.id)
    assert pointer > day
