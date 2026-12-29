import uuid
from datetime import date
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
    entry = Transaction(
        user_id=user_id,
        workspace_id=loan.workspace_id,
        account_id=loan.id,
        description=f"Principal repayment: {payment.description}",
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


async def resync_principal_entries(session: AsyncSession, loan: Account) -> None:
    """Re-apply the posting rule to every breakdown on this loan.

    Called when the loan's opening balance moves: a later snapshot already
    includes repayments made before it, and an earlier one no longer does.
    Does not commit; the caller owns the transaction boundary.
    """
    opening_date = await opening_balance_date(session, loan)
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
    # readjustments) have no MortgagePaymentAllocation, so reconcile them here
    # by their explicit source without touching real manual transactions.
    if opening_date is not None:
        await session.execute(
            delete(Transaction).where(
                Transaction.account_id == loan.id,
                Transaction.workspace_id == loan.workspace_id,
                Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                Transaction.date <= opening_date,
            )
        )
    await session.flush()
