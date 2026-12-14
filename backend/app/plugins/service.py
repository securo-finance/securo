"""Catalog plugins in a workspace: list, plan, install, update and remove.

Installing and updating read the plugin from the catalog at the pinned
commit; the user confirms a plan for that exact commit, and applying is
refused if the catalog moved or the workspace changed since. Removing needs
no catalog at all, so a plugin can always be removed, even revoked or with
the catalog unreachable.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_store
from app.core import row_security
from app.models.app_settings import AppSetting
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.rule import Rule
from app.models.workspace import Workspace
from app.models.plugin_connection import PluginConnection
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, index, logos, runner, sync
from app.plugins.manifest import Manifest, parse_manifest, version_tuple
from app.services.category_defaults import DEFAULT_CATEGORIES, DEFAULT_GROUPS
from app.services.rule_packs import built_in_packs

logger = logging.getLogger(__name__)

#: Active post-commit disconnect holds pinning `(plugin_id, commit)` on the
#: runner so another workspace removing the same commit cannot delete its code
#: before our disconnect hook runs (ADR 0080). Kept both in-process and in
#: Redis (with crash-safe TTL) so concurrent requests across workers coordinate.
_LOCAL_DISCONNECT_HOLDS: dict[tuple[str, str], int] = {}
_DISCONNECT_HOLD_TTL_SECONDS = 300


def _disconnect_holds_set_key(plugin_id: str, commit: str) -> str:
    return f"plugin-disconnect-holds:{plugin_id}:{commit}"


def _disconnect_hold_token_key(token: str) -> str:
    return f"plugin-disconnect-hold:{token}"


def _disconnect_hold_db_prefix(plugin_id: str, commit: str) -> str:
    digest = hashlib.sha256(f"{plugin_id}\0{commit}".encode()).hexdigest()[:24]
    return f"plugin_disconnect_hold:{digest}:"


def _disconnect_hold_db_key(plugin_id: str, commit: str, token: str) -> str:
    return f"{_disconnect_hold_db_prefix(plugin_id, commit)}{token}"


def _disconnect_hold_ttl_seconds(target_count: int = 1) -> int:
    """Size a disconnect hold to cover every bounded hook call for this commit
    even if Redis renewals fail for the entire batch. A target is called a second
    time, with its fallback credentials, when the first call doesn't confirm."""
    per_hook = int(connections._DISCONNECT_TIMEOUT + runner._CALL_MARGIN) + 5
    return max(_DISCONNECT_HOLD_TTL_SECONDS, max(1, target_count) * 2 * per_hook + 60)


def _disconnect_hold_db_value(plugin_id: str, commit: str, ttl_seconds: int) -> str:
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
    return json.dumps(
        {
            "plugin_id": plugin_id,
            "commit": commit,
            "expires_at": expires_at.isoformat(),
        }
    )


async def _acquire_disconnect_hold(
    plugin_id: str,
    commit: str,
    *,
    session: AsyncSession | None = None,
    target_count: int = 1,
) -> str:
    key = (plugin_id, commit)
    token = uuid.uuid4().hex
    ttl = _disconnect_hold_ttl_seconds(target_count)
    _LOCAL_DISCONNECT_HOLDS[key] = _LOCAL_DISCONNECT_HOLDS.get(key, 0) + 1
    redis: Any = None
    set_key = _disconnect_holds_set_key(plugin_id, commit)
    token_key = _disconnect_hold_token_key(token)
    try:
        redis = await redis_store.get_redis()
        await redis.set(token_key, "1", ex=ttl)
        await redis.sadd(set_key, token)
        await redis.expire(set_key, ttl)
    except BaseException as exc:
        remaining = _LOCAL_DISCONNECT_HOLDS.get(key, 0) - 1
        if remaining <= 0:
            _LOCAL_DISCONNECT_HOLDS.pop(key, None)
        else:
            _LOCAL_DISCONNECT_HOLDS[key] = remaining
        if redis is not None and not isinstance(exc, asyncio.CancelledError):
            try:
                await redis.delete(token_key)
                await redis.srem(set_key, token)
            except Exception:  # noqa: BLE001 - TTL cleans up any partial Redis entry
                logger.debug(
                    "Couldn't clean up partial Redis disconnect hold for %s@%s",
                    plugin_id,
                    commit,
                )
        if isinstance(exc, Exception):
            logger.warning(
                "Couldn't record Redis disconnect hold for %s@%s; aborting commit",
                plugin_id,
                commit,
                exc_info=True,
            )
            raise PluginUnavailable(
                "couldn't coordinate plugin disconnect; try again"
            ) from exc
        raise
    if session is not None:
        # Persist the hold in the same DB transaction as the plugin removal/update
        # so another worker cannot delete the commit even if Redis restarts or
        # renewals fail past the Redis TTL while disconnect hooks are still running.
        session.add(
            AppSetting(
                key=_disconnect_hold_db_key(plugin_id, commit, token),
                value=_disconnect_hold_db_value(plugin_id, commit, ttl),
            )
        )
    return token


