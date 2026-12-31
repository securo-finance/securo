import json
import logging
import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.module_gate import require_module
from app.services.module_service import ModuleId
from app.core.app_clock import app_today
from app.core.auth import current_active_user
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.money import MoneyOutOfRange
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.models.user import User
from app.providers.market_price import (
    MarketPriceRateLimitedError,
    get_market_price_provider,
)
from app.providers.benchmark import (
    BenchmarkProviderError,
    BenchmarkRateLimitedError,
    get_benchmark_provider,
)
from app.schemas.asset_import import (
    AssetImportPreview,
    AssetImportRequest,
    AssetImportResult,
)
from app.schemas.asset import (
    ArchivedAssetCountsRead,
    AssetArchiveBatchRequest,
    AssetArchiveBatchResponse,
    AssetBuyCreate,
    AssetCreate,
    AssetPriceRefreshResult,
    AssetPurchaseBackfillRequest,
    AssetPurchaseBackfillResponse,
    AssetRead,
    AssetReorder,
    AssetTickerLink,
    AssetTransactionCreate,
    AssetTransactionRead,
    AssetTransactionUpdate,
    AssetUpdate,
    AssetValueCreate,
    AssetValueRead,
    BenchmarkMatch,
    CustomBenchmarkCreate,
    CustomBenchmarkRead,
    CustomBenchmarkUpdate,
    HoldingTradeImportIssueRead,
    HoldingTradeImportRead,
    MarketSymbolMatch,
    MarketSymbolQuote,
    PerformanceMethod,
    PortfolioInvestedPoint,
    PortfolioPerformanceRead,
)
from app.services import (
    asset_import_service,
    asset_service,
    asset_transaction_service,
    connection_service,
    custom_benchmark_service,
    portfolio_invested_service,
    portfolio_performance_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/assets", tags=["assets"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


# ----------------------------------------------------------------------------
# Market price lookup (Yahoo Finance via yfinance)
# ----------------------------------------------------------------------------
#
# Lives under /api/assets/market/... rather than a top-level /market so the
# RBAC and auth middleware inherited by this router applies automatically —
# ticker lookups are gated behind an authenticated session just like other
# asset endpoints.


@router.get("/market/search", response_model=list[MarketSymbolMatch])
async def market_search(
    q: str = Query(..., min_length=1, max_length=64, description="Ticker or company name"),
    # Upper bound is generous so the Tesouro Direto dropdown can list every
    # open bond (~60 and growing); ticker autocomplete still requests ~15.
    limit: int = Query(15, ge=1, le=300),
    currency: Optional[str] = Query(
        None,
        min_length=3,
        max_length=3,
        description="Quote currency to prefer for cryptocurrency pairs",
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
) -> list[MarketSymbolMatch]:
    """Autocomplete ticker symbols for the Add-Asset form.

    Just proxies to the configured market-price provider and ranks what comes
    back (exact matches first, a coin's pair in the workspace's own currency
    first). Upstream errors turn into an empty list so the UI degrades
    gracefully (a user typing a query shouldn't ever see a 500).
    """
    provider = get_market_price_provider()
    try:
        matches = await provider.search(q, limit=limit)
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )
    except Exception:
        logger.exception("Market search failed for %r", q)
        return []
    preferred = currency or ctx.workspace.default_currency
    return asset_service.rank_symbol_matches(matches, q, preferred)


@router.get("/market/quote", response_model=MarketSymbolQuote)
async def market_quote(
    symbol: str = Query(..., min_length=1, max_length=32),
    _: User = Depends(current_active_user),
) -> MarketSymbolQuote:
    """Fetch a single live quote — used to preview value before saving an asset."""
    provider = get_market_price_provider()
    try:
        quote = await provider.get_quote(symbol)
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )
    if quote is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No quote found for {symbol}",
        )
    return quote


# ----------------------------------------------------------------------------
# Lazy benchmark comparison
# ----------------------------------------------------------------------------


def _require_benchmarks_enabled() -> None:
    if not get_settings().performance_benchmarks_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Benchmark comparison is disabled on this server.",
        )


