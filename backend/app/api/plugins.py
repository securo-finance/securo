"""Plugins from the catalog or a folder on the server, installed per workspace, and their connections.

All of it answers 404 while PLUGINS_ENABLED is off. Reading the catalog
or a plan only needs to see the workspace, and so does running a widget's
action; an action that saves needs write access (ADR 0118), as does applying,
and for a plugin with code, the owner or a manager. Connections need write
access.
Access tokens can't reach these routes.
"""
import base64
import re
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import stored_language
from app.core.database import get_async_session
from app.core.feature_flags import feature_flag
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.plugins import connections, index, local, logos, runner, scripts, service
from app.plugins.index import PluginIndexError
from app.plugins.manifest import parse_manifest
from app.services import connection_service, plugin_action_service, quota_service
from app.services.access_token_service import AccessTokenError
from app.plugins.sync import SyncPlanChanged
from app.schemas.plugin import (
    InstalledPluginRead,
    LocalPluginsRead,
    PluginActionRequest,
    PluginActionResult,
    PluginApplyRequest,
    PluginAuthorizeRead,
    PluginConnectionCreate,
    PluginConnectionCreated,
    PluginConnectionUpdate,
    PluginConnectionRead,
    PluginConnectionRoutineRead,
    PluginOAuthCallback,
    PluginCatalogRead,
    PluginDetailRead,
    PluginFolderProblemRead,
    PluginItemRead,
    PluginPlanRead,
    PluginReleaseNotesRead,
)


def _plugins_enabled() -> None:
    if not feature_flag("PLUGINS_ENABLED"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plugins are not enabled")


router = APIRouter(prefix="/api/plugins", tags=["plugins"], dependencies=[Depends(_plugins_enabled)])


def _lang(ctx: WorkspaceContext) -> str:
    """The language new categories are named in: the user's, else the workspace's."""
    return (ctx.user.preferences or {}).get("language") or ctx.workspace.locale or "en"


#: Where a plugin's icon is served, by its file name in the catalog.
_ICONS = "/api/plugins/icons/"
#: What the library needs of a plugin's dashboard widget (ADR 0034).
WIDGET_FIELDS = {"key", "name", "description", "code", "inputs", "measure", "group_by", "chart", "width", "period"}


def _icon_url(entry: service.Entry | local.MissingEntry) -> str | None:
    if isinstance(entry, local.LocalEntry):
        # Small, and read with the folder: sent along, so no route has to find it again.
        icon = entry.plugin.icon
        return f"data:{logos.content_type(icon)};base64,{base64.b64encode(icon).decode()}" if icon else None
    if isinstance(entry, local.MissingEntry) or not entry.icon_name:
        return None
    return f"{_ICONS}{entry.icon_name}"


def _catalog_read(item: service.CatalogItem) -> PluginCatalogRead:
    entry = item.entry
    return PluginCatalogRead(
        **entry.model_dump(
            exclude={
                "manifest", "manifest_sha256", "readme", "readme_sha256", "archive", "archive_sha256",
                "release_notes", "release_notes_sha256", "icon",
            }
        ),
        owner=entry.owner,
        icon_url=_icon_url(entry),
        compatible=entry.compatible,
        supported=item.supported,
        fits_workspace=item.fits_workspace,
        source=entry.source,
        folder_missing=isinstance(entry, local.MissingEntry),
        installed_version=item.installed.version if item.installed else None,
        installed_source=None if item.installed is None else "local" if item.installed.source == "local" else "catalog",
        enabled=item.installed.enabled if item.installed else True,
        update_available=item.update_available,
    )


def _plan_read(plan: service.PluginPlan) -> PluginPlanRead:
    def items(bucket: str) -> list[PluginItemRead]:
        return [PluginItemRead(kind=i.kind, key=i.key, name=i.name) for i in getattr(plan.sync, bucket)]

    return PluginPlanRead(
        action=plan.action,
        plugin_id=plan.plugin_id,
        version=plan.sync.version,
        turns_off=plan.turns_off,
        commit=plan.commit,
        token=plan.sync.token,
        default_categories=list(plan.sync.default_categories),
        stored=plan.stored,
        code=plan.code.__dict__ if plan.code else None,
        themes=plan.themes,
        whats_new=[PluginReleaseNotesRead.model_validate(release) for release in plan.whats_new],
        repository=plan.repository,
        **{b: items(b) for b in ("create", "update", "delete", "keep", "release", "existing", "unresolved")},
    )


async def _guarded(call):
    try:
        return await call
    except service.PluginNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plugin not found")
    except service.PluginForbidden:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the workspace owner or a manager can add, update or remove a plugin with code",
        )
    except service.PluginRunnerUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Plugin unavailable: {exc}")
    except service.PublicVersionLost as exc:
        # With a code: the way out is installing the version the catalog has now.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail={"code": "public_version_lost", "message": str(exc)}
        )
    except service.PluginUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Plugin unavailable: {exc}")
    except (service.PluginChanged, SyncPlanChanged):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The plugin or this workspace changed since the preview. Review it again.",
        )
    except PluginIndexError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Plugin catalog unavailable: {exc}")


