"""Connections a workspace makes through a plugin's integrations.

A connection is what the person set up (a name, the fields of the
integration's form) plus what the plugin keeps between calls. The backend
never runs the plugin: it seals the secrets, and for every call opens them
and hands them to the plugin runner with the connection's settings, its
cursor and, for plugins that declared `api_scopes`, a token limited to those
scopes. The plugin answers with a new cursor and, after signing in or
refreshing, new secrets to seal.

Sign-in (`oauth`): the plugin builds the link to the service; the service
sends the browser back to Securo's `/plugins/oauth/callback` page, and the
plugin trades the code for a token. The state is single use and bound to the
person and workspace that started it.

Provider integrations (`provides`): the connection comes with a bank
connection of its own, and `sync` returns records that Securo writes through
the bank sync pipeline (`app.plugins.contract`, `app.plugins.provider`). The
plugin's cursor is kept only once its records are written, so a sync that
fails is fetched again.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import secrets as secrets_module
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import app_clock
from app.core.auth import stored_language
from app.core.config import get_settings
from app.core import redis as redis_store
from app.models.access_token import AccessToken
from app.models.bank_connection import LAST_SYNC_FAILURE_KEY, BankConnection
from app.models.plugin_connection import PluginConnection, PluginConnectionRoutine
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import logos, notifications, runner, storage, vault
from app.plugins.contract import PayloadError, parse_payload
from app.plugins.manifest import FormField, Integration, Manifest, localized, parse_manifest
from app.plugins.provider import PluginPayloadProvider, provider_name
from app.services import access_token_service, notification_service, oauth_state, quota_service
from app.services.workspace_status_service import SUSPENDED_DETAIL, hold_active

logger = logging.getLogger(__name__)

#: Keys of `secrets` that belong to Securo, not to the plugin.
_API_TOKEN = "__securo_api_token"
#: Longest wait after repeated failures before the next scheduled sync.
_MAX_BACKOFF = timedelta(hours=24)
STATUSES = ("pending", "active", "error", "needs_auth")
#: A plugin connection's status, as its bank connection shows it.
BANK_STATUS = {"pending": "active", "active": "active", "error": "error", "needs_auth": "expired"}
#: How far back the plugin is asked to re-read, as the bank sync does.
_SINCE_OVERLAP = timedelta(days=14)
_BANK_GONE = "its bank connection is gone; remove it and connect again"


class PluginConnectionError(Exception):
    """The request can't be carried out; the message is safe to show."""


class PluginOff(PluginConnectionError):
    """Nothing runs for this connection now: its plugin is off, or only the other copy of it has this integration.

    Not a failure: the connection stays as it was. `waiting` tells the second
    case from the first.
    """

    def __init__(self, message: str, *, waiting: bool = False):
        super().__init__(message)
        self.waiting = waiting

    def detail(self) -> dict[str, Any]:
        """For the API: a code, so a screen can say it's paused rather than that something failed."""
        return {"code": "plugin_off", "waiting": self.waiting, "message": str(self)}


class ConnectionBusy(PluginConnectionError):
    """Another sync or a routine holds the connection's lock; nothing ran, and trying again shortly works."""


class ConnectionNotFound(Exception):
    pass


def redirect_uri() -> str:
    """Where a service sends the browser back after signing in: register this with it."""
    return f"{get_settings().frontend_url.rstrip('/')}/plugins/oauth/callback"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime | None) -> datetime | None:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


async def _installed(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> tuple[WorkspacePlugin, Manifest]:
    record = await session.scalar(
        select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id, WorkspacePlugin.plugin_id == plugin_id)
    )
    if record is None or not record.manifest:
        raise PluginConnectionError(f"{plugin_id} isn't installed in this workspace")
    if not record.enabled:
        raise PluginOff("its plugin is off; use its local copy again to run this")
    return record, parse_manifest(record.manifest)


def _call_of(record: WorkspacePlugin, connection: PluginConnection) -> tuple[str, uuid.UUID | None]:
    """What a call runs with: the copy of the plugin, and the connection's key into the workspace."""
    return record.commit, connection.access_token_id


async def _check_current(
    session: AsyncSession, connection: PluginConnection, called: tuple[str, uuid.UUID | None] | None
) -> None:
    """Before a failure is recorded: that it is a failure of what runs this connection now.

    A change to the plugin while the call ran can revoke the call's token, so
    how it ended says nothing of the connection then. `PluginOff` when nothing
    runs it anymore, `ConnectionBusy` when something else does, another copy
    or the same one with another token: the next run is that one's. `called`
    is what the call ran with (`_call_of`), None when it never began.
    """
    with session.no_autoflush:
        # Held until the failure is saved, so no change lands in between.
        await hold_active(session, [connection.workspace_id])
        record = await session.scalar(
            select(WorkspacePlugin)
            .where(
                WorkspacePlugin.workspace_id == connection.workspace_id,
                WorkspacePlugin.plugin_id == connection.plugin_id,
            )
            .execution_options(populate_existing=True)
        )
        await session.refresh(connection, attribute_names=["access_token_id"])
    if record is None or (record.enabled and called in (None, _call_of(record, connection))):
        return
    # Nothing to save, so let go: the caller may go on to another call with this session.
    await session.commit()
    await _runnable(session, connection)
    raise ConnectionBusy("its plugin changed while this ran; try again in a moment")


async def _runnable(
    session: AsyncSession, connection: PluginConnection
) -> tuple[WorkspacePlugin, Manifest, Integration]:
    """What runs this connection; `PluginOff` when nothing does for now."""
    record, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
    integration = _find(manifest, connection.integration)
    if integration is None:
        raise PluginOff("the version in use doesn't have this integration; it waits for the one that does", waiting=True)
    return record, manifest, integration


def _integration(manifest: Manifest, key: str) -> Integration:
    found = next((i for i in manifest.contributes.integrations if i.key == key), None)
    if found is None:
        raise PluginConnectionError(f"{manifest.id} has no integration {key}")
    return found


async def list_connections(session: AsyncSession, workspace_id: uuid.UUID) -> list[PluginConnection]:
    rows = await session.scalars(
        select(PluginConnection)
        .where(PluginConnection.workspace_id == workspace_id)
        .order_by(PluginConnection.plugin_id, PluginConnection.created_at)
    )
    return list(rows.all())


async def get_connection(session: AsyncSession, workspace_id: uuid.UUID, connection_id: uuid.UUID) -> PluginConnection:
    connection = await session.get(PluginConnection, connection_id)
    if connection is None or connection.workspace_id != workspace_id:
        raise ConnectionNotFound
    return connection


