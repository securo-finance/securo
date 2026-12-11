"""Boundaries a plugin sync keeps when it settles, removes and stores rows.

A joint account fed by two connections keeps each feed's holds tagged with
`source_connection_id`. A posted row naming `replaces_external_id`, or an
explicit `removed_transaction_ids`, from one feed must not settle or delete a
hold another feed owns. Folding a hold into an existing posted row must also
not break a transfer pair either row already belongs to (ADR 0080). A holding
snapshot is stored as its columns keep it.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.plugins.provider import provider_name
from tests.test_provider_plugins import PLUGIN, _pipeline, _rows, payload_data

@pytest.fixture
async def bank_connection(session: AsyncSession, test_user, test_workspace) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        provider=provider_name(PLUGIN), external_id=str(uuid.uuid4()), institution_name="Ledger",
        credentials={}, settings={}, status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.commit()
    return connection


HOLD = {
    "external_id": "hold-1",
    "description": "Corner Bistro",
    "amount": "20.00",
    "date": "2026-11-14",
    "type": "debit",
    "status": "pending",
}


async def _other_connection(session: AsyncSession, connection: BankConnection) -> BankConnection:
    other = BankConnection(
        id=uuid.uuid4(), user_id=connection.user_id, workspace_id=connection.workspace_id,
        provider=provider_name(PLUGIN), external_id=str(uuid.uuid4()), institution_name="Ledger 2",
        credentials={}, settings={}, status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(other)
    await session.flush()
    return other


def _delta(transactions, *, removed=None):
    data = payload_data(transactions=transactions, holdings=None)
    data["accounts"][0]["incremental"] = True
    if removed is not None:
        data["accounts"][0]["removed_transaction_ids"] = removed
    return data


async def _hold_owned_by_another_feed(session, bank_connection, test_user):
    await _pipeline(session, bank_connection, payload_data(transactions=[HOLD], holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    (hold,) = await _rows(session, Transaction, account_id=account.id)
    other = await _other_connection(session, bank_connection)
    hold.source_connection_id = other.id
    await session.commit()
    return account.id, hold.id


@pytest.mark.asyncio
async def test_a_posted_replacement_does_not_settle_another_feeds_hold(
    session: AsyncSession, bank_connection, test_user
):
    account_id, hold_id = await _hold_owned_by_another_feed(session, bank_connection, test_user)
    settled = {**HOLD, "external_id": "posted-1", "replaces_external_id": "hold-1",
               "amount": "24.00", "date": "2026-11-16", "status": "posted"}
    await _pipeline(session, bank_connection, _delta([settled]), test_user)

    session.expire_all()
    hold = await session.get(Transaction, hold_id)
    assert hold is not None
    assert (hold.external_id, hold.status, hold.amount) == ("hold-1", "pending", Decimal("20.00"))
    external_ids = sorted(row.external_id for row in await _rows(session, Transaction, account_id=account_id))
    assert external_ids == ["hold-1", "posted-1"]


@pytest.mark.asyncio
async def test_an_explicit_removal_does_not_delete_another_feeds_hold(
    session: AsyncSession, bank_connection, test_user
):
    _, hold_id = await _hold_owned_by_another_feed(session, bank_connection, test_user)
    await _pipeline(session, bank_connection, _delta([], removed=["hold-1"]), test_user)

    session.expire_all()
    assert await session.get(Transaction, hold_id) is not None


@pytest.mark.asyncio
async def test_folding_a_hold_keeps_both_rows_when_each_is_in_a_different_transfer(
    session: AsyncSession, bank_connection, test_user
):
    posted = {**HOLD, "external_id": "posted-1", "amount": "24.00", "date": "2026-11-16", "status": "posted"}
    await _pipeline(session, bank_connection, _delta([HOLD, posted]), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    rows = {row.external_id: row for row in await _rows(session, Transaction, account_id=account_id)}
    hold_pair, posted_pair = uuid.uuid4(), uuid.uuid4()
    rows["hold-1"].transfer_pair_id = hold_pair
    rows["posted-1"].transfer_pair_id = posted_pair
    hold_id = rows["hold-1"].id
    await session.commit()

    await _pipeline(session, bank_connection, _delta([{**posted, "replaces_external_id": "hold-1"}]), test_user)

    session.expire_all()
    hold = await session.get(Transaction, hold_id)
    assert hold is not None
    assert hold.transfer_pair_id == hold_pair
    (still_posted,) = await _rows(session, Transaction, account_id=account_id, external_id="posted-1")
    assert still_posted.transfer_pair_id == posted_pair


def _two_accounts(out_txns, in_txns, *, incremental: bool):
    data = payload_data(transactions=out_txns, holdings=None)
    first = data["accounts"][0]
    first.update({"type": "checking", "name": "Checking", "incremental": incremental})
    data["accounts"].append({
        **first, "external_id": "A2:USD", "name": "Savings", "type": "savings",
        "transactions": in_txns,
    })
    return data


@pytest.mark.asyncio
async def test_a_posted_replacement_is_paired_with_its_transfer_leg(
    session: AsyncSession, bank_connection, test_user
):
    """The hold is settled in place, so the posted row is not a new row; it
    still has to reach transfer detection, or a transfer whose other leg
    already landed never gets paired."""
    hold = {**HOLD, "description": "Transfer to savings"}
    incoming = {"external_id": "in-1", "description": "Transfer from checking", "amount": "24.00",
                "date": "2026-11-16", "type": "credit", "status": "posted"}
    await _pipeline(session, bank_connection, _two_accounts([hold], [incoming], incremental=False), test_user)

    settled = {**hold, "external_id": "posted-1", "replaces_external_id": "hold-1",
               "amount": "24.00", "date": "2026-11-16", "status": "posted"}
    await _pipeline(session, bank_connection, _two_accounts([settled], [], incremental=True), test_user)

    session.expire_all()
    (out_row,) = await _rows(session, Transaction, external_id="posted-1")
    (in_row,) = await _rows(session, Transaction, external_id="in-1")
    assert out_row.transfer_pair_id is not None
    assert out_row.transfer_pair_id == in_row.transfer_pair_id


@pytest.mark.asyncio
async def test_a_unit_price_past_its_column_is_left_out_and_the_value_kept(
    session: AsyncSession, bank_connection, test_user
):
    from app.models.asset_value import AssetValue

    holding = {"external_id": "A1:STK:1", "name": "Big Fund", "currency": "USD",
               "current_value": "3000000000000", "quantity": "2"}
    await _pipeline(session, bank_connection, payload_data(transactions=[], holdings=[holding]), test_user)

    (value,) = (await session.execute(select(AssetValue).where(AssetValue.source == "sync"))).scalars().all()
    assert value.amount == Decimal("3000000000000")
    assert value.price is None


@pytest.mark.asyncio
async def test_a_value_that_rounds_to_the_column_ceiling_is_stored(
    session: AsyncSession, bank_connection, test_user
):
    from app.models.asset_value import AssetValue

    holding = {"external_id": "A1:STK:1", "name": "Big Fund", "currency": "USD",
               "current_value": "9999999999999.99999901"}
    await _pipeline(session, bank_connection, payload_data(transactions=[], holdings=[holding]), test_user)

    # Refused before (unrounded, it is past the ceiling); SQLite keeps the
    # number as a float, so only its presence and size are checked here.
    (value,) = (await session.execute(select(AssetValue).where(AssetValue.source == "sync"))).scalars().all()
    assert abs(value.amount - Decimal("9999999999999.999999")) < Decimal("0.01")
