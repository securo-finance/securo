import asyncio
import logging
import uuid
from datetime import datetime, timezone, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.app_clock import (
    get_timezone,
    get_workspace_timezone,
    use_resolved_timezone,
    use_timezone,
)
from app.worker import celery_app
from app.core.config import get_settings
from app.core.row_security import maker_for_row, workspace_makers
from app.models.bank_connection import BankConnection
from app.plugins.provider import PLUGIN_PROVIDER_PREFIX
from app.providers.base import ProviderNotConfiguredError
from app.services import connection_service, quota_service
from app.services.connection_service import SyncOutcome
from app.services.workspace_status_service import in_active_workspace, is_suspended

logger = logging.getLogger(__name__)

PROVIDER_REFRESH_THRESHOLD = timedelta(hours=20)
# With Pluggy's webhook on, Pluggy says when an item has new data, and the
# schedule asks it to update an item only this long after the last time: a
# safety net for an application or connector without auto-sync, whose items
# would otherwise never update again (issue #2210).
PLUGGY_WEBHOOK_REFRESH_THRESHOLD = timedelta(hours=24)

# Scheduled-sync backoff for connections whose last scheduled sync failed.
# A failed sync does not advance last_sync_at, so without this the hourly
# beat retries an erroring connection every hour, forever, spending the
# bank's unattended-access quota (commonly ~4 calls a day under PSD2) on
# calls that keep failing. The state lives in BankConnection.settings under
# SYNC_BACKOFF_KEY; any successful sync, manual or scheduled, clears it.
SYNC_BACKOFF_KEY = connection_service.SYNC_BACKOFF_KEY
RETRY_NOT_BEFORE_KEY = connection_service.RETRY_NOT_BEFORE_KEY
SYNC_BACKOFF_MAX = timedelta(hours=24)
# Enable Banking advises resuming no earlier than 6 hours after a 429.
SYNC_BACKOFF_RATE_LIMITED_MIN = connection_service.RATE_LIMITED_RETRY_DEFAULT


def _sync_backoff_delay(failures: int, rate_limited: bool, base: timedelta) -> timedelta:
    """Wait after `failures` consecutive failed scheduled syncs.

    Doubles from `base` per failure up to SYNC_BACKOFF_MAX, never less than
    `base` itself (a failing connection is not retried sooner than a healthy
    one), and never less than SYNC_BACKOFF_RATE_LIMITED_MIN after a 429.
    """
    # The exponent is capped so the multiplication cannot overflow timedelta;
    # 2**16 times any valid base is already far past the 24h ceiling.
    doubled = base * (2 ** min(max(failures - 1, 0), 16))
    delay = max(base, min(doubled, SYNC_BACKOFF_MAX))
    if rate_limited:
        delay = max(delay, SYNC_BACKOFF_RATE_LIMITED_MIN)
    return delay


def _sync_backoff_until(settings: dict | None, base: timedelta) -> datetime | None:
    """When the scheduler may next try this connection, or None if not backing off."""
    state = (settings or {}).get(SYNC_BACKOFF_KEY)
    if not isinstance(state, dict):
        return None
    failures = state.get("failures")
    last_attempt = state.get("last_attempt_at")
    if not isinstance(failures, int) or failures <= 0 or not isinstance(last_attempt, str):
        return None
    try:
        last_attempt_at = datetime.fromisoformat(last_attempt)
    except ValueError:
        return None
    if last_attempt_at.tzinfo is None:
        return None
    retry_at = last_attempt_at + _sync_backoff_delay(
        failures, bool(state.get("rate_limited")), base
    )
    # The provider's Retry-After, noted by sync_connection on a throttled run,
    # is a floor: never earlier than the bank asked for.
    not_before = _parse_aware(state.get(RETRY_NOT_BEFORE_KEY))
    if not_before is not None and not_before > retry_at:
        return not_before
    return retry_at


