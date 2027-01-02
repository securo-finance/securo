"""Pluggy's webhook (issue #2210): mounted only with a signing secret, checked
over the raw body, and never syncing inside the request.

The test process sets PLUGGY_WEBHOOK_SECRET (see conftest), so the route is
mounted here; the app without it is imported in a subprocess.
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, update

from app.core.access_token_scopes import required_scope
from app.core.config import get_settings
from app.models.bank_connection import BankConnection
from app.services import pluggy_webhook_service as webhook
from app.services.connection_service import _reactivate_connection
from app.tasks import sync_tasks

URL = "/api/webhooks/pluggy"
SECRET = os.environ["PLUGGY_WEBHOOK_SECRET"]
PREVIOUS = "whsec_" + "1" * 64
CLIENT_ID = "pluggy-client-id"


def _sign(body: bytes, secret: str = SECRET, *, at: int | None = None) -> str:
    timestamp = str(int(time.time()) if at is None else at)
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _body(event: str = "item/updated", item_id: str = "item-1", **extra) -> bytes:
    payload = {"event": event, "eventId": str(uuid.uuid4()), "itemId": item_id, **extra}
    return json.dumps(payload).encode()


@pytest.fixture
def settings():
    current = get_settings()
    before = (current.pluggy_client_id, current.pluggy_webhook_secret_previous)
    current.pluggy_client_id = CLIENT_ID
    current.pluggy_webhook_secret_previous = SecretStr("")
    yield current
    current.pluggy_client_id, current.pluggy_webhook_secret_previous = before


@pytest.fixture
def send_task():
    with patch("app.api.webhooks.celery_app.send_task") as sent:
        yield sent


@pytest.fixture
async def pluggy_connection(session, test_user, test_workspace):
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-1",
        institution_name="Banco Pluggy",
        credentials={"item_id": "item-1"},
        status="active",
        last_sync_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.commit()
    await session.refresh(connection)
    return connection


async def _post(client, body: bytes, signature: str | None):
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers[webhook.SIGNATURE_HEADER] = signature
    return await client.post(URL, content=body, headers=headers)


# --- The switch --------------------------------------------------------------

_ROUTES_SCRIPT = """
import sys
from app.main import app
print("/api/webhooks/pluggy" in app.openapi()["paths"], "app.api.webhooks" in sys.modules)
"""


@pytest.mark.parametrize("secret,mounted", [("", False), (SECRET, True)])
def test_the_route_exists_only_with_a_secret(secret, mounted):
    """Empty, nothing of the webhook is imported or mounted (ADR 0004)."""
    result = subprocess.run(
        [sys.executable, "-c", _ROUTES_SCRIPT],
        env={**os.environ, "PLUGGY_WEBHOOK_SECRET": secret},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-2:] == [str(mounted), str(mounted)]


def test_no_access_token_opens_the_route():
    assert required_scope("POST", URL) is None


# --- The signature -----------------------------------------------------------

def test_the_signature_is_checked_over_the_exact_bytes():
    body = _body()
    keys = [SECRET.encode()]
    assert webhook.signature_is_valid(body, _sign(body), keys)
    # Re-serialized JSON is the same data and other bytes: refused.
    assert not webhook.signature_is_valid(json.dumps(json.loads(body)).encode() + b" ", _sign(body), keys)


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "v1=" + "a" * 64,
        "t=123",
        "t=abc,v1=" + "a" * 64,
        "t=1795000000,v1=" + "A" * 64,
        "t=1795000000,v1=" + "a" * 63,
        "t=1795000000,t=1795000000,v1=" + "a" * 64,
        "garbage",
    ],
)
def test_a_malformed_header_is_refused(header):
    assert not webhook.signature_is_valid(b"{}", header, [SECRET.encode()], now=1795000000)


def test_the_tolerance_is_five_minutes():
    body = _body()
    now = 1795000000
    keys = [SECRET.encode()]
    assert webhook.signature_is_valid(body, _sign(body, at=now - 300), keys, now=now)
    assert webhook.signature_is_valid(body, _sign(body, at=now + 300), keys, now=now)
    assert not webhook.signature_is_valid(body, _sign(body, at=now - 301), keys, now=now)
    assert not webhook.signature_is_valid(body, _sign(body, at=now + 301), keys, now=now)


async def test_a_bad_signature_is_401_and_the_body_is_never_read(client, settings, send_task):
    body = _body()
    with patch.object(webhook, "parse") as parse:
        for signature in (None, _sign(body, "whsec_" + "f" * 64), _sign(body, at=int(time.time()) - 3600)):
            response = await _post(client, body, signature)
            assert response.status_code == 401
        parse.assert_not_called()
    send_task.assert_not_called()


async def test_the_previous_secret_is_accepted_during_a_rotation(
    client, settings, send_task, pluggy_connection
):
    body = _body()
    assert (await _post(client, body, _sign(body, PREVIOUS))).status_code == 401

    settings.pluggy_webhook_secret_previous = SecretStr(PREVIOUS)
    assert (await _post(client, body, _sign(body, PREVIOUS))).status_code == 202
    other = _body()
    assert (await _post(client, other, _sign(other))).status_code == 202


async def test_while_rotating_a_failed_signature_is_503_so_pluggy_retries(
    client, settings, send_task, pluggy_connection
):
    """Pluggy signs only with the regenerated secret and never retries a 401:
    with PLUGGY_WEBHOOK_ROTATING on, the failure comes back once the new
    secret is deployed."""
    new_secret = "whsec_" + "2" * 64
    body = _body()
    assert get_settings().pluggy_webhook_rotating is False
    assert (await _post(client, body, _sign(body, new_secret))).status_code == 401

    settings.pluggy_webhook_rotating = True
    try:
        assert (await _post(client, body, _sign(body, new_secret))).status_code == 503
        assert (await _post(client, body, None)).status_code == 503
        send_task.assert_not_called()
        # A notification that does verify is handled as usual meanwhile.
        good = _body()
        assert (await _post(client, good, _sign(good))).status_code == 202
    finally:
        settings.pluggy_webhook_rotating = False


# --- What is done with it -----------------------------------------------------

async def test_item_updated_queues_a_sync_of_the_matching_connection(
    client, settings, send_task, pluggy_connection
):
    body = _body("item/updated", clientId=CLIENT_ID)
    response = await _post(client, body, _sign(body))
    assert response.status_code == 202
    send_task.assert_called_once_with(
        "app.tasks.sync_tasks.sync_single_connection",
        args=[str(pluggy_connection.id), str(pluggy_connection.user_id)],
    )


async def test_item_created_queues_a_sync_only_for_a_known_item(
    client, settings, send_task, pluggy_connection
):
    unknown = _body("item/created", item_id="item-unknown")
    assert (await _post(client, unknown, _sign(unknown))).status_code == 200
    send_task.assert_not_called()

    known = _body("item/created")
    assert (await _post(client, known, _sign(known))).status_code == 202
    assert send_task.call_args.args[0] == "app.tasks.sync_tasks.sync_single_connection"


@pytest.mark.parametrize(
    "event", ["item/error", "item/waiting_user_input", "item/waiting_user_action", "item/deleted"]
)
async def test_status_events_queue_a_reread_of_the_item(
    client, settings, send_task, pluggy_connection, event
):
    body = _body(event)
    assert (await _post(client, body, _sign(body))).status_code == 202
    send_task.assert_called_once_with(
        "app.tasks.sync_tasks.refresh_pluggy_item_status",
        args=[str(pluggy_connection.id), event],
    )


async def test_nothing_is_synced_inside_the_request(client, settings, send_task, pluggy_connection):
    body = _body("item/updated")
    with patch("app.services.connection_service.sync_connection") as sync:
        assert (await _post(client, body, _sign(body))).status_code == 202
    sync.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        _body("item/login_succeeded"),
        _body("transactions/created"),
        _body("connector/status_updated"),
        json.dumps({"event": "item/updated", "eventId": "e-1"}).encode(),
        b"not json",
        b"[1, 2]",
    ],
)
async def test_other_events_and_odd_bodies_get_200_and_no_work(
    client, settings, send_task, pluggy_connection, body
):
    assert (await _post(client, body, _sign(body))).status_code == 200
    send_task.assert_not_called()


async def test_another_client_id_is_ignored(client, settings, send_task, pluggy_connection):
    body = _body("item/updated", clientId="someone-else")
    assert (await _post(client, body, _sign(body))).status_code == 200
    send_task.assert_not_called()


async def test_a_disconnected_connection_is_left_alone(
    client, session, settings, send_task, pluggy_connection
):
    pluggy_connection.status = "disconnected"
    await session.commit()
    body = _body("item/updated")
    assert (await _post(client, body, _sign(body))).status_code == 200
    send_task.assert_not_called()


async def test_a_repeated_event_id_is_a_no_op(client, settings, send_task, pluggy_connection):
    body = _body("item/updated")
    assert (await _post(client, body, _sign(body))).status_code == 202
    # A retry is signed again with a fresh t, and carries the same eventId.
    assert (await _post(client, body, _sign(body, at=int(time.time()) + 1))).status_code == 200
    assert send_task.call_count == 1


async def test_redis_down_answers_503_so_pluggy_retries(
    client, settings, send_task, pluggy_connection, _mock_redis
):
    from redis.exceptions import ConnectionError as RedisConnectionError

    _mock_redis.set.side_effect = RedisConnectionError("down")
    body = _body("item/updated")
    assert (await _post(client, body, _sign(body))).status_code == 503
    send_task.assert_not_called()


async def test_a_broker_failure_forgets_the_event_for_the_retry(
    client, settings, send_task, pluggy_connection
):
    send_task.side_effect = RuntimeError("broker down")
    body = _body("item/updated")
    assert (await _post(client, body, _sign(body))).status_code == 503

    send_task.side_effect = None
    assert (await _post(client, body, _sign(body))).status_code == 202


async def test_the_event_id_is_kept_for_a_day_only_once_its_work_is_queued(
    client, settings, send_task, pluggy_connection, _mock_redis
):
    body = _body("item/updated")
    key = webhook.dedupe_key(json.loads(body)["eventId"])
    assert (await _post(client, body, _sign(body))).status_code == 202
    calls = [c for c in _mock_redis.set.await_args_list if c.args[0] == key]
    assert [(c.args[1], c.kwargs) for c in calls] == [
        ("pending", {"nx": True, "ex": webhook.PENDING_TTL_SECONDS}),
        ("done", {"ex": webhook.DEDUPE_TTL_SECONDS}),
    ]


async def test_a_broker_and_redis_failure_together_lose_no_event(
    client, settings, send_task, pluggy_connection, _mock_redis
):
    """The broker is the same Redis, so both fail together: the event is held
    as pending for a minute only, and a retry meanwhile is asked to come back
    instead of being answered as a duplicate."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    forget = _mock_redis.delete.side_effect
    send_task.side_effect = RuntimeError("broker down")
    _mock_redis.delete.side_effect = RedisConnectionError("down")
    body = _body("item/updated")
    key = webhook.dedupe_key(json.loads(body)["eventId"])
    assert (await _post(client, body, _sign(body))).status_code == 503
    held = [c for c in _mock_redis.set.await_args_list if c.args[0] == key]
    assert [c.kwargs.get("ex") for c in held] == [webhook.PENDING_TTL_SECONDS]

    send_task.side_effect = None
    _mock_redis.delete.side_effect = forget
    assert (await _post(client, body, _sign(body))).status_code == 503
    assert send_task.call_count == 1  # only the attempt that failed

    await forget(key)  # the pending key expired
    assert (await _post(client, body, _sign(body))).status_code == 202
    assert send_task.call_count == 2


