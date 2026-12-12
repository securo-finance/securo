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


async def _rows(session, user, workspace):
    """A card purchase, a credit paid back by hand and the bank's refund."""
    accounts = [
        Account(
            user_id=user.id, workspace_id=workspace.id, name=name, type="credit_card",
            balance=0, currency="USD",
        )
        for name in ("Card", "Other card")
    ]
    session.add_all(accounts)
    await session.flush()

    def row(type_, days_ago, **extra):
        day = app_today() - timedelta(days=days_ago)
        tx = Transaction(
            user_id=user.id, workspace_id=workspace.id, account_id=accounts[0].id,
            description="STORE*ONE", amount=Decimal("50"), currency="USD", date=day,
            effective_date=day, type=type_, source="sync", status="posted", **extra,
        )
        session.add(tx)
        return tx

    rows = row("debit", 10), row("credit", 5), row("credit", 3, card_credit_kind="refund")
    await session.commit()
    return *rows, accounts[1]


async def _sync_while(postgres_sessions, workspace_id, refund_id, change) -> int:
    """Links found by a sync that read the purchase before ``change``, made
    by a person in their own session, was committed."""
    async with postgres_sessions() as person, postgres_sessions() as syncing:
        await change(person)
        await person.flush()
        sync_pid = await syncing.scalar(text("SELECT pg_backend_pid()"))
        linking = asyncio.create_task(link_card_refunds(syncing, workspace_id, [refund_id]))
        try:
            # The sync has read the purchase and now waits for its row.
            async with asyncio.timeout(10):
                while not await person.scalar(
                    text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": sync_pid}
                ):
                    assert not linking.done()
                    await asyncio.sleep(0.02)
            await person.commit()
            linked = await asyncio.wait_for(linking, timeout=10)
            await syncing.commit()
            return linked
        finally:
            linking.cancel()
            await asyncio.gather(linking, return_exceptions=True)


async def test_a_link_saved_by_hand_meanwhile_is_kept(
    session, postgres_sessions, test_user, test_workspace
):
    purchase, payback, refund, _ = await _rows(session, test_user, test_workspace)

    async def link_by_hand(person):
        await reimbursement_service.replace_allocations(
            person, await person.get(Transaction, purchase.id),
            [ReimbursementAllocationInput(counterpart_id=payback.id, amount=Decimal("50"))],
        )

    assert await _sync_while(postgres_sessions, test_workspace.id, refund.id, link_by_hand) == 0
    links = (await session.scalars(select(ReimbursementAllocation))).all()
    assert [(link.anchor_id, link.counterpart_id) for link in links] == [(purchase.id, payback.id)]


@pytest.mark.parametrize("change", ["moved", "deleted"])
async def test_a_purchase_that_left_the_card_meanwhile_is_not_linked(
    session, postgres_sessions, test_user, test_workspace, change
):
    purchase, _, refund, other = await _rows(session, test_user, test_workspace)

    async def leave(person):
        row = await person.get(Transaction, purchase.id)
        if change == "moved":
            row.account_id = other.id
        else:
            await person.delete(row)

    assert await _sync_while(postgres_sessions, test_workspace.id, refund.id, leave) == 0
    assert (await session.scalars(select(ReimbursementAllocation))).all() == []
