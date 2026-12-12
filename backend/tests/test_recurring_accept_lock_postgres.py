"""Accepting a bill suggestion and upgrading its placeholder share lock order."""
import asyncio
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.services import invoice_service, reconciliation_service, recurring_match_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The shared fixtures use this test's fresh PostgreSQL schema."""


@pytest.mark.asyncio
async def test_accepting_waits_for_placeholder_before_locking_its_bill(
    session, postgres_sessions, test_user, test_workspace, test_account, monkeypatch,
):
    day = date(2026, 9, 5)
    bill = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency="BRL", type="debit", frequency="monthly", start_date=day,
        next_occurrence=day, follow_last_amount=True,
    )
    session.add(bill)
    await session.flush()
    placeholder = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, recurring_transaction_id=bill.id,
        description="Synthetic utility", amount=Decimal("100.00"), currency="BRL",
        date=day, effective_date=day, type="debit", source="recurring", status="pending",
    )
    actual = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic actual charge",
        amount=Decimal("240.00"), currency="BRL", date=day + timedelta(days=1),
        effective_date=day + timedelta(days=1), type="debit", source="sync", status="posted",
    )
    session.add_all([placeholder, actual])
    await session.commit()
    at_transaction_lock = asyncio.Event()

    async def accept():
        async with postgres_sessions() as accepting:
            execute = accepting.execute

            async def signal_transaction_lock(statement, *args, **kwargs):
                if (
                    getattr(statement, "_for_update_arg", None) is not None
                    and "FROM transactions" in str(statement)
                ):
                    at_transaction_lock.set()
                return await execute(statement, *args, **kwargs)

            monkeypatch.setattr(accepting, "execute", signal_transaction_lock)
            # The upgrade turned the placeholder into the real charge for this
            # occurrence, so acceptance finds it paid and refuses, without a
            # deadlock, instead of moving the followed amount to a second charge.
            with pytest.raises(invoice_service.InvoiceError, match="changed since we asked"):
                await reconciliation_service.accept_recurring(
                    accepting, test_workspace.id, bill.id, actual.id,
                )
            await accepting.rollback()

    async with postgres_sessions() as upgrading:
        held = await upgrading.scalar(
            select(Transaction).where(Transaction.id == placeholder.id).with_for_update()
        )
        assert held is not None
        following = await upgrading.get(RecurringTransaction, bill.id)
        assert following is not None
        accepting = asyncio.create_task(accept())
        try:
            # No scheduling delay: start the competing bill lock only when
            # acceptance has reached the transaction-lock statement. A
            # bill-first implementation now holds the bill and waits for
            # `held`, while the upgrade below waits for that bill: a real
            # PostgreSQL deadlock. Transaction-first leaves the bill free.
            await asyncio.wait_for(at_transaction_lock.wait(), timeout=10)
            held.source = "sync"
            held.status = "posted"
            held.amount = Decimal("180.00")
            await asyncio.wait_for(
                recurring_match_service.follow_last_amount(upgrading, following, held), timeout=10,
            )
            await upgrading.commit()
            await asyncio.wait_for(accepting, timeout=10)
        finally:
            await upgrading.rollback()
            if not accepting.done():
                accepting.cancel()
            await asyncio.gather(accepting, return_exceptions=True)

    async with postgres_sessions() as reader:
        stored = await reader.get(RecurringTransaction, bill.id)
        accepted = await reader.get(Transaction, actual.id)
        upgraded = await reader.get(Transaction, placeholder.id)
        assert stored is not None and accepted is not None and upgraded is not None
        assert stored.amount == Decimal("180.00")
        assert accepted.recurring_transaction_id is None
        assert upgraded.source == "sync"
        assert not upgraded.is_ignored
