"""Notifications a plugin raises from its calls for a connection (ADR 0098).

The runner is the real one, in process, as in `test_code_plugins`. The plugin
here returns whatever `notifications` the test puts in its state, so each
call says what the test needs it to.
"""
from __future__ import annotations

import copy
import logging
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification
from app.models.plugin_connection import PluginConnection
from app.models.transaction import Transaction
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, notifications
from app.plugins.manifest import CODE_KINDS, parse_manifest
from app.services import notification_service
from tests import test_code_plugins as code_plugins
from tests.test_code_plugins import PLUGIN, V1, _apply, _connect, _tarball

catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
sync_locks = code_plugins.sync_locks
ids = code_plugins.ids

SOURCE = '''
class Plugin:
    def _reply(self, params):
        state = params["state"]
        if state.get("fail"):
            raise RuntimeError("the service is down")
        reply = {"state": state}
        if "notifications" in state:
            reply["notifications"] = state["notifications"]
        return reply

    def sync(self, params, context):
        return self._reply(params)

    def routine(self, params, context):
        return self._reply(params)

plugin = Plugin()
'''

REVIEW = f"plugin:{PLUGIN}:needs-review"
TOKEN = f"plugin:{PLUGIN}:token-expiring"
#: The plugin leaves `notifications` out of its reply.
SILENT = object()


def _manifest() -> dict[str, Any]:
    manifest = copy.deepcopy(code_plugins.MANIFEST)
    manifest["contributes"] = {
        "integrations": [
            {
                "key": "keys",
                "name": "Ledger (API key)",
                "auth": "credentials",
                "fields": [{"key": "api_key", "label": "API key", "secret": True}],
                "sync_minutes": 60,
                "routines": [{"key": "watch", "name": "Watch", "every_minutes": 60}],
            }
        ],
        "notifications": [
            {
                "key": "needs-review",
                "name": {"en": "Something to add by hand", "pt-BR": "Algo para completar"},
                "mode": "event",
            },
            {
                "key": "token-expiring",
                "name": "Token about to expire",
                "description": "Before the API token runs out.",
                "mode": "condition",
            },
        ],
    }
    return manifest


@pytest.fixture
def installed(catalog, plugin_runner):
    catalog.manifests[V1] = _manifest()
    catalog.archives[V1] = _tarball(SOURCE)
    return catalog


async def _connected(session: AsyncSession, ids_) -> PluginConnection:
    await _apply(session, *ids_)
    connection, _ = await _connect(session, *ids_)
    return connection


def _review(key: str = "payment-1", text: Any = "A payment needs you", **extra: Any) -> dict[str, Any]:
    return {"kind": "needs-review", "key": key, "text": text, **extra}


def _token(text: Any = "Your API token expires on 2027-01-10", **extra: Any) -> dict[str, Any]:
    return {"kind": "token-expiring", "key": "main-token", "text": text, **extra}


async def _sync(session: AsyncSession, connection: PluginConnection, items: Any = SILENT, *, fail: bool = False):
    connection.state = ({} if items is SILENT else {"notifications": items}) | ({"fail": True} if fail else {})
    await session.commit()
    await connections.sync(session, connection)


async def _routine(session: AsyncSession, connection: PluginConnection, items: Any = SILENT):
    routine = await connections.get_routine(session, connection, "watch")
    routine.state = {} if items is SILENT else {"notifications": items}
    await session.commit()
    assert await connections.run_routine(session, connection, routine) == "ran"