@router.get("/benchmarks/search", response_model=list[BenchmarkMatch])
async def benchmark_search(
    q: str = Query(..., min_length=2, max_length=64),
    limit: int = Query(15, ge=1, le=30),
    _: User = Depends(current_active_user),
) -> list[BenchmarkMatch]:
    """Search index catalogs only when the Performance tab asks for it."""
    _require_benchmarks_enabled()
    try:
        return await get_benchmark_provider().search(q, limit=limit)
    except BenchmarkRateLimitedError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Benchmark providers are currently rate-limiting requests.",
        ) from exc
    except BenchmarkProviderError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Benchmark search is temporarily unavailable.",
        ) from exc


@router.get("/benchmarks/custom", response_model=list[CustomBenchmarkRead])
async def list_custom_benchmarks(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[CustomBenchmarkRead]:
    """List workspace custom blended benchmarks."""
    _require_benchmarks_enabled()
    items = await custom_benchmark_service.list_custom_benchmarks(session, ctx.workspace.id)
    return [CustomBenchmarkRead.model_validate(item) for item in items]


@router.post(
    "/benchmarks/custom",
    response_model=CustomBenchmarkRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_custom_benchmark(
    data: CustomBenchmarkCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> CustomBenchmarkRead:
    """Create a workspace custom blended benchmark."""
    _require_benchmarks_enabled()
    try:
        created = await custom_benchmark_service.create_custom_benchmark(
            session, ctx.workspace.id, data
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    return CustomBenchmarkRead.model_validate(created)


@router.patch("/benchmarks/custom/{benchmark_id}", response_model=CustomBenchmarkRead)
async def update_custom_benchmark(
    benchmark_id: uuid.UUID,
    data: CustomBenchmarkUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> CustomBenchmarkRead:
    """Replace a workspace custom blended benchmark's name and components."""
    _require_benchmarks_enabled()
    updated = await custom_benchmark_service.update_custom_benchmark(
        session, ctx.workspace.id, benchmark_id, data
    )
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Custom benchmark not found",
        )
    return CustomBenchmarkRead.model_validate(updated)


@router.delete("/benchmarks/custom/{benchmark_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_custom_benchmark(
    benchmark_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    """Delete a workspace custom blended benchmark."""
    _require_benchmarks_enabled()
    deleted = await custom_benchmark_service.delete_custom_benchmark(
        session, ctx.workspace.id, benchmark_id
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Custom benchmark not found",
        )


async def _trade_import_read(session: AsyncSession, workspace_id: uuid.UUID) -> HoldingTradeImportRead:
    available, enabled, issues = await connection_service.holding_trade_import_status(
        session, workspace_id
    )
    return HoldingTradeImportRead(
        available=available,
        enabled=enabled,
        issues=[HoldingTradeImportIssueRead(**vars(issue)) for issue in issues],
    )


@router.get("/performance/trade-import", response_model=HoldingTradeImportRead)
async def holding_trade_import(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> HoldingTradeImportRead:
    return await _trade_import_read(session, ctx.workspace.id)


@router.post("/performance/trade-import", response_model=HoldingTradeImportRead)
async def enable_holding_trade_import(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> HoldingTradeImportRead:
    """Import the trades behind connected holdings on every later sync.

    Owner only: each import costs provider requests on the owner's
    connections.
    """
    ctx.require_owner()
    await connection_service.enable_holding_trades(session, ctx.workspace.id)
    return await _trade_import_read(session, ctx.workspace.id)


@router.get("/performance", response_model=PortfolioPerformanceRead)
async def portfolio_performance(
    provider: list[str] | None = Query(None),
    benchmark: list[str] | None = Query(None),
    period: str = Query("1y", pattern="^(3m|6m|ytd|1y|3y|5y|max)$"),
    method: PerformanceMethod = Query("twr"),
    include_holdings: bool = Query(False),
    asset_group_ids: list[uuid.UUID] | None = Query(None),
    selected_asset_group_ids: list[uuid.UUID] | None = Query(None),
    asset_ids: list[uuid.UUID] | None = Query(None),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> PortfolioPerformanceRead:
    # An omitted end date resolves to the workspace's today, so the start
    # is checked against the end that will actually be used.
    effective_end = end_date or app_today()
    if start_date is not None and start_date > effective_end:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_date must not be after end_date",
        )
    # A fixed-length period's start is computed by subtracting months from
    # the end date; below the first representable date that subtraction
    # has no answer, so reject the combination instead of letting it raise.
    if period != "max" and start_date is None:
        try:
            portfolio_performance_service.period_start(period, effective_end)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="end_date is before the earliest supported start date",
            ) from None
    providers = [item.strip().casefold() for item in (provider or [])]
    symbols = [item.strip() for item in (benchmark or [])]
    if len(providers) != len(symbols):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="provider and benchmark must contain the same number of values",
        )
    if any(item not in {"yahoo", "b3", "custom"} for item in providers):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Unknown benchmark provider",
        )
    if any(not symbol or len(symbol) > 64 for symbol in symbols):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid benchmark symbol",
        )
    # Providers read symbols case-insensitively (history upper-cases them),
    # so `spy` and `SPY` are one comparison. The first spelling is kept: the
    # client keys each series by the provider and symbol it sent.
    unique: dict[tuple[str, str], tuple[str, str]] = {}
    for provider_name, symbol in zip(providers, symbols, strict=True):
        if provider_name == "custom":
            try:
                dedup_symbol = str(uuid.UUID(symbol))
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Invalid benchmark symbol",
                ) from exc
        else:
            dedup_symbol = symbol.upper()
        unique.setdefault((provider_name, dedup_symbol), (provider_name, symbol))
    comparisons = list(unique.values())
    if len(comparisons) > 5:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A maximum of five benchmarks can be compared",
        )
    if not get_settings().performance_benchmarks_enabled:
        # The portfolio's own return needs no external data; a stale client
        # still asking for indices just gets it without them.
        comparisons = []
    return await portfolio_performance_service.get_portfolio_performance_multi(
        session,
        ctx.workspace.id,
        ctx.user_id,
        ctx.workspace.default_currency,
        comparisons,
        period,
        asset_group_ids,
        selected_asset_group_ids=selected_asset_group_ids,
        asset_ids=asset_ids,
        start_date=start_date,
        end_date=end_date,
        method=method,
        include_holdings=include_holdings,
    )


@router.post("/{asset_id}/refresh-price", response_model=AssetRead)
async def refresh_asset_price(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> AssetRead:
    """Trigger an immediate price refresh for a single market-priced asset.

    Mirrors what the scheduled daily task does for one asset — re-quotes
    the ticker, updates ``last_price`` + ``last_price_at``, and upserts
    the ``AssetValue`` of the quote's trading day. Returns the refreshed asset with the same
    shape as the list endpoint (including ``current_value_primary``).
    """
    from app.models.asset import Asset as AssetModel
    from sqlalchemy import select as sa_select

    result = await session.execute(
        sa_select(AssetModel).where(
            AssetModel.id == asset_id, AssetModel.workspace_id == ctx.workspace.id
        )
    )
    asset = result.scalar_one_or_none()
    if asset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    if asset.valuation_method != "market_price":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only externally priced assets can be refreshed via this endpoint",
        )
    if asset_service.withdrawal_unconfirmed(asset):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This holding keeps its last known value until its withdrawal is confirmed",
        )

    try:
        ok = await asset_service.refresh_market_price_asset(session, asset)
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not refresh price for this asset",
        )
    await session.commit()

    refreshed = await asset_service.get_asset(session, asset_id, ctx.workspace.id)
    if refreshed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")

    # Stamp the primary-currency fields so the refresh response has the same
    # shape as the list endpoint — the React Query cache update needs them
    # to keep the row rendering consistent (BRL rollup, gain/loss). When no
    # FX rate can be resolved the fields stay NULL: the UI then shows the
    # native value flagged as unconverted instead of a fake 1:1 number
    # (issue #574).
    primary_currency = ctx.user.primary_currency
    if refreshed.currency != primary_currency:
        await asset_service.stamp_primary_values(session, refreshed, primary_currency)
    return refreshed


