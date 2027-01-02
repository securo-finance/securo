"""Minimal JSON-RPC 2.0 MCP client used by the agent runtime.

Talks to one or more MCP servers (Securo's built-in + any user-supplied).
Per call, mints a short-lived JWT scoped to (user_id, conversation_id).
"""
from __future__ import annotations

import base64
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Optional

import httpcore
import httpx

from app.agents.config import get_agent_settings
from app.agents.mcp.auth import extra_server_audience, mint_token
from app.agents.providers.base import ToolDefinition

logger = logging.getLogger(__name__)


@dataclass
class ToolHandle:
    """One discovered tool, with the server it belongs to and its schema."""
    server: str
    name: str
    description: str
    parameters: dict[str, Any]
    is_proposal: bool = False


@dataclass
class _ServerSpec:
    name: str
    url: str


BUILTIN_SERVER_NAME = "securo"


# agent_tools.server's and agent_tools.tool_name's lengths.
_MAX_SERVER_NAME = 500
_MAX_TOOL_NAME = 255


def _parse_servers() -> list[_ServerSpec]:
    s = get_agent_settings()
    out = [_ServerSpec(name=BUILTIN_SERVER_NAME, url=s.builtin_mcp_url)]
    extra = (s.extra_mcp_servers or "").strip()
    if extra:
        for raw in extra.split(","):
            raw = raw.strip()
            if not raw:
                continue
            if "|" in raw:
                url, name = raw.split("|", 1)
            else:
                url, name = raw, raw
            name = name.strip()
            if name == BUILTIN_SERVER_NAME:
                # The built-in name is reserved: an extra server registered
                # under it would replace the built-in one in the registry and
                # receive tokens the built-in server accepts.
                logger.warning(
                    "Ignoring extra MCP server %r: the name %r is reserved "
                    "for the built-in server.",
                    url.strip(),
                    BUILTIN_SERVER_NAME,
                )
                continue
            if len(name) > _MAX_SERVER_NAME:
                # agent_tools.server holds the name as is; never truncated,
                # since it routes calls.
                logger.warning(
                    "Ignoring extra MCP server %r: its name is longer than %d characters; "
                    "give it a shorter alias (url|alias).",
                    url.strip()[:80],
                    _MAX_SERVER_NAME,
                )
                continue
            if not name or "__" in name or name.endswith("_"):
                # Tools are called as `<server>__<tool>`, split at the first
                # "__". A server name holding "__" or ending in "_" makes that
                # split land elsewhere, so a call could reach another server.
                logger.warning(
                    "Ignoring extra MCP server %r: its name %r can't contain '__' or end with '_'.",
                    url.strip(),
                    name,
                )
                continue
            out.append(_ServerSpec(name=name, url=url.strip()))
    return out


MODERN_PROTOCOL_VERSION = "2026-07-28"
# What a legacy server is offered in a handshake (`initialize`), for the
# ones that keep a session (Streamable HTTP with `Mcp-Session-Id`).
LEGACY_PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "securo-agent-runtime", "version": "0.2.0"}
# `_meta` key the built-in server puts its per-tool extras under. Mirrors
# mcp_server.protocol.TOOL_META_KEY; not imported, because this module also
# talks to third-party servers and must not depend on the server package.
_SECURO_TOOL_META_KEY = "com.usesecuro/tool"

# JSON-RPC error codes a *modern* (2026-07-28+) server uses to refuse a
# request it did understand. Seeing one means "fix the request", never
# "fall back to the legacy protocol".
_MODERN_REFUSAL_CODES = frozenset({-32020, -32021, -32022})

_HEADER_SAFE = re.compile(r"^[\x20-\x7e\t]*$")


