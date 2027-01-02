"""Actions: what a widget has its plugin's code work out (ADR 0116), from the manifest to what people read when it fails.

The plugin is the example in `examples/plugins/price-check`, on the real runner.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisDown
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import runner
from app.plugins.manifest import parse_manifest
from app.services import plugin_action_service
from tests import test_code_plugins as code_plugins
from tests.test_code_plugins import PLUGIN, REPO, V1, V2
from tests.test_custom_widgets import _install
from tests.test_plugin_logos import _package

catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
ids = code_plugins.ids

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "plugins" / "price-check"
URL = f"/api/plugins/{PLUGIN}/actions/check"
CHECK = {"key": "check", "name": "Check", "inputs": ["accounts"]}


def _manifest(**changes: Any) -> dict[str, Any]:
    return {
        **json.loads((EXAMPLE / "securo-plugin.json").read_text()),
        "id": PLUGIN, "repository": REPO, "min_securo_version": "0.1.0", **changes,
    }


@pytest.fixture
async def installed(client, auth_headers, catalog, plugin_runner):
    catalog.manifests[V1] = _manifest()
    catalog.archives[V1] = _package({path.name: path.read_bytes() for path in EXAMPLE.iterdir() if path.is_file()})
    await _install(client, auth_headers)
    return catalog


@pytest.fixture
def click(client, auth_headers):
    async def run(args: Any = None, *, headers: dict | None = None, commit: str = V1, url: str = URL, **more: Any):
        return await client.post(url, json={"args": args, "commit": commit}, headers={**(headers or auth_headers), **more})

    return run


class Plugin:
    """Stands in for the plugin's code: what it answers or raises, and what it was called with."""

    def __init__(self) -> None:
        self.answer: Any = "fine"
        self.error: Exception | None = None
        self.meanwhile: Callable[[], Any] | None = None
        self.calls: list[dict[str, Any]] = []


@pytest.fixture
def plugin(installed, plugin_runner, monkeypatch) -> Plugin:
    stand_in = Plugin()

    async def call(self, plugin_id, method, params=None, **more):
        stand_in.calls.append({"plugin": plugin_id, "method": method, "params": params, **more})
        if stand_in.meanwhile:
            await stand_in.meanwhile()
        if stand_in.error:
            raise stand_in.error
        return stand_in.answer

    monkeypatch.setattr(plugin_runner, "call", call)
    return stand_in


def _problem(response) -> tuple[int, str]:
    return response.status_code, response.json()["detail"]["code"].removeprefix("plugin_action_")


# --- The manifest and the install dialog ------------------------------------------


def test_the_example_declares_its_action():
    (action,) = parse_manifest(json.loads((EXAMPLE / "securo-plugin.json").read_text())).actions
    assert (action.key, action.inputs) == ("check", ["accounts"])


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"actions": [CHECK, CHECK]}, "keys must be unique"),
        ({"actions": [{**CHECK, "inputs": ["accounts", "accounts"]}]}, "inputs must be unique"),
        ({"actions": [{**CHECK, "inputs": ["goals"]}]}, "input goals needs goals:read"),
        # An action has no period.
        ({"actions": [{**CHECK, "inputs": ["transactions"]}]}, "inputs"),
        ({"actions": [{**CHECK, "key": "Not a key"}]}, "key"),
        ({"actions": [{"key": "check"}]}, "name"),
        ({"actions": [{**CHECK, "writes": True}]}, "Extra inputs"),
        ({"actions": [{**CHECK, "key": f"a{n}"} for n in range(21)]}, "at most 20"),
        ({"view_scripts": {}}, "add view_scripts"),
    ],
)
def test_an_action_is_declared_in_full_by_a_plugin_with_a_script(changes, message):
    with pytest.raises(ValidationError, match=message):
        parse_manifest(_manifest(**changes))


def test_a_write_scope_covers_what_an_action_reads():
    parse_manifest(_manifest(api_scopes=[{"scope": "accounts:write", "purpose": "x"}]))


