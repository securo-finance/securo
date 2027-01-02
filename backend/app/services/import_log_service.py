"""Undoing a statement import (`DELETE /api/import-logs/{id}`)."""
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.import_log import ImportLog
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.services import goal_allocation_service, recurring_detection_service
from app.services.goal_service import _lock_pocket_account


async def undo_transaction_import(
    session: AsyncSession, workspace_id: uuid.UUID, log: ImportLog
) -> None:
    """Delete what a statement import wrote: its transactions, their
    attachments, the detected recurring records only it supports (ADR 0077),
    and the log itself. Commits."""
    from app.services.attachment_service import cleanup_attachment_files

    log_id = log.id
    # A detection run of this import holds the log until it commits: waiting
    # here means its records exist by the time `forget_import` looks.
    await session.execute(select(ImportLog.id).where(ImportLog.id == log_id).with_for_update())
    # The bulk delete below bypasses the ORM, so the DB cascade would drop pocket
    # assignments silently. Lock non-card accounts then candidate rows in ID
    # order, re-filter to rows that still belong to this import (skipping any
    # adopted by a concurrent bank sync), then clear their pocket assignments.
    candidates = list(
        (
            await session.scalars(
                select(Transaction).where(
                    Transaction.import_id == log_id,
                    Transaction.workspace_id == workspace_id,
                )
            )
        ).all()
    )
    imported: list[Transaction] = []
    if candidates:
        account_ids = {tx.account_id for tx in candidates}
        pocket_eligible_ids = set(
            (
                await session.scalars(
                    select(Account.id).where(
                        Account.id.in_(account_ids),
                        Account.workspace_id == workspace_id,
                        Account.type != "credit_card",
                    )
                )
            ).all()
        )
        for account_id in sorted(pocket_eligible_ids, key=str):
            await _lock_pocket_account(session, workspace_id, account_id)
        candidate_ids = {tx.id for tx in candidates}
        locked = list(
            (
                await session.scalars(
                    select(Transaction)
                    .where(
                        Transaction.id.in_(candidate_ids),
                        Transaction.workspace_id == workspace_id,
                    )
                    .order_by(Transaction.id)
                    .with_for_update(of=Transaction)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        imported = [tx for tx in locked if tx.import_id == log_id]
        if any(tx.account_id not in account_ids for tx in imported):
            raise ValueError("Transaction account changed; retry this operation")
        await goal_allocation_service.clear_transactions_allocations(
            session, workspace_id, imported
        )
    tx_ids = [tx.id for tx in imported]
    # Clean up attachment files before deleting transactions
    await cleanup_attachment_files(session, tx_ids)
    # Also delete attachment DB records (raw SQL delete bypasses ORM cascade)
    if tx_ids:
        await session.execute(
            delete(TransactionAttachment).where(TransactionAttachment.transaction_id.in_(tx_ids))
        )
        await session.execute(
            delete(Transaction).where(
                Transaction.id.in_(tx_ids),
                Transaction.import_id == log_id,
            )
        )
    # Read once the import's rows are gone: a record is kept when the rest
    # of the transactions still show its pattern.
    await recurring_detection_service.forget_import(session, workspace_id, log_id)
    await session.delete(log)
    await session.commit()