async def test_a_queued_event_whose_key_cannot_be_kept_is_still_accepted(
    client, settings, send_task, pluggy_connection, _mock_redis
):
    from redis.exceptions import ConnectionError as RedisConnectionError

    store_set = _mock_redis.set.side_effect

    async def keep_fails(key, value, **kwargs):
        if value == "done":
            raise RedisConnectionError("down")
        return await store_set(key, value, **kwargs)

    _mock_redis.set.side_effect = keep_fails
    body = _body("item/updated")
    assert (await _post(client, body, _sign(body))).status_code == 202
    send_task.assert_called_once()


# --- The status task ----------------------------------------------------------

def _provider(item: dict | None):
    provider = MagicMock()
    provider.get_item = AsyncMock(return_value=item)
    return provider


@pytest.mark.parametrize(
    "item_status,expected",
    [
        ("LOGIN_ERROR", "expired"),
        ("WAITING_USER_INPUT", "expired"),
        ("WAITING_USER_ACTION", "expired"),
        ("OUTDATED", "error"),
    ],
)
async def test_the_task_follows_the_item_pluggy_reports_and_notifies(
    session, pluggy_connection, item_status, expected
):
    provider = _provider({"id": "item-1", "status": item_status})
    with patch.object(webhook.notification_service, "connection_changed", AsyncMock()) as changed:
        status = await webhook.refresh_item_status(
            session, pluggy_connection.id, "item/error", provider=provider
        )
    assert status == expected
    provider.get_item.assert_awaited_once_with("item-1")
    changed.assert_awaited_once()
    assert changed.await_args is not None and changed.await_args.kwargs == {}
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == expected


