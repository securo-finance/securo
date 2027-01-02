"""A plugin's store (ADR 0118), through the real runner: every call reads it; a sync, a routine and an action that
saves write to it, all of a call or nothing, from the version it read; and nothing of it reaches the wrong place.

What happens when two calls save at once, and under the restricted database role, is in
`test_plugin_store_postgres.py`; the runner's own side in `test_plugin_store_runner.py`.
"""
from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import date
from typing import Any, cast

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugin_connection import PluginConnection
from app.models.plugin_store import PluginStoreEntry
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, runner, service, storage, vault
from app.plugins.manifest import parse_manifest
from app.services import backup_service
from app.tasks import plugin_tasks
from tests import test_code_plugins as code_plugins
from tests.test_code_plugins import PLUGIN, REPO, V1, V2
from tests.test_custom_widgets import _install
from tests.test_plugin_logos import _package
from tests.test_plugin_routines import _Engine, _noop, _Same

catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
sync_locks = code_plugins.sync_locks

SOURCE = r'''
import time

class Refused(Exception):
    pass


def _version(args, key):
    versions = {**({"*": args["version"]} if "version" in args else {}), **args.get("versions", {})}
    return {"version": versions[key]} if key in versions else {"version": versions["*"]} if "*" in versions else {}


class Plugin:
    def widget(self, params, context):
        if context.store.get("view.writes"):
            context.store.set("from.view", 1)
        page = context.store.list()
        return {"blocks": [{
            "type": "custom", "script": "w", "height": 100,
            "data": {"plan": context.store.entry("plan"), "items": page["items"]},
            "fallback": {"type": "text", "text": "plain"},
        }]}

    def action(self, params, context):
        args, store = params["args"] or {}, context.store
        do = args.get("do")
        if do == "read":
            return {"entry": store.entry(args["key"]), "page": store.list(args.get("prefix", ""), **args.get("page", {}))}
        if do == "ask":
            # Asks the runner directly, naming another plugin and workspace: the call's own is what answers.
            return store._ask(op="entry", key=args["key"], plugin_id=args["plugin"], workspace_id=args["workspace"])
        if do == "write":
            for key in args.get("read", []):
                store.entry(key)
            for key, value in args.get("set", {}).items():
                store.set(key, value, secret=args.get("secret", False), **_version(args, key))
            for key in args.get("delete", []):
                store.delete(key, **_version(args, key))
            time.sleep(args.get("linger", 0))
            return {"wrote": True}
        if do == "tell":
            raise Refused("the key is " + str(store.get(args["key"])))
        if do == "crash":
            store.set("plan", "half")
            raise RuntimeError("broke after writing")
        if do == "big":
            store.set("big", "x" * args["n"])
            return "big"
        if do == "fill":
            for n in range(args["n"]):
                store.set(f"item/{n:05}", args.get("value", n))
            return {"filled": args["n"]}
        if do == "reads":
            for _ in range(args["n"]):
                store.entry("plan")
            return "read"
        raise Refused("nothing to do")

    def sync(self, params, context):
        runs = params["state"].get("runs", 0) + 1
        if context.store.get("break") == "key":
            context.store.set("not a key!", 1)
        context.store.set(f"synced/{runs:03}", {"plan": context.store.get("plan")})
        return {"state": {"runs": runs}, "secrets": {"token": f"t{runs}"}}

    def routine(self, params, context):
        if params["routine"] == "break":
            context.store.set("not a key!", 1)
        context.store.set("tidied", params["routine"])
        return {"state": {"tidy": True}}


plugin = Plugin()
'''

MANIFEST: dict[str, Any] = {
    "id": PLUGIN, "name": "Keeper", "description": "Keeps what people save.", "version": "1.0.0",
    "repository": REPO, "license": "AGPL-3.0-only", "min_securo_version": "0.1.0",
    "runtime": {"entrypoint": "keeper:plugin"},
    "view_scripts": {"w": {"path": "w.js", "libraries": ["securo-ui@1"]}},
    "actions": [{"key": "save", "name": "Save", "saves": True}, {"key": "peek", "name": "Peek"}],
    "contributes": {
        "widgets": [{"key": "w", "name": "W", "code": True}],
        "integrations": [{
            "key": "feed", "name": "Feed", "auth": "none", "sync_minutes": 60,
            "routines": [{"key": "tidy", "name": "Tidy", "every_minutes": 60}],
        }],
    },
}
PERIOD = {"start_date": "2026-01-01", "end_date": "2026-01-31"}
SAVE = f"/api/plugins/{PLUGIN}/actions/save/save"
PEEK = f"/api/plugins/{PLUGIN}/actions/peek"


def _archive(source: str = SOURCE) -> bytes:
    return _package({"keeper.py": source.encode(), "w.js": b"Securo.start(() => null)"})


@pytest.fixture(autouse=True)
def nothing_queued(monkeypatch):
    """A new connection queues its first run with Celery: these tests make their runs themselves."""
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda connection_id: None)
    monkeypatch.setattr("app.api.plugins._queue_routines", lambda connection_id, **kwargs: None)


@pytest.fixture
async def keeper(client: AsyncClient, auth_headers: dict, catalog, plugin_runner):
    catalog.manifests[V1], catalog.archives[V1] = json.loads(json.dumps(MANIFEST)), _archive()
    await _install(client, auth_headers)
    return catalog


@pytest.fixture
def act(client: AsyncClient, auth_headers: dict):
    """Runs an action of the widget as the owner, or as whoever `headers` name."""

    async def run(url: str, args: Any = None, *, headers: dict | None = None, commit: str = V1):
        return await client.post(url, json={"args": args, "commit": commit}, headers=headers or auth_headers)

    return run


async def _rows(session: AsyncSession, **where: Any) -> dict[str, PluginStoreEntry]:
    rows = (await session.scalars(select(PluginStoreEntry).filter_by(**where).execution_options(populate_existing=True))).all()
    return {row.key: row for row in rows}


