"""Plugins in a workspace: list, plan, install, update, remove, and use a local copy or go back.

Installing and updating read the plugin from the catalog at the pinned
commit; the user confirms a plan for that exact commit, and applying is
refused if the catalog moved or the workspace changed since. Removing needs
no catalog at all, so a plugin can always be removed, even revoked or with
the catalog unreachable.

A plugin can also come from a folder on the server (`local.py`). Its copy
stands in for the public version the workspace had, which is remembered with
its code still on the runner: disabling the local copy goes back to exactly
that version, and public updates are measured from it, never from the copy.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.rule import Rule
from app.models.workspace import Workspace
from app.models.plugin_connection import PluginConnection
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, index, local, logos, package_files, runner, scripts, storage, sync
from app.plugins.manifest import Manifest, parse_manifest, version_tuple
from app.services.category_defaults import DEFAULT_CATEGORIES, DEFAULT_GROUPS
from app.services.rule_packs import built_in_packs

if TYPE_CHECKING:
    from app.agents.models.mcp_server import AgentMcpServer

logger = logging.getLogger(__name__)

#: `use_local` puts the copy in the server's folder in the place of the public
#: version, and `disable` goes back to that version.
Action = Literal["install", "update", "remove", "use_local", "disable"]
#: A plugin as its source offers it now: a release in the catalog, or a folder on the server.
Entry = index.IndexEntry | local.LocalEntry


class PluginNotFound(Exception):
    pass


class PluginUnavailable(Exception):
    """The plugin can't be installed or updated here; the message says why."""


class PublicVersionLost(PluginUnavailable):
    """The public version under a local copy is neither on the runner nor in the catalog anymore."""


class PluginRunnerUnavailable(PluginUnavailable):
    """The plugin needs the plugin runner, which is configured but can't be reached."""


class PluginForbidden(Exception):
    """Plugins with code run on the server: only the workspace's owner adds, updates or removes them."""


class PluginChanged(Exception):
    """What the catalog offers, or the plugin's folder, changed since the plan was shown."""


@dataclass(frozen=True)
class CatalogItem:
    entry: Entry | local.MissingEntry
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
    releases: list[index.ReleaseNotes]
    """Every release the catalog has notes of, newest first."""
    whats_new: list[index.ReleaseNotes]
    """Those an update would bring; empty when there's no update or they say nothing."""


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
    waiting: int = 0
    """Connections that stay but don't run: only the other copy, public or local, has their integration."""
    unlinks: int = 0
    """Bank connections this change ends: their accounts stay, as manual ones."""
    mcp_servers: list[dict[str, Any]] | None = None
    """MCP servers the agents would call, and on which host (ADR 0069)."""
    runs_code: bool = True
    """False for a plugin that only describes MCP servers: nothing of it runs."""
    removed_mcp_servers: list[dict[str, Any]] | None = None
    """On an update: MCP servers the new version no longer brings."""
    runs_in_browser: bool = False
    """It ships scripts that draw its widgets in the viewer's browser (ADR 0114)."""
    actions: list[dict[str, Any]] = field(default_factory=list)
    """What those widgets can have its code on the server work out, with what people type in them (ADR 0116)."""
    new_actions: list[str] = field(default_factory=list)
    """On an update: actions the installed version didn't have, or had without saving."""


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
    whats_new: list[index.ReleaseNotes] = field(default_factory=list)
    """The releases the action brings, newest first: on an install, only the one installed."""
    repository: str | None = None
    """Where the plugin's code lives, for the links in those releases; set in the preview of an install or update."""
    turns_off: bool = False
    """Nothing of the plugin runs after it: a disable with no public version to go back to."""
    stored: int = 0
    """On removal: values the plugin keeps in this workspace, which go with it (ADR 0118)."""


async def installed_plugins(
    session: AsyncSession, workspace_id: uuid.UUID, *, fresh: bool = False
) -> dict[str, WorkspacePlugin]:
    """The workspace's plugins, by id; `fresh` reads again the rows this session already loaded."""
    query = select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id)
    rows = await session.execute(query.execution_options(populate_existing=fresh))
    return {row.plugin_id: row for row in rows.scalars().all()}


