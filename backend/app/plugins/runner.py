"""Talking to the plugin runner, where plugins with code run.

The backend never imports or executes a plugin. It hands the runner the
archive it fetched and checked, asks it to call a method, or to remove the
plugin, over the internal network and with the shared runner token. Secrets a
call needs travel in its body, never in a URL.
"""
from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import quote

import httpx

from app.core.config import get_settings

#: Seconds for a call that asks for no time of its own, as the runner would otherwise give it all of PLUGINS_CALL_TIMEOUT.
_CALL_TIMEOUT = 60
#: The runner waits that long itself; this leaves room for it.
_CALL_MARGIN = 15.0
_INSTALL_TIMEOUT = 660.0
_HEALTH_TIMEOUT = 3.0
_REACHABILITY_TTL = 15.0

#: Last `/health` probe: ((url, token), client_cls, checked_at, reachable).
_reachability_cache: tuple[tuple[str, str], object, float, bool] | None = None


class RunnerUnavailable(Exception):
    """No runner is configured, or it can't be reached."""


class RunnerTimedOut(RunnerUnavailable):
    """The runner took the request and gave no answer in time."""


class RunnerRefused(Exception):
    """The runner refused the request; the message says why."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class PluginCallFailed(Exception):
    """The plugin ran and reported an error, crashed or timed out."""

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


class StoreAccess(Protocol):
    """A call's way to its plugin's store, as `app.plugins.storage.Access` gives it (ADR 0118)."""

    writable: bool
    writes: list[Any]

    async def answer(self, question: Any) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RunnerPlugin:
    id: str
    commit: str
    hosts: list[str]


def configured() -> bool:
    settings = get_settings()
    return bool(settings.plugins_runner_url and settings.plugins_runner_token)


def reset_reachability_cache() -> None:
    """Forget the cached runner health check so the next probe contacts the runner."""
    global _reachability_cache
    _reachability_cache = None


async def reachable(*, force: bool = False) -> bool:
    """Whether the configured plugin runner currently responds to `/health`.

    Cached for a short TTL keyed by runner URL and token so listing the catalog
    stays responsive while still noticing when the runner comes up or goes down.
    """
    global _reachability_cache
    if not configured():
        return False
    settings = get_settings()
    key = (settings.plugins_runner_url, settings.plugins_runner_token)
    now = time.monotonic()
    if not force and _reachability_cache is not None:
        cached_key, cached_client, checked_at, cached_result = _reachability_cache
        if cached_key == key and cached_client is RunnerClient and (now - checked_at) < _REACHABILITY_TTL:
            return cached_result
    try:
        async with RunnerClient() as client:
            await client.health(timeout=_HEALTH_TIMEOUT)
        ok = True
    except Exception:
        ok = False
    _reachability_cache = (key, RunnerClient, time.monotonic(), ok)
    return ok


def _path(plugin_id: str) -> str:
    owner, _, name = plugin_id.partition("/")
    return f"/plugins/{quote(owner, safe='')}/{quote(name, safe='')}"


class RunnerClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        settings = get_settings()
        if not configured():
            raise RunnerUnavailable("no plugin runner is configured")
        self._client = httpx.AsyncClient(
            base_url=settings.plugins_runner_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.plugins_runner_token}"},
            timeout=30.0,
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self) -> RunnerClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, url, **kwargs)
        except httpx.ReadTimeout as exc:
            raise RunnerTimedOut(f"the plugin runner didn't answer in time: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RunnerUnavailable(f"the plugin runner can't be reached: {exc}") from exc
        if response.status_code == 401:
            raise RunnerUnavailable("the plugin runner refused the token")
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            raise RunnerRefused(str(detail or f"runner error {response.status_code}"), response.status_code)
        return response

    async def health(self, *, timeout: float = _HEALTH_TIMEOUT) -> dict[str, Any]:
        return (await self._send("GET", "/health", timeout=timeout)).json()

    async def installed(self) -> list[RunnerPlugin]:
        rows = (await self._send("GET", "/plugins")).json()
        return [RunnerPlugin(r["id"], r["commit"], list(r["hosts"])) for r in rows]

    async def install(
        self,
        plugin_id: str,
        *,
        commit: str,
        sha256: str,
        archive: bytes,
        entrypoint: str,
        lockfile: str | None,
        hosts: list[str],
    ) -> RunnerPlugin:
        metadata = {"commit": commit, "sha256": sha256, "entrypoint": entrypoint, "lockfile": lockfile, "hosts": hosts}
        response = await self._send(
            "PUT",
            _path(plugin_id),
            data={"metadata": json.dumps(metadata)},
            files={"archive": ("plugin.tar.gz", archive, "application/gzip")},
            timeout=_INSTALL_TIMEOUT,
        )
        row = response.json()
        return RunnerPlugin(row["id"], row["commit"], list(row["hosts"]))

    async def call(
        self,
        plugin_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        secrets: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        securo: dict[str, Any] | None = None,
        commit: str | None = None,
        timeout: int | None = None,
        queue: Literal["syncs", "views", "actions"] = "syncs",
        store: StoreAccess | None = None,
    ) -> Any:
        """Run `method` at `commit` (the latest installed when omitted); RunnerRefused 404 if it isn't there.

        `queue` says what for: a plugin's views and actions don't wait for its syncs, nor for each other.
        With `store`, the plugin reads its store while it runs, each read answered here (ADR 0118), and what
        it asks to save ends up in `store.writes`, only for a `store` that is writable.
        """
        body: dict[str, Any] = {
            "method": method, "params": params or {}, "secrets": secrets or {},
            "config": config or {}, "securo": securo or {}, "queue": queue, "timeout": timeout or _CALL_TIMEOUT,
        }
        if commit is not None:
            body["commit"] = commit
        if store is not None:
            body["store"] = {"writable": store.writable}
        deadline = time.monotonic() + body["timeout"] + _CALL_MARGIN
        reply = (await self._send("POST", f"{_path(plugin_id)}/call", json=body, timeout=body["timeout"] + _CALL_MARGIN)).json()
        while "read" in reply and store is not None:
            path = f"/calls/{quote(str(reply.get('call')), safe='')}"
            try:
                answer = await store.answer(reply["read"])
            except Exception:
                # So that the plugin stops at once instead of holding its place until its time is up. Not when this
                # request is being cancelled: that mustn't wait for the runner.
                with contextlib.suppress(Exception):
                    await self._send("POST", path, json={"answer": {"error": "Securo couldn't read the store", "closed": True}}, timeout=5.0)
                raise
            try:
                response = await self._send("POST", path, json={"answer": answer}, timeout=max(deadline - time.monotonic(), 1.0))
            except RunnerRefused as exc:
                # Not a lost plugin: the call itself is over, and the runner no longer has it.
                raise RunnerUnavailable(f"the plugin runner ended the call: {exc}") from None
            reply = response.json()
        if not reply.get("ok"):
            error = reply.get("error") or {}
            raise PluginCallFailed(str(error.get("type", "Error")), str(error.get("message", "")))
        writes = reply.get("writes")
        if writes:
            if store is None or not store.writable:
                raise PluginCallFailed("StoreError", "this call can't save to the plugin's store")
            store.writes = writes
        return reply.get("result")

    async def remove(self, plugin_id: str, commit: str | None = None) -> None:
        """One commit, or with none the plugin and its files altogether."""
        await self._send("DELETE", _path(plugin_id), params={"commit": commit} if commit else None)
