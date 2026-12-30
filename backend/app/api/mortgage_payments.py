import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.money import MAX_MONEY_AMOUNT, MoneyOutOfRange, bounded_money
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.models.account import Account, account_shown_name
from app.models.category import Category
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.services import mortgage_service
from app.services.fx_rate_service import _resolve_rate, stamp_primary_amount

router = APIRouter(prefix="/api/mortgage-payments", tags=["mortgage payments"])


class AllocationInput(BaseModel):
    loan_account_id: uuid.UUID
    principal_amount: Decimal = Field(
        ge=0, le=MAX_MONEY_AMOUNT, decimal_places=2, allow_inf_nan=False
    )
    interest_amount: Decimal = Field(
        ge=0, le=MAX_MONEY_AMOUNT, decimal_places=2, allow_inf_nan=False
    )
    fees_amount: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        le=MAX_MONEY_AMOUNT,
        decimal_places=2,
        allow_inf_nan=False,
    )


class AllocationReplace(BaseModel):
    allocations: list[AllocationInput] = Field(min_length=1)
    # When True on a manual, unshared payment, updating the breakdown also
    # updates the payment transaction's amount to match principal + interest + fees.
    update_payment_amount: bool = False

    @model_validator(mode="after")
    def unique_loan_parts(self):
        ids = [row.loan_account_id for row in self.allocations]
        if len(ids) != len(set(ids)):
            raise ValueError("Each loan part can only appear once")
        return self


def _percentage(part: Decimal, total: Decimal) -> float:
    return float(part / total * 100) if total else 0.0


def _allocation_read(row: MortgagePaymentAllocation, loan: Account) -> dict:
    fees = row.fees_amount or Decimal("0.00")
    total = row.principal_amount + row.interest_amount + fees
    bank_managed = loan.connection_id is not None
    return {
        "loan_account_id": row.loan_account_id,
        "loan_name": loan.shown_name,
        "principal_amount": float(row.principal_amount),
        "interest_amount": float(row.interest_amount),
        "fees_amount": float(fees),
        "payment_amount": float(total),
        "principal_percentage": _percentage(row.principal_amount, total),
        "interest_percentage": _percentage(row.interest_amount, total),
        "fees_percentage": _percentage(fees, total),
        # The bank reports a connected loan's balance itself, so its principal
        # is never posted here; that is not the same as a pre-snapshot payment.
        "bank_managed": bank_managed,
        "historical": (
            not bank_managed and row.principal_amount > 0 and row.loan_transaction_id is None
        ),
    }


def _payment_read(
    payment: Transaction,
    payment_account: Account,
    rows: list[tuple[MortgagePaymentAllocation, Account]],
) -> dict:
    principal_total = sum((row.principal_amount for row, _ in rows), Decimal("0.00"))
    interest_total = sum((row.interest_amount for row, _ in rows), Decimal("0.00"))
    fees_total = sum((row.fees_amount or Decimal("0.00") for row, _ in rows), Decimal("0.00"))
    return {
        "payment_transaction_id": payment.id,
        "payment_amount": float(payment.amount),
        "currency": payment.currency,
        "payment_account_name": payment_account.shown_name,
        "allocations": [_allocation_read(row, loan) for row, loan in rows],
        "principal_total": float(principal_total),
        "interest_total": float(interest_total),
        "fees_total": float(fees_total),
        "principal_percentage": _percentage(principal_total, payment.amount),
        "interest_percentage": _percentage(interest_total, payment.amount),
        "fees_percentage": _percentage(fees_total, payment.amount),
    }


async def _get_payment(
    session: AsyncSession,
    payment_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    lock: bool = False,
):
    query = (
        select(Transaction, Account)
        .join(Account, Transaction.account_id == Account.id)
        .where(Transaction.id == payment_id, Transaction.workspace_id == workspace_id)
    )
    if lock:
        # Replacing a breakdown deletes and re-inserts its rows; two saves of
        # the same payment must take turns, or both insert the same loan part.
        # populate_existing ensures any ORM instance already in the identity map
        # reflects the committed state observed once the lock is acquired.
        query = query.with_for_update(of=Transaction).execution_options(
            populate_existing=True
        )
    result = await session.execute(query)
    return result.one_or_none()


