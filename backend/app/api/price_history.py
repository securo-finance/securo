"""Fill in a holding's values before it was added (ADR 0080, ADR 0094).

It calls the market source only when someone asks for a fill: the click
is the gate (ADR 0016). A fixed-income holding is filled from its rate,
whose index rates the Central Bank publishes, read under
``PERFORMANCE_BENCHMARKS_ENABLED``. Routers parse and check access; the
rules are in ``price_history_service`` and ``accrual_fill_service``.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.models.asset_value import ACCRUAL_SOURCE
from app.providers.market_price import MarketPriceRateLimitedError, get_market_price_provider
from app.schemas.price_history import (
    HoldingGapRead,
    PriceHistoryFillRead,
    PriceHistoryFillRequest,
    PriceHistoryGapsRead,
    PriceHistoryRemoveRead,
)
from app.services import accrual_fill_service, price_history_service
from app.services.accrual_model import AccrualModel
from app.services.module_service import ModuleId

router = APIRouter(
    prefix="/api/price-history",
    tags=["price-history"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


@router.get("/gaps", response_model=PriceHistoryGapsRead)
async def list_gaps(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> PriceHistoryGapsRead:
    """Holdings with days to fill in, and those that have filled-in values."""
    gaps = [
        *await price_history_service.list_gaps(session, ctx, get_market_price_provider()),
        *await accrual_fill_service.list_gaps(session, ctx),
    ]
    gaps.sort(key=lambda g: (g.start, g.name))
    filled = await price_history_service.filled_sources(session, ctx)
    return PriceHistoryGapsRead(
        gaps=[HoldingGapRead.model_validate(g, from_attributes=True) for g in gaps],
        filled_asset_ids=list(filled),
        accrual_asset_ids=[asset_id for asset_id, sources in filled.items() if ACCRUAL_SOURCE in sources],
    )


# A mismatch on a rate says where and by how much; other answers have no such fields.
@router.post("/assets/{asset_id}/fill", response_model=PriceHistoryFillRead, response_model_exclude_none=True)
async def fill(
    asset_id: uuid.UUID,
    body: PriceHistoryFillRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> PriceHistoryFillRead:
    """Fill the holding's gap from ``symbol``'s daily closes, or grown at ``model``."""
    if body.model is not None:
        model = AccrualModel(
            kind=body.model.kind,
            annual_rate=body.model.annual_rate,
            index=body.model.index,
            index_percent=body.model.index_percent,
        )
        accrued = await accrual_fill_service.fill_from_model(session, ctx, asset_id, model)
        if accrued is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
        return PriceHistoryFillRead(
            status=accrued.status,
            filled=accrued.filled,
            on=accrued.on,
            basis=accrued.basis,
            expected=float(accrued.expected) if accrued.expected is not None else None,
            reported=float(accrued.reported) if accrued.reported is not None else None,
        )
    try:
        result = await price_history_service.fill_from_symbol(
            session, ctx, asset_id, body.symbol or "", get_market_price_provider()
        )
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return PriceHistoryFillRead(status=result.status, filled=result.filled)


@router.delete("/assets/{asset_id}", response_model=PriceHistoryRemoveRead)
async def remove(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> PriceHistoryRemoveRead:
    """Delete the holding's filled-in values."""
    removed = await price_history_service.remove_filled(session, ctx, asset_id)
    if removed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return PriceHistoryRemoveRead(removed=removed)