async def test_an_updated_item_brings_the_connection_back(session, pluggy_connection):
    pluggy_connection.status = "expired"
    await session.commit()
    await webhook.refresh_item_status(
        session, pluggy_connection.id, "item/error", provider=_provider({"status": "UPDATED"})
    )
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "active"


async def test_the_payload_is_not_trusted_for_the_status(session, pluggy_connection):
    """An item/error whose item Pluggy reports as still updating changes nothing."""
    with patch.object(webhook.notification_service, "connection_changed", AsyncMock()) as changed:
        await webhook.refresh_item_status(
            session, pluggy_connection.id, "item/error", provider=_provider({"status": "UPDATING"})
        )
    changed.assert_not_awaited()
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "active"


async def test_a_deleted_item_disconnects_once_pluggy_confirms_it(session, pluggy_connection):
    with patch.object(webhook.notification_service, "connection_changed", AsyncMock()) as changed:
        status = await webhook.refresh_item_status(
            session, pluggy_connection.id, "item/deleted", provider=_provider(None)
        )
    assert status == "disconnected"
    assert changed.await_args is not None and changed.await_args.kwargs == {"removed": True}
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "disconnected"
    assert pluggy_connection.credentials is None


async def test_a_missing_item_disconnects_nothing_without_item_deleted(session, pluggy_connection):
    status = await webhook.refresh_item_status(
        session, pluggy_connection.id, "item/error", provider=_provider(None)
    )
    assert status is None
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "active"
    assert pluggy_connection.credentials == {"item_id": "item-1"}


