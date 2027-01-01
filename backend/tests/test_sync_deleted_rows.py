"""A synced transaction the person deleted is not imported again (#2277).

Deleting the row dropped its provider id, so the next sync that listed the
entry again (Pluggy re-reads by date with a 14-day rewind) brought it back as
a new row, and the synthetic opening balance moved to hide it.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import event, func, select

from app.models.deleted_synced_transaction import DeletedSyncedTransaction
from app.models.transaction import Transaction
from app.providers.base import BillData, TransactionData
from app.services.connection_service import PREVIOUS_VERSIONS_KEY, sync_connection
from app.services.deleted_synced_service import remember_deleted, without_deleted
from app.schemas.transaction import TransactionUpdate
from app.services.transaction_service import (
    bulk_delete_transactions,
    delete_transaction,
    update_transaction,
)
from tests.test_card_credit_kind import _raw, card  # noqa: F401  (fixture)
from tests.test_connection_service import (
    _cc_provider_mock,
    _cc_rows,
    _charge_txns,
    _charges_bill,
    _make_connection,
    _patch_sync_helpers,
)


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


@pytest.mark.asyncio
async def test_a_deleted_bill_finance_charge_is_not_made_again(
    session, test_user, test_workspace
):
    """A bill's finance charges are made by the sync itself, not read from the
    feed: a deleted one must not be made again either."""
    conn = await _make_connection(session, test_user.id, "Charges Bank")
    bill = BillData(
        external_id="bill-fc", due_date=date(2026, 4, 15), total_amount=Decimal("5.41"),
        currency="BRL",
        raw_data={"id": "bill-fc", "financeCharges": [
            {"id": "fc-iof", "type": "IOF", "amount": 0.91, "additionalInfo": "IOF"},
            {"id": "fc-fee", "type": "LATE_PAYMENT_FEE", "amount": 4.5, "additionalInfo": "Multa"},
        ]},
    )
    provider = _cc_provider_mock(bills=[bill], transactions=[])

    async def sync() -> None:
        p1, p2, p3 = _patch_sync_helpers()
        with patch("app.services.connection_service.get_provider", return_value=provider), \
             p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    async def charges() -> set[str]:
        return set(await session.scalars(
            select(Transaction.external_id).where(
                Transaction.workspace_id == test_workspace.id,
                Transaction.external_id.like("bill_charge:%"),
            )
        ))

    await sync()
    assert await charges() == {"bill_charge:bill-fc:fc-iof", "bill_charge:bill-fc:fc-fee"}
    iof = await session.scalar(
        select(Transaction).where(Transaction.external_id == "bill_charge:bill-fc:fc-iof")
    )
    assert await delete_transaction(session, iof.id, test_workspace.id)

    await sync()
    assert await charges() == {"bill_charge:bill-fc:fc-fee"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True], ids=["one", "bulk"])
async def test_a_deleted_finance_charge_the_card_lists_does_not_come_back_from_the_bill(
    session, test_user, test_workspace, bulk
):
    """A finance charge the card lists as a transaction stands in for the
    bill's own charge, which is not made. Deleting that transaction must not
    let the bill's charge be made in its place."""
    conn = await _make_connection(session, test_user.id, "Twins Bank")
    provider = _cc_provider_mock(bills=[_charges_bill()], transactions=_charge_txns())

    async def sync() -> None:
        p1, p2, p3 = _patch_sync_helpers()
        with patch("app.services.connection_service.get_provider", return_value=provider), \
             p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await sync()
    iof = next(row for row in await _cc_rows(session, test_user.id) if row.external_id == "tx-iof")
    if bulk:
        assert await bulk_delete_transactions(session, test_workspace.id, [iof.id]) == 1
    else:
        assert await delete_transaction(session, iof.id, test_workspace.id)

    await sync()
    assert [row.external_id for row in await _cc_rows(session, test_user.id)] == [
        "tx-late", "tx-pen", "tx-int",
    ]


@pytest.mark.asyncio
async def test_a_deleted_rows_earlier_ids_are_left_out_too(card):  # noqa: F811
    """A booked row keeps the id of the hold it replaced, which the bank may
    still list: deleting the row keeps both out."""
    await card.sync(*_listing())
    booked = await card.row("buy-1")
    booked.raw_data = {**(booked.raw_data or {}), PREVIOUS_VERSIONS_KEY: [
        {"external_id": "hold-1", "remittance": None},
    ]}
    await card.session.commit()

    assert await delete_transaction(card.session, booked.id, card.workspace_id)

    feed = [
        TransactionData(external_id=ext, description="x", amount=Decimal("60"),
                        date=booked.date, type="debit", currency="BRL")
        for ext in ("buy-1", "hold-1", "other")
    ]
    left = await without_deleted(card.session, card.id, feed)
    assert [item.external_id for item in left] == ["other"]


