"""Installed plugins on the runner's volume, and calling them.

    <data dir>/registry.json                 root only: what is installed, as which user
    <data dir>/plugins/                      root, 0711
        <owner>__<name>/                     root, 0711: a plugin passes through, can't list or write
            commits/<commit>/                root, read-only to the plugin: its source and deps/
            home/                            the plugin's own (0700), for its syncs
            home-views1/, ...                the same for each place its views run in
            .calls/<random>/                 the same for one action of a widget, deleted when it ends
            .install/<random>/               root, 0711: where a commit is put together

Nothing the plugin can write is ever walked, chmod-ed or chown-ed by the
runner, which runs as root, except to delete it, which follows no links: the
plugin owns only its homes, created by the runner and checked with lstat
before every call. Its code and wheels belong to root, so a plugin can't
rewrite them after the checksum and the owner's consent.

What a plugin does is kept apart in three queues: its syncs, one at a time,
the views people open and the actions of its widgets, each of these two with
`calls_per_plugin` places. Every place has a user of its own, as the end of a
call kills whatever its user still runs (ADR 0116). What that user left in the
folders every user can write to, such as /tmp, is deleted after it too.

The backend hands over the archive it downloaded and checked against the
catalog; the runner checks the sha256 again, unpacks it without following
links or leaving the target, and installs the lockfile with pip: hashes
required, wheels only (no sdist, so nothing of the plugin's runs while
installing), no dependencies beyond the list, as a separate installer user,
through the egress proxy with a pass for the package index only.

Several commits of a plugin can be installed at once: each workspace runs the
commit its owner agreed to, and a commit is removed when no workspace uses it.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, get_args
from urllib.parse import urlsplit

from plugin_runner import egress_token, sandbox
from plugin_runner.host import forms
from plugin_runner.config import RunnerSettings
from plugin_runner.reads import StoreLink

logger = logging.getLogger("plugin_runner")

PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9-]{0,63}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
ENTRYPOINT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
HOST_SCRIPT = str(Path(__file__).with_name("host.py"))
UNPACKED_LIMIT = 200 * 1024 * 1024
MEMBER_LIMIT = 10000
#: What is shown of a failed call's message, and kept of its log's end, once its encrypted values are masked in them.
MESSAGE_LIMIT = 2000
LOG_SHOWN = 2000
#: How much masking one call's log may cost (texts to mask times its length): past it, the log is left out rather
#: than shown unmasked. A call that saves a great many encrypted values would otherwise hold the runner.
MASK_BUDGET = 1_000_000_000
#: Seconds to delete what a plugin wrote. What takes longer stays until the runner starts again.
DELETE_TIMEOUT = 20
#: The same after a call, whose answer waits for it: the backend waits 15 seconds longer than the call may take.
AFTER_CALL_TIMEOUT = 8
#: Folders every plugin user can write to. What a call leaves there is deleted after it, as its home is after an action.
SHARED_FOLDERS = ("/tmp", "/dev/shm", "/dev/mqueue")
#: What a call is for: a plugin's connections (syncs, routines, signing in), a view being opened, or a widget's action.
Queue = Literal["syncs", "views", "actions"]


class StoreError(Exception):
    """The request can't be carried out; the message is safe to show."""


class NotInstalled(StoreError):
    pass


class PluginFailed(Exception):
    """The plugin ran and reported an error (or crashed)."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass(frozen=True)
class Installed:
    plugin_id: str
    commit: str
    entrypoint: str
    hosts: list[str]
    uid: int
    installed_at: float


@dataclass(frozen=True)
class InstallRequest:
    plugin_id: str
    commit: str
    sha256: str
    entrypoint: str
    lockfile: str | None
    hosts: list[str]


class _Places:
    """Where a plugin's calls of one queue run: so many at once, the others in line, first come first served."""

    def __init__(self, count: int):
        self.count = count
        self._free = list(range(1, count + 1))
        self._line = asyncio.Semaphore(count)

    async def take(self) -> int:
        await self._line.acquire()
        # The lowest: a quiet plugin keeps to one user and one home.
        place = min(self._free)
        self._free.remove(place)
        return place

    def give_back(self, place: int) -> None:
        self._free.append(place)
        self._line.release()