async def _delete_allocations(
    session: AsyncSession, payment_id: uuid.UUID, workspace_id: uuid.UUID
) -> None:
    existing = await session.execute(
        select(MortgagePaymentAllocation.loan_transaction_id).where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == workspace_id,
        )
    )
    loan_transaction_ids = [row[0] for row in existing.all() if row[0] is not None]
    await session.execute(
        delete(MortgagePaymentAllocation).where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == workspace_id,
        )
    )
    if loan_transaction_ids:
        await session.execute(
            delete(Transaction).where(
                Transaction.id.in_(loan_transaction_ids),
                Transaction.source == MORTGAGE_PRINCIPAL_SOURCE,
            )
        )
    await session.flush()


@router.get("/{payment_id}")
async def get_mortgage_payment_allocations(
    payment_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    payment_row = await _get_payment(session, payment_id, ctx.workspace.id)
    if payment_row is None:
        raise HTTPException(404, "Payment transaction not found")
    payment, payment_account = payment_row
    result = await session.execute(
        select(MortgagePaymentAllocation, Account)
        .join(Account, MortgagePaymentAllocation.loan_account_id == Account.id)
        .where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == ctx.workspace.id,
        )
        .order_by(account_shown_name())
    )
    rows = [(allocation, loan) for allocation, loan in result.all()]
    return _payment_read(payment, payment_account, rows)


async def _validate_payment_and_allocations(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    payment: Transaction,
    payment_account: Account,
    data: AllocationReplace,
) -> dict[uuid.UUID, Account]:
    if payment.type != "debit" or payment_account.type == "loan" or payment.amount <= 0:
        raise HTTPException(400, "Mortgage allocations require a debit from a non-loan account")
    if payment.status != "posted":
        raise HTTPException(400, "Mortgage allocations require a posted payment")
    if payment.is_ignored:
        raise HTTPException(400, "An ignored payment cannot have a mortgage breakdown")
    if payment.category_id is not None and await session.scalar(
        select(Category.is_ignored).where(Category.id == payment.category_id)
    ):
        raise HTTPException(400, "A payment in an ignored category cannot have a mortgage breakdown")
    if payment.transfer_pair_id is not None:
        raise HTTPException(400, "A transfer to another account cannot be a mortgage payment")
    if payment.has_category_lines:
        raise HTTPException(
            400, "Undo the split across categories before adding a mortgage breakdown"
        )
    if any(
        row.principal_amount + row.interest_amount + row.fees_amount <= 0
        for row in data.allocations
    ):
        raise HTTPException(
            400, "Principal, interest, and fees must add up to a positive amount"
        )
    total = sum(
        (row.principal_amount + row.interest_amount + row.fees_amount for row in data.allocations),
        Decimal("0.00"),
    )
    if total != payment.amount:
        if not data.update_payment_amount:
            raise HTTPException(
                400, "Principal, interest, and fees must add up to the payment amount"
            )
        if payment_account.connection_id is not None or payment.source == "sync":
            raise HTTPException(
                400, "Cannot change the amount of a synchronized payment"
            )
        has_splits = (
            await session.scalar(
                select(TransactionSplit.id)
                .where(TransactionSplit.transaction_id == payment.id)
                .limit(1)
            )
            is not None
        )
        if has_splits:
            raise HTTPException(
                400, "Remove shared expense splits before changing this payment amount"
            )
        try:
            bounded_money(total, "amount")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    ids = [row.loan_account_id for row in data.allocations]
    result = await session.execute(
        select(Account).where(
            Account.id.in_(ids),
            Account.workspace_id == workspace_id,
            Account.type == "loan",
        )
    )
    loans = {account.id: account for account in result.scalars().all()}
    if len(loans) != len(ids):
        raise HTTPException(400, "Every linked account must be a loan in this workspace")
    if any(account.currency != payment.currency for account in loans.values()):
        raise HTTPException(400, "Payment and loan parts must use the same currency")
    return loans


