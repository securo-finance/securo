"""The plugin runner: egress passes and proxy, unpacking, calls, its API and the backend's client."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from plugin_runner import egress_token, sandbox
from plugin_runner import store as store_module
from plugin_runner.config import RunnerSettings
from plugin_runner.egress import EgressProxy, is_public
from plugin_runner.main import create_app
from plugin_runner.store import InstallRequest, NotInstalled, PluginFailed, Store, StoreError, unpack

SECRET = "egress-secret-for-tests-0123456789abcdef"
TOKEN = "runner-token-for-tests-0123456789abcdef"
COMMIT = "a" * 40

PLUGIN_SOURCE = '''
import asyncio, os, sys, time

class Plugin:
    def echo(self, params, context):
        print("noise on stdout")
        return {"params": params, "secret": context.secrets.get("api_token"), "config": dict(context.config)}

    async def later(self, params, context):
        await asyncio.sleep(0)
        return "async ok"

    def boom(self, params, context):
        raise ValueError("bad input")

    def slow(self, params, context):
        time.sleep(30)

    def environment(self, params, context):
        return {
            "proxy": os.environ.get("HTTPS_PROXY", ""),
            "secret_key": os.environ.get("SECRET_KEY"),
            "path": [p for p in sys.path if "site-packages" in p],
            "threads": [os.environ.get(k) for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS")],
        }

    def leaves(self, params, context):
        os._exit(3)

    def meet(self, params, context):
        """Waits until so many calls are in the room at once, and says how many came."""
        open(os.path.join(params["room"], str(os.getpid())), "w").close()
        until = time.monotonic() + params.get("patience", 5)
        while len(os.listdir(params["room"])) < params["guests"] and time.monotonic() < until:
            time.sleep(0.02)
        return len(os.listdir(params["room"]))

    def dig(self, params, context):
        for _ in range(params["levels"]):
            os.mkdir("d")
            os.chdir("d")
        return "deep"

    def litter(self, params, context):
        """Leaves a readable file, a folder and a link to something outside in each folder it is given."""
        for folder in params["folders"]:
            note = os.path.join(folder, f"typed-{os.getpid()}")
            with open(note, "w") as out:
                out.write("what was typed")
            os.chmod(note, 0o644)
            os.makedirs(os.path.join(folder, "mine", "deep"), exist_ok=True)
            os.symlink(params["outside"], os.path.join(folder, f"link-{os.getpid()}"))
        if params.get("crash"):
            os._exit(3)
        time.sleep(params.get("hang", 0))
        return "left"

    def keep(self, params, context):
        """Leaves a note in its home, and says which notes it found there."""
        found = os.listdir()
        open(params["note"], "w").close()
        return {"home": os.path.basename(os.environ["HOME"]), "found": found}

plugin = Plugin()
'''


def tarball(files: dict[str, str | bytes], *, top: str | None = "owner-repo-abc") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        if top:
            info = tarfile.TarInfo(top)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(f"{top}/{name}" if top else name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def settings(tmp_path: Path, **overrides) -> RunnerSettings:
    values: dict[str, Any] = dict(
        token=TOKEN,
        egress_secret=SECRET,
        egress_proxy="egress.test:3128",
        data_dir=tmp_path / "data",
        call_timeout=10,
        memory_mb=1024,
        max_calls=2,
    )
    values.update(overrides)
    return RunnerSettings(**values)


def request(archive: bytes, **overrides) -> InstallRequest:
    values: dict[str, Any] = dict(
        plugin_id="acme/echo",
        commit=COMMIT,
        sha256=hashlib.sha256(archive).hexdigest(),
        entrypoint="echo_plugin:plugin",
        lockfile=None,
        hosts=["api.example.com"],
    )
    values.update(overrides)
    return InstallRequest(**values)


# Egress passes -----------------------------------------------------------


def test_pass_round_trip_and_host_matching():
    token = egress_token.mint(SECRET, "acme/echo", ["API.example.com", "nfe.sefaz.test:8443"], ttl=60)
    granted = egress_token.verify(SECRET, token)
    assert granted.plugin == "acme/echo"
    assert granted.allows("api.example.com", 443)
    assert granted.allows("api.example.com.", 443)
    assert granted.allows("nfe.sefaz.test", 8443)
    assert not granted.allows("api.example.com", 80)
    assert not granted.allows("evil.example.com", 443)


def test_pass_refuses_tampering_wrong_secret_and_expiry():
    token = egress_token.mint(SECRET, "acme/echo", ["api.example.com"], ttl=60, now=1000)
    body, _, signature = token.partition(".")
    forged = base64.urlsafe_b64encode(
        json.dumps({"p": "acme/echo", "h": ["evil.com:443"], "e": 99999999999}).encode()
    ).rstrip(b"=").decode()
    with pytest.raises(egress_token.InvalidPass):
        egress_token.verify(SECRET, f"{forged}.{signature}")
    with pytest.raises(egress_token.InvalidPass):
        egress_token.verify("another-secret", token, now=1000)
    with pytest.raises(egress_token.InvalidPass):
        egress_token.verify(SECRET, token, now=1061)
    assert egress_token.verify(SECRET, token, now=1059).plugin == "acme/echo"
    with pytest.raises(egress_token.InvalidPass):
        egress_token.verify("", token)


@pytest.mark.parametrize("entry", ["*.example.com", "localhost", "10.0.0.1", "http://a.com", "a.com:0", "a.com:70000"])
def test_pass_refuses_anything_but_plain_hosts(entry):
    with pytest.raises(ValueError):
        egress_token.normalize_host(entry)


@pytest.mark.parametrize(
    ("address", "public"),
    [("8.8.8.8", True), ("10.0.0.5", False), ("172.18.0.3", False), ("127.0.0.1", False),
     ("169.254.169.254", False), ("::1", False), ("::ffff:10.0.0.1", False), ("2606:4700::1111", True)],
)
def test_private_addresses_are_not_public(address, public):
    assert is_public(address) is public


# Egress proxy ------------------------------------------------------------


async def _echo_server():
    async def echo(reader, writer):
        writer.write(await reader.read(100))
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _connect(proxy_port: int, target: str, token: str | None) -> tuple[bytes, asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    auth = ""
    if token is not None:
        auth = "Proxy-Authorization: Basic " + base64.b64encode(f"plugin:{token}".encode()).decode() + "\r\n"
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n".encode())
    await writer.drain()
    status = await reader.readuntil(b"\r\n\r\n")
    return status, reader, writer


async def _proxy(resolved: list[str], *, allow_private: bool):
    async def resolver(host, port):
        return resolved

    proxy = EgressProxy(SECRET, resolver=resolver, allow_private=allow_private)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_proxy_tunnels_to_a_declared_host():
    echo, echo_port = await _echo_server()
    proxy, proxy_port = await _proxy(["127.0.0.1"], allow_private=True)
    token = egress_token.mint(SECRET, "acme/echo", [f"api.example.com:{echo_port}"], ttl=60)
    async with echo, proxy:
        status, reader, writer = await _connect(proxy_port, f"api.example.com:{echo_port}", token)
        assert status.startswith(b"HTTP/1.1 200")
        writer.write(b"hello through the tunnel")
        await writer.drain()
        assert await reader.read(100) == b"hello through the tunnel"
        writer.close()


async def test_proxy_refuses_an_undeclared_host_before_resolving_or_connecting(monkeypatch):
    """A public host the plugin didn't declare: refused on the pass alone, nothing is opened."""
    looked_up, opened = [], []

    async def resolver(host, port):
        looked_up.append(host)
        return ["93.184.216.34"]

    async def never_open(*args, **kwargs):
        opened.append(args)
        raise AssertionError("no upstream connection may be attempted")

    real_open = asyncio.open_connection
    monkeypatch.setattr(asyncio, "open_connection", never_open)
    proxy = EgressProxy(SECRET, resolver=resolver, allow_private=False)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    token = egress_token.mint(SECRET, "acme/echo", ["api.example.com"], ttl=60)
    async with server:
        reader, writer = await real_open("127.0.0.1", port)
        writer.write(f"CONNECT evil.example.com:443 HTTP/1.1\r\nProxy-Authorization: Basic {base64.b64encode(f'plugin:{token}'.encode()).decode()}\r\n\r\n".encode())
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 403")
        writer.close()
    assert looked_up == [] and opened == []