async def _rows(session: AsyncSession, workspace_id) -> list[Notification]:
    rows = await session.scalars(
        select(Notification)
        .where(Notification.workspace_id == workspace_id, Notification.kind.startswith("plugin:"))
        .order_by(Notification.dedup_key, Notification.user_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


def _open(rows: list[Notification]) -> list[tuple[str, str]]:
    return [(row.kind, row.dedup_key.rsplit(":", 1)[-1]) for row in rows if row.resolved_at is None]


# --- The manifest -------------------------------------------------------------


def test_the_manifest_declares_what_its_integrations_can_raise():
    declared = parse_manifest(_manifest()).contributes.notifications
    assert [(n.key, n.mode, n.name["en"]) for n in declared] == [
        ("needs-review", "event", "Something to add by hand"),
        ("token-expiring", "condition", "Token about to expire"),
    ]
    assert declared[1].description == {"en": "Before the API token runs out."}
    # Raised by code, so only a Securo with a plugin runner can install them.
    assert "notifications" in CODE_KINDS


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda c: c.pop("integrations"), "notifications are raised by an integration"),
        (lambda c: c["notifications"].append(copy.deepcopy(c["notifications"][0])), "notifications: keys must be unique"),
        (lambda c: c["notifications"][0].pop("mode"), "mode"),
        (lambda c: c["notifications"][0].update(mode="always"), "mode"),
        (lambda c: c["notifications"][0].update(key="Needs Review"), "key"),
        (lambda c: c["notifications"].extend({"key": f"n{i}", "name": "N", "mode": "event"} for i in range(20)), "20"),
    ],
    ids=["no-integration", "duplicate", "no-mode", "unknown-mode", "bad-key", "too-many"],
)
def test_a_manifest_that_declares_them_badly_is_refused(change, message):
    manifest = _manifest()
    change(manifest["contributes"])
    if "integrations" not in manifest["contributes"]:
        manifest.pop("runtime")
        manifest.pop("network")
        manifest.pop("api_scopes")
    with pytest.raises(ValidationError, match=message):
        parse_manifest(manifest)


# --- What a call returns ------------------------------------------------------


def _parse(items: Any) -> list[tuple[str, str, bool]] | None:
    reported = notifications.parse({"notifications": items}, parse_manifest(_manifest()), where="test")
    return None if reported is None else [(raised.kind, raised.key, event) for raised, event in reported.found]


def test_a_reply_that_does_not_look_raises_and_ends_nothing(caplog):
    manifest = parse_manifest(_manifest())
    assert notifications.parse({"state": {}}, manifest, where="test") is None
    assert notifications.parse({"notifications": None}, manifest, where="test") is None
    assert notifications.parse(None, manifest, where="test") is None
    with caplog.at_level(logging.WARNING):
        assert notifications.parse({"notifications": {"kind": "needs-review"}}, manifest, where="test") is None
    assert "must be a list" in caplog.text
    assert _parse([]) == []


def test_each_entry_is_checked_on_its_own(caplog):
    with caplog.at_level(logging.WARNING):
        found = _parse(
            [
                _review(),
                {"kind": "elsewhere", "key": "x", "text": "Not declared"},
                _review(key="payment-1", text="The same one again"),
                _review(key=""),
                _review(text={"pt-BR": "Sem inglês"}),
                _review(text="   "),
                _review(key="payment-2", link={"connection": True, "account": "A1"}),
                _review(key="payment-3", extra="field"),
                "not an entry",
                _token(link={"account": "A1"}),
            ]
        )
    assert found == [("needs-review", "payment-1", True), ("token-expiring", "main-token", False)]
    assert "declares no elsewhere" in caplog.text
    assert "came already" in caplog.text
    assert caplog.text.count("was dropped") == 8


def test_past_the_cap_entries_are_dropped(caplog):
    with caplog.at_level(logging.WARNING):
        found = _parse([_review(key=f"payment-{i}") for i in range(notifications.MAX_PER_CALL + 5)])
    assert found is not None and len(found) == notifications.MAX_PER_CALL
    assert "5 notifications past the first 20 were dropped" in caplog.text