def _encode_header_value(value: str) -> str:
    """The spec's `=?base64?…?=` sentinel for values unsafe as a header."""
    if _HEADER_SAFE.match(value) and value == value.strip() and not (
        value.startswith("=?base64?") and value.endswith("?=")
    ):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def _is_modern_refusal(status: int, data: Any) -> bool:
    """Whether a 4xx body identifies a modern MCP server.

    Per the 2026-07-28 backward-compatibility rules, a dual-era client that
    gets 400/404/405 inspects the body: a recognised modern JSON-RPC error
    means the server is modern and the request should be corrected; anything
    else — an empty body, HTML, a bare framework error — means a legacy
    server, and the client falls back.
    """
    if not isinstance(data, dict) or not isinstance(data.get("error"), dict):
        return False
    code = data["error"].get("code")
    if code in _MODERN_REFUSAL_CODES:
        return True
    # 404 + Method not found, and 400 + Invalid params (missing `_meta`),
    # are how a modern server answers; a legacy server does not send them.
    return (status == 404 and code == -32601) or (status == 400 and code == -32602)


class NotPublic(httpx.ConnectError):
    """The host resolves to an address on this machine or its network."""


class _PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Connects only to public addresses, and to the very address it checked.

    Resolving once to check and again to connect would let a host answer
    with a public address first and a private one next (DNS rebinding). Here
    the name is resolved once, every address is checked, and the connection
    goes to one of those addresses; TLS still checks the certificate against
    the host's name.
    """

    def __init__(self) -> None:
        from httpcore._backends.anyio import AnyIOBackend

        self._inner = AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        import asyncio

        try:
            # Resolving counts against the connect timeout too.
            async with asyncio.timeout(timeout):
                return await self._connect(host, port, timeout, local_address, socket_options)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("timed out connecting") from exc

    async def _connect(self, host, port, timeout, local_address, socket_options):
        import asyncio
        import ipaddress
        import socket

        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
        if not addresses or any(
            not ipaddress.ip_address(a).is_global or ipaddress.ip_address(a).is_multicast for a in addresses
        ):
            raise httpcore.ConnectError("not a public address")
        # Every checked address in turn (an unreachable IPv6 one must not
        # hide a working IPv4 one), and never one that wasn't checked.
        last: Exception = httpcore.ConnectError("could not connect")
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        raise last

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("not a public address")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PublicOnlyTransport(httpx.AsyncHTTPTransport):
    """An httpx transport that reaches only public addresses (see above)."""

    def __init__(self) -> None:
        super().__init__()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(), network_backend=_PublicOnlyBackend()
        )


def _parse_sse(text: str, request_id: Any) -> Any:
    """Pull the JSON-RPC response for `request_id` out of an SSE body.

    A modern server may answer any request with a request-scoped event
    stream: optional notifications, then the response. The built-in server
    never streams, but a user-supplied one can.
    """
    data_lines: list[str] = []
    found: Any = None

    def flush() -> None:
        nonlocal found
        if not data_lines:
            return
        try:
            message = json.loads("\n".join(data_lines))
        except ValueError:
            message = None
        data_lines.clear()
        if isinstance(message, dict) and message.get("id") == request_id and (
            "result" in message or "error" in message
        ):
            found = message

    for line in text.splitlines():
        if line == "":
            flush()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    flush()
    return found


class MCPClient:
    """Single-server JSON-RPC client. One instance per server URL.

    Dual-era, as the 2026-07-28 spec recommends for clients that must work
    with servers of either generation: every request is first sent in the
    modern shape (`_meta` protocol fields plus the mirrored `MCP-Protocol-
    Version`, `Mcp-Method` and `Mcp-Name` headers). A 4xx that is not a
    modern refusal marks the server legacy, and the request is resent in the
    original plain shape. The era is remembered per instance so the probe
    happens once, not on every call.
    """

    def __init__(
        self, *, name: str, url: str, headers: Optional[dict[str, str]] = None, public_only: bool = False,
    ):
        self.name = name
        self.url = url
        # A catalog plugin's server: reached only on public addresses (ADR 0069).
        self.public_only = public_only
        # A workspace's own server (ADR 0069): these headers, and never a
        # Securo token. None for the built-in and instance servers.
        self.headers = headers
        self._next_id = 0
        # None until the first exchange settles which protocol era the
        # server speaks; then "modern" or "legacy".
        self._era: Optional[str] = None
        # A legacy server that wants a handshake: its session and the
        # protocol version it agreed to. Set by `_handshake`, on demand.
        self._session_id: Optional[str] = None
        self._legacy_version: Optional[str] = None
        self._handshaken = False

    @property
    def safe_url(self) -> str:
        """The address as logs may show it: a workspace server's path or
        query can hold a key (some services take it there), so only its
        scheme and host."""
        if self.headers is None:
            return self.url
        from urllib.parse import urlsplit

        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.hostname or ''}/…"

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _post(self, method: str, params: dict[str, Any], *, token: str) -> Any:
        if self._era != "legacy":
            status, data = await self._send_modern(method, params, token=token)
            if status < 400:
                self._era = "modern"
                return self._unwrap(data, modern=True)
            if _is_modern_refusal(status, data):
                self._era = "modern"
                raise RuntimeError(f"MCP {self.name} error: {data['error']}")
            if status not in (400, 404, 405):
                # Auth failures, server errors: not an era signal.
                raise RuntimeError(f"MCP {self.name} HTTP {status}")
            self._era = "legacy"
        return await self._send_legacy(method, params, token=token)

    async def _send_modern(self, method: str, params: dict[str, Any], *, token: str) -> tuple[int, Any]:
        request_id = self._id()
        body_params = dict(params)
        body_params["_meta"] = {
            **(params.get("_meta") or {}),
            "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": body_params}
        headers = {
            **self._auth(token),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MODERN_PROTOCOL_VERSION,
            "Mcp-Method": method,
        }
        if method == "tools/call" and isinstance(params.get("name"), str):
            headers["Mcp-Name"] = _encode_header_value(params["name"])
        async with self._http() as client:
            resp = await client.post(self.url, json=payload, headers=headers)
            content_type = (getattr(resp, "headers", None) or {}).get("content-type", "")
            if "text/event-stream" in content_type:
                return resp.status_code, _parse_sse(resp.text, request_id)
            try:
                data = resp.json()
            except ValueError:
                data = None
            return resp.status_code, data

    async def _send_legacy(self, method: str, params: dict[str, Any], *, token: str) -> Any:
        """A request in the plain shape. Sent as is first: plain servers need
        nothing more. A server that refuses it may want a handshake first
        (`initialize`, then its `Mcp-Session-Id` on every request): done
        once, then the request goes again. An expired session (404) gets a
        new handshake, once."""
        status, data = await self._legacy_exchange(method, params, token=token)
        if status < 400 and not self._handshaken and not self._wants_handshake(status, data):
            # It answered a plain request: it needs no handshake, ever. A
            # later tool error is the tool's, and is never replayed.
            self._handshaken = True
        elif not self._handshaken and self._wants_handshake(status, data):
            if await self._handshake(token=token):
                status, data = await self._legacy_exchange(method, params, token=token)
        elif status == 404 and self._session_id is not None:
            self._session_id, self._handshaken = None, False
            if await self._handshake(token=token):
                status, data = await self._legacy_exchange(method, params, token=token)
        if status >= 400:
            # Not raise_for_status: its message carries the address, key and all.
            raise RuntimeError(f"MCP {self.name} HTTP {status}")
        return self._unwrap(data, modern=False)

    def _legacy_headers(self, token: str) -> dict[str, str]:
        headers = {
            **self._auth(token),
            "Content-Type": "application/json",
            # Streamable HTTP servers answer in JSON or as an event stream.
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        if self._legacy_version is not None:
            headers["MCP-Protocol-Version"] = self._legacy_version
        return headers

    async def _legacy_exchange(
        self, method: str, params: dict[str, Any], *, token: str, notification: bool = False,
    ) -> tuple[int, Any]:
        request_id = None if notification else self._id()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            payload["id"] = request_id
        async with self._http() as client:
            resp = await client.post(self.url, json=payload, headers=self._legacy_headers(token))
            headers = getattr(resp, "headers", None) or {}
            if method == "initialize" and headers.get("mcp-session-id"):
                self._session_id = str(headers.get("mcp-session-id"))
            if notification:
                return resp.status_code, None
            if "text/event-stream" in headers.get("content-type", ""):
                return resp.status_code, _parse_sse(resp.text, request_id)
            try:
                return resp.status_code, resp.json()
            except ValueError:
                return resp.status_code, None

    @staticmethod
    def _wants_handshake(status: int, data: Any) -> bool:
        """The refusal of a server that expects `initialize` first: an HTTP
        4xx that isn't about credentials (refused before anything ran), or a
        JSON-RPC error that says so. Any other error is the request's own,
        and resending it could run a tool twice."""
        if status in (400, 404, 405, 406):
            return True
        error = data.get("error") if status < 400 and isinstance(data, dict) else None
        message = str(error.get("message", "")).lower() if isinstance(error, dict) else ""
        return any(word in message for word in ("session", "not initialized", "initialize"))

    async def _handshake(self, *, token: str) -> bool:
        """`initialize`, then `notifications/initialized`. False when the
        server doesn't take it either: the original refusal then stands."""
        status, data = await self._legacy_exchange(
            "initialize",
            {"protocolVersion": LEGACY_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
            token=token,
        )
        # Settled only once the server answered: a timeout or a dropped
        # connection leaves the next request free to shake hands again.
        self._handshaken = True
        result = data.get("result") if isinstance(data, dict) else None
        if status >= 400 or not isinstance(result, dict):
            self._session_id = None
            if status in (401, 403) or _refused_credentials(data):
                # The handshake says why the first request failed: the
                # credentials. Said as a status, never in the server's words.
                raise RuntimeError(f"MCP {self.name} HTTP 401")
            return False
        version = result.get("protocolVersion")
        self._legacy_version = version if isinstance(version, str) and _HEADER_SAFE.match(version) else None
        try:
            status, _ = await self._legacy_exchange("notifications/initialized", {}, token=token, notification=True)
        except BaseException:
            self._forget_session()
            raise
        if status >= 400:
            # A handshake the server didn't take in full is no handshake.
            self._forget_session()
            return False
        return True

    def _forget_session(self) -> None:
        """Back to before the handshake: the next request may shake hands again."""
        self._session_id, self._legacy_version, self._handshaken = None, None, False

    def _http(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(60.0, connect=10.0)
        if self.public_only:
            return httpx.AsyncClient(timeout=timeout, transport=PublicOnlyTransport())
        return httpx.AsyncClient(timeout=timeout)

    def _auth(self, token: str) -> dict[str, str]:
        if self.headers is not None:
            return dict(self.headers)
        return {"Authorization": f"Bearer {token}"}

    def _unwrap(self, data: Any, *, modern: bool) -> Any:
        if not isinstance(data, dict):
            raise RuntimeError(f"MCP {self.name} returned no JSON-RPC response")
        if "error" in data and data["error"]:
            raise RuntimeError(f"MCP {self.name} error: {data['error']}")
        result = data.get("result")
        if modern and isinstance(result, dict) and result.get("resultType") == "input_required":
            # Multi round-trip requests (the server asking the client for
            # input mid-call) are not something the agent runtime can answer.
            raise RuntimeError(f"MCP {self.name} asked for client input, which is not supported")
        return result

    async def list_tools(self, *, token: str) -> list[ToolHandle]:
        result = await self._post("tools/list", {}, token=token)
        out: list[ToolHandle] = []
        for t in (result or {}).get("tools", []):
            name = t.get("name") or ""
            if len(name) > _MAX_TOOL_NAME:
                # agent_tools.tool_name holds the name as is: a longer one
                # can't be recorded, and truncating would call another tool.
                logger.warning(
                    "Ignoring tool %r from MCP server %r: names over %d characters aren't supported.",
                    name[:60] + "...", self.name, _MAX_TOOL_NAME,
                )
                continue
            meta = t.get("_meta") if isinstance(t.get("_meta"), dict) else {}
            extras = meta.get(_SECURO_TOOL_META_KEY) or t.get("_securo") or {}
            out.append(ToolHandle(
                server=self.name,
                name=name,
                description=t.get("description") or "",
                parameters=t.get("inputSchema") or {"type": "object", "properties": {}},
                is_proposal=bool(extras.get("is_proposal", False)),
            ))
        return out

    async def call_tool(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        token: str,
    ) -> dict[str, Any]:
        result = await self._post("tools/call", {"name": name, "arguments": arguments}, token=token)
        # Prefer structuredContent when present (our server emits both).
        if isinstance(result, dict) and "structuredContent" in result:
            return {
                "ok": not bool(result.get("isError")),
                "data": result.get("structuredContent"),
                "text": _join_text(result.get("content")),
            }
        return {"ok": not bool((result or {}).get("isError")), "data": result, "text": ""}


def _refused_credentials(data: Any) -> bool:
    """A JSON-RPC error that says the request needs authorization."""
    error = data.get("error") if isinstance(data, dict) else None
    message = str(error.get("message", "")) if isinstance(error, dict) else ""
    lowered = message.lower()
    return "401" in message or "unauthorized" in lowered or "requires authorization" in lowered


def describe_error(client: MCPClient, exc: BaseException) -> str:
    """What went wrong, safe to log or show: for a workspace server, never
    the address (it can hold a key), only what kind of failure it was."""
    if getattr(client, "headers", None) is None:
        return str(exc)
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "could not connect"
    message = str(exc)
    if isinstance(exc, RuntimeError) and message.startswith(f"MCP {client.name} "):
        if message.startswith(f"MCP {client.name} HTTP "):
            return message.splitlines()[0][:60]  # ours: the status alone
        # An error the server sent may quote anything, its address and key
        # included: say only that it refused.
        return f"MCP {client.name}: the server returned an error"
    return type(exc).__name__


def _join_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts = []
    for c in content:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(str(c.get("text") or ""))
    return "\n".join(parts)


class MCPRegistry:
    """Aggregates tools from multiple MCP servers and routes calls. The
    namespacing convention is `<server>.<tool>` to avoid collisions when
    two servers expose tools with the same name.
    """

    # Servers the last discover() could not reach. A partial tool list must
    # not be recorded as an agent's whole tool list.
    unreachable: tuple[str, ...] = ()

    def __init__(self):
        self._servers: dict[str, MCPClient] = {}
        for spec in _parse_servers():
            self._servers[spec.name] = MCPClient(name=spec.name, url=spec.url)

    def server_names(self) -> list[str]:
        return list(self._servers.keys())

    def add_server(self, client: MCPClient) -> None:
        """A workspace's own server. Never under a name already taken: the
        built-in and instance servers keep theirs."""
        self._servers.setdefault(client.name, client)

    async def add_workspace_servers(self, session: Any, workspace_id: Optional[uuid.UUID]) -> None:
        """The MCP servers this workspace added, by hand or through a plugin."""
        # A registry used again, for another workspace, never keeps the last
        # one's servers.
        for name in getattr(self, "_workspace_names", ()):
            self._servers.pop(name, None)
        self._workspace_names: set[str] = set()
        if workspace_id is None:
            return
        from app.agents.services import mcp_server_service

        for client in await mcp_server_service.clients_for(session, workspace_id):
            if client.name not in self._servers:
                self.add_server(client)
                self._workspace_names.add(client.name)

    @staticmethod
    def _token_for(server_name: str, **claims: Any) -> str:
        """Mint a token only `server_name` accepts.

        The built-in server gets its own audience. Every other server gets
        an audience bound to its name, so a third-party server cannot replay
        what it receives against the built-in one and read the workspace.
        """
        if server_name == BUILTIN_SERVER_NAME:
            return mint_token(**claims)
        return mint_token(audience=extra_server_audience(server_name), **claims)

    def _token(self, client: MCPClient, **claims: Any) -> str:
        # A workspace's server sends its own headers: no Securo token is minted for it.
        return "" if getattr(client, "headers", None) is not None else self._token_for(client.name, **claims)

    async def discover(
        self,
        *,
        user_id: uuid.UUID,
        workspace_id: Optional[uuid.UUID] = None,
        conversation_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
    ) -> list[ToolHandle]:
        claims = dict(
            user_id=user_id,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
        )
        out: list[ToolHandle] = []
        unreachable: list[str] = []
        for server_name, client in self._servers.items():
            try:
                tools = await client.list_tools(token=self._token(client, **claims))
            except Exception as exc:
                unreachable.append(server_name)
                # A server that can't be reached costs the agent every tool it
                # exposes, and the chat still answers, just without any data.
                # Say so in the log: otherwise the only symptom is an assistant
                # claiming it can't see anything.
                logger.warning(
                    "MCP server %r unreachable at %s (%s). Its tools are "
                    "unavailable for this conversation.",
                    client.name,
                    getattr(client, "safe_url", client.url),
                    describe_error(client, exc),
                )
                continue
            out.extend(tools)
        self.unreachable = tuple(unreachable)
        return out

    def complete_pairs(self, handles: list[ToolHandle]) -> Optional[list[tuple[str, str]]]:
        """(server, tool_name) pairs of `handles` when the discovery that
        produced them reached every server, else None."""
        if self.unreachable or not handles:
            return None
        return list(dict.fromkeys((h.server, h.name) for h in handles))

    @staticmethod
    def to_provider_tools(handles: list[ToolHandle], *, allowed: Optional[set[tuple[str, str]]] = None) -> list[ToolDefinition]:
        """Convert MCP tool handles into provider-agnostic ToolDefinition.

        `allowed` is a set of (server, tool_name) pairs. When None, all are
        passed through. Tool name on the wire is `<server>__<name>` so the
        server can be recovered from the LLM's tool call.
        """
        out: list[ToolDefinition] = []
        for h in handles:
            if allowed is not None and (h.server, h.name) not in allowed:
                continue
            out.append(ToolDefinition(
                name=f"{h.server}__{h.name}",
                description=h.description,
                parameters=h.parameters or {"type": "object", "properties": {}},
            ))
        return out

    async def call(
        self,
        *,
        wire_name: str,
        arguments: dict[str, Any],
        user_id: uuid.UUID,
        workspace_id: Optional[uuid.UUID] = None,
        conversation_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        # Pass agent_id so per-agent tools (search_knowledge_base) can
        # scope their results. Without this, MCP-side ctx.agent_id is
        # None and the knowledge tool refuses.
        claims = dict(
            user_id=user_id,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
        )

        # Happy path: namespaced name (server__tool).
        if "__" in wire_name:
            server, tool_name = wire_name.split("__", 1)
            client = self._servers.get(server)
            if client is not None:
                return await client.call_tool(
                    name=tool_name, arguments=arguments, token=self._token(client, **claims)
                )

        # Fallback: many LLMs drop the namespace prefix and emit just the
        # bare tool name. Resolve by scanning every registered server.
        bare = wire_name.split("__", 1)[-1]
        for server_name, client in self._servers.items():
            token = self._token(client, **claims)
            try:
                handles = await client.list_tools(token=token)
            except Exception as exc:
                logger.warning(
                    "MCP server %r unreachable at %s (%s) while resolving tool %r.",
                    server_name,
                    getattr(client, "safe_url", client.url),
                    describe_error(client, exc),
                    wire_name,
                )
                continue
            if any(h.name == bare for h in handles):
                return await client.call_tool(name=bare, arguments=arguments, token=token)

        raise ValueError(f"unknown tool: {wire_name}")