async def test_proxy_refuses_missing_passes_and_private_addresses():
    token = egress_token.mint(SECRET, "acme/echo", ["api.example.com"], ttl=60)
    proxy, port = await _proxy(["10.1.2.3"], allow_private=False)
    async with proxy:
        status, _, writer = await _connect(port, "api.example.com:443", None)
        assert status.startswith(b"HTTP/1.1 407")
        writer.close()
        status, _, writer = await _connect(port, "api.example.com:443", "not-a-pass")
        assert status.startswith(b"HTTP/1.1 407")
        writer.close()
        # Declared, but the name points inside the network (e.g. at the database).
        status, _, writer = await _connect(port, "api.example.com:443", token)
        assert status.startswith(b"HTTP/1.1 403")
        writer.close()


async def test_proxy_refuses_plain_http_proxying():
    proxy, port = await _proxy(["8.8.8.8"], allow_private=False)
    async with proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET http://api.example.com/ HTTP/1.1\r\nHost: api.example.com\r\n\r\n")
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 405")
        writer.close()


def test_proxy_needs_a_secret():
    with pytest.raises(ValueError):
        EgressProxy("")


# Unpacking ---------------------------------------------------------------


def test_unpack_drops_the_top_folder(tmp_path):
    unpack(tarball({"echo_plugin.py": "x = 1", "pkg/mod.py": "y = 2"}), tmp_path)
    assert (tmp_path / "echo_plugin.py").read_text() == "x = 1"
    assert (tmp_path / "pkg" / "mod.py").read_text() == "y = 2"


