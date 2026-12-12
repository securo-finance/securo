"""A refund link and a link saved by hand at the same moment, on PostgreSQL.

SQLite has no row locks, so the wait is only visible here.
"""

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services import reimbursement_service
from app.services.card_refund_service import link_card_refunds

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


@pytest.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def test_a_link_saved_by_hand_meanwhile_is_kept(
    session, postgres_sessions, test_user, test_workspace
):
    account = Account(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Card", type="credit_card",
        balance=0, currency="USD",
    )
    session.add(account)
    await session.flush()

    def row(type_, days_ago, **extra):
        day = app_today() - timedelta(days=days_ago)
        tx = Transaction(
            user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
            description="STORE*ONE", amount=Decimal("50"), currency="USD", date=day,
            effective_date=day, type=type_, source="sync", status="posted", **extra,
        )
        session.add(tx)
        return tx

    purchase, payback = row("debit", 10), row("credit", 5)
    refund = row("credit", 3, card_credit_kind="refund")
    await session.commit()

    async with postgres_sessions() as person, postgres_sessions() as syncing:
        anchor = await person.get(Transaction, purchase.id)
        await reimbursement_service.replace_allocations(
            person, anchor,
            [ReimbursementAllocationInput(counterpart_id=payback.id, amount=Decimal("50"))],
        )
        sync_pid = await syncing.scalar(text("SELECT pg_backend_pid()"))
        linking = asyncio.create_task(
            link_card_refunds(syncing, test_workspace.id, [refund.id])
        )
        try:
            # The sync has read the purchase as free and now waits for its row.
            async with asyncio.timeout(10):
                while not await person.scalar(
                    text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": sync_pid}
                ):
                    assert not linking.done()
                    await asyncio.sleep(0.02)
            await person.commit()
            assert await asyncio.wait_for(linking, timeout=10) == 0
            await syncing.commit()
        finally:
            linking.cancel()
            await asyncio.gather(linking, return_exceptions=True)

    links = (await session.scalars(select(ReimbursementAllocation))).all()
    assert [(link.anchor_id, link.counterpart_id) for link in links] == [(purchase.id, payback.id)]