def _slug(plugin_id: str) -> str:
    return plugin_id.replace("/", "__")


def _delete(path: Path, timeout: int = DELETE_TIMEOUT) -> None:
    """Delete a folder a plugin may have written in. Links in it aren't followed.

    By `rm`, in a process that can be stopped: a plugin can nest folders so
    deep that Python's rmtree runs out of open files, or of memory.
    """
    try:
        done = subprocess.run(["rm", "-rf", "--", str(path)], capture_output=True, timeout=timeout)
        problem = done.stderr.decode(errors="replace")[-200:] if done.returncode else None
    except subprocess.TimeoutExpired:
        problem = f"not done after {timeout}s"
    if problem:
        logger.warning("couldn't delete %s: %s", path, problem)


def _shared_folders() -> list[str]:
    """The shared folders there are. None where plugins don't run as users of their own: the files are a developer's."""
    return [folder for folder in SHARED_FOLDERS if os.path.isdir(folder)] if sandbox.isolated() else []


def _sweep(owned: list[str], timeout: float) -> None:
    """Delete what a plugin user owns in the shared folders (`owned`: find's test for whose). Links aren't followed.

    `find -delete` doesn't go into links, nor into another file system, and
    only ever deletes an entry of that user: a folder of theirs that holds
    somebody else's file stays.
    """
    folders = _shared_folders()
    if not folders:
        return
    try:
        done = subprocess.run(
            ["find", *folders, "-xdev", "-mindepth", "1", *owned, "-delete"], capture_output=True, timeout=timeout
        )
        # Not find's words: they name the files, and a plugin chooses those names.
        problem = f"find ended with {done.returncode}" if done.returncode else None
    except subprocess.TimeoutExpired:
        problem = f"not done after {timeout:.0f}s"
    if problem:
        logger.warning("couldn't delete all that %s left in the shared folders: %s", " ".join(owned), problem)


def _clean_up(uid: int, home: Path | None) -> None:
    """After a call: an action's home, and what its user left in the shared folders, in about AFTER_CALL_TIMEOUT.

    What isn't done by then goes after that user's next call, or when the runner starts again.
    """
    deadline = time.monotonic() + AFTER_CALL_TIMEOUT
    if home is not None:
        _delete(home, AFTER_CALL_TIMEOUT)
    # Not isolated, the call ran as the runner's own user.
    _sweep(["-user", str(uid if sandbox.isolated() else os.getuid())], max(deadline - time.monotonic(), 1))