def test_unpack_keeps_a_flat_archive(tmp_path):
    unpack(tarball({"a.py": "1", "b.py": "2"}, top=None), tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.py", "b.py"]


@pytest.mark.parametrize("kind", ["traversal", "absolute", "symlink", "hardlink", "not-a-tarball"])
def test_unpack_refuses_unsafe_archives(tmp_path, kind):
    if kind == "not-a-tarball":
        archive = b"plain bytes"
    else:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            info = tarfile.TarInfo({"traversal": "top/../../escape.py", "absolute": "/etc/evil.py"}.get(kind, "top/link"))
            if kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            elif kind == "hardlink":
                info.type, info.linkname = tarfile.LNKTYPE, "/etc/passwd"
            tar.addfile(info, io.BytesIO(b""))
        archive = buffer.getvalue()
    with pytest.raises(StoreError):
        unpack(archive, tmp_path / "out")
    assert not (tmp_path / "escape.py").exists()


# Installing and calling ----------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return Store(settings(tmp_path))


@pytest.fixture
async def installed(store):
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    await store.install(request(archive), archive)
    return store


async def test_install_records_the_plugin(installed, tmp_path):
    plugin = installed.get("acme/echo")
    assert plugin.commit == COMMIT
    assert plugin.hosts == ["api.example.com:443"]
    assert plugin.uid == 20000
    assert (tmp_path / "data" / "plugins" / "acme__echo" / "commits" / COMMIT / "echo_plugin.py").is_file()


async def test_install_refuses_a_wrong_checksum_and_bad_metadata(store):
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    with pytest.raises(StoreError, match="sha256"):
        await store.install(request(archive, sha256="0" * 64), archive)
    for bad in (
        {"plugin_id": "../etc"},
        {"commit": "main"},
        {"entrypoint": "os.system('x')"},
        {"hosts": ["*.example.com"]},
        {"lockfile": "../requirements.txt"},
        {"lockfile": "requirements.txt"},
    ):
        with pytest.raises(StoreError):
            await store.install(request(archive, **bad), archive)
    assert store.installed() == []


async def test_commits_live_side_by_side_under_one_user(installed, tmp_path):
    """Each workspace runs the commit its owner agreed to, so an update keeps the other one."""
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE + "\n# v2\n"})
    await installed.install(request(archive, commit="b" * 40, hosts=[]), archive)
    old, new = installed.get("acme/echo", COMMIT), installed.get("acme/echo", "b" * 40)
    assert (old.uid, new.uid) == (20000, 20000)
    assert (old.hosts, new.hosts) == (["api.example.com:443"], [])
    assert installed.get("acme/echo").commit == "b" * 40  # the latest, when no commit is named
    commits = tmp_path / "data" / "plugins" / "acme__echo" / "commits"
    assert sorted(p.name for p in commits.iterdir()) == [COMMIT, "b" * 40]
    assert await installed.call("acme/echo", "later", {}, commit=COMMIT) == "async ok"

    await installed.remove("acme/echo", COMMIT)
    assert [p.commit for p in installed.installed()] == ["b" * 40]
    assert not (commits / COMMIT).exists()
    with pytest.raises(StoreError):
        await installed.call("acme/echo", "later", {}, commit=COMMIT)


async def test_a_swapped_home_folder_is_refused(installed, tmp_path):
    """A plugin owns its home only; a link put in its place is never followed."""
    home = tmp_path / "data" / "plugins" / "acme__echo" / "home"
    home.rmdir()
    home.symlink_to(tmp_path / "data")
    with pytest.raises(StoreError, match="tampered"):
        await installed.call("acme/echo", "later", {})


async def test_a_registry_user_below_the_plugin_range_is_refused(installed, tmp_path):
    registry_path = tmp_path / "data" / "registry.json"
    registry = json.loads(registry_path.read_text())
    registry["plugins"]["acme/echo"]["uid"] = 0
    registry_path.write_text(json.dumps(registry))
    with pytest.raises(StoreError, match="invalid user"):
        await installed.call("acme/echo", "later", {})


async def test_runner_folders_are_closed_to_plugins(installed, tmp_path):
    base = tmp_path / "data" / "plugins" / "acme__echo"
    assert stat.S_IMODE((tmp_path / "data").stat().st_mode) == 0o711
    assert stat.S_IMODE(base.stat().st_mode) == 0o711
    assert stat.S_IMODE((base / "home").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "data" / "registry.json").stat().st_mode) == 0o600
    source = base / "commits" / COMMIT / "echo_plugin.py"
    assert stat.S_IMODE(source.stat().st_mode) == 0o644


async def test_call_passes_params_secrets_and_config(installed):
    result = await installed.call(
        "acme/echo", "echo", {"n": 1}, secrets={"api_token": "s3cret"}, config={"region": "eu"}
    )
    assert result == {"params": {"n": 1}, "secret": "s3cret", "config": {"region": "eu"}}
    assert await installed.call("acme/echo", "later", {}) == "async ok"


async def test_call_reports_plugin_errors(installed):
    with pytest.raises(PluginFailed) as raised:
        await installed.call("acme/echo", "boom", {})
    assert (raised.value.kind, raised.value.message) == ("ValueError", "bad input")
    with pytest.raises(PluginFailed, match="no method"):
        await installed.call("acme/echo", "missing", {})
    with pytest.raises(PluginFailed, match="not a plugin method"):
        await installed.call("acme/echo", "_private", {})
    with pytest.raises(PluginFailed) as crashed:
        await installed.call("acme/echo", "leaves", {})
    assert crashed.value.kind == "Crashed"


