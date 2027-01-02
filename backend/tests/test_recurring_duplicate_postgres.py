"""Two creates of one bill in other case never both land (PostgreSQL).

uq_recurring_tx compares the raw description, so "Netflix" and "NETFLIX" pass
it together; only the check before the insert sees them as the same bill, and
two requests at once both pass it unless they wait for each other. SQLite
serialises writers, so this only shows on PostgreSQL.
"""
import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.core.app_clock import app_today
from app.models.recurring_transaction import RecurringTransaction
from app.schemas.recurring_transaction import RecurringTransactionCreate
from app.services.recurring_transaction_service import (
    RecurringConflictError,
    _find_duplicate_recurring,
    create_recurring_transaction,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused fixtures start in a fresh per-test PostgreSQL schema."""


async def _until_blocked(sessions) -> None:
    """Wait until some session waits for the bill's advisory lock."""
    async with sessions() as probe:
        for _ in range(200):
            waiting = await probe.scalar(text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                "AND query LIKE '%pg_advisory_xact_lock%'"
            ))
            # Each read of the activity view needs its own transaction.
            await probe.rollback()
            if waiting:
                return
            await asyncio.sleep(0.02)
    pytest.fail("the second create never waited for the first")


async def test_a_create_in_other_case_waits_and_is_refused(
    postgres_sessions, test_user, test_workspace, test_account
):
    today = app_today()

    async def create_upper():
        async with postgres_sessions() as other:
            await create_recurring_transaction(
                other, test_workspace.id, test_user.id,
                RecurringTransactionCreate(
                    description="NETFLIX", amount=40, type="debit",
                    frequency="monthly", start_date=today, account_id=test_account.id,
                ),
            )

    async with postgres_sessions() as first:
        # The first create has checked and written its row, not yet committed.
        assert await _find_duplicate_recurring(
            first, test_workspace.id, test_user.id, "Netflix", "monthly", today
        ) is None
        first.add(RecurringTransaction(
            user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description="Netflix", amount=40,
            currency=test_account.currency, type="debit", frequency="monthly",
            start_date=today, next_occurrence=today,
        ))
        await first.flush()
        second = asyncio.create_task(create_upper())
        try:
            await _until_blocked(postgres_sessions)
        finally:
            await first.commit()
        with pytest.raises(RecurringConflictError):
            await second

    async with postgres_sessions() as reader:
        assert await reader.scalar(select(func.count(RecurringTransaction.id))) == 1
