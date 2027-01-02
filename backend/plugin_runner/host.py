"""Runs one call of a plugin. Executed in the plugin's subprocess, not imported.

    python -I -S host.py <plugin root> <entrypoint> [<store socket>]

`-I -S` leave only the standard library on the import path: not the runner's
packages, not the current directory, no environment variables for Python. This
file then adds the plugin's own wheels and source, imports the entrypoint
(`package.module:attribute`) and reads one request as JSON on stdin:

    {"method": "...", "params": {...}, "secrets": {...}, "config": {...}, "securo": {...}}

It calls `plugin.<method>(params, context)`, sync or async, and writes one JSON
reply to the original stdout: `{"ok": true, "result": ...}`, with `"writes"`
when the call saves to its store, or `{"ok": false, "error": {"type": ...,
"message": ...}}`. Anything the plugin prints goes to stderr, so it can't
corrupt the reply.

Secrets come over stdin rather than the environment or the command line, which
other processes on the machine could read. Standard library only.
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import re
import socket
import sys
from types import MappingProxyType

METHOD = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: What a failure's message keeps, cut once the store's encrypted values are masked in it, here in the call.
MESSAGE_LIMIT = 2000
#: How much of what a call set encrypted, beyond what its writes carry, its answer names for the runner to mask in
#: its log: each value once, up to this many and this much. What it printed of the rest may stay in the log.
MASK_VALUES = 1000
MASK_LIMIT = 1024 * 1024


class StoreError(Exception):
    """The store refused what the call asked of it, or this call has none. The message says which."""


#: `version` left out: the one this call read last, if it read one.
_READ = object()


def _copy(value):
    """A copy as plain JSON, or ValueError and TypeError for what isn't: NaN, a set, an object."""
    return json.loads(json.dumps(value, allow_nan=False))