async def test_call_times_out_and_is_killed(installed):
    with pytest.raises(PluginFailed) as raised:
        await installed.call("acme/echo", "slow", {}, timeout=1)
    assert raised.value.kind == "Timeout"


async def test_a_busy_plugin_does_not_hold_up_another(tmp_path):
    store = Store(settings(tmp_path, max_calls=3))
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    for plugin_id in ("acme/echo", "acme/other"):
        await store.install(request(archive, plugin_id=plugin_id), archive)
    # As many calls of one plugin as the runner has slots: the first runs, the others wait for it.
    busy = [asyncio.create_task(store.call("acme/echo", "slow", {})) for _ in range(3)]
    await asyncio.sleep(0)
    try:
        # Gives up well before the busy plugin's calls do.
        assert await store.call("acme/other", "later", {}, timeout=5) == "async ok"
        assert not any(call.done() for call in busy)
    finally:
        for call in busy:
            call.cancel()
        await asyncio.gather(*busy, return_exceptions=True)


@pytest.mark.parametrize("queue", ["syncs", "views", "actions"])
@pytest.mark.parametrize("ends", ["cancelled", "timed out"])
async def test_a_call_that_gives_up_waiting_for_a_slot_frees_its_plugin(tmp_path, ends, queue):
    store = Store(settings(tmp_path, max_calls=1))
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    for plugin_id in ("acme/echo", "acme/other"):
        await store.install(request(archive, plugin_id=plugin_id), archive)
    running = asyncio.create_task(store.call("acme/other", "slow", {}))
    await asyncio.sleep(0)
    waiting = asyncio.create_task(store.call("acme/echo", "later", {}, timeout=1, queue=queue))
    if ends == "cancelled":
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    else:
        with pytest.raises(PluginFailed, match="waited 1s"):
            await waiting
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    # Both the plugin and the only slot are free again.
    assert await store.call("acme/echo", "later", {}, timeout=5, queue=queue) == "async ok"


# Queues and places -----------------------------------------------------------


@contextlib.asynccontextmanager
async def _running(*calls):
    """These calls, well under way, and cancelled at the end."""
    tasks = [asyncio.create_task(call) for call in calls]
    await asyncio.sleep(0.05)
    try:
        yield tasks
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _installed(tmp_path: Path, *plugin_ids: str, **overrides) -> Store:
    store = Store(settings(tmp_path, **{"max_calls": 4, **overrides}))
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    for plugin_id in plugin_ids or ("acme/echo",):
        await store.install(request(archive, plugin_id=plugin_id), archive)
    return store


async def test_an_action_waits_for_neither_a_sync_nor_a_view_of_its_plugin(tmp_path):
    store = await _installed(tmp_path)
    async with _running(store.call("acme/echo", "slow", {})) as [sync]:
        assert await store.call("acme/echo", "later", {}, timeout=5, queue="views") == "async ok"
        async with _running(store.call("acme/echo", "slow", {}, queue="views")) as [view]:
            assert await store.call("acme/echo", "later", {}, timeout=5, queue="actions") == "async ok"
            assert not sync.done() and not view.done()


@pytest.mark.parametrize("queue", ["syncs", "views", "actions"])
async def test_a_plugin_runs_as_many_views_and_actions_at_once_as_the_setting_says(tmp_path, queue):
    store = await _installed(tmp_path, calls_per_plugin=2, max_calls=6)
    (room := tmp_path / "room").mkdir()
    guests = {"room": str(room), "guests": 3, "patience": 1}
    came = await asyncio.gather(*(store.call("acme/echo", "meet", guests, queue=queue) for _ in range(3)))
    # The third comes in only once one of the first two has left. Syncs come one by one.
    assert min(came) == (1 if queue == "syncs" else 2)


@pytest.mark.parametrize("calls_per_plugin", [0, 1])
async def test_one_at_a_time_unless_the_setting_says_otherwise(tmp_path, calls_per_plugin):
    store = await _installed(tmp_path, calls_per_plugin=calls_per_plugin)
    async with _running(store.call("acme/echo", "slow", {}, queue="actions")):
        with pytest.raises(PluginFailed, match="waited 1s"):
            await store.call("acme/echo", "later", {}, timeout=1, queue="actions")


async def test_syncs_and_views_leave_one_slot_for_actions(tmp_path):
    store = await _installed(tmp_path, "acme/one", "acme/two", "acme/echo", max_calls=3)
    async with _running(*(store.call(plugin, "slow", {}, queue="views") for plugin in ("acme/one", "acme/two"))):
        assert await store.call("acme/echo", "later", {}, timeout=5, queue="actions") == "async ok"
        for queue in ("views", "syncs"):
            with pytest.raises(PluginFailed, match="waited 1s"):
                await store.call("acme/echo", "later", {}, timeout=1, queue=queue)


@pytest.mark.parametrize(("max_calls", "each"), [(1, 128), (4, 120), (8, 60), (100, 16)])
def test_each_call_may_start_fewer_processes_the_more_run_at_once(tmp_path, max_calls, each):
    assert settings(tmp_path, max_calls=max_calls).processes == each