def _problem(response) -> tuple[int, str]:
    return response.status_code, response.json()["detail"]["code"].removeprefix("plugin_action_")


# --- The manifest -----------------------------------------------------------------


def test_an_action_saves_only_when_it_says_so_and_a_kept_manifest_only_says_so_then():
    manifest = parse_manifest(MANIFEST)
    assert [(a.key, a.saves) for a in manifest.actions] == [("save", True), ("peek", False)]
    kept = manifest.model_dump(mode="json")["actions"]
    # A Securo from before saving refuses the field: it is only written where it is true.
    assert kept == [{"key": "save", "name": {"en": "Save"}, "inputs": [], "saves": True}, {"key": "peek", "name": {"en": "Peek"}, "inputs": []}]
    with pytest.raises(ValidationError):
        parse_manifest({**MANIFEST, "actions": [{"key": "save", "name": "Save", "saves": "maybe"}]})


async def test_the_owner_reads_which_actions_save_and_what_removing_deletes(client, auth_headers, keeper, act, session):
    async def plan(action: str) -> dict:
        return (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": action}, headers=auth_headers)).json()

    assert (await plan("remove"))["stored"] == 0
    assert (await act(SAVE, {"do": "write", "set": {"a": 1, "b": 2}})).status_code == 200
    assert (await plan("remove"))["stored"] == 2
    # Saving now where it only calculated counts as new: what people type is then kept.
    keeper.publish(V2, lambda m: m.update(version="1.1.0", actions=[{**a, "saves": True} for a in m["actions"]]))
    updating = await plan("update")
    assert [(a["key"], a["saves"]) for a in updating["code"]["actions"]] == [("save", True), ("peek", True)]
    assert (updating["code"]["new_actions"], updating["stored"]) == (["peek"], 0)


# --- Reading ----------------------------------------------------------------------


async def test_a_view_reads_the_store_and_so_does_a_viewer(client, auth_headers, viewer_auth_headers, keeper, act):
    await act(SAVE, {"do": "write", "set": {"plan": {"goal": 5}, "note/a": "x"}, "version": None})
    for headers in (auth_headers, viewer_auth_headers):
        resp = await client.get(f"/api/dashboard/plugins/{PLUGIN}/w", params=PERIOD, headers=headers)
        assert resp.status_code == 200, resp.text
        custom = resp.json()["view"]["blocks"][0]["custom"]
        assert custom["data"]["plan"]["value"] == {"goal": 5}
        assert [item["key"] for item in custom["data"]["items"]] == ["note/a", "plan"]
        assert (custom["saves"], custom["can_save"]) == (["save"], headers is auth_headers)


async def test_a_view_never_writes(client, auth_headers, keeper, act, session):
    await act(SAVE, {"do": "write", "set": {"view.writes": True}})
    resp = await client.get(f"/api/dashboard/plugins/{PLUGIN}/w", params=PERIOD, headers=auth_headers)
    assert resp.status_code == 502 and "PermissionError" in resp.json()["detail"]
    assert "from.view" not in await _rows(session)


async def test_reading_by_key_and_by_page(keeper, act):
    await act(SAVE, {"do": "fill", "n": 5})
    await act(SAVE, {"do": "write", "set": {"other": 1, "s.key": "sk-0123456789"}, "secret": False})
    read = (await act(PEEK, {"do": "read", "key": "item/00002", "prefix": "item/", "page": {"limit": 2}})).json()["result"]
    assert read["entry"]["value"] == 2 and len(read["entry"]["version"]) == 32
    assert [i["key"] for i in read["page"]["items"]] == ["item/00000", "item/00001"] and read["page"]["next"] == "item/00001"
    after = (await act(PEEK, {"do": "read", "key": "none", "prefix": "item/", "page": {"after": "item/00003"}})).json()["result"]
    assert after["entry"] is None and [i["key"] for i in after["page"]["items"]] == ["item/00004"] and after["page"]["next"] is None
    backwards = (await act(PEEK, {"do": "read", "key": "none", "prefix": "item/", "page": {"reverse": True, "limit": 2}})).json()["result"]
    assert [i["key"] for i in backwards["page"]["items"]] == ["item/00004", "item/00003"]


async def test_a_call_reads_its_own_plugins_store_in_its_own_workspace_only(keeper, act, session, test_workspace):
    other_workspace = Workspace(id=uuid.uuid4(), name="Elsewhere")
    session.add(other_workspace)
    await session.flush()
    for workspace_id, plugin_id, value in (
        (test_workspace.id, "other/plugin", "another plugin's"), (other_workspace.id, PLUGIN, "another workspace's"),
    ):
        session.add(PluginStoreEntry(workspace_id=workspace_id, plugin_id=plugin_id, key="plan", value=value, version="v", size=1))
    await session.commit()
    read = (await act(PEEK, {"do": "read", "key": "plan"})).json()["result"]
    assert read == {"entry": None, "page": {"items": [], "next": None}}
    # Naming another plugin or workspace in the question changes nothing: the call answers for its own.
    asked = (await act(PEEK, {"do": "ask", "key": "plan", "plugin": "other/plugin", "workspace": str(other_workspace.id)})).json()
    assert asked["result"] == {"entry": None}


async def test_an_action_holds_no_database_connection_while_its_plugin_works(keeper, act, monkeypatch):
    """Each read lets its connection go again: many actions may wait for one plugin (ADR 0116)."""
    held: list[bool] = []
    real = storage.Access.answer

    async def answer(self, question):
        answered = await real(self, question)
        held.append(self.session.in_transaction())
        return answered

    monkeypatch.setattr(storage.Access, "answer", answer)
    assert (await act(PEEK, {"do": "read", "key": "plan"})).status_code == 200
    assert held == [False, False]


async def test_a_call_reads_only_so_often(keeper, act, monkeypatch):
    monkeypatch.setattr(storage, "MAX_READS", 3)
    assert (await act(PEEK, {"do": "reads", "n": 3})).status_code == 200
    resp = await act(PEEK, {"do": "reads", "n": 4})
    assert _problem(resp) == (422, "failed")


async def test_a_question_that_isnt_one_gets_no_answer():
    # No question gets as far as the database.
    access = storage.Access(cast(AsyncSession, None), uuid.uuid4(), PLUGIN, writable=False)
    for question in ("entry", {"op": "drop"}, {"op": "entry", "key": "../x"}, {"op": "entry", "key": "a" * 201},
                     {"op": "list", "limit": 0}, {"op": "list", "limit": True}, {"op": "list", "prefix": "a b"},
                     {"op": "list", "reverse": "yes"}, {"op": "list", "after": "%"}):
        assert "error" in await access.answer(question), question


# --- Saving from a widget -----------------------------------------------------------


async def test_an_action_that_saves_keeps_what_it_wrote(keeper, act, session, test_workspace):
    workspace_id = test_workspace.id
    resp = await act(SAVE, {"do": "write", "set": {"plan": {"goal": 5}}, "version": None})
    assert resp.status_code == 200 and resp.json() == {"result": {"wrote": True}}
    row = (await _rows(session))["plan"]
    # Its size is the room it takes in the database, JSON as SQLAlchemy writes it.
    assert (row.workspace_id, row.plugin_id, row.value, row.sealed, row.size) == (workspace_id, PLUGIN, {"goal": 5}, None, 11)


async def test_only_who_may_change_the_workspace_saves(keeper, act, viewer_auth_headers, session):
    resp = await act(SAVE, {"do": "write", "set": {"plan": 1}}, headers=viewer_auth_headers)
    assert resp.status_code == 403
    # Nor through the route of actions that only calculate, and a viewer keeps those.
    assert _problem(await act(f"/api/plugins/{PLUGIN}/actions/save", {"do": "write", "set": {"plan": 1}}, headers=viewer_auth_headers)) == (422, "failed")
    assert (await act(PEEK, {"do": "read", "key": "plan"}, headers=viewer_auth_headers)).status_code == 200
    # One that calculates doesn't save, and can't pretend to.
    assert _problem(await act(f"{PEEK}/save", {"do": "read", "key": "plan"})) == (422, "failed")
    assert _problem(await act(PEEK, {"do": "write", "set": {"plan": 1}})) == (422, "failed")
    assert await _rows(session) == {}


async def test_a_save_is_refused_when_the_value_changed_after_the_widget_read_it(keeper, act, session):
    """Two tabs, two people or two quick clicks: each saves from the version it was drawn with."""
    assert (await act(SAVE, {"do": "write", "set": {"plan": "first"}, "version": None})).status_code == 200
    first = (await _rows(session))["plan"].version
    # Another screen that read nothing yet.
    assert _problem(await act(SAVE, {"do": "write", "set": {"plan": "stale"}, "version": None})) == (409, "conflict")
    assert (await act(SAVE, {"do": "write", "set": {"plan": "second"}, "version": first})).status_code == 200
    second = (await _rows(session))["plan"]
    assert second.value == "second" and second.version != first
    # The screen still drawn from the first version saves nothing, not even its other values.
    assert _problem(await act(SAVE, {"do": "write", "set": {"other": 1, "plan": "late"}, "version": first})) == (409, "conflict")
    assert {key: row.value for key, row in (await _rows(session)).items()} == {"plan": "second"}


async def test_a_version_never_comes_back(keeper, act, client, auth_headers, session):
    seen: set[str] = set()
    for _ in range(3):
        await act(SAVE, {"do": "write", "set": {"plan": 1}})
        seen.add((await _rows(session))["plan"].version)
        await act(SAVE, {"do": "write", "delete": ["plan"]})
    first = next(iter(seen))
    # Nor after the plugin was removed and installed again.
    await _install(client, auth_headers, "remove")
    await _install(client, auth_headers)
    await act(SAVE, {"do": "write", "set": {"plan": 1}})
    seen.add((await _rows(session))["plan"].version)
    assert len(seen) == 4
    # An old screen's version is refused for the value made since.
    assert _problem(await act(SAVE, {"do": "write", "set": {"plan": 2}, "version": first})) == (409, "conflict")


async def test_a_call_that_fails_saves_nothing(keeper, act, session):
    assert _problem(await act(SAVE, {"do": "crash"})) == (422, "failed")
    assert await _rows(session) == {}


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("removed", (404, "gone")),
        ("switched off", (404, "gone")),
        ("removed and installed again", (404, "gone")),
        ("updated", (409, "updated")),
        ("made a viewer", (403, "forbidden")),
        ("suspended", (403, "forbidden")),
        ("closing the account", (403, "forbidden")),
    ],
)
async def test_securo_checks_again_right_before_saving(keeper, act, session, test_workspace, test_user, monkeypatch, change, problem):
    """What changed while the plugin worked decides: the save is refused, and nothing of it kept."""
    real = runner.RunnerClient.call

    async def meanwhile(self, *args, **kwargs):
        answer = await real(self, *args, **kwargs)
        record = await session.scalar(select(WorkspacePlugin).where(WorkspacePlugin.plugin_id == PLUGIN))
        assert record is not None
        if change == "removed":
            await session.delete(record)
        elif change == "switched off":
            record.enabled = False
        elif change == "removed and installed again":
            values = {c.key: getattr(record, c.key) for c in WorkspacePlugin.__table__.columns if c.key != "id"}
            await session.delete(record)
            await session.flush()
            session.add(WorkspacePlugin(**values))
        elif change == "updated":
            record.commit = V2
        elif change == "made a viewer":
            await session.execute(
                update(WorkspaceMember).where(WorkspaceMember.user_id == test_user.id).values(role="viewer")
            )
        elif change == "closing the account":
            await session.execute(update(User).where(User.id == test_user.id).values(closing_on=date(2099, 1, 1)))
        else:
            await session.execute(update(Workspace).where(Workspace.id == test_workspace.id).values(status="suspended"))
        await session.commit()
        return answer

    monkeypatch.setattr(runner.RunnerClient, "call", meanwhile)
    assert _problem(await act(SAVE, {"do": "write", "set": {"plan": 1}})) == problem
    assert await _rows(session) == {}


