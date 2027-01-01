"""Pluggy's webhook: check that Pluggy sent it, then hand the work to Celery.

Mounted only when PLUGGY_WEBHOOK_SECRET is set (ADR 0004). A notification is a
hint, never the truth: an `item/updated` queues the same sync the schedule
runs, and the other item events queue a task that reads the item back from
Pluggy before changing anything. Nothing here syncs inside the request, since
Pluggy counts an answer slower than 10 seconds as a failure.

Docs: https://docs.pluggy.ai/en/docs/developer-tools/webhook-security
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, cast

from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_core
from app.core import row_security
from app.core.config import Settings
from app.models.bank_connection import BankConnection
from app.providers import get_provider
from app.services import notification_service
from app.services.connection_service import DISCONNECTED_STATUS
from app.services.provider_settings import resolve_connection_settings
from app.services.workspace_status_service import hold_active, is_suspended

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Pluggy-Signature"
#: How far the signature's time may be from ours: a captured request can't be
#: replayed after that, and `eventId` covers a replay inside it.
TOLERANCE_SECONDS = 300
#: How long an `eventId` is remembered once its work is queued. Pluggy's
#: retries end well before.
DEDUPE_TTL_SECONDS = 86400
#: How long an `eventId` is held while its work is being queued. Short, so an
#: event whose queueing failed, and whose key could not be removed either (the
#: broker and this key live in the same Redis), comes back with Pluggy's retry.
PENDING_TTL_SECONDS = 60
_PENDING = "pending"
_DONE = "done"
#: Where the connection keeps the `updatedAt` of the last item it followed,
#: and which item that time belongs to: a reconnect to another item starts over.
ITEM_SEEN_AT = "pluggy_item_seen_at"
ITEM_SEEN_ID = "pluggy_item_seen_id"

SYNC_TASK = "app.tasks.sync_tasks.sync_single_connection"
STATUS_TASK = "app.tasks.sync_tasks.refresh_pluggy_item_status"

#: Events whose item has new data: the connection is synced.
SYNC_EVENTS = frozenset({"item/updated", "item/created"})
#: Events that may change what the connection needs from its owner: the item is
#: read back and the connection's status follows it.
STATUS_EVENTS = frozenset(
    {"item/error", "item/waiting_user_input", "item/waiting_user_action", "item/deleted"}
)

_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def secrets(settings: Settings) -> list[bytes]:
    """The signing secrets accepted now: the current one, and the previous one
    while a rotation lasts."""
    values = (
        settings.pluggy_webhook_secret.get_secret_value(),
        settings.pluggy_webhook_secret_previous.get_secret_value(),
    )
    return [value.encode() for value in values if value]


def signature_is_valid(
    raw_body: bytes, header: str | None, keys: list[bytes], *, now: float | None = None
) -> bool:
    """Whether `header` is Pluggy's signature of this exact body.

    `v1` is the lowercase hex HMAC-SHA256 of `<t>.<raw body>`, keyed by the
    whole secret, `whsec_` included. The header is untrusted input, so anything
    but one plain timestamp and one 64-character digest is refused.
    """
    if not header or not keys:
        return False
    parts: dict[str, str] = {}
    for part in header.split(","):
        name, sep, value = part.partition("=")
        name = name.strip()
        if not sep or name in parts:
            return False
        parts[name] = value.strip()
    timestamp, received = parts.get("t"), parts.get("v1")
    if timestamp is None or received is None:
        return False
    if not _TIMESTAMP.fullmatch(timestamp) or not _DIGEST.fullmatch(received):
        return False
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > TOLERANCE_SECONDS:
        return False
    signed = timestamp.encode() + b"." + raw_body
    # Every key is tried, so the time taken doesn't tell which one matched.
    matched = False
    for key in keys:
        expected = hmac.new(key, signed, hashlib.sha256).hexdigest()
        matched |= hmac.compare_digest(expected, received)
    return matched


@dataclass(frozen=True)
class Notification:
    event: str
    event_id: str
    item_id: str | None
    client_id: str | None


def parse(raw_body: bytes) -> Notification | None:
    """The fields acted on, or None for a body that isn't a notification."""
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    event, event_id = payload.get("event"), payload.get("eventId")
    if not isinstance(event, str) or not isinstance(event_id, str) or not event_id:
        return None
    item_id = payload.get("itemId")
    client_id = payload.get("clientId")
    return Notification(
        event=event,
        event_id=event_id,
        item_id=item_id if isinstance(item_id, str) and item_id else None,
        client_id=client_id if isinstance(client_id, str) else None,
    )