def _parse_aware(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


async def _record_sync_failure(
    session_maker,
    connection_id: uuid.UUID,
    *,
    rate_limited: bool,
    attempt_started_at: datetime,
    now: datetime,
) -> None:
    """Count one more consecutive failed scheduled sync for the connection.

    The row is locked like sync_connection locks it, so a manual sync running
    meanwhile commits first and its settings are the ones updated here. A sync
    that succeeded after this attempt started supersedes the failure, which is
    then not recorded.
    """
    async with session_maker() as session:
        conn = await session.get(
            BankConnection, connection_id, populate_existing=True, with_for_update=True
        )
        if conn is None:
            return
        last_sync_at = conn.last_sync_at
        if last_sync_at is not None:
            if last_sync_at.tzinfo is None:
                last_sync_at = last_sync_at.replace(tzinfo=timezone.utc)
            if last_sync_at >= attempt_started_at:
                await session.rollback()
                return
        current = dict(conn.settings or {})
        previous = current.get(SYNC_BACKOFF_KEY)
        failures = previous.get("failures") if isinstance(previous, dict) else 0
        if not isinstance(failures, int) or failures < 0:
            failures = 0
        state = {
            "failures": failures + 1,
            "last_attempt_at": now.isoformat(),
            "rate_limited": rate_limited,
        }
        not_before = previous.get(RETRY_NOT_BEFORE_KEY) if isinstance(previous, dict) else None
        if isinstance(not_before, str):
            state[RETRY_NOT_BEFORE_KEY] = not_before
        current[SYNC_BACKOFF_KEY] = state
        conn.settings = current
        await session.commit()


async def _record_sync_failure_safely(
    session_maker,
    connection_id: uuid.UUID,
    *,
    rate_limited: bool,
    attempt_started_at: datetime,
) -> None:
    # Bookkeeping must never stop the loop from reaching the next connection.
    try:
        await _record_sync_failure(
            session_maker,
            connection_id,
            rate_limited=rate_limited,
            attempt_started_at=attempt_started_at,
            now=datetime.now(timezone.utc),
        )
    except Exception:
        logger.exception("Could not record sync backoff for connection %s", connection_id)


def _should_trigger_provider_refresh(
    settings: dict | None, now: datetime, threshold: timedelta = PROVIDER_REFRESH_THRESHOLD
) -> bool:
    value = (settings or {}).get("last_provider_refresh_at")
    if not isinstance(value, str):
        return True
    try:
        last_refresh = datetime.fromisoformat(value)
    except ValueError:
        return True
    if last_refresh.tzinfo is None:
        return True
    return now - last_refresh >= threshold


def _make_session_maker():
    """Create a fresh engine+session for the Celery worker event loop."""
    engine = create_async_engine(get_settings().database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _sync_all() -> dict:
    """Find stale connections and sync each one."""
    engine, session_maker = _make_session_maker()
    try:
        total = {"synced": 0, "rate_limited": 0, "backing_off": 0}
        for maker in await workspace_makers(session_maker):
            done = await _sync_stale(maker)
            total = {key: total[key] + done[key] for key in total}
        return total
    finally:
        await engine.dispose()


async def _sync_stale(session_maker) -> dict:
    min_interval = timedelta(hours=get_settings().bank_sync_min_interval_hours)
    now = datetime.now(timezone.utc)
    cutoff = now - min_interval
    synced = 0
    rate_limited = 0

    async with session_maker() as session:
        operation_timezone = await get_timezone(session, fresh=True)
        result = await session.execute(
            select(
                BankConnection.id,
                BankConnection.user_id,
                BankConnection.last_sync_at,
                BankConnection.settings,
                BankConnection.provider,
            ).where(
                BankConnection.status.in_(["active", "error"]),
                # A plugin's connection follows its plugin's schedule.
                ~BankConnection.provider.startswith(PLUGIN_PROVIDER_PREFIX),
                in_active_workspace(BankConnection.workspace_id),
                (BankConnection.last_sync_at < cutoff)
                | (BankConnection.last_sync_at.is_(None)),
            )
        )
        stale = result.all()

    connections = []
    for row in stale:
        retry_at = _sync_backoff_until(row.settings, min_interval)
        if retry_at is not None and retry_at > now:
            logger.info(
                "Skipping connection %s: backing off after failed syncs until %s",
                row.id,
                retry_at.isoformat(),
            )
            continue
        connections.append(row)
    backing_off = len(stale) - len(connections)

    logger.info(
        "Sync check: found %d stale connections, %d backing off (cutoff=%s)",
        len(connections),
        backing_off,
        cutoff.isoformat(),
    )

    pluggy_pushes = get_settings().pluggy_webhook_enabled

    with use_resolved_timezone(operation_timezone):
        for conn_id, user_id, last_sync, settings, provider in connections:
            attempt_started_at = datetime.now(timezone.utc)
            threshold = (
                PLUGGY_WEBHOOK_REFRESH_THRESHOLD
                if pluggy_pushes and provider == "pluggy"
                else PROVIDER_REFRESH_THRESHOLD
            )
            refresh = _should_trigger_provider_refresh(settings, datetime.now(timezone.utc), threshold)
            try:
                logger.info("Syncing connection %s (last_sync=%s)", conn_id, last_sync)
                outcome = await _sync_one(
                    session_maker,
                    conn_id,
                    user_id,
                    trigger_provider_refresh=refresh,
                )
            except quota_service.SyncPausedError:
                # The account is above its connection number past the
                # operator's date (ADR 0055). Not a failure: no backoff.
                logger.info("Skipping connection %s: sync paused by the account's limit", conn_id)
                continue
            except (
                connection_service.ConnectionDisconnectedError,
                connection_service.ConnectionReconnectedError,
            ) as exc:
                logger.info("Skipping connection %s: %s", conn_id, exc)
                continue
            except ProviderNotConfiguredError as exc:
                # Actionable one-liner instead of a buried traceback: this
                # means THIS process is missing the provider's configuration.
                # Not the connection's fault, so it does not count as a failure.
                logger.error("Skipping connection %s: %s", conn_id, exc)
                continue
            except Exception:
                logger.exception("Background sync failed for connection %s", conn_id)
                await _record_sync_failure_safely(
                    session_maker,
                    conn_id,
                    rate_limited=False,
                    attempt_started_at=attempt_started_at,
                )
                continue
            if outcome in ("partial", "rate_limited"):
                # The provider throttled this run, fully or for some
                # accounts. Some accounts were never fetched, so it is not
                # counted as synced: it backs off as a rate-limited failure.
                rate_limited += 1
                logger.warning(
                    "Background sync for connection %s was rate-limited (outcome=%s)",
                    conn_id,
                    outcome,
                )
                await _record_sync_failure_safely(
                    session_maker,
                    conn_id,
                    rate_limited=True,
                    attempt_started_at=attempt_started_at,
                )
                continue
            if outcome is None:
                # Skipped: no workspace, or suspended since the selection.
                continue
            synced += 1

    return {
        "synced": synced,
        "rate_limited": rate_limited,
        "backing_off": backing_off,
    }


async def _sync_one(
    session_maker,
    connection_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    trigger_provider_refresh: bool = False,
) -> SyncOutcome | None:
    """Sync a single connection and return its outcome (None if skipped).

    Error status is set by sync_connection itself.
    """
    async with session_maker() as session:
        workspace_id = await session.scalar(
            select(BankConnection.workspace_id).where(BankConnection.id == connection_id)
        )
        if workspace_id is None:
            logger.warning("Connection %s has no workspace; skipping sync", connection_id)
            return None
        # Suspended while this run was working through the connections.
        if await is_suspended(session, workspace_id):
            logger.info("Connection %s: workspace suspended; skipping sync", connection_id)
            return None
        with use_resolved_timezone(await get_workspace_timezone(session, workspace_id)):
            try:
                _, _, outcome = await connection_service.sync_connection(
                    session,
                    connection_id,
                    workspace_id,
                    user_id,
                    trigger_provider_refresh=trigger_provider_refresh,
                )
            except connection_service.WorkspaceSuspendedError:
                # Suspended while this run waited for the connection lock.
                logger.info("Connection %s: workspace suspended; skipping sync", connection_id)
                return None
        return outcome


@celery_app.task(name="app.tasks.sync_tasks.sync_all_connections")
def sync_all_connections() -> dict:
    """Celery task: sync all stale bank connections."""
    if not get_settings().bank_sync_automatic_enabled:
        return {"status": "skipped"}
    result = asyncio.run(_sync_all())
    logger.info(
        "Background sync complete: %d connections synced, %d rate-limited, "
        "%d backing off",
        result["synced"],
        result["rate_limited"],
        result["backing_off"],
    )
    return result


@celery_app.task(name="app.tasks.sync_tasks.sync_single_connection")
def sync_single_connection(connection_id: str, user_id: str) -> dict:
    """Celery task: sync a single connection in response to a webhook."""
    if not get_settings().bank_sync_automatic_enabled:
        return {"status": "skipped"}
    try:
        asyncio.run(_sync_one_celery(connection_id, user_id))
        return {"status": "ok", "connection_id": connection_id}
    except Exception as e:
        logger.exception("Sync task failed for connection %s", connection_id)
        return {"status": "error", "connection_id": connection_id, "error": str(e)}


async def _sync_one_celery(connection_id: str, user_id: str) -> None:
    engine, session_maker = _make_session_maker()
    try:
        conn_uuid = uuid.UUID(connection_id)
        maker = await maker_for_row(session_maker, "bank_connections", conn_uuid)
        async with maker() as session:
            workspace_id = await session.scalar(
                select(BankConnection.workspace_id).where(BankConnection.id == conn_uuid)
            )
            if workspace_id is None:
                logger.warning("Connection %s has no workspace; skipping sync", connection_id)
                return
            if await is_suspended(session, workspace_id):
                logger.info("Connection %s: workspace suspended; skipping sync", connection_id)
                return
            async with use_timezone(session, workspace_id, fresh=True):
                try:
                    await connection_service.sync_connection(
                        session, conn_uuid, workspace_id, uuid.UUID(user_id)
                    )
                except connection_service.WorkspaceSuspendedError:
                    # Suspended while this run waited for the connection lock.
                    logger.info("Connection %s: workspace suspended; skipping sync", connection_id)
                except quota_service.SyncPausedError:
                    logger.info("Skipping connection %s: sync paused by the account's limit", connection_id)
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.sync_tasks.refresh_pluggy_item_status")
def refresh_pluggy_item_status(connection_id: str, event: str) -> dict:
    """Celery task: follow a Pluggy item's status after its webhook (issue #2210)."""
    if not get_settings().bank_sync_automatic_enabled:
        return {"status": "skipped"}
    try:
        status = asyncio.run(_refresh_pluggy_item_status(connection_id, event))
        return {"status": "ok", "connection_id": connection_id, "connection_status": status}
    except Exception as e:
        logger.exception("Pluggy item status refresh failed for connection %s", connection_id)
        return {"status": "error", "connection_id": connection_id, "error": str(e)}


async def _refresh_pluggy_item_status(connection_id: str, event: str) -> str | None:
    # Imported here: the webhook's service is only loaded where it is used.
    from app.services import pluggy_webhook_service

    engine, session_maker = _make_session_maker()
    try:
        conn_uuid = uuid.UUID(connection_id)
        maker = await maker_for_row(session_maker, "bank_connections", conn_uuid)
        async with maker() as session:
            return await pluggy_webhook_service.refresh_item_status(session, conn_uuid, event)
    finally:
        await engine.dispose()