@router.get("", response_model=list[InstalledPluginRead])
async def list_installed(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Plugins installed in this workspace. Reads only the database, never the catalog."""
    installed = await service.installed_plugins(session, ctx.workspace.id)
    return [_installed_read(p) for p in sorted(installed.values(), key=lambda p: p.plugin_id)]


def _installed_read(record) -> InstalledPluginRead:
    manifest = parse_manifest(record.manifest) if record.manifest else None
    # What it adds to the library is there only while it's on; its connections stay listed.
    offered = manifest.contributes if manifest and record.enabled else None
    return InstalledPluginRead(
        plugin_id=record.plugin_id,
        name=record.name,
        version=record.version,
        commit=record.commit,
        source=record.source,
        enabled=record.enabled,
        public_version=record.public_version,
        installed_at=record.installed_at,
        integrations=[i.model_dump() for i in manifest.contributes.integrations] if manifest else [],
        network=[h.model_dump() for h in manifest.network] if manifest else [],
        api_scopes=[a.model_dump() for a in manifest.api_scopes] if manifest else [],
        redirect_uri=connections.redirect_uri()
        if manifest and any(i.auth == "oauth" for i in manifest.contributes.integrations)
        else None,
        themes=[t.model_dump() for t in offered.themes] if offered else [],
        reports=[
            r.model_dump(include={"key", "name", "description", "code", "inputs", "measure", "group_by", "chart"})
            for r in offered.reports
        ]
        if offered
        else [],
        widgets=[r.model_dump(include=WIDGET_FIELDS) for r in offered.widgets] if offered else [],
    )


# Connections ---------------------------------------------------------------


def _connection_read(connection, routines: list | None = None) -> PluginConnectionRead:
    try:
        secret_fields = sorted(k for k in connections.vault.unseal(connection.secrets) if not k.startswith("__securo_"))
    except connections.vault.SealBroken:
        secret_fields = []
    return PluginConnectionRead.model_validate(connection).model_copy(
        update={
            "secret_fields": secret_fields,
            "syncs_as_bank": connection.bank_connection_id is not None,
            # A file field shows its name and size; its content goes only to the plugin.
            "config": {k: connections.file_summary(v) for k, v in (connection.config or {}).items()},
            "routines": [PluginConnectionRoutineRead.model_validate(r) for r in routines or []],
        }
    )


async def _read(session: AsyncSession, connection) -> PluginConnectionRead:
    return _connection_read(connection, await connections.list_routines(session, [connection.id]))


async def _connection_guarded(call):
    try:
        return await call
    except connections.ConnectionNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    except connections.PluginOff as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.detail())
    except (connections.PluginConnectionError, AccessTokenError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))
    except runner.PluginCallFailed as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"The plugin failed: {exc.message}")
    except (runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Plugin runner: {exc}")


@router.get("/connections", response_model=list[PluginConnectionRead])
async def list_connections(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    rows = await connections.list_connections(session, ctx.workspace.id)
    routines: dict[uuid.UUID, list] = {}
    for routine in await connections.list_routines(session, [c.id for c in rows]):
        routines.setdefault(routine.connection_id, []).append(routine)
    return [_connection_read(c, routines.get(c.id)) for c in rows]


@router.post("/connections", response_model=PluginConnectionCreated, status_code=status.HTTP_201_CREATED)
async def create_connection(
    body: PluginConnectionCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Set up a connection. Sign-in integrations come back with the link to open."""
    connection, link = await _connection_guarded(
        connections.create(
            session,
            workspace_id=ctx.workspace.id,
            user_id=ctx.user_id,
            can_write=ctx.can_write,
            plugin_id=body.plugin_id,
            integration_key=body.integration,
            name=body.name,
            values=body.values,
            lang=_lang(ctx),
        )
    )
    if link is None:
        await _start(session, connection)
    return PluginConnectionCreated(connection=await _read(session, connection), authorize_url=link)


@router.put("/connections/{connection_id}/values", response_model=PluginConnectionRead)
async def update_connection_values(
    connection_id: uuid.UUID,
    body: PluginConnectionUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """New form values (to reconnect after changing a password, say); then it syncs afresh."""
    connection = await _connection_guarded(connections.get_connection(session, ctx.workspace.id, connection_id))
    connection, changed = await _connection_guarded(
        connections.update_values(session, connection, name=body.name, values=body.values)
    )
    # Only new values have anything to prove: a rename never queues a run, even
    # on a connection still pending. An OAuth connection proves itself by signing in.
    if changed and connection.status == "pending":
        await _start(session, connection, new_values=True)
    return await _read(session, connection)


@router.post("/connections/{connection_id}/authorize", response_model=PluginAuthorizeRead)
async def authorize_connection(
    connection_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """A fresh sign-in link, to finish or redo the sign-in."""
    connection = await _connection_guarded(connections.get_connection(session, ctx.workspace.id, connection_id))
    link = await _connection_guarded(connections.authorize_url(session, connection, user_id=ctx.user_id))
    return PluginAuthorizeRead(authorize_url=link, redirect_uri=connections.redirect_uri())


@router.post("/oauth/callback", response_model=PluginConnectionRead)
async def oauth_callback(
    body: PluginOAuthCallback,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The service sent the browser back: the plugin trades the code for a token."""
    connection = await _connection_guarded(
        connections.finish_oauth(session, workspace_id=ctx.workspace.id, user_id=ctx.user_id, code=body.code, state=body.state)
    )
    await _start(session, connection)
    return await _read(session, connection)


@router.post("/connections/{connection_id}/sync", response_model=PluginConnectionRead)
async def sync_connection(
    connection_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Sync now, and wait for it (the plugin's timeout bounds the wait).

    409 while the connection is busy, and for one that only runs routines.
    """
    connection = await _connection_guarded(connections.get_connection(session, ctx.workspace.id, connection_id))
    integration = await connections.integration_of(session, connection)
    if integration is not None and not integration.syncs:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This connection doesn't sync; it runs its routines")
    try:
        synced = await connections.sync(session, connection)
    except connections.ConnectionBusy as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except connections.PluginOff as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.detail())
    except quota_service.SyncPausedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=exc.detail())
    except connection_service.WorkspaceSuspendedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return await _read(session, synced)


@router.post("/connections/{connection_id}/routines/{routine}/run", response_model=PluginConnectionRead)
async def run_connection_routine(
    connection_id: uuid.UUID,
    routine: str,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Run one routine now, and wait for it (its timeout bounds the wait). 409 while the connection is busy."""
    connection = await _connection_guarded(connections.get_connection(session, ctx.workspace.id, connection_id))
    row = await _connection_guarded(connections.get_routine(session, connection, routine))
    try:
        outcome = await _connection_guarded(connections.run_routine(session, connection, row))
    except connection_service.WorkspaceSuspendedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if outcome == "needs_auth":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The connection needs signing in again")
    if outcome == "busy":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The connection is busy; try again in a moment")
    return await _read(session, connection)


@router.delete("/connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection(
    connection_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Remove the connection, its secrets and its access token. Accounts it synced stay as manual ones."""
    connection = await _connection_guarded(connections.get_connection(session, ctx.workspace.id, connection_id))
    await connections.delete(session, connection)


def _queue_sync(connection_id: uuid.UUID) -> None:
    from app.tasks.plugin_tasks import sync_plugin_connection

    try:
        sync_plugin_connection.delay(str(connection_id))
    except Exception:  # noqa: BLE001 - the schedule picks it up anyway
        pass


def _queue_routines(connection_id: uuid.UUID, *, force: bool = False) -> None:
    from app.tasks.plugin_tasks import run_plugin_routines

    try:
        run_plugin_routines.delay(str(connection_id), force)
    except Exception:  # noqa: BLE001 - the schedule picks them up anyway
        pass


async def _start(session: AsyncSession, connection, *, new_values: bool = False) -> None:
    """A connection's first run: its sync, when the integration syncs, and its routines.

    With `new_values` the person just saved the form again. A connection that
    only runs routines has no sync to prove the new values, so it runs them all
    once, right away, instead of waiting for each routine's next window (up to
    a week). A connection that syncs is proved by that sync, and its routines
    keep their own schedules: they are not queued beside it, because a sync and
    a routine share one lock and the one that lost it would do nothing. The
    next beat tick runs the sync and then the routines that are due, in order.
    """
    integration = await connections.integration_of(session, connection)
    syncs = integration is None or integration.syncs
    if syncs:
        _queue_sync(connection.id)
    elif integration is not None and integration.routines:
        _queue_routines(connection.id, force=new_values)


def _file(data: bytes, content_type: str, cache: Literal["public", "private"] = "public") -> Response:
    """A plugin's file, sent so a browser takes it as its type and nothing else, and keeps it: its address is its checksum."""
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": f"{cache}, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/logos/{sha256}", include_in_schema=False)
async def plugin_logo(sha256: str, session: AsyncSession = Depends(get_async_session)) -> Response:
    """A logo from a plugin's package, by its checksum.

    No sign-in: it's an `<img>` source, and a checksum only finds a file
    that a public plugin release ships.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")
    logo = await logos.get(session, sha256)
    if logo is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")
    return _file(logo.data, logo.content_type)


@router.get("/scripts/{sha256}", response_class=PlainTextResponse)
async def plugin_script(
    sha256: str,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> Response:
    """A script an installed plugin draws its widgets with (ADR 0114), by its checksum.

    Sent as plain text: the page hands it to a locked worker, and no browser
    runs it as a script of this site.
    """
    data = await scripts.get(session, ctx.workspace.id, sha256)
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Script not found")
    return _file(data, "text/plain; charset=utf-8", "private")


@router.get("/icons/{name}", include_in_schema=False)
async def plugin_icon(name: str) -> Response:
    """A plugin's icon from the catalog, by its name there: `<sha256>.png` or `.webp`.

    No sign-in, like logos: it's an `<img>` source. Securo fetches it from
    the catalog's host and serves it only if it hashes to that name, so the
    browser never reaches the catalog.
    """
    icon = await service.icon(name) if index.ICON_NAME.fullmatch(name) else None
    if icon is None:
        # Not cached: the catalog may only be out of reach for now.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Icon not found", headers={"Cache-Control": "no-store"}
        )
    return _file(icon.data, icon.content_type)


@router.get("/catalog", response_model=list[PluginCatalogRead])
async def get_catalog(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The plugin catalog: one request to the index, now, never in the background."""
    items = await _guarded(service.catalog(session, ctx.workspace.id))
    return [_catalog_read(item) for item in items]


@router.get("/local", response_model=LocalPluginsRead)
async def get_local(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The plugins in folders on this server (`PLUGINS_LOCAL_DIR`), read now; no request anywhere."""
    items, problems = await service.local_catalog(session, ctx.workspace.id)
    return LocalPluginsRead(
        plugins=[_catalog_read(item) for item in items],
        # Folders are the operator's business, not every member's.
        problems=[PluginFolderProblemRead(folder=p.folder, reason=p.reason) for p in problems]
        if ctx.user.is_superuser
        else [],
    )


@router.get("/{owner}/{name}", response_model=PluginDetailRead)
async def get_details(
    owner: str,
    name: str,
    source: index.Source | None = Query(
        default=None,
        description="Where to read it. By default where the installed copy came from, else a folder, else the catalog.",
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """One plugin: its README, what it contains and its releases, fetched when it's opened."""
    details = await _guarded(service.details(session, ctx.workspace.id, f"{owner}/{name}", source=source))
    return PluginDetailRead(
        plugin=_catalog_read(details.item),
        readme=details.readme,
        contents=details.contents,
        releases=[PluginReleaseNotesRead.model_validate(release) for release in details.releases],
        whats_new=[release.version for release in details.whats_new],
    )


@router.get("/{owner}/{name}/plan", response_model=PluginPlanRead)
async def get_plan(
    owner: str,
    name: str,
    action: service.Action = Query(...),
    source: index.Source | None = Query(default=None, description="For an install: which of the two copies."),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """What an action on the plugin would do here, and the token to confirm it."""
    plan = await _guarded(
        service.plan(session, ctx.workspace.id, f"{owner}/{name}", action, lang=_lang(ctx), source=source)
    )
    return _plan_read(plan)


@router.post("/{owner}/{name}/apply", response_model=PluginPlanRead)
async def apply_plan(
    owner: str,
    name: str,
    body: PluginApplyRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Carry out a plan from `/plan`. 409 and nothing changes if it moved since."""
    plan = await _guarded(
        service.apply(
            session, ctx.workspace.id, ctx.user_id, f"{owner}/{name}", body.action,
            commit=body.commit, token=body.token, lang=_lang(ctx), is_owner=ctx.is_owner, source=body.source,
        )
    )
    return _plan_read(plan)


#: No 502 or 504: a proxy in front may answer with a page of its own instead, and the reason would be lost.
_ACTION_STATUS: dict[plugin_action_service.Problem, int] = {
    "refused": 422, "failed": 422, "slow": 503, "busy": 429, "updated": 409, "gone": 404, "unavailable": 503,
    "conflict": 409, "full": 422, "forbidden": 403,
}


async def _action(session: AsyncSession, ctx: WorkspaceContext, plugin_id: str, key: str, body: PluginActionRequest, *, saves: bool):
    try:
        result = await plugin_action_service.run_action(
            session, ctx.id, ctx.user_id, plugin_id, key,
            commit=body.commit, args=body.args, lang=stored_language(ctx.user.preferences), saves=saves,
        )
    except plugin_action_service.ActionFailed as exc:
        raise HTTPException(
            status_code=_ACTION_STATUS[exc.problem], detail={"code": f"plugin_action_{exc.problem}", "message": exc.message}
        ) from None
    # As it was made and measured. Written again, one nested deep enough would fail.
    return Response(b'{"result":' + result + b"}", media_type="application/json")


@router.post("/{owner}/{name}/actions/{key}", response_model=PluginActionResult)
async def run_action(
    owner: str,
    name: str,
    key: str,
    body: PluginActionRequest,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Have an installed plugin's code work something out for its widget (ADR 0116).

    For whoever can open the widget, viewers too: such an action gets data and
    answers, and changes nothing of the workspace. One that saves is refused here.
    """
    return await _action(session, ctx, f"{owner}/{name}", key, body, saves=False)


@router.post("/{owner}/{name}/actions/{key}/save", response_model=PluginActionResult)
async def run_saving_action(
    owner: str,
    name: str,
    key: str,
    body: PluginActionRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Run an action that may write to the plugin's store (ADR 0118), for people who can change the workspace.

    What it asks to keep is saved all together once it answered, or none of
    it: 409 when a value changed after the widget read it, 422 when the plugin
    would keep too much.
    """
    return await _action(session, ctx, f"{owner}/{name}", key, body, saves=True)