async def create(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    can_write: bool,
    plugin_id: str,
    integration_key: str,
    name: str,
    values: dict[str, Any],
    lang: str,
) -> tuple[PluginConnection, str | None]:
    """A new connection, and the sign-in link when the integration uses OAuth."""
    # Held until the commit: turning the plugin off meanwhile would miss this
    # connection, and leave it a token nobody revokes.
    if workspace_id not in await hold_active(session, [workspace_id]):
        raise PluginConnectionError(SUSPENDED_DETAIL)
    record, manifest = await _installed(session, workspace_id, plugin_id)
    integration = _integration(manifest, integration_key)
    if integration.is_provider:
        # It brings a bank connection, which counts toward the account's limit (ADR 0049).
        await quota_service.check_new_bank_connection(session, workspace_id)
    config, secrets = _split(integration, values)
    name = name.strip() or localized(integration.name, lang)

    if manifest.api_scopes:
        # The token shows in the workspace's access tokens, named after the
        # plugin, and is revoked with the connection. It stays in this
        # transaction: the connection and its bank row commit with it, so the
        # quota lock taken above covers the insert it guards (ADR 0049).
        token, raw = await access_token_service.create_token(
            session,
            workspace_id=workspace_id,
            user_id=user_id,
            can_write=can_write,
            name=f"{localized(manifest.name, lang)}: {name}"[:100],
            scopes=[s.scope for s in manifest.api_scopes],
            expires_in_days=None,
            commit=False,
        )
        secrets[_API_TOKEN] = raw
        token_id: uuid.UUID | None = token.id
    else:
        token_id = None

    connection = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=plugin_id,
        integration=integration.key,
        name=name[:100],
        status="needs_auth" if integration.auth == "oauth" else "pending",
        config=config,
        secrets=vault.seal(secrets),
        state={},
        sync_minutes=integration.sync_minutes,
        access_token_id=token_id,
        failures=0,
        created_by=user_id,
    )
    if integration.is_provider:
        await _add_bank(session, connection, localized(manifest.name, lang), user_id)
    session.add(connection)
    await session.flush()
    await _follow_routines(session, connection, integration)
    await session.commit()
    await session.refresh(connection)
    link = None
    if integration.auth == "oauth":
        try:
            link = await authorize_url(session, connection, user_id=user_id, record=record)
        except Exception:
            # Without a sign-in link the connection can't be finished: don't leave it (or its token) behind.
            await delete(session, connection)
            raise
    return connection, link


async def _add_bank(session: AsyncSession, connection: PluginConnection, institution: str, user_id: uuid.UUID) -> None:
    """The bank connection a provider integration syncs into, listed under Bank Connections from the start.

    The institution is named after the plugin (an "Interactive Brokers"
    plugin), as a native connection is named after its bank.
    """
    bank = BankConnection(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=connection.workspace_id,
        provider=provider_name(connection.plugin_id),
        external_id=str(connection.id),
        institution_name=institution[:255],
        display_name=connection.name,
        credentials={},
        settings={},
        status=BANK_STATUS.get(connection.status, "error"),
    )
    session.add(bank)
    await session.flush()
    connection.bank_connection_id = bank.id


async def _drop_bank(session: AsyncSession, connection: PluginConnection, *, keep_records: bool) -> None:
    """Take the connection's bank connection away (not committed).

    With `keep_records` the accounts carry on as manual ones with their
    transactions. Only someone asking for it deletes them: never removing the
    connection by itself, nor the plugin going (removed, or an update that
    stops providing), so no release of a plugin can take anyone's history.
    """
    if connection.bank_connection_id is None:
        return
    from app.services import connection_service

    bank_id, connection.bank_connection_id = connection.bank_connection_id, None
    if keep_records:
        await connection_service.unlink_connection(session, bank_id, connection.workspace_id)
    else:
        await connection_service.delete_connection(session, bank_id, connection.workspace_id, commit=False)


async def for_bank_connection(
    session: AsyncSession, workspace_id: uuid.UUID, bank_connection_id: uuid.UUID
) -> PluginConnection | None:
    """The plugin connection that syncs a bank connection, if a plugin does."""
    return await session.scalar(
        select(PluginConnection).where(
            PluginConnection.workspace_id == workspace_id,
            PluginConnection.bank_connection_id == bank_connection_id,
        )
    )


async def update_values(
    session: AsyncSession, connection: PluginConnection, *, name: str | None, values: dict[str, Any]
) -> tuple[PluginConnection, bool]:
    """New form values for a connection (reconnecting after a password change, say).

    A field left blank keeps what it had, so a secret never has to be typed
    again to change something else. A choice is the exception: its form shows
    the current one, so a blank choice means none (ADR 0112). What the plugin
    stored itself (a refresh token, say) is kept too. Returns the connection
    and whether any value changed: only then does it have to prove itself
    again; a rename alone leaves it as it was.

    Not while it syncs: the sync would save back the secrets it started with.
    """
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise PluginConnectionError("this connection is syncing right now; try again in a moment")
    try:
        # The workspace, then the connection, held until the save: a change to
        # the plugin may be giving it another token.
        if connection.workspace_id not in await hold_active(session, [connection.workspace_id]):
            raise PluginConnectionError(SUSPENDED_DETAIL)
        await session.refresh(connection, with_for_update=True)
        return await _update_values(session, connection, name=name, values=values)
    finally:
        await _release(lock)


async def _update_values(
    session: AsyncSession, connection: PluginConnection, *, name: str | None, values: dict[str, Any]
) -> tuple[PluginConnection, bool]:
    _, _, integration = await _runnable(session, connection)
    try:
        secrets = vault.unseal(connection.secrets)
    except vault.SealBroken:
        secrets = {}
    config = dict(connection.config or {})
    given = {k: v for k, v in values.items() if not (v is None or (isinstance(v, str) and not v.strip()))}
    fields = {f.key: f for f in integration.fields}
    unknown = set(values) - set(fields)
    if unknown:
        raise PluginConnectionError(f"unknown fields: {', '.join(sorted(unknown))}")
    choices = {k for k, f in fields.items() if f.type == "choice"}
    # What a secret text field held before an update made it a choice: never an
    # answer, so it is asked for again even when it matches an option (ADR 0112).
    sealed = {k for k in choices if k in secrets and k not in config}
    for key in sorted(sealed - set(values)):
        raise _choose_again(fields[key])
    kept = {
        **{k: v for k, v in config.items() if k in fields},
        **{k: v for k, v in secrets.items() if k in fields and k not in choices},
    }
    # A choice sent blank is "None", picked on purpose: it doesn't keep the old one.
    cleared = {k for k in values if k not in given and k in choices and (k in kept or k in sealed)}
    kept = {k: v for k, v in kept.items() if k not in cleared}
    changes = cleared | {k for k, v in given.items() if kept.get(k) != v}
    new_config, new_secrets = _split(integration, {**kept, **given})
    connection.config = new_config
    # The form's secrets replace theirs; everything else the plugin or Securo stored stays.
    connection.secrets = vault.seal({**{k: v for k, v in secrets.items() if k not in fields}, **new_secrets})
    if name is not None and name.strip():
        connection.name = name.strip()[:100]
    if changes:
        # New values have to prove themselves: it waits for the run that
        # checks them. A rename alone changes nothing about its state.
        # A sign-in connection proves itself by signing in, but another choice
        # alone doesn't end the sign-in it has: the next run uses it.
        only_choices = changes <= choices
        if integration.auth != "oauth" or (only_choices and connection.status != "needs_auth"):
            connection.status = "pending"
        connection.failures = 0
        connection.last_error = None
        # Only new values end the reason the old ones left; a rename does not.
        await _forget_bank_failure(session, connection)
    if connection.bank_connection_id is not None:
        bank = await session.get(BankConnection, connection.bank_connection_id)
        if bank is not None:
            bank.display_name = connection.name
    await _mirror_status(session, connection)
    await session.commit()
    return connection, bool(changes)