def test_up_to_30_calls_together_stay_below_the_containers_process_limit(tmp_path):
    for max_calls in range(1, 31):
        assert settings(tmp_path, max_calls=max_calls).processes * max_calls <= 480


async def test_each_place_has_a_user_and_a_home_of_its_own(tmp_path):
    store = await _installed(tmp_path, calls_per_plugin=2)
    used: list[tuple[int, str]] = []
    run = sandbox.run

    async def watched(*args, **kwargs):
        used.append((kwargs["uid"], os.path.basename(kwargs["cwd"])))
        return await run(*args, **kwargs)

    with patch.object(sandbox, "run", watched):
        for queue in ("syncs", "views", "actions"):
            (room := tmp_path / queue).mkdir()
            together = 1 if queue == "syncs" else 2
            guests = {"room": str(room), "guests": together}
            await asyncio.gather(*(store.call("acme/echo", "meet", guests, queue=queue) for _ in range(together)))
    named = [home for _, home in used if home.startswith("home")]
    assert sorted(named) == ["home", "home-views1", "home-views2"] and len({home for _, home in used}) == 5
    assert len({uid for uid, _ in used}) == 5 and min(uid for uid, _ in used) == 20000


async def test_what_an_action_leaves_in_its_home_is_gone_for_the_next(tmp_path):
    store = await _installed(tmp_path)
    for queue, found in (("actions", []), ("views", ["typed"]), ("syncs", ["typed"])):
        await store.call("acme/echo", "keep", {"note": "typed"}, queue=queue)
        assert (await store.call("acme/echo", "keep", {"note": "typed"}, queue=queue))["found"] == found
    with pytest.raises(PluginFailed):
        await store.call("acme/echo", "leaves", {}, queue="actions")
    calls = tmp_path / "data/plugins/acme__echo/.calls"
    assert list(calls.iterdir()) == []
    # What a runner that was stopped in the middle left behind goes when it starts again.
    (calls / "cut-off").mkdir()
    Store(settings(tmp_path))
    assert not calls.exists()


async def test_folders_nested_too_deep_for_python_block_nothing(tmp_path):
    store = await _installed(tmp_path)
    calls = tmp_path / "data/plugins/acme__echo/.calls"
    assert await store.call("acme/echo", "dig", {"levels": 3000}, queue="actions") == "deep"
    assert list(calls.iterdir()) == []
    # One that can't be deleted stays, and the next action has its own.
    with patch("plugin_runner.store.subprocess.run", side_effect=subprocess.TimeoutExpired("rm", 1)):
        assert await store.call("acme/echo", "dig", {"levels": 3000}, queue="actions") == "deep"
    assert len(list(calls.iterdir())) == 1
    assert (await store.call("acme/echo", "keep", {"note": "x"}, queue="actions"))["found"] == []
    await store.remove("acme/echo")
    assert not calls.parent.exists()


@pytest.fixture
def shared(tmp_path, monkeypatch) -> list[Path]:
    """Folders standing in for /tmp, /dev/shm and /dev/mqueue: a test doesn't run as a plugin's own user."""
    folders = [tmp_path / name for name in ("tmp", "shm", "mqueue")]
    for folder in folders:
        folder.mkdir()
    monkeypatch.setattr(store_module, "_shared_folders", lambda: [str(f) for f in folders])
    return folders


@pytest.mark.parametrize("queue", ["syncs", "views", "actions"])
async def test_nothing_a_call_leaves_in_the_shared_folders_stays(tmp_path, shared, queue):
    store = await _installed(tmp_path)
    (outside := tmp_path / "outside").write_text("not the plugin's")
    params = {"folders": [str(f) for f in shared], "outside": str(outside)}
    assert await store.call("acme/echo", "litter", params, queue=queue) == "left"
    assert [list(f.iterdir()) for f in shared] == [[], [], []]
    assert outside.read_text() == "not the plugin's"
    # Also when the call that left them crashed, or was stopped for taking too long.
    for ends in ({"crash": True}, {"hang": 30}):
        with pytest.raises(PluginFailed):
            await store.call("acme/echo", "litter", {**params, **ends}, queue=queue, timeout=1)
        assert [list(f.iterdir()) for f in shared] == [[], [], []], ends