async def test_a_deleted_event_for_an_item_that_still_exists_follows_its_status(
    session, pluggy_connection
):
    await webhook.refresh_item_status(
        session, pluggy_connection.id, "item/deleted", provider=_provider({"status": "LOGIN_ERROR"})
    )
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "expired"


async def test_an_older_item_read_never_overwrites_a_newer_one(session, pluggy_connection):
    """Two status tasks read Pluggy in one order and write in the other: the
    LOGIN_ERROR read first must not undo the UPDATED read after it."""
    newer = {"status": "UPDATED", "updatedAt": "2026-12-04T13:00:05.000Z"}
    older = {"status": "LOGIN_ERROR", "updatedAt": "2026-12-04T13:00:00.000Z"}
    pluggy_connection.status = "expired"
    await session.commit()
    connection_id = pluggy_connection.id

    assert await webhook.refresh_item_status(
        session, connection_id, "item/error", provider=_provider(newer)
    ) == "active"
    with patch.object(webhook.notification_service, "connection_changed", AsyncMock()) as changed:
        assert await webhook.refresh_item_status(
            session, connection_id, "item/error", provider=_provider(older)
        ) is None
        # The same item read twice is not newer either.
        assert await webhook.refresh_item_status(
            session, connection_id, "item/error", provider=_provider({**newer, "status": "OUTDATED"})
        ) is None
    changed.assert_not_awaited()
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "active"
    assert pluggy_connection.settings[webhook.ITEM_SEEN_AT] == "2026-12-04T13:00:05+00:00"
    assert pluggy_connection.settings[webhook.ITEM_SEEN_ID] == "item-1"