def test_only_a_plugin_with_actions_is_kept_with_the_field():
    """An older Securo refuses a kept manifest with `actions`: going back to one must not cost every other plugin."""
    assert "actions" in parse_manifest(_manifest()).model_dump(mode="json")
    assert "actions" not in parse_manifest(_manifest(actions=[])).model_dump(mode="json")


async def test_the_owner_reads_what_the_widgets_send_to_the_server(client, auth_headers, installed):
    async def plan(action: str) -> dict:
        answer = await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": action}, headers=auth_headers)
        return answer.json()["code"]

    removing = await plan("remove")
    assert (removing["actions"], removing["new_actions"]) == ([], [])
    installed.publish(V2, lambda m: m.update(version="1.1.0", actions=[*m["actions"], {"key": "plan", "name": "Plan"}]))
    updating = await plan("update")
    assert [a["key"] for a in updating["actions"]] == ["check", "plan"] and updating["new_actions"] == ["plan"]
    assert updating["actions"][1]["name"] == {"en": "Plan"}


# --- Running one -------------------------------------------------------------------


@pytest.fixture
async def account(client, auth_headers) -> str:
    """The id of an account that holds 1,000.00."""
    made = await client.post(
        "/api/accounts", headers=auth_headers, json={"name": "Everyday", "type": "checking", "balance": "1000.00", "currency": "EUR"},
    )
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def test_the_example_answers_from_what_the_account_holds_at_the_click(
    client, installed, click, account, auth_headers, viewer_auth_headers
):
    sent = {"account": account, "price": 250.1}
    answer = await click(sent)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"result": {"account": "Everyday", "currency": "EUR", "price": "250.10", "left": "749.90"}}
    spent = {"account_id": account, "description": "Shoes", "amount": "900.00", "date": "2026-01-10", "type": "debit", "currency": "EUR"}
    assert (await client.post("/api/transactions", headers=auth_headers, json=spent)).status_code == 201
    # A viewer calculates too.
    assert (await click(sent, headers=viewer_auth_headers)).json()["result"]["left"] == "-150.10"

    for bad in ({"price": 0}, {"price": "NaN"}, {"price": None}, {"price": "1e999999"}):
        refused = await click({**sent, **bad})
        assert _problem(refused) == (422, "refused")
        # In the language of who clicked.
        assert refused.json()["detail"]["message"] == "Digite um preço acima de zero."
    # What a browser sends can be anything: a crash, and nothing of it is shown.
    assert _problem(await click(["surprise"])) == (422, "failed")


@pytest.fixture
def request_session(monkeypatch) -> list:
    """The database session of the request an action runs in, once it has looked the plugin up."""
    found: list = []
    declared = plugin_action_service._declared

    async def watched(session, *args, **kwargs):
        found[:] = [session]
        return await declared(session, *args, **kwargs)

    monkeypatch.setattr(plugin_action_service, "_declared", watched)
    return found


async def test_no_database_connection_is_held_while_redis_is_asked(plugin, click, request_session, monkeypatch):
    seen = []
    real = plugin_action_service.redis_client.get_redis

    async def watched():
        seen.append(request_session[0].in_transaction())
        return await real()

    monkeypatch.setattr(plugin_action_service.redis_client, "get_redis", watched)
    assert (await click()).status_code == 200
    assert seen == [False]


async def test_what_an_action_gets(plugin, click, test_user, test_workspace, session, request_session):
    test_user.preferences = {"language": "pt-BR"}
    await session.commit()
    # Many may wait for one plugin, so none holds a database connection meanwhile.
    waiting_in_transaction: list[bool] = []

    async def look():
        waiting_in_transaction.append(request_session[0].in_transaction())

    plugin.meanwhile = look
    assert (await click({"price": 5})).json() == {"result": "fine"}
    (call,) = plugin.calls
    params = call.pop("params")
    # It reads its plugin's store, and saves nothing to it (ADR 0118).
    assert call.pop("store").writable is False
    assert call == {
        "plugin": PLUGIN, "method": "action", "commit": V1, "queue": "actions", "timeout": plugin_action_service.TIMEOUT,
        "securo": {"workspace_id": str(test_workspace.id), "action": "check"},
    }
    assert set(params) == {"action", "args", "today", "currency", "lang", "data"}
    assert (params["action"], params["args"], params["lang"]) == ("check", {"price": 5}, "pt-BR")
    assert set(params["data"]) == {"accounts"}
    assert waiting_in_transaction == [False]