class Store:
    """What the plugin keeps in this workspace, by key (ADR 0118).

    Reads ask Securo while the call runs. What the call sets or deletes stays
    here, where its own reads already find it, and Securo saves all of it
    together when the call succeeds, or none of it. Only a sync, a routine
    or an action that saves may write.
    """

    def __init__(self, fd, writable):
        self._stream = socket.socket(fileno=fd).makefile("rwb") if fd is not None else None
        self._writable = writable
        self._seen = {}
        self._mine = {}
        self._writes = {}
        self._read = {}  # the encrypted values this call was given, by key and version
        self._over = {}  # every encrypted value it wrote over, by its JSON: its own failure's message goes by them all
        self._masked = {}  # those of them named to the runner, up to MASK_VALUES and MASK_LIMIT
        self._masked_size = 0

    def _ask(self, **question):
        if self._stream is None:
            raise StoreError("this call has no store")
        try:
            self._stream.write(json.dumps(question).encode() + b"\n")
            self._stream.flush()
            line = self._stream.readline()
        except OSError:
            line = b""
        if not line:
            raise StoreError("the store can't be reached any more")
        answer = json.loads(line)
        if "error" in answer:
            raise StoreError(answer["error"])
        return answer

    def _own(self, key):
        mine = self._mine[key]
        if mine is None:
            return None
        return {"value": _copy(mine["value"]), "version": self._seen.get(key), **({"secret": True} if mine["secret"] else {})}

    def entry(self, key):
        """`{"value", "version"}`, or None when nothing is kept under `key`.

        An encrypted value also has `"secret": True`, and `"lost": True` and no
        value when Securo can't open it any more: saving it again mends it.
        What this call set is there with the version it saves from.
        """
        if key in self._mine:
            return self._own(key)
        found = self._ask(op="entry", key=key)["entry"]
        self._seen[key] = found["version"] if found else None
        if found and found.get("secret") and found.get("value") is not None:
            self._read[(key, found["version"])] = found["value"]
        return found

    def get(self, key, default=None):
        """The value, or `default` when there is none to read."""
        found = self.entry(key)
        return default if found is None or found.get("lost") else found["value"]

    def list(self, prefix="", *, after=None, limit=100, reverse=False):
        """`{"items": [{"key", "value", "version", "secret"}], "next"}`, in key order, or from the last key down.

        `next` is the `after` of the following page, None after the last. An
        encrypted value is listed without it: `entry` opens it. This call's
        own writes are in the page too, so it can hold more than `limit`.
        """
        page = self._ask(op="list", prefix=prefix, after=after, limit=limit, reverse=reverse)
        last = page["next"]
        items = [item for item in page["items"] if item["key"] not in self._mine]
        self._seen.update((item["key"], item["version"]) for item in items)
        for key in self._mine:
            own = self._own(key)
            before = after is not None and (key >= after if reverse else key <= after)
            beyond = last is not None and (key < last if reverse else key > last)
            if own is not None and key.startswith(prefix) and not before and not beyond:
                secret = own.get("secret", False)
                items.append({"key": key, "value": None if secret else own["value"], "version": own["version"], "secret": secret})
        return {"items": sorted(items, key=lambda item: item["key"], reverse=reverse), "next": last}

    def set(self, key, value, *, secret=False, version=_READ):
        """Keep `value` under `key`, encrypted when `secret`, if what is kept still has `version`.

        `version=None`: only while nothing is kept under `key`. Left out, the
        version this call read last, so a save made meanwhile isn't
        overwritten; a call that didn't read the key overwrites it.
        """
        self._may_write()
        value = _copy(value)
        self._write(key, {"op": "set", "key": key, "value": value, "secret": bool(secret)}, version)
        self._mine[key] = {"value": value, "secret": bool(secret)}

    def delete(self, key, *, version=_READ):
        """Delete what is kept under `key`, if it still has `version` (as for `set`)."""
        self._may_write()
        self._write(key, {"op": "delete", "key": key}, version)
        self._mine[key] = None

    def _may_write(self):
        if not self._writable:
            raise PermissionError("only a sync, a routine or an action that saves can write to the store")

    def _write(self, key, write, version):
        if not isinstance(key, str):
            raise TypeError("a store key is text")
        earlier = self._writes.get(key)
        if earlier is not None:
            # One call saves a key from one version: the first write of it says which.
            if version is not _READ and version != earlier.get("expect", _READ):
                raise ValueError(f"{key} was written from another version in this call")
            if "expect" in earlier:
                write["expect"] = earlier["expect"]
        elif version is not _READ:
            write["expect"] = version
        elif key in self._seen:
            write["expect"] = self._seen[key]
        if "expect" in write:
            self._seen[key] = write["expect"]
        if earlier is not None and earlier.get("secret") and not (write.get("secret") and write.get("value") == earlier["value"]):
            self._over.setdefault(json.dumps(earlier["value"], sort_keys=True), earlier["value"])
            self._mask_too(earlier["value"])
        self._writes[key] = write

    def _mask_too(self, value):
        """Name `value` to the runner for masking, once, while MASK_VALUES and MASK_LIMIT leave room."""
        if self._masked_size >= MASK_LIMIT or len(self._masked) >= MASK_VALUES:
            return
        text = json.dumps(value, sort_keys=True)
        if text not in self._masked and self._masked_size + len(text) <= MASK_LIMIT:
            self._masked[text] = value
            self._masked_size += len(text)

    def writes(self):
        return list(self._writes.values())

    def secrets(self, *, failed):
        """What this call set encrypted that its answer won't carry in `writes`, for the runner to mask.

        A failed call's answer carries no writes, so what they set encrypted is
        named too, first: the latest values are the likeliest in its message.
        """
        if not failed:
            return list(self._masked.values())
        named, size = {}, 0
        for value in [*(write["value"] for write in self._writes.values() if write.get("secret")), *self._masked.values()]:
            text = json.dumps(value, sort_keys=True)
            if text not in named and size + len(text) <= MASK_LIMIT and len(named) < MASK_VALUES:
                named[text] = value
                size += len(text)
        return list(named.values())

    def known(self):
        """Every encrypted value this call was given or set, for masking its own failure's message."""
        current = [write["value"] for write in self._writes.values() if write.get("secret")]
        return [*self._read.values(), *current, *self._over.values()]