async def test_a_newer_item_is_followed_and_its_time_kept(session, pluggy_connection):
    pluggy_connection.settings = {
        "other": 1,
        webhook.ITEM_SEEN_AT: "2026-12-04T13:00:00+00:00",
        webhook.ITEM_SEEN_ID: "item-1",
    }
    await session.commit()
    status = await webhook.refresh_item_status(
        session,
        pluggy_connection.id,
        "item/error",
        provider=_provider({"status": "LOGIN_ERROR", "updatedAt": "2026-12-04T13:01:00Z"}),
    )
    assert status == "expired"
    await session.refresh(pluggy_connection)
    assert pluggy_connection.settings == {
        "other": 1,
        webhook.ITEM_SEEN_AT: "2026-12-04T13:01:00+00:00",
        webhook.ITEM_SEEN_ID: "item-1",
    }


async def test_a_reconnect_to_another_item_follows_it_whatever_the_old_items_time(
    session, pluggy_connection
):
    """The reconnect keeps the settings, and with them the old item's time:
    the new item's status is written even though its updatedAt is older."""
    pluggy_connection.settings = {
        webhook.ITEM_SEEN_AT: "2026-12-04T13:00:00+00:00",
        webhook.ITEM_SEEN_ID: "item-1",
    }
    await session.commit()
    _reactivate_connection(
        pluggy_connection,
        SimpleNamespace(
            external_id="item-2",
            institution_name=None,
            logo_url=None,
            credentials={"item_id": "item-2"},
        ),
    )
    await session.commit()

    provider = _provider({"status": "LOGIN_ERROR", "updatedAt": "2026-12-04T12:00:00Z"})
    status = await webhook.refresh_item_status(
        session, pluggy_connection.id, "item/error", provider=provider
    )
    assert status == "expired"
    provider.get_item.assert_awaited_once_with("item-2")
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "expired"
    assert pluggy_connection.settings[webhook.ITEM_SEEN_AT] == "2026-12-04T12:00:00+00:00"
    assert pluggy_connection.settings[webhook.ITEM_SEEN_ID] == "item-2"


async def test_a_reconnect_while_pluggy_answers_drops_the_old_items_result(
    session, pluggy_connection
):
    """The item is swapped during get_item: the 404 for the old item must not
    disconnect the connection or clear the new item's credentials."""
    connection_id = pluggy_connection.id

    async def reconnect_meanwhile(item_id):
        # Another request commits the reconnect; the test database has one
        # connection, so it goes through the same session.
        await session.execute(
            update(BankConnection)
            .where(BankConnection.id == connection_id)
            .values(external_id="item-2", credentials={"item_id": "item-2"})
        )
        await session.commit()
        return None

    provider = MagicMock()
    provider.get_item = AsyncMock(side_effect=reconnect_meanwhile)
    with patch.object(webhook.notification_service, "connection_changed", AsyncMock()) as changed:
        status = await webhook.refresh_item_status(
            session, connection_id, "item/deleted", provider=provider
        )
    assert status is None
    provider.get_item.assert_awaited_once_with("item-1")
    changed.assert_not_awaited()
    await session.refresh(pluggy_connection)
    assert pluggy_connection.status == "active"
    assert pluggy_connection.external_id == "item-2"
    assert pluggy_connection.credentials == {"item_id": "item-2"}