async def test_who_may_run_one(plugin, client, click, auth_headers, other_workspace_headers, monkeypatch):
    assert (await client.post(URL, json={"commit": V1})).status_code == 401
    made = await client.post("/api/access-tokens", headers=auth_headers, json={"name": "Reader", "scopes": ["reports:read"]})
    assert (await click(headers={"Authorization": f"Bearer {made.json()['token']}"})).status_code == 403
    # Someone else's workspace, and one of their own that hasn't got the plugin.
    assert (await click(headers=other_workspace_headers["stranger"])).status_code == 404
    assert _problem(await click(headers=other_workspace_headers["without"])) == (404, "gone")
    monkeypatch.setenv("PLUGINS_ENABLED", "false")
    assert (await click()).status_code == 404
    assert plugin.calls == []


@pytest.fixture
async def other_workspace_headers(client, auth_headers, test_workspace, session) -> dict[str, dict]:
    made = await client.post("/api/workspaces", headers=auth_headers, json={"name": "Without", "kind": "personal"})
    assert made.status_code in (200, 201), made.text
    return {
        "without": {**auth_headers, "X-Workspace-Id": made.json()["id"]},
        "stranger": {**auth_headers, "X-Workspace-Id": str(uuid.uuid4())},
    }


@pytest.mark.parametrize(
    ("commit", "url", "problem"),
    [
        (V2, URL, (409, "updated")),
        (V1, URL.replace("check", "other"), (422, "failed")),
        (V1, URL.replace(PLUGIN, "acme/missing"), (404, "gone")),
    ],
)
async def test_only_a_declared_action_of_the_open_release_runs(plugin, click, commit, url, problem):
    assert _problem(await click(commit=commit, url=url)) == problem
    assert plugin.calls == []


CHANGES = {
    "updated": update(WorkspacePlugin).values(commit=V2),
    "switched off": update(WorkspacePlugin).values(enabled=False),
    "removed": delete(WorkspacePlugin),
}


@pytest.mark.parametrize("when", ["before", "meanwhile"])
@pytest.mark.parametrize(("change", "problem"), [("updated", (409, "updated")), ("switched off", (404, "gone")), ("removed", (404, "gone"))])
async def test_a_plugin_that_changed_gives_no_answer(plugin, click, session, change, problem, when):
    async def happen():
        await session.execute(CHANGES[change])
        await session.commit()

    if when == "before":
        await happen()
    else:
        plugin.meanwhile = happen
    assert _problem(await click()) == problem
    assert len(plugin.calls) == (0 if when == "before" else 1)


@pytest.mark.parametrize("removed", [False, True])
async def test_code_the_runner_lost_is_put_back_unless_the_plugin_is_gone(
    plugin_runner, installed, click, session, account, monkeypatch, removed
):
    async with plugin_runner() as client:
        await client.remove(PLUGIN)
    call, lost = plugin_runner.call, []

    async def watched(self, *args, **kwargs):
        try:
            return await call(self, *args, **kwargs)
        except runner.RunnerRefused:
            lost.append(1)
            if removed:
                await session.execute(CHANGES["removed"])
                await session.commit()
            raise

    monkeypatch.setattr(plugin_runner, "call", watched)
    answer = await click({"account": account, "price": 1})
    async with plugin_runner() as client:
        there = [p.id for p in await client.installed()]
    assert lost == [1]
    if removed:
        assert _problem(answer) == (404, "gone") and there == []
    else:
        assert answer.status_code == 200 and there == [PLUGIN]


