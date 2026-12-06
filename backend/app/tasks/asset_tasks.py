import asyncio
import logging
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.core.app_clock import (
    app_today,
    get_timezone,
    get_workspace_timezone,
    today_in,
    use_resolved_timezone,
    use_timezone,
)
from app.worker import celery_app
from app.core.config import get_settings
from app.core.money import MoneyOutOfRange, bounded_asset_value
from app.core.row_security import workspace_makers
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.services.asset_service import held_on, is_sold, refresh_all_market_prices
from app.services.asset_transaction_service import catch_up_due_trades
from app.services.workspace_status_service import hold_active, in_active_workspace

logger = logging.getLogger(__name__)


def _make_session_maker():
    """Create a fresh engine+session for the Celery worker event loop."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def _next_due_date(last_date: date, frequency: str) -> date:
    """Calculate the next due date based on frequency."""
    if frequency == "daily":
        return last_date + timedelta(days=1)
    elif frequency == "weekly":
        return last_date + timedelta(weeks=1)
    elif frequency == "monthly":
        month = last_date.month + 1
        year = last_date.year
        if month > 12:
            month = 1
            year += 1
        day = min(last_date.day, 28)  # safe for all months
        return date(year, month, day)
    elif frequency == "yearly":
        day = min(last_date.day, 28) if last_date.month == 2 else last_date.day
        return date(last_date.year + 1, last_date.month, day)
    return last_date + timedelta(days=1)


async def _apply_growth_rules() -> int:
    """Apply growth rules for all assets that have valuation_method='growth_rule'."""
    engine, session_maker = _make_session_maker()
    try:
        return sum([
            await _apply_growth_rules_in(maker) for maker in await workspace_makers(session_maker)
        ])
    finally:
        await engine.dispose()


async def _apply_growth_rules_in(session_maker) -> int:
    total = 0

    async with session_maker() as session:
        operation_timezone = await get_timezone(session, fresh=True)
        result = await session.execute(
            select(Asset).where(
                Asset.valuation_method == "growth_rule",
                Asset.growth_type.isnot(None),
                Asset.growth_rate.isnot(None),
                Asset.growth_frequency.isnot(None),
                Asset.is_archived == False,
                # A sale dated in the future keeps the asset held, and growing,
                # until that day in its workspace's calendar. Two days of slack
                # cover a workspace up to two calendar days behind the
                # application's clock (UTC+14 against UTC-11), as the price
                # sweep allows; the exact check is per workspace below.
                held_on(app_today() - timedelta(days=2)),
                in_active_workspace(Asset.workspace_id),
            )
        )
        assets = list(result.scalars().all())

    # Each workspace keeps its own calendar, so "today" is resolved per
    # workspace and remembered for the rest of this run.
    todays: dict[uuid.UUID, date] = {}
    with use_resolved_timezone(operation_timezone):
        for asset in assets:
            try:
                async with session_maker() as session:
                    # The selection above ran before this session opened: an
                    # administrator may have suspended the workspace since,
                    # and nothing is written into it (ADR 0052). Held active
                    # until this asset's commit, so a suspension waits for it.
                    if asset.workspace_id is not None and not await hold_active(
                        session, [asset.workspace_id]
                    ):
                        continue
                    if asset.workspace_id not in todays:
                        todays[asset.workspace_id] = today_in(
                            await get_workspace_timezone(session, asset.workspace_id)
                        )
                    today = todays[asset.workspace_id]
                    if is_sold(asset, today):
                        continue
                    # Get latest value
                    val_result = await session.execute(
                        select(AssetValue)
                        .where(AssetValue.asset_id == asset.id)
                        .order_by(AssetValue.date.desc(), AssetValue.id.desc())
                        .limit(1)
                    )
                    latest = val_result.scalar_one_or_none()
                    if not latest:
                        continue

                    # Check if growth should start
                    if asset.growth_start_date and today < asset.growth_start_date:
                        continue

                    # Generate all missed periods in a loop. A value recorded
                    # before the growth start accrues nothing until that date,
                    # matching the backfill in _generate_growth_values.
                    current_date = latest.date
                    if asset.growth_start_date and current_date < asset.growth_start_date:
                        current_date = asset.growth_start_date
                    current_amount = float(latest.amount)
                    created = 0

                    while True:
                        next_due = _next_due_date(current_date, asset.growth_frequency)
                        if next_due > today:
                            break
                        # Nothing accrues on or after the sale day.
                        if asset.sell_date is not None and next_due >= asset.sell_date:
                            break

                        if asset.growth_type == "percentage":
                            current_amount = current_amount * (1 + float(asset.growth_rate) / 100)
                        elif asset.growth_type == "absolute":
                            current_amount = current_amount + float(asset.growth_rate)
                        else:
                            break

                        try:
                            amount = bounded_asset_value(Decimal(str(round(current_amount, 6))))
                        except MoneyOutOfRange as exc:
                            # The rule outgrew the column: keep the values that
                            # fit and stop here instead of failing the write at
                            # flush and retrying the same growth every run
                            # (issue #642).
                            logger.warning(
                                "Growth rule for asset %s stops at %s: %s",
                                asset.id, next_due, exc,
                            )
                            break

                        new_value = AssetValue(
                            asset_id=asset.id,
                            amount=amount,
                            date=next_due,
                            source="rule",
                        )
                        session.add(new_value)
                        current_date = next_due
                        created += 1

                        # Safety limit to avoid infinite loops
                        if created >= 1000:
                            break

                    if created > 0:
                        await session.commit()
                        total += created
                        logger.info(
                            "Growth rule applied for asset %s: %d values created, latest=%.2f",
                            asset.id, created, current_amount,
                        )
            except Exception:
                logger.exception("Failed to apply growth rule for asset %s", asset.id)

    return total


@celery_app.task(name="app.tasks.asset_tasks.apply_asset_growth_rules")
def apply_asset_growth_rules() -> dict:
    """Celery task: apply growth rules for all assets."""
    total = asyncio.run(_apply_growth_rules())
    logger.info("Asset growth rules complete: %d values created", total)
    return {"created": total}


# How far back a trade that came due is still picked up, for a worker that was
# down when its day came.
_CATCH_UP_DAYS = 7


async def _catch_up_due_trades() -> int:
    """Bring cached positions up to date with trades whose day has come."""
    engine, session_maker = _make_session_maker()
    try:
        return sum([
            await _catch_up_due_trades_in(maker) for maker in await workspace_makers(session_maker)
        ])
    finally:
        await engine.dispose()


async def _catch_up_due_trades_in(session_maker) -> int:
    async with session_maker() as session:
        operation_timezone = await get_timezone(session, fresh=True)
        today = today_in(operation_timezone)
        # Two days of slack ahead cover a workspace whose calendar runs ahead
        # of the application's, as the other sweeps allow; each holding is
        # then replayed in its own workspace's calendar.
        dated_lately = select(AssetTransaction.asset_id).where(
            AssetTransaction.date >= today - timedelta(days=_CATCH_UP_DAYS),
            AssetTransaction.date <= today + timedelta(days=2),
        )
        rows = await session.execute(
            select(Asset.id, Asset.workspace_id)
            .where(
                Asset.valuation_method == "market_price",
                Asset.connection_id.is_(None),
                Asset.id.in_(dated_lately),
                in_active_workspace(Asset.workspace_id),
            )
            .order_by(Asset.id)
        )
        targets = rows.all()

    changed = 0
    with use_resolved_timezone(operation_timezone):
        for asset_id, workspace_id in targets:
            try:
                async with session_maker() as session:
                    # Suspended since the selection: nothing is written into
                    # it (ADR 0052).
                    if not await hold_active(session, [workspace_id]):
                        continue
                    timezone = await get_workspace_timezone(session, workspace_id)
                    with use_resolved_timezone(timezone):
                        if await catch_up_due_trades(session, asset_id, workspace_id):
                            await session.commit()
                            changed += 1
            except Exception:
                logger.exception("Failed to catch up due trades for asset %s", asset_id)
    return changed


@celery_app.task(name="app.tasks.asset_tasks.catch_up_due_asset_trades")
def catch_up_due_asset_trades() -> dict:
    """Celery task: count trades dated ahead in the position once their day comes."""
    changed = asyncio.run(_catch_up_due_trades())
    logger.info("Due asset trades caught up: %d holdings changed", changed)
    return {"changed": changed}


async def _refresh_market_prices() -> dict[str, int]:
    """Refresh live prices for every market-priced asset across all users.

    Uses a fresh async session per task run (same pattern as the growth-rule
    task above) to avoid sharing engines with the FastAPI request lifecycle.
    """
    engine, session_maker = _make_session_maker()
    try:
        total: dict[str, int] = {}
        for maker in await workspace_makers(session_maker):
            async with maker() as session, use_timezone(session, fresh=True):
                done = await refresh_all_market_prices(session)
            # A rate limit does not end the sweep: the workspaces after this
            # one still get every close already in the shared cache, and the
            # cooldown and the call throttle keep them from asking Yahoo for
            # the rest while it refuses.
            for key, count in done.items():
                total[key] = total.get(key, 0) + count
        return total
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.asset_tasks.refresh_market_prices")
def refresh_market_prices() -> dict:
    """Celery task: re-quote every market-priced asset via the configured provider.

    Scheduled frequently enough that the cached price stays fresh for users,
    but respectful of Yahoo's unofficial rate limits — the service halts
    itself on ``MarketPriceRateLimitedError`` so we don't hammer the API.
    """
    try:
        result = asyncio.run(_refresh_market_prices())
    except Exception:
        logger.exception("Market-price refresh failed")
        return {"error": True, "refreshed": 0, "skipped": 0, "rate_limited": 0}

    logger.info(
        "Market-price refresh complete: %d refreshed, %d skipped, %d rate-limited",
        result.get("refreshed", 0),
        result.get("skipped", 0),
        result.get("rate_limited", 0),
    )
    return result