def test_text_is_one_short_line_in_each_language():
    manifest = parse_manifest(_manifest())
    reply = {
        "notifications": [
            _review(key="plain", text="Line one\nline\ttwo\x00 \u202eev\u200bil \ud800end"),
            _review(key="long", text={"en": "x" * 400, "pt-BR": "Curto"}),
            # Joiners stay: emoji and scripts need them.
            _review(key="joined", text={"en": "Dev 👩\u200d💻", "hi": "क्\u200dष"}),
            _review(key="bad\ud800key"),
            _review(key="k" * (notifications.MAX_KEY + 1)),
            _review(key="nul-link", link={"transaction": "a\x00b"}),
        ]
    }
    reported = notifications.parse(reply, manifest, where="test")
    assert reported is not None and len(reported.found) == 3
    found = reported.found
    (plain, _), (long, _), (joined, _) = found
    assert plain.text == {"en": "Line one line two evil end"}
    assert joined.text == {"en": "Dev 👩\u200d💻", "hi": "क्\u200dष"}
    assert len(long.text["en"]) == notifications.MAX_TEXT and long.text["en"].endswith("…")
    assert long.text["pt-BR"] == "Curto"


# --- Raised through a call ----------------------------------------------------


@pytest.mark.asyncio
async def test_an_event_is_told_once_to_who_can_act(
    session: AsyncSession, ids, installed, client: AsyncClient, auth_headers, viewer_auth_headers
):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_review(text={"en": "A payment needs you", "pt-BR": "Um pagamento precisa de você"})])

    (row,) = await _rows(session, ids[0])
    assert (row.kind, row.user_id, row.read_at, row.resolved_at) == (REVIEW, ids[1], None, None)
    assert row.dedup_key == f"plugin:event:{connection.id}:needs-review:payment-1"
    body = (await client.get("/api/notifications", headers=auth_headers)).json()
    assert body["unread_count"] == 1
    assert body["items"][0]["kind"] == REVIEW
    assert body["items"][0]["data"] == {
        "plugin_id": PLUGIN,
        "plugin": {"en": "Ledger"},
        "connection_id": str(connection.id),
        "connection": connection.name,
        "text": {"en": "A payment needs you", "pt-BR": "Um pagamento precisa de você"},
    }
    assert row.data["source"] == "sync"
    # A viewer can't act on the connection.
    assert (await client.get("/api/notifications", headers=viewer_auth_headers)).json()["total"] == 0

    told_at = row.notified_at
    await _sync(session, connection, [_review(text="Said again")])
    (row,) = await _rows(session, ids[0])
    assert (row.notified_at, row.data["text"]) == (told_at, {"en": "A payment needs you", "pt-BR": "Um pagamento precisa de você"})

    # Read, it leaves the bell, and returning it again doesn't bring it back.
    assert (await client.post(f"/api/notifications/{row.id}/read", headers=auth_headers)).status_code == 204
    await _sync(session, connection, [_review()])
    assert (await client.get("/api/notifications", headers=auth_headers)).json()["total"] == 0
    assert (await client.get("/api/notifications?status=all", headers=auth_headers)).json()["total"] == 1
    # Leaving it out ends nothing: it was told.
    await _sync(session, connection, [])
    assert [row.resolved_at for row in await _rows(session, ids[0])] == [None]


@pytest.mark.asyncio
async def test_a_condition_holds_while_the_call_keeps_returning_it(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_token()])
    (row,) = await _rows(session, ids[0])
    assert _open([row]) == [(TOKEN, "main-token")]
    row_id, told_at = row.id, row.notified_at

    # A call that didn't look leaves it alone.
    await _sync(session, connection)
    assert _open(await _rows(session, ids[0])) == [(TOKEN, "main-token")]
    # Returned with other words, it says them, without asking again.
    await _sync(session, connection, [_token(text="Your API token expires tomorrow")])
    (row,) = await _rows(session, ids[0])
    assert (row.data["text"], row.notified_at) == ({"en": "Your API token expires tomorrow"}, told_at)
    # A list without it: over.
    await _sync(session, connection, [])
    (row,) = await _rows(session, ids[0])
    assert row.resolved_at is not None
    # Back again, it is the same notification, open.
    await _sync(session, connection, [_token()])
    (row,) = await _rows(session, ids[0])
    assert (row.id, row.resolved_at) == (row_id, None)

    # Still holding a week later, it asks again, as the built-in conditions do.
    row.notified_at = told_at - timedelta(days=8)
    row.read_at = row.notified_at
    await session.commit()
    await _sync(session, connection, [_token()])
    (row,) = await _rows(session, ids[0])
    assert row.read_at is None and row.notified_at > told_at


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items",
    [
        pytest.param([_token(text="  ")], id="blank text"),
        pytest.param([_token(link={"account": ""})], id="bad link"),
        pytest.param([_review(key=f"payment-{i}") for i in range(notifications.MAX_PER_CALL)] + [_token()], id="past the cap"),
        pytest.param([{"kind": "token-expiring", "text": "No key"}], id="no key"),
        pytest.param([{"key": "main-token", "text": "No kind"}], id="no kind"),
        pytest.param(["not an entry"], id="unreadable"),
    ],
)
async def test_a_condition_returned_badly_is_not_over(session: AsyncSession, ids, installed, items):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_token()])
    await _sync(session, connection, items)
    assert (TOKEN, "main-token") in _open(await _rows(session, ids[0]))