async def test_putting_lost_code_back_counts_towards_the_actions_seconds(plugin_runner, installed, click, monkeypatch):
    async with plugin_runner() as client:
        await client.remove(PLUGIN)
    monkeypatch.setattr(plugin_action_service, "TIMEOUT", 1)

    async def slowly(session, record):
        await asyncio.sleep(5)
        return True

    monkeypatch.setattr("app.plugins.connections._reinstall", slowly)
    started = time.monotonic()
    assert _problem(await click({"price": 1})) == (503, "slow")
    assert time.monotonic() - started < 3


async def test_no_second_try_when_the_first_took_all_the_time(plugin, plugin_runner, click, monkeypatch):
    monkeypatch.setattr(plugin_action_service, "TIMEOUT", 1)
    tried = []

    async def lost_late(self, *args, **kwargs):
        tried.append(1)
        await asyncio.sleep(1.1)
        raise runner.RunnerRefused("not installed", 404)

    async def never(session, record):
        raise AssertionError("no time was left to put it back")

    monkeypatch.setattr(plugin_runner, "call", lost_late)
    monkeypatch.setattr("app.plugins.connections._reinstall", never)
    assert _problem(await click()) == (503, "slow") and tried == [1]


async def test_the_second_try_may_take_its_folders_time_beyond_the_seconds(plugin, plugin_runner, click, monkeypatch):
    # The runner stops the plugin at the seconds left, then deletes its folder before it answers.
    monkeypatch.setattr(plugin_action_service, "TIMEOUT", 3)
    call = plugin_runner.call

    async def lost_first(self, *args, **kwargs):
        if not plugin.calls:
            plugin.calls.append({})
            raise runner.RunnerRefused("not installed", 404)
        await asyncio.sleep(3.5)
        return await call(self, *args, **kwargs)

    async def quickly(session, record):
        return True

    monkeypatch.setattr(plugin_runner, "call", lost_first)
    monkeypatch.setattr("app.plugins.connections._reinstall", quickly)
    assert (await click()).status_code == 200


async def test_the_call_after_putting_code_back_gets_only_the_seconds_left(plugin, plugin_runner, click, monkeypatch, request_session):
    call = plugin_runner.call

    async def lost_first(self, *args, **kwargs):
        if not plugin.calls:
            plugin.calls.append({})
            raise runner.RunnerRefused("not installed", 404)
        # No connection held while the plugin works, also after putting its code back.
        assert not request_session[0].in_transaction()
        return await call(self, *args, **kwargs)

    async def slowly(session, record):
        await session.scalar(select(WorkspacePlugin.id))  # as the real one asks first
        await asyncio.sleep(1.2)
        return True

    monkeypatch.setattr(plugin_runner, "call", lost_first)
    monkeypatch.setattr("app.plugins.connections._reinstall", slowly)
    assert (await click()).status_code == 200
    assert plugin.calls[-1]["timeout"] < plugin_action_service.TIMEOUT


# --- Limits ------------------------------------------------------------------------


