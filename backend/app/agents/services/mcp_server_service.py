"""MCP servers a workspace's agents may use, beyond Securo's own (ADR 0069).

Two ways in, one list:

- by hand: a name, an address and, optionally, one header to send (an
  API key, say), kept encrypted;
- through a plugin: its manifest describes the server (address, headers,
  the fields the person fills in); installing the plugin adds it here,
  removing the plugin takes it away.

Whatever the way, a server is sent only what was configured for it: never a
Securo token, which only the built-in server gets. An address may hold a
key (some services take it in the path), so it is never logged or shown in
an error; a plugin's server is only reached on a public address.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from collections.abc import Collection
from typing import Any, Optional
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.mcp.client import BUILTIN_SERVER_NAME, MCPClient, _parse_servers, describe_error
from app.agents.models.mcp_server import AgentMcpServer
from app.agents.services.crypto import decrypt, encrypt
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins.manifest import (
    HEADER_NAME_PATTERN,
    PLACEHOLDER,
    RESERVED_HEADERS,
    McpServer,
    localized,
    parse_manifest,
)

logger = logging.getLogger(__name__)

#: How long a check waits for a server's tool list.
CHECK_TIMEOUT_SECONDS = 20
_NAME_MAX = 40


class McpServerError(ValueError):
    """What was asked can't be done; the message says why, in plain words."""


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    secret: bool
    required: bool
    value: Optional[str]
    """A setting's current value; never a secret's."""
    filled: bool


@dataclass(frozen=True)
class ServerView:
    """One server as the list shows it."""

    id: Optional[uuid.UUID]
    name: str
    label: str
    source: str
    """builtin, instance, manual or plugin."""
    address: str
    """Scheme and host only: the rest can hold a key."""
    enabled: bool
    ready: bool
    """Everything it needs is filled in."""
    plugin_id: Optional[str] = None
    description: Optional[str] = None
    header_name: Optional[str] = None
    has_secret: bool = False
    fields: tuple[Field, ...] = ()
    tool_count: Optional[int] = None
    last_error: Optional[str] = None
    checked_at: Optional[datetime] = None


# --- names ----------------------------------------------------------------------


def taken_names() -> set[str]:
    """Names the built-in and instance servers hold."""
    return {spec.name for spec in _parse_servers()} | {BUILTIN_SERVER_NAME}


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return (slug or "server")[:_NAME_MAX].strip("-") or "server"


async def _free_name(session: AsyncSession, workspace_id: uuid.UUID, wanted: str) -> str:
    """`wanted`, or `wanted-2`, `wanted-3`...: never one in use here or by the instance."""
    used = taken_names() | set(
        (await session.scalars(select(AgentMcpServer.name).where(AgentMcpServer.workspace_id == workspace_id))).all()
    )
    base = slugify(wanted)
    name, n = base, 2
    while name in used:
        suffix = f"-{n}"
        name = f"{base[: _NAME_MAX - len(suffix)]}{suffix}"
        n += 1
    return name


# --- secrets --------------------------------------------------------------------


def _open(row: AgentMcpServer) -> dict[str, str]:
    if not row.secrets:
        return {}
    try:
        data = json.loads(decrypt(row.secrets) or "{}")
    except Exception:  # noqa: BLE001 -- a key change: as if never filled in
        logger.warning("MCP server %s: its stored values can't be opened; set them again", row.name)
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _seal(values: dict[str, str]) -> Optional[str]:
    return encrypt(json.dumps(values)) if values else None


# --- plugin servers -------------------------------------------------------------


async def _plugin_manifests(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, Any]:
    """The manifests of the workspace's plugins that are on: a server of one that is off is described by none."""
    rows = await session.scalars(
        select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id, WorkspacePlugin.enabled.is_(True))
    )
    out: dict[str, Any] = {}
    for record in rows.all():
        if not record.manifest:
            continue
        try:
            out[record.plugin_id] = parse_manifest(record.manifest)
        except Exception:  # noqa: BLE001 -- a manifest this version no longer reads
            logger.warning("Installed plugin %s has a manifest this version can't read", record.plugin_id)
    return out


def _described(row: AgentMcpServer, manifests: dict[str, Any]) -> Optional[McpServer]:
    manifest = manifests.get(row.plugin_id or "")
    if manifest is None:
        return None
    return next((m for m in manifest.contributes.mcp_servers if m.key == row.plugin_key), None)