@pytest.mark.asyncio
async def test_a_condition_left_out_is_over_beside_an_entry_that_names_another(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_token()])
    await _sync(session, connection, [_token(text="  ") | {"key": "other-token"}, _review(text="  ")])
    assert _open(await _rows(session, ids[0])) == []


@pytest.mark.asyncio
async def test_a_condition_belongs_to_the_call_that_returned_it(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _routine(session, connection, [_token()])
    assert _open(await _rows(session, ids[0])) == [(TOKEN, "main-token")]
    # The sync never raised it, so its list leaves it alone.
    await _sync(session, connection, [])
    assert _open(await _rows(session, ids[0])) == [(TOKEN, "main-token")]
    await _routine(session, connection, [])
    assert _open(await _rows(session, ids[0])) == []


@pytest.mark.asyncio
async def test_a_call_that_fails_raises_and_ends_nothing(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_token()])
    await _sync(session, connection, [_review()], fail=True)
    assert connection.status == "error"
    assert _open(await _rows(session, ids[0])) == [(TOKEN, "main-token")]


@pytest.mark.asyncio
async def test_what_the_manifest_does_not_declare_is_dropped_and_the_rest_raised(
    session: AsyncSession, ids, installed, caplog
):
    connection = await _connected(session, ids)
    with caplog.at_level(logging.WARNING):
        await _sync(session, connection, [{"kind": "elsewhere", "key": "x", "text": "?"}, _review()])
    assert connection.status == "active"
    assert _open(await _rows(session, ids[0])) == [(REVIEW, "payment-1")]
    assert f"{PLUGIN} connection {connection.id} sync" in caplog.text


# --- Preferences --------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_declared_kind_can_be_turned_off(
    session: AsyncSession, ids, installed, client: AsyncClient, auth_headers, viewer_auth_headers
):
    connection = await _connected(session, ids)
    listed = (await client.get("/api/notifications/preferences", headers=auth_headers)).json()
    mine = [item for item in listed if item["kind"].startswith("plugin:")]
    assert mine == [
        {
            "kind": REVIEW,
            "channels": {"in_app": True},
            "plugin_id": PLUGIN,
            "plugin": {"en": "Ledger"},
            "name": {"en": "Something to add by hand", "pt-BR": "Algo para completar"},
            "description": None,
        },
        {
            "kind": TOKEN,
            "channels": {"in_app": True},
            "plugin_id": PLUGIN,
            "plugin": {"en": "Ledger"},
            "name": {"en": "Token about to expire"},
            "description": {"en": "Before the API token runs out."},
        },
    ]
    viewer = (await client.get("/api/notifications/preferences", headers=viewer_auth_headers)).json()
    assert not [item for item in viewer if item["kind"].startswith("plugin:")]

    await _sync(session, connection, [_review(), _token()])
    put = await client.put(f"/api/notifications/preferences/{REVIEW}/in_app", json={"enabled": False}, headers=auth_headers)
    assert put.status_code == 204
    body = (await client.get("/api/notifications", headers=auth_headers)).json()
    assert ([item["kind"] for item in body["items"]], body["unread_count"]) == ([TOKEN], 1)
    listed = (await client.get("/api/notifications/preferences", headers=auth_headers)).json()
    assert {item["kind"]: item["channels"]["in_app"] for item in listed}[REVIEW] is False

    for path, headers, refused in (
        (f"plugin:{PLUGIN}:nothing/in_app", auth_headers, 404),
        ("plugin:acme/other:needs-review/in_app", auth_headers, 404),
        (f"{REVIEW}/in_app", viewer_auth_headers, 404),
        ("plugin:acme:needs-review/in_app", auth_headers, 422),
    ):
        response = await client.put(f"/api/notifications/preferences/{path}", json={"enabled": False}, headers=headers)
        assert response.status_code == refused, path