async def test_what_a_runner_stopped_halfway_left_in_the_shared_folders_goes_when_it_starts(tmp_path, shared):
    with patch("plugin_runner.store.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as ran:
        store = Store(settings(tmp_path))
    # Every plugin user's, the installer's included, and nobody else's.
    argv = ran.call_args.args[0]
    assert argv[1:4] == [str(f) for f in shared] and argv[-1] == "-delete"
    # From the installer's user up to the last one handed out.
    i = argv.index("-uid")
    assert argv[i:i + 4] == ["-uid", f"+{store.installer_uid - 1}", "-uid", f"-{store._read_registry()['next_uid']}"]


async def test_an_answer_isnt_held_back_by_shared_folders_that_take_long(tmp_path, shared, caplog):
    store = await _installed(tmp_path)
    given = []

    def slow(argv, *args, timeout, **kwargs):
        given.append(timeout)
        if argv[0] == "rm":  # deleting the action's home takes part of the time
            time.sleep(0.5)
            return subprocess.CompletedProcess(argv, 0)
        raise subprocess.TimeoutExpired(argv, timeout)

    with patch("plugin_runner.store.subprocess.run", side_effect=slow):
        assert await store.call("acme/echo", "later", {}, queue="actions") == "async ok"
    # The sweep gets what is left of the same seconds, and the answer comes all the same.
    home, swept = given
    assert home == store_module.AFTER_CALL_TIMEOUT and swept < store_module.AFTER_CALL_TIMEOUT - 0.4
    assert "couldn't delete all" in caplog.text


async def test_an_answer_waits_only_briefly_for_its_folder_to_go(tmp_path):
    store = await _installed(tmp_path)
    timeouts = []
    with patch("plugin_runner.store.subprocess.run", side_effect=lambda *a, timeout, **k: timeouts.append(timeout) or subprocess.CompletedProcess(a, 0)):
        assert await store.call("acme/echo", "later", {}, queue="actions") == "async ok"
    # The backend waits 15 seconds longer than the action may take.
    assert timeouts == [store_module.AFTER_CALL_TIMEOUT] and store_module.AFTER_CALL_TIMEOUT < 15


async def test_removing_waits_for_every_place_and_what_still_waits_never_runs(tmp_path):
    store = await _installed(tmp_path, calls_per_plugin=2)
    (room := tmp_path / "room").mkdir()
    # Two actions that end together, and a view that is slower.
    running = [
        asyncio.create_task(store.call("acme/echo", "meet", {"room": str(room), "guests": 9, "patience": 1}, queue=queue))
        for queue in ("actions", "actions", "views")
    ]
    await asyncio.sleep(0.05)
    # In line behind those before it is removed, and asked for after.
    early = [asyncio.create_task(store.call("acme/echo", "later", {}, queue="actions")) for _ in range(2)]
    await asyncio.sleep(0.05)
    removing = asyncio.create_task(store.remove("acme/echo"))
    await asyncio.sleep(0.05)
    late = [asyncio.create_task(store.call("acme/echo", "later", {}, queue=queue)) for queue in ("actions", "views", "syncs")]
    await asyncio.sleep(0.2)
    assert not removing.done()
    assert await asyncio.gather(*running) == [3, 3, 3]
    await removing
    assert all(isinstance(end, NotInstalled) for end in await asyncio.gather(*early, *late, return_exceptions=True))
    assert not (tmp_path / "data/plugins/acme__echo").exists()


async def test_call_environment_has_no_core_secrets_and_no_site_packages(installed, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "core-secret")
    result = await installed.call("acme/echo", "environment", {})
    assert result["secret_key"] is None
    assert result["path"] == []
    # Numeric libraries start one thread, so importing numpy fits a call's limits.
    assert result["threads"] == ["1", "1", "1"]
    proxy = result["proxy"]
    assert proxy.startswith("http://plugin:") and proxy.endswith("@egress.test:3128")
    granted = egress_token.verify(SECRET, proxy.removeprefix("http://plugin:").split("@")[0])
    assert granted.plugin == "acme/echo" and granted.hosts == {"api.example.com:443"}


async def test_a_plugin_without_hosts_gets_no_proxy(store):
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    await store.install(request(archive, hosts=[]), archive)
    assert (await store.call("acme/echo", "environment", {}))["proxy"] == ""


async def test_remove(installed, tmp_path):
    await installed.remove("acme/echo")
    assert installed.installed() == []
    assert not (tmp_path / "data" / "plugins" / "acme__echo").exists()
    with pytest.raises(StoreError):
        await installed.remove("acme/echo")


async def test_lockfile_is_installed_with_hashes_and_wheels_only(store, tmp_path):
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE, "requirements.txt": "six==1.17.0 --hash=sha256:" + "0" * 64})
    calls = []

    async def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        Path(argv[argv.index("--target") + 1]).mkdir(parents=True, exist_ok=True)
        return sandbox.Result(0, b"", b"")

    with patch("plugin_runner.store.sandbox.run", fake_run):
        await store.install(request(archive, lockfile="requirements.txt"), archive)
    argv, kwargs = calls[0]
    for flag in ("--require-hashes", "--only-binary=:all:", "--no-deps", "--isolated"):
        assert flag in argv
    granted = egress_token.verify(SECRET, kwargs["env"]["HTTPS_PROXY"].removeprefix("http://plugin:").split("@")[0])
    assert granted.hosts == {"pypi.org:443", "files.pythonhosted.org:443"}
    assert kwargs["uid"] == 19999  # the installer user, never the plugin's


async def test_a_lockfile_with_nothing_to_install_skips_pip(store):
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE, "requirements.txt": "# nothing needed\n\n"})

    async def never(argv, **kwargs):
        raise AssertionError("pip must not run")

    with patch("plugin_runner.store.sandbox.run", never):
        await store.install(request(archive, lockfile="requirements.txt"), archive)
    assert store.get("acme/echo").commit == COMMIT