@pytest.mark.asyncio
async def test_recording_an_id_already_recorded_is_a_no_op(card):  # noqa: F811
    """Two overlapping deletes of the same entry both record it: the second
    leaves the first one's record as it is instead of failing."""
    await card.sync(*_listing())
    fee = await card.row("fee-1")
    card.session.add(DeletedSyncedTransaction(
        workspace_id=card.workspace_id, account_id=card.id, external_id="fee-1"
    ))
    await card.session.flush()

    await remember_deleted(card.session, [fee])
    await card.session.flush()

    assert await _tombstones(card) == 1


@pytest.mark.asyncio
async def test_a_large_bulk_delete_records_in_batches(card, monkeypatch):  # noqa: F811
    """The records go in bounded inserts, so a large bulk delete stays under
    the driver's parameter limit."""
    import app.services.deleted_synced_service as deleted_synced_service

    monkeypatch.setattr(deleted_synced_service, "_INSERT_BATCH", 2)
    await card.sync(*_listing())
    ids = [(await card.row(ext)).id for ext in ("fee-1", "fee-2", "buy-1")]

    assert await bulk_delete_transactions(card.session, card.workspace_id, ids) == 3

    assert await _tombstones(card) == 3


@pytest.mark.asyncio
async def test_a_large_bulk_delete_reads_the_kept_ids_in_batches(card, monkeypatch):  # noqa: F811
    """Each row's earlier ids are checked too, so the lookup of the ids other
    rows still hold can be larger than the selection: it goes in bounded
    queries, and no statement of the delete passes the driver's limit."""
    import app.services.deleted_synced_service as deleted_synced_service

    limit = 6
    monkeypatch.setattr(deleted_synced_service, "_INSERT_BATCH", 1)
    monkeypatch.setattr(deleted_synced_service, "_QUERY_BATCH", limit - 2)
    await card.sync(*_listing())
    rows = [await card.row(ext) for ext in ("fee-1", "fee-2", "buy-1")]
    for row in rows:
        row.raw_data = {**(row.raw_data or {}), PREVIOUS_VERSIONS_KEY: [
            {"external_id": f"hold-{row.external_id}", "remittance": None},
        ]}
    await card.session.commit()

    sizes: list[int] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if not executemany and parameters is not None:
            sizes.append(len(parameters))

    engine = card.session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert await bulk_delete_transactions(
            card.session, card.workspace_id, [row.id for row in rows]
        ) == 3
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert max(sizes) <= limit
    assert await _tombstones(card) == 6


