import uuid
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.module_gate import require_module
from app.services.module_service import ModuleId
from app.core.app_clock import app_today
from app.core.config import get_settings
from app.core.currency import UnsupportedCurrency
from app.core.database import get_async_session
from app.core.money import MoneyOutOfRange
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.schemas.recurring_price_change import (
    RecurringPriceChangeHistoryRead,
    RecurringPriceChangeRead,
)
from app.schemas.recurring_transaction import (
    HolidayCalendarCountry,
    RecurringMonthSummary,
    RecurringTransactionCreate,
    RecurringTransactionRead,
    RecurringTransactionUpdate,
)
from app.services import recurring_price_change_service, recurring_transaction_service
from app.services.business_days import supported_holiday_calendars

router = APIRouter(
    prefix="/api/recurring-transactions", tags=["recurring-transactions"],
    dependencies=[Depends(require_module(ModuleId.RECURRING))],
)


@router.get("", response_model=list[RecurringTransactionRead])
async def list_recurring_transactions(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await recurring_transaction_service.get_recurring_transactions(session, ctx.workspace.id)


@router.get("/holiday-calendars", response_model=list[HolidayCalendarCountry])
async def list_holiday_calendars(
    ctx: WorkspaceContext = Depends(current_workspace),
):
    return [
        HolidayCalendarCountry(
            country=country,
            subdivisions=[{"code": code, "name": name} for code, name in subdivisions.items()],
        )
        for country, subdivisions in supported_holiday_calendars().items()
    ]


# Read-only price-change projections. Both routes are registered before
# the "/{recurring_id}" CRUD paths, and the static "/price-changes/recent"
# comes first so its literal path can never be parsed as a UUID.
@router.get("/price-changes/recent", response_model=list[RecurringPriceChangeRead])
async def recent_price_changes(
    limit: int = Query(20, ge=1, le=50, description="Max events, newest first (1-50)"),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Latest qualifying price change per series in the workspace, newest first."""
    return await recurring_price_change_service.get_recent_price_changes(
        session, ctx.workspace.id, limit
    )


@router.get("/summary", response_model=RecurringMonthSummary)
async def recurring_month_summary(
    month: Optional[date] = Query(None, description="Any day of the month; defaults to this month"),
    source: Optional[Literal["detected"]] = Query(
        None, description="Only the definitions Securo detected (ADR 0077)"
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Income, expenses and net the active definitions expect in one month."""
    month = month or app_today()
    # The summary reads up to a few years around the month (two matching
    # reaches of at most a year on each side, and the schedule scan), so the
    # first and last years of the calendar have nothing to read into.
    if not date.min.year + 10 <= month.year <= date.max.year - 10:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Month is out of the supported range",
        )
    return await recurring_transaction_service.get_month_summary(
        session,
        ctx.workspace.id,
        month,
        ctx.user.primary_currency or get_settings().default_currency,
        source=source,
    )


@router.get("/{recurring_id}/price-changes", response_model=RecurringPriceChangeHistoryRead)
async def recurring_price_change_history(
    recurring_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Full price-change history for one series; 404 when unknown or out of scope."""
    history = await recurring_price_change_service.get_price_history(
        session, recurring_id, ctx.workspace.id
    )
    if history is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring transaction not found")
    return history


@router.post("", response_model=RecurringTransactionRead, status_code=status.HTTP_201_CREATED)
async def create_recurring_transaction(
    data: RecurringTransactionCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await recurring_transaction_service.create_recurring_transaction(
            session, ctx.workspace.id, ctx.user_id, data
        )
    except recurring_transaction_service.RecurringConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except (
        MoneyOutOfRange, UnsupportedCurrency, recurring_transaction_service.RecurringDateRangeError
    ) as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.patch("/{recurring_id}", response_model=RecurringTransactionRead)
async def update_recurring_transaction(
    recurring_id: uuid.UUID,
    data: RecurringTransactionUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        recurring = await recurring_transaction_service.update_recurring_transaction(
            session, recurring_id, ctx.workspace.id, data
        )
    except recurring_transaction_service.RecurringConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except (
        MoneyOutOfRange, UnsupportedCurrency, recurring_transaction_service.RecurringDateRangeError
    ) as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not recurring:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring transaction not found")
    return recurring


@router.delete("/{recurring_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recurring_transaction(
    recurring_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    deleted = await recurring_transaction_service.delete_recurring_transaction(
        session, recurring_id, ctx.workspace.id
    )
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring transaction not found")


@router.post("/generate")
async def generate_recurring_transactions(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # The button is an explicit request, so it also covers schedules whose
    # auto-generate toggle is off; the hourly task skips those. It is scoped
    # to the workspace this request was authorized to write to.
    count = await recurring_transaction_service.generate_pending(
        session, ctx.user_id, include_manual=True, workspace_id=ctx.workspace.id
    )
    return {"generated": count}


@router.post("/detect")
async def detect_recurring_transactions(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Look for new recurring patterns in this workspace's accounts, now.

    The manual twin of the run a sync or import queues: a person pressing
    the button asked for it today, so it runs at once instead of waiting
    out the debounce a sync takes, and it also reads the accounts a
    debounced sync left pending. Scoped to the workspace this request was
    authorized to write to; credit-card accounts are left out, as every
    detection run leaves them out.
    """
    from sqlalchemy import select

    from app.core.app_clock import use_timezone
    from app.models.account import Account
    from app.services import recurring_detection_service

    account_ids = list(
        await session.scalars(
            select(Account.id).where(
                Account.workspace_id == ctx.workspace.id,
                Account.type != "credit_card",
            )
        )
    )
    async with use_timezone(session, ctx.workspace.id, fresh=True):
        run = await recurring_detection_service.detect_and_create_recurring(
            session, ctx.workspace.id, account_ids, "manual"
        )
    return {"ran": run.ran, "skipped": run.skipped, "created": len(run.created_ids)}
