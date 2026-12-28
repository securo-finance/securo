import uuid
from datetime import date
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.reports import _add_years
from app.core.app_clock import app_today
from app.core.database import get_async_session
from app.core.money import MoneyOutOfRange
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.schemas.account import (
    AccountBalanceAdjustment,
    AccountBalanceUpdate,
    AccountCreate,
    AccountCardRead,
    AccountCardsUpdate,
    AccountRead,
    AccountRunningBalancePoint,
    LoanBalanceAdjustment,
    LoanBalanceUpdate,
    LoanPastPaymentsPreviewRead,
    LoanPastPaymentsPreviewRequest,
    LoanScheduleRead,
    AccountSummary,
    AccountUpdate,
    CreditCardBillRead,
)
from app.services import account_service
from app.services.fx_rate_service import _resolve_rate

router = APIRouter(prefix="/api/accounts", tags=["accounts"])

# Same cap as the reports' custom range (`_MAX_CUSTOM_RANGE_YEARS`), counted
# the same way: the series has one point per day. The account page charts the
# latest part of a longer range (#1202).
_MAX_RUNNING_BALANCE_YEARS = 10


@router.get("", response_model=list[AccountRead])
async def list_accounts(
    include_closed: bool = False,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    accounts = await account_service.get_accounts(session, ctx.workspace.id, include_closed=include_closed)
    for acc in accounts:
        await _convert_to_primary(session, acc, ctx.user.primary_currency)
    return accounts


async def _convert_to_primary(session: AsyncSession, acc: dict, primary_currency: str) -> None:
    """Fill the primary-currency balance and open bill of a serialized account."""
    if acc["currency"] == primary_currency:
        return
    # Use the real rate only: the 1:1 fallback would present a foreign
    # balance as already converted (issue #1165). Leaving it unset makes
    # the UI show the native currency and flag the missing rate.
    rate = await _resolve_rate(session, acc["currency"], primary_currency)
    if rate is None:
        acc["fx_fallback"] = True
        return
    converted = Decimal(str(acc["current_balance"])) * rate
    acc["balance_primary"] = float(converted.quantize(Decimal("0.01")))
    if acc["open_bill_total"] is not None:
        bill = Decimal(str(acc["open_bill_total"])) * rate
        acc["open_bill_total_primary"] = float(bill.quantize(Decimal("0.01")))
    if acc.get("line_open_bill_total") is not None:
        line = Decimal(str(acc["line_open_bill_total"])) * rate
        acc["line_open_bill_total_primary"] = float(line.quantize(Decimal("0.01")))


@router.get("/linked-cards", response_model=list[AccountCardRead])
async def list_linked_cards(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """List provider-discovered card endings for the current workspace."""
    return await account_service.get_workspace_linked_cards(session, ctx.workspace.id)


@router.post("/loan-past-payments-preview", response_model=LoanPastPaymentsPreviewRead)
async def preview_loan_past_payments(
    data: LoanPastPaymentsPreviewRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await account_service.preview_past_loan_payments(session, ctx.workspace.id, data)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/{account_id}/summary", response_model=AccountSummary)
async def get_account_summary(
    account_id: uuid.UUID,
    date_from: Optional[str] = Query(None, alias="from", description="YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, alias="to", description="YYYY-MM-DD"),
    bill_id: Optional[uuid.UUID] = Query(None, description="Aggregate by bill_id (issue #92); takes precedence over from/to"),
    unbilled_only: bool = Query(False, description="Cycle-math fallback only: exclude txs already linked to any bill"),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    from_date = date.fromisoformat(date_from) if date_from else None
    to_date = date.fromisoformat(date_to) if date_to else None
    summary = await account_service.get_account_summary(
        session, account_id, ctx.workspace.id, date_from=from_date, date_to=to_date,
        bill_id=bill_id, unbilled_only=unbilled_only,
    )
    if not summary:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    account = await account_service.get_account(session, account_id, ctx.workspace.id)
    primary_currency = ctx.user.primary_currency
    if account and account.currency != primary_currency:
        # Same rule as list_accounts: without a real rate, leave the *_primary
        # fields unset instead of returning 1:1 values as if converted (#1165).
        rate = await _resolve_rate(session, account.currency, primary_currency)
        if rate is None:
            summary["fx_fallback"] = True
        else:
            for field in (
                "current_balance", "opening_balance", "monthly_income",
                "monthly_expenses", "projected_income", "projected_expenses",
            ):
                converted = Decimal(str(summary[field])) * rate
                summary[f"{field}_primary"] = float(converted.quantize(Decimal("0.01")))
            # The page shows projected_expenses - carried_credit: the credit is
            # what the converted spending loses once the net is converted and
            # rounded on its own, so the bill matches the converted balance to
            # the cent (#2345).
            net = account_service.cycle_bill_total(summary) * rate
            summary["carried_credit_primary"] = float(
                Decimal(str(summary["projected_expenses_primary"]))
                - net.quantize(Decimal("0.01"))
            )

    return summary


@router.get("/{account_id}/balance-history")
async def get_account_balance_history(
    account_id: uuid.UUID,
    date_from: Optional[str] = Query(None, alias="from", description="YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, alias="to", description="YYYY-MM-DD"),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    from_date = date.fromisoformat(date_from) if date_from else None
    to_date = date.fromisoformat(date_to) if date_to else None
    history = await account_service.get_account_balance_history(
        session, account_id, ctx.workspace.id, date_from=from_date, date_to=to_date,
    )
    if history is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    account = await account_service.get_account(session, account_id, ctx.workspace.id)
    primary_currency = ctx.user.primary_currency
    if account and account.currency != primary_currency:
        for point in history:
            point_date = date.fromisoformat(point["date"])
            rate = await _resolve_rate(session, account.currency, primary_currency, point_date)
            if rate is None:
                point["fx_fallback"] = True
            else:
                converted = Decimal(str(point["balance"])) * rate
                point["balance_primary"] = float(converted.quantize(Decimal("0.01")))

    return history


@router.get("/{account_id}/running-balance", response_model=list[AccountRunningBalancePoint])
async def get_account_running_balance(
    account_id: uuid.UUID,
    date_from: Optional[date] = Query(None, alias="from"),
    date_to: Optional[date] = Query(None, alias="to"),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Daily account balance on immutable bank dates (#1202).

    Missing bounds default like the summary's: month start to today.
    """
    today = app_today()
    date_from = date_from or today.replace(day=1)
    date_to = date_to or today
    if date_to < date_from:
        raise HTTPException(status_code=422, detail="to must be on or after from")
    if date_to > _add_years(date_from, _MAX_RUNNING_BALANCE_YEARS):
        raise HTTPException(
            status_code=422,
            detail=f"Range is too wide (max {_MAX_RUNNING_BALANCE_YEARS} years)",
        )

    try:
        series = await account_service.get_account_running_balance(
            session, account_id, ctx.workspace.id, ctx.user.primary_currency,
            date_from, date_to,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if series is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return series


@router.get("/{account_id}/bills", response_model=list[CreditCardBillRead])
async def get_account_bills(
    account_id: uuid.UUID,
    limit: int = Query(24, ge=1, le=200, description="Max bills to return, newest due_date first"),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """List credit-card bills for an account, newest due_date first.

    Returns an empty list for non-CC accounts and for CC accounts that have
    no synced bills (provider doesn't expose them, or first sync hasn't
    happened). Issue #92.
    """
    bills = await account_service.get_credit_card_bills(
        session, account_id, ctx.workspace.id, limit=limit,
    )
    if bills is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return bills


@router.get("/{account_id}/loan-schedule", response_model=LoanScheduleRead)
async def get_loan_schedule(
    account_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    schedule = await account_service.get_loan_schedule(session, account_id, ctx.workspace.id)
    if schedule is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan account not found")
    return schedule


@router.post("/{account_id}/loan-balance", response_model=LoanBalanceAdjustment)
async def adjust_loan_balance(
    account_id: uuid.UUID,
    data: LoanBalanceUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        result = await account_service.adjust_loan_balance(
            session, account_id, ctx.workspace.id, ctx.user_id, data
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan account not found")
    return result


@router.post("/{account_id}/balance-adjustment", response_model=AccountBalanceAdjustment)
async def adjust_account_balance(
    account_id: uuid.UUID,
    data: AccountBalanceUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        result = await account_service.adjust_account_balance(
            session, account_id, ctx.workspace.id, ctx.user_id, data
        )
    except MoneyOutOfRange as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return result


@router.get("/{account_id}/linked-cards", response_model=list[AccountCardRead])
async def get_linked_cards(
    account_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    cards = await account_service.get_linked_cards(session, account_id, ctx.workspace.id)
    if cards is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return cards


@router.patch("/{account_id}/linked-cards", response_model=list[AccountCardRead])
async def update_linked_cards(
    account_id: uuid.UUID,
    data: AccountCardsUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        cards = await account_service.update_linked_card_labels(
            session, account_id, ctx.workspace.id, data.cards
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if cards is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return cards


@router.get("/{account_id}", response_model=AccountRead)
async def get_account(
    account_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    account = await account_service.get_account_with_balances(session, account_id, ctx.workspace.id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    await _convert_to_primary(session, account, ctx.user.primary_currency)
    return account


@router.post("", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
async def create_account(
    data: AccountCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        language = (ctx.user.preferences or {}).get("language")
        account = await account_service.create_account(
            session, ctx.workspace.id, ctx.user_id, data, language=language
        )
    except account_service.DuplicateLoanTermsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "duplicate_loan_terms",
                "message": str(exc),
                "existing_account_id": str(exc.existing_loan_id),
                "existing_account_name": exc.existing_loan_name,
                "name": exc.existing_loan_name,
            },
        ) from exc
    except MoneyOutOfRange as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return account_service.serialize_account(account, None, None)


@router.patch("/{account_id}", response_model=AccountRead)
async def update_account(
    account_id: uuid.UUID,
    data: AccountUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        language = (ctx.user.preferences or {}).get("language")
        account = await account_service.update_account(
            session, account_id, ctx.workspace.id, data, language=language
        )
    except account_service.DuplicateLoanTermsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "duplicate_loan_terms",
                "message": str(exc),
                "existing_account_id": str(exc.existing_loan_id),
                "existing_account_name": exc.existing_loan_name,
                "name": exc.existing_loan_name,
            },
        ) from exc
    except MoneyOutOfRange as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    # Re-read post-commit so the response resolves the institution/display
    # name pair exactly like GET (update_account leaves the row expired).
    account = await account_service.get_account_with_balances(session, account_id, ctx.workspace.id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return account


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    account_id: uuid.UUID,
    undo_generated_payments: bool = Query(
        False,
        description="For loan accounts: also remove auto-generated past payments and their breakdowns from paying accounts before deleting the loan.",
    ),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        deleted = await account_service.delete_account(
            session,
            account_id,
            ctx.workspace.id,
            undo_generated_payments=undo_generated_payments,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")


@router.post("/{account_id}/close", response_model=AccountRead)
async def close_account(
    account_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        account = await account_service.close_account(session, account_id, ctx.workspace.id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return account


@router.post("/{account_id}/reopen", response_model=AccountRead)
async def reopen_account(
    account_id: uuid.UUID,
    confirm_duplicate_loan: bool = Query(
        False,
        description="For loan accounts: confirm reopening even when another active loan has the exact same contract terms.",
    ),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        account = await account_service.reopen_account(
            session,
            account_id,
            ctx.workspace.id,
            confirm_duplicate_loan=confirm_duplicate_loan,
        )
    except account_service.DuplicateLoanTermsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "duplicate_loan_terms",
                "message": str(exc),
                "existing_account_id": str(exc.existing_loan_id),
                "existing_account_name": exc.existing_loan_name,
                "name": exc.existing_loan_name,
            },
        ) from exc
    except account_service.AccountConnectionBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "connection_busy", "message": str(exc)},
        ) from exc
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return account