@pytest.mark.asyncio
async def test_an_earlier_id_too_long_to_record_is_left_out(card):  # noqa: F811
    """An earlier id comes from the row's payload, with no length bound: one
    longer than the record holds is left out instead of failing the delete."""
    await card.sync(*_listing())
    booked = await card.row("buy-1")
    booked.raw_data = {**(booked.raw_data or {}), PREVIOUS_VERSIONS_KEY: [
        {"external_id": "x" * 256, "remittance": None},
    ]}
    await card.session.commit()

    assert await delete_transaction(card.session, booked.id, card.workspace_id)

    recorded = set(await card.session.scalars(
        select(DeletedSyncedTransaction.external_id).where(
            DeletedSyncedTransaction.account_id == card.id
        )
    ))
    assert recorded == {"buy-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_attachment_files_stay_when_recording_the_delete_fails(card, bulk):  # noqa: F811
    """A failed record rolls the delete back, so the files must not be gone
    by then: they are removed only after the record is written."""
    await card.sync(*_listing())
    fee = await card.row("fee-1")
    calls: list[str] = []

    async def failing_record(*_args, **_kwargs):
        calls.append("record")
        raise RuntimeError("insert failed")

    async def cleanup(*_args, **_kwargs):
        calls.append("cleanup")

    with patch("app.services.transaction_service.remember_deleted", failing_record), \
         patch("app.services.attachment_service.cleanup_attachment_files", cleanup), \
         pytest.raises(RuntimeError):
        if bulk:
            await bulk_delete_transactions(card.session, card.workspace_id, [fee.id])
        else:
            await delete_transaction(card.session, fee.id, card.workspace_id)

    assert calls == ["record"]


async def _move_to_checking(card, ext_id: str) -> Transaction:  # noqa: F811
    row = await card.row(ext_id)
    moved = await update_transaction(
        card.session, row.id, card.workspace_id, card.user_id,
        TransactionUpdate(account_id=card.checking_id),
    )
    await card.session.commit()
    assert moved is not None
    return moved


@pytest.mark.asyncio
async def test_a_row_moved_then_deleted_is_not_imported_again_on_its_feed(card):  # noqa: F811
    await card.sync(*_listing())
    moved = await _move_to_checking(card, "fee-1")

    assert await delete_transaction(card.session, moved.id, card.workspace_id)
    await card.sync(*_listing())

    # The card's feed still lists it: the record sits on the card, where the
    # entry came from, not on the account it was deleted from.
    assert await _count(card, "fee-1") == 0
    checking_records = await card.session.scalar(
        select(func.count()).select_from(DeletedSyncedTransaction).where(
            DeletedSyncedTransaction.account_id == card.checking_id
        )
    )
    assert checking_records == 0


@pytest.mark.asyncio
async def test_a_row_moved_away_is_not_imported_again_on_its_feed(card):  # noqa: F811
    await card.sync(*_listing())
    await _move_to_checking(card, "fee-1")

    await card.sync(*_listing())

    assert await _count(card, "fee-1") == 0
    moved_rows = await card.session.scalar(
        select(func.count()).select_from(Transaction).where(
            Transaction.account_id == card.checking_id,
            Transaction.external_id == "fee-1",
        )
    )
    assert moved_rows == 1


@pytest.mark.asyncio
async def test_a_row_moved_back_keeps_syncing(card):  # noqa: F811
    await card.sync(*_listing())
    moved = await _move_to_checking(card, "fee-1")
    await update_transaction(
        card.session, moved.id, card.workspace_id, card.user_id,
        TransactionUpdate(account_id=card.id),
    )
    await card.session.commit()

    await card.sync(*_listing())

    assert await _count(card, "fee-1") == 1


async def _new_feed(card) -> uuid.UUID:  # noqa: F811
    from app.models.bank_connection import BankConnection

    feed = BankConnection(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        provider="pluggy", external_id=f"item-{uuid.uuid4().hex[:8]}",
        institution_name="Bank", credentials={"item_id": "y"}, status="active",
        settings={}, created_at=datetime.now(timezone.utc),
    )
    card.session.add(feed)
    await card.session.flush()
    return feed.id


@pytest.mark.asyncio
async def test_a_row_deleted_after_its_account_changed_feeds_is_recorded(card):  # noqa: F811
    """A joint-account link took over the account: its old rows still carry
    the feed that brought them, but they never moved, so the record stays on
    the account the new feed fills."""
    from app.models.account import Account

    await card.sync(*_listing())
    account = await card.session.get(Account, card.id)
    account.connection_id = await _new_feed(card)
    await card.session.commit()

    fee = await card.row("fee-1")
    assert await delete_transaction(card.session, fee.id, card.workspace_id)

    assert await _tombstones(card) == 1


@pytest.mark.asyncio
async def test_a_row_moved_to_an_account_another_feed_fills_records_nothing_there(card):  # noqa: F811
    from app.models.account import Account

    await card.sync(*_listing())
    checking = await card.session.get(Account, card.checking_id)
    checking.connection_id = await _new_feed(card)
    await card.session.commit()
    moved = await _move_to_checking(card, "fee-1")

    assert await delete_transaction(card.session, moved.id, card.workspace_id)

    checking_records = await card.session.scalar(
        select(func.count()).select_from(DeletedSyncedTransaction).where(
            DeletedSyncedTransaction.account_id == card.checking_id
        )
    )
    assert checking_records == 0
    assert await _tombstones(card) == 1


@pytest.mark.asyncio
async def test_a_deleted_entry_without_a_reference_stays_out_after_a_reauthorisation(
    session, test_user, test_workspace
):
    """An Enable Banking entry without a reference is keyed by a fingerprint of
    the account uid, and a reauthorisation changes the uid. The held rows move
    to the new uid's ids when the account is rebound; a deleted one must stay
    out under its new id too."""
    from app.models.account import Account
    from app.providers.base import AccountData
    from app.providers.enable_banking import _txn_fingerprint
    from app.services.connection_service import _find_existing_connected_account

    conn = await _make_connection(session, test_user.id, "Trade Republic")
    conn.provider = "enable_banking"
    conn.workspace_id = test_workspace.id
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="uid-old", stable_external_id="hash-giro",
        name="Giro", type="checking", balance=Decimal("0"), currency="EUR",
    )
    session.add(account)

    def entry(text: str) -> dict:
        return {
            "booking_date": "2026-11-20",
            "transaction_amount": {"amount": "12.50", "currency": "EUR"},
            "credit_debit_indicator": "DBIT",
            "remittance_information": [text],
        }

    coffee, bread = entry("Coffee"), entry("Bread")
    rows = {}
    for raw in (coffee, bread):
        tx = Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account.id, source_connection_id=conn.id,
            external_id=_txn_fingerprint("uid-old", raw),
            description=raw["remittance_information"][0], amount=Decimal("12.50"),
            currency="EUR", date=date(2026, 11, 20), type="debit", source="sync",
            status="posted", raw_data=raw,
        )
        session.add(tx)
        rows[raw["remittance_information"][0]] = tx
    await session.commit()
    assert await delete_transaction(session, rows["Coffee"].id, test_workspace.id)

    await _find_existing_connected_account(
        session, conn,
        AccountData(
            external_id="uid-new", name="Giro", type="checking",
            balance=Decimal("0"), currency="EUR", stable_external_id="hash-giro",
        ),
        None, {"uid-new"},
    )
    feed = [
        TransactionData(
            external_id=_txn_fingerprint("uid-new", raw),
            description=raw["remittance_information"][0], amount=Decimal("12.50"),
            date=date(2026, 11, 20), type="debit", currency="EUR", raw_data=raw,
        )
        for raw in (coffee, bread)
    ]

    kept = await without_deleted(session, account.id, feed)
    assert [item.description for item in kept] == ["Bread"]