def _mkdir_root(path: Path, mode: int = 0o711) -> None:
    """A folder owned by the runner, never by a plugin."""
    path.mkdir(parents=True, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or (sandbox.isolated() and info.st_uid != 0):
        raise StoreError(f"{path.name} is not a folder of the runner")
    os.chmod(path, mode)


class Store:
    def __init__(self, settings: RunnerSettings):
        self.settings = settings
        self.root = settings.data_dir
        self.plugins_dir = self.root / "plugins"
        self.registry_path = self.root / "registry.json"
        self._calls = asyncio.Semaphore(settings.max_calls)
        # Syncs and views, which may take a minute, leave one slot for actions.
        self._long_calls = asyncio.Semaphore(max(1, settings.max_calls - 1))
        self._locks: dict[str, asyncio.Lock] = {}
        self._places: dict[tuple[str, Queue], _Places] = {}
        self._registry_lock = asyncio.Lock()
        # pip runs as one installer user, and each run ends by killing that
        # user's processes: two at once would kill each other.
        self._pip_lock = asyncio.Lock()
        # Of actions that the end of the runner cut off, and what any plugin user left in the shared folders.
        for left in self.plugins_dir.glob("*/.calls"):
            _delete(left)
        # Only the users this runner handed out: others may share the machine when it doesn't run in a container.
        _sweep(["-uid", f"+{self.installer_uid - 1}", "-uid", f"-{self._read_registry()['next_uid']}"], DELETE_TIMEOUT)

    @property
    def installer_uid(self) -> int:
        """Runs pip; no plugin code ever runs as this user."""
        return self.settings.first_uid - 1

    # Registry ------------------------------------------------------------

    def _read_registry(self) -> dict[str, Any]:
        try:
            registry = json.loads(self.registry_path.read_text())
        except FileNotFoundError:
            registry = {}
        registry.setdefault("next_uid", self.settings.first_uid)
        registry.setdefault("plugins", {})
        return registry

    def _write_registry(self, registry: dict[str, Any]) -> None:
        _mkdir_root(self.root)
        tmp = self.registry_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps(registry, indent=2, sort_keys=True))
        os.replace(tmp, self.registry_path)

    def _entries(self, plugin_id: str, entry: dict[str, Any]) -> list[Installed]:
        uid = int(entry["uid"])
        if uid < self.settings.first_uid:
            raise StoreError(f"{plugin_id} has an invalid user in the registry")
        return [
            Installed(plugin_id, commit, c["entrypoint"], list(c["hosts"]), uid, float(c["installed_at"]))
            for commit, c in entry.get("commits", {}).items()
        ]

    def installed(self) -> list[Installed]:
        registry = self._read_registry()
        return [i for pid, entry in registry["plugins"].items() for i in self._entries(pid, entry)]

    def get(self, plugin_id: str, commit: str | None = None) -> Installed:
        entry = self._read_registry()["plugins"].get(plugin_id)
        found = self._entries(plugin_id, entry) if entry else []
        if commit is not None:
            found = [i for i in found if i.commit == commit]
        if not found:
            at = f" at {commit[:12]}" if commit else ""
            raise NotInstalled(f"{plugin_id} is not installed{at}")
        return max(found, key=lambda i: i.installed_at)

    def _lock(self, plugin_id: str) -> asyncio.Lock:
        return self._locks.setdefault(plugin_id, asyncio.Lock())

    # Folders --------------------------------------------------------------

    def _base(self, plugin_id: str) -> Path:
        _mkdir_root(self.root)
        _mkdir_root(self.plugins_dir)
        base = self.plugins_dir / _slug(plugin_id)
        _mkdir_root(base)
        _mkdir_root(base / "commits")
        return base

    def _home(self, base: Path, uid: int, name: str = "home") -> Path:
        """The only folder a call may write in. Refused if it isn't a plain folder of its own."""
        home = base / name
        if not os.path.lexists(home):
            # The parent is root's, so nothing can swap `home` between these calls.
            os.mkdir(home, 0o700)
            if sandbox.isolated():
                os.chown(home, uid, uid, follow_symlinks=False)
        info = os.lstat(home)
        if not stat.S_ISDIR(info.st_mode) or (sandbox.isolated() and info.st_uid != uid):
            raise StoreError("the plugin's home folder was tampered with")
        return home

    # Install and remove ---------------------------------------------------

    async def install(self, request: InstallRequest, archive: bytes) -> Installed:
        hosts = _validate(request)
        if len(archive) > self.settings.archive_limit_mb * 1024 * 1024:
            raise StoreError("the archive is too large")
        if hashlib.sha256(archive).hexdigest() != request.sha256.lower():
            raise StoreError("the archive doesn't match its sha256")

        async with self._lock(request.plugin_id):
            uid = await self._uid(request.plugin_id)
            base = self._base(request.plugin_id)
            _mkdir_root(base / ".install")
            staging = base / ".install" / uuid.uuid4().hex
            try:
                _mkdir_root(staging, 0o755)
                await asyncio.to_thread(unpack, archive, staging)
                if request.lockfile:
                    lockfile = _inside(staging, request.lockfile)
                    if not lockfile.is_file() or lockfile.is_symlink():
                        raise StoreError(f"the lockfile {request.lockfile} is not in the archive")
                    _check_lockfile(lockfile)
                    if _has_requirements(lockfile):
                        await self._pip(lockfile, staging, request.plugin_id)
                await asyncio.to_thread(_seal, staging)
                target = base / "commits" / request.commit
                # Swapped while no call of this plugin runs from the folder.
                async with self._idle(request.plugin_id):
                    if os.path.lexists(target):
                        await asyncio.to_thread(shutil.rmtree, target)
                    staging.rename(target)
            finally:
                if os.path.lexists(staging):
                    await asyncio.to_thread(shutil.rmtree, staging, True)
            self._home(base, uid)

            installed = Installed(request.plugin_id, request.commit, request.entrypoint, hosts, uid, time.time())
            async with self._registry_lock:
                registry = self._read_registry()
                entry = registry["plugins"].setdefault(request.plugin_id, {"uid": uid, "commits": {}})
                entry["uid"] = uid
                entry.setdefault("commits", {})[request.commit] = {
                    "entrypoint": request.entrypoint,
                    "hosts": hosts,
                    "installed_at": installed.installed_at,
                }
                self._write_registry(registry)
            logger.info("installed %s at %s", request.plugin_id, request.commit)
            return installed

    async def remove(self, plugin_id: str, commit: str | None = None) -> None:
        """One commit, or with none given the plugin and its homes."""
        async with self._lock(plugin_id):
            async with self._registry_lock:
                registry = self._read_registry()
                entry = registry["plugins"].get(plugin_id)
                commits = entry.get("commits", {}) if entry else {}
                if not entry or (commit is not None and commit not in commits):
                    raise NotInstalled(f"{plugin_id} is not installed")
                if commit is not None:
                    commits.pop(commit)
                gone = commit is None or not commits
                if gone:
                    registry["plugins"].pop(plugin_id)
                self._write_registry(registry)
            base = self.plugins_dir / _slug(plugin_id)
            target = base if gone else base / "commits" / str(commit)
            # No call in line starts any more. Those that run may end first.
            async with self._idle(plugin_id):
                await asyncio.to_thread(_delete, target)
            logger.info("removed %s%s", plugin_id, "" if gone else f" at {commit}")

    async def _uid(self, plugin_id: str) -> int:
        """The user of a plugin, or of one of its places, kept for good: a reinstall gets the same one."""
        async with self._registry_lock:
            registry = self._read_registry()
            uids = registry.setdefault("uids", {})
            if plugin_id not in uids:
                uids[plugin_id] = max(int(registry["next_uid"]), self.settings.first_uid)
                registry["next_uid"] = uids[plugin_id] + 1
                self._write_registry(registry)
            return int(uids[plugin_id])

    async def _pip(self, lockfile: Path, staging: Path, plugin_id: str) -> None:
        """Wheels into `staging/deps`, written by the installer user, then handed to root."""
        work = staging / ".pip"
        deps = staging / "deps"
        for folder in (work, deps):
            os.mkdir(folder, 0o700)
            if sandbox.isolated():
                os.chown(folder, self.installer_uid, self.installer_uid, follow_symlinks=False)
        argv = [
            sys.executable, "-I", "-m", "pip", "install",
            "--isolated", "--no-input", "--disable-pip-version-check", "--no-cache-dir",
            "--require-hashes", "--only-binary=:all:", "--no-deps",
            "--index-url", self.settings.package_index,
            "--target", str(deps),
            "-r", str(lockfile),
        ]
        env = self._env(work, plugin_id, list(self.settings.package_hosts), self.settings.install_timeout)
        async with self._pip_lock:
            result = await self._run_pip(argv, work, env)
        shutil.rmtree(work, True)
        if result.returncode != 0:
            tail = result.stderr.decode(errors="replace").strip().splitlines()[-5:]
            logger.warning("pip failed for %s: %s", plugin_id, "\n".join(tail))
            raise StoreError("installing the plugin's dependencies failed: " + (tail[-1] if tail else "pip error"))

    async def _run_pip(self, argv: list[str], work: Path, env: dict[str, str]) -> sandbox.Result:
        try:
            return await sandbox.run(
                argv,
                cwd=str(work),
                env=env,
                limits=sandbox.Limits(timeout=self.settings.install_timeout, memory_mb=max(self.settings.memory_mb, 1024)),
                uid=self.installer_uid,
            )
        finally:
            sandbox.kill_user(self.installer_uid)
            await asyncio.to_thread(_sweep, ["-user", str(self.installer_uid)], DELETE_TIMEOUT)

    # Calls ------------------------------------------------------------------

    def _places_of(self, plugin_id: str, queue: Queue) -> _Places:
        # Two syncs at once could fetch the same data twice.
        count = 1 if queue == "syncs" else max(1, self.settings.calls_per_plugin)
        return self._places.setdefault((plugin_id, queue), _Places(count))

    @contextlib.asynccontextmanager
    async def _idle(self, plugin_id: str) -> AsyncGenerator[None]:
        """While no call of this plugin runs, in any of its places. Only one at a time, under the plugin's `_lock`."""
        taken: list[tuple[_Places, int]] = []
        try:
            for queue in get_args(Queue):
                places = self._places_of(plugin_id, queue)
                for _ in range(places.count):
                    taken.append((places, await places.take()))
            yield
        finally:
            for places, place in taken:
                places.give_back(place)

    async def call(
        self,
        plugin_id: str,
        method: str,
        params: dict[str, Any],
        *,
        secrets: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        securo: dict[str, Any] | None = None,
        commit: str | None = None,
        timeout: int | None = None,
        queue: Queue = "syncs",
        link: StoreLink | None = None,
    ) -> Any:
        """With `link`, the plugin can read its store, and write to it when that is writable (ADR 0118).

        What it asks to save is then in `link.writes`, for the backend to check and save.
        """
        self.get(plugin_id, commit)  # nothing to wait for when it isn't there
        timeout = min(timeout or self.settings.call_timeout, self.settings.call_timeout)
        securo = securo or {}
        request = json.dumps(
            {"method": method, "params": params, "secrets": secrets or {}, "config": config or {}, "securo": securo}
            | ({"store": {"writable": link.writable}} if link else {})
        ).encode()
        # The deadline counts from now, waiting included: the caller gives up
        # after `timeout`, so a call that waited too long must not start late.
        deadline = time.monotonic() + timeout
        places = self._places_of(plugin_id, queue)
        slots = [self._calls] if queue == "actions" else [self._long_calls, self._calls]
        try:
            place = await asyncio.wait_for(self._admit(places, slots), timeout)
        except TimeoutError as exc:
            raise PluginFailed("Timeout", f"waited {timeout}s for the plugin to be free") from exc
        try:
            # Again: it may have been removed while this call waited.
            plugin = self.get(plugin_id, commit)
            remaining = max(int(deadline - time.monotonic()), 1)
            return await self._run_call(plugin, queue, place, method, request, securo, remaining, link)
        finally:
            places.give_back(place)
            for slot in slots:
                slot.release()

    async def _admit(self, places: _Places, slots: list[asyncio.Semaphore]) -> int:
        """The plugin's own place, then the slots that all plugins share.

        In this order a call waiting for its own plugin takes no slot that
        another plugin's call could use.
        """
        place = await places.take()
        passed: list[asyncio.Semaphore] = []
        try:
            for slot in slots:
                await slot.acquire()
                passed.append(slot)
        except BaseException:
            places.give_back(place)
            for slot in passed:
                slot.release()
            raise
        return place

    async def _run_call(
        self,
        plugin: Installed,
        queue: Queue,
        place: int,
        method: str,
        request: bytes,
        securo: dict[str, Any],
        timeout: int,
        link: StoreLink | None = None,
    ) -> Any:
        plugin_id = plugin.plugin_id
        channel: sandbox.Channel | None = None
        base = self._base(plugin_id)
        uid = plugin.uid if queue == "syncs" else await self._uid(f"{plugin_id}#{queue}{place}")
        if queue == "actions":
            # What people type in a widget isn't kept. A new name each time, so nothing one call does to its home
            # can get in the way of the next.
            _mkdir_root(base / ".calls")
            home = self._home(base / ".calls", uid, uuid.uuid4().hex)
        else:
            home = self._home(base, uid, "home" if queue == "syncs" else f"home-{queue}{place}")
        # Afterwards every process of its user is killed, so nothing it started outlives the call.
        try:
            # Its store, through a socket only this process holds: there is no pass to keep or to hand on.
            channel = sandbox.Channel(link.ask) if link else None
            result = await sandbox.run(
                [sys.executable, "-I", "-S", HOST_SCRIPT, str(base / "commits" / plugin.commit), plugin.entrypoint]
                + ([str(channel.fd)] if channel else []),
                channel=channel,
                cwd=str(home),
                env=self._env(home, plugin_id, plugin.hosts, timeout, api_url=securo.get("api_url")),
                limits=sandbox.Limits(timeout=timeout, memory_mb=self.settings.memory_mb, processes=self.settings.processes),
                uid=uid,
                stdin=request,
            )
        except sandbox.CallTimeout as exc:
            raise PluginFailed("Timeout", str(exc)) from exc
        except sandbox.SandboxError as exc:
            raise PluginFailed("SandboxError", str(exc)) from exc
        finally:
            if channel:
                channel.close()
            sandbox.kill_user(uid)
            await asyncio.to_thread(_clean_up, uid, home if queue == "actions" else None)
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            reply = None
        # What the call read encrypted, and what it set encrypted even if it failed afterwards, is as secret in its
        # log and its failure message as in the store (ADR 0118).
        writes = reply.get("writes") if isinstance(reply, dict) else None
        told = reply.get("secrets") if isinstance(reply, dict) else None
        secrets = [*channel.secrets.values()] if channel else []
        if isinstance(writes, list):
            secrets += [w.get("value") for w in writes if isinstance(w, dict) and w.get("secret") is True]
        if isinstance(told, list):
            secrets += told
        error = reply.get("error") if isinstance(reply, dict) and isinstance(reply.get("error"), dict) else {}
        log = result.stderr.decode(errors="replace") if result.stderr else ""
        # The host masked the message before cutting it; this masks it again with what the runner knows.
        message = str(error.get("message", ""))[:MESSAGE_LIMIT]
        if secrets and (log or message):
            # Off the event loop: other plugins' calls go on meanwhile. The sandbox keeps a log's last LOG_LIMIT bytes.
            message, log = await asyncio.to_thread(_shown, message, log, len(result.stderr) >= sandbox.LOG_LIMIT, secrets)
        log = log[-LOG_SHOWN:]
        if log:
            logger.info("%s.%s: %s", plugin_id, method, log)
        if not isinstance(reply, dict):
            raise PluginFailed("Crashed", f"the plugin exited with code {result.returncode}")
        if not reply.get("ok"):
            raise PluginFailed(str(error.get("type", "Error")), message)
        if link is not None:
            writes = reply.get("writes")
            link.writes = writes if isinstance(writes, list) else []
        return reply.get("result")

    def _env(
        self, home: Path, plugin_id: str, hosts: list[str], ttl: int, *, api_url: str | None = None
    ) -> dict[str, str]:
        """No inherited environment: only a path, a home and, with hosts, the proxy.

        Securo's own API is reached directly over the internal network, not
        through the proxy (which refuses private addresses).
        """
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "TMPDIR": str(home),
            "LANG": "C.UTF-8",
            # Numeric libraries (numpy's OpenBLAS, MKL, OpenMP) start a thread
            # per core and reserve memory for each at import, which a call's
            # memory and process limits refuse: one thread is enough here.
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        }
        if hosts:
            token = egress_token.mint(self.settings.egress_secret, plugin_id, hosts, ttl + 30)
            proxy = f"http://plugin:{token}@{self.settings.egress_proxy}"
            env |= {"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "https_proxy": proxy, "http_proxy": proxy}
            api_host = urlsplit(api_url).hostname if api_url else None
            if api_host:
                env |= {"NO_PROXY": api_host, "no_proxy": api_host}
        return env


def _shown(message: str, log: str, log_cut: bool, secrets: list[Any]) -> tuple[str, str]:
    """A failure's message and the call's log without its encrypted values (ADR 0118), the log masked whole before it
    is cut to what is shown. Where the sandbox cut it first, half a value may sit at its start, where no mask finds it:
    that edge goes too, the length of the longest value."""
    found = forms(secrets)
    for form in found:
        message = message.replace(form, "***")
    if len(found) * len(log) > MASK_BUDGET:
        return message, "(left out: too many encrypted values to take out of it)"
    for form in found:
        log = log.replace(form, "***")
    if log_cut and found:
        log = log[len(found[0]) - 1 :]
    return message, log


def _validate(request: InstallRequest) -> list[str]:
    if not PLUGIN_ID.match(request.plugin_id):
        raise StoreError("not a plugin id")
    if not COMMIT.match(request.commit):
        raise StoreError("not a commit")
    if not ENTRYPOINT.match(request.entrypoint):
        raise StoreError("the entrypoint must look like package.module:attribute")
    if not re.match(r"^[0-9a-fA-F]{64}$", request.sha256):
        raise StoreError("not a sha256")
    try:
        return sorted({egress_token.normalize_host(h) for h in request.hosts})
    except ValueError as exc:
        raise StoreError(str(exc)) from exc


_PIP_COMMENT = re.compile(r"(^|\s+)#.*$")


def _check_lockfile(lockfile: Path) -> None:
    """Pinned packages and their hashes only.

    pip reads options from a requirements file too: `--no-binary` would
    re-enable source builds (code running at install), `-r`/`-c`/`-e` or an
    index option would pull from elsewhere. Only `--hash` is allowed, and no
    direct URL or path references.
    """
    for number, raw in enumerate(lockfile.read_text(errors="replace").splitlines(), 1):
        # A comment the way pip reads one: `#` at the start or after whitespace only.
        line = _PIP_COMMENT.sub("", raw).strip().rstrip("\\").strip()
        if not line:
            continue
        for token in line.split():
            if token.startswith("-") and not token.startswith("--hash="):
                raise StoreError(f"the lockfile may only pin packages with hashes (line {number}: {token})")
        if "://" in line or " @ " in line or line.startswith((".", "/")):
            raise StoreError(f"the lockfile may only pin packages from the index (line {number})")


def _has_requirements(lockfile: Path) -> bool:
    """pip refuses a file with nothing to install; a plugin may need nothing."""
    for line in lockfile.read_text(errors="replace").splitlines():
        line = _PIP_COMMENT.sub("", line).strip()
        if line and not line.startswith("-"):
            return True
    return False


def _inside(root: Path, relative: str) -> Path:
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts:
        raise StoreError(f"not a path inside the plugin: {relative}")
    return root.joinpath(*path.parts)


def _seal(folder: Path) -> None:
    """Hand a staged commit to root, read-only for everyone else.

    Only the installer user (pip) wrote in it, and no plugin process could
    reach it; links are dropped rather than followed all the same.
    """
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        for name in list(dirnames) + filenames:
            path = os.path.join(dirpath, name)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                os.unlink(path)
                if name in dirnames:
                    dirnames.remove(name)
                continue
            if sandbox.isolated():
                os.lchown(path, 0, 0)
            executable = stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111
            os.chmod(path, 0o755 if executable else 0o644)
        if sandbox.isolated():
            os.lchown(dirpath, 0, 0)
        os.chmod(dirpath, 0o755)


def unpack(archive: bytes, target: Path) -> None:
    """A release tarball into `target`, dropping its single top folder.

    Regular files and folders only: links, devices and anything that would
    land outside `target` are refused, as are archives that unpack too big.
    """
    try:
        tar = tarfile.open(fileobj=io.BytesIO(archive), mode="r:*")
    except tarfile.TarError as exc:
        raise StoreError("the archive is not a tarball") from exc
    with tar:
        members = []
        # Counted while reading, not after: a small gzip can hold millions of headers.
        while (member := tar.next()) is not None:
            members.append(member)
            if len(members) > MEMBER_LIMIT:
                raise StoreError("the archive has too many files")
        tops = {PurePosixPath(m.name).parts[0] for m in members if PurePosixPath(m.name).parts}
        strip = len(tops) == 1 and all(m.isdir() for m in members if m.name.rstrip("/") in tops)
        total = 0
        for member in members:
            parts = PurePosixPath(member.name).parts
            if strip:
                parts = parts[1:]
            if not parts:
                continue
            if member.name.startswith("/") or ".." in parts:
                raise StoreError(f"unsafe path in the archive: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise StoreError(f"links and special files aren't allowed: {member.name}")
            destination = target.joinpath(*parts)
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if total > UNPACKED_LIMIT:
                raise StoreError("the archive unpacks too large")
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise StoreError(f"can't read {member.name}")
            with source, open(destination, "wb") as out:
                shutil.copyfileobj(source, out)
            os.chmod(destination, 0o755 if member.mode & 0o111 else 0o644)