def is_for_another_client(notification: Notification, settings: Settings) -> bool:
    """A notification naming an application that isn't this instance's.

    Pluggy doesn't put `clientId` on every event, so only one that names
    another application is refused.
    """
    return notification.client_id is not None and notification.client_id != settings.pluggy_client_id


def dedupe_key(event_id: str) -> str:
    return f"pluggy:webhook:{event_id}"


def signature_failure_is_temporary(settings: Settings) -> bool:
    """Whether a signature that doesn't verify should come back later.

    Pluggy never retries a 401, and right after its secret is regenerated it
    signs only with the new one, which this instance doesn't have yet. With
    PLUGGY_WEBHOOK_ROTATING on, the failure is a 503, which Pluggy retries.
    """
    return settings.pluggy_webhook_rotating


@dataclass(frozen=True)
class Work:
    """One Celery task to queue for the notification."""

    task: str
    args: list[str]


class Delivery(Enum):
    QUEUED = "queued"
    DUPLICATE = "duplicate"
    NOTHING_TO_DO = "nothing_to_do"


class TryAgainLater(Exception):
    """Ours and temporary: Pluggy should send the notification again."""


async def deliver(
    notification: Notification, work: list[Work], send: Callable[..., Any]
) -> Delivery:
    """Queue the notification's work once per `eventId`.

    The id is first held as pending for a minute, and kept for a day only once
    `send` has queued everything. A retry that finds it still pending is asked
    to come back later (the first attempt is in flight, or failed and couldn't
    clean up), so no event is answered as a duplicate before its work is queued.
    """
    key = dedupe_key(notification.event_id)
    try:
        redis = await redis_core.get_redis()
        first = await redis.set(key, _PENDING, nx=True, ex=PENDING_TTL_SECONDS)
        if not first:
            if await redis.get(key) == _PENDING:
                raise TryAgainLater(f"event {notification.event_id} is still being queued")
            return Delivery.DUPLICATE
    except RedisError as exc:
        raise TryAgainLater(f"could not record event {notification.event_id}") from exc

    try:
        for item in work:
            send(item.task, args=item.args)
    except Exception as exc:
        # The broker is down: forget the event so Pluggy's retry is not taken
        # for a duplicate. If Redis is down too, the pending key expires soon.
        try:
            await redis.delete(key)
        except RedisError:
            logger.exception("Pluggy webhook could not forget event %s", notification.event_id)
        raise TryAgainLater(f"could not queue event {notification.event_id}") from exc

    try:
        await redis.set(key, _DONE, ex=DEDUPE_TTL_SECONDS)
    except RedisError:
        # Queued already: at worst a retry after a minute queues the same
        # work again, and a second sync or re-read changes nothing.
        logger.exception("Pluggy webhook could not keep event %s", notification.event_id)
    return Delivery.QUEUED if work else Delivery.NOTHING_TO_DO


async def work_for(session: AsyncSession, notification: Notification) -> list[Work]:
    """The tasks this notification asks for: none for an event left alone, an
    unknown item, or a connection the user disconnected."""
    if notification.item_id is None:
        return []
    is_sync = notification.event in SYNC_EVENTS
    if not is_sync and notification.event not in STATUS_EVENTS:
        return []
    work: list[Work] = []
    for connection in await _connections(session, notification.item_id):
        if connection.status == DISCONNECTED_STATUS:
            continue
        if is_sync:
            work.append(Work(SYNC_TASK, [str(connection.id), str(connection.user_id)]))
        else:
            work.append(Work(STATUS_TASK, [str(connection.id), notification.event]))
    return work


async def _connections(session: AsyncSession, item_id: str) -> list[BankConnection]:
    found: list[BankConnection] = []
    for connection_id in await row_security.provider_connection_ids(session, "pluggy", item_id):
        workspace_id = await row_security.row_workspace(session, "bank_connections", connection_id)
        if workspace_id is None:
            connection = await session.get(BankConnection, connection_id)
        else:
            async with row_security.bound(session, workspace_id):
                connection = await session.get(BankConnection, connection_id)
        if connection is not None:
            found.append(connection)
    return found