async def _release_disconnect_hold(
    plugin_id: str,
    commit: str,
    token: str,
    *,
    session: AsyncSession | None = None,
) -> None:
    key = (plugin_id, commit)
    remaining = _LOCAL_DISCONNECT_HOLDS.get(key, 0) - 1
    if remaining <= 0:
        _LOCAL_DISCONNECT_HOLDS.pop(key, None)
    else:
        _LOCAL_DISCONNECT_HOLDS[key] = remaining
    try:
        redis = await redis_store.get_redis()
        await redis.delete(_disconnect_hold_token_key(token))
        await redis.srem(_disconnect_holds_set_key(plugin_id, commit), token)
    except Exception:  # noqa: BLE001 - TTL cleans up any stale Redis entry
        logger.debug("Couldn't release Redis disconnect hold for %s@%s", plugin_id, commit)
    if session is not None:
        try:
            await session.execute(
                delete(AppSetting).where(
                    AppSetting.key == _disconnect_hold_db_key(plugin_id, commit, token)
                )
            )
            await session.commit()
        except Exception:  # noqa: BLE001 - expiry cleans up stale DB holds on crash
            await session.rollback()
            logger.debug("Couldn't release DB disconnect hold for %s@%s", plugin_id, commit)


async def notify_held_disconnect(
    session: AsyncSession, target: connections.DisconnectTarget, hold: str
) -> None:
    """Run one committed disconnect under its hold, then let the commit go.

    An uninstall or update that met the hold left the commit on the runner, so
    it is taken off here once no workspace runs it.
    """
    try:
        await connections.notify_disconnect_targets([target])
    finally:
        await _release_disconnect_hold(target.plugin_id, target.commit, hold, session=session)
        if not await row_security.plugin_commit_in_use(session, target.plugin_id, target.commit):
            await _release_code(session, target.plugin_id, target.commit)


async def _renew_disconnect_holds(
    holds: Sequence[tuple[str, str, str] | tuple[str, str, str, int]],
    *,
    session: AsyncSession | None = None,
) -> None:
    if not holds:
        return
    normalized: list[tuple[str, str, str, int]] = [
        (h[0], h[1], h[2], h[3] if len(h) > 3 else _DISCONNECT_HOLD_TTL_SECONDS)
        for h in holds
    ]
    try:
        redis = await redis_store.get_redis()
        for plugin_id, commit, token, ttl in normalized:
            set_key = _disconnect_holds_set_key(plugin_id, commit)
            await redis.set(_disconnect_hold_token_key(token), "1", ex=ttl)
            await redis.sadd(set_key, token)
            await redis.expire(set_key, ttl)
    except Exception:  # noqa: BLE001 - DB and local holds still protect the commit
        logger.debug("Couldn't renew Redis disconnect holds")
    if session is not None:
        try:
            updated = False
            for plugin_id, commit, token, ttl in normalized:
                row = await session.get(
                    AppSetting, _disconnect_hold_db_key(plugin_id, commit, token)
                )
                if row is not None:
                    row.value = _disconnect_hold_db_value(plugin_id, commit, ttl)
                    updated = True
            if updated:
                await session.commit()
        except Exception:  # noqa: BLE001 - initial batch-sized TTL still protects the commit
            await session.rollback()
            logger.debug("Couldn't renew DB disconnect holds")