async def test_what_pip_left_in_the_shared_folders_goes_after_it(store, monkeypatch):
    happened: list = []
    monkeypatch.setattr(store_module, "_sweep", lambda owned, timeout: happened.append(("sweep", owned)))

    async def fake_run(*args, **kwargs):
        happened.append("pip")
        return sandbox.Result(0, b"", b"")

    monkeypatch.setattr(store_module.sandbox, "run", fake_run)
    await store._run_pip(["pip"], Path("/nowhere"), {})
    assert happened == ["pip", ("sweep", ["-user", str(store.installer_uid)])]


async def test_a_failed_dependency_install_keeps_the_previous_version(installed):
    archive = tarball({"echo_plugin.py": "broken", "requirements.txt": "x==1"})

    async def failing(argv, **kwargs):
        return sandbox.Result(1, b"", b"ERROR: no matching distribution\n")

    with patch("plugin_runner.store.sandbox.run", failing):
        with pytest.raises(StoreError, match="no matching distribution"):
            await installed.install(request(archive, commit="c" * 40, lockfile="requirements.txt"), archive)
    assert installed.get("acme/echo").commit == COMMIT
    assert await installed.call("acme/echo", "later", {}) == "async ok"


# The runner's API ----------------------------------------------------------


def test_runner_refuses_to_start_without_secrets(tmp_path):
    with pytest.raises(RuntimeError):
        create_app(settings(tmp_path, token=""))
    with pytest.raises(RuntimeError):
        create_app(settings(tmp_path, egress_secret=""))


@pytest.mark.parametrize(
    "overrides",
    [
        {"token": "short-token"},
        {"egress_secret": "short-secret"},
        # The values the development compose file used to fall back to.
        {"token": "dev-plugins-runner-token-change-in-production"},
        {"egress_secret": "dev-plugins-egress-secret-change-in-production"},
    ],
)
def test_runner_refuses_a_guessable_token_or_secret(tmp_path, overrides):
    # Plugin code runs in the runner's container and can reach its API: a
    # guessable token would let one plugin install code under another's name.
    with pytest.raises(RuntimeError):
        create_app(settings(tmp_path, **overrides))


def test_egress_refuses_a_guessable_secret():
    with pytest.raises(ValueError):
        EgressProxy("short-secret")
    with pytest.raises(ValueError):
        EgressProxy("dev-plugins-egress-secret-change-in-production")


async def test_runner_api(tmp_path):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(settings(tmp_path))), base_url="http://runner")
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert (await client.get("/health")).json()["status"] == "ok"
    assert (await client.get("/plugins")).status_code == 401
    assert (await client.get("/plugins", headers={"Authorization": "Bearer wrong"})).status_code == 401

    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    metadata = {"commit": COMMIT, "sha256": hashlib.sha256(archive).hexdigest(), "entrypoint": "echo_plugin:plugin", "hosts": []}
    response = await client.put(
        "/plugins/acme/echo", headers=auth,
        data={"metadata": json.dumps(metadata)}, files={"archive": ("p.tar.gz", archive)},
    )
    assert response.status_code == 200, response.text
    assert [p["id"] for p in (await client.get("/plugins", headers=auth)).json()] == ["acme/echo"]

    bad = await client.put(
        "/plugins/acme/echo", headers=auth,
        data={"metadata": json.dumps({**metadata, "sha256": "f" * 64})}, files={"archive": ("p.tar.gz", archive)},
    )
    assert bad.status_code == 422 and "sha256" in bad.json()["detail"]

    ok = await client.post("/plugins/acme/echo/call", headers=auth, json={"method": "echo", "params": {"a": 1}})
    assert ok.json()["ok"] is True and ok.json()["result"]["params"] == {"a": 1}
    failed = await client.post("/plugins/acme/echo/call", headers=auth, json={"method": "boom"})
    assert failed.json() == {"ok": False, "error": {"type": "ValueError", "message": "bad input"}}
    assert (await client.post("/plugins/acme/other/call", headers=auth, json={"method": "echo"})).status_code == 404
    for queue, named in (("views", True), ("actions", False)):
        call = {"method": "keep", "params": {"note": "x"}, "queue": queue}
        home = (await client.post("/plugins/acme/echo/call", headers=auth, json=call)).json()["result"]["home"]
        assert (home == "home-views1") is named
    assert (await client.post("/plugins/acme/echo/call", headers=auth, json={"method": "echo", "queue": "vip"})).status_code == 422

    assert (await client.delete("/plugins/acme/echo", headers=auth)).status_code == 204
    assert (await client.delete("/plugins/acme/echo", headers=auth)).status_code == 404


# The backend's client --------------------------------------------------------


def _settings(url="http://plugins-runner:8090", token=TOKEN):
    return SimpleNamespace(plugins_runner_url=url, plugins_runner_token=token)


def test_client_needs_a_configured_runner():
    from app.plugins import runner

    with patch("app.plugins.runner.get_settings", return_value=_settings(url="")):
        assert runner.configured() is False
        with pytest.raises(runner.RunnerUnavailable):
            runner.RunnerClient()