#: What the connection's status becomes for the status Pluggy reports for its
#: item. Statuses left out (UPDATING, ...) change nothing.
ITEM_STATUS_TO_CONNECTION = {
    "LOGIN_ERROR": "expired",
    "WAITING_USER_INPUT": "expired",
    "WAITING_USER_ACTION": "expired",
    "OUTDATED": "error",
    "UPDATED": "active",
}


def connection_status_for(item: dict) -> str | None:
    status = item.get("status")
    return ITEM_STATUS_TO_CONNECTION.get(status.upper()) if isinstance(status, str) else None


def _aware(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def item_updated_at(item: dict) -> datetime | None:
    """When Pluggy last changed the item (its `updatedAt`, which moves with the
    status too), or None when the answer doesn't say."""
    return _aware(item.get("updatedAt"))


async def refresh_item_status(
    session: AsyncSession,
    connection_id: uuid.UUID,
    event: str,
    *,
    provider: Any = None,
) -> str | None:
    """Read the connection's item back from Pluggy and follow what it says.

    The notification only says something happened; the status written is the
    one Pluggy's API reports. An item Pluggy no longer has disconnects the
    connection only for `item/deleted`, like a disconnect from the accounts
    page that keeps the accounts. Returns the connection's status afterwards,
    or None when it was left alone.
    """
    connection = await session.get(BankConnection, connection_id)
    if connection is None or connection.provider != "pluggy" or connection.status == DISCONNECTED_STATUS:
        return None
    if await is_suspended(session, connection.workspace_id):
        return None
    item_id = connection.external_id
    if provider is None:
        # The registry types every provider as BankProvider; this one is Pluggy's.
        # The item lives under the client the connection was made with: the
        # workspace's (ADR 0058) or a member's own (ADR 0118).
        provider = cast(
            Any,
            get_provider("pluggy", settings=await resolve_connection_settings(session, connection)),
        )
    # No transaction stays open, and no row stays locked, while Pluggy answers.
    await session.rollback()
    item = await provider.get_item(item_id)

    connection = await session.get(
        BankConnection, connection_id, populate_existing=True, with_for_update=True
    )
    if connection is None or connection.status == DISCONNECTED_STATUS:
        await session.rollback()
        return None
    # A reconnect may have given the connection another item while Pluggy
    # answered: what was read is about the old one, and a 404 for it must not
    # clear the new item's credentials.
    if connection.external_id != item_id:
        logger.info("Connection %s moved to another Pluggy item; result for the old one dropped", connection_id)
        await session.rollback()
        return None
    # Nothing is written into a workspace suspended meanwhile (ADR 0052).
    if connection.workspace_id not in await hold_active(session, [connection.workspace_id]):
        await session.rollback()
        return None

    if item is None:
        if event != "item/deleted":
            logger.warning(
                "Pluggy has no item for connection %s after %s; left as it is", connection_id, event
            )
            await session.rollback()
            return None
        await notification_service.connection_changed(session, connection, removed=True)
        connection.status = DISCONNECTED_STATUS
        connection.credentials = None
        await session.commit()
        return DISCONNECTED_STATUS

    # Two tasks for the same item can read Pluggy in one order and get here in
    # the other: only an item newer than the last one followed is written.
    # The time kept is compared only with the same item's: after a reconnect
    # to another item, the old item's time says nothing about the new one.
    seen_at = item_updated_at(item)
    if seen_at is not None:
        kept = connection.settings or {}
        last_seen = _aware(kept.get(ITEM_SEEN_AT)) if kept.get(ITEM_SEEN_ID) == item_id else None
        if last_seen is not None and seen_at <= last_seen:
            logger.info("Pluggy item for connection %s is older than the last one followed", connection_id)
            await session.rollback()
            return None
        connection.settings = {**kept, ITEM_SEEN_AT: seen_at.isoformat(), ITEM_SEEN_ID: item_id}

    status = connection_status_for(item)
    current = connection.status
    if status is None or status == current:
        await session.commit()
        return current
    connection.status = status
    await notification_service.connection_changed(session, connection)
    await session.commit()
    return status

