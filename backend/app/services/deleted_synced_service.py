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


async def remember_deleted(session: AsyncSession, rows: Iterable[Transaction]) -> None:
    """Record the synced ``rows`` about to be deleted.

    Each row's earlier provider ids (a hold the booked entry replaced, which
    the bank may still list) are recorded with its current one. A provider id
    another row of the account still holds is left alone: that row keeps
    syncing (a stray duplicate was deleted, not the entry)."""
    from app.services.connection_service import _previous_external_ids

    rows = list(rows)
    keys: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    for row in rows:
        if row.source != _SYNC_SOURCE or not row.external_id:
            continue
        for external_id in {row.external_id, *_previous_external_ids(row.raw_data)}:
            # An earlier id comes from the payload, unbounded: a longer one
            # than the record holds is left out rather than failing the delete.
            if len(external_id) <= EXTERNAL_ID_LENGTH:
                keys[(row.account_id, external_id)] = row.workspace_id
    if not keys:
        return
    deleted_ids = {row.id for row in rows}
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
    deleted = set(
        await session.scalars(
            select(DeletedSyncedTransaction.external_id).where(
                DeletedSyncedTransaction.account_id == account_id,
                DeletedSyncedTransaction.external_id.in_(incoming),
            )
        )
    )
    if not deleted:
        return list(items)
    deleted -= set(
        await session.scalars(
            select(Transaction.external_id).where(
                Transaction.account_id == account_id,
                Transaction.external_id.in_(deleted),
            )
        )
    )
    return [item for item in items if item.external_id not in deleted]
