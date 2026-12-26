import uuid
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace
from app.api.reports import plugin_view_response
from app.schemas.report import PluginReportResponse
from app.schemas.dashboard import (
    BalanceHistory,
    DashboardSummary,
    GettingStartedProgress,
    MonthlyTrend,
    ProjectedTransaction,
    SpendingByCategory,
)
from app.schemas.month_sheet import MonthSheet
from app.services import dashboard_service, getting_started_service, month_sheet_service

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=DashboardSummary)
async def get_summary(
    month: Optional[date] = Query(None),
    balance_date: Optional[date] = Query(None),
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    asset_group_ids: Optional[list[uuid.UUID]] = Query(None),
    accounting_mode: Optional[Literal["cash", "accrual"]] = Query(
        None, description="Overrides the instance's card accounting mode for this read"
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await dashboard_service.get_summary(
        session, ctx.workspace.id, ctx.user_id, month, balance_date, account_ids,
        asset_group_ids, accounting_mode,
    )


@router.get("/month-sheet", response_model=MonthSheet)
async def get_month_sheet(
    month: Optional[date] = Query(None),
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The month's income, fixed bills, card bills and other outflows, with
    what is settled and what is still waiting."""
    # The months around it are read too, and a date has a first and a last one.
    if month and not 1900 <= month.year <= 2200:
        raise HTTPException(status_code=422, detail="Month out of range")
    return await month_sheet_service.get_month_sheet(
        session, ctx.workspace.id, ctx.user_id, month, account_ids
    )


@router.get("/getting-started", response_model=GettingStartedProgress)
async def get_getting_started(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The first steps this workspace has taken, read from its own rows."""
    progress = await getting_started_service.get_progress(session, ctx.workspace.id)
    return GettingStartedProgress(**progress.__dict__)


@router.get("/spending-by-category", response_model=list[SpendingByCategory])
async def get_spending_by_category(
    month: Optional[date] = Query(None),
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await dashboard_service.get_spending_by_category(
        session, ctx.workspace.id, ctx.user_id, month, account_ids
    )


@router.get("/monthly-trend", response_model=list[MonthlyTrend])
async def get_monthly_trend(
    months: int = Query(6, ge=1, le=12),
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await dashboard_service.get_monthly_trend(
        session, ctx.workspace.id, ctx.user_id, months, account_ids
    )


@router.get("/balance-history", response_model=BalanceHistory)
async def get_balance_history(
    month: Optional[date] = Query(None),
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    comparison_months: Optional[list[date]] = Query(None),
    netting: bool = Query(
        True,
        description="Count rows linked by reimbursements for the user's share only, not the money that passed through. Ignored when `account_ids` is given: the response's `netted` says what was applied.",
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> BalanceHistory:
    try:
        return await dashboard_service.get_balance_history(
            session, ctx.workspace.id, ctx.user_id, month, account_ids, comparison_months,
            netting=netting,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/balance-history/months", response_model=list[str])
async def get_balance_history_months(
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await dashboard_service.get_balance_history_months(
        session, ctx.workspace.id, account_ids
    )


@router.get("/projected-transactions", response_model=list[ProjectedTransaction])
async def get_projected_transactions(
    month: Optional[date] = Query(None),
    account_id: Optional[uuid.UUID] = Query(None),
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    accounting_mode: Optional[Literal["cash", "accrual"]] = Query(
        None, description="Overrides the instance's card accounting mode for this read"
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await dashboard_service.get_projected_transactions(
            session,
            ctx.workspace.id,
            ctx.user_id,
            month,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            accounting_mode=accounting_mode,
        )
    except ValueError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/plugins/{owner}/{name}/{key}", response_model=PluginReportResponse)
async def get_plugin_widget(
    owner: str,
    name: str,
    key: str,
    start_date: date = Query(...),
    end_date: date = Query(...),
    account_ids: Optional[list[uuid.UUID]] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """A dashboard widget an installed plugin declares (ADR 0034).

    The same contract as a plugin's report, read over the month the
    dashboard shows and the accounts in view.
    """
    return await plugin_view_response(
        session, ctx, "widgets", f"{owner}/{name}", key, start_date, end_date, account_ids
    )
