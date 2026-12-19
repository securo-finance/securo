"""A synced transaction the person deleted is not imported again (#2277).

Deleting the row dropped its provider id, so the next sync that listed the
entry again (Pluggy re-reads by date with a 14-day rewind) brought it back as
a new row, and the synthetic opening balance moved to hide it.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models.deleted_synced_transaction import DeletedSyncedTransaction
from app.models.transaction import Transaction
from app.services.transaction_service import bulk_delete_transactions, delete_transaction
from tests.test_card_credit_kind import _raw, card  # noqa: F401  (fixture)


async def _count(feed, ext_id: str) -> int:
    return await feed.session.scalar(
        select(func.count()).select_from(Transaction).where(
            Transaction.account_id == feed.id, Transaction.external_id == ext_id
        )
    )


async def _tombstones(feed) -> int:
    return await feed.session.scalar(
        select(func.count()).select_from(DeletedSyncedTransaction).where(
            DeletedSyncedTransaction.account_id == feed.id
        )
    )


def _listing() -> list[dict]:
    return [_raw("fee-1", 12, 40), _raw("fee-2", 8, 39), _raw("buy-1", 60, 5)]


@pytest.mark.asyncio
async def test_a_deleted_synced_row_is_not_imported_again(card):  # noqa: F811
    await card.sync(*_listing())
    fee = await card.row("fee-1")

    assert await delete_transaction(card.session, fee.id, card.workspace_id)
    await card.sync(*_listing())

    assert await _count(card, "fee-1") == 0
    # The rows still there match their entry as before: one each.
    assert await _count(card, "fee-2") == 1
    assert await _count(card, "buy-1") == 1


@pytest.mark.asyncio
async def test_rows_deleted_in_bulk_are_not_imported_again(card):  # noqa: F811
    await card.sync(*_listing())
    ids = [(await card.row(ext)).id for ext in ("fee-1", "fee-2")]

    assert await bulk_delete_transactions(card.session, card.workspace_id, ids) == 2
    await card.sync(*_listing())

    assert await _count(card, "fee-1") == 0
    assert await _count(card, "fee-2") == 0
    assert await _count(card, "buy-1") == 1


@pytest.mark.asyncio
async def test_a_row_not_deleted_keeps_syncing(card):  # noqa: F811
    await card.sync(*_listing())
    await card.sync(*_listing())

    assert await _tombstones(card) == 0
    for ext in ("fee-1", "fee-2", "buy-1"):
        assert await _count(card, ext) == 1


@pytest.mark.asyncio
async def test_deleting_a_stray_duplicate_leaves_the_entry_syncing(card):  # noqa: F811
    await card.sync(*_listing())
    kept = await card.row("buy-1")
    stray = Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, external_id="buy-1", source_connection_id=card.connection_id,
        description=kept.description, amount=kept.amount, currency="BRL", date=kept.date,
        type=kept.type, source="sync", status="posted", created_at=datetime.now(timezone.utc),
    )
    card.session.add(stray)
    await card.session.commit()

    assert await delete_transaction(card.session, stray.id, card.workspace_id)
    assert await _tombstones(card) == 0
    await card.sync(_raw("fee-1", 12, 40), _raw("fee-2", 8, 39), _raw("buy-1", 65, 5))

    assert await _count(card, "buy-1") == 1
    assert (await card.row("buy-1")).amount == Decimal("65")


@pytest.mark.asyncio
async def test_deleting_a_row_the_person_typed_records_nothing(card):  # noqa: F811
    await card.sync(*_listing())
    typed = Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, external_id="fee-1-copy", description="cash", amount=Decimal("5"),
        currency="BRL", date=(await card.row("buy-1")).date, type="debit", source="manual",
        status="posted",
    )
    card.session.add(typed)
    await card.session.commit()

    assert await delete_transaction(card.session, typed.id, card.workspace_id)

    assert await _tombstones(card) == 0