# --- When nothing stands behind it --------------------------------------------


@pytest.mark.asyncio
async def test_removing_the_connection_ends_what_it_raised(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    other, _ = await _connect(session, *ids)
    await _sync(session, connection, [_review(), _token()])
    await _sync(session, other, [_token()])
    await connections.delete(session, connection)
    rows = await _rows(session, ids[0])
    assert sorted((row.dedup_key.split(":")[2], row.resolved_at is None) for row in rows) == sorted(
        [(str(connection.id), False), (str(connection.id), False), (str(other.id), True)]
    )

    # Removing the plugin ends the rest.
    await _apply(session, *ids, action="remove")
    assert _open(await _rows(session, ids[0])) == []


@pytest.mark.asyncio
async def test_the_hourly_run_ends_what_the_plugin_no_longer_declares(
    session: AsyncSession, ids, installed, monkeypatch
):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_review(), _token()])
    await notification_service.evaluate_workspace(session, ids[0])
    assert len(_open(await _rows(session, ids[0]))) == 2

    record = await session.scalar(select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == ids[0]))
    assert record is not None and record.manifest is not None
    manifest = copy.deepcopy(record.manifest)
    manifest["contributes"]["notifications"] = manifest["contributes"]["notifications"][:1]
    record.manifest = manifest
    await session.commit()
    await notification_service.evaluate_workspace(session, ids[0])
    assert _open(await _rows(session, ids[0])) == [(REVIEW, "payment-1")]

    monkeypatch.setenv("PLUGINS_ENABLED", "false")
    await notification_service.evaluate_workspace(session, ids[0])
    assert _open(await _rows(session, ids[0])) == []


@pytest.mark.asyncio
async def test_a_read_event_is_kept_90_days(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_review(), _token()])
    for row in await _rows(session, ids[0]):
        row.notified_at -= timedelta(days=91)
    await session.commit()
    await notification_service.prune(session)
    # The condition still holds; the event is past.
    assert _open(await _rows(session, ids[0])) == [(TOKEN, "main-token")]


# --- Where it leads -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_link_leads_to_what_the_connection_synced(session: AsyncSession, ids, catalog, plugin_runner):
    from tests.test_provider_plugins import PROVIDER_SOURCE, _provider_manifest

    manifest = _provider_manifest()
    manifest["contributes"]["notifications"] = _manifest()["contributes"]["notifications"]
    catalog.manifests[V1] = manifest
    # The provider's sync, with notifications beside its records.
    catalog.archives[V1] = _tarball(
        PROVIDER_SOURCE.replace(
            'return {"state": state, "secrets": {"refreshed": str(runs + 1)}, "data": data}',
            'return {"state": state, "data": data, "notifications": ['
            '{"kind": "needs-review", "key": "t1", "text": "Fill in the dividend", "link": {"transaction": "t1"}},'
            '{"kind": "needs-review", "key": "acct", "text": "Check the account", "link": {"account": "A1:USD"}},'
            '{"kind": "needs-review", "key": "gone", "text": "Nothing synced", "link": {"transaction": "nope"}},'
            '{"kind": "token-expiring", "key": "main", "text": "Renew the key", "link": {"connection": True}}]}',
        )
    )
    connection = await _connected(session, ids)
    await connections.sync(session, connection)
    assert connection.status == "active", connection.last_error
    transaction = await session.scalar(select(Transaction).where(Transaction.external_id == "t1"))
    assert transaction is not None
    links = {
        row.dedup_key.rsplit(":", 1)[-1]: {k: v for k, v in row.data.items() if k.endswith("_id")}
        for row in await _rows(session, ids[0])
    }
    common = {"plugin_id": PLUGIN, "connection_id": str(connection.id)}
    assert links == {
        "t1": common | {"transaction_id": str(transaction.id)},
        "acct": common | {"account_id": str(transaction.account_id)},
        "gone": common,
        "main": common,
    }