@pytest.mark.asyncio
async def test_a_deleted_entry_keeps_its_settled_hold_out_after_a_reauthorisation(
    session, test_user, test_workspace
):
    """A hold without a reference settles into a booked entry with one. The
    booked row keeps the hold's id among its earlier ones, keyed by the old
    account uid. Deleted, then reauthorised, the bank still listing the hold
    under the new uid's id: the hold stays out too."""
    from app.models.account import Account
    from app.providers.base import AccountData
    from app.providers.enable_banking import _txn_fingerprint
    from app.services.connection_service import (
        _find_existing_connected_account,
        _remember_previous_version,
    )

    conn = await _make_connection(session, test_user.id, "SEB")
    conn.provider = "enable_banking"
    conn.workspace_id = test_workspace.id
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="uid-old", stable_external_id="hash-card",
        name="Card", type="checking", balance=Decimal("0"), currency="SEK",
    )
    session.add(account)

    def hold(text: str) -> dict:
        return {
            "transaction_date": "2026-11-20",
            "transaction_amount": {"amount": "99.00", "currency": "SEK"},
            "credit_debit_indicator": "DBIT",
            "status": "PDNG",
            "remittance_information": [text],
        }

    shop, other = hold("SHOP STOCKHOLM"), hold("BAKERY")
    settled = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, source_connection_id=conn.id,
        external_id=_txn_fingerprint("uid-old", shop),
        description="SHOP STOCKHOLM", amount=Decimal("99.00"), currency="SEK",
        date=date(2026, 11, 20), type="debit", source="sync", status="pending",
        raw_data=shop,
    )
    # The booked entry takes the hold's row, as the sync settles it.
    _remember_previous_version(settled, "REF-SHOP")
    assert settled.raw_data is not None
    previous_versions = settled.raw_data[PREVIOUS_VERSIONS_KEY]
    settled.external_id = "REF-SHOP"
    settled.status = "posted"
    settled.raw_data = {
        **shop, "status": "BOOK", "booking_date": "2026-11-22",
        "entry_reference": "REF-SHOP",
        PREVIOUS_VERSIONS_KEY: previous_versions,
    }
    session.add(settled)
    await session.commit()
    assert await delete_transaction(session, settled.id, test_workspace.id)

    await _find_existing_connected_account(
        session, conn,
        AccountData(
            external_id="uid-new", name="Card", type="checking",
            balance=Decimal("0"), currency="SEK", stable_external_id="hash-card",
        ),
        None, {"uid-new"},
    )
    feed = [
        TransactionData(
            external_id=_txn_fingerprint("uid-new", raw),
            description=raw["remittance_information"][0], amount=Decimal("99.00"),
            date=date(2026, 11, 20), type="debit", currency="SEK", raw_data=raw,
            status="pending",
        )
        for raw in (shop, other)
    ]

    kept = await without_deleted(session, account.id, feed)
    assert [item.description for item in kept] == ["BAKERY"]


@pytest.mark.parametrize("reference", [123, 12.5, True, ["r"]])
def test_a_reference_that_is_not_text_gives_no_uid_scoped_id(reference):
    """Any provider's payload reaches these two, so neither may assume text."""
    from app.providers.enable_banking import fingerprint_fields, rekeyed_txn_id

    raw = {"entry_reference": reference, "booking_date": "2026-11-20"}
    assert rekeyed_txn_id("uid-old", "", "ext-1", raw) is None
    assert fingerprint_fields(raw) == {}