async def test_a_manager_of_the_workspace_saves(client, auth_headers, keeper, act, session, test_user):
    managed = Workspace(
        id=uuid.uuid4(), name="Managed", kind="personal", created_by_user_id=test_user.id,
        managed_by_user_id=test_user.id, default_currency="USD", locale="en",
    )
    managed_id = managed.id
    session.add(managed)
    await session.commit()
    headers = {**auth_headers, "X-Workspace-Id": str(managed_id)}
    await _install(client, headers)
    assert (await act(SAVE, {"do": "write", "set": {"plan": 1}}, headers=headers)).status_code == 200
    assert [(row.workspace_id, row.value) for row in (await _rows(session)).values()] == [(managed_id, 1)]


async def test_a_save_goes_to_the_workspace_the_widget_named(keeper, act, auth_headers, session, test_workspace, test_user, client):
    second = Workspace(id=uuid.uuid4(), name="Second")
    session.add(second)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=second.id, user_id=test_user.id, role="owner"))
    await session.commit()
    await _install(client, {**auth_headers, "X-Workspace-Id": str(second.id)})
    assert (await act(SAVE, {"do": "write", "set": {"plan": "second"}}, headers={**auth_headers, "X-Workspace-Id": str(second.id)})).status_code == 200
    assert [(row.workspace_id, row.value) for row in (await _rows(session)).values()] == [(second.id, "second")]