@router.put("/{payment_id}")
async def replace_mortgage_payment_allocations(
    payment_id: uuid.UUID,
    data: AllocationReplace,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # Read scalar identifiers before any rollback, which expires session-bound ORM objects.
    workspace_id = ctx.workspace.id
    user_id = ctx.user_id
    primary_currency = ctx.user.primary_currency

    payment_row = await _get_payment(session, payment_id, workspace_id, lock=False)
    if payment_row is None:
        raise HTTPException(404, "Payment transaction not found")
    payment, payment_account = payment_row
    # Reject invalid requests before pre-warming FX rates so malformed 400s
    # never initiate an on-demand FX sync.
    await _validate_payment_and_allocations(
        session, workspace_id, payment, payment_account, data
    )
    initial_currency, initial_date = payment.currency, payment.date
    initial_account_currency = payment_account.currency
    owner_user = (
        await session.get(User, payment.user_id)
        if payment.user_id and payment.user_id != user_id
        else None
    )
    owner_primary_currency = (
        owner_user.primary_currency if owner_user is not None else primary_currency
    )
    if initial_currency != primary_currency:
        # Pre-warm FX rates outside the FOR UPDATE transaction because
        # sync_rates commits its session even when zero rates are synced.
        await _resolve_rate(session, initial_currency, primary_currency, initial_date)
    if initial_currency != owner_primary_currency and owner_primary_currency != primary_currency:
        await _resolve_rate(session, initial_currency, owner_primary_currency, initial_date)
    if data.update_payment_amount and initial_currency != initial_account_currency:
        await _resolve_rate(session, initial_currency, initial_account_currency, initial_date)
    # End any open pre-warm read transaction cleanly before acquiring FOR UPDATE.
    if session.in_transaction():
        await session.rollback()

    payment_row = await _get_payment(session, payment_id, workspace_id, lock=True)
    if payment_row is None:
        raise HTTPException(404, "Payment transaction not found")
    payment, payment_account = payment_row
    loans = await _validate_payment_and_allocations(
        session, workspace_id, payment, payment_account, data
    )

    # Stamp both the payment (when resized) and its principal entry in the
    # payment owner's display currency (ADR 0032), not the editor's.
    stamp_user_id = payment.user_id or user_id
    total = sum(
        (row.principal_amount + row.interest_amount + row.fees_amount for row in data.allocations),
        Decimal("0.00"),
    )
    if data.update_payment_amount and total != payment.amount:
        payment.amount = total
        try:
            await stamp_primary_amount(
                session, stamp_user_id, payment, allow_fetch=False, restamp_account=True
            )
        except MoneyOutOfRange as exc:
            raise HTTPException(422, str(exc)) from exc

    await _delete_allocations(session, payment_id, workspace_id)

    allocation_rows: list[tuple[MortgagePaymentAllocation, Account]] = []
    for item in data.allocations:
        loan = loans[item.loan_account_id]
        loan_tx_id = None
        opening_date = await mortgage_service.opening_balance_date(session, loan)
        if mortgage_service.posts_principal(
            loan, item.principal_amount, payment.date, opening_date
        ):
            try:
                loan_tx = await mortgage_service.create_principal_entry(
                    session,
                    loan,
                    stamp_user_id,
                    payment,
                    item.principal_amount,
                    allow_fetch=False,
                )
            except MoneyOutOfRange as exc:
                raise HTTPException(422, str(exc)) from exc
            loan_tx_id = loan_tx.id
        allocation = MortgagePaymentAllocation(
            workspace_id=workspace_id,
            payment_transaction_id=payment_id,
            loan_account_id=loan.id,
            principal_amount=item.principal_amount,
            interest_amount=item.interest_amount,
            fees_amount=item.fees_amount,
            loan_transaction_id=loan_tx_id,
        )
        session.add(allocation)
        allocation_rows.append((allocation, loan))

    await session.commit()
    return _payment_read(payment, payment_account, allocation_rows)


@router.delete("/{payment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mortgage_payment_allocations(
    payment_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if await _get_payment(session, payment_id, ctx.workspace.id, lock=True) is None:
        raise HTTPException(404, "Payment transaction not found")
    await _delete_allocations(session, payment_id, ctx.workspace.id)
    await session.commit()