async def catalog(session: AsyncSession, workspace_id: uuid.UUID) -> list[CatalogItem]:
    """Every plugin in the catalog and where this workspace stands with it: one request."""
    installed = await installed_plugins(session, workspace_id)
    async with index.http_client() as client:
        entries = await index.fetch_index(client)
    return await _items(session, workspace_id, entries, installed)


async def local_catalog(session: AsyncSession, workspace_id: uuid.UUID) -> tuple[list[CatalogItem], list[local.Problem]]:
    """Every plugin in a folder on the server, and the folders that can't be offered: no request anywhere.

    A local copy this workspace has is there too when its folder no longer is.
    """
    installed = await installed_plugins(session, workspace_id)
    found = await local.read_all()
    entries: list[Entry | local.MissingEntry] = [local.LocalEntry.of(plugin) for plugin in found.plugins]
    for record in installed.values():
        manifest = _installed_manifest(record)
        if record.source == "local" and manifest is not None and found.get(record.plugin_id) is None:
            entries.append(local.MissingEntry.of(record.commit, manifest))
    return await _items(session, workspace_id, entries, installed), found.problems


async def _items(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    entries: Sequence[Entry | local.MissingEntry],
    installed: dict[str, WorkspacePlugin],
) -> list[CatalogItem]:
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


async def details(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, *, source: index.Source | None = None
) -> PluginDetails:
    """One plugin, opened from the list: its README, its releases and everything it contains.

    All are optional here. A README, release notes or manifest that can't be fetched or
    doesn't match its checksum leaves its part out (installing still refuses
    such a manifest) rather than hiding what the catalog does know.
    """
    installed = (await installed_plugins(session, workspace_id)).get(plugin_id)
    entry = await _entry(plugin_id, source, installed)
    if entry is None:
        raise PluginNotFound
    [item] = await _items(session, workspace_id, [entry], {plugin_id: installed} if installed else {})
    readme = await _optional(_readme(entry))
    manifest = await _optional(_manifest(entry)) if item.supported else None
    releases = await _releases(entry)
    new = _whats_new(releases, installed, entry) if item.update_available else []
    return PluginDetails(item, readme, contents(manifest) if manifest else None, releases, new)


# Where a plugin comes from --------------------------------------------------
#
# A catalog plugin is fetched from the index's host and checked against the
# index's checksums; a local one was read whole when it was found.


async def _entry(
    plugin_id: str, source: index.Source | None, installed: WorkspacePlugin | None
) -> Entry | None:
    """The plugin as `source` offers it now, or None when it doesn't.

    With no source given: where the installed copy came from, or for a plugin
    that isn't installed its folder on the server, and the catalog without one.
    """
    if source is None and installed is not None:
        source = "local" if installed.source == "local" else "catalog"
    if source != "catalog":
        plugin = (await local.read_all()).get(plugin_id)
        if plugin is not None:
            return local.LocalEntry.of(plugin)
        if source == "local":
            return None
    async with index.http_client() as client:
        return next((e for e in await index.fetch_index(client) if e.id == plugin_id), None)


async def _manifest(entry: Entry) -> Manifest:
    if isinstance(entry, local.LocalEntry):
        return entry.plugin.manifest
    async with index.http_client() as client:
        return await index.fetch_manifest(client, entry)


async def _readme(entry: Entry) -> str | None:
    if isinstance(entry, local.LocalEntry):
        return entry.plugin.readme
    async with index.http_client() as client:
        return await index.fetch_readme(client, entry)


async def _archive(entry: Entry) -> tuple[bytes, str]:
    """The plugin's code as a tarball, and its sha256."""
    if isinstance(entry, local.LocalEntry):
        archive = await asyncio.to_thread(entry.plugin.archive)
        return archive, hashlib.sha256(archive).hexdigest()
    async with index.http_client() as client:
        return await index.fetch_archive(client, entry)


async def _releases(entry: Entry) -> list[index.ReleaseNotes]:
    """What each release of the plugin changed, newest first; empty when the catalog can't say, and for a folder."""
    if isinstance(entry, local.LocalEntry):
        return []
    async with index.http_client() as client:
        notes = await _optional(index.fetch_release_notes(client, entry)) or []
    return sorted(notes, key=lambda release: version_tuple(release.version), reverse=True)


