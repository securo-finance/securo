import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.core.app_clock import use_timezone
from app.worker import celery_app
from app.core.config import get_settings
from app.core.money import MoneyOutOfRange
from app.core.row_security import in_session_workspace, workspace_makers

logger = logging.getLogger(__name__)


def _make_session_maker():
    """Create a fresh engine+session for the Celery worker event loop."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _sync_fx_rates() -> int:
    """Fetch latest FX rates and store them."""
    from app.services.fx_rate_service import sync_rates

    engine, session_maker = _make_session_maker()
    try:
        async with session_maker() as session, use_timezone(session, fresh=True):
            count = await sync_rates(session)
        return count
    finally:
        await engine.dispose()


async def _restamp_recurring_fx() -> int:
    engine, session_maker = _make_session_maker()
    try:
        return sum([await _restamp_recurring_fx_in(maker) for maker in await workspace_makers(session_maker)])
    finally:
        await engine.dispose()


def _owner_currency():
    """SQL: `User.primary_currency`, read the same way from the preferences;
    the default currency for a row whose owner is gone."""
    from sqlalchemy import func

    from app.models.user import User

    return func.coalesce(
        User.preferences["currency_display"].as_string(), get_settings().default_currency
    )


async def _restamp_recurring_fx_in(session_maker) -> int:
    """Re-stamp active recurring transactions with latest FX rates.

    One query finds the rows in another currency than their owner's, with the
    owner, so the stamp below reads the user from the session instead of the
    database. Going over every user of the instance in every workspace made
    users x workspaces queries a run with row security on.
    """
    from sqlalchemy import select

    from app.models.recurring_transaction import RecurringTransaction
    from app.models.user import User
    from app.services.fx_rate_service import stamp_primary_amount

    async with session_maker() as session, use_timezone(session, fresh=True):
        result = await session.execute(
            select(RecurringTransaction, User)
            .join(User, User.id == RecurringTransaction.user_id)
            .where(
                RecurringTransaction.is_active == True,  # noqa: E712
                RecurringTransaction.currency != _owner_currency(),
            )
        )
        count = 0
        for rec, user in result.all():
            try:
                await stamp_primary_amount(
                    session, user.id, rec, date_field="start_date",
                )
            except MoneyOutOfRange:
                continue  # converts past the column: left as it was
            count += 1
        await session.commit()
    return count


async def _restamp_fallback_transactions() -> int:
    engine, session_maker = _make_session_maker()
    try:
        return sum([await _restamp_fallback_transactions_in(maker) for maker in await workspace_makers(session_maker)])
    finally:
        await engine.dispose()


def _candidates_to_heal(session: AsyncSession):
    """The rows this session still has to heal, with their owners.

    The workspace is named here as well as left to the policy, because the
    policy's second arm (``or shared with me``) is an OR and no index can serve
    an OR: a job that runs once per workspace and leaves the filter to the
    policy scans every transaction of the instance each time (#2114).
    """
    from sqlalchemy import or_, select

    from app.models.transaction import Transaction
    from app.models.user import User

    return (
        select(Transaction, User)
        .outerjoin(User, User.id == Transaction.user_id)
        .where(
            in_session_workspace(session, Transaction.workspace_id),
            or_(
                Transaction.amount_primary.is_(None),
                Transaction.fx_rate_used == 1,
            ),
            Transaction.currency != _owner_currency(),
        )
    )


async def _restamp_fallback_transactions_in(session_maker) -> int:
    """Heal cross-currency transactions that lack a real FX rate.

    Targets rows left NULL or stamped with the legacy 1:1 fallback (issue #353)
    and *upgrades* them once a real rate for their date is available. Uses only
    already-stored rates (``allow_fetch=False``) so a large heal never hammers
    the FX provider — the daily ``sync_fx_rates`` task keeps rates fresh.

    Conservative by construction: ``stamp_primary_amount`` only writes when a real
    rate resolves and leaves the fields untouched otherwise, so an existing row is
    never overwritten with NULL. A transaction that is currently visible in totals
    (even with a stale 1:1 value) is never pushed into a "not converted" limbo — it
    stays as-is until a real rate lets us fix it for good.

    A row in its owner's own currency (a genuine 1:1) is never touched, so the
    query leaves those out instead of loading them, and brings only the owners
    of the rows it returns, not every user of the instance.
    """
    from app.services.fx_rate_service import stamp_primary_amount

    async with session_maker() as session, use_timezone(session, fresh=True):
        result = await session.execute(_candidates_to_heal(session))
        count = 0
        for tx, _owner in result.all():
            before = (tx.amount_primary, tx.fx_rate_used)
            try:
                await stamp_primary_amount(session, tx.user_id, tx, allow_fetch=False)
            except MoneyOutOfRange:
                continue  # converts past the column: left as it was (#1795)
            if (tx.amount_primary, tx.fx_rate_used) != before:
                count += 1
        await session.commit()
    return count


@celery_app.task(name="app.tasks.fx_rate_tasks.sync_fx_rates")
def sync_fx_rates() -> dict:
    """Celery task: sync latest FX rates from provider. Skips if fx_sync_mode != scheduled."""
    settings = get_settings()
    if settings.fx_sync_mode != "scheduled":
        logger.debug("FX sync skipped (fx_sync_mode=%s)", settings.fx_sync_mode)
        return {"skipped": True, "reason": "fx_sync_mode is not scheduled"}
    count = asyncio.run(_sync_fx_rates())
    logger.info("FX rate sync complete: %d rates synced", count)
    return {"synced": count}


@celery_app.task(name="app.tasks.fx_rate_tasks.restamp_recurring_fx")
def restamp_recurring_fx() -> dict:
    """Celery task: re-stamp recurring transactions with latest FX rates. Skips if fx_sync_mode != scheduled."""
    settings = get_settings()
    if settings.fx_sync_mode != "scheduled":
        logger.debug("Recurring FX re-stamp skipped (fx_sync_mode=%s)", settings.fx_sync_mode)
        return {"skipped": True, "reason": "fx_sync_mode is not scheduled"}
    count = asyncio.run(_restamp_recurring_fx())
    logger.info("Recurring FX re-stamp complete: %d records updated", count)
    return {"restamped": count}


@celery_app.task(name="app.tasks.fx_rate_tasks.restamp_fallback_fx")
def restamp_fallback_fx() -> dict:
    """Celery task: heal cross-currency transactions stamped with the 1:1 fallback
    (or left NULL) once real rates are available. Skips if fx_sync_mode != scheduled."""
    settings = get_settings()
    if settings.fx_sync_mode != "scheduled":
        logger.debug("Fallback FX heal skipped (fx_sync_mode=%s)", settings.fx_sync_mode)
        return {"skipped": True, "reason": "fx_sync_mode is not scheduled"}
    count = asyncio.run(_restamp_fallback_transactions())
    logger.info("Fallback FX heal complete: %d transactions healed", count)
    return {"restamped": count}