async def _has_pending_disconnect_hold(
    plugin_id: str,
    commit: str,
    *,
    session: AsyncSession | None = None,
) -> bool:
    if _LOCAL_DISCONNECT_HOLDS.get((plugin_id, commit), 0) > 0:
        return True
    if session is not None:
        prefix = _disconnect_hold_db_prefix(plugin_id, commit)
        rows = list(
            (
                await session.execute(
                    select(AppSetting).where(AppSetting.key.like(f"{prefix}%"))
                )
            )
            .scalars()
            .all()
        )
        if rows:
            now = datetime.now(timezone.utc)
            expired: list[tuple[str, str]] = []
            has_active = False
            for row in rows:
                try:
                    data = json.loads(row.value)
                    if data.get("plugin_id") != plugin_id or data.get("commit") != commit:
                        continue
                    expires_at = datetime.fromisoformat(str(data["expires_at"]))
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                except Exception:  # noqa: BLE001 - fail closed on malformed hold row
                    has_active = True
                    continue
                if expires_at > now:
                    has_active = True
                else:
                    expired.append((row.key, row.value))
            if expired:
                for key, value in expired:
                    # Only the row as read: one renewed since then still holds the commit.
                    dropped = await session.execute(
                        delete(AppSetting)
                        .where(AppSetting.key == key, AppSetting.value == value)
                        .returning(AppSetting.key)
                    )
                    if dropped.scalar_one_or_none() is None:
                        has_active = True
                await session.commit()
            if has_active:
                return True
    try:
        redis = await redis_store.get_redis()
        set_key = _disconnect_holds_set_key(plugin_id, commit)
        members = await redis.smembers(set_key)
        if not members:
            return False
        for raw_token in list(members):
            token = raw_token.decode() if isinstance(raw_token, bytes) else str(raw_token)
            if await redis.get(_disconnect_hold_token_key(token)):
                return True
            await redis.srem(set_key, token)
    except Exception:  # noqa: BLE001 - fail closed so we never delete a commit mid-disconnect
        logger.warning(
            "Couldn't check Redis disconnect holds for %s@%s; deferring runner cleanup",
            plugin_id,
            commit,
        )
        return True
    return False

Action = Literal["install", "update", "remove"]


class PluginNotFound(Exception):
    pass


class PluginUnavailable(Exception):
    """The plugin can't be installed or updated here; the message says why."""


class PluginRunnerUnavailable(PluginUnavailable):
    """The plugin needs the plugin runner, which is configured but can't be reached."""


class PluginForbidden(Exception):
    """Plugins with code run on the server: only the workspace's owner adds, updates or removes them."""


class PluginChanged(Exception):
    """The catalog moved to another commit since the plan was shown."""


@dataclass(frozen=True)
class CatalogItem:
    entry: index.IndexEntry
    installed: WorkspacePlugin | None
    workspace_kind: str | None = None
    runner_ready: bool | None = None

    @property
    def supported(self) -> bool:
        return self.entry.is_supported(runner_ready=self.runner_ready)

    @property
    def fits_workspace(self) -> bool:
        return self.workspace_kind is None or self.entry.fits(self.workspace_kind)

    @property
    def update_available(self) -> bool:
        return self.installed is not None and _moves_forward(self.installed, self.entry)


@dataclass(frozen=True)
class PluginDetails:
    item: CatalogItem
    readme: str | None
    contents: dict[str, list[dict[str, Any]]] | None
    """What the plugin brings, references resolved; None when it can't be read here."""


@dataclass(frozen=True)
class CodeConsent:
    """What a plugin with code is allowed to do: what the owner agrees to."""

    network: list[dict[str, Any]]
    api_scopes: list[dict[str, Any]]
    integrations: list[dict[str, Any]]
    new_hosts: list[str]
    """On an update: hosts the current version couldn't reach."""
    new_scopes: list[str]
    connections: int
    """Connections in this workspace (removed along with the plugin)."""
    drops_code: bool = False
    """An update to a version without code: its connections go, as on removal."""
    unlinks: int = 0
    """Bank connections this change ends: their accounts stay, as manual ones."""
    mcp_servers: list[dict[str, Any]] | None = None
    """MCP servers the agents would call, and on which host (ADR 0069)."""
    runs_code: bool = True
    """False for a plugin that only describes MCP servers: nothing of it runs."""
    removed_mcp_servers: list[dict[str, Any]] | None = None
    """On an update: MCP servers the new version no longer brings."""


@dataclass(frozen=True)
class PluginPlan:
    action: Action
    plugin_id: str
    commit: str | None
    """The commit the plan installs; None when removing."""
    sync: sync.SyncPlan
    code: CodeConsent | None = None
    themes: dict[str, list[dict[str, Any]]] | None = None
    """Themes the action adds to the library (`added`) and takes out of it (`removed`)."""


async def installed_plugins(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, WorkspacePlugin]:
    rows = await session.execute(select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id))
    return {row.plugin_id: row for row in rows.scalars().all()}


async def catalog(session: AsyncSession, workspace_id: uuid.UUID) -> list[CatalogItem]:
    """Every plugin in the catalog and where this workspace stands with it: one request."""
    installed = await installed_plugins(session, workspace_id)
    async with index.http_client() as client:
        entries = await index.fetch_index(client)
    kind = await _workspace_kind(session, workspace_id)
    runner_ready: bool | None = None
    if any(entry.requires_runner for entry in entries):
        runner_ready = await runner.reachable() if runner.configured() else False
    return [CatalogItem(entry, installed.get(entry.id), kind, runner_ready) for entry in entries]