def _whats_new(
    releases: list[index.ReleaseNotes], installed: WorkspacePlugin | None, entry: Entry
) -> list[index.ReleaseNotes]:
    """The releases after the installed one, up to the one offered; that one alone when none is installed.

    Empty when none of them says anything."""
    if installed is None:
        new = [release for release in releases if release.version == entry.version]
    elif installed.version:
        since, until = version_tuple(installed.version), version_tuple(entry.version)
        new = [release for release in releases if since < version_tuple(release.version) <= until]
    else:
        new = []
    return new if any(release.notes.strip() for release in new) else []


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
        "notifications": [n.model_dump() for n in manifest.contributes.notifications],
        "network": [h.model_dump() for h in manifest.network],
        "api_scopes": [a.model_dump() for a in manifest.api_scopes],
    }


async def plan(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plugin_id: str,
    action: Action,
    *,
    lang: str,
    source: index.Source | None = None,
) -> PluginPlan:
    target = await _target(session, workspace_id, plugin_id, action, source)
    manifest, entry = target.manifest, target.entry
    installed = (await installed_plugins(session, workspace_id)).get(plugin_id)
    whats_new: list[index.ReleaseNotes] = []
    if entry is not None:
        whats_new = _whats_new(await _releases(entry), installed, entry)
    # Counted once: the token is bound to what the dialog says.
    stored = await storage.count(session, workspace_id, plugin_id) if action == "remove" else 0
    fingerprint = await _fingerprint(
        session, workspace_id, plugin_id, target.checksum, removing=action == "remove", stored=stored
    )
    plan = await _plan_items(session, workspace_id, plugin_id, target, lang=lang, fingerprint=fingerprint)
    return PluginPlan(
        action, plugin_id, target.commit, plan,
        await _consent(session, workspace_id, plugin_id, manifest, action=action, enabled=target.enabled),
        await _themes(session, workspace_id, plugin_id, manifest if target.enabled else None),
        whats_new=whats_new,
        repository=entry.repository if entry else None,
        turns_off=not target.enabled,
        # What it keeps goes with it, whatever else it brings: it may have come from an earlier release with code.
        stored=stored,
    )


async def _plan_items(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, target: _Target, *, lang: str, fingerprint: str | None
) -> sync.SyncPlan:
    """What happens to the plugin's categories and rules: nothing when it's only turned off."""
    if not target.enabled and target.manifest is not None:
        return sync.SyncPlan(plugin_id, target.manifest.version, fingerprint=f"off|{fingerprint}")
    return await sync.plan_sync(
        session, workspace_id, plugin_id, target.manifest, lang=lang, create_default_categories=True,
        fingerprint=fingerprint,
    )


async def _themes(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, manifest: Manifest | None
) -> dict[str, list[dict[str, Any]]] | None:
    """Themes the action adds to the library and takes out of it."""
    record = (await installed_plugins(session, workspace_id)).get(plugin_id)
    # A plugin that is off has none in the library.
    current = _installed_manifest(record) if record is not None and record.enabled else None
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

    Unless the same plugin is still installed, and on, in another workspace of theirs,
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
            .where(
                WorkspacePlugin.plugin_id == plugin_id,
                WorkspacePlugin.workspace_id.in_(theirs),
                WorkspacePlugin.enabled.is_(True),
            )
            .limit(1)
        ) if theirs else None
        if elsewhere is None:
            user.theme = None


async def _fingerprint(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plugin_id: str,
    checksum: str | None,
    *,
    removing: bool = False,
    stored: int | None = None,
) -> str | None:
    """The manifest's checksum, plus what the change starts from: the installed copy and its connections, and for a
    removal whether the plugin keeps anything in the workspace (ADR 0118).

    Bound into the confirmation token: what a change takes away depends on
    what is there. A connection added after the preview is never deleted by
    confirming it, nor what another copy installed since has brought, nor a
    first value saved after a dialog that said nothing of the store. `stored`:
    the count the dialog shows, when the caller has it.
    """
    record = (await installed_plugins(session, workspace_id)).get(plugin_id)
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
    # Whether it keeps anything, not how much: a save after the dialog warned changes nothing it said.
    kept = []
    if removing:
        kept = [(stored if stored is not None else await storage.count(session, workspace_id, plugin_id)) > 0]
    if record is None and not ids and not any(kept):
        return checksum
    digest = hashlib.sha256(json.dumps([_standing(record), ids, *kept]).encode()).hexdigest()
    return f"{checksum or ''}|{digest}"