@router.post("/refresh-prices", response_model=AssetPriceRefreshResult)
async def refresh_all_asset_prices(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> AssetPriceRefreshResult:
    """Re-quote every market-priced asset of the current workspace (issue #778).

    Same work the daily task does, on demand and narrowed to one workspace —
    the scheduled sweep covers every tenant, so it must never be reused here
    as-is. ``skipped`` counts holdings the provider had no price for (delisted
    tickers, a failed per-symbol fallback); those keep their last known price.
    """
    summary = await asset_service.refresh_all_market_prices(
        session, workspace_id=ctx.workspace.id
    )
    if summary["rate_limited"]:
        # The service commits whatever it refreshed before the provider
        # refused, so the counters are real: the caller refetches and can say
        # how many prices already changed instead of losing that information.
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "message": "Market data provider is currently rate-limiting. Try again in a minute.",
                **AssetPriceRefreshResult(**summary).model_dump(),
            },
        )
    return AssetPriceRefreshResult(**summary)


@router.put("/order", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_assets(
    data: AssetReorder,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        reordered = await asset_service.reorder_assets(session, ctx.workspace.id, data.asset_ids)
    except asset_service.MixedWalletsError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Holdings must belong to one wallet",
        )
    if not reordered:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="One or more holdings not found")


@router.get("", response_model=list[AssetRead])
async def list_assets(
    include_archived: bool = False,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    assets = await asset_service.get_assets(session, ctx.workspace.id, include_archived=include_archived)
    primary_currency = ctx.user.primary_currency
    rates: dict = {}
    for asset in assets:
        # stamp_primary_values leaves current_value_primary NULL when no FX rate
        # can be resolved, instead of stamping a fake 1:1 value. The UI
        # shows the native amount flagged as unconverted and keeps it out
        # of primary-currency totals (issue #574).
        if asset.currency != primary_currency:
            await asset_service.stamp_primary_values(
                session, asset, primary_currency, rates
            )
    return assets


@router.get("/archived-count", response_model=ArchivedAssetCountsRead)
async def archived_asset_counts(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> ArchivedAssetCountsRead:
    return await asset_service.get_archived_asset_counts(session, ctx.workspace.id)


@router.get("/portfolio-trend")
async def portfolio_trend(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # The chart ends today, so its last point equals the holdings list and
    # the dashboard; entries dated ahead stay stored and show from their day.
    return await asset_service.get_portfolio_trend(
        session, ctx.workspace.id, ctx.user_id, until=app_today()
    )


@router.get("/portfolio-invested", response_model=list[PortfolioInvestedPoint])
async def portfolio_invested(
    asset_group_ids: list[uuid.UUID] | None = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await portfolio_invested_service.get_invested_capital(
        session, ctx.workspace.id, ctx.user_id, asset_group_ids
    )


# ----------------------------------------------------------------------------
# Transaction ledger (issue #235)
# ----------------------------------------------------------------------------
#
# These specific routes are declared before the `/{asset_id}` catch-all so a
# path like `/transactions` is never swallowed by the UUID param.


@router.get("/transactions", response_model=list[AssetTransactionRead])
async def list_workspace_transactions(
    ticker: str | None = Query(None, max_length=32),
    kind: str | None = Query(None, pattern="^(buy|sell|split)$"),
    limit: int = Query(500, ge=1, le=2000),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """All ledger entries (buys, sells and splits) in the workspace — powers the
    Transactions tab."""
    return await asset_transaction_service.list_workspace_transactions(
        session, ctx.workspace.id, ticker=ticker, kind=kind, limit=limit
    )


@router.get("/import/template")
async def asset_import_template(
    ctx: WorkspaceContext = Depends(current_workspace),
):
    """A starter CSV, so the first upload is a fill-in rather than a guess."""
    return Response(
        content=asset_import_service.csv_template(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="securo-asset-orders.csv"'},
    )


@router.post("/import/preview", response_model=AssetImportPreview)
async def preview_asset_import(
    file: UploadFile = File(...),
    column_mapping: str | None = Form(None),
    date_format: str | None = Form(None),
    group_id: uuid.UUID | None = Form(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Read the file and say what importing it would do. Writes nothing.

    Read-gated on purpose, like the transaction preview: a viewer may look at
    a file without being able to commit it.
    """
    content = await file.read()
    mapping = None
    if column_mapping:
        try:
            mapping = json.loads(column_mapping)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="column_mapping must be valid JSON")

    try:
        orders, errors, columns = asset_import_service.parse_orders_csv(
            content, column_mapping=mapping, date_format=date_format
        )
    except ValueError as exc:
        # Soft failure: hand back the headers so the UI can offer the mapping
        # dropdowns instead of a dead end.
        return AssetImportPreview(
            orders=[],
            errors=[],
            csv_columns=asset_import_service.detect_columns(content),
            parse_error=str(exc),
        )

    try:
        summary = await asset_import_service.import_orders(
            session, ctx.workspace.id, ctx.user_id, orders, group_id=group_id, dry_run=True
        )
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )

    # The dry run leaves out the rows it rejects (an unknown ticker, a sell
    # with nothing to sell) and the ones already in the ledger, and hands back
    # what each kept row is worth in its own currency, so the table, the count
    # and the button all describe the same import.
    return AssetImportPreview(
        orders=summary["orders"],
        errors=errors + summary["errors"],
        warnings=summary["warnings"],
        csv_columns=columns,
        holdings_created=summary["holdings_created"],
        holdings_matched=summary["holdings_matched"],
        skipped=summary["skipped"],
    )


@router.post("/import", response_model=AssetImportResult)
async def import_asset_orders(
    data: AssetImportRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Apply the previewed orders to the workspace's holdings."""
    try:
        summary = await asset_import_service.import_orders(
            session, ctx.workspace.id, ctx.user_id, data.orders,
            group_id=data.group_id, filename=data.filename,
        )
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )
    return AssetImportResult(**summary)


@router.post("/buy", response_model=AssetRead, status_code=status.HTTP_201_CREATED)
async def buy_into_holding(
    data: AssetBuyCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Record a buy, consolidating onto the existing ticker holding (in the
    chosen wallet) or creating a new market-priced one."""
    try:
        return await asset_transaction_service.buy_into_holding(
            session, ctx.workspace.id, ctx.user_id, data
        )
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )


@router.post("/{asset_id}/link-ticker", response_model=AssetRead)
async def link_asset_ticker(
    asset_id: uuid.UUID,
    data: AssetTickerLink,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> AssetRead:
    """Link a market ticker to a holding synced from a bank connection.

    The fallback for when the sync could not identify the symbol on its own
    (or picked one the user wants to change): the connection keeps owning
    the position, the ticker supplies the price, logo and daily refresh.
    Later syncs keep the linked ticker.
    """
    from app.models.asset import Asset as AssetModel
    from sqlalchemy import select as sa_select

    result = await session.execute(
        sa_select(AssetModel).where(
            AssetModel.id == asset_id, AssetModel.workspace_id == ctx.workspace.id
        )
    )
    asset = result.scalar_one_or_none()
    if asset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    if asset.connection_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only holdings synced from a bank connection can be linked to a ticker",
        )

    try:
        await asset_service.link_market_ticker(session, asset, data.ticker)
    except asset_service.TickerLinkError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        )
    except MarketPriceRateLimitedError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Market data provider is currently rate-limiting. Try again in a minute.",
        )
    await session.commit()

    linked = await asset_service.get_asset(session, asset_id, ctx.workspace.id)
    if linked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    primary_currency = ctx.user.primary_currency
    if linked.currency != primary_currency:
        await asset_service.stamp_primary_values(session, linked, primary_currency)
    return linked


@router.delete("/{asset_id}/link-ticker", response_model=AssetRead)
async def unlink_asset_ticker(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> AssetRead:
    """Return a synced holding priced by a linked ticker to its provider's value.

    The way back from a link, made by hand or by the sync: the holding is
    valued by what the bank reports again, out of the daily price refresh,
    and later syncs do not link it again. Idempotent.
    """
    from app.models.asset import Asset as AssetModel
    from sqlalchemy import select as sa_select

    result = await session.execute(
        sa_select(AssetModel).where(
            AssetModel.id == asset_id, AssetModel.workspace_id == ctx.workspace.id
        )
    )
    asset = result.scalar_one_or_none()
    if asset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    if asset.connection_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only holdings synced from a bank connection can be unlinked from a ticker",
        )

    await asset_service.unlink_market_ticker(session, asset)
    await session.commit()

    unlinked = await asset_service.get_asset(session, asset_id, ctx.workspace.id)
    if unlinked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    primary_currency = ctx.user.primary_currency
    if unlinked.currency != primary_currency:
        await asset_service.stamp_primary_values(session, unlinked, primary_currency)
    return unlinked


@router.get("/{asset_id}/transactions", response_model=list[AssetTransactionRead])
async def list_asset_transactions(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    txs = await asset_transaction_service.list_asset_transactions(
        session, asset_id, ctx.workspace.id
    )
    if txs is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return txs


@router.post(
    "/{asset_id}/transactions", response_model=AssetRead, status_code=status.HTTP_201_CREATED
)
async def add_asset_transaction(
    asset_id: uuid.UUID,
    data: AssetTransactionCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    asset = await asset_transaction_service.add_transaction(
        session, asset_id, ctx.workspace.id, data
    )
    if asset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return asset


@router.patch("/transactions/{tx_id}", response_model=AssetRead)
async def update_asset_transaction(
    tx_id: uuid.UUID,
    data: AssetTransactionUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    asset = await asset_transaction_service.update_transaction(
        session, tx_id, ctx.workspace.id, data
    )
    if asset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return asset


@router.delete("/transactions/{tx_id}", response_model=AssetRead)
async def delete_asset_transaction(
    tx_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    asset = await asset_transaction_service.delete_transaction(
        session, tx_id, ctx.workspace.id
    )
    if asset is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return asset


@router.post("/archive", response_model=AssetArchiveBatchResponse)
async def archive_assets_batch(
    data: AssetArchiveBatchRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        updated_count, missing_ids = await asset_service.set_assets_archived(
            session,
            ctx.workspace.id,
            data.asset_ids,
            is_archived=data.is_archived,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        )
    return AssetArchiveBatchResponse(
        updated_count=updated_count,
        missing_ids=missing_ids,
    )


@router.get("/{asset_id}", response_model=AssetRead)
async def get_asset(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    asset = await asset_service.get_asset(session, asset_id, ctx.workspace.id)
    if not asset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return asset


@router.post("", response_model=AssetRead, status_code=status.HTTP_201_CREATED)
async def create_asset(
    data: AssetCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await asset_service.create_asset(session, ctx.workspace.id, ctx.user_id, data)
    except MoneyOutOfRange as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.patch("/{asset_id}", response_model=AssetRead)
async def update_asset(
    asset_id: uuid.UUID,
    data: AssetUpdate,
    regenerate_growth: bool = Query(False),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        asset = await asset_service.update_asset(
            session, asset_id, ctx.workspace.id, ctx.user_id, data, regenerate_growth=regenerate_growth
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        )
    if not asset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return asset


@router.post("/{asset_id}/backfill", response_model=AssetPurchaseBackfillResponse)
async def backfill_asset_purchase_history(
    asset_id: uuid.UUID,
    data: AssetPurchaseBackfillRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if (
        data.purchase_date is None
        and data.purchase_price is None
        and not data.values
        and data.lots is None
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="provide at least one of purchase_date, purchase_price, values, or lots",
        )
    try:
        res = await asset_service.backfill_asset_purchase_history(
            session,
            asset_id,
            ctx.workspace.id,
            ctx.user_id,
            purchase_date=data.purchase_date,
            purchase_price=data.purchase_price,
            values=[(v.date, v.amount) for v in data.values],
            force=data.force,
            lots=None if data.lots is None else [(lot.date, lot.amount) for lot in data.lots],
            overwrite_purchase_fields=data.overwrite_purchase_fields,
            replace_valuations=data.replace_valuations,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    updated_asset, values_created = res
    return AssetPurchaseBackfillResponse(
        asset=updated_asset,
        values_created=values_created,
    )


@router.delete("/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_asset(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    deleted = await asset_service.delete_asset(session, asset_id, ctx.workspace.id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")


@router.get("/{asset_id}/values", response_model=list[AssetValueRead])
async def list_asset_values(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    values = await asset_service.get_asset_values(session, asset_id, ctx.workspace.id)
    if values is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return values


@router.get("/{asset_id}/value-trend")
async def get_asset_value_trend(
    asset_id: uuid.UUID,
    months: int = Query(12, ge=1, le=120),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    trend = await asset_service.get_asset_value_trend(session, asset_id, ctx.workspace.id, months=months)
    if trend is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return trend


@router.post("/{asset_id}/values", response_model=AssetValueRead, status_code=status.HTTP_201_CREATED)
async def add_asset_value(
    asset_id: uuid.UUID,
    data: AssetValueCreate,
    replace_day: bool = Query(False),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    write = (
        asset_service.replace_asset_value_for_day
        if replace_day
        else asset_service.add_asset_value
    )
    try:
        value = await write(session, asset_id, ctx.workspace.id, data)
    except ValueError as e:  # includes MoneyOutOfRange
        raise HTTPException(status_code=422, detail=str(e))
    if value is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
    return value


@router.delete("/values/{value_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_asset_value(
    value_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    deleted = await asset_service.delete_asset_value(session, value_id, ctx.workspace.id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Value not found")
