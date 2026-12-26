"""Retiring the questions of a paid occurrence skips what another request holds."""
import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.reconciliation import ReconciliationSuggestion
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.services import reconciliation_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The shared fixtures use this test's fresh PostgreSQL schema."""


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["question", "charge"])
async def test_retirement_skips_a_sibling_another_request_holds(
    session, postgres_sessions, test_user, test_workspace, test_account, held,
):
    day = date(2026, 9, 5)
    bill = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Synthetic utility", amount=Decimal("100.00"),
        currency="BRL", type="debit", frequency="monthly", start_date=day, next_occurrence=day,
    )
    session.add(bill)
    await session.flush()

    def charge(amount, linked):
        return Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description="Synthetic purchase", amount=Decimal(amount),
            currency="BRL", type="debit", date=day, source="sync", status="posted",
            recurring_transaction_id=bill.id if linked else None,
        )

    free, held_purchase, paid = charge("40.00", False), charge("50.00", False), charge("100.00", True)
    session.add_all([free, held_purchase, paid])
    await session.flush()
    questions = {
        tx.id: ReconciliationSuggestion(
            id=uuid.uuid4(), workspace_id=test_workspace.id, transaction_id=tx.id,
            expectation_kind="recurring", expectation_id=bill.id, amount=tx.amount,
            node="match_recurring", strategy_id="expected_payee_amount",
        )
        for tx in (free, held_purchase)
    }
    session.add_all(questions.values())
    await session.commit()

    # Another request holds one sibling: its question while accepting it, or
    # its charge while deleting it.
    async with postgres_sessions() as other:
        target = ReconciliationSuggestion if held == "question" else Transaction
        target_id = questions[held_purchase.id].id if held == "question" else held_purchase.id
        await other.execute(select(target).where(target.id == target_id).with_for_update(of=target))

        async with postgres_sessions() as retiring:
            bill_row = await retiring.get(RecurringTransaction, bill.id)
            paid_row = await retiring.get(Transaction, paid.id)
            assert bill_row is not None and paid_row is not None
            await asyncio.wait_for(
                reconciliation_service.retire_paid_questions(retiring, bill_row, paid_row), 5
            )
            await retiring.commit()
        await other.rollback()

    async with postgres_sessions() as check:
        status = dict((await check.execute(
            select(ReconciliationSuggestion.transaction_id, ReconciliationSuggestion.status)
            .where(ReconciliationSuggestion.expectation_id == bill.id)
        )).all())
    assert status == {free.id: "expired", held_purchase.id: "pending"}
