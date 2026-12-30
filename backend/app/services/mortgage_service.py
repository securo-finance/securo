import uuid
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.mortgage_payment_allocation import (
    LOAN_GENERATED_PAYMENT_SOURCE,
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.transaction import Transaction
from app.services.credit_card_service import apply_effective_date
from app.services.fx_rate_service import stamp_primary_amount

#: Key on a loan's `opening_balance` transaction `raw_data` that archives
#: standalone `loan_generated` rows temporarily hidden by a later opening
#: snapshot, so moving the snapshot back earlier restores them cleanly.
SUPPRESSED_LOAN_ROWS_KEY = "suppressed_loan_generated_rows"


def _serialize_generated_row(tx: Transaction) -> dict:
    return {
        "id": str(tx.id),
        "user_id": str(tx.user_id) if tx.user_id is not None else None,
        "category_id": str(tx.category_id) if tx.category_id is not None else None,
        "description": tx.description,
        "notes": tx.notes,
        "payee": tx.payee,
        "payee_id": str(tx.payee_id) if tx.payee_id is not None else None,
        "amount": str(Decimal(str(tx.amount)).quantize(Decimal("0.01"))),
        "currency": tx.currency,
        "date": tx.date.isoformat(),
        "type": tx.type,
        "status": tx.status,
        "is_paid": bool(tx.is_paid),
        "is_ignored": bool(tx.is_ignored),
        "exclude_from_pnl": bool(tx.exclude_from_pnl),
        "amount_primary": str(tx.amount_primary) if tx.amount_primary is not None else None,
        "fx_rate_used": str(tx.fx_rate_used) if tx.fx_rate_used is not None else None,
        "amount_account": str(tx.amount_account) if tx.amount_account is not None else None,
        "amount_account_source": tx.amount_account_source,
        "raw_data": dict(tx.raw_data) if isinstance(tx.raw_data, dict) else None,
    }


def _restore_generated_row(loan: Account, data: dict) -> Transaction:
    tx = Transaction(
        id=uuid.UUID(data["id"]),
        user_id=uuid.UUID(data["user_id"]) if data.get("user_id") else loan.user_id,
        workspace_id=loan.workspace_id,
        account_id=loan.id,
        category_id=uuid.UUID(data["category_id"]) if data.get("category_id") else None,
        description=data["description"],
        notes=data.get("notes"),
        payee=data.get("payee"),
        payee_id=uuid.UUID(data["payee_id"]) if data.get("payee_id") else None,
        amount=Decimal(data["amount"]),
        currency=data["currency"],
        date=date.fromisoformat(data["date"]),
        type=data["type"],
        status=data.get("status") or "posted",
        source=LOAN_GENERATED_PAYMENT_SOURCE,
        is_paid=bool(data.get("is_paid", True)),
        is_ignored=bool(data.get("is_ignored", False)),
        exclude_from_pnl=bool(data.get("exclude_from_pnl", True)),
        amount_primary=Decimal(data["amount_primary"]) if data.get("amount_primary") is not None else None,
        fx_rate_used=Decimal(data["fx_rate_used"]) if data.get("fx_rate_used") is not None else None,
        amount_account=Decimal(data["amount_account"]) if data.get("amount_account") is not None else None,
        amount_account_source=data.get("amount_account_source"),
        raw_data=dict(data["raw_data"]) if isinstance(data.get("raw_data"), dict) else None,
    )
    apply_effective_date(tx, loan)
    return tx


async def opening_balance_date(session: AsyncSession, loan: Account) -> Optional[date]:
    return await session.scalar(
        select(Transaction.date)
        .where(
            Transaction.account_id == loan.id,
            Transaction.workspace_id == loan.workspace_id,
            Transaction.source == "opening_balance",
        )
        .order_by(Transaction.date.desc())
        .limit(1)
    )


def posts_principal(
    loan: Account, principal: object, payment_date: date, opening_date: Optional[date]
) -> bool:
    """Whether a breakdown's principal belongs in the loan's own ledger.

    A bank-connected loan's balance comes from the bank, which also books the
    repayment itself; posting principal here would count it twice. An opening
    balance is a snapshot of the loan at the end of that date, so a payment on
    or before it is already reflected in the balance.
    """
    if not principal or loan.connection_id is not None:
        return False
    return opening_date is None or payment_date > opening_date


def principal_entry(
    loan: Account, user_id: uuid.UUID, payment: Transaction, principal
) -> Transaction:
    prefix = "Principal repayment: "
    raw_description = payment.description or ""
    entry = Transaction(
        user_id=user_id,
        workspace_id=loan.workspace_id,
        account_id=loan.id,
        description=f"{prefix}{raw_description[: 500 - len(prefix)]}",
        amount=principal,
        currency=loan.currency,
        date=payment.date,
        type="credit",
        status="posted",
        source=MORTGAGE_PRINCIPAL_SOURCE,
        is_paid=True,
        exclude_from_pnl=True,
    )
    apply_effective_date(entry, loan)
    return entry


async def create_principal_entry(
    session: AsyncSession,
    loan: Account,
    user_id: uuid.UUID,
    payment: Transaction,
    principal,
    *,
    allow_fetch: bool = True,
) -> Transaction:
    entry = principal_entry(loan, user_id, payment, principal)
    await stamp_primary_amount(session, user_id, entry, allow_fetch=allow_fetch)
    session.add(entry)
    await session.flush()
    return entry


async def resync_principal_entries(
    session: AsyncSession,
    loan: Account,
    *,
    extra_archived_rows: Optional[list[dict]] = None,
) -> None:
    """Re-apply the posting rule to every breakdown on this loan.

    Called when the loan's opening balance moves: a later snapshot already
    includes repayments made before it, and an earlier one no longer does.
    Does not commit; the caller owns the transaction boundary.
    """
    opening_tx = await session.scalar(
        select(Transaction)
        .where(
            Transaction.account_id == loan.id,
            Transaction.workspace_id == loan.workspace_id,
            Transaction.source == "opening_balance",
        )
        .order_by(Transaction.date.desc())
        .limit(1)
    )
    opening_date = opening_tx.date if opening_tx is not None else None
    rows = await session.execute(
        select(MortgagePaymentAllocation, Transaction)
        .join(Transaction, Transaction.id == MortgagePaymentAllocation.payment_transaction_id)
        .where(MortgagePaymentAllocation.loan_account_id == loan.id)
    )
    for allocation, payment in rows.all():
        wanted = posts_principal(loan, allocation.principal_amount, payment.date, opening_date)
        if wanted and allocation.loan_transaction_id is None:
            entry = await create_principal_entry(
                session,
                loan,
                payment.user_id,
                payment,
                allocation.principal_amount,
                allow_fetch=False,
            )
            allocation.loan_transaction_id = entry.id
        elif not wanted and allocation.loan_transaction_id is not None:
            entry_id = allocation.loan_transaction_id
            # Detach first: the principal entry's foreign key cascades to the
            # breakdown row, which has to survive.
            await session.execute(
                update(MortgagePaymentAllocation)
                .where(MortgagePaymentAllocation.id == allocation.id)
                .values(loan_transaction_id=None)
            )
            allocation.loan_transaction_id = None
            entry = await session.get(Transaction, entry_id)
            if entry is not None:
                await session.delete(entry)
    # Standalone generated rows on the loan (principal-only installments and
    # readjustments) have no MortgagePaymentAllocation. Archive rows covered by
    # a later opening snapshot on the opening transaction's raw_data so moving
    # the snapshot back earlier restores them cleanly.
    raw_opening = dict(opening_tx.raw_data) if (opening_tx is not None and isinstance(opening_tx.raw_data, dict)) else {}
    existing_archived = [
        *(extra_archived_rows or []),
        *list(raw_opening.get(SUPPRESSED_LOAN_ROWS_KEY) or []),
    ]
    archived_by_id: dict[str, dict] = {
        item["id"]: item for item in existing_archived if isinstance(item, dict) and item.get("id")
    }

    if archived_by_id:
        to_restore: list[dict] = []
        still_archived: dict[str, dict] = {}
        for row_id, item in archived_by_id.items():
            raw_date = item.get("date")
            item_date = date.fromisoformat(raw_date) if isinstance(raw_date, str) else None
            if opening_date is None or (item_date is not None and item_date > opening_date):
                to_restore.append(item)
            else:
                still_archived[row_id] = item
        if to_restore:
            restore_uuids = [uuid.UUID(item["id"]) for item in to_restore]
            already_present = set(
                (
                    await session.scalars(
                        select(Transaction.id).where(
                            Transaction.workspace_id == loan.workspace_id,
                            Transaction.id.in_(restore_uuids),
                        )
                    )
                ).all()
            )
            for item in to_restore:
                if uuid.UUID(item["id"]) not in already_present:
                    session.add(_restore_generated_row(loan, item))
        archived_by_id = still_archived

    if opening_date is not None:
        covered_rows = list(
            (
                await session.scalars(
                    select(Transaction).where(
                        Transaction.account_id == loan.id,
                        Transaction.workspace_id == loan.workspace_id,
                        Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                        Transaction.date <= opening_date,
                    )
                )
            ).all()
        )
        if covered_rows:
            for row in covered_rows:
                archived_by_id[str(row.id)] = _serialize_generated_row(row)
            covered_ids = [row.id for row in covered_rows]
            await session.execute(
                delete(Transaction).where(
                    Transaction.id.in_(covered_ids),
                    Transaction.workspace_id == loan.workspace_id,
                )
            )

    if opening_tx is not None:
        if archived_by_id:
            raw_opening[SUPPRESSED_LOAN_ROWS_KEY] = sorted(
                archived_by_id.values(), key=lambda r: (r.get("date", ""), r.get("id", ""))
            )
            opening_tx.raw_data = raw_opening
        elif SUPPRESSED_LOAN_ROWS_KEY in raw_opening:
            raw_opening.pop(SUPPRESSED_LOAN_ROWS_KEY, None)
            opening_tx.raw_data = raw_opening or None
    await session.flush()