# --- What the review of #2498 asked for ---------------------------------------


async def _declare(session: AsyncSession, workspace_id, change) -> None:
    """Change the installed manifest, as an update the owner agreed to would."""
    record = await session.scalar(select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id))
    assert record is not None and record.manifest is not None
    manifest = copy.deepcopy(record.manifest)
    change(manifest["contributes"])
    record.manifest = manifest
    await session.commit()


@pytest.mark.asyncio
async def test_a_condition_ends_once_the_call_that_holds_it_is_gone(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _routine(session, connection, [_token()])
    await _sync(session, connection, [_review()])
    await notification_service.evaluate_workspace(session, ids[0])
    assert len(_open(await _rows(session, ids[0]))) == 2

    # A new version drops the routine, and its sync never raises the condition.
    await _declare(session, ids[0], lambda c: c["integrations"][0].update(routines=[]))
    await notification_service.evaluate_workspace(session, ids[0])
    assert _open(await _rows(session, ids[0])) == [(REVIEW, "payment-1")]


@pytest.mark.asyncio
async def test_a_kind_that_changes_mode_ends_what_it_raised_before(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_review(), _token()])
    await _declare(session, ids[0], lambda c: c["notifications"][1].update(mode="event"))
    await notification_service.evaluate_workspace(session, ids[0])
    assert _open(await _rows(session, ids[0])) == [(REVIEW, "payment-1")]
    # Raised again, it is an event now.
    await _sync(session, connection, [_token()])
    rows = [row for row in await _rows(session, ids[0]) if row.resolved_at is None and row.kind == TOKEN]
    assert [row.dedup_key.split(":")[1] for row in rows] == ["event"]


@pytest.mark.asyncio
async def test_the_bell_keeps_a_connections_newest_unread_events(session: AsyncSession, ids, installed):
    connection = await _connected(session, ids)
    await _sync(session, connection, [_review(key=f"first-{i}") for i in range(20)])
    first = {row.dedup_key: row for row in await _rows(session, ids[0])}
    for row in first.values():
        row.notified_at -= timedelta(minutes=5)
    await session.commit()
    await _sync(session, connection, [_review(key=f"second-{i}") for i in range(5)])
    rows = await _rows(session, ids[0])
    unread = [key for kind, key in _open(rows)]
    assert len(unread) == 20 and {f"second-{i}" for i in range(5)} <= set(unread)
    assert len(rows) == 25


@pytest.mark.asyncio
async def test_a_suspended_workspace_is_told_nothing(session: AsyncSession, ids, installed, monkeypatch):
    connection = await _connected(session, ids)

    async def none_active(_session, _workspace_ids):
        return set()

    monkeypatch.setattr(notification_service, "hold_active", none_active)
    await _sync(session, connection, [_review()])
    assert await _rows(session, ids[0]) == []


@pytest.mark.asyncio
async def test_a_notification_that_cannot_be_written_never_fails_the_sync(
    session: AsyncSession, ids, installed, monkeypatch, caplog
):
    connection = await _connected(session, ids)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the database said no")

    monkeypatch.setattr(notification_service, "_tell_plugin", broken)
    with caplog.at_level(logging.ERROR):
        await _sync(session, connection, [_review()])
    assert (connection.status, connection.last_error) == ("active", None)
    assert await _rows(session, ids[0]) == []
    assert "Could not raise the notifications of a plugin" in caplog.text