# --- Encrypted values ---------------------------------------------------------------


async def test_an_encrypted_value_opens_only_for_its_plugin_and_never_leaves_in_a_list_or_a_message(keeper, act, session, client, auth_headers):
    secret = "sk-live-0123456789"
    assert (await act(SAVE, {"do": "write", "set": {"s.key": secret}, "secret": True})).status_code == 200
    row = (await _rows(session))["s.key"]
    assert row.value is None and row.sealed is not None and secret not in row.sealed
    read = (await act(PEEK, {"do": "read", "key": "s.key", "prefix": "s."})).json()["result"]
    assert read["entry"]["value"] == secret and read["entry"]["secret"] is True
    assert read["page"]["items"] == [{"key": "s.key", "value": None, "version": row.version, "secret": True}]
    # What the plugin refuses with is shown as written, less its secret.
    told = await act(PEEK, {"do": "tell", "key": "s.key"})
    assert _problem(told) == (422, "refused") and told.json()["detail"]["message"] == "the key is ***"
    widget = await client.get(f"/api/dashboard/plugins/{PLUGIN}/w", params=PERIOD, headers=auth_headers)
    assert secret not in widget.text


async def test_an_encrypted_value_that_cant_be_opened_says_so_and_can_be_saved_again(keeper, act, session):
    await act(SAVE, {"do": "write", "set": {"s.key": "first", "s.other": "second"}, "secret": True})
    rows = await _rows(session)
    # Moved under another key, it doesn't open: it was sealed for the one it had.
    rows["s.key"].sealed = rows["s.other"].sealed
    await session.commit()
    read = (await act(PEEK, {"do": "read", "key": "s.key"})).json()["result"]
    assert read["entry"] == {"value": None, "version": rows["s.key"].version, "secret": True, "lost": True}
    assert (await act(SAVE, {"do": "write", "set": {"s.key": "again"}, "secret": True, "version": rows["s.key"].version})).status_code == 200
    assert (await act(PEEK, {"do": "read", "key": "s.key"})).json()["result"]["entry"]["value"] == "again"


# --- Limits ---------------------------------------------------------------------------


async def test_the_limits_each_say_what_they_are(keeper, act, session, monkeypatch):
    assert (await act(SAVE, {"do": "big", "n": 256 * 1024})).json()["detail"]["message"] == "a value holds at most 256 KB as JSON"
    assert (await act(SAVE, {"do": "big", "n": 256 * 1024 - 2})).status_code == 200
    assert (await act(SAVE, {"do": "write", "delete": ["big"]})).status_code == 200
    assert (await act(SAVE, {"do": "fill", "n": 101})).json()["detail"]["message"] == "a call saves at most 100 values"
    monkeypatch.setattr(storage, "MAX_VALUES", 3)
    assert (await act(SAVE, {"do": "fill", "n": 3})).status_code == 200
    full = await act(SAVE, {"do": "write", "set": {"one.more": 1}})
    assert _problem(full) == (422, "full") and full.json()["detail"]["message"] == "a plugin keeps at most 3 values and 20 MB in a workspace"
    monkeypatch.setattr(storage, "MAX_VALUES", 1)
    # Past a limit that came down, it may still shrink, and replace a value.
    assert (await act(SAVE, {"do": "write", "set": {"item/00000": "changed"}})).status_code == 200
    assert (await act(SAVE, {"do": "write", "delete": ["item/00001"]})).status_code == 200
    monkeypatch.setattr(storage, "MAX_VALUES", 5000)
    monkeypatch.setattr(storage, "MAX_TOTAL", 30)
    assert _problem(await act(SAVE, {"do": "write", "set": {"wide": "y" * 30}})) == (422, "full")
    assert "wide" not in await _rows(session)


# --- Syncs and routines --------------------------------------------------------------