async def icon(name: str) -> index.Icon | None:
    """A plugin's icon, by its file name in the catalog; None when there's no such icon."""
    try:
        async with index.http_client() as client:
            return await index.fetch_icon(client, name)
    except index.PluginIndexError as exc:
        logger.info("Plugin icon not served: %s", exc)
        return None


async def details(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> PluginDetails:
    """One plugin, opened from the catalog: its README and everything it contains.

    Both are optional here. A README or manifest that can't be fetched or
    doesn't match its checksum leaves its part out (installing still refuses
    such a manifest) rather than hiding what the catalog does know.
    """
    installed = (await installed_plugins(session, workspace_id)).get(plugin_id)
    kind = await _workspace_kind(session, workspace_id)
    async with index.http_client() as client:
        entry = next((e for e in await index.fetch_index(client) if e.id == plugin_id), None)
        if entry is None:
            raise PluginNotFound
        runner_ready: bool | None = None
        if entry.requires_runner:
            runner_ready = await runner.reachable() if runner.configured() else False
        item = CatalogItem(entry, installed, kind, runner_ready)
        readme = await _optional(index.fetch_readme(client, entry))
        manifest = await _optional(index.fetch_manifest(client, entry)) if item.supported else None
    return PluginDetails(item, readme, contents(manifest) if manifest else None)


async def _optional(call):
    try:
        return await call
    except index.PluginIndexError as exc:
        logger.warning("Plugin details incomplete: %s", exc)
        return None


def contents(manifest: Manifest) -> dict[str, list[dict[str, Any]]]:
    """The manifest's items, with every key it references resolved to a name."""
    own_groups = {g.key: g.name for g in manifest.contributes.category_groups}
    own_categories = {c.key: c.name for c in manifest.contributes.categories}

    def ref(key: str | None, own: dict, defaults: dict) -> dict[str, Any] | None:
        if key is None:
            return None
        if key in own:
            return {"key": key, "name": own[key], "default": False}
        return {"key": key, "name": defaults[key]["names"], "default": True}

    return {
        "category_groups": [g.model_dump() for g in manifest.contributes.category_groups],
        "categories": [
            c.model_dump(exclude={"group"}) | {"group": ref(c.group, own_groups, DEFAULT_GROUPS)}
            for c in manifest.contributes.categories
        ],
        "rules": [
            {
                **rule.template(),
                "actions": [
                    action.model_dump(exclude_none=True)
                    | {"category": ref(str(action.value), own_categories, DEFAULT_CATEGORIES)
                       if action.op == "set_category" else None}
                    for action in rule.actions
                ],
            }
            for rule in manifest.contributes.rules
        ],
        "integrations": [i.model_dump() for i in manifest.contributes.integrations],
        "mcp_servers": [
            {"key": m.key, "name": m.name, "description": m.description, "host": m.host}
            for m in manifest.contributes.mcp_servers
        ],
        "themes": [t.model_dump() for t in manifest.contributes.themes],
        "reports": [
            r.model_dump(include={"key", "name", "description", "code", "inputs", "measure", "group_by", "chart"})
            for r in manifest.contributes.reports
        ],
        "widgets": [
            r.model_dump(include={"key", "name", "description", "code", "inputs", "measure", "group_by", "chart", "width", "period"})
            for r in manifest.contributes.widgets
        ],
        "network": [h.model_dump() for h in manifest.network],
        "api_scopes": [a.model_dump() for a in manifest.api_scopes],
    }


async def plan(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, action: Action, *, lang: str
) -> PluginPlan:
    commit, manifest, checksum, _ = await _target(session, workspace_id, plugin_id, action)
    fingerprint = await _fingerprint(session, workspace_id, plugin_id, checksum)
    plan = await sync.plan_sync(
        session, workspace_id, plugin_id, manifest, lang=lang, create_default_categories=True, fingerprint=fingerprint
    )
    return PluginPlan(
        action, plugin_id, commit, plan,
        await _consent(session, workspace_id, plugin_id, manifest),
        await _themes(session, workspace_id, plugin_id, manifest),
    )


async def _themes(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, manifest: Manifest | None
) -> dict[str, list[dict[str, Any]]] | None:
    """Themes the action adds to the library and takes out of it."""
    current = _installed_manifest((await installed_plugins(session, workspace_id)).get(plugin_id))
    before = {t.key: t for t in current.contributes.themes} if current else {}
    after = {t.key: t for t in manifest.contributes.themes} if manifest else {}
    added = [{"key": k, "name": t.name} for k, t in after.items() if k not in before]
    removed = [{"key": k, "name": t.name} for k, t in before.items() if k not in after]
    if not added and not removed:
        return None
    return {"added": added, "removed": removed}


def theme_id(plugin_id: str, key: str) -> str:
    """How the library names a plugin's theme, as saved in `users.theme`."""
    return f"plugin:{plugin_id}:{key}"


async def _release_themes(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, keys: set[str]) -> None:
    """Members using a theme that leaves the library go back to Securo's own (not committed).

    Unless the same plugin is still installed in another workspace of theirs,
    where the theme keeps showing.
    """
    if not keys:
        return
    from app.models.user import User
    from app.models.workspace import WorkspaceMember

    ids = {theme_id(plugin_id, key) for key in keys}
    # Ids first, then rows by id: users.id and workspace_members.user_id
    # use different column types, so they're compared as values, not joined.
    member_ids = list((await session.scalars(
        select(WorkspaceMember.user_id).where(WorkspaceMember.workspace_id == workspace_id)
    )).all())
    users = (await session.scalars(select(User).where(User.id.in_(member_ids), User.theme.in_(ids)))).all()
    for user in users:
        theirs = list((await session.scalars(
            select(WorkspaceMember.workspace_id).where(
                WorkspaceMember.user_id == user.id, WorkspaceMember.workspace_id != workspace_id
            )
        )).all())
        elsewhere = await session.scalar(
            select(WorkspacePlugin.id)
            .where(WorkspacePlugin.plugin_id == plugin_id, WorkspacePlugin.workspace_id.in_(theirs))
            .limit(1)
        ) if theirs else None
        if elsewhere is None:
            user.theme = None


async def _fingerprint(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, checksum: str | None) -> str | None:
    """The manifest's checksum, plus the connections a removal or update would touch.

    Bound into the confirmation token, so a connection added after the
    preview is never deleted by confirming it.
    """
    ids = sorted(
        str(i)
        for i in (
            await session.scalars(
                select(PluginConnection.id).where(
                    PluginConnection.workspace_id == workspace_id, PluginConnection.plugin_id == plugin_id
                )
            )
        ).all()
    )
    if not ids:
        return checksum
    digest = hashlib.sha256(",".join(ids).encode()).hexdigest()
    return f"{checksum or ''}|{digest}"


def _installed_manifest(record: WorkspacePlugin | None) -> Manifest | None:
    return parse_manifest(record.manifest) if record is not None and record.manifest else None


async def _consent(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, manifest: Manifest | None
) -> CodeConsent | None:
    record = (await installed_plugins(session, workspace_id)).get(plugin_id)
    current = _installed_manifest(record)
    drops_code = bool(current and current.has_code and manifest is not None and not manifest.has_code)
    # Removing, or updating to a version without code, shows what is taken
    # away; unless the new version still reaches out (MCP servers), which
    # is then what the owner agrees to.
    still_reaches = bool(manifest is not None and manifest.reaches_out)
    shown = current if drops_code and not still_reaches else (manifest or current)
    # An update that drops MCP servers: named, as their filled-in values go with them.
    kept_keys = {m.key for m in manifest.contributes.mcp_servers} if manifest is not None else set()
    # Removing (no incoming manifest) takes every installed server away.
    removed_servers = [
        {"key": m.key, "name": m.name, "host": m.host}
        for m in (current.contributes.mcp_servers if current is not None else [])
        if m.key not in kept_keys
    ]
    if shown is None or not shown.reaches_out:
        if not removed_servers:
            return None
        # The new version reaches out no more, but takes servers away: say so.
        return CodeConsent(
            network=[], api_scopes=[], integrations=[], new_hosts=[], new_scopes=[], connections=0,
            mcp_servers=[], runs_code=False, removed_mcp_servers=removed_servers,
        )
    count = await session.scalar(
        select(func.count()).select_from(PluginConnection).where(
            PluginConnection.workspace_id == workspace_id,
            PluginConnection.plugin_id == plugin_id,
        )
    )
    linked = (
        await session.scalars(
            select(PluginConnection.integration).where(
                PluginConnection.workspace_id == workspace_id,
                PluginConnection.plugin_id == plugin_id,
                PluginConnection.bank_connection_id.is_not(None),
            )
        )
    ).all()
    providing = {i.key for i in manifest.contributes.integrations if i.is_provider} if manifest else set()
    unlinks = sum(1 for integration in linked if integration not in providing)
    old_hosts = {h.host for h in current.network} if current and manifest else set()
    old_scopes = {a.scope for a in current.api_scopes} if current and manifest else set()
    return CodeConsent(
        network=[h.model_dump() for h in shown.network],
        api_scopes=[a.model_dump() for a in shown.api_scopes],
        integrations=[
            {"key": i.key, "name": i.name, "auth": i.auth, "provides": i.provides}
            for i in shown.contributes.integrations
        ],
        # What the plugin will bring: the incoming version's servers on an
        # install or update, the installed ones on a removal.
        mcp_servers=[
            {"key": m.key, "name": m.name, "host": m.host}
            for m in (manifest or shown).contributes.mcp_servers
        ],
        # Whether what comes next runs code: the incoming version on an update.
        runs_code=manifest.has_code if manifest is not None else shown.has_code,
        removed_mcp_servers=removed_servers,
        new_hosts=sorted({h.host for h in shown.network} - old_hosts) if current and manifest else [],
        new_scopes=sorted({a.scope for a in shown.api_scopes} - old_scopes) if current and manifest else [],
        connections=int(count or 0),
        drops_code=drops_code,
        unlinks=unlinks,
    )


async def apply(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    plugin_id: str,
    action: Action,
    *,
    commit: str | None,
    token: str,
    lang: str,
    is_owner: bool = False,
) -> PluginPlan:
    """Carry out the confirmed plan; `PluginChanged` or `sync.SyncPlanChanged` if it moved."""
    target_commit, manifest, checksum, entry = await _target(session, workspace_id, plugin_id, action)
    if target_commit != commit:
        raise PluginChanged
    previous = (await installed_plugins(session, workspace_id)).get(plugin_id)
    previous_commit = previous.commit if previous is not None else None
    current = _installed_manifest(previous)
    # Code runs on the server, and an MCP server gets what the agents send it:
    # only the owner lets either in (or out).
    reaches_out = bool((manifest and manifest.reaches_out) or (current and current.reaches_out))
    if reaches_out and not is_owner:
        raise PluginForbidden
    # The code goes on the runner before anything changes here, so check the
    # confirmation first: a stale preview mustn't install anything.
    fingerprint = await _fingerprint(session, workspace_id, plugin_id, checksum)
    preview = await sync.plan_sync(
        session, workspace_id, plugin_id, manifest, lang=lang, create_default_categories=True, fingerprint=fingerprint
    )
    if preview.token != token:
        raise sync.SyncPlanChanged
    installed_now = False
    if manifest is not None and manifest.has_code and entry is not None:
        # If the runner can't take it, nothing changes here.
        installed_now = await _install_code(entry, manifest)
    held_locks: list[str] = []
    disconnect_holds: list[tuple[str, str, str, int]] = []
    pending_disconnects: list[connections.DisconnectTarget] = []
    cancelled: asyncio.CancelledError | None = None
    try:
        if manifest is not None and entry is not None and target_commit is not None:
            await _store_logos(session, entry, target_commit, manifest)
        consent = await _consent(session, workspace_id, plugin_id, manifest)
        # One plugin change per workspace at a time: two confirmations of the same
        # first install would otherwise both find nothing to lock and both create.
        # Taken after the catalog fetch, so no network wait holds it; the plan is
        # worked out again under it, and the second one no longer matches its token.
        await session.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
        # What was read before the lock decided the owner check and what to
        # release afterwards: if another change landed meanwhile, start over.
        locked = (await installed_plugins(session, workspace_id)).get(plugin_id)
        if (locked.commit if locked is not None else None) != previous_commit:
            raise PluginChanged
        result = await sync.apply_sync(
            session, workspace_id, user_id, plugin_id, manifest, token,
            lang=lang, create_default_categories=True,
            fingerprint=await _fingerprint(session, workspace_id, plugin_id, checksum),
        )
        record = (await installed_plugins(session, workspace_id)).get(plugin_id)
        gone_themes = {t.key for t in current.contributes.themes} - (
            {t.key for t in manifest.contributes.themes} if manifest else set()
        ) if current else set()
        await _release_themes(session, workspace_id, plugin_id, gone_themes)
        drops_code = current is not None and current.has_code and not (manifest and manifest.has_code)
        if drops_code:
            # A version without code (or removing): its connections and their tokens go too.
            await connections.delete_all(
                session,
                workspace_id,
                plugin_id,
                commit=previous_commit,
                pending_disconnects=pending_disconnects,
                acquired_locks=held_locks,
            )
        if manifest is None or target_commit is None:  # removing
            if record is not None:
                await session.delete(record)
        else:
            if record is None:
                record = WorkspacePlugin(workspace_id=workspace_id, plugin_id=plugin_id, installed_by=user_id)
                session.add(record)
            record.name, record.version, record.commit = manifest.name, manifest.version, target_commit
            # Kept for every plugin: connections need the integrations, the
            # library the themes, and neither should depend on the catalog.
            record.manifest = manifest.model_dump(mode="json")
            if action == "update" and manifest.has_code:
                await connections.follow_manifest(
                    session,
                    workspace_id,
                    manifest,
                    lang=lang,
                    previous_commit=previous_commit,
                    pending_disconnects=pending_disconnects,
                    acquired_locks=held_locks,
                )
        # The MCP servers it brings follow it in, along and out (ADR 0069).
        from app.agents.services import mcp_server_service

        await mcp_server_service.follow_plugin(
            session, workspace_id, plugin_id, manifest, user_id=user_id, lang=lang
        )
        # Pin every commit needed by pending disconnect hooks BEFORE committing,
        # while this workspace's DB row still keeps the commit alive, so another
        # workspace releasing the same commit cannot delete it mid-disconnect.
        targets_per_commit: dict[tuple[str, str], int] = {}
        for t in pending_disconnects:
            key_pair = (t.plugin_id, t.commit)
            targets_per_commit[key_pair] = targets_per_commit.get(key_pair, 0) + 1
        for target_plugin_id, target_c in sorted(targets_per_commit):
            count = targets_per_commit[(target_plugin_id, target_c)]
            ttl = _disconnect_hold_ttl_seconds(count)
            hold_token = await _acquire_disconnect_hold(
                target_plugin_id, target_c, session=session, target_count=count
            )
            disconnect_holds.append((target_plugin_id, target_c, hold_token, ttl))
        await session.commit()
    except BaseException:
        for held_plugin, held_commit, hold_token, _ in disconnect_holds:
            await _release_disconnect_hold(held_plugin, held_commit, hold_token)
        disconnect_holds.clear()
        await session.rollback()
        if installed_now and target_commit is not None:
            await _release_code(session, plugin_id, target_commit)
        raise
    finally:
        for lock in held_locks:
            try:
                await connections.release_lock(lock)
            except asyncio.CancelledError as exc:
                # The removal is already committed: tell the service and let
                # the holds go first, then give the cancellation back below.
                cancelled = exc
            except Exception:  # noqa: BLE001 - lock has TTL; never skip disconnect hooks or hold cleanup
                logger.warning(
                    "Couldn't release plugin sync lock %s after apply",
                    lock,
                    exc_info=True,
                )
    # Run post-commit remote disconnect hooks using the previous plugin commit
    # BEFORE releasing our hold and that commit from the runner (ADR 0080).
    try:
        if pending_disconnects:
            await connections.notify_disconnect_targets(
                pending_disconnects,
                on_each=lambda: _renew_disconnect_holds(disconnect_holds, session=session),
            )
    finally:
        for held_plugin, held_commit, hold_token, _ in disconnect_holds:
            await _release_disconnect_hold(held_plugin, held_commit, hold_token, session=session)
    if current is not None and current.has_code and previous_commit and previous_commit != target_commit:
        await _release_code(session, plugin_id, previous_commit)
    if cancelled is not None:
        raise cancelled
    return PluginPlan(action, plugin_id, target_commit, result.plan, consent, None)


async def _store_logos(session: AsyncSession, entry: index.IndexEntry, commit: str, manifest: Manifest) -> None:
    """Keep the logos the package ships, served by Securo itself."""

    async def fetch() -> bytes:
        async with index.http_client() as http:
            return (await index.fetch_archive(http, entry))[0]

    try:
        await logos.store(session, entry.id, commit, manifest, fetch)
    except logos.LogoError as exc:
        raise PluginUnavailable(str(exc)) from exc


async def _install_code(entry: index.IndexEntry, manifest: Manifest) -> bool:
    """Put the pinned commit on the runner; False when it was there already."""
    if not runner.configured():
        raise PluginUnavailable("plugins with code need the plugin runner (the `plugins` profile)")
    try:
        return await install_on_runner(entry, manifest)
    except runner.RunnerUnavailable as exc:
        runner.reset_reachability_cache()
        raise PluginRunnerUnavailable(str(exc)) from exc
    except runner.RunnerRefused as exc:
        if exc.status >= 500:
            runner.reset_reachability_cache()
            raise PluginRunnerUnavailable(str(exc)) from exc
        raise PluginUnavailable(str(exc)) from exc


async def install_on_runner(entry: index.IndexEntry, manifest: Manifest) -> bool:
    assert manifest.runtime is not None
    async with runner.RunnerClient() as client:
        if any(p.id == entry.id and p.commit == entry.commit for p in await client.installed()):
            return False
        async with index.http_client() as http:
            archive, sha256 = await index.fetch_archive(http, entry)
        await client.install(
            entry.id,
            commit=entry.commit,
            sha256=sha256,
            archive=archive,
            entrypoint=manifest.runtime.entrypoint,
            lockfile=manifest.runtime.lockfile,
            hosts=[h.host for h in manifest.network],
        )
    return True


async def _release_code(session: AsyncSession, plugin_id: str, commit: str) -> None:
    """Take a commit off the runner, and drop its logos, once no workspace runs
    it and no pending post-commit disconnect hook still needs it."""
    if await _has_pending_disconnect_hold(plugin_id, commit, session=session):
        return
    await logos.release(session, plugin_id, commit)
    await session.commit()
    if (
        await row_security.plugin_commit_in_use(session, plugin_id, commit)
        or await _has_pending_disconnect_hold(plugin_id, commit, session=session)
        or not runner.configured()
    ):
        return
    try:
        async with runner.RunnerClient() as client:
            await client.remove(plugin_id, commit)
    except (runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        logger.warning("Couldn't remove %s at %s from the plugin runner: %s", plugin_id, commit, exc)


async def _target(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, action: Action
) -> tuple[str | None, Manifest | None, str | None, index.IndexEntry | None]:
    """The commit, manifest, manifest checksum and catalog entry the action brings the workspace to."""
    if plugin_id in {pack.source for pack in built_in_packs().values()}:
        raise PluginNotFound  # built-in packs are managed from the rules page
    installed = (await installed_plugins(session, workspace_id)).get(plugin_id)
    if action == "remove":
        if installed is None and not await _has_items(session, workspace_id, plugin_id):
            raise PluginNotFound
        return None, None, None, None
    if action == "install" and installed is not None:
        raise PluginUnavailable("already installed")
    if action == "update" and installed is None:
        raise PluginUnavailable("not installed")
    async with index.http_client() as client:
        entry = next((e for e in await index.fetch_index(client) if e.id == plugin_id), None)
        if entry is None:
            raise PluginNotFound
        if entry.revoked:
            raise PluginUnavailable(f"revoked: {entry.revoked_reason or 'no reason given'}")
        if not entry.compatible:
            raise PluginUnavailable(f"needs Securo {entry.min_securo_version} or newer")
        if entry.requires_runner:
            if not runner.configured():
                raise PluginUnavailable("plugins with code need the plugin runner (the `plugins` profile)")
            if not entry.is_supported(runner_ready=True):
                raise PluginUnavailable("contributes something this Securo version can't apply")
            if not await runner.reachable():
                raise PluginRunnerUnavailable("the plugin runner can't be reached")
        elif not entry.supported:
            raise PluginUnavailable("contributes something this Securo version can't apply")
        kind = await _workspace_kind(session, workspace_id)
        if not entry.fits(kind):
            raise PluginUnavailable(_not_for(entry.workspaces))
        manifest = await index.fetch_manifest(client, entry)
    # The index's copy of the minimum is a summary; the verified manifest decides.
    if not index.is_compatible(manifest.min_securo_version):
        raise PluginUnavailable(f"needs Securo {manifest.min_securo_version} or newer")
    if kind not in manifest.workspaces:
        raise PluginUnavailable(_not_for(manifest.workspaces))
    if action == "update" and installed is not None and not _moves_forward(installed, entry):
        raise PluginUnavailable("already up to date")
    return entry.commit, manifest, entry.manifest_sha256, entry


def _moves_forward(installed: WorkspacePlugin, entry: index.IndexEntry) -> bool:
    """The catalog's release is another commit, and not an older version than the one installed.

    The catalog offers the newest release this Securo runs: after a downgrade
    that can be older than what a workspace has, which is no update.
    """
    if installed.commit == entry.commit:
        return False
    return not installed.version or version_tuple(entry.version) >= version_tuple(installed.version)


async def _workspace_kind(session: AsyncSession, workspace_id: uuid.UUID) -> str:
    return await session.scalar(select(Workspace.kind).where(Workspace.id == workspace_id)) or "personal"


def _not_for(kinds: Sequence[str]) -> str:
    return f"only for {' and '.join(kinds)} workspaces"


async def _has_items(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> bool:
    for model in (Rule, Category, CategoryGroup):
        found = await session.scalar(
            select(model.id).where(model.workspace_id == workspace_id, model.source == plugin_id).limit(1)
        )
        if found is not None:
            return True
    return False