async def test_client_talks_to_the_runner(tmp_path):
    from app.plugins import runner

    transport = httpx.ASGITransport(app=create_app(settings(tmp_path)))
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE})
    with patch("app.plugins.runner.get_settings", return_value=_settings(url="http://runner")):
        async with runner.RunnerClient(transport=transport) as client:
            installed = await client.install(
                "acme/echo", commit=COMMIT, sha256=hashlib.sha256(archive).hexdigest(), archive=archive,
                entrypoint="echo_plugin:plugin", lockfile=None, hosts=["api.example.com"],
            )
            assert installed == runner.RunnerPlugin("acme/echo", COMMIT, ["api.example.com:443"])
            assert await client.installed() == [installed]
            assert (await client.call("acme/echo", "echo", {"x": 1}, secrets={"api_token": "t"}))["secret"] == "t"
            with pytest.raises(runner.PluginCallFailed) as failed:
                await client.call("acme/echo", "boom")
            assert failed.value.kind == "ValueError"
            with pytest.raises(runner.RunnerRefused):
                await client.call("acme/missing", "echo")
            await client.remove("acme/echo")
            assert await client.installed() == []

    with patch("app.plugins.runner.get_settings", return_value=_settings(url="http://runner", token="wrong")):
        async with runner.RunnerClient(transport=transport) as client:
            with pytest.raises(runner.RunnerUnavailable, match="token"):
                await client.installed()


async def test_client_tells_a_runner_that_never_answers_from_one_out_of_reach():
    from app.plugins import runner

    def never(request):
        raise httpx.ReadTimeout("no answer")

    def refuse(request):
        raise httpx.ConnectError("refused")

    with patch("app.plugins.runner.get_settings", return_value=_settings()):
        async with runner.RunnerClient(transport=httpx.MockTransport(never)) as client:
            with pytest.raises(runner.RunnerTimedOut):
                await client.call("acme/echo", "echo")
        async with runner.RunnerClient(transport=httpx.MockTransport(refuse)) as client:
            with pytest.raises(runner.RunnerUnavailable) as raised:
                await client.call("acme/echo", "echo")
            assert not isinstance(raised.value, runner.RunnerTimedOut)


async def test_client_reports_an_unreachable_runner():
    from app.plugins import runner

    def refuse(request):
        raise httpx.ConnectError("refused")

    with patch("app.plugins.runner.get_settings", return_value=_settings()):
        async with runner.RunnerClient(transport=httpx.MockTransport(refuse)) as client:
            with pytest.raises(runner.RunnerUnavailable):
                await client.health()


def test_host_script_is_standard_library_only():
    source = Path(__file__).parents[1].joinpath("plugin_runner", "host.py").read_text()
    imports = {line.split()[1].split(".")[0] for line in source.splitlines() if line.startswith(("import ", "from "))}
    assert imports <= {"__future__", "asyncio", "importlib", "inspect", "json", "os", "re", "socket", "sys", "types"}
    assert os.access(Path(__file__).parents[1] / "plugin_runner" / "host.py", os.R_OK)


@pytest.mark.parametrize(
    "line",
    ["--no-binary :all:", "-r other.txt", "-c constraints.txt", "-e .", "--index-url https://evil.example/simple",
     "pkg @ https://evil.example/pkg.whl --hash=sha256:" + "0" * 64, "./local.whl",
     "six==1.17.0#x --no-binary :all:"],
)
async def test_a_lockfile_can_only_pin_hashed_packages(store, line):
    archive = tarball({"echo_plugin.py": PLUGIN_SOURCE, "requirements.txt": "six==1.17.0 --hash=sha256:" + "0" * 64 + "\n" + line + "\n"})

    async def never(argv, **kwargs):
        raise AssertionError("pip must not run")

    with patch("plugin_runner.store.sandbox.run", never):
        with pytest.raises(StoreError, match="lockfile"):
            await store.install(request(archive, lockfile="requirements.txt"), archive)


def test_a_lockfile_with_multiline_hashes_is_accepted(tmp_path):
    from plugin_runner.store import _check_lockfile

    lockfile = tmp_path / "requirements.txt"
    lockfile.write_text("# via uv export\nsix==1.17.0 \\\n    --hash=sha256:" + "a" * 64 + " \\\n    --hash=sha256:" + "b" * 64 + "\n")
    _check_lockfile(lockfile)


def test_unpack_stops_counting_members_early(tmp_path, monkeypatch):
    import plugin_runner.store as store_module

    monkeypatch.setattr(store_module, "MEMBER_LIMIT", 5)
    read = []
    real_next = tarfile.TarFile.next

    def counting_next(self):
        member = real_next(self)
        read.append(member)
        return member

    monkeypatch.setattr(tarfile.TarFile, "next", counting_next)
    monkeypatch.setattr(tarfile.TarFile, "getmembers", lambda self: pytest.fail("reads every header first"))
    archive = tarball({f"f{i}.py": "x" for i in range(20)}, top=None)
    with pytest.raises(StoreError, match="too many files"):
        unpack(archive, tmp_path / "out")
    # Opening reads the first header; then one past the limit, never all 20.
    assert len(read) == 7
