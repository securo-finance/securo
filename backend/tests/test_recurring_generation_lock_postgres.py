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
@pytest.mark.parametrize("auto_generate", [True, False])
@pytest.mark.parametrize("held", ["bill", "charge"])
async def test_generation_skips_a_bill_being_settled(
    session, postgres_sessions, test_user, test_workspace, test_account, held, auto_generate,
):
    day = date(2026, 9, 5)
    bill = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency=test_account.currency, type="debit", frequency="monthly", start_date=day,
        next_occurrence=day, auto_generate=auto_generate,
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


@pytest.mark.asyncio
async def test_generation_reads_the_account_the_bill_has_once_locked(
    session, postgres_sessions, test_user, test_workspace, test_account, monkeypatch,
):
    """An edit committed after the selection and before the lock is the one
    generation uses: a bill moved off a synced account onto one kept by hand
    generates a posted entry there, not a pending placeholder."""
    from app.models.account import Account

    day = date(2026, 9, 5)
    assert test_account.connection_id is not None
    by_hand = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Wallet", type="checking", balance=Decimal("0"), currency=test_account.currency,
    )
    bill = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency=test_account.currency, type="debit", frequency="monthly", start_date=day,
        next_occurrence=day, auto_generate=True,
    )
    session.add_all([by_hand, bill])
    await session.commit()

    moved_once: list[bool] = []

    async def edited_meanwhile():
        async with postgres_sessions() as other:
            moved = await other.get(RecurringTransaction, bill.id)
            assert moved is not None
            moved.account_id = by_hand.id
            await other.commit()
        moved_once.append(True)

    async with postgres_sessions() as generating:
        original_scalar = generating.scalar

        async def scalar(statement, *args, **kwargs):
            # The edit lands right before generation locks the bill.
            if not moved_once and "FOR UPDATE" in str(statement.compile()) and "recurring_transactions" in str(statement):
                await edited_meanwhile()
            return await original_scalar(statement, *args, **kwargs)

        monkeypatch.setattr(generating, "scalar", scalar)
        await generate_pending(generating, test_user.id, up_to=day, workspace_id=test_workspace.id)

    async with postgres_sessions() as check:
        row = await check.scalar(select(Transaction).where(Transaction.recurring_transaction_id == bill.id))
    assert moved_once
    assert row is not None
    assert (row.account_id, row.status) == (by_hand.id, "posted")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["linked", "amount", "ignored", "deleted"])
async def test_generation_leaves_a_charge_changed_before_it_was_locked(
    session, postgres_sessions, test_user, test_workspace, test_account, monkeypatch, change,
):
    """The charge was read before another request linked it to a second bill,
    edited it or deleted it: it is not taken, and the bill waits for the next run."""
    from app.services import recurring_transaction_service

    day = date(2026, 9, 5)

    def a_bill(name: str) -> RecurringTransaction:
        return RecurringTransaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description=name, amount=Decimal("100.00"),
            currency=test_account.currency, type="debit", frequency="monthly", start_date=day,
            next_occurrence=day, auto_generate=True, is_active=name == "Synthetic utility",
        )

    bill, other_bill = a_bill("Synthetic utility"), a_bill("Another bill")
    charge = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency=test_account.currency, type="debit", date=day, source="manual", status="posted",
    )
    session.add_all([bill, other_bill, charge])
    await session.commit()

    original = recurring_transaction_service._charge_is_held
    changed: list[bool] = []

    async def changed_meanwhile(generating, found):
        async with postgres_sessions() as other:
            row = await other.get(Transaction, charge.id)
            if change == "linked":
                row.recurring_transaction_id = other_bill.id
            elif change == "amount":
                row.amount = Decimal("250.00")
            elif change == "ignored":
                row.is_ignored = True
            else:
                await other.delete(row)
            await other.commit()
        changed.append(True)
        return await original(generating, found)

    monkeypatch.setattr(recurring_transaction_service, "_charge_is_held", changed_meanwhile)
    async with postgres_sessions() as generating:
        await generate_pending(generating, test_user.id, up_to=day, workspace_id=test_workspace.id)
    monkeypatch.undo()

    async def linked_to(bill_id):
        async with postgres_sessions() as check:
            rows = await check.execute(select(Transaction.id, Transaction.source).where(
                Transaction.recurring_transaction_id == bill_id))
            return [tuple(row) for row in rows]

    assert changed == [True]
    assert await linked_to(bill.id) == []
    assert await linked_to(other_bill.id) == ([(charge.id, "manual")] if change == "linked" else [])

    # The next run reads the charge as it is now and writes the bill's own row.
    async with postgres_sessions() as generating:
        await generate_pending(generating, test_user.id, up_to=day, workspace_id=test_workspace.id)
    assert [source for _, source in await linked_to(bill.id)] == ["recurring"]