def _fill(template: str, values: dict[str, str], *, in_url: bool) -> Optional[str]:
    """`template` with each `{{field}}` replaced; None when a field it uses is empty."""
    missing = False

    def sub(match: re.Match[str]) -> str:
        nonlocal missing
        value = values.get(match.group(1), "")
        if not value:
            missing = True
            return ""
        return quote(value, safe="") if in_url else value

    out = PLACEHOLDER.sub(sub, template)
    return None if missing else out


async def of_plugin(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> list[AgentMcpServer]:
    """The servers a plugin brought, those only its other copy has included (ADR 0115)."""
    rows = await session.scalars(
        select(AgentMcpServer).where(AgentMcpServer.workspace_id == workspace_id, AgentMcpServer.plugin_id == plugin_id)
    )
    return list(rows.all())


async def follow_plugin(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plugin_id: str,
    manifest: Any,
    *,
    user_id: Optional[uuid.UUID],
    lang: str,
    dropped: Optional[Collection[str]] = None,
) -> None:
    """Make the workspace's servers match what the plugin now brings: add
    the new ones, rename the kept ones (their values stay), drop the rest.
    `manifest` is None when the plugin is removed. With `dropped`, only those
    go: another one missing from the manifest is the other copy's, public or
    local (ADR 0115), and keeps its values for when that copy is used again."""
    rows = await of_plugin(session, workspace_id, plugin_id)
    wanted = {m.key: m for m in (manifest.contributes.mcp_servers if manifest is not None else [])}
    for row in rows:
        server = wanted.pop(row.plugin_key or "", None)
        if server is None:
            if dropped is None or row.plugin_key in dropped:
                await session.delete(row)
        else:
            row.label = localized(server.name, lang)[:120]
    for key, server in wanted.items():
        session.add(
            AgentMcpServer(
                workspace_id=workspace_id,
                name=await _free_name(session, workspace_id, key),
                label=localized(server.name, lang)[:120],
                source="plugin",
                plugin_id=plugin_id,
                plugin_key=key,
                created_by=user_id,
            )
        )
    await session.flush()


# --- reading --------------------------------------------------------------------


def _address(url: str) -> str:
    """Scheme, host and port: never the user information or the path."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    if not parts.scheme or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def _connection(row: AgentMcpServer, manifests: dict[str, Any]) -> Optional[tuple[str, dict[str, str]]]:
    """The address and headers to use; None while something it needs is missing."""
    values = _open(row)
    if row.source == "manual":
        if not row.url:
            return None
        headers: dict[str, str] = {}
        if row.header_name:
            if not values.get("header"):
                return None
            # Saved before the scheme was added for a bare key: added here too.
            headers[row.header_name] = _header_value(row.header_name, values["header"])
        return row.url, headers
    server = _described(row, manifests)
    if server is None:
        return None
    url = _fill(server.url, values, in_url=True)
    if url is None:
        return None
    headers = {}
    for name, template in server.headers.items():
        value = _fill(template, values, in_url=False)
        if value is None:
            return None
        headers[name] = value
    required = [f.key for f in server.fields if f.required]
    if any(not values.get(k) for k in required):
        return None
    return url, headers


def _view(row: AgentMcpServer, manifests: dict[str, Any], lang: str) -> ServerView:
    ready = _connection(row, manifests) is not None
    values = _open(row)
    if row.source == "plugin":
        server = _described(row, manifests)
        fields = tuple(
            Field(
                key=f.key,
                label=localized(f.label, lang),
                secret=f.secret,
                required=f.required,
                value=None if f.secret else values.get(f.key),
                filled=bool(values.get(f.key)),
            )
            for f in (server.fields if server else [])
        )
        return ServerView(
            id=row.id, name=row.name, label=row.label, source="plugin",
            address=_address(server.url) if server else "",
            enabled=row.enabled, ready=ready, plugin_id=row.plugin_id,
            description=localized(server.description, lang) if server and server.description else None,
            fields=fields, tool_count=row.tool_count, last_error=row.last_error, checked_at=row.checked_at,
        )
    return ServerView(
        id=row.id, name=row.name, label=row.label, source="manual", address=_address(row.url or ""),
        enabled=row.enabled, ready=ready, header_name=row.header_name, has_secret=bool(values.get("header")),
        tool_count=row.tool_count, last_error=row.last_error, checked_at=row.checked_at,
    )


async def list_servers(session: AsyncSession, workspace_id: uuid.UUID, *, lang: str = "en") -> list[ServerView]:
    """Every MCP server this workspace's agents can reach: Securo's own, the
    instance's (set by whoever runs it) and the workspace's."""
    out = [
        ServerView(id=None, name=BUILTIN_SERVER_NAME, label="Securo", source="builtin", address="", enabled=True, ready=True)
    ]
    for spec in _parse_servers():
        if spec.name == BUILTIN_SERVER_NAME:
            continue
        out.append(ServerView(
            id=None, name=spec.name, label=spec.name, source="instance", address=_address(spec.url),
            enabled=True, ready=True,
        ))
    manifests = await _plugin_manifests(session, workspace_id)
    rows = await session.scalars(
        select(AgentMcpServer).where(AgentMcpServer.workspace_id == workspace_id).order_by(AgentMcpServer.created_at)
    )
    off = set(
        await session.scalars(
            select(WorkspacePlugin.plugin_id).where(
                WorkspacePlugin.workspace_id == workspace_id, WorkspacePlugin.enabled.is_(False)
            )
        )
    )
    # A server keeps its row and its values while its plugin is off, or while only the
    # plugin's other copy has it (ADR 0115), and isn't offered.
    out.extend(
        _view(row, manifests, lang)
        for row in rows.all()
        if row.plugin_id not in off and (row.plugin_id not in manifests or _described(row, manifests) is not None)
    )
    return out


async def get(session: AsyncSession, workspace_id: uuid.UUID, server_id: uuid.UUID) -> Optional[AgentMcpServer]:
    return await session.scalar(
        select(AgentMcpServer).where(AgentMcpServer.id == server_id, AgentMcpServer.workspace_id == workspace_id)
    )


async def view_of(session: AsyncSession, row: AgentMcpServer, *, lang: str = "en") -> ServerView:
    return _view(row, await _plugin_manifests(session, row.workspace_id), lang)


# --- changing -------------------------------------------------------------------


def _check_url(url: str) -> str:
    url = (url or "").strip()
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 -- parsing the port is what refuses a bad one
    except ValueError as exc:
        raise McpServerError("That address can't be read") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise McpServerError("The address must start with http:// or https://")
    if parts.username or parts.password:
        raise McpServerError("Put credentials in the header, not in the address")
    if len(url) > 2000:
        raise McpServerError("The address is too long")
    return url


def _header_value(name: Optional[str], value: str) -> str:
    """The value to send. A bare key pasted for `Authorization` gets the
    usual `Bearer ` scheme in front: a value with a space already names one."""
    value = (value or "").strip()
    if name and name.lower() == "authorization" and value and " " not in value:
        return f"Bearer {value}"
    return value


def _check_header(name: Optional[str]) -> Optional[str]:
    name = (name or "").strip() or None
    if name is None:
        return None
    if not re.fullmatch(HEADER_NAME_PATTERN, name) or name.lower() in RESERVED_HEADERS:
        raise McpServerError(f"{name} can't be used as the header")
    return name


async def create_manual(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    label: str,
    url: str,
    header_name: Optional[str] = None,
    header_value: Optional[str] = None,
) -> AgentMcpServer:
    label = (label or "").strip()
    if not label:
        raise McpServerError("Give the server a name")
    header = _check_header(header_name)
    if header and not (header_value or "").strip():
        raise McpServerError("Fill in the header's value")
    row = AgentMcpServer(
        workspace_id=workspace_id,
        name=await _free_name(session, workspace_id, label),
        label=label[:120],
        source="manual",
        url=_check_url(url),
        header_name=header,
        secrets=_seal({"header": _header_value(header, header_value)}) if header and header_value else None,
        created_by=user_id,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def update(
    session: AsyncSession,
    row: AgentMcpServer,
    *,
    label: Optional[str] = None,
    url: Optional[str] = None,
    header_name: Optional[str] = None,
    header_value: Optional[str] = None,
    clear_header: bool = False,
    enabled: Optional[bool] = None,
    values: Optional[dict[str, Any]] = None,
) -> AgentMcpServer:
    """Change what the person may change. A secret left blank keeps what it had."""
    if enabled is not None:
        row.enabled = enabled
    if label is not None:
        if not label.strip():
            raise McpServerError("Give the server a name")
        row.label = label.strip()[:120]
    changed = False
    if row.source == "manual":
        if values:
            raise McpServerError("This server has no fields: it was added by hand")
        if url is not None:
            row.url, changed = _check_url(url), True
        if clear_header:
            row.header_name, row.secrets, changed = None, None, True
        elif header_name is not None:
            new_header = _check_header(header_name)
            if new_header is None:
                row.header_name, row.secrets = None, None
            else:
                kept = _open(row).get("header") if new_header == row.header_name else None
                secret = (header_value or "").strip() or kept
                if not secret:
                    raise McpServerError("Fill in the header's value")
                row.header_name, row.secrets = new_header, _seal({"header": _header_value(new_header, secret)})
            changed = True
        elif header_value and row.header_name:
            row.secrets, changed = _seal({"header": _header_value(row.header_name, header_value)}), True
    else:
        if url is not None or header_name is not None or header_value is not None or clear_header:
            raise McpServerError("Its plugin decides where it is and what it sends")
        if values is not None:
            server = _described(row, await _plugin_manifests(session, row.workspace_id))
            if server is None:
                raise McpServerError("Its plugin is no longer installed")
            known = {f.key: f for f in server.fields}
            unknown = set(values) - set(known)
            if unknown:
                raise McpServerError(f"Unknown fields: {', '.join(sorted(unknown))}")
            current = _open(row)
            for key, field in known.items():
                given = values.get(key)
                given = given.strip() if isinstance(given, str) else ""
                if given:
                    current[key] = given
                elif not field.secret and key in values:
                    current.pop(key, None)  # a setting emptied on purpose
            missing = [f.key for f in server.fields if f.required and not current.get(f.key)]
            if missing:
                raise McpServerError(f"Fill in: {', '.join(missing)}")
            row.secrets, changed = _seal(current), True
    if changed:
        # What was found before was about the old settings.
        row.tool_count, row.last_error, row.checked_at = None, None, None
    await session.commit()
    await session.refresh(row)
    return row


async def delete(session: AsyncSession, row: AgentMcpServer) -> None:
    if row.source == "plugin":
        raise McpServerError("Remove its plugin to remove this server")
    await session.delete(row)
    await session.commit()


# --- reaching -------------------------------------------------------------------


async def _public(host: str) -> bool:
    """Every address `host` resolves to is a public one."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            return False
    return True


async def _client(row: AgentMcpServer, manifests: dict[str, Any]) -> tuple[Optional[MCPClient], Optional[str]]:
    """A client for the server, or why there is none."""
    found = _connection(row, manifests)
    if found is None:
        return None, "needs_setup"
    url, headers = found
    if row.source == "plugin" and not await _public(urlsplit(url).hostname or ""):
        # A catalog plugin's server is only ever on the internet: never
        # this machine or its network. Checked here to say so early; the
        # connection itself goes only to an address it checked
        # (PublicOnlyTransport), so a later answer can't move it.
        return None, "not_public"
    return MCPClient(name=row.name, url=url, headers=headers, public_only=row.source == "plugin"), None


async def clients_for(session: AsyncSession, workspace_id: uuid.UUID) -> list[MCPClient]:
    """Clients for the workspace's enabled servers that have what they need."""
    rows = list(
        (
            await session.scalars(
                select(AgentMcpServer).where(
                    AgentMcpServer.workspace_id == workspace_id, AgentMcpServer.enabled.is_(True)
                )
            )
        ).all()
    )
    if not rows:
        return []
    manifests = await _plugin_manifests(session, workspace_id)
    out = []
    taken = taken_names()
    for row in rows:
        if row.name in taken:
            continue  # the instance claimed the name since: it keeps it
        client, why = await _client(row, manifests)
        if client is not None:
            out.append(client)
        elif why == "not_public":
            logger.warning("MCP server %s is not on a public address; it is skipped", row.name)
    return out


async def check(session: AsyncSession, row: AgentMcpServer) -> list[dict[str, str]]:
    """Ask the server for its tools now, and keep what was found."""
    client, why = await _client(row, await _plugin_manifests(session, row.workspace_id))
    tools: list[dict[str, str]] = []
    if client is None:
        error = "Fill in what it needs first" if why == "needs_setup" else "Its address is not a public one"
        row.tool_count = None
    else:
        try:
            handles = await asyncio.wait_for(client.list_tools(token=""), timeout=CHECK_TIMEOUT_SECONDS)
            tools = [{"name": h.name, "description": h.description} for h in handles]
            error = None
            row.tool_count = len(handles)
        except Exception as exc:  # noqa: BLE001 -- said to the person, plainly
            error = "Timed out" if isinstance(exc, asyncio.TimeoutError) else describe_error(client, exc)
            row.tool_count = None
    row.last_error = error[:300] if error else None
    row.checked_at = datetime.now(timezone.utc)
    await session.commit()
    return tools
