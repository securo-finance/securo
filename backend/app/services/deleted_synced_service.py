"""Synced rows a person deleted stay deleted (#2277).

Deleting a synced transaction drops its provider id with it, so a provider
that lists the entry again (Pluggy re-reads the last 14 days and sometimes
re-creates old entries) would bring it back as new, silently moving the
account's past balances. The id is kept per account, and the bank sync
leaves those entries out of what it reads.
"""
import uuid
from typing import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.credit_card_bill import CreditCardBill
from app.models.deleted_synced_transaction import (
    EXTERNAL_ID_LENGTH,
    DeletedSyncedTransaction,
)
from app.models.transaction import Transaction
from app.providers.base import TransactionData

_SYNC_SOURCE = "sync"
#: Rows per insert: four values each keeps a large bulk delete under the
#: driver's 32,767 bound parameters.
_INSERT_BATCH = 1000
#: Provider ids per lookup of the ones another row still holds.
_QUERY_BATCH = 10000
#: Marks the record of an Enable Banking entry without a reference by the
#: account-uid-free form of its fingerprint (see ``_uid_free_id``).
_UID_FREE_PREFIX = "uid-free:"


def _uid_free_id(account_uid: str | None, external_id: str | None, raw: object) -> str | None:
    """The id an Enable Banking entry without a reference keeps across
    reauthorisations, or None for any other id.

    Such an entry is keyed by a fingerprint of the account uid, and every
    reauthorisation gives the account a new uid. The held rows are re-keyed
    when the account is rebound, but a deleted one has no row left to re-key:
    its record also goes under this form, which leaves the uid out."""
    from app.providers.enable_banking import rekeyed_txn_id

    if not account_uid:
        return None
    uid_free = rekeyed_txn_id(account_uid, "", external_id, raw)
    return f"{_UID_FREE_PREFIX}{uid_free}" if uid_free else None


async def remember_deleted(session: AsyncSession, rows: Iterable[Transaction]) -> None:
    """Record the synced ``rows`` about to be deleted, or about to leave their
    account for another one.

    Each row's earlier provider ids (a hold the booked entry replaced, which
    the bank may still list) are recorded with its current one. A provider id
    another row of the account still holds is left alone: that row keeps
    syncing (a stray duplicate was deleted, not the entry). A row the person
    moved to an account another feed fills records nothing there: its id
    belongs to the feed it came from, which got its record when it moved. A
    row whose account changed feeds under it (a joint-account link promoted)
    was not moved, and is recorded where it is."""
    from app.services.connection_service import (
        _previous_external_ids,
        _previous_fingerprints,
    )

    rows = list(rows)
    # Every row going, synced or not, is gone as a holder of its id.
    deleted_ids = {row.id for row in rows}
    rows = [row for row in rows if row.source == _SYNC_SOURCE and row.external_id]
    if not rows:
        return
    feed_of: dict[uuid.UUID, uuid.UUID | None] = {}
    uid_of: dict[uuid.UUID, str | None] = {}
    for account_id, connection_id, account_uid in await session.execute(
        select(Account.id, Account.connection_id, Account.external_id).where(
            Account.id.in_({row.account_id for row in rows})
        )
    ):
        feed_of[account_id] = connection_id
        uid_of[account_id] = account_uid
    # A row its account's feed no longer fills was either moved here by the
    # person, or its account's feed changed (a joint-account link took over).
    # Only a move left a record of the id on the account it left.
    other_feed = [
        row
        for row in rows
        if row.source_connection_id is not None
        and feed_of.get(row.account_id) != row.source_connection_id
    ]
    moved = await _moved_rows(session, other_feed)
    keys: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    uid_free: dict[tuple[uuid.UUID, str], tuple[str, uuid.UUID]] = {}
    for row in rows:
        if row.id in moved:
            continue
        assert row.external_id is not None  # kept by the filter above
        account_uid = uid_of.get(row.account_id)
        # A hold without a reference the booked entry replaced keeps the
        # fields of its id, so the bank still listing it after a
        # reauthorisation is left out too.
        for external_id, raw in [
            (row.external_id, row.raw_data), *_previous_fingerprints(row.raw_data)
        ]:
            uid_free_id = _uid_free_id(account_uid, external_id, raw)
            if uid_free_id is not None:
                uid_free[(row.account_id, external_id)] = (uid_free_id, row.workspace_id)
        for external_id in {row.external_id, *_previous_external_ids(row.raw_data)}:
            # An earlier id comes from the payload, unbounded: a longer one
            # than the record holds is left out rather than failing the delete.
            if len(external_id) <= EXTERNAL_ID_LENGTH:
                keys[(row.account_id, external_id)] = row.workspace_id
    keys.update(
        await _bill_charges_carried_by(
            session, [row for row in rows if row.id not in moved], deleted_ids
        )
    )
    if not keys:
        return
    by_account: dict[uuid.UUID, list[str]] = {}
    for account_id, external_id in keys:
        by_account.setdefault(account_id, []).append(external_id)
    kept: set[tuple[uuid.UUID, str]] = set()
    # The earlier ids make this lookup larger than the selection itself, so
    # it goes per account and in bounded chunks, like the inserts below.
    for account_id, external_ids in by_account.items():
        for start in range(0, len(external_ids), _QUERY_BATCH):
            kept.update(
                (account_id, external_id)
                for row_id, external_id in await session.execute(
                    select(Transaction.id, Transaction.external_id).where(
                        Transaction.account_id == account_id,
                        Transaction.external_id.in_(external_ids[start:start + _QUERY_BATCH]),
                    )
                )
                if row_id not in deleted_ids
            )
    values = [
        {
            "id": uuid.uuid4(),
            "workspace_id": workspace_id,
            "account_id": account_id,
            "external_id": external_id,
        }
        for (account_id, external_id), workspace_id in keys.items()
        if (account_id, external_id) not in kept
    ]
    # A row another one still holds the id of keeps syncing, so its entry is
    # not recorded under the uid-free form either.
    values.extend(
        {
            "id": uuid.uuid4(),
            "workspace_id": workspace_id,
            "account_id": key[0],
            "external_id": uid_free_id,
        }
        for key, (uid_free_id, workspace_id) in uid_free.items()
        if key not in kept
    )
    if not values:
        return
    # An id already recorded (an earlier delete, or an overlapping bulk delete
    # that got there first) is left as it is.
    insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    for start in range(0, len(values), _INSERT_BATCH):
        await session.execute(
            insert(DeletedSyncedTransaction)
            .values(values[start:start + _INSERT_BATCH])
            .on_conflict_do_nothing(index_elements=["account_id", "external_id"])
        )