def _split(integration: Integration, values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The form's values as settings and secrets; refuses unknown or missing fields."""
    fields = {f.key: f for f in integration.fields}
    unknown = set(values) - set(fields)
    if unknown:
        raise PluginConnectionError(f"unknown fields: {', '.join(sorted(unknown))}")
    config: dict[str, Any] = {}
    secrets: dict[str, Any] = {}
    for key, field in fields.items():
        value = values.get(key)
        if isinstance(value, str):
            value = value.strip()
        if value in (None, ""):
            if field.required:
                raise PluginConnectionError(f"{key} is required")
            continue
        if field.type == "file":
            value = _file(field, value)
        elif field.type == "choice":
            if value not in field.option_values:
                raise PluginConnectionError(f"{key} must be one of: {', '.join(field.option_values)}")
        elif not isinstance(value, str) or len(value) > 20000:
            raise PluginConnectionError(f"{key} must be text")
        (secrets if field.secret else config)[key] = value
    return config, secrets


def _choose_again(field: FormField) -> PluginConnectionError:
    return PluginConnectionError(
        f'"{localized(field.label, "en")}" needs a new choice; edit the connection and choose again'
    )


def _check_choices(integration: Integration, config: dict[str, Any], secrets: dict[str, Any]) -> None:
    """Refuses a stored choice the installed version doesn't offer.

    An update can remove the option a connection uses, or turn a text field
    into a choice; a secret one left its value sealed, where a choice is never
    read. The plugin never gets such a value: the connection waits
    for the person to choose again (ADR 0112).
    """
    for field in integration.fields:
        if field.type != "choice":
            continue
        if config[field.key] not in field.option_values if field.key in config else field.key in secrets:
            raise _choose_again(field)


def _file(field: FormField, value: Any) -> dict[str, str]:
    """A file field's value, checked: `{"name", "content"}` with the content in base64."""
    if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not isinstance(value.get("content"), str):
        raise PluginConnectionError(f"{field.key} must be a file")
    # Only the file's own name: a browser may send a path.
    name = value["name"].replace("\\", "/").rsplit("/", 1)[-1].strip()[:255]
    if not name:
        raise PluginConnectionError(f"{field.key} must be a file")
    if field.accept and not any(name.lower().endswith(ext) for ext in field.accept):
        raise PluginConnectionError(f"{field.key} must be a {', '.join(field.accept)} file")
    # A size check before decoding, so a huge upload is refused without holding it twice.
    if len(value["content"]) > (field.max_kb * 1024 * 4) // 3 + 4:
        raise PluginConnectionError(f"{field.key} must be at most {field.max_kb} KB")
    try:
        data = base64.b64decode(value["content"], validate=True)
    except (binascii.Error, ValueError):
        raise PluginConnectionError(f"{field.key} can't be read as a file") from None
    if not data:
        raise PluginConnectionError(f"{field.key} is empty")
    if len(data) > field.max_kb * 1024:
        raise PluginConnectionError(f"{field.key} must be at most {field.max_kb} KB")
    return {"name": name, "content": base64.b64encode(data).decode()}


def file_summary(value: Any) -> Any:
    """A stored value as the API shows it: a file's name and size, never its content."""
    if isinstance(value, dict) and isinstance(value.get("content"), str):
        try:
            size = len(base64.b64decode(value["content"]))
        except (binascii.Error, ValueError):
            size = 0
        return {"name": value.get("name"), "size": size}
    return value


async def _timezone_name(session: AsyncSession, workspace_id: uuid.UUID) -> str:
    """The IANA name of the timezone the workspace runs on, as app_clock resolves it.

    A plugin turns a provider's UTC timestamps into the workspace's calendar days
    with it. A host zone without an IANA name falls back to UTC.
    """
    async with app_clock.use_timezone(session, workspace_id, fresh=True):
        return app_clock.app_timezone().key or "UTC"


#: A language code as Securo stores one (`en`, `pt-BR`, `zh-HK`).
_LANGUAGE_CODE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}")


def _language_code(preferences: object) -> str:
    """The account's language, or English when what is stored isn't shaped like a code.

    Preferences take any JSON through the API, and only a code may reach the
    plugin.
    """
    language = stored_language(preferences)
    return language if _LANGUAGE_CODE.fullmatch(language) else "en"


async def _languages(session: AsyncSession, workspace_id: uuid.UUID) -> list[str]:
    """The languages the people who can act on a connection read Securo in.

    Those are the owners, editors and external manager, who also get the
    connection's notifications: a plugin writes its texts for them (#2636).
    Each account's language once, English for one without, and English alone
    when nobody is left; only the codes leave Securo, nothing else about the
    people.
    """
    readers = await notification_service.recipient_users(session, workspace_id, writers=True)
    return sorted({_language_code(user.preferences) for user in readers}) or ["en"]


def _securo(
    connection: PluginConnection, secrets: dict[str, Any], timezone_name: str, languages: list[str]
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "api_url": get_settings().plugins_api_url,
        "workspace_id": str(connection.workspace_id),
        "connection_id": str(connection.id),
        "integration": connection.integration,
        "timezone": timezone_name,
        "languages": languages,
    }
    if secrets.get(_API_TOKEN):
        context["token"] = secrets[_API_TOKEN]
    return context