def _installed_manifest(record: WorkspacePlugin | None) -> Manifest | None:
    return parse_manifest(record.manifest) if record is not None and record.manifest else None


def _change(record: WorkspacePlugin | None, manifest: Manifest, action: Action) -> connections.ManifestChange:
    """What installing `manifest` over what the workspace has does to its connections."""
    current = _installed_manifest(record)
    if record is None or action != "update":
        return connections.ManifestChange(manifest, current=current)
    public = parse_manifest(record.public_manifest) if record.public_manifest else None
    return connections.ManifestChange(manifest, current, public, current)


def _is_the_owners(
    record: WorkspacePlugin | None, current: Manifest | None, existing: Sequence[PluginConnection | AgentMcpServer]
) -> bool:
    """Changing this plugin is for the owner, whatever takes its place: it runs code or reaches out.

    That is also true when only the copy that isn't in use does: its
    connections and MCP servers (`existing`) wait for it with what was filled
    in, and removing the plugin would take them.
    """
    public = record.public_manifest if record is not None else None
    return bool(
        existing or (current and current.reaches_out) or (public and parse_manifest(public).reaches_out)
    )


async def _consent(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plugin_id: str,
    manifest: Manifest | None,
    *,
    action: Action = "update",
    enabled: bool = True,
) -> CodeConsent | None:
    record = (await installed_plugins(session, workspace_id)).get(plugin_id)
    current = _installed_manifest(record)
    from app.agents.services import mcp_server_service

    existing = await connections.of_plugin(session, workspace_id, plugin_id)
    # Only removing the plugin takes what was filled in for a server that waits.
    kept_servers = await mcp_server_service.of_plugin(session, workspace_id, plugin_id) if manifest is None else []
    owners = _is_the_owners(record, current, [*existing, *kept_servers])
    if not enabled:  # turned off: nothing is taken away, and everything waits
        return CodeConsent(
            network=[], api_scopes=[], integrations=[], new_hosts=[], new_scopes=[], connections=len(existing),
            mcp_servers=[], runs_code=False, waiting=len(existing),
        ) if owners else None
    servers = {m.key: m for m in current.contributes.mcp_servers} if current is not None else {}
    if manifest is None:  # removing takes them all
        gone, waiting, gone_servers = existing, 0, set(servers)
    else:
        change = _change(record, manifest, action)
        gone = [c for c in existing if change.dropped(c)]
        waiting = sum(1 for c in existing if change.waits(c))
        gone_servers = change.dropped_servers()
    unlinks = sum(1 for c in gone if c.bank_connection_id is not None)
    # Between a public version and a local copy nothing is taken away, so the
    # code going isn't announced as a loss.
    drops_code = bool(
        action == "update" and current and current.has_code and manifest is not None and not manifest.has_code
    )
    # Removing, or updating to a version without code, shows what is taken
    # away; unless the new version still reaches out (MCP servers), which
    # is then what the owner agrees to.
    still_reaches = bool(manifest is not None and manifest.reaches_out)
    shown = current if drops_code and not still_reaches else (manifest or current)
    # An update that drops MCP servers: named, as their filled-in values go with them.
    removed_servers = [
        {"key": m.key, "name": m.name, "host": m.host} for m in servers.values() if m.key in gone_servers
    ]
    # And those only the other copy has: no manifest at hand says where they are.
    removed_servers += [
        {"key": row.plugin_key or "", "name": {"en": row.label}, "host": ""}
        for row in kept_servers
        if row.plugin_key not in servers
    ]
    if shown is None or not shown.reaches_out:
        if not owners:
            return None
        # What comes next reaches out no more, but this plugin did, or its
        # other copy does: say what goes and what waits.
        return CodeConsent(
            network=[], api_scopes=[], integrations=[], new_hosts=[], new_scopes=[], connections=len(existing),
            mcp_servers=[], runs_code=False, removed_mcp_servers=removed_servers, waiting=waiting, unlinks=unlinks,
        )
    old_hosts = {h.host for h in current.network} if current and manifest else set()
    # New to the owner: an action that wasn't there, or saves now where it only calculated, as what people type is then kept.
    saved_before = {a.key: a.saves for a in current.actions} if current and manifest else None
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
        runs_in_browser=manifest is not None and bool(manifest.view_scripts),
        actions=[{"key": a.key, "name": a.name, "saves": a.saves} for a in manifest.actions] if manifest else [],
        new_actions=sorted(
            a.key for a in manifest.actions if a.key not in saved_before or (a.saves and not saved_before[a.key])
        ) if manifest and saved_before is not None else [],
        new_hosts=sorted({h.host for h in shown.network} - old_hosts) if current and manifest else [],
        new_scopes=sorted({a.scope for a in shown.api_scopes} - old_scopes) if current and manifest else [],
        # What an update without code says it removes is what goes, not what waits.
        connections=len(gone) if drops_code else len(existing),
        drops_code=drops_code,
        waiting=waiting,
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
    source: index.Source | None = None,
) -> PluginPlan:
    """Carry out the confirmed plan; `PluginChanged` or `sync.SyncPlanChanged` if it moved."""
    target = await _target(session, workspace_id, plugin_id, action, source)
    target_commit, manifest, checksum, entry = target.commit, target.manifest, target.checksum, target.entry
    if target_commit != commit:
        raise PluginChanged
    previous = (await installed_plugins(session, workspace_id)).get(plugin_id)
    before = _standing(previous)
    held = _commits_with_code(previous)
    current = _installed_manifest(previous)
    # Code runs on the server, and an MCP server gets what the agents send it:
    # only the owner lets either in (or out).
    from app.agents.services import mcp_server_service

    existing: list[PluginConnection | AgentMcpServer] = [
        *await connections.of_plugin(session, workspace_id, plugin_id),
        *(await mcp_server_service.of_plugin(session, workspace_id, plugin_id) if manifest is None else []),
    ]
    owners = bool(manifest and manifest.reaches_out) or _is_the_owners(previous, current, existing)
    if owners and not is_owner:
        raise PluginForbidden
    # The code goes on the runner before anything changes here, so check the
    # confirmation first: a stale preview mustn't install anything.
    fingerprint = await _fingerprint(session, workspace_id, plugin_id, checksum, removing=action == "remove")
    preview = await _plan_items(session, workspace_id, plugin_id, target, lang=lang, fingerprint=fingerprint)
    if preview.token != token:
        raise sync.SyncPlanChanged
    installed_now = False
    if manifest is not None and manifest.has_code and entry is not None:
        # If the runner can't take it, nothing changes here.
        installed_now = await _install_code(entry, manifest)
    try:
        if manifest is not None and entry is not None and target_commit is not None:
            await _store_files(session, entry, target_commit, manifest)
        consent = await _consent(session, workspace_id, plugin_id, manifest, action=action, enabled=target.enabled)
        # One plugin change per workspace at a time: two confirmations of the same
        # first install would otherwise both find nothing to lock and both create.
        # Taken after the catalog fetch, so no network wait holds it; the plan is
        # worked out again under it, and the second one no longer matches its token.
        await session.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
        # What was read before the lock decided the owner check and what to
        # release afterwards: if another change landed meanwhile, start over.
        # Read from the database again, not from what this session has loaded.
        locked = (await installed_plugins(session, workspace_id, fresh=True)).get(plugin_id)
        if _standing(locked) != before:
            raise PluginChanged
        items = preview
        if target.enabled:
            items = (await sync.apply_sync(
                session, workspace_id, user_id, plugin_id, manifest, token,
                lang=lang, create_default_categories=True,
                # Saves hold this lock too: a first value saved since a removal's dialog was read is seen here.
                fingerprint=await _fingerprint(session, workspace_id, plugin_id, checksum, removing=action == "remove"),
            )).plan
        record = (await installed_plugins(session, workspace_id)).get(plugin_id)
        gone_themes = {t.key for t in current.contributes.themes} - (
            {t.key for t in manifest.contributes.themes} if manifest and target.enabled else set()
        ) if current else set()
        await _release_themes(session, workspace_id, plugin_id, gone_themes)
        dropped_servers: set[str] | None = None  # removing: every one of them
        if manifest is None or target_commit is None:  # removing
            await connections.delete_all(session, workspace_id, plugin_id)
            # Under the workspace's lock, which a save holds too: one still under way is done, or refused.
            await storage.drop(session, workspace_id, plugin_id)
            if record is not None:
                await session.delete(record)
        else:
            if record is None:
                record = WorkspacePlugin(workspace_id=workspace_id, plugin_id=plugin_id, installed_by=user_id)
                session.add(record)
            change = _change(record, manifest, action)
            dropped_servers = change.dropped_servers()
            if action == "use_local" and record.source == "catalog":
                record.public_version, record.public_commit = record.version, record.commit
                record.public_manifest = record.manifest
            elif action in ("disable", "install"):
                record.public_version = record.public_commit = record.public_manifest = None
            record.name, record.version, record.commit = manifest.name, manifest.version, target_commit
            record.source, record.enabled = target.source, target.enabled
            # Kept for every plugin: connections need the integrations, the
            # library the themes, and neither should depend on the catalog.
            record.manifest = manifest.model_dump(mode="json")
            if not target.enabled:
                await connections.drop_tokens(session, workspace_id, plugin_id)
            elif previous is not None:
                await connections.follow_manifest(session, workspace_id, change, lang=lang)
        # The MCP servers it brings follow it in, along and out (ADR 0069).
        await mcp_server_service.follow_plugin(
            session, workspace_id, plugin_id, manifest, user_id=user_id, lang=lang, dropped=dropped_servers
        )
        kept = _commits_with_code(record if manifest is not None else None)
        await session.commit()
    except BaseException:
        if installed_now and target_commit is not None:
            await session.rollback()
            await _release_code(session, plugin_id, target_commit)
        raise
    for unused in held - kept:
        await _release_code(session, plugin_id, unused)
    return PluginPlan(action, plugin_id, target_commit, items, consent, None, turns_off=not target.enabled)