async def test_the_task_skips_a_suspended_workspace(session, pluggy_connection):
    provider = _provider({"status": "LOGIN_ERROR"})
    with patch.object(webhook, "is_suspended", AsyncMock(return_value=True)):
        status = await webhook.refresh_item_status(
            session, pluggy_connection.id, "item/error", provider=provider
        )
    assert status is None
    provider.get_item.assert_not_awaited()


# --- The provider ---------------------------------------------------------------

def _pluggy(handler):
    from app.providers.pluggy import PluggyProvider

    provider = PluggyProvider(settings=get_settings())
    provider._headers = AsyncMock(return_value={"X-API-KEY": "k"})  # type: ignore[method-assign]
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    return provider, client


async def test_connect_token_sends_client_user_id_inside_options():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"accessToken": "tok"})

    provider, client = _pluggy(handler)
    with patch("app.providers.pluggy.httpx.AsyncClient", client):
        await provider.create_connect_token("user-1")
        await provider.create_connect_token("user-1", item_id="item-9")
    assert seen == [
        {"options": {"clientUserId": "user-1"}},
        {"options": {"clientUserId": "user-1"}, "itemId": "item-9"},
    ]


async def test_get_item_reads_the_item_and_answers_none_for_404():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/items/gone"):
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(200, json={"id": "item-1", "status": "UPDATED"})

    provider, client = _pluggy(handler)
    with patch("app.providers.pluggy.httpx.AsyncClient", client):
        assert await provider.get_item("item-1") == {"id": "item-1", "status": "UPDATED"}
        assert await provider.get_item("gone") is None


# --- The schedule -----------------------------------------------------------------

@pytest.mark.parametrize(
    "webhook_on,refreshed_hours_ago,expected",
    [
        # Off: the usual 20 hours.
        (False, 21, True),
        (False, 19, False),
        # On: Pluggy pushes, and the schedule still asks once a day, for an
        # application or connector without auto-sync.
        (True, 21, False),
        (True, 25, True),
        (True, None, True),
    ],
)
async def test_the_schedule_refreshes_pluggy_items_once_a_day_while_the_webhook_pushes(
    session, settings, pluggy_connection, webhook_on, refreshed_hours_ago, expected
):
    pluggy_connection.last_sync_at = datetime.now(timezone.utc) - timedelta(days=2)
    if refreshed_hours_ago is not None:
        refreshed_at = datetime.now(timezone.utc) - timedelta(hours=refreshed_hours_ago)
        pluggy_connection.settings = {"last_provider_refresh_at": refreshed_at.isoformat()}
    await session.commit()
    settings.pluggy_webhook_secret, before = (
        SecretStr(SECRET if webhook_on else ""),
        settings.pluggy_webhook_secret,
    )
    from tests.conftest import TestSessionLocal

    sync_one = AsyncMock(return_value="ok")
    try:
        with patch.object(sync_tasks, "_sync_one", sync_one):
            await sync_tasks._sync_stale(TestSessionLocal)
    finally:
        settings.pluggy_webhook_secret = before
    calls = [c for c in sync_one.await_args_list if c.args[1] == pluggy_connection.id]
    assert len(calls) == 1
    assert calls[0].kwargs["trigger_provider_refresh"] is expected
    still = await session.scalar(select(BankConnection.status).where(BankConnection.id == pluggy_connection.id))
    assert still == "active"
