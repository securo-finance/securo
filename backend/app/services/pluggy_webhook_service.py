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
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import row_security
from app.core.config import Settings
from app.models.bank_connection import BankConnection
from app.providers import get_provider
from app.services import notification_service
from app.services.connection_service import DISCONNECTED_STATUS
from app.services.provider_settings import resolve_settings
from app.services.workspace_status_service import hold_active, is_suspended

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Pluggy-Signature"
#: How far the signature's time may be from ours: a captured request can't be
#: replayed after that, and `eventId` covers a replay inside it.
TOLERANCE_SECONDS = 300
#: How long an `eventId` is remembered. Pluggy's retries end well before.
DEDUPE_TTL_SECONDS = 86400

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


@dataclass(frozen=True)
class Work:
    """One Celery task to queue for the notification."""

    task: str
    args: list[str]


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
        provider = cast(Any, get_provider("pluggy", settings=await resolve_settings(session)))
    # No transaction stays open, and no row stays locked, while Pluggy answers.
    await session.rollback()
    item = await provider.get_item(item_id)

    connection = await session.get(
        BankConnection, connection_id, populate_existing=True, with_for_update=True
    )
    if connection is None or connection.status == DISCONNECTED_STATUS:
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

    status = connection_status_for(item)
    current = connection.status
    if status is None or status == current:
        await session.rollback()
        return current
    connection.status = status
    await notification_service.connection_changed(session, connection)
    await session.commit()
    return status

