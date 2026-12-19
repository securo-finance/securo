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
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.deleted_synced_transaction import DeletedSyncedTransaction
from app.models.transaction import Transaction
from app.providers.base import TransactionData

_SYNC_SOURCE = "sync"


async def remember_deleted(session: AsyncSession, rows: Iterable[Transaction]) -> None:
    """Record the synced ``rows`` about to be deleted.

    A provider id another row of the account still holds is left alone: that
    row keeps syncing (a stray duplicate was deleted, not the entry)."""
    rows = list(rows)
    keys = {
        (row.account_id, row.external_id): row.workspace_id
        for row in rows
        if row.source == _SYNC_SOURCE and row.external_id
    }
    if not keys:
        return
    deleted_ids = {row.id for row in rows}
    account_ids = {account_id for account_id, _ in keys}
    external_ids = {external_id for _, external_id in keys}
    kept = {
        (account_id, external_id)
        for row_id, account_id, external_id in await session.execute(
            select(Transaction.id, Transaction.account_id, Transaction.external_id).where(
                Transaction.account_id.in_(account_ids),
                Transaction.external_id.in_(external_ids),
            )
        )
        if row_id not in deleted_ids
    }
    known = set(
        (
            await session.execute(
                select(
                    DeletedSyncedTransaction.account_id, DeletedSyncedTransaction.external_id
                ).where(
                    DeletedSyncedTransaction.account_id.in_(account_ids),
                    DeletedSyncedTransaction.external_id.in_(external_ids),
                )
            )
        ).all()
    )
    for (account_id, external_id), workspace_id in keys.items():
        if (account_id, external_id) in kept or (account_id, external_id) in known:
            continue
        session.add(DeletedSyncedTransaction(
            workspace_id=workspace_id, account_id=account_id, external_id=external_id
        ))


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