async def test_what_goes_in_and_out_has_a_size(plugin, click, client, auth_headers):
    most = plugin_action_service.MAX_ARGS - 2  # the quotes
    assert (await click("x" * most)).status_code == 200
    for sent in ("x" * (most + 1), "é" * (most // 2 + 1)):
        assert _problem(await click(sent)) == (422, "failed")
    for not_json in ('{"commit": "%s", "args": NaN}', r'{"commit": "%s", "args": "\ud800"}'):
        sent = await client.post(URL, content=not_json % V1, headers={**auth_headers, "Content-Type": "application/json"})
        assert _problem(sent) == (422, "failed")
    # As it travels: without the spaces Python would put in.
    numbers = [1] * (plugin_action_service.MAX_ARGS // 2 - 1)
    assert (await click(numbers)).status_code == 200
    assert len(plugin.calls) == 2

    deep: list = []
    for _ in range(400):
        deep = [deep]
    for answer in ("x" * (plugin_action_service.MAX_ANSWER - 2), deep):
        plugin.answer = answer
        assert (await click()).json() == {"result": answer}
    plugin.answer = "x" * (plugin_action_service.MAX_ANSWER - 1)
    assert _problem(await click()) == (422, "failed")


class Line:
    """The few sorted set commands the count uses."""

    def __init__(self) -> None:
        self.sets: dict[str, dict[str, float]] = {}
        self.down = False

    def pipeline(self):
        line, todo = self, []

        class Pipe:
            def __getattr__(self, name):
                return lambda *args: todo.append((name, args))

            async def execute(self):
                if line.down:
                    raise RedisDown("down")
                return [getattr(line, name)(*args) for name, args in todo]

        return Pipe()

    def zremrangebyscore(self, key, low, high):
        kept = self.sets.setdefault(key, {})
        for member in [m for m, score in kept.items() if low <= score <= high]:
            del kept[member]

    def zadd(self, key, members):
        self.sets[key].update(members)

    def zcard(self, key):
        return len(self.sets[key])

    def expire(self, key, seconds):
        pass

    async def zrem(self, key, member):
        self.sets[key].pop(member)


@pytest.fixture
def line(monkeypatch) -> Line:
    fake = Line()

    async def get_redis():
        return fake

    monkeypatch.setattr(plugin_action_service.redis_client, "get_redis", get_redis)
    return fake


@pytest.mark.parametrize("ends", ["the code can't be put back", "putting it back takes too long"])
async def test_a_failed_second_try_holds_no_connection_while_the_action_is_let_go(
    plugin, plugin_runner, click, line, request_session, monkeypatch, ends
):
    monkeypatch.setattr(plugin_action_service, "TIMEOUT", 1)

    async def lost(self, *args, **kwargs):
        raise runner.RunnerRefused("not installed", 404)

    async def reinstall(session, record):
        await session.scalar(select(WorkspacePlugin.id))  # as the real one asks first
        if ends == "putting it back takes too long":
            await asyncio.sleep(2)
        return False

    held: list[bool] = []
    let_go = line.zrem

    async def zrem(key, member):
        held.append(request_session[0].in_transaction())
        await let_go(key, member)

    monkeypatch.setattr(plugin_runner, "call", lost)
    monkeypatch.setattr("app.plugins.connections._reinstall", reinstall)
    monkeypatch.setattr(line, "zrem", zrem)
    assert _problem(await click()) == ((503, "unavailable") if ends == "the code can't be put back" else (503, "slow"))
    assert held == [False]


async def test_a_rollback_that_fails_doesnt_replace_what_went_wrong(plugin, plugin_runner, click, monkeypatch):
    plugin.error = runner.RunnerTimedOut("no answer")

    async def refuses(self):
        raise RuntimeError("another operation is in progress")

    monkeypatch.setattr(AsyncSession, "rollback", refuses)
    assert _problem(await click()) == (503, "slow")


async def test_one_person_cant_fill_the_line_for_everybody(plugin, click, line, viewer_auth_headers, auth_headers):
    most = plugin_action_service.MAX_UNDER_WAY
    answers: list[tuple[int, str]] = []

    async def one_more():
        """Each click waits for the next one, until one is refused or the viewer's turn has come."""
        depth = len(plugin.calls)
        if depth == most:
            plugin.meanwhile = None
            answers.append(_problem(await click()))
            # Nobody else is held up by it.
            answers.append(((await click(headers=viewer_auth_headers)).status_code, "viewer"))
        else:
            await click()

    plugin.meanwhile = one_more
    assert (await click()).status_code == 200
    assert answers == [(429, "busy"), (200, "viewer")]
    # All of it is given back, also by those that failed.
    plugin.error = runner.PluginCallFailed("KeyError", "x")
    await click()
    assert [len(kept) for kept in line.sets.values()] == [0, 0]


async def test_a_count_left_behind_runs_out(plugin, click, line, monkeypatch):
    plugin.answer = "fine"
    await click()
    (kept,) = line.sets.values()
    kept.update({f"died{n}": plugin_action_service.time.time() + 20 for n in range(plugin_action_service.MAX_UNDER_WAY)})
    assert _problem(await click()) == (429, "busy")
    now = plugin_action_service.time.time()
    monkeypatch.setattr(plugin_action_service.time, "time", lambda: now + 21)
    assert (await click()).status_code == 200
    line.down = True
    assert _problem(await click()) == (503, "unavailable")


# --- What people read when it fails --------------------------------------------------


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (runner.PluginCallFailed("ValueError", "no such thing: SECRET-5150"), (422, "failed")),
        (runner.PluginCallFailed("Refused", "  "), (422, "failed")),
        # A plugin names its errors as it likes.
        (runner.PluginCallFailed("SECRET-5150\nWARNING a line of its own", "x"), (422, "failed")),
        (runner.PluginCallFailed("SandboxError", "SECRET-5150"), (422, "failed")),
        (runner.PluginCallFailed("Timeout", "timed out after 15s"), (503, "slow")),
        (runner.RunnerUnavailable("no route to SECRET-5150"), (503, "unavailable")),
        # The runner took it and never answered: slow, not out of reach.
        (runner.RunnerTimedOut("SECRET-5150 took too long"), (503, "slow")),
        (runner.RunnerRefused("SECRET-5150", 500), (503, "unavailable")),
    ],
)
async def test_a_crash_is_never_shown(plugin, click, error, problem, caplog):
    plugin.error = error
    with caplog.at_level(logging.INFO, logger=plugin_action_service.__name__):
        answer = await click("SECRET-5150")
    assert _problem(answer) == problem and "SECRET-5150" not in answer.text
    if isinstance(error, runner.PluginCallFailed):
        # Nor kept: an error of Python's may hold what was typed.
        assert "SECRET-5150" not in caplog.text and f"failed: {error.kind if error.kind.isidentifier() else 'Error'}" in caplog.text


async def test_what_the_plugin_refuses_is_shown_as_written(plugin, click):
    plugin.error = runner.PluginCallFailed("Refused", "Só até 100%. <b>x</b>" + "y" * 600)
    answer = await click()
    assert _problem(answer) == (422, "refused")
    assert answer.json()["detail"]["message"] == ("Só até 100%. <b>x</b>" + "y" * 600)[:500]


async def test_without_a_runner(plugin, click, monkeypatch):
    monkeypatch.setattr(runner, "configured", lambda: False)
    assert _problem(await click()) == (503, "unavailable")


async def test_opening_a_view_has_a_queue_of_its_own(plugin, client, auth_headers):
    plugin.answer = {"blocks": [{"type": "text", "text": "x"}]}
    period = {"start_date": "2026-01-01", "end_date": "2026-01-31"}
    url = f"/api/dashboard/plugins/{PLUGIN}/price-check"
    assert (await client.get(url, params=period, headers=auth_headers)).status_code == 200
    assert plugin.calls[0]["queue"] == "views"


async def test_a_view_that_waited_while_its_plugin_was_removed_doesnt_bring_it_back(
    plugin_runner, installed, client, auth_headers, session, monkeypatch
):
    call = plugin_runner.call

    waiting = [True]

    async def waited(self, *args, **kwargs):
        if not waiting:  # only the first call waits; a second one would be a reinstall's
            return await call(self, *args, **kwargs)
        waiting.clear()
        await session.execute(CHANGES["removed"], execution_options={"synchronize_session": False})
        await self.remove(PLUGIN)
        return await call(self, *args, **kwargs)

    monkeypatch.setattr(plugin_runner, "call", waited)
    period = {"start_date": "2026-01-01", "end_date": "2026-01-31"}
    url = f"/api/dashboard/plugins/{PLUGIN}/price-check"
    assert (await client.get(url, params=period, headers=auth_headers)).status_code == 503
    async with plugin_runner() as runs:
        assert await runs.installed() == []


async def test_the_examples_plain_version_lists_what_can_be_spent(installed, client, auth_headers, account):
    url = f"/api/dashboard/plugins/{PLUGIN}/price-check"
    period = {"start_date": "2026-01-01", "end_date": "2026-01-31"}
    (block,) = (await client.get(url, params=period, headers=auth_headers)).json()["view"]["blocks"]
    assert {"account": "Everyday", "balance": 1000.0, "currency": "EUR"} in block["rows"]
    assert {"id": account, "name": "Everyday", "currency": "EUR"} in block["custom"]["data"]["accounts"]