async def _connection(client: AsyncClient, headers: dict, session: AsyncSession) -> PluginConnection:
    made = await client.post(
        "/api/plugins/connections", json={"plugin_id": PLUGIN, "integration": "feed", "name": "Feed", "values": {}}, headers=headers
    )
    assert made.status_code == 201, made.text
    return await session.get_one(PluginConnection, uuid.UUID(made.json()["connection"]["id"]))


async def test_a_sync_saves_with_its_cursor(keeper, client, auth_headers, act, session):
    await act(SAVE, {"do": "write", "set": {"plan": "p"}})
    connection = await _connection(client, auth_headers, session)
    await connections.sync(session, connection)
    await session.refresh(connection)
    assert connection.status == "active" and connection.state == {"runs": 1}
    assert (await _rows(session))["synced/001"].value == {"plan": "p"}


async def test_a_sync_whose_store_refuses_keeps_its_new_secrets_and_not_its_cursor(keeper, client, auth_headers, act, session):
    connection = await _connection(client, auth_headers, session)
    await connections.sync(session, connection)
    await act(SAVE, {"do": "write", "set": {"break": "key"}})
    await connections.sync(session, connection)
    await session.refresh(connection)
    assert connection.state == {"runs": 1}
    assert connection.status == "error" and "couldn't keep what the plugin saved: not a store key" in (connection.last_error or "")
    # The new token is kept all the same: losing it would cost the connection.
    assert vault.unseal(connection.secrets)["token"] == "t2"
    assert "synced/002" not in await _rows(session)


@pytest.fixture
async def two_routines(client: AsyncClient, auth_headers: dict, catalog, plugin_runner):
    """The plugin with a routine whose save is refused, before one that saves."""
    manifest = json.loads(json.dumps(MANIFEST))
    manifest["contributes"]["integrations"][0]["routines"] = [
        {"key": key, "name": key.title(), "every_minutes": 60} for key in ("break", "tidy")
    ]
    catalog.manifests[V1], catalog.archives[V1] = manifest, _archive()
    await _install(client, auth_headers)
    return catalog


async def test_a_routine_whose_store_refuses_leaves_the_next_one_to_run(two_routines, client, auth_headers, session, monkeypatch):
    connection = await _connection(client, auth_headers, session)
    monkeypatch.setattr(plugin_tasks, "_session_maker", lambda: (_Engine(), lambda: _Same(session)))
    monkeypatch.setattr(plugin_tasks, "close_redis", _noop)
    # On schedule: both are due, never having run, and the second is read afresh after the first rolled back.
    assert await plugin_tasks._run_routines_of(str(connection.id)) == []
    assert (await _rows(session))["tidied"].value == "tidy"
    assert await plugin_tasks._run_routines_of(str(connection.id), force=True) == []
    # Both find their plugin changed: each is handed back by its key, to try again.
    async def changed(*args):
        return None

    monkeypatch.setattr(storage, "installed_for_saving", changed)
    assert sorted(await plugin_tasks._run_routines_of(str(connection.id), force=True)) == ["break", "tidy"]


async def test_a_routine_saves_with_its_state(keeper, client, auth_headers, session):
    connection = await _connection(client, auth_headers, session)
    (routine,) = await connections.list_routines(session, [connection.id])
    assert await connections.run_routine(session, connection, routine) == "ran"
    await session.refresh(routine)
    assert routine.state == {"tidy": True} and (await _rows(session))["tidied"].value == "tidy"


@pytest.mark.parametrize("call", ["sync", "routine"])
async def test_a_call_whose_workspace_was_suspended_meanwhile_saves_nothing(
    keeper, client, auth_headers, session, test_workspace, monkeypatch, call
):
    connection = await _connection(client, auth_headers, session)
    workspace_id, connection_id = test_workspace.id, connection.id
    real = runner.RunnerClient.call

    async def suspended_meanwhile(self, *args, **kwargs):
        answer = await real(self, *args, **kwargs)
        await session.execute(update(Workspace).where(Workspace.id == workspace_id).values(status="suspended"))
        await session.commit()
        return answer

    monkeypatch.setattr(runner.RunnerClient, "call", suspended_meanwhile)
    url = f"/api/plugins/connections/{connection_id}/" + ("sync" if call == "sync" else "routines/tidy/run")
    # The route's own gate passed before the plugin ran.
    assert (await client.post(url, headers=auth_headers)).status_code == 403
    assert await _rows(session) == {}
    stored = await session.get_one(PluginConnection, connection_id, populate_existing=True)
    assert stored.state in ({}, None)
    if call == "sync":
        # Its new token is kept all the same.
        assert vault.unseal(stored.secrets)["token"] == "t1"


async def test_a_sync_after_its_plugin_changed_saves_nothing(keeper, client, auth_headers, session, monkeypatch):
    connection = await _connection(client, auth_headers, session)
    real = runner.RunnerClient.call

    async def updated_meanwhile(self, *args, **kwargs):
        answer = await real(self, *args, **kwargs)
        await session.execute(update(WorkspacePlugin).values(commit=V2))
        return answer

    monkeypatch.setattr(runner.RunnerClient, "call", updated_meanwhile)
    with pytest.raises(connections.ConnectionBusy):
        await connections.sync(session, connection)
    await session.rollback()
    assert "synced/001" not in await _rows(session)


# --- Removing and updating ------------------------------------------------------------