def forms(values):
    """Every text to mask for `values`, longest first: each as it is and as `repr` and JSON escape it, as the backend's
    `mask` looks for them. Short ones would mask everything. The runner masks a call's log with it too."""
    found = set()

    def collect(value):
        if isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)
        elif isinstance(value, str):
            found.update({value, repr(value)[1:-1], json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]})
        elif value is not None and not isinstance(value, bool):
            found.add(str(value))

    collect(values)
    return sorted((form for form in found if len(form) >= 4), key=len, reverse=True)


class Context:
    """What a call gets besides its parameters. Read-only.

    `secrets` and `config` are the connection's; `securo` holds `api_url`,
    `workspace_id`, `connection_id`, `integration`, the workspace's
    `timezone` (an IANA name), the `languages` its owners, editors and
    manager read Securo in and, for plugins that declared `api_scopes`, a
    `token` limited to those scopes. `store` is what the plugin keeps in the
    workspace.
    """

    def __init__(self, secrets: dict, config: dict, securo: dict, store: Store):
        self.secrets = MappingProxyType(dict(secrets))
        self.config = MappingProxyType(dict(config))
        self.securo = MappingProxyType(dict(securo))
        self.store = store


def _load(root: str, entrypoint: str):
    for path in (os.path.join(root, "src"), root, os.path.join(root, "deps")):
        if os.path.isdir(path):
            sys.path.insert(0, path)
    module_name, _, attribute = entrypoint.partition(":")
    target = importlib.import_module(module_name)
    for part in filter(None, attribute.split(".")):
        target = getattr(target, part)
    return target


def _run(root: str, entrypoint: str, request: dict, store: Store):
    method = request.get("method")
    if not isinstance(method, str) or not METHOD.match(method):
        raise LookupError(f"not a plugin method: {method!r}")
    plugin = _load(root, entrypoint)
    handler = getattr(plugin, method, None)
    if not callable(handler):
        raise LookupError(f"the plugin has no method {method!r}")
    context = Context(request.get("secrets") or {}, request.get("config") or {}, request.get("securo") or {}, store)
    result = handler(request.get("params") or {}, context)
    if inspect.isawaitable(result):
        result = asyncio.run(_await(result))
    return result


async def _await(awaitable):
    return await awaitable


def main(argv: list[str]) -> int:
    root, entrypoint = argv[1], argv[2]
    fd = int(argv[3]) if len(argv) > 3 else None
    # Keep the real stdout for the reply and point everything else at stderr.
    reply = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    store = None
    try:
        request = json.loads(sys.stdin.read())
        granted = request.get("store")
        store = Store(fd if granted else None, bool(granted and granted.get("writable")))
        payload = {"ok": True, "result": _run(root, entrypoint, request, store)}
        if store.writes():
            payload["writes"] = store.writes()
        if secrets := store.secrets(failed=False):
            payload["secrets"] = secrets
        text = json.dumps(payload, default=str)
    except BaseException as exc:  # noqa: BLE001 - every failure is reported, not raised
        try:
            # Masked whole and then cut, here, where the plugin's own limits pay for it (ADR 0118).
            said = str(exc)
            for form in forms(store.known() if store is not None else []):
                said = said.replace(form, "***")
        except Exception:  # noqa: BLE001 - nothing unmasked goes out
            said = ""
        failed = {"ok": False, "error": {"type": type(exc).__name__, "message": said[:MESSAGE_LIMIT]}}
        # Nothing is saved after a failure: the runner only keeps these out of its log and of this message.
        try:
            secrets = store.secrets(failed=True) if store is not None else []
        except Exception:  # noqa: BLE001 - the failure is what to report
            secrets = []
        if secrets:
            failed["secrets"] = secrets
        text = json.dumps(failed, default=str)
    reply.write(text)
    reply.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