async def _bill_charges_carried_by(
    session: AsyncSession, rows: Sequence[Transaction], going: set[uuid.UUID]
) -> dict[tuple[uuid.UUID, str], uuid.UUID]:
    """The bill finance charges the synced ``rows`` stand in for, keyed as
    ``remember_deleted`` records them.

    The sync does not make a bill's charge that a regular transaction on the
    bill already carries. Once the rows ``going`` leave, the charges they
    carried would be made again under their own ``bill_charge:`` ids, so those
    ids are recorded with theirs. The same claim rules the sync uses decide
    which charges they carried."""
    from app.services.connection_service import (
        _claim_finance_charge_twins,
        _parse_finance_charges,
        _regular_finance_charge_rows,
    )

    bills = {
        (row.account_id, row.bill_id): row.workspace_id
        for row in rows
        if row.bill_id is not None
        and row.type == "debit"
        and not (row.external_id or "").startswith("bill_charge:")
    }
    keys: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    for (account_id, bill_id), workspace_id in bills.items():
        bill = await session.get(CreditCardBill, bill_id)
        raw_charges = ((bill.raw_data if bill else None) or {}).get("financeCharges")
        if bill is None or not bill.external_id or not isinstance(raw_charges, list):
            continue
        charges = _parse_finance_charges(raw_charges)
        if not charges:
            continue
        amounts = [abs(amount) for _, amount in charges]
        regular = await _regular_finance_charge_rows(session, account_id, bill_id)
        if not any(row.id in going for row in regular):
            continue
        before = _claim_finance_charge_twins(list(regular), amounts)
        after = _claim_finance_charge_twins(
            [row for row in regular if row.id not in going], amounts
        )
        for (raw, _), carried, still_carried in zip(charges, before, after):
            external_id = f"bill_charge:{bill.external_id}:{raw['id']}"
            if carried and not still_carried and len(external_id) <= EXTERNAL_ID_LENGTH:
                keys[(account_id, external_id)] = workspace_id
    return keys


async def _moved_rows(
    session: AsyncSession, rows: Sequence[Transaction]
) -> set[uuid.UUID]:
    """Ids of the ``rows`` the person moved from another account: moving one
    records its provider id on the account it left (see ``remember_deleted``)."""
    if not rows:
        return set()
    external_ids = list({row.external_id for row in rows if row.external_id})
    recorded: dict[str, set[uuid.UUID]] = {}
    for start in range(0, len(external_ids), _QUERY_BATCH):
        for account_id, external_id in await session.execute(
            select(DeletedSyncedTransaction.account_id, DeletedSyncedTransaction.external_id).where(
                DeletedSyncedTransaction.workspace_id.in_({row.workspace_id for row in rows}),
                DeletedSyncedTransaction.external_id.in_(external_ids[start:start + _QUERY_BATCH]),
            )
        ):
            recorded.setdefault(external_id, set()).add(account_id)
    return {
        row.id
        for row in rows
        if recorded.get(row.external_id or "", set()) - {row.account_id}
    }


async def is_deleted(session: AsyncSession, account_id: uuid.UUID, external_id: str) -> bool:
    """Whether a person deleted the synced entry ``external_id`` from ``account_id``."""
    return bool(
        await session.scalar(
            select(DeletedSyncedTransaction.id).where(
                DeletedSyncedTransaction.account_id == account_id,
                DeletedSyncedTransaction.external_id == external_id,
            )
        )
    )


async def without_deleted(
    session: AsyncSession, account_id: uuid.UUID, items: Sequence[TransactionData]
) -> list[TransactionData]:
    """``items`` (provider transactions, with ``external_id``) without the ones
    a person deleted from ``account_id``.

    An id a stored row of the account holds again (the person re-added it, or
    an import adopted it) stays: that row is matched as any other."""
    incoming = {item.external_id for item in items if item.external_id}
    if not incoming:
        return list(items)
    account_uid = await session.scalar(select(Account.external_id).where(Account.id == account_id))
    uid_free = {
        item.external_id: uid_free_id
        for item in items
        if item.external_id
        and (uid_free_id := _uid_free_id(account_uid, item.external_id, item.raw_data))
    }
    recorded = set(
        await session.scalars(
            select(DeletedSyncedTransaction.external_id).where(
                DeletedSyncedTransaction.account_id == account_id,
                DeletedSyncedTransaction.external_id.in_(incoming | set(uid_free.values())),
            )
        )
    )
    if not recorded:
        return list(items)
    deleted = {
        external_id
        for external_id in incoming
        if external_id in recorded or uid_free.get(external_id) in recorded
    }
    deleted -= set(
        await session.scalars(
            select(Transaction.external_id).where(
                Transaction.account_id == account_id,
                Transaction.external_id.in_(deleted),
            )
        )
    )
    return [item for item in items if item.external_id not in deleted]