async def _store_files(session: AsyncSession, entry: Entry, commit: str, manifest: Manifest) -> None:
    """Keep the logos and the scripts the package ships, served by Securo itself."""

    async def fetch() -> bytes:
        return (await _archive(entry))[0]

    try:
        await logos.store(session, entry.id, commit, manifest, fetch)
        await scripts.store(session, entry.id, commit, manifest, fetch)
    except package_files.PackageError as exc:
        raise PluginUnavailable(str(exc)) from exc


async def _install_code(entry: Entry, manifest: Manifest) -> bool:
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


async def install_on_runner(entry: Entry, manifest: Manifest) -> bool:
    assert manifest.runtime is not None
    async with runner.RunnerClient() as client:
        if any(p.id == entry.id and p.commit == entry.commit for p in await client.installed()):
            return False
        archive, sha256 = await _archive(entry)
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
    """Take a commit off the runner, and drop its logos and scripts, once no workspace runs it or has it to go back to."""
    await logos.release(session, plugin_id, commit)
    await scripts.release(session, plugin_id, commit)
    await session.commit()
    if await package_files.in_use(session, plugin_id, commit) or not runner.configured():
        return
    try:
        async with runner.RunnerClient() as client:
            await client.remove(plugin_id, commit)
    except (runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        logger.warning("Couldn't remove %s at %s from the plugin runner: %s", plugin_id, commit, exc)


def _commits_with_code(record: WorkspacePlugin | None) -> set[str]:
    """What the workspace needs on the runner: the copy it runs, and the public version under a local one."""
    if record is None:
        return set()
    copies = [(record.commit, record.manifest), (record.public_commit, record.public_manifest)]
    return {commit for commit, manifest in copies if commit and manifest and manifest.get("runtime")}


def _standing(record: WorkspacePlugin | None) -> tuple[str, str, str | None, bool] | None:
    """What of an installed plugin another confirmation could have changed meanwhile."""
    return (record.source, record.commit, record.public_commit, record.enabled) if record is not None else None


@dataclass(frozen=True)
class _Target:
    """What an action brings the workspace to; nothing at all when it removes the plugin."""

    commit: str | None = None
    manifest: Manifest | None = None
    checksum: str | None = None
    source: index.Source = "catalog"
    entry: Entry | None = None
    """Where its files come from; None when nothing has to be fetched."""
    enabled: bool = True
    """False when it turns the plugin off, leaving everything it brought where it is."""


def _off(record: WorkspacePlugin) -> _Target:
    """The local copy as it is, but off: what disabling is without a public version to go back to."""
    return _Target(record.commit, _installed_manifest(record), record.commit, "local", enabled=False)


async def _public_version(record: WorkspacePlugin) -> _Target:
    """The public version under a local copy, as it was installed: the catalog isn't asked for it.

    Its code stayed on the runner. Only when the runner lost it does the
    catalog have to list that release still.
    """
    if record.public_commit is None or record.public_manifest is None:
        # Installed by a Securo that didn't keep manifests yet: there is nothing to install it from.
        raise PublicVersionLost(f"version {record.public_version} was installed without its manifest")
    commit, manifest = record.public_commit, parse_manifest(record.public_manifest)
    checksum = hashlib.sha256(json.dumps(record.public_manifest, sort_keys=True).encode()).hexdigest()
    entry: Entry | None = None
    if manifest.has_code and not await _on_runner(record.plugin_id, commit):
        async with index.http_client() as client:
            releases = (await index.fetch_releases(client)).get(record.plugin_id, [])
        entry = next((e for e in releases if e.commit == commit), None)
        if entry is None:
            raise PublicVersionLost(
                f"version {record.public_version} is no longer on the plugin runner, nor in the catalog"
            )
    return _Target(commit, manifest, checksum, "catalog", entry)


async def _on_runner(plugin_id: str, commit: str) -> bool:
    if not runner.configured():
        raise PluginUnavailable("plugins with code need the plugin runner (the `plugins` profile)")
    try:
        async with runner.RunnerClient() as client:
            return any(p.id == plugin_id and p.commit == commit for p in await client.installed())
    except (runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        raise PluginRunnerUnavailable(str(exc)) from exc


async def _check_public_install(installed: WorkspacePlugin, source: index.Source | None) -> None:
    """A plugin already here is installed again only to put the public version where a local copy was.

    That is when the copy is off, or when the version it stands in for can't
    be brought back; otherwise disabling the copy is the way there.
    """
    if installed.source != "local" or source != "catalog":
        raise PluginUnavailable("already installed")
    if not installed.enabled:
        return
    if installed.public_commit:
        try:
            await _public_version(installed)
        except PublicVersionLost:
            return
    raise PluginUnavailable("disable the local copy first")


async def _target(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, action: Action, source: index.Source | None
) -> _Target:
    """What the action brings the workspace to. An update stays with the source the installed copy came from."""
    if plugin_id in {pack.source for pack in built_in_packs().values()}:
        raise PluginNotFound  # built-in packs are managed from the rules page
    installed = (await installed_plugins(session, workspace_id)).get(plugin_id)
    if action == "remove":
        if installed is None and not await _has_items(session, workspace_id, plugin_id):
            raise PluginNotFound
        return _Target()
    if action == "install" and installed is not None:
        await _check_public_install(installed, source)
    if action != "install" and installed is None:
        raise PluginUnavailable("not installed")
    if action == "update" and installed is not None and not installed.enabled:
        raise PluginUnavailable("it's off: use the local copy again")
    if action == "disable" and installed is not None:
        if installed.source != "local":
            raise PluginUnavailable("it isn't a local copy: there is nothing to disable")
        if not installed.enabled:
            raise PluginUnavailable("already off")
        return await _public_version(installed) if installed.public_commit else _off(installed)
    if action == "use_local":
        if installed is not None and installed.source == "local" and installed.enabled:
            raise PluginUnavailable("already using the local copy")
        source = "local"
    entry = await _entry(plugin_id, None if action == "update" else source, installed)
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
    manifest = await _manifest(entry)
    # The index's copy of the minimum is a summary; the verified manifest decides.
    if not index.is_compatible(manifest.min_securo_version):
        raise PluginUnavailable(f"needs Securo {manifest.min_securo_version} or newer")
    if kind not in manifest.workspaces:
        raise PluginUnavailable(_not_for(manifest.workspaces))
    if action == "update" and installed is not None and not _moves_forward(installed, entry):
        raise PluginUnavailable("already up to date")
    return _Target(entry.commit, manifest, entry.manifest_sha256, entry.source, entry)


def _moves_forward(installed: WorkspacePlugin, entry: Entry | local.MissingEntry) -> bool:
    """The entry is an update of the installed copy: the same source, with something newer.

    A folder is newer whenever its contents differ, whatever version its
    manifest says: that is how someone tries an edit. The catalog's release
    has to be another commit, and not an older version than the one installed.

    The catalog offers the newest release this Securo runs: after a downgrade
    that can be older than what a workspace has, which is no update.
    """
    if not installed.enabled or installed.source != entry.source or installed.commit == entry.commit:
        return False
    if entry.source == "local":
        return True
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