async def _plan(client: AsyncClient, headers: dict, action: str) -> dict:
    return (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": action}, headers=headers)).json()


async def _apply(client: AsyncClient, headers: dict, plan: dict):
    return await client.post(
        f"/api/plugins/{PLUGIN}/apply", headers=headers, json={"action": plan["action"], "commit": plan["commit"], "token": plan["token"]}
    )


async def test_a_first_value_saved_after_the_removal_dialog_opened_asks_for_it_again(keeper, client, auth_headers, act, session):
    """The dialog said nothing of a store that was empty: confirming it never deletes a value nobody was warned of."""
    plan = await _plan(client, auth_headers, "remove")
    assert plan["stored"] == 0
    assert (await act(SAVE, {"do": "write", "set": {"plan": 1}})).status_code == 200
    assert (await _apply(client, auth_headers, plan)).status_code == 409
    assert "plan" in await _rows(session)
    # Read again, it warns. A save after that changes nothing it said.
    plan = await _plan(client, auth_headers, "remove")
    assert plan["stored"] == 1
    assert (await act(SAVE, {"do": "write", "set": {"more": 2}})).status_code == 200
    assert (await _apply(client, auth_headers, plan)).status_code == 200
    assert await _rows(session) == {}


async def test_a_first_value_saved_while_the_removal_waits_for_its_lock_asks_for_it_again(keeper, client, auth_headers, session, test_workspace, monkeypatch):
    plan = await _plan(client, auth_headers, "remove")
    real = service._consent

    async def saved_meanwhile(*args, **kwargs):
        consent = await real(*args, **kwargs)
        await storage.save(session, test_workspace.id, PLUGIN, [{"op": "set", "key": "late", "value": 1}])
        return consent

    monkeypatch.setattr(service, "_consent", saved_meanwhile)
    assert (await _apply(client, auth_headers, plan)).status_code == 409
    installed = await session.scalar(select(WorkspacePlugin).where(WorkspacePlugin.plugin_id == PLUGIN))
    assert installed is not None


async def test_removing_the_plugin_deletes_its_store_and_updating_keeps_it(keeper, client, auth_headers, act, session):
    await act(SAVE, {"do": "write", "set": {"plan": 1}})
    keeper.archives[V2] = _archive()
    keeper.publish(V2, lambda m: m.update(version="1.1.0"))
    keeper.archives[V2] = _archive(SOURCE + "\n# v2")
    await _install(client, auth_headers, "update")
    assert "plan" in await _rows(session)
    await _install(client, auth_headers, "remove")
    assert await _rows(session) == {}


# --- Export my data -------------------------------------------------------------------


async def _backup(client: AsyncClient, headers: dict) -> bytes:
    resp = await client.get("/api/export/backup", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.content


async def test_the_backup_holds_the_store_without_its_encrypted_values_and_brings_it_back(keeper, client, auth_headers, act, session, test_workspace):
    await act(SAVE, {"do": "write", "set": {"plan": {"goal": 5}, "note": "hi"}})
    await act(SAVE, {"do": "write", "set": {"s.key": "sk-live-0123456789"}, "secret": True})
    archive = await _backup(client, auth_headers)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        kept = json.loads(zf.read("plugin_store.json"))
        assert json.loads(zf.read("metadata.json"))["format_version"] == backup_service.FORMAT_VERSION == "1.7"
        assert b"sk-live" not in b"".join(zf.read(name) for name in zf.namelist())
    assert sorted(row["key"] for row in kept) == ["note", "plan"] and not any("sealed" in row for row in kept)

    restored = await client.post(
        "/api/backups/restore-upload", headers=auth_headers, files={"file": ("backup.zip", archive, "application/zip")},
        data={"mode": "new_workspace", "content": "data"},
    )
    assert restored.status_code == 200, restored.text
    new_id = uuid.UUID(restored.json()["workspace_id"])
    rows = await _rows(session, workspace_id=new_id)
    assert {key: row.value for key, row in rows.items()} == {"plan": {"goal": 5}, "note": "hi"}
    # The plugin isn't installed there yet: it finds this once it is.
    assert any(PLUGIN in warning for warning in restored.json()["warnings"])


async def _restore(client: AsyncClient, headers: dict, archive: bytes) -> None:
    restored = await client.post(
        "/api/backups/restore-upload", headers=headers, files={"file": ("backup.zip", archive, "application/zip")},
        data={"mode": "current_workspace", "content": "data", "confirmation": "RESTORE"},
    )
    assert restored.status_code == 200, restored.text


async def test_a_restore_counts_a_value_that_takes_an_encrypted_ones_place_within_the_limits(keeper, client, auth_headers, session, test_workspace, monkeypatch):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": f"k{n}", "value": n} for n in range(3)])
    archive = await _backup(client, auth_headers)
    await _save(session, workspace_id, [
        {"op": "set", "key": "k2", "value": "sk-made-secret-since", "secret": True},
        {"op": "set", "key": "s0", "value": "sk-added-since", "secret": True},
    ])
    monkeypatch.setattr(storage, "MAX_VALUES", 3)
    await _restore(client, auth_headers, archive)
    # k2 takes the encrypted k2's place and adds nothing; of k0 and k1, whichever comes second would be a fourth value.
    rows = await _rows(session, workspace_id=workspace_id)
    plain = {key: row.value for key, row in rows.items() if row.sealed is None}
    assert len(rows) == 3 and rows["s0"].sealed is not None and plain.pop("k2") == 2
    assert plain in ({"k0": 0}, {"k1": 1})


async def test_a_restore_keeps_an_encrypted_value_when_the_backups_plain_one_is_left_out(keeper, client, auth_headers, session, test_workspace, monkeypatch):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": "k0", "value": 0}, {"op": "set", "key": "k1", "value": "x" * 2000}])
    archive = await _backup(client, auth_headers)
    await _save(session, workspace_id, [{"op": "set", "key": "k1", "value": "sk-made-secret-since", "secret": True}])
    sealed = (await _rows(session, workspace_id=workspace_id))["k1"]
    monkeypatch.setattr(storage, "MAX_TOTAL", sealed.size + 100)
    await _restore(client, auth_headers, archive)
    # The backup's k1 would take 2,000 bytes more than the room left: the encrypted k1 stays.
    rows = await _rows(session, workspace_id=workspace_id)
    assert {key: (row.value, row.sealed is not None) for key, row in rows.items()} == {"k0": (0, False), "k1": (None, True)}
    assert vault.unseal(rows["k1"].sealed)["value"] == "sk-made-secret-since"


async def test_a_restore_over_the_workspace_keeps_its_encrypted_values(keeper, client, auth_headers, act, session, test_workspace):
    await act(SAVE, {"do": "write", "set": {"plan": "then", "note": "then"}})
    await act(SAVE, {"do": "write", "set": {"s.key": "kept"}, "secret": True})
    archive = await _backup(client, auth_headers)
    await act(SAVE, {"do": "write", "set": {"plan": "now", "later": 1}, "delete": ["note"]})
    # Made secret since: the archive's plain value takes its place again.
    await act(SAVE, {"do": "write", "set": {"plan": "now, hidden"}, "secret": True})
    restored = await client.post(
        "/api/backups/restore-upload", headers=auth_headers, files={"file": ("backup.zip", archive, "application/zip")},
        data={"mode": "current_workspace", "content": "data", "confirmation": "RESTORE"},
    )
    assert restored.status_code == 200, restored.text
    rows = await _rows(session, workspace_id=test_workspace.id)
    assert {key: (row.value, row.sealed is not None) for key, row in rows.items()} == {
        "plan": ("then", False), "note": ("then", False), "s.key": (None, True),
    }
    assert (await act(PEEK, {"do": "read", "key": "s.key"})).json()["result"]["entry"]["value"] == "kept"


def test_a_backup_row_that_no_export_writes_stays_out_and_the_rest_gets_new_versions():
    rows = [
        {"plugin_id": PLUGIN, "key": "ok", "value": {"a": 1}, "version": "v", "size": 999},
        {"plugin_id": PLUGIN, "key": "forged", "value": None, "sealed": "gAAAA-not-ours", "version": "v"},
        {"plugin_id": PLUGIN, "key": "not a key", "value": 1, "version": "v"},
        {"plugin_id": PLUGIN, "key": "big", "value": "x" * (256 * 1024), "version": "v"},
        {"plugin_id": "", "key": "nobody", "value": 1, "version": "v"},
        {"plugin_id": "No Such/Id!", "key": "made-up", "value": 1, "version": "v"},
        {"plugin_id": PLUGIN, "key": "twice", "value": 1, "version": "v"},
        {"plugin_id": PLUGIN, "key": "twice", "value": 2, "version": "v"},
    ]
    kept, left_out = storage.restorable(rows)
    assert [(row["key"], row["value"]) for row in kept] == [("ok", {"a": 1}), ("twice", 2)]
    assert left_out == 6
    # Sizes counted again, as the database keeps them, and versions that no screen holds.
    assert kept[0]["size"] == len('{"a": 1}') and all(len(row["version"]) == 32 and row["version"] != "v" for row in kept)


def test_a_restore_keeps_each_plugin_within_its_limits_beside_what_it_keeps(monkeypatch):
    monkeypatch.setattr(storage, "MAX_VALUES", 3)
    rows, _ = storage.restorable([{"plugin_id": plugin, "key": f"k{n}", "value": n} for plugin in (PLUGIN, "acme/other") for n in range(3)])
    kept, too_many = storage.within_limits(rows, {PLUGIN: (2, 10)}, {})
    assert [(row["plugin_id"], row["key"]) for row in kept] == [(PLUGIN, "k0"), ("acme/other", "k0"), ("acme/other", "k1"), ("acme/other", "k2")]
    assert too_many == 2
    # Full already, a plugin still takes back a value under the key of one it keeps: it adds nothing.
    kept, too_many = storage.within_limits(rows, {PLUGIN: (3, 10)}, {(PLUGIN, "k1"): 5})
    assert [row["key"] for row in kept if row["plugin_id"] == PLUGIN] == ["k1"] and too_many == 2


# --- Saving, refused as a whole --------------------------------------------------------


async def _save(session: AsyncSession, workspace_id: uuid.UUID, writes: Any) -> None:
    try:
        await storage.save(session, workspace_id, PLUGIN, writes)
        await session.commit()
    except Exception:
        await session.rollback()
        raise


@pytest.mark.parametrize(
    "writes",
    [
        "not a list",
        [{"op": "set", "key": "a", "value": 1}, "not a write"],
        [{"op": "set", "key": "a", "value": 1}, {"op": "set", "key": "a", "value": 2}],
        [{"op": "set", "key": "a"}],
        [{"op": "move", "key": "a", "value": 1}],
        [{"op": "set", "key": "a", "value": 1, "secret": "yes"}],
        [{"op": "set", "key": "a", "value": 1, "expect": 3}],
        [{"op": "set", "key": "a", "value": float("nan")}],
    ],
)
async def test_what_a_plugin_sends_to_save_is_checked_in_full(session, test_workspace, writes):
    with pytest.raises(storage.StoreRefused):
        await _save(session, test_workspace.id, writes)
    assert await _rows(session) == {}


async def test_sealed_values_name_whose_they_are(session, test_workspace):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": "s", "value": "v", "secret": True}])
    opened = vault.unseal((await _rows(session))["s"].sealed)
    assert opened == {"for": [str(workspace_id), PLUGIN, "s"], "value": "v"}


def test_a_secret_is_masked_also_as_repr_and_json_write_it():
    """An error such as KeyError(value) shows a value with its line breaks, quotes and backslashes escaped."""
    secret = 'line one\nline "two" \\ and ção'
    for shown in (secret, str(KeyError(secret)), repr({"k": secret}), json.dumps({"k": secret}), json.dumps(secret, ensure_ascii=False)):
        masked = connections.mask(f"failed: {shown}", {"key": secret})
        assert "line" not in masked and "***" in masked, shown


async def test_a_call_gets_its_reads_answered_and_nothing_else(session, test_workspace):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": "a", "value": 1}])
    access = storage.Access(session, workspace_id, PLUGIN, writable=False)
    assert (await access.answer({"op": "entry", "key": "a"}))["entry"]["value"] == 1
    assert access.reads == 1 and access.opened == {} and access.writes == []


async def test_reads_and_saves_go_by_what_is_kept_now_not_by_rows_the_session_still_holds(session, test_workspace):
    """Whatever keeps the rows alive in the session as they were read, a value saved elsewhere since is what counts."""
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": "a", "value": 1}, {"op": "set", "key": "b", "value": 1}])
    # Held here on purpose: the session keeps these rows as they were read for as long as anything holds them.
    _held = (await session.scalars(select(PluginStoreEntry))).all()
    access = storage.Access(session, workspace_id, PLUGIN, writable=True)
    read = {key: (await access.answer({"op": "entry", "key": key}))["entry"]["version"] for key in ("a", "b")}
    # Saved elsewhere meanwhile: written past this session, which holds both rows as the call read them.
    await session.execute(
        update(PluginStoreEntry).values(value=2, version=uuid.uuid4().hex).execution_options(synchronize_session=False)
    )
    assert (await access.answer({"op": "entry", "key": "b"}))["entry"]["value"] == 2
    with pytest.raises(storage.StoreConflict):
        await storage.save(session, workspace_id, PLUGIN, [{"op": "set", "key": "a", "value": 3, "expect": read["a"]}])


async def test_an_encrypted_value_stays_out_of_messages_that_show_it_escaped(session, test_workspace):
    value = "line one\nline two"
    await _save(session, test_workspace.id, [{"op": "set", "key": "s", "value": value, "secret": True}])
    access = storage.Access(session, test_workspace.id, PLUGIN, writable=False)
    await access.answer({"op": "entry", "key": "s"})
    assert access.mask(str(KeyError(value))) == "'***'"


async def test_an_encrypted_value_saved_again_while_a_call_reads_it_stays_out_of_its_messages(session, test_workspace):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": "s", "value": "sk-first-1234", "secret": True}])
    access = storage.Access(session, workspace_id, PLUGIN, writable=False)
    await access.answer({"op": "entry", "key": "s"})
    await _save(session, workspace_id, [{"op": "set", "key": "s", "value": "sk-second-5678", "secret": True}])
    await access.answer({"op": "entry", "key": "s"})
    assert access.mask("read sk-first-1234, then sk-second-5678") == "read ***, then ***"


async def test_an_encrypted_value_read_again_and_again_is_kept_once(session, test_workspace):
    """Kept for masking messages, one copy for each value: a call reading one in a loop makes Securo keep no more."""
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": "s", "value": ["x" * 20] * 1000, "secret": True}])
    access = storage.Access(session, workspace_id, PLUGIN, writable=False)
    for _ in range(storage.MAX_READS):
        assert (await access.answer({"op": "entry", "key": "s"}))["entry"]["secret"] is True
    assert [key for key, _ in access.opened] == ["s"]
    # Past the limit the store closes to the call: the runner then shuts its socket.
    assert (await access.answer({"op": "entry", "key": "s"}))["closed"] is True


async def test_a_call_reads_only_so_much(session, test_workspace, monkeypatch):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": f"k{n}", "value": "x" * 100} for n in range(3)])
    monkeypatch.setattr(storage, "MAX_READ_BYTES", 250)
    access = storage.Access(session, workspace_id, PLUGIN, writable=False)
    assert len((await access.answer({"op": "list"}))["items"]) == 3
    assert "closed" in await access.answer({"op": "entry", "key": "k0"})


async def test_a_page_leaves_room_for_plain_values_only(session, test_workspace, monkeypatch):
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [
        {"op": "set", "key": "a", "value": "x" * 90, "secret": True},
        {"op": "set", "key": "b", "value": "y" * 90},
        {"op": "set", "key": "c", "value": "z" * 90},
    ])
    monkeypatch.setattr(storage, "MAX_PAGE", 100)
    access = storage.Access(session, workspace_id, PLUGIN, writable=False)
    page = await access.answer({"op": "list"})
    # The secret goes without its value, so it takes no room: the page ends after the first plain value.
    assert [(i["key"], i["secret"]) for i in page["items"]] == [("a", True), ("b", False)] and page["next"] == "b"
    assert [i["key"] for i in (await access.answer({"op": "list", "after": "b"}))["items"]] == ["c"]


async def test_a_page_counts_its_values_as_they_are_loaded(session, test_workspace, monkeypatch):
    """Saved bigger between the page's two reads: the page still ends within its room, and goes on after its last item."""
    workspace_id = test_workspace.id
    await _save(session, workspace_id, [{"op": "set", "key": key, "value": "x"} for key in ("a", "b", "c")])
    monkeypatch.setattr(storage, "MAX_PAGE", 100)
    access = storage.Access(session, workspace_id, PLUGIN, writable=False)
    real = session.execute
    statements: list[Any] = []

    async def grown_after_measuring(statement, *args, **kwargs):
        result = await real(statement, *args, **kwargs)
        statements.append(statement)
        if len(statements) == 1:
            grown = {"value": "y" * 60, "size": len(json.dumps("y" * 60))}
            await real(update(PluginStoreEntry).values(**grown).execution_options(synchronize_session=False))
        return result

    monkeypatch.setattr(session, "execute", grown_after_measuring)
    page = await access.answer({"op": "list"})
    assert [item["key"] for item in page["items"]] == ["a"] and page["next"] == "a"
    assert access.read_bytes == len(json.dumps("y" * 60))


async def test_a_malformed_write_is_refused_before_any_version_is_compared(session, test_workspace):
    workspace_id = test_workspace.id
    with pytest.raises(storage.StoreRefused):
        await _save(session, workspace_id, [{"op": "set", "key": "a", "value": 1, "expect": "stale"}, {"op": "move", "key": "b"}])
