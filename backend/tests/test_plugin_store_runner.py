"""A plugin's store in the runner (ADR 0118): its reads through the call's socket, and what it asks to save.

The backend's side, where the reads are answered and the writes saved, is in `test_plugin_store.py`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from plugin_runner import host, reads
from plugin_runner.main import create_app
from plugin_runner.reads import StoreLink
from plugin_runner.store import PluginFailed, Store
from tests.test_plugin_runner import COMMIT, TOKEN, _settings, request, settings, tarball

SOURCE = '''
import json, os, socket, sys

class Plugin:
    def read(self, params, context):
        return {"entry": context.store.entry(params["key"]), "page": context.store.list(params.get("prefix", ""))}

    def get(self, params, context):
        return context.store.get(params["key"], "none")

    def write(self, params, context):
        for key, value in params.get("set", {}).items():
            context.store.set(key, value, secret=key.startswith("s."))
        for key in params.get("delete", []):
            context.store.delete(key)
        return {"own": {key: context.store.entry(key) for key in [*params.get("set", {}), *params.get("delete", [])]}}

    def write_from(self, params, context):
        context.store.entry("plan")
        context.store.set("plan", 1)
        context.store.set("fresh", 2)
        context.store.set("told", 3, version=params["version"])
        context.store.set("plan", 4)
        return "ok"

    def twice(self, params, context):
        context.store.set("plan", 1, version="a" * 32)
        context.store.set("plan", 2, version="b" * 32)

    def write_then_fail(self, params, context):
        context.store.set("plan", 1)
        raise ValueError("changed my mind")

    def secret_then_fail(self, params, context):
        context.store.set("s.new", "fresh-secret-value-123", secret=True)
        print("set", "fresh-secret-value-123")
        raise ValueError("could not use fresh-secret-value-123")

    def secret_written_over(self, params, context):
        context.store.set("tok", "first-secret-value-1", secret=True)
        print("had", "first-secret-value-1")
        context.store.set("tok", "now plain")
        return "ok"

    def resave(self, params, context):
        for n in range(params["times"]):
            context.store.set("tok", ("" if params["same"] else f"{n:08}") + "k" * params["size"], secret=True)
        return "ok"

    def fill_then_fail(self, params, context):
        for n in range(params["n"]):
            context.store.set(f"s.{n}", f"{n:04}" + "f" * params["size"], secret=True)
        raise ValueError("the real reason")

    def tell_escaped(self, params, context):
        value = context.store.get("s.key")
        print(repr(value), json.dumps({"v": value}))
        raise KeyError(value)

    def flood_copies(self, params, context):
        sys.stderr.write(context.store.get("s.key") * params["times"])
        sys.stderr.flush()
        return "ok"

    def tell_copies(self, params, context):
        raise ValueError(context.store.get("s.key") * params["times"])

    def tell_long(self, params, context):
        raise ValueError("x" * 1990 + context.store.get("s.key"))

    def flood(self, params, context):
        sys.stderr.write("y" * (64 * 1024 - 10) + context.store.get("s.key"))
        sys.stderr.flush()
        return "ok"

    def tell_twice(self, params, context):
        first, second = context.store.get("s.key"), context.store.get("s.key")
        print("first", first, "then", second)
        return "ok"

    def odd(self, params, context):
        context.store.set("plan", float("nan"))

    def tell(self, params, context):
        secret = context.store.get("s.key")
        print("the key is", secret)
        raise ValueError(f"refused with {secret}")

    def twice_read(self, params, context):
        said = []
        for _ in range(2):
            try:
                context.store.get("plan")
            except Exception as exc:
                said.append(str(exc))
        return said

    def leak_later(self, params, context):
        secret = context.store.get("s.key")
        context.store.set("s.new", "fresh-secret-value-123", secret=True)
        print("a" * 100 + secret + "b" * 1990 + " fresh-secret-value-123", file=sys.stderr)
        return "ok"

    def shout(self, params, context):
        fd = int(__import__("sys").argv[3])
        os.write(fd, b"x" * 9000 + b"\\n")
        return context.store.get("plan")

    def garbage(self, params, context):
        fd = int(__import__("sys").argv[3])
        stream = socket.socket(fileno=os.dup(fd)).makefile("rwb")
        stream.write(b"not json\\n")
        stream.flush()
        return stream.readline().decode()

plugin = Plugin()
'''


class Backend:
    """Answers reads as the backend would, from a dict, and notes what it was asked."""

    def __init__(self, kept: dict[str, Any] | None = None) -> None:
        self.kept = kept or {}
        self.asked: list[Any] = []

    async def answer(self, question: Any) -> dict[str, Any]:
        self.asked.append(question)
        if question.get("op") == "entry":
            found = self.kept.get(question["key"])
            return {"entry": found}
        if question.get("op") == "list":
            items = [
                {"key": key, "value": None if found.get("secret") else found["value"], "version": found["version"],
                 "secret": bool(found.get("secret"))}
                for key, found in sorted(self.kept.items()) if key.startswith(question.get("prefix", ""))
            ]
            return {"items": items, "next": None}
        return {"error": "not a store request"}


@pytest.fixture
async def runner(tmp_path):
    store = Store(settings(tmp_path))
    archive = tarball({"echo_plugin.py": SOURCE})
    await store.install(request(archive), archive)
    return store


async def _call(runner: Store, method: str, params: dict | None = None, *, backend: Backend | None = None, writable=False):
    link = StoreLink((backend or Backend()).answer, writable)
    result = await runner.call("acme/echo", method, params or {}, link=link)
    return result, link


async def test_a_call_reads_its_store_through_the_runner(runner):
    backend = Backend({"plan": {"value": {"goal": 10}, "version": "v1"}, "note": {"value": "hi", "version": "v2"}})
    result, link = await _call(runner, "read", {"key": "plan"}, backend=backend)
    assert result["entry"] == {"value": {"goal": 10}, "version": "v1"}
    assert [item["key"] for item in result["page"]["items"]] == ["note", "plan"]
    assert backend.asked == [{"op": "entry", "key": "plan"}, {"op": "list", "prefix": "", "after": None, "limit": 100, "reverse": False}]
    assert link.writes == []
    assert (await _call(runner, "get", {"key": "gone"}))[0] == "none"


async def test_what_a_call_writes_comes_back_with_its_answer_and_it_reads_it_itself(runner):
    backend = Backend({"old": {"value": 1, "version": "v1"}})
    result, link = await _call(runner, "write", {"set": {"plan": {"goal": 5}, "s.key": "abcd1234"}, "delete": ["old"]}, backend=backend, writable=True)
    # Nothing was asked of Securo: the call reads its own writes.
    assert backend.asked == []
    assert result["own"] == {
        "plan": {"value": {"goal": 5}, "version": None},
        "s.key": {"value": "abcd1234", "version": None, "secret": True},
        "old": None,
    }
    assert link.writes == [
        {"op": "set", "key": "plan", "value": {"goal": 5}, "secret": False},
        {"op": "set", "key": "s.key", "value": "abcd1234", "secret": True},
        {"op": "delete", "key": "old"},
    ]


async def test_a_write_saves_from_the_version_the_call_read_and_a_key_once(runner):
    backend = Backend({"plan": {"value": 0, "version": "v1"}})
    _, link = await _call(runner, "write_from", {"version": None}, backend=backend, writable=True)
    assert link.writes == [
        # Read as v1, written twice: saved once, from v1.
        {"op": "set", "key": "plan", "value": 4, "secret": False, "expect": "v1"},
        # Never read: whatever is kept is replaced.
        {"op": "set", "key": "fresh", "value": 2, "secret": False},
        # Told: only while nothing is kept.
        {"op": "set", "key": "told", "value": 3, "secret": False, "expect": None},
    ]
    with pytest.raises(PluginFailed) as raised:
        await _call(runner, "twice", writable=True)
    assert raised.value.kind == "ValueError" and "another version" in raised.value.message


async def test_only_a_writable_call_writes_and_a_failed_call_saves_nothing(runner):
    with pytest.raises(PluginFailed) as refused:
        await _call(runner, "write", {"set": {"plan": 1}})
    assert refused.value.kind == "PermissionError"
    link = StoreLink(Backend().answer, writable=True)
    with pytest.raises(PluginFailed, match="changed my mind"):
        await runner.call("acme/echo", "write_then_fail", {}, link=link)
    assert link.writes == []
    with pytest.raises(PluginFailed) as odd:
        await _call(runner, "odd", writable=True)
    assert odd.value.kind == "ValueError"


async def test_a_call_without_a_store_has_none(runner):
    with pytest.raises(PluginFailed) as raised:
        await runner.call("acme/echo", "get", {"key": "plan"})
    assert (raised.value.kind, raised.value.message) == ("StoreError", "this call has no store")


async def test_what_the_store_refuses_is_the_plugins_error(runner):
    async def refuse(question):
        return {"error": "a call reads its store at most 1000 times"}

    with pytest.raises(PluginFailed) as raised:
        await runner.call("acme/echo", "get", {"key": "plan"}, link=StoreLink(refuse))
    assert (raised.value.kind, raised.value.message) == ("StoreError", "a call reads its store at most 1000 times")


async def test_a_question_too_long_or_not_json_gets_no_further(runner):
    backend = Backend({"plan": {"value": 1, "version": "v"}})
    with pytest.raises(PluginFailed) as raised:
        await _call(runner, "shout", backend=backend)
    assert raised.value.kind == "StoreError" and "can't be reached" in raised.value.message
    answer, _ = await _call(runner, "garbage", backend=backend)
    assert json.loads(answer) == {"error": "not a store request"}
    assert backend.asked == []


async def test_encrypted_values_stay_out_of_the_runners_log_and_its_failure_messages(runner, caplog):
    backend = Backend({"s.key": {"value": "sk-live-0123456789", "version": "v", "secret": True}})
    with caplog.at_level(logging.INFO, logger="plugin_runner"), pytest.raises(PluginFailed) as failed:
        await _call(runner, "tell", backend=backend)
    assert "the key is ***" in caplog.text and failed.value.message == "refused with ***"
    assert "sk-live-0123456789" not in caplog.text


async def test_a_call_that_fails_after_setting_a_secret_keeps_it_out_of_its_log_and_its_message(runner, caplog):
    link = StoreLink(Backend().answer, True)
    with caplog.at_level(logging.INFO, logger="plugin_runner"), pytest.raises(PluginFailed) as failed:
        await runner.call("acme/echo", "secret_then_fail", {}, link=link)
    assert "set ***" in caplog.text and failed.value.message == "could not use ***"
    assert "fresh-secret" not in caplog.text and link.writes == []


async def test_an_encrypted_value_saved_again_during_a_call_stays_out_of_its_log_both_times(runner, caplog):
    class SavedAgain(Backend):
        async def answer(self, question):
            found = await super().answer(question)
            self.kept["s.key"] = {"value": "sk-second-5678", "version": "v2", "secret": True}
            return found

    backend = SavedAgain({"s.key": {"value": "sk-first-1234", "version": "v1", "secret": True}})
    with caplog.at_level(logging.INFO, logger="plugin_runner"):
        await _call(runner, "tell_twice", backend=backend)
    assert "first *** then ***" in caplog.text


async def test_a_secret_written_over_in_the_same_call_stays_out_of_its_log(runner, caplog):
    with caplog.at_level(logging.INFO, logger="plugin_runner"):
        _, link = await _call(runner, "secret_written_over", writable=True)
    assert "had ***" in caplog.text and "first-secret" not in caplog.text
    assert link.writes == [{"op": "set", "key": "tok", "value": "now plain", "secret": False}]


async def test_a_call_that_saves_a_secret_again_and_again_still_answers(runner):
    """What it named for masking stays small: the same value once, a new one each time only up to a limit."""
    for same in (True, False):
        result, link = await _call(runner, "resave", {"times": 70, "size": 250_000, "same": same}, writable=True)
        assert result == "ok" and len(link.writes) == 1


async def test_a_call_that_fails_after_setting_many_secrets_still_says_why(runner):
    with pytest.raises(PluginFailed) as failed:
        await _call(runner, "fill_then_fail", {"n": 80, "size": 250_000}, writable=True)
    assert failed.value.message == "the real reason"


async def test_a_message_and_a_log_are_masked_before_they_are_cut(runner, caplog):
    backend = Backend({"s.key": {"value": "sk-live-0123456789", "version": "v", "secret": True}})
    with pytest.raises(PluginFailed) as failed:
        await _call(runner, "tell_long", backend=backend)
    assert failed.value.message == "x" * 1990 + "***"
    # The secret ends right at the 64 KB the runner keeps of a log.
    with caplog.at_level(logging.INFO, logger="plugin_runner"):
        await _call(runner, "flood", backend=backend)
    assert caplog.text.rstrip().endswith("y***") and "sk-live" not in caplog.text


async def test_an_encrypted_value_stays_out_also_as_repr_and_json_write_it(runner, caplog):
    value = 'line one\nline "two" \\ and \'three\''
    backend = Backend({"s.key": {"value": value, "version": "v", "secret": True}})
    with caplog.at_level(logging.INFO, logger="plugin_runner"), pytest.raises(PluginFailed) as failed:
        await _call(runner, "tell_escaped", backend=backend)
    for shown in (caplog.text, failed.value.message):
        assert "line" not in shown and "three" not in shown and "***" in shown


def test_a_call_names_at_most_so_many_values_for_the_runner_to_mask():
    """A call that writes over one encrypted value again and again names few of them: the runner masks each in the log."""
    store = host.Store(None, True)
    for n in range(host.MASK_VALUES + 500):
        store.set("k", f"value-{n:05}", secret=True)
    assert len(store.secrets(failed=False)) == host.MASK_VALUES
    assert len(store.secrets(failed=True)) == host.MASK_VALUES
    # Its own failure's message, masked in the call, goes by all it had.
    assert len(store.known()) == host.MASK_VALUES + 500 and "value-01200" in store.known()


async def test_a_log_too_costly_to_mask_is_left_out_not_shown(runner, caplog, monkeypatch):
    monkeypatch.setattr("plugin_runner.store.MASK_BUDGET", 100)
    backend = Backend({"s.key": {"value": "sk-live-0123456789", "version": "v", "secret": True}})
    with caplog.at_level(logging.INFO, logger="plugin_runner"):
        await _call(runner, "leak_later", backend=backend, writable=True)
    assert "left out: too many encrypted values" in caplog.text
    assert "6789" not in caplog.text and "fresh-secret" not in caplog.text


async def test_half_a_value_at_an_edge_cut_before_masking_goes_too(runner, caplog):
    """The sandbox keeps a log's last 64 KB: masked, then the edge that cut may have split. A failure's message is
    masked whole in the call before it is cut."""
    value = "".join(f"{n:04}" for n in range(500))  # 2,000 characters, no four of them twice
    backend = Backend({"s.key": {"value": value, "version": "v", "secret": True}})
    with caplog.at_level(logging.INFO, logger="plugin_runner"):
        await _call(runner, "flood_copies", {"times": 40}, backend=backend)
    with pytest.raises(PluginFailed) as failed:
        await _call(runner, "tell_copies", {"times": 600}, backend=backend)
    for shown in (caplog.text, failed.value.message):
        assert not any(value[n : n + 12] in shown for n in range(0, len(value) - 12, 4))


async def test_a_store_closed_to_the_call_answers_no_more(runner):
    asked = []

    async def close(question):
        asked.append(question)
        return {"error": "a call reads its store at most 1000 times and 40 MB", "closed": True}

    said = await runner.call("acme/echo", "twice_read", {}, link=StoreLink(close))
    assert said == ["a call reads its store at most 1000 times and 40 MB", "the store can't be reached any more"]
    assert len(asked) == 1


async def test_the_log_is_masked_whole_before_it_is_cut_and_secrets_the_call_sets_too(runner, caplog):
    backend = Backend({"s.key": {"value": "sk-live-0123456789", "version": "v", "secret": True}})
    with caplog.at_level(logging.INFO, logger="plugin_runner"):
        await _call(runner, "leak_later", backend=backend, writable=True)
    assert "6789" not in caplog.text and "fresh-secret" not in caplog.text
    assert "bbbb" in caplog.text


async def test_the_socket_is_closed_once_the_call_is_over(runner, monkeypatch):
    from plugin_runner import sandbox

    channels: list[sandbox.Channel] = []
    original = sandbox.Channel.__init__

    def keep(self, answer):
        original(self, answer)
        channels.append(self)

    monkeypatch.setattr(sandbox.Channel, "__init__", keep)
    await _call(runner, "get", {"key": "plan"})
    (channel,) = channels
    assert channel._ours.fileno() == -1 and channel._theirs.fileno() == -1


# Over HTTP: the runner asks the backend, which answers in its next request ------------


async def test_the_runner_hands_each_read_to_the_backend_and_then_the_reply(tmp_path):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(settings(tmp_path))), base_url="http://runner")
    auth = {"Authorization": f"Bearer {TOKEN}"}
    archive = tarball({"echo_plugin.py": SOURCE})
    metadata = {"commit": COMMIT, "sha256": hashlib.sha256(archive).hexdigest(), "entrypoint": "echo_plugin:plugin", "hosts": []}
    await client.put("/plugins/acme/echo", headers=auth, data={"metadata": json.dumps(metadata)}, files={"archive": ("p", archive)})

    call = {"method": "read", "params": {"key": "plan"}, "store": {"writable": False}}
    first = (await client.post("/plugins/acme/echo/call", headers=auth, json=call)).json()
    assert first["read"] == {"op": "entry", "key": "plan"} and first["call"]
    # Only the backend has the token.
    assert (await client.post(f"/calls/{first['call']}", json={"answer": {"entry": None}})).status_code == 401
    second = (await client.post(f"/calls/{first['call']}", headers=auth, json={"answer": {"entry": None}})).json()
    assert second["read"]["op"] == "list" and second["call"] == first["call"]
    done = (await client.post(f"/calls/{first['call']}", headers=auth, json={"answer": {"items": [], "next": None}})).json()
    assert done == {"ok": True, "result": {"entry": None, "page": {"items": [], "next": None}}}
    # Answered, it is gone.
    assert (await client.post(f"/calls/{first['call']}", headers=auth, json={"answer": {}})).status_code == 404

    writing = {"method": "write", "params": {"set": {"plan": 2}}, "store": {"writable": True}}
    assert (await client.post("/plugins/acme/echo/call", headers=auth, json=writing)).json()["writes"] == [
        {"op": "set", "key": "plan", "value": 2, "secret": False}
    ]
    # Without a store the call has none, and asks nothing.
    plain = (await client.post("/plugins/acme/echo/call", headers=auth, json={"method": "get", "params": {"key": "x"}})).json()
    assert plain["ok"] is False and plain["error"]["type"] == "StoreError"


async def test_a_call_the_backend_never_answers_ends_in_its_own_time(tmp_path, monkeypatch):
    monkeypatch.setattr(reads, "UNCLAIMED", 0.1)
    app = create_app(settings(tmp_path, call_timeout=2))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runner")
    auth = {"Authorization": f"Bearer {TOKEN}"}
    archive = tarball({"echo_plugin.py": SOURCE})
    metadata = {"commit": COMMIT, "sha256": hashlib.sha256(archive).hexdigest(), "entrypoint": "echo_plugin:plugin", "hosts": []}
    await client.put("/plugins/acme/echo", headers=auth, data={"metadata": json.dumps(metadata)}, files={"archive": ("p", archive)})
    asked = (await client.post("/plugins/acme/echo/call", headers=auth, json={"method": "get", "params": {"key": "k"}, "store": {}})).json()
    assert "read" in asked
    await asyncio.sleep(3)
    # The plugin was stopped at its time, and then the call forgotten: its place is free for the next.
    assert (await client.post(f"/calls/{asked['call']}", headers=auth, json={"answer": {"entry": None}})).status_code == 404
    again = (await client.post("/plugins/acme/echo/call", headers=auth, json={"method": "get", "params": {"key": "k"}, "store": {}})).json()
    assert "read" in again


async def test_the_backends_client_answers_the_reads_and_takes_the_writes(tmp_path):
    from app.plugins import runner as client_module

    class Access:
        def __init__(self, writable):
            self.writable, self.writes, self.asked = writable, [], []

        async def answer(self, question):
            self.asked.append(question)
            return {"entry": {"value": 7, "version": "v"}} if question["op"] == "entry" else {"items": [], "next": None}

    transport = httpx.ASGITransport(app=create_app(settings(tmp_path)))
    archive = tarball({"echo_plugin.py": SOURCE})
    with patch("app.plugins.runner.get_settings", return_value=_settings(url="http://runner")):
        async with client_module.RunnerClient(transport=transport) as client:
            await client.install(
                "acme/echo", commit=COMMIT, sha256=hashlib.sha256(archive).hexdigest(), archive=archive,
                entrypoint="echo_plugin:plugin", lockfile=None, hosts=[],
            )
            reading = Access(writable=False)
            assert (await client.call("acme/echo", "read", {"key": "plan"}, store=reading))["entry"]["value"] == 7
            assert [q["op"] for q in reading.asked] == ["entry", "list"]
            writing = Access(writable=True)
            await client.call("acme/echo", "write", {"set": {"plan": 8}}, store=writing)
            assert writing.writes == [{"op": "set", "key": "plan", "value": 8, "secret": False}]


async def test_a_read_the_backend_fails_to_answer_stops_the_plugin_at_once(tmp_path):
    from app.plugins import runner as client_module

    class Broken:
        writable, writes = False, []

        async def answer(self, question):
            raise RuntimeError("the database went away")

    transport = httpx.ASGITransport(app=create_app(settings(tmp_path, call_timeout=30)))
    archive = tarball({"echo_plugin.py": SOURCE})
    with patch("app.plugins.runner.get_settings", return_value=_settings(url="http://runner")):
        async with client_module.RunnerClient(transport=transport) as client:
            await client.install(
                "acme/echo", commit=COMMIT, sha256=hashlib.sha256(archive).hexdigest(), archive=archive,
                entrypoint="echo_plugin:plugin", lockfile=None, hosts=[],
            )
            with pytest.raises(RuntimeError, match="went away"):
                await client.call("acme/echo", "get", {"key": "plan"}, store=Broken())
            # The plugin was told and stopped: the next call has its place at once, not after 30 seconds.
            class Fine:
                writable, writes = False, []

                async def answer(self, question):
                    return await Backend({"plan": {"value": 1, "version": "v"}}).answer(question)

            assert await asyncio.wait_for(client.call("acme/echo", "get", {"key": "plan"}, store=Fine(), timeout=5), 10) == 1


async def test_the_backends_client_refuses_writes_from_a_call_that_may_not_write(tmp_path):
    """The runner and the plugin's process are trusted no further than the backend's own `writable`."""
    from app.plugins import runner as client_module

    def forged(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": None, "writes": [{"op": "set", "key": "k", "value": 1}]})

    class Access:
        writable, writes = False, []

        async def answer(self, question):
            return {}

    with patch("app.plugins.runner.get_settings", return_value=_settings(url="http://runner")):
        async with client_module.RunnerClient(transport=httpx.MockTransport(forged)) as client:
            for store in (Access(), None):
                with pytest.raises(client_module.PluginCallFailed) as raised:
                    await client.call("acme/echo", "view", store=store)
                assert raised.value.kind == "StoreError"