async def _call(
    session: AsyncSession,
    connection: PluginConnection,
    method: str,
    params: dict[str, Any],
    record: WorkspacePlugin | None = None,
    *,
    timeout: int | None = None,
    store: storage.Access | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Call the connection's plugin; returns the result and the opened secrets.

    A plugin's error message never carries one of its secrets back out: any
    secret value in it is masked before it is stored or shown, and so is any
    encrypted value of its store. Without `store`, the call reads its store
    and can't write to it (ADR 0118).
    """
    if record is None:
        record, manifest, _ = await _runnable(session, connection)
    else:
        manifest = parse_manifest(record.manifest)
    try:
        secrets = vault.unseal(connection.secrets)
    except vault.SealBroken as exc:
        raise PluginConnectionError("its secrets can't be read anymore; set it up again") from exc
    _check_choices(_integration(manifest, connection.integration), connection.config or {}, secrets)
    plugin_secrets = {k: v for k, v in secrets.items() if not k.startswith("__securo_")}
    if store is None:
        store = storage.Access(session, connection.workspace_id, connection.plugin_id, writable=False)
    securo = _securo(
        connection,
        secrets,
        await _timezone_name(session, connection.workspace_id),
        await _languages(session, connection.workspace_id),
    )

    async def run() -> Any:
        async with runner.RunnerClient() as client:
            return await client.call(
                connection.plugin_id,
                method,
                params,
                secrets=plugin_secrets,
                config=dict(connection.config or {}),
                securo=securo,
                commit=record.commit,
                timeout=timeout,
                store=store,
            )

    try:
        try:
            result = await run()
        except runner.RunnerRefused as exc:
            # The runner lost this commit (a new volume, a race with a removal):
            # put it back from the catalog or its folder when they still have it, once.
            if exc.status != 404 or not await _reinstall(session, record):
                raise
            result = await run()
    except runner.PluginCallFailed as exc:
        raise runner.PluginCallFailed(exc.kind, store.mask(mask(exc.message, secrets))) from None
    return result, secrets


def mask(message: str, secrets: dict[str, Any]) -> str:
    """`message` without any of the secret values, however nested (or NUL bytes, which Postgres refuses).

    A text is also looked for as `repr` and JSON write it, with its line breaks, quotes and backslashes escaped: an
    error such as `KeyError(value)` shows it so. The runner masks its log the same way (`_forms` in
    `plugin_runner/store.py`).
    """
    values: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)
        elif isinstance(value, str):
            values.update({value, repr(value)[1:-1], json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]})
        elif value is not None and not isinstance(value, bool):
            values.add(str(value))

    collect(secrets)
    for value in sorted(values, key=len, reverse=True):
        if len(value) >= 4:
            message = message.replace(value, "***")
    return message.replace("\x00", "")


async def _reinstall(session: AsyncSession, record: WorkspacePlugin) -> bool:
    """Put the installed copy's code back on the runner from where it came; False when that can't be done.

    Only what the workspace still runs: a call that waited while its plugin was
    updated or removed finds the code gone too, and it must stay gone.

    Only the very same code: a folder edited since holds something the owner
    hasn't agreed to, so that one waits for an update, and says so.
    """
    from app.plugins import index, local, service

    # Asked again, and not through `record`, which may have been read before the wait.
    still = await session.scalar(
        select(WorkspacePlugin.id).where(
            WorkspacePlugin.id == record.id, WorkspacePlugin.commit == record.commit, WorkspacePlugin.enabled.is_(True)
        )
    )
    if still is None or not record.manifest:
        return False
    entry: service.Entry | None
    try:
        if record.source == "local":
            plugin = (await local.read_all()).get(record.plugin_id)
            entry = local.LocalEntry.of(plugin) if plugin and plugin.content_id == record.commit else None
        else:
            async with index.http_client() as http:
                releases = (await index.fetch_releases(http)).get(record.plugin_id, [])
            # None: the catalog no longer lists that release, so the owner has to update.
            entry = next((e for e in releases if e.commit == record.commit), None)
        if entry is not None:
            await service.install_on_runner(entry, parse_manifest(record.manifest))
            logger.info("Reinstalled %s at %s on the plugin runner", record.plugin_id, record.commit)
            return True
    except (index.PluginIndexError, runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        logger.warning("Couldn't reinstall %s on the plugin runner: %s", record.plugin_id, exc)
        return False
    if record.source == "local":
        raise runner.RunnerRefused(
            "the plugin runner lost its code, and its folder has changed or is gone: update the plugin", 404
        )
    return False


async def authorize_url(
    session: AsyncSession, connection: PluginConnection, *, user_id: uuid.UUID, record: WorkspacePlugin | None = None
) -> str:
    """The service's sign-in link for this connection, built by the plugin."""
    if record is None:
        record, _, _ = await _runnable(session, connection)
    state = await oauth_state.store_state(
        {
            "kind": "plugin",
            "connection_id": str(connection.id),
            "user_id": str(user_id),
            "workspace_id": str(connection.workspace_id),
        }
    )
    result, _ = await _call(session, connection, "oauth_url", {"redirect_uri": redirect_uri(), "state": state}, record)
    url = result.get("url") if isinstance(result, dict) else result
    if not isinstance(url, str) or urlsplit(url).scheme != "https":
        raise PluginConnectionError("the plugin didn't return an https sign-in link")
    return url


async def finish_oauth(
    session: AsyncSession, *, workspace_id: uuid.UUID, user_id: uuid.UUID, code: str, state: str
) -> PluginConnection:
    payload = await oauth_state.consume_state(state)
    if (
        not payload
        or payload.get("kind") != "plugin"
        or payload.get("user_id") != str(user_id)
        or payload.get("workspace_id") != str(workspace_id)
    ):
        raise PluginConnectionError("this sign-in link expired or wasn't started here; try again")
    connection = await get_connection(session, workspace_id, uuid.UUID(payload["connection_id"]))
    result, secrets = await _call(session, connection, "oauth_exchange", {"code": code, "redirect_uri": redirect_uri()})
    signed_in = await _keep(session, connection, result, secrets)
    connection.status = "pending"
    connection.last_error = None
    if signed_in:
        await _forget_bank_failure(session, connection)
    await _mirror_status(session, connection)
    await session.commit()
    return connection


async def _forget_bank_failure(session: AsyncSession, connection: PluginConnection) -> None:
    """New credentials end the reason the old ones left on the bank card (issue #1405)."""
    if connection.bank_connection_id is None:
        return
    bank = await session.get(BankConnection, connection.bank_connection_id)
    settings = (bank.settings if bank is not None else None) or {}
    if bank is not None and LAST_SYNC_FAILURE_KEY in settings:
        bank.settings = {k: v for k, v in settings.items() if k != LAST_SYNC_FAILURE_KEY}


async def _keep(session: AsyncSession, connection: PluginConnection, result: Any, secrets: dict[str, Any]) -> bool:
    """Store what a call handed back: new secrets (merged) and a new cursor.

    True when the call handed back secrets of its own to store."""
    if not isinstance(result, dict):
        return False
    stored = await _keep_secrets(session, connection, result.get("secrets"), secrets)
    new_state = result.get("state")
    if isinstance(new_state, dict):
        connection.state = new_state
    return stored


async def _keep_secrets(session: AsyncSession, connection: PluginConnection, new: Any, known: dict[str, Any]) -> bool:
    """Merge the secrets a call handed back into the connection's; True when there were any.

    Into what is stored now, not into what the call started with (`known`):
    the plugin can be turned off and used again, or updated, while it runs,
    which revokes Securo's own token there and puts another. Both rows stay
    locked until the commit, the workspace first as everywhere else, so
    neither overwrites the other.
    """
    own = {k: v for k, v in new.items() if not str(k).startswith("__securo_")} if isinstance(new, dict) else {}
    if not own:
        return False
    with session.no_autoflush:  # what the caller wrote would lock the connection before the workspace
        await hold_active(session, [connection.workspace_id])
        await session.refresh(connection, attribute_names=["secrets"], with_for_update=True)
    try:
        current = vault.unseal(connection.secrets)
    except vault.SealBroken:
        current = {k: v for k, v in known.items() if not k.startswith("__securo_")}
    connection.secrets = vault.seal({**current, **own})
    return True


async def _save_store(
    session: AsyncSession,
    connection: PluginConnection,
    installed: tuple[uuid.UUID, str],
    store: storage.Access,
    secrets: dict[str, Any],
) -> str | None:
    """What the call asked to keep in its plugin's store (ADR 0118), in the transaction its cursor is kept in.

    The caller has committed the call's new secrets already, so a store that
    refuses never costs a new token. None when it is saved, or there was
    nothing to save; otherwise why not, with the transaction rolled back.
    Raises `WorkspaceSuspendedError`, and `ConnectionBusy` when the plugin was
    removed, switched off or updated while the call ran: `installed` is the
    plugin's row and release the call ran at. The reason is kept where every
    member reads it, so no secret of the connection (`secrets`) or the store
    is in it.
    """
    if not store.writes:
        return None
    from app.services.connection_service import WorkspaceSuspendedError

    with session.no_autoflush:
        if connection.workspace_id not in await hold_active(session, [connection.workspace_id]):
            raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
        now = await storage.installed_for_saving(session, connection.workspace_id, connection.plugin_id)
    if now is None or (now.id, now.commit) != installed or not now.enabled:
        await session.rollback()
        raise ConnectionBusy("its plugin changed while this ran; try again in a moment")
    try:
        await storage.save(session, connection.workspace_id, connection.plugin_id, store.writes)
    except storage.StoreConflict:
        message = "a value it saves was changed elsewhere while it ran"
    except storage.StoreRefused as exc:
        message = mask(store.mask(str(exc)), secrets)
    else:
        return None
    await session.rollback()
    return f"Securo couldn't keep what the plugin saved: {message}"


async def sync(session: AsyncSession, connection: PluginConnection) -> PluginConnection:
    """Run the plugin's `sync` once and record how it went.

    One sync per connection at a time (the schedule, "sync now" and the first
    sync can meet), and never beside a routine: raises `ConnectionBusy`, with
    nothing run, when the lock is taken. Raises `WorkspaceSuspendedError` when
    the workspace was suspended while the plugin ran: its new secrets are
    kept, its cursor and status are not.

    Raises `quota_service.SyncPausedError` before the plugin runs while the
    workspace's creator is above the connection number past the operator's
    date (ADR 0055), and the same when that date comes while the plugin
    runs; the connection is left as it is. Raises `PluginOff`, also leaving
    it as it is, when nothing runs it for now.
    """
    await quota_service.check_sync(session, connection.workspace_id)
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise ConnectionBusy("The connection is busy; try again in a moment")
    try:
        # Read again under the lock: another sync may have moved the cursor or the secrets.
        await session.refresh(connection)
        params: dict[str, Any] = {
            "state": dict(connection.state or {}),
            "last_sync_at": connection.last_sync_at.isoformat() if connection.last_sync_at else None,
        }
        provides: list[str] | None = None
        called: tuple[str, uuid.UUID | None] | None = None
        requested_since: date | None = None
        try:
            # One read of the installed version for the whole sync: an update
            # committed while the plugin runs must not change how its reply is read.
            record, manifest, _ = await _runnable(session, connection)
            installed, called = (record.id, record.commit), _call_of(record, connection)
            provides = _provides(connection, manifest)
            if provides is not None:
                since_str = await _since(session, connection)
                params["since"] = since_str
                requested_since = date.fromisoformat(since_str) if since_str else None
            store = storage.Access(session, connection.workspace_id, connection.plugin_id, writable=True)
            result, secrets = await _call(session, connection, "sync", params, record, store=store)
        except PluginOff:
            raise
        except runner.PluginCallFailed as exc:
            await _check_current(session, connection, called)
            if provides is not None and exc.kind == "RateLimited":
                _rate_limited(connection, f"{exc.kind}: {exc.message}")
            else:
                _failed(connection, f"{exc.kind}: {exc.message}", needs_auth=exc.kind in ("NeedsAuth", "AuthError"))
        except (runner.RunnerUnavailable, runner.RunnerRefused, PluginConnectionError) as exc:
            await _check_current(session, connection, called)
            _failed(connection, str(exc), needs_auth=False)
        else:
            if provides is None:
                await _recheck_quota(session, connection, result, secrets)
                reply = result if isinstance(result, dict) else {}
                # Its new secrets on their own first, as a provider's are: keeping the store can still fail.
                await _keep(session, connection, {"secrets": reply.get("secrets")}, secrets)
                await session.commit()
                refusal = await _save_store(session, connection, installed, store, secrets)
                if refusal is not None:
                    await session.refresh(connection)
                    _failed(connection, refusal, needs_auth=False)
                else:
                    await _keep(session, connection, {"state": reply.get("state")}, secrets)
                    _succeeded(connection)
                    await notifications.raise_from(session, connection, manifest, "sync", result)
            else:
                await _write_payload(
                    session,
                    connection,
                    provides,
                    result,
                    secrets,
                    installed,
                    manifest,
                    store,
                    requested_since=requested_since,
                )
        await _mirror_status(session, connection)
        await session.commit()
        return connection
    finally:
        await _release(lock)


def _provides(connection: PluginConnection, manifest: Manifest) -> list[str] | None:
    """What the connection's integration provides, or None when it writes through the API."""
    integration = _integration(manifest, connection.integration)
    if not integration.provides:
        return None
    if connection.bank_connection_id is None:
        # Nowhere to write its records: failing says so, where syncing on
        # would drop them and move the cursor past them.
        raise PluginConnectionError(_BANK_GONE)
    return list(integration.provides)


async def _since(session: AsyncSession, connection: PluginConnection) -> str | None:
    """The first day to re-read: the earliest active primary feed checkpoint
    (or the bank connection's last full sync), minus the usual overlap.

    Returns ``None`` (full history) when the bank connection has never synced,
    when failover dedup is pending for an open account fed by this connection
    (a closed account keeps its marker for when it reopens, but sync skips it,
    so it must not hold every other account on full history), when any active
    primary link has not yet
    completed a full import, or when any active secondary link belongs to an
    account whose current primary connection is unhealthy.
    """
    from app.models.account import Account
    from app.models.account_connection_link import AccountConnectionLink
    from app.services.connection_service import _failover_dedup_account_ids

    bank = await session.get(BankConnection, connection.bank_connection_id)
    if bank is None or bank.last_sync_at is None:
        return None
    failover_dedup_ids = _failover_dedup_account_ids(bank.settings)
    links = list(
        (
            await session.execute(
                select(AccountConnectionLink)
                .join(Account, Account.id == AccountConnectionLink.account_id)
                .where(
                    AccountConnectionLink.connection_id == bank.id,
                    AccountConnectionLink.status == "active",
                    Account.is_closed.is_(False),
                )
            )
        ).scalars()
    )
    if failover_dedup_ids & {str(lnk.account_id) for lnk in links}:
        return None
    primary_links = [lnk for lnk in links if lnk.is_primary_feed]
    if any(lnk.last_synced_at is None for lnk in primary_links):
        return None
    secondary_account_ids = {lnk.account_id for lnk in links if not lnk.is_primary_feed}
    if secondary_account_ids:
        healthy_primary_account_ids = set(
            (
                await session.execute(
                    select(AccountConnectionLink.account_id)
                    .join(
                        BankConnection,
                        BankConnection.id == AccountConnectionLink.connection_id,
                    )
                    .where(
                        AccountConnectionLink.account_id.in_(secondary_account_ids),
                        AccountConnectionLink.connection_id != bank.id,
                        AccountConnectionLink.status == "active",
                        AccountConnectionLink.is_primary_feed.is_(True),
                        BankConnection.status == "active",
                    )
                )
            ).scalars()
        )
        if secondary_account_ids - healthy_primary_account_ids:
            return None
    checkpoints = [
        cp
        for cp in (
            _aware(bank.last_sync_at),
            *(_aware(lnk.last_synced_at) for lnk in primary_links),
        )
        if cp is not None
    ]
    earliest = min(checkpoints)
    return (earliest - _SINCE_OVERLAP).date().isoformat()


async def _write_payload(
    session: AsyncSession,
    connection: PluginConnection,
    provides: list[str],
    result: Any,
    secrets: dict[str, Any],
    installed: tuple[uuid.UUID, str],
    manifest: Manifest,
    store: storage.Access,
    *,
    requested_since: date | None = None,
) -> None:
    """Write what `sync` returned through the bank sync pipeline, then keep the plugin's cursor.

    New secrets are kept whatever happens next, so a rotated token is never
    lost. The cursor is kept only once the records are written, and together
    with what the call saves to its store: a payload that is invalid, or fails
    to write, is fetched again on the next sync.
    """
    from app.services import connection_service

    commit = installed[1]
    reply = result if isinstance(result, dict) else {}
    await _keep(session, connection, {"secrets": reply.get("secrets")}, secrets)
    await session.commit()
    logo_urls = await logos.urls(session, connection.plugin_id, commit)
    try:
        payload = parse_payload(reply.get("data"), provides, logo_urls, {h.host for h in manifest.network})
    except PayloadError as exc:
        _failed(connection, str(exc), needs_auth=False)
        return
    if payload is not None:
        bank = await session.get(BankConnection, connection.bank_connection_id)
        if bank is None:
            _failed(connection, _BANK_GONE, needs_auth=False)
            return
        connection_id, workspace_id, bank_id, user_id = connection.id, connection.workspace_id, bank.id, bank.user_id
        try:
            await connection_service.sync_connection(
                session, bank_id, workspace_id, user_id,
                provider=PluginPayloadProvider(
                    bank.provider, payload, logo_urls, scope=bank.external_id,
                    complete_feed=_integration(manifest, connection.integration).complete_feed,
                    requested_since=requested_since,
                ),
            )
        except connection_service.WorkspaceSuspendedError:
            # Suspended while this run waited for the connection lock: nothing
            # is written into the workspace, and the cursor is not kept, so the
            # next run fetches the same payload again. The caller is told, so
            # it never reports the run as a refresh.
            raise
        except quota_service.SyncPausedError:
            # The operator's date came while the plugin ran (ADR 0055): a pause,
            # not a failure. The kept secrets stay, the cursor does not move, and
            # the connection is left as it is, as if the check at the start had refused.
            await session.rollback()
            raise
        except Exception as exc:  # noqa: BLE001 - recorded on the connection, retried on the next sync
            logger.exception("Writing the records of plugin connection %s failed", connection_id)
            refreshed = await session.get(PluginConnection, connection_id)
            if refreshed is None:
                return
            await session.refresh(refreshed)
            _failed(refreshed, f"Securo couldn't save what the plugin returned ({type(exc).__name__})", needs_auth=False)
            return
        await session.refresh(connection)
    else:
        # No records, so the pipeline's check never ran: check here before the cursor moves.
        await _recheck_quota(session, connection, reply, secrets)
    refusal = await _save_store(session, connection, installed, store, secrets)
    if refusal is not None:
        await session.refresh(connection)
        _failed(connection, refusal, needs_auth=False)
        return
    await _keep(session, connection, {"state": reply.get("state")}, secrets)
    _succeeded(connection)
    # Once its records are written, so a notification can lead to one of them.
    await notifications.raise_from(session, connection, manifest, "sync", reply)


async def _recheck_quota(session: AsyncSession, connection: PluginConnection, result: Any, secrets: dict[str, Any]) -> None:
    """Raise `SyncPausedError` when the operator's date came while the plugin ran (ADR 0055).

    The plugin's new secrets are kept, so a rotated token is never lost; the
    cursor and the status are not, as if the check at the start had refused.
    """
    try:
        await quota_service.check_sync(session, connection.workspace_id)
    except quota_service.SyncPausedError:
        reply = result if isinstance(result, dict) else {}
        await _keep(session, connection, {"secrets": reply.get("secrets")}, secrets)
        await session.commit()
        raise


def _succeeded(connection: PluginConnection) -> None:
    connection.status = "active"
    connection.last_error = None
    connection.failures = 0
    connection.last_sync_at = _now()


def _rate_limited(connection: PluginConnection, message: str) -> None:
    """The service is throttling: healthy, so no failure, and the next try waits the usual interval."""
    connection.status = "active"
    connection.last_error = message.replace("\x00", "")[:500]
    connection.last_sync_at = _now()


def rate_limited(connection: PluginConnection) -> bool:
    """Whether its last sync was throttled by the service: healthy, but nothing was pulled."""
    # A sync that succeeds clears the error, so only a throttled one is active with one.
    return connection.status == "active" and bool(connection.last_error)


async def _mirror_status(session: AsyncSession, connection: PluginConnection) -> None:
    """The bank connection shows the plugin connection's health (its last sync is the pipeline's)."""
    with session.no_autoflush:
        # Before what the caller wrote locks the connection: a notification needs
        # the workspace, which a change to the plugin holds while it waits for this connection.
        await hold_active(session, [connection.workspace_id])
    await notification_service.connection_changed(session, connection)
    if connection.bank_connection_id is None:
        return
    bank = await session.get(BankConnection, connection.bank_connection_id)
    if bank is not None:
        bank.status = BANK_STATUS.get(connection.status, "error")


#: Longest a sync can hold its lock, should the process die mid-sync.
_LOCK_SECONDS = 15 * 60


async def _acquire(key: str) -> bool:
    redis = await redis_store.get_redis()
    return bool(await redis.set(key, "1", nx=True, ex=_LOCK_SECONDS))


async def _release(key: str) -> None:
    redis = await redis_store.get_redis()
    await redis.delete(key)


def _failed(connection: PluginConnection, message: str, *, needs_auth: bool) -> None:
    connection.status = "needs_auth" if needs_auth else "error"
    connection.last_error = message.replace("\x00", "")[:500]
    connection.failures = (connection.failures or 0) + 1
    # Counts as an attempt, so the schedule backs off instead of retrying at once.
    connection.last_sync_at = _now()


def due(connection: PluginConnection, now: datetime | None = None) -> bool:
    """Whether the schedule should sync it now (backing off after failures)."""
    if connection.sync_minutes is None or connection.status == "needs_auth":
        return False
    return _due(connection.last_sync_at, connection.sync_minutes, connection.failures, now)


def _due(last_run: datetime | None, minutes: int, failures: int | None, now: datetime | None) -> bool:
    last = _aware(last_run)
    if last is None:
        return True
    wait = timedelta(minutes=minutes)
    if failures:
        wait = min(wait * (2 ** min(failures, 10)), max(_MAX_BACKOFF, wait))
    return (now or _now()) - last >= wait


# Routines --------------------------------------------------------------------


def routine_due(routine: PluginConnectionRoutine, connection: PluginConnection, now: datetime | None = None) -> bool:
    """Whether the schedule should run this routine now (backing off after its own failures)."""
    if connection.status == "needs_auth":
        return False
    return _due(routine.last_run_at, routine.every_minutes, routine.failures, now)


async def integration_of(session: AsyncSession, connection: PluginConnection) -> Integration | None:
    """The connection's integration as installed, or None when it can't be read."""
    try:
        _, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
        return _integration(manifest, connection.integration)
    except (PluginConnectionError, ConnectionNotFound):
        return None


async def list_routines(session: AsyncSession, connection_ids: list[uuid.UUID]) -> list[PluginConnectionRoutine]:
    if not connection_ids:
        return []
    rows = await session.scalars(
        select(PluginConnectionRoutine)
        .where(PluginConnectionRoutine.connection_id.in_(connection_ids))
        .order_by(PluginConnectionRoutine.created_at, PluginConnectionRoutine.routine)
    )
    return list(rows.all())


async def get_routine(session: AsyncSession, connection: PluginConnection, key: str) -> PluginConnectionRoutine:
    routine = await session.scalar(
        select(PluginConnectionRoutine).where(
            PluginConnectionRoutine.connection_id == connection.id, PluginConnectionRoutine.routine == key
        )
    )
    if routine is None:
        raise ConnectionNotFound
    return routine


async def _follow_routines(
    session: AsyncSession,
    connection: PluginConnection,
    integration: Integration,
    *,
    dropped: Collection[str] = (),
) -> None:
    """One row per routine the integration declares now: new ones added, `dropped` ones removed (not committed).

    A routine that stays keeps its state and history; its schedule follows the
    manifest. One that is neither declared nor dropped waits for the version
    that has it (`ManifestChange`).
    """
    existing = {r.routine: r for r in await list_routines(session, [connection.id])}
    declared = {r.key: r for r in integration.routines}
    for key, row in existing.items():
        if key in dropped and key not in declared:
            await session.delete(row)
    for key, routine in declared.items():
        row = existing.get(key)
        if row is None:
            session.add(
                PluginConnectionRoutine(
                    id=uuid.uuid4(), connection_id=connection.id, routine=key, every_minutes=routine.every_minutes,
                    timeout_seconds=routine.timeout_seconds, state={}, failures=0,
                )
            )
        else:
            row.every_minutes = routine.every_minutes
            row.timeout_seconds = routine.timeout_seconds


#: How a routine run ended: it ran (well or not), or it was skipped and why.
RoutineOutcome = Literal["ran", "busy", "needs_auth", "not_due"]


async def run_routine(
    session: AsyncSession,
    connection: PluginConnection,
    routine: PluginConnectionRoutine,
    *,
    scheduled: bool = False,
) -> RoutineOutcome:
    """Run one routine of a connection once and record how it went (ADR 0035).

    It holds the connection's lock, as a sync does: one call per connection at
    a time, so secrets one call refreshes are never overwritten by another.
    Under the lock it reads the connection and the routine again: one that
    needs signing in by then isn't run, and a `scheduled` run that another run
    already made isn't due anymore. "busy" when the lock is taken; the schedule
    tries again on its next round.

    The plugin's `routine` method gets the routine's key and its own state, and
    returns `{"state": ..., "secrets": ..., "notifications": ...}` as `sync`
    does (all optional; ADR 0098 for the last).
    Signing in again (NeedsAuth) stops the whole connection; any other failure
    is the routine's own and backs it off. Raises `PluginOff`, with nothing
    recorded, when nothing runs it for now, and `WorkspaceSuspendedError` when
    the workspace was suspended while it ran and it had something to keep in
    its plugin's store (ADR 0118): its new secrets are kept, the rest is not.
    """
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        return "busy"
    try:
        await session.refresh(connection)
        await session.refresh(routine)
        if connection.status == "needs_auth":
            return "needs_auth"
        if scheduled and not routine_due(routine, connection):
            return "not_due"
        params: dict[str, Any] = {
            "routine": routine.routine,
            "state": dict(routine.state or {}),
            "last_run_at": routine.last_run_at.isoformat() if routine.last_run_at else None,
        }
        called: tuple[str, uuid.UUID | None] | None = None
        try:
            record, manifest, integration = await _runnable(session, connection)
            installed, called = (record.id, record.commit), _call_of(record, connection)
            if all(r.key != routine.routine for r in integration.routines):
                raise PluginOff(
                    "the version in use doesn't have this routine; it waits for the one that does", waiting=True
                )
            store = storage.Access(session, connection.workspace_id, connection.plugin_id, writable=True)
            result, secrets = await _call(
                session, connection, "routine", params, record, timeout=routine.timeout_seconds, store=store
            )
        except PluginOff:
            raise
        except runner.PluginCallFailed as exc:
            await _check_current(session, connection, called)
            message = f"{exc.kind}: {exc.message}"
            _routine_failed(routine, message)
            if exc.kind in ("NeedsAuth", "AuthError"):
                connection.status = "needs_auth"
                connection.last_error = message.replace("\x00", "")[:500]
                await _mirror_status(session, connection)
        except (runner.RunnerUnavailable, runner.RunnerRefused, PluginConnectionError) as exc:
            await _check_current(session, connection, called)
            _routine_failed(routine, str(exc))
        else:
            if isinstance(result, dict):
                await _keep_secrets(session, connection, result.get("secrets"), secrets)
            # Kept on their own first: keeping the store can still fail.
            await session.commit()
            refusal = await _save_store(session, connection, installed, store, secrets)
            if refusal is not None:
                await session.refresh(connection)
                await session.refresh(routine)
                _routine_failed(routine, refusal)
            else:
                if isinstance(result, dict) and isinstance(result.get("state"), dict):
                    routine.state = result["state"]
                routine.last_run_at = _now()
                routine.last_error = None
                routine.failures = 0
                # A connection with no sync of its own is working once a routine ran.
                if connection.status == "pending" and integration.sync_minutes is None:
                    connection.status = "active"
                await notifications.raise_from(session, connection, manifest, f"routine:{routine.routine}", result)
        await session.commit()
        return "ran"
    except ConnectionBusy:
        return "busy"
    finally:
        await _release(lock)


async def _drop_routines(session: AsyncSession, connection: PluginConnection) -> None:
    """Its routines go with it (the foreign key cascades too; this keeps the session in step)."""
    for row in await list_routines(session, [connection.id]):
        await session.delete(row)


def _routine_failed(routine: PluginConnectionRoutine, message: str) -> None:
    routine.last_error = message.replace("\x00", "")[:500]
    routine.failures = (routine.failures or 0) + 1
    # Counts as an attempt, so the schedule backs off instead of retrying at once.
    routine.last_run_at = _now()


async def delete(session: AsyncSession, connection: PluginConnection, *, keep_records: bool = True) -> bool:
    """Remove a connection; `keep_records=False` also deletes the accounts and transactions it synced.

    False when it was already gone, with nothing deleted."""
    # The workspace, then the connection, then what hangs off it: a call that
    # reports and the hourly run lock in this order too, and any other order
    # deadlocks with them. So does a change to the plugin.
    await hold_active(session, [connection.workspace_id])
    # Read again: a change to the plugin this waited for may have given it
    # another token or bank connection, or removed it.
    locked = await session.scalar(
        select(PluginConnection)
        .where(PluginConnection.id == connection.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        return False
    await _drop_bank(session, connection, keep_records=keep_records)
    await _revoke_token(session, connection)
    await _drop_routines(session, connection)
    await notification_service.connection_changed(session, connection, removed=True)
    await session.delete(connection)
    await session.commit()
    return True


async def delete_all(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> int:
    """Every connection of a plugin being removed from a workspace (not committed)."""
    count = 0
    for connection in await of_plugin(session, workspace_id, plugin_id):
        await _drop_bank(session, connection, keep_records=True)
        await _revoke_token(session, connection)
        await _drop_routines(session, connection)
        await notification_service.connection_changed(session, connection, removed=True)
        await session.delete(connection)
        count += 1
    return count


@dataclass(frozen=True)
class ManifestChange:
    """What becomes of connections, routines and MCP servers when the installed manifest changes.

    An update takes away what the version it replaces had and the new one
    dropped. Anything else the new version doesn't have belongs to the other
    copy, the public version or the one in the server's folder: it stays as it
    is, runs nothing, and waits for that copy to be used again.
    """

    new: Manifest
    old: Manifest | None = None
    """The version an update replaces; None between a public version and a local copy, which drops nothing."""
    public: Manifest | None = None
    """The public version under a local copy that is being updated: what that one has is never dropped."""
    current: Manifest | None = None
    """What is installed until now, whatever the change: it names the integrations it leaves waiting."""

    def dropped(self, connection: PluginConnection) -> bool:
        """The update removes this connection: nothing can run it as it was set up anymore."""
        key = connection.integration
        had, has = _find(self.old, key), _find(self.new, key)
        if had is None or _find(self.public, key) is not None:
            return False
        stops_providing = connection.bank_connection_id is not None and had.is_provider
        return has is None or (stops_providing and not has.is_provider)

    def waits(self, connection: PluginConnection) -> bool:
        return _find(self.new, connection.integration) is None and not self.dropped(connection)

    def dropped_servers(self) -> set[str]:
        """The MCP servers the update removes, with the values filled in for them."""
        def keys(manifest: Manifest | None) -> set[str]:
            return {m.key for m in manifest.contributes.mcp_servers} if manifest is not None else set()

        return keys(self.old) - keys(self.new) - keys(self.public)

    def dropped_routines(self, key: str) -> set[str]:
        """The routines of an integration the update removes."""
        had, public = _find(self.old, key), _find(self.public, key)
        kept = {r.key for r in public.routines} if public is not None else set()
        return {r.key for r in had.routines} - kept if had is not None else set()


def _find(manifest: Manifest | None, key: str) -> Integration | None:
    integrations = manifest.contributes.integrations if manifest is not None else []
    return next((i for i in integrations if i.key == key), None)


async def of_plugin(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, *, lock: bool = False
) -> list[PluginConnection]:
    """The plugin's connections; `lock` reads them again and holds them, to change what a running call may too."""
    query = (
        select(PluginConnection)
        .where(PluginConnection.workspace_id == workspace_id, PluginConnection.plugin_id == plugin_id)
        .order_by(PluginConnection.id)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list((await session.scalars(query)).all())


async def follow_manifest(session: AsyncSession, workspace_id: uuid.UUID, change: ManifestChange, *, lang: str) -> None:
    """After a change the owner agreed to, connections act with the new scopes (not committed).

    Each connection's token gets exactly the manifest's scopes, one that waits
    included: it never keeps more than what is installed may do. A plugin that
    starts declaring scopes gets a token per connection; one that stops has
    its tokens revoked. A connection whose integration starts providing
    records gets its bank connection; one the change drops is removed.
    """
    manifest = change.new
    scopes = [s.scope for s in manifest.api_scopes]
    for connection in await of_plugin(session, workspace_id, manifest.id, lock=True):
        if change.dropped(connection):
            await _drop_bank(session, connection, keep_records=True)
            await _revoke_token(session, connection)
            await _drop_routines(session, connection)
            await notification_service.connection_changed(session, connection, removed=True)
            await session.delete(connection)
            continue
        integration = _find(manifest, connection.integration)
        left = _find(change.current, connection.integration)
        if integration is None and left is not None:
            connection.integration_name = dict(left.name)
        if integration is not None:
            connection.integration_name = None
            if integration.is_provider and connection.bank_connection_id is None and connection.created_by is not None:
                await _add_bank(session, connection, localized(manifest.name, lang), connection.created_by)
            connection.sync_minutes = integration.sync_minutes
            dropped = change.dropped_routines(integration.key)
            await _follow_routines(session, connection, integration, dropped=dropped)
        token = await session.get(AccessToken, connection.access_token_id) if connection.access_token_id else None
        if token is not None and token.revoked_at is None and scopes:
            token.scopes = list(scopes)
            continue
        # Revoked before anything else, so a token never outlives the scopes it was for.
        secrets = await _drop_token(session, connection)
        if secrets is None:
            continue  # set up again anyway; nothing to hand a token to
        if scopes and connection.created_by is not None:
            raw = access_token_service.TOKEN_PREFIX + secrets_module.token_urlsafe(32)
            fresh = AccessToken(
                workspace_id=workspace_id,
                user_id=connection.created_by,
                name=f"{localized(manifest.name, lang)}: {connection.name}"[:100],
                token_prefix=raw[: len(access_token_service.TOKEN_PREFIX) + 6],
                token_hash=access_token_service.hash_token(raw),
                scopes=list(scopes),
                created_at=_now(),
            )
            session.add(fresh)
            await session.flush()
            connection.access_token_id = fresh.id
            secrets[_API_TOKEN] = raw
        connection.secrets = vault.seal(secrets)


async def drop_tokens(session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str) -> None:
    """A plugin that is turned off keeps no key into the workspace (not committed); using it again makes new ones."""
    for connection in await of_plugin(session, workspace_id, plugin_id, lock=True):
        await _drop_token(session, connection)


async def _drop_token(session: AsyncSession, connection: PluginConnection) -> dict[str, Any] | None:
    """Revoke the connection's token and forget it; the secrets without it, or None when they can't be read."""
    await _revoke_token(session, connection)
    connection.access_token_id = None
    try:
        secrets = vault.unseal(connection.secrets)
    except vault.SealBroken:
        return None
    if secrets.pop(_API_TOKEN, None) is not None:
        connection.secrets = vault.seal(secrets)
    return secrets


async def _revoke_token(session: AsyncSession, connection: PluginConnection) -> None:
    if connection.access_token_id is None:
        return
    token = await session.get(AccessToken, connection.access_token_id)
    if token is not None and token.revoked_at is None:
        token.revoked_at = _now()
