import asyncio
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.core.app_clock import use_timezone
from app.worker import celery_app
from app.core.config import get_settings
from app.core.row_security import workspace_makers
from app.services import asset_service
from app.services.asset_service import refresh_all_market_prices

logger = logging.getLogger(__name__)


def _make_session_maker():
    """Create a fresh engine+session for the Celery worker event loop."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _apply_growth_rules() -> int:
    """Apply growth rules for all assets that have valuation_method='growth_rule'."""
    engine, session_maker = _make_session_maker()
    try:
        return sum([
            await _apply_growth_rules_in(maker) for maker in await workspace_makers(session_maker)
        ])
    finally:
        await engine.dispose()


async def _apply_growth_rules_in(session_maker, workspace_id: uuid.UUID | None = None) -> int:
    """The sweep's per-maker half: the logic itself lives in the service
    (shared with the Assets page button); this only lends it the maker."""
    return await asset_service.apply_growth_rules(session_maker, workspace_id)


@celery_app.task(name="app.tasks.asset_tasks.apply_asset_growth_rules")
def apply_asset_growth_rules() -> dict:
    """Celery task: apply growth rules for all assets."""
    total = asyncio.run(_apply_growth_rules())
    logger.info("Asset growth rules complete: %d values created", total)
    return {"created": total}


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
