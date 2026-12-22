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
import copy
import hashlib
import logging
import re
import secrets as secrets_module
import uuid
from collections.abc import Awaitable, Callable, Sequence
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
from app.models.account import Account
from app.models.bank_connection import LAST_SYNC_FAILURE_KEY, BankConnection
from app.models.plugin_connection import PluginConnection, PluginConnectionRoutine
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import logos, runner, vault
from app.plugins.contract import PayloadError, parse_payload
from app.plugins.manifest import FormField, Integration, Manifest, localized, parse_manifest
from app.plugins.provider import (
    CLOSED_ACCOUNT_REPLAY_SEQ_KEY,
    CLOSED_ACCOUNT_REPLAY_STATES_KEY,
    PENDING_REPLAY_STATE_KEY,
    PluginPayloadProvider,
    complete_pending_replay_accounts,
    defer_pending_replay_accounts,
    provider_name,
    queue_pending_replay_state,
)
from app.services import access_token_service, notification_service, oauth_state, quota_service

logger = logging.getLogger(__name__)

#: Keys of `secrets` that belong to Securo, not to the plugin.
_API_TOKEN = "__securo_api_token"
_OAUTH_STATE_HASH = "__securo_oauth_state_hash"
# Snapshot of the prior config + plugin secrets saved when an OAuth connection's
# form fields are edited (e.g. Production -> Sandbox) before a fresh sign-in
# retires the previous remote Item with its matching credentials.
_PRIOR_DISCONNECT_SNAPSHOT = "__securo_prior_disconnect"
_MAX_AUTHORIZE_URL_LENGTH = 4096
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
    return record, parse_manifest(record.manifest)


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
    connection, link, _ = await create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=can_write,
        plugin_id=plugin_id,
        integration_key=integration_key,
        name=name,
        values=values,
        lang=lang,
    )
    return connection, link


@dataclass(frozen=True)
class OAuthStartResult:
    """Sign-in link, single-use state, and optional pre-bound callback matcher."""

    url: str
    state: str
    callback_match: dict[str, str] | None = None


def _parse_callback_match(raw: Any) -> dict[str, str] | None:
    """Validate optional ``callback_match`` returned by ``oauth_url`` before redirect."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw.keys()) != {"param", "value"}:
        raise PluginConnectionError("the plugin returned an invalid sign-in callback matcher")
    param = raw.get("param")
    value = raw.get("value")
    if (
        not isinstance(param, str)
        or not isinstance(value, str)
        or not param
        or not value
        or param != param.strip()
        or value != value.strip()
        or param in (
            "state",
            "code",
            "error",
            "error_description",
            "__proto__",
            "constructor",
            "prototype",
        )
        or len(param) > 128
        or len(value) > 4096
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in param)
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise PluginConnectionError("the plugin returned an invalid sign-in callback matcher")
    return {"param": param, "value": value}


async def create_with_oauth_flow(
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
) -> tuple[PluginConnection, OAuthStartResult | None]:
    """A new connection and its sign-in handshake result when the integration uses OAuth."""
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
    connection_id = connection.id
    flow: OAuthStartResult | None = None
    if integration.auth == "oauth":
        try:
            flow = await start_oauth_flow(session, connection, user_id=user_id, record=record)
        except Exception:
            # Without a sign-in link the connection can't be finished: don't leave it (or its token) behind.
            await session.rollback()
            stale = await session.get(PluginConnection, connection_id)
            if stale is not None:
                await delete(session, stale, notify_plugin=False)
            raise
    return connection, flow


async def create_with_oauth(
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
) -> tuple[PluginConnection, str | None, str | None]:
    """A new connection, its sign-in link, and its single-use OAuth state when the integration uses OAuth."""
    connection, flow = await create_with_oauth_flow(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=can_write,
        plugin_id=plugin_id,
        integration_key=integration_key,
        name=name,
        values=values,
        lang=lang,
    )
    return connection, (flow.url if flow else None), (flow.state if flow else None)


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
    again to change something else. What the plugin stored itself (a refresh
    token, say) is kept too. Returns the connection and whether any value
    changed: only then does it have to prove itself again; a rename alone
    leaves it as it was.

    Not while it syncs: the sync would save back the secrets it started with.
    """
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise ConnectionBusy("this connection is syncing right now; try again in a moment")
    try:
        await session.refresh(connection)
        return await _update_values(session, connection, name=name, values=values)
    finally:
        await _release(lock)


async def _update_values(
    session: AsyncSession, connection: PluginConnection, *, name: str | None, values: dict[str, Any]
) -> tuple[PluginConnection, bool]:
    _, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
    integration = _integration(manifest, connection.integration)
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
    kept = {**{k: v for k, v in config.items() if k in fields}, **{k: v for k, v in secrets.items() if k in fields}}
    changed = any(kept.get(k) != v for k, v in given.items())
    new_config, new_secrets = _split(integration, {**kept, **given})
    preserved_secrets = {k: v for k, v in secrets.items() if k not in fields}
    prior_plugin_secrets = {k: v for k, v in secrets.items() if not k.startswith("__securo_")}
    has_plugin_owned_tokens = any(k not in fields for k in prior_plugin_secrets)
    if (
        changed
        and integration.auth == "oauth"
        and has_plugin_owned_tokens
        and _PRIOR_DISCONNECT_SNAPSHOT not in preserved_secrets
    ):
        preserved_secrets[_PRIOR_DISCONNECT_SNAPSHOT] = {
            "config": copy.deepcopy(config),
            "secrets": copy.deepcopy(prior_plugin_secrets),
        }
    connection.config = new_config
    # The form's secrets replace theirs; everything else the plugin or Securo stored stays.
    connection.secrets = vault.seal({**preserved_secrets, **new_secrets})
    if name is not None and name.strip():
        connection.name = name.strip()[:100]
    if changed:
        # New values have to prove themselves: it waits for the run that
        # checks them. A rename alone changes nothing about its state.
        if integration.auth != "oauth":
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
    return connection, changed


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
        elif not isinstance(value, str) or len(value) > 20000:
            raise PluginConnectionError(f"{key} must be text")
        (secrets if field.secret else config)[key] = value
    return config, secrets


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
    reinstall: bool = True,
) -> tuple[Any, dict[str, Any]]:
    """Call the connection's plugin; returns the result and the opened secrets.

    A plugin's error message never carries one of its secrets back out: any
    secret value in it is masked before it is stored or shown.
    """
    if record is None:
        record, _ = await _installed(session, connection.workspace_id, connection.plugin_id)
    try:
        secrets = vault.unseal(connection.secrets)
    except vault.SealBroken as exc:
        raise PluginConnectionError("its secrets can't be read anymore; set it up again") from exc
    plugin_secrets = {k: v for k, v in secrets.items() if not k.startswith("__securo_")}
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
            )

    try:
        try:
            result = await run()
        except runner.RunnerRefused as exc:
            # The runner lost this commit (a new volume, a race with a removal):
            # put it back from the catalog when the catalog still pins it, once.
            if not reinstall or exc.status != 404 or not await _reinstall(record):
                raise
            result = await run()
    except runner.PluginCallFailed as exc:
        raise runner.PluginCallFailed(exc.kind, mask(exc.message, secrets)) from None
    return result, secrets


def mask(message: str, secrets: dict[str, Any]) -> str:
    """`message` without any of the secret values, however nested (or NUL bytes, which Postgres refuses)."""
    values: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)
        elif value is not None and not isinstance(value, bool):
            values.append(str(value))

    collect(secrets)
    for value in sorted(values, key=len, reverse=True):
        if len(value) >= 4:
            message = message.replace(value, "***")
    return message.replace("\x00", "")


async def _reinstall(record: WorkspacePlugin) -> bool:
    from app.plugins import index, service

    if not record.manifest:
        return False
    try:
        async with index.http_client() as http:
            releases = (await index.fetch_releases(http)).get(record.plugin_id, [])
        entry = next((e for e in releases if e.commit == record.commit), None)
        if entry is None:
            return False  # the catalog no longer lists that release: the owner has to update
        await service.install_on_runner(entry, parse_manifest(record.manifest))
        logger.info("Reinstalled %s at %s on the plugin runner", record.plugin_id, record.commit)
        return True
    except (index.PluginIndexError, runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        logger.warning("Couldn't reinstall %s on the plugin runner: %s", record.plugin_id, exc)
        return False


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


async def _discard_oauth_state(state: str) -> None:
    try:
        await oauth_state.consume_state(state)
    except Exception:  # noqa: BLE001 - best-effort cleanup must not mask the primary error
        logger.debug("Couldn't discard OAuth state", exc_info=True)


def _validate_authorize_url(url: Any) -> str:
    """Require an unambiguous, browser-safe https:// sign-in URL."""
    if not isinstance(url, str) or not url or len(url) > _MAX_AUTHORIZE_URL_LENGTH:
        raise PluginConnectionError("the plugin didn't return an https sign-in link")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise PluginConnectionError("the plugin didn't return an https sign-in link")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise PluginConnectionError("the plugin didn't return an https sign-in link") from None
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not hostname
        or "\\" in parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise PluginConnectionError("the plugin didn't return an https sign-in link")
    return url


async def _new_oauth_state(connection: PluginConnection, user_id: uuid.UUID) -> str:
    return await oauth_state.store_state(
        {
            "kind": "plugin",
            "connection_id": str(connection.id),
            "user_id": str(user_id),
            "workspace_id": str(connection.workspace_id),
        }
    )


async def authorize_url(
    session: AsyncSession,
    connection: PluginConnection,
    *,
    user_id: uuid.UUID,
    record: WorkspacePlugin | None = None,
    state: str | None = None,
    out_callback_match: list[dict[str, str]] | None = None,
) -> str:
    """The service's sign-in link for this connection, built by the plugin.

    A plugin may return ``secrets`` and/or ``state`` alongside ``url`` (ADR 0080).
    Store ephemeral handshake values that must survive a concurrent sync (for
    example a PKCE verifier or a Hosted Link token) in ``secrets``, which
    ``_keep`` merges key-by-key, whereas ``state`` replaces the connection's
    cursor dict as a whole. Holds ``plugin-sync:{connection.id}`` and refreshes
    the connection first so saving handshake values cannot overwrite a token
    rotated by a concurrent sync. Also binds the active state token digest to
    the connection so an earlier sign-in callback cannot exchange against newer
    handshake state.
    """
    if record is None:
        record, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
    elif record.manifest:
        manifest = parse_manifest(record.manifest)
    else:
        raise PluginConnectionError(f"{connection.plugin_id} isn't installed in this workspace")
    if _integration(manifest, connection.integration).auth != "oauth":
        raise PluginConnectionError("this connection doesn't use sign-in")

    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise ConnectionBusy("this connection is syncing right now; try again in a moment")
    owned_token: str | None = None
    try:
        refreshed = await session.get(PluginConnection, connection.id, populate_existing=True)
        if refreshed is None or refreshed.workspace_id != connection.workspace_id:
            raise ConnectionNotFound
        connection = refreshed
        if state is None:
            owned_token = await _new_oauth_state(connection, user_id)
            token = owned_token
        else:
            token = state
        result, secrets = await _call(
            session,
            connection,
            "oauth_url",
            {
                "redirect_uri": redirect_uri(),
                "state": token,
                "connection_state": dict(connection.state or {}),
            },
            record,
        )
        url = _validate_authorize_url(result.get("url") if isinstance(result, dict) else result)
        callback_match = (
            _parse_callback_match(result.get("callback_match"))
            if isinstance(result, dict)
            else None
        )
        bound_secrets = {**secrets, _OAUTH_STATE_HASH: _state_hash(token)}
        connection.secrets = vault.seal(bound_secrets)
        if isinstance(result, dict) and (
            isinstance(result.get("secrets"), dict) or isinstance(result.get("state"), dict)
        ):
            _keep(connection, result, bound_secrets, retire_prior_snapshot=False)
        await session.commit()
        owned_token = None
        if callback_match is not None and out_callback_match is not None:
            out_callback_match.append(callback_match)
        return url
    finally:
        if owned_token is not None:
            await _discard_oauth_state(owned_token)
        await _release(lock)


async def start_oauth_flow(
    session: AsyncSession,
    connection: PluginConnection,
    *,
    user_id: uuid.UUID,
    record: WorkspacePlugin | None = None,
) -> OAuthStartResult:
    """Start a sign-in flow and return URL, state, and optional pre-bound callback match."""
    token = await _new_oauth_state(connection, user_id)
    captured_match: list[dict[str, str]] = []
    try:
        url = await authorize_url(
            session,
            connection,
            user_id=user_id,
            record=record,
            state=token,
            out_callback_match=captured_match,
        )
    except Exception:
        await _discard_oauth_state(token)
        raise
    return OAuthStartResult(
        url=url,
        state=token,
        callback_match=captured_match[0] if captured_match else None,
    )


async def start_oauth(
    session: AsyncSession,
    connection: PluginConnection,
    *,
    user_id: uuid.UUID,
    record: WorkspacePlugin | None = None,
) -> tuple[str, str]:
    """Start a sign-in flow and return ``(authorize_url, state)``."""
    flow = await start_oauth_flow(session, connection, user_id=user_id, record=record)
    return flow.url, flow.state


def _oauth_state_connection_id(
    payload: dict[str, Any] | None, *, user_id: uuid.UUID, workspace_id: uuid.UUID
) -> uuid.UUID | None:
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != "plugin"
        or payload.get("user_id") != str(user_id)
        or payload.get("workspace_id") != str(workspace_id)
    ):
        return None
    raw_connection_id = payload.get("connection_id")
    if not isinstance(raw_connection_id, str):
        return None
    try:
        return uuid.UUID(raw_connection_id)
    except ValueError:
        return None


async def finish_oauth(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    code: str | None = None,
    state: str,
    params: dict[str, str] | None = None,
) -> PluginConnection:
    payload = await oauth_state.peek_state(state)
    connection_id = _oauth_state_connection_id(payload, user_id=user_id, workspace_id=workspace_id)
    if connection_id is None:
        raise PluginConnectionError("this sign-in link expired or wasn't started here; try again")
    connection = await get_connection(session, workspace_id, connection_id)
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise ConnectionBusy("this connection is syncing right now; try again in a moment")
    try:
        refreshed = await session.get(PluginConnection, connection.id, populate_existing=True)
        if refreshed is None or refreshed.workspace_id != workspace_id:
            raise ConnectionNotFound
        connection = refreshed
        try:
            current_secrets = vault.unseal(connection.secrets)
        except vault.SealBroken as exc:
            raise PluginConnectionError("its secrets can't be read anymore; set it up again") from exc
        active_hash = current_secrets.get(_OAUTH_STATE_HASH)
        if active_hash is not None and (
            not isinstance(active_hash, str)
            or not secrets_module.compare_digest(active_hash, _state_hash(state))
        ):
            await _discard_oauth_state(state)
            raise PluginConnectionError("this sign-in link expired or wasn't started here; try again")
        consumed = await oauth_state.consume_state(state)
        if _oauth_state_connection_id(consumed, user_id=user_id, workspace_id=workspace_id) != connection.id:
            raise PluginConnectionError("this sign-in link expired or wasn't started here; try again")
        record, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
        cursor_keys = _integration(manifest, connection.integration).cursor_keys
        previous_secrets = dict(current_secrets)
        previous_state = copy.deepcopy(dict(connection.state or {}))
        timezone_name = await _timezone_name(session, connection.workspace_id)
        languages = await _languages(session, connection.workspace_id)
        result, secrets = await _call(
            session,
            connection,
            "oauth_exchange",
            {
                "code": code or "",
                "redirect_uri": redirect_uri(),
                "params": dict(params or {}),
                "connection_state": dict(connection.state or {}),
            },
        )
        has_new_plugin_secret = (
            isinstance(result, dict)
            and isinstance(result.get("secrets"), dict)
            and any(
                v is not None and not str(k).startswith("__securo_")
                for k, v in result["secrets"].items()
            )
        )
        if _OAUTH_STATE_HASH in secrets or (has_new_plugin_secret and _PRIOR_DISCONNECT_SNAPSHOT in secrets):
            secrets = dict(secrets)
            if _OAUTH_STATE_HASH in secrets:
                secrets[_OAUTH_STATE_HASH] = ""
            if has_new_plugin_secret:
                secrets.pop(_PRIOR_DISCONNECT_SNAPSHOT, None)
            connection.secrets = vault.seal(secrets)
        signed_in = _keep(connection, result, secrets)
        retire_previous = isinstance(result, dict) and result.get("retire_previous") is True
        sealed = connection.secrets
        unsaved = (
            _build_disconnect_target(
                connection,
                commit=record.commit,
                raw_secrets=vault.unseal(sealed),
                timezone_name=timezone_name,
                languages=languages,
            )
            if signed_in and (retire_previous or _is_first_sign_in(previous_secrets, result))
            else None
        )
        try:
            connection.status = "pending"
            connection.failures = 0
            connection.last_error = None
            if signed_in:
                await _forget_bank_failure(session, connection)
            # Signing in again to the same account keeps its cursor, and with it
            # the checkpoints of closed accounts: the only way back to the rows
            # skipped while an account was closed.
            if signed_in and (
                retire_previous
                or _cursor_moved(previous_state, dict(connection.state or {}), cursor_keys)
            ):
                await _clear_bank_replay_state(session, connection)
            replaced_target = (
                _build_disconnect_target(
                    connection,
                    commit=record.commit,
                    raw_secrets=previous_secrets,
                    timezone_name=timezone_name,
                    languages=languages,
                    state=previous_state,
                    prefer_prior_snapshot=True,
                )
                if retire_previous
                else None
            )
            await _mirror_status(session, connection)
            await _commit_and_notify(session, replaced_target, hold_required=False)
        # BaseException: a cancelled callback (CancelledError) leaves the new
        # access just as unsaved as a failed commit does.
        except BaseException:
            if unsaved is not None:
                await _end_unsaved_sign_in(session, unsaved, sealed)
            raise
        return connection
    finally:
        await _release(lock)


def _is_first_sign_in(previous: dict[str, Any], result: Any) -> bool:
    """Whether none of the credentials a sign-in handed back was stored before it."""
    new = result.get("secrets") if isinstance(result, dict) else None
    return isinstance(new, dict) and not any(
        value is not None and previous.get(key) is not None for key, value in new.items()
    )


async def _end_unsaved_sign_in(session: AsyncSession, target: DisconnectTarget, sealed: str | None) -> None:
    """Best-effort end of a new access whose credentials couldn't be saved.

    Nobody could end it later, and the service may charge for it. A commit can
    fail after it was applied, so the stored row is read first; while it can't
    be read, the access is left alone, as it may be the connection's own.
    """
    try:
        await session.rollback()
        stored = await session.scalar(
            select(PluginConnection.secrets).where(PluginConnection.id == target.connection_id)
        )
    except Exception:  # noqa: BLE001 - the failure that brought us here is the one to report
        logger.warning(
            "Couldn't check whether a sign-in to %s was saved for connection %s; its access may remain at the service",
            target.plugin_id,
            target.connection_id,
            exc_info=True,
        )
        return
    if stored != sealed:
        await notify_disconnect_targets([target])


async def _locked_bank(session: AsyncSession, bank_id: uuid.UUID) -> BankConnection | None:
    """The bank connection read under its lock, as its settings are written back whole."""
    await session.flush()
    return await session.get(BankConnection, bank_id, populate_existing=True, with_for_update=True)


async def _forget_bank_failure(session: AsyncSession, connection: PluginConnection) -> None:
    """New credentials end the reason the old ones left on the bank card (issue #1405)."""
    if connection.bank_connection_id is None:
        return
    bank = await _locked_bank(session, connection.bank_connection_id)
    settings = (bank.settings if bank is not None else None) or {}
    if bank is not None and LAST_SYNC_FAILURE_KEY in settings:
        bank.settings = {k: v for k, v in settings.items() if k != LAST_SYNC_FAILURE_KEY}


async def _clear_bank_replay_state(session: AsyncSession, connection: PluginConnection) -> None:
    """Drop stale closed-account incremental replay cursors after credentials/state reset."""
    if connection.bank_connection_id is None:
        return
    bank = await _locked_bank(session, connection.bank_connection_id)
    settings = (bank.settings if bank is not None else None) or {}
    replay_keys = (
        CLOSED_ACCOUNT_REPLAY_STATES_KEY,
        CLOSED_ACCOUNT_REPLAY_SEQ_KEY,
        PENDING_REPLAY_STATE_KEY,
    )
    if bank is not None and any(k in settings for k in replay_keys):
        bank.settings = {k: v for k, v in settings.items() if k not in replay_keys}


def _credentials_rotated(result: Any) -> bool:
    """Whether a plugin reply explicitly declared that disconnect credentials changed."""
    return isinstance(result, dict) and (
        result.get("credentials_rotated") is True
        or result.get("retire_previous") is True
    )


def _secret_update_reply(reply: dict[str, Any]) -> dict[str, Any]:
    """Carry only secret updates and explicit rotation signals into `_keep`."""
    update: dict[str, Any] = {"secrets": reply.get("secrets")}
    if reply.get("credentials_rotated") is True:
        update["credentials_rotated"] = True
    if reply.get("retire_previous") is True:
        update["retire_previous"] = True
    return update


def _keep(
    connection: PluginConnection,
    result: Any,
    secrets: dict[str, Any],
    *,
    retire_prior_snapshot: bool = True,
) -> bool:
    """Store what a call handed back: new secrets (merged) and a replacement cursor dict.

    A key set to ``None`` in ``secrets`` is removed from the sealed store,
    letting a plugin clean up ephemeral handshake values (e.g. a link token).
    Because ``state`` replaces ``connection.state`` as a whole, plugins should
    keep ephemeral sign-in handshake values in ``secrets`` rather than ``state``.
    When ``retire_prior_snapshot`` is True, at least one non-null plugin secret
    is written, and the plugin explicitly declares ``credentials_rotated: true``
    (or ``retire_previous: true``), any saved ``_PRIOR_DISCONNECT_SNAPSHOT`` is
    retired so disconnect never uses superseded pre-rotation credentials even if
    later payload processing fails. Auxiliary secret writes without that signal
    leave the prior disconnect snapshot intact.
    Returns True when the call handed back at least one non-null secret of its
    own to store.
    """
    if not isinstance(result, dict):
        return False
    stored = False
    new_secrets = result.get("secrets")
    if isinstance(new_secrets, dict):
        own = {k: v for k, v in new_secrets.items() if not str(k).startswith("__securo_")}
        if own:
            merged = dict(secrets)
            for key, value in own.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
                    stored = True
            if stored and retire_prior_snapshot and _credentials_rotated(result):
                merged.pop(_PRIOR_DISCONNECT_SNAPSHOT, None)
            connection.secrets = vault.seal(merged)
    new_state = result.get("state")
    if isinstance(new_state, dict):
        connection.state = new_state
    return stored


def _replay_cursor_keys(
    live_state: dict[str, Any],
    checkpoint_state: dict[str, Any],
    declared_cursor_keys: Sequence[str] | None,
) -> list[str] | None:
    """State keys representing transaction cursors for closed-account replay.

    Uses the integration's explicit `cursor_keys` when declared, otherwise any
    `cursor` / `*_cursor` keys present in either state dict. Returns `None`
    when no cursor keys can be identified (falling back to full state).
    """
    if declared_cursor_keys:
        return list(dict.fromkeys(declared_cursor_keys))
    inferred = sorted(
        k
        for k in (set(live_state) | set(checkpoint_state))
        if isinstance(k, str) and (k == "cursor" or k.endswith("_cursor"))
    )
    return inferred or None


def _cursor_moved(
    previous_state: dict[str, Any],
    new_state: dict[str, Any],
    declared_cursor_keys: Sequence[str] | None,
) -> bool:
    """Whether a sign-in left the connection on another transaction cursor."""
    keys = _replay_cursor_keys(previous_state, new_state, declared_cursor_keys)
    if keys is None:
        return previous_state != new_state
    return any(previous_state.get(key) != new_state.get(key) for key in keys)


def _merge_replay_state(
    live_state: dict[str, Any],
    checkpoint_state: dict[str, Any],
    declared_cursor_keys: Sequence[str] | None,
) -> dict[str, Any]:
    """Rewind only cursor keys from `checkpoint_state` while keeping all other
    live plugin state (e.g. `credit_card_balances`, `institution_name`)."""
    keys = _replay_cursor_keys(live_state, checkpoint_state, declared_cursor_keys)
    if keys is None:
        return copy.deepcopy(checkpoint_state)
    merged = copy.deepcopy(live_state)
    for key in keys:
        if key in checkpoint_state:
            merged[key] = copy.deepcopy(checkpoint_state[key])
        else:
            merged.pop(key, None)
    return merged


def _extract_replay_checkpoint(
    state: dict[str, Any],
    declared_cursor_keys: Sequence[str] | None,
) -> dict[str, Any]:
    """Snapshot only the cursor keys from `state` when known, so closed-account
    checkpoints never freeze older balance caches."""
    keys = _replay_cursor_keys(state, state, declared_cursor_keys)
    if keys is None:
        return copy.deepcopy(state)
    return {key: copy.deepcopy(state[key]) for key in keys if key in state}


def _queue_pending_replay_entry(
    settings: dict[str, Any],
    *,
    seq: int,
    checkpoint_state: dict[str, Any],
    account_external_ids: Sequence[str],
) -> None:
    """Merge a pending replay checkpoint into `settings[PENDING_REPLAY_STATE_KEY]`,
    always retaining the earliest `(seq, state)` and the union of accounts."""
    queue_pending_replay_state(
        settings,
        seq=seq,
        checkpoint_state=checkpoint_state,
        account_external_ids=account_external_ids,
    )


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
    runs; the connection is left as it is.
    """
    await quota_service.check_sync(session, connection.workspace_id)
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise ConnectionBusy("The connection is busy; try again in a moment")
    try:
        # Read again under the lock: another sync may have moved the cursor or the secrets.
        await session.refresh(connection)
        live_state = copy.deepcopy(dict(connection.state or {}))
        pre_sync_state = copy.deepcopy(live_state)
        consumed_pending_replay: dict[str, Any] | None = None
        pending_checkpoint_state: dict[str, Any] | None = None
        if connection.bank_connection_id is not None:
            bank_for_state = await session.get(BankConnection, connection.bank_connection_id)
            if bank_for_state is not None:
                await session.refresh(bank_for_state)
            pending_entry = (
                (bank_for_state.settings or {}).get(PENDING_REPLAY_STATE_KEY)
                if bank_for_state is not None and isinstance(bank_for_state.settings, dict)
                else None
            )
            if isinstance(pending_entry, dict) and isinstance(pending_entry.get("state"), dict):
                pending_checkpoint_state = copy.deepcopy(dict(pending_entry["state"]))
                consumed_pending_replay = copy.deepcopy(pending_entry)
        params: dict[str, Any] = {
            "state": copy.deepcopy(pre_sync_state),
            "last_sync_at": connection.last_sync_at.isoformat() if connection.last_sync_at else None,
        }
        provides: list[str] | None = None
        requested_since: date | None = None
        cursor_keys: Sequence[str] | None = None
        try:
            # One read of the installed version for the whole sync: an update
            # committed while the plugin runs must not change how its reply is read.
            record, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
            commit = record.commit
            integration = _integration(manifest, connection.integration)
            cursor_keys = integration.cursor_keys
            if pending_checkpoint_state is not None:
                pre_sync_state = _merge_replay_state(
                    live_state, pending_checkpoint_state, cursor_keys
                )
                params["state"] = copy.deepcopy(pre_sync_state)
            provides = _provides(connection, manifest)
            if provides is not None:
                since_str = await _since(session, connection)
                params["since"] = since_str
                requested_since = date.fromisoformat(since_str) if since_str else None
            result, secrets = await _call(session, connection, "sync", params, record)
        except runner.PluginCallFailed as exc:
            if provides is not None and exc.kind == "RateLimited":
                _rate_limited(connection, f"{exc.kind}: {exc.message}")
            else:
                _failed(connection, f"{exc.kind}: {exc.message}", needs_auth=exc.kind in ("NeedsAuth", "AuthError"))
        except (runner.RunnerUnavailable, runner.RunnerRefused, PluginConnectionError) as exc:
            _failed(connection, str(exc), needs_auth=False)
        else:
            if provides is None:
                await _recheck_quota(session, connection, result, secrets)
                _keep(connection, result, secrets)
                _succeeded(connection)
            else:
                await _write_payload(
                    session,
                    connection,
                    provides,
                    result,
                    secrets,
                    commit,
                    manifest,
                    requested_since=requested_since,
                    pre_sync_state=pre_sync_state,
                    consumed_pending_replay=consumed_pending_replay,
                    cursor_keys=cursor_keys,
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
    commit: str,
    manifest: Manifest,
    *,
    requested_since: date | None = None,
    pre_sync_state: dict[str, Any] | None = None,
    consumed_pending_replay: dict[str, Any] | None = None,
    cursor_keys: Sequence[str] | None = None,
) -> None:
    """Write what `sync` returned through the bank sync pipeline, then keep the plugin's cursor.

    New secrets are kept whatever happens next, so a rotated token is never
    lost. The cursor is kept only once the records are written: a payload that
    is invalid, or fails to write, is fetched again on the next sync.
    """
    from app.services import connection_service

    reply = result if isinstance(result, dict) else {}
    _keep(connection, _secret_update_reply(reply), secrets)
    await session.commit()
    logo_urls = await logos.urls(session, connection.plugin_id, commit)
    try:
        payload = parse_payload(reply.get("data"), provides, logo_urls, {h.host for h in manifest.network})
    except PayloadError as exc:
        _failed(connection, str(exc), needs_auth=False)
        return
    skipped_closed_incremental: set[str] = set()
    processed_transaction_accounts: set[str] = set()
    if payload is not None:
        bank = await session.get(BankConnection, connection.bank_connection_id)
        if bank is None:
            _failed(connection, _BANK_GONE, needs_auth=False)
            return
        connection_id, workspace_id, bank_id, user_id = connection.id, connection.workspace_id, bank.id, bank.user_id
        payload_provider = PluginPayloadProvider(
            bank.provider,
            payload,
            logo_urls,
            scope=bank.external_id,
            complete_feed=_integration(manifest, connection.integration).complete_feed,
            requested_since=requested_since,
        )
        try:
            await connection_service.sync_connection(
                session,
                bank_id,
                workspace_id,
                user_id,
                provider=payload_provider,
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
        skipped_closed_incremental = set(payload_provider.skipped_closed_incremental_accounts)
        processed_transaction_accounts = set(payload_provider.processed_transaction_accounts)
        await session.refresh(connection)
    else:
        # No records, so the pipeline's check never ran: check here before the cursor moves.
        await _recheck_quota(session, connection, reply, secrets)
    if connection.bank_connection_id is not None and (
        consumed_pending_replay is not None or skipped_closed_incremental
    ):
        # Lock BankConnection in the same BankConnection -> Account order used by
        # `account_service.reopen_account` so a concurrent reopen cannot miss a
        # checkpoint being written for skipped closed-account deltas.
        bank = (
            await session.execute(
                select(BankConnection)
                .where(BankConnection.id == connection.bank_connection_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if bank is not None:
            new_settings = dict(bank.settings or {})
            bank_accounts = (
                await session.execute(
                    select(Account.id, Account.external_id, Account.is_closed).where(
                        Account.connection_id == bank.id
                    )
                )
            ).all()
            acc_info_by_key: dict[str, tuple[str, str | None, bool]] = {}
            for acc_id, ext_id, is_closed in bank_accounts:
                acc_key = str(acc_id)
                info = (acc_key, ext_id, bool(is_closed))
                acc_info_by_key[acc_key] = info
                if ext_id:
                    acc_info_by_key.setdefault(ext_id, info)
            if (
                consumed_pending_replay is not None
                and payload is not None
                and new_settings.get(PENDING_REPLAY_STATE_KEY) == consumed_pending_replay
            ):
                completed_keys = set(processed_transaction_accounts)
                for proc_key in list(processed_transaction_accounts):
                    matched_info = acc_info_by_key.get(proc_key)
                    if matched_info is not None:
                        completed_keys.add(matched_info[0])
                        if matched_info[1]:
                            completed_keys.add(matched_info[1])
                complete_pending_replay_accounts(new_settings, completed_keys)
                remaining_pending = new_settings.get(PENDING_REPLAY_STATE_KEY)
                if isinstance(remaining_pending, dict) and isinstance(
                    remaining_pending.get("accounts"), list
                ):
                    for rem_key in list(remaining_pending["accounts"]):
                        if not isinstance(rem_key, str) or not rem_key:
                            continue
                        matched_info = acc_info_by_key.get(rem_key)
                        if matched_info is not None and matched_info[2]:
                            defer_pending_replay_accounts(
                                new_settings,
                                [rem_key],
                                canonical_key=matched_info[0],
                            )
            if skipped_closed_incremental:
                still_closed: dict[str, str | None] = {}
                reopened_during_sync: set[str] = set()
                for skipped_key in skipped_closed_incremental:
                    matched_info = acc_info_by_key.get(skipped_key)
                    if matched_info is None:
                        continue
                    acc_key, ext_id, is_closed = matched_info
                    if is_closed:
                        still_closed[acc_key] = ext_id
                    else:
                        reopened_during_sync.add(acc_key)
                replay_states = dict(new_settings.get(CLOSED_ACCOUNT_REPLAY_STATES_KEY) or {})
                seq = int(new_settings.get(CLOSED_ACCOUNT_REPLAY_SEQ_KEY) or 0) + 1
                added_any = False
                saved_snapshot = _extract_replay_checkpoint(
                    dict(pre_sync_state or {}), cursor_keys
                )
                for acc_key, ext_id in sorted(still_closed.items()):
                    # Migrate any legacy external_id-keyed checkpoint to the
                    # durable local account ID without overwriting its earlier seq.
                    if ext_id and ext_id != acc_key and ext_id in replay_states:
                        legacy_entry = replay_states.pop(ext_id)
                        existing_entry = replay_states.get(acc_key)
                        if (
                            isinstance(legacy_entry, dict)
                            and isinstance(legacy_entry.get("state"), dict)
                            and (
                                not isinstance(existing_entry, dict)
                                or not isinstance(existing_entry.get("state"), dict)
                                or int(legacy_entry.get("seq", 0))
                                < int(existing_entry.get("seq", 0))
                            )
                        ):
                            replay_states[acc_key] = legacy_entry
                    if acc_key not in replay_states:
                        replay_states[acc_key] = {
                            "seq": seq,
                            "state": copy.deepcopy(saved_snapshot),
                        }
                        added_any = True
                if replay_states:
                    new_settings[CLOSED_ACCOUNT_REPLAY_STATES_KEY] = replay_states
                if reopened_during_sync:
                    _queue_pending_replay_entry(
                        new_settings,
                        seq=seq,
                        checkpoint_state=saved_snapshot,
                        account_external_ids=sorted(reopened_during_sync),
                    )
                    added_any = True
                if added_any:
                    new_settings[CLOSED_ACCOUNT_REPLAY_SEQ_KEY] = seq
            bank.settings = new_settings
    _keep(connection, {"state": reply.get("state")}, secrets)
    _succeeded(connection)


async def _recheck_quota(session: AsyncSession, connection: PluginConnection, result: Any, secrets: dict[str, Any]) -> None:
    """Raise `SyncPausedError` when the operator's date came while the plugin ran (ADR 0055).

    The plugin's new secrets are kept, so a rotated token is never lost; the
    cursor and the status are not, as if the check at the start had refused.
    """
    try:
        await quota_service.check_sync(session, connection.workspace_id)
    except quota_service.SyncPausedError:
        reply = result if isinstance(result, dict) else {}
        _keep(connection, _secret_update_reply(reply), secrets)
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


async def release_lock(key: str) -> None:
    """Release a per-connection lock previously handed off via `acquired_locks`."""
    await _release(key)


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


async def _follow_routines(session: AsyncSession, connection: PluginConnection, integration: Integration) -> None:
    """One row per routine the integration declares now: new ones added, gone ones removed (not committed).

    A routine that stays keeps its state and history; its schedule follows the manifest.
    """
    existing = {r.routine: r for r in await list_routines(session, [connection.id])}
    declared = {r.key: r for r in integration.routines}
    for key, row in existing.items():
        if key not in declared:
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
    returns `{"state": ..., "secrets": ...}` as `sync` does (both optional).
    Signing in again (NeedsAuth) stops the whole connection; any other failure
    is the routine's own and backs it off.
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
        try:
            record, manifest = await _installed(session, connection.workspace_id, connection.plugin_id)
            integration = _integration(manifest, connection.integration)
            result, secrets = await _call(
                session, connection, "routine", params, record, timeout=routine.timeout_seconds
            )
        except runner.PluginCallFailed as exc:
            message = f"{exc.kind}: {exc.message}"
            _routine_failed(routine, message)
            if exc.kind in ("NeedsAuth", "AuthError"):
                connection.status = "needs_auth"
                connection.last_error = message.replace("\x00", "")[:500]
                await _mirror_status(session, connection)
        except (runner.RunnerUnavailable, runner.RunnerRefused, PluginConnectionError) as exc:
            _routine_failed(routine, str(exc))
        else:
            if isinstance(result, dict):
                new_secrets = result.get("secrets")
                if isinstance(new_secrets, dict):
                    own = {k: v for k, v in new_secrets.items() if not str(k).startswith("__securo_")}
                    if own:
                        merged = dict(secrets)
                        stored = False
                        for key, value in own.items():
                            if value is None:
                                merged.pop(key, None)
                            else:
                                merged[key] = value
                                stored = True
                        if stored and _credentials_rotated(result):
                            merged.pop(_PRIOR_DISCONNECT_SNAPSHOT, None)
                        connection.secrets = vault.seal(merged)
                if isinstance(result.get("state"), dict):
                    routine.state = result["state"]
            routine.last_run_at = _now()
            routine.last_error = None
            routine.failures = 0
            # A connection with no sync of its own is working once a routine ran.
            if connection.status == "pending" and integration.sync_minutes is None:
                connection.status = "active"
        await session.commit()
        return "ran"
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


_DISCONNECT_TIMEOUT = 15


@dataclass(frozen=True)
class DisconnectTarget:
    """Captured plugin connection data used to run `disconnect` after commit."""

    plugin_id: str
    connection_id: uuid.UUID
    commit: str
    config: dict[str, Any]
    secrets: dict[str, Any]
    state: dict[str, Any]
    securo: dict[str, Any]
    fallback_config: dict[str, Any] | None = None
    fallback_secrets: dict[str, Any] | None = None


def _build_disconnect_target(
    connection: PluginConnection,
    *,
    commit: str,
    raw_secrets: dict[str, Any],
    timezone_name: str,
    languages: list[str],
    state: dict[str, Any] | None = None,
    prefer_prior_snapshot: bool = False,
) -> DisconnectTarget | None:
    if not runner.configured() or not commit:
        return None
    current_config = copy.deepcopy(dict(connection.config or {}))
    current_secrets = {
        k: v for k, v in raw_secrets.items() if not str(k).startswith("__securo_")
    }
    prior_snapshot = raw_secrets.get(_PRIOR_DISCONNECT_SNAPSHOT)
    prior_config: dict[str, Any] | None = None
    prior_secrets: dict[str, Any] | None = None
    if (
        isinstance(prior_snapshot, dict)
        and isinstance(prior_snapshot.get("config"), dict)
        and isinstance(prior_snapshot.get("secrets"), dict)
    ):
        cand_secrets = {
            k: v
            for k, v in prior_snapshot["secrets"].items()
            if not str(k).startswith("__securo_")
        }
        if cand_secrets:
            prior_config = copy.deepcopy(prior_snapshot["config"])
            prior_secrets = copy.deepcopy(cand_secrets)

    if prefer_prior_snapshot and prior_config is not None and prior_secrets:
        primary_config, primary_secrets = prior_config, prior_secrets
        fallback_config: dict[str, Any] | None = None
        fallback_secrets: dict[str, Any] | None = None
        if current_secrets and (
            current_config != primary_config or current_secrets != primary_secrets
        ):
            fallback_config = current_config
            fallback_secrets = copy.deepcopy(current_secrets)
    else:
        if not current_secrets:
            if prior_config is None or not prior_secrets:
                return None
            primary_config, primary_secrets = prior_config, prior_secrets
            fallback_config = None
            fallback_secrets = None
        else:
            primary_config = current_config
            primary_secrets = copy.deepcopy(current_secrets)
            if prior_config is not None and prior_secrets and (
                prior_config != primary_config or prior_secrets != primary_secrets
            ):
                fallback_config = prior_config
                fallback_secrets = prior_secrets
            else:
                fallback_config = None
                fallback_secrets = None

    return DisconnectTarget(
        plugin_id=connection.plugin_id,
        connection_id=connection.id,
        commit=commit,
        config=primary_config,
        secrets=primary_secrets,
        state=copy.deepcopy(dict(connection.state or {}) if state is None else dict(state)),
        securo=_securo(connection, raw_secrets, timezone_name, languages),
        fallback_config=fallback_config,
        fallback_secrets=fallback_secrets,
    )


async def _capture_disconnect(
    session: AsyncSession,
    connection: PluginConnection,
    *,
    commit: str | None = None,
) -> DisconnectTarget | None:
    """Capture everything `disconnect` needs before local rows are deleted."""
    if not runner.configured() or not connection.secrets:
        return None
    try:
        raw_secrets = vault.unseal(connection.secrets)
    except vault.SealBroken:
        return None
    resolved_commit = commit
    if not resolved_commit:
        try:
            record, _ = await _installed(session, connection.workspace_id, connection.plugin_id)
        except (ConnectionNotFound, PluginConnectionError):
            return None
        resolved_commit = record.commit
    return _build_disconnect_target(
        connection,
        commit=resolved_commit,
        raw_secrets=raw_secrets,
        timezone_name=await _timezone_name(session, connection.workspace_id),
        languages=await _languages(session, connection.workspace_id),
    )


async def _notify_disconnect_target(target: DisconnectTarget) -> None:
    """Best-effort post-commit remote revocation (e.g. Plaid `/item/remove`, ADR 0080).

    Never hits the plugin catalog (`reinstall=False` semantics) and never raises
    so local removal is never undone. Missing `disconnect` hooks (`LookupError`)
    and connections without an Item (`skipped: true`) stay quiet; unconfirmed
    removals (`removed: false`) and other errors are logged with secrets masked.
    """
    if not runner.configured():
        return
    attempts: list[tuple[dict[str, Any], dict[str, Any]]] = [(target.config, target.secrets)]
    if target.fallback_config is not None and target.fallback_secrets:
        attempts.append((target.fallback_config, target.fallback_secrets))

    for idx, (cfg, sec) in enumerate(attempts):
        has_fallback = idx + 1 < len(attempts)
        try:
            async with runner.RunnerClient() as client:
                result = await client.call(
                    target.plugin_id,
                    "disconnect",
                    {"state": target.state},
                    secrets=sec,
                    config=cfg,
                    securo=target.securo,
                    commit=target.commit,
                    timeout=_DISCONNECT_TIMEOUT,
                )
        except runner.PluginCallFailed as exc:
            if exc.kind == "LookupError":
                return
            if has_fallback:
                continue
            logger.warning(
                "Plugin disconnect hook failed for %s connection %s: %s",
                target.plugin_id,
                target.connection_id,
                mask(exc.message, sec),
            )
            return
        except (runner.RunnerUnavailable, runner.RunnerRefused, PluginConnectionError) as exc:
            logger.warning(
                "Couldn't run plugin disconnect hook for %s connection %s: %s",
                target.plugin_id,
                target.connection_id,
                mask(str(exc), sec),
            )
            return
        if isinstance(result, dict) and result.get("removed") is False and not result.get("skipped"):
            if has_fallback:
                continue
            logger.warning(
                "Plugin disconnect hook did not confirm remote removal for %s connection %s",
                target.plugin_id,
                target.connection_id,
            )
        return


async def notify_disconnect_targets(
    targets: Sequence[DisconnectTarget],
    *,
    on_each: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Run captured post-commit disconnect hooks sequentially and best-effort."""
    for target in targets:
        if on_each is not None:
            await on_each()
        await _notify_disconnect_target(target)


async def _commit_and_notify(
    session: AsyncSession, target: DisconnectTarget | None, *, hold_required: bool
) -> None:
    """Commit, then tell the service about `target` while its code is pinned.

    Once this commits, an uninstall no longer meets the connection and would
    take the code off the runner before the service is told, so the commit is
    held first. When the hold can't be recorded, a removal is refused to be
    tried again, while a finished sign-in goes on without it: its new
    credentials can't be asked for twice.
    """
    if target is None:
        await session.commit()
        return
    from app.plugins import service

    hold: str | None = None
    try:
        hold = await service._acquire_disconnect_hold(target.plugin_id, target.commit, session=session)
    except service.PluginUnavailable as exc:
        if hold_required:
            await session.rollback()
            raise ConnectionBusy(str(exc)) from exc
    try:
        await session.commit()
    except BaseException:
        if hold is not None:
            await service._release_disconnect_hold(target.plugin_id, target.commit, hold)
        raise
    if hold is None:
        await notify_disconnect_targets([target])
    else:
        await service.notify_held_disconnect(session, target, hold)


async def delete(
    session: AsyncSession,
    connection: PluginConnection,
    *,
    keep_records: bool = True,
    notify_plugin: bool = True,
) -> None:
    """Remove a connection; `keep_records=False` also deletes the accounts and transactions it synced."""
    lock = f"plugin-sync:{connection.id}"
    if not await _acquire(lock):
        raise ConnectionBusy("this connection is syncing right now; try again in a moment")
    try:
        refreshed = await session.get(PluginConnection, connection.id, populate_existing=True)
        if refreshed is None:
            return
        connection = refreshed
        target = await _capture_disconnect(session, connection) if notify_plugin else None
        await _drop_bank(session, connection, keep_records=keep_records)
        await _revoke_token(session, connection)
        await _drop_routines(session, connection)
        await notification_service.connection_changed(session, connection, removed=True)
        await session.delete(connection)
        await _commit_and_notify(session, target, hold_required=True)
    finally:
        try:
            await _release(lock)
        except Exception:  # noqa: BLE001 - the lock expires by itself; the removal's own outcome is what counts
            logger.warning("Couldn't release plugin sync lock %s after a removal", lock, exc_info=True)


async def delete_all(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plugin_id: str,
    *,
    commit: str | None = None,
    pending_disconnects: list[DisconnectTarget] | None = None,
    acquired_locks: list[str] | None = None,
) -> int:
    """Every connection of a plugin being removed from a workspace (not committed).

    Takes each connection's `plugin-sync:{id}` lock, refreshes the row under it,
    and captures revocation targets only from the refreshed secrets so an
    in-flight OAuth exchange cannot race the uninstall. Callers that commit the
    deletion pass ``pending_disconnects`` and ``acquired_locks`` (releasing the
    locks after ``session.commit()`` and running ``notify_disconnect_targets``
    after commit).
    """
    rows = await session.scalars(
        select(PluginConnection)
        .where(
            PluginConnection.workspace_id == workspace_id,
            PluginConnection.plugin_id == plugin_id,
        )
        .order_by(PluginConnection.id)
    )
    count = 0
    local_locks: list[str] = []
    try:
        for connection in rows.all():
            lock = f"plugin-sync:{connection.id}"
            if not await _acquire(lock):
                raise ConnectionBusy("this connection is syncing right now; try again in a moment")
            local_locks.append(lock)
            refreshed = await session.get(PluginConnection, connection.id, populate_existing=True)
            if refreshed is None:
                continue
            connection = refreshed
            if pending_disconnects is not None:
                target = await _capture_disconnect(session, connection, commit=commit)
                if target is not None:
                    pending_disconnects.append(target)
            await _drop_bank(session, connection, keep_records=True)
            await _revoke_token(session, connection)
            await _drop_routines(session, connection)
            await notification_service.connection_changed(session, connection, removed=True)
            await session.delete(connection)
            count += 1
        if acquired_locks is not None:
            acquired_locks.extend(local_locks)
            local_locks.clear()
        return count
    finally:
        for lock in local_locks:
            await _release(lock)


async def follow_manifest(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    manifest: Manifest,
    *,
    lang: str,
    previous_commit: str | None = None,
    pending_disconnects: list[DisconnectTarget] | None = None,
    acquired_locks: list[str] | None = None,
) -> None:
    """After an update the owner agreed to, connections act with the new scopes (not committed).

    Each connection's token gets exactly the manifest's scopes. A plugin that
    starts declaring scopes gets a token per connection; one that stops has
    its tokens revoked. A connection whose integration starts providing
    records gets its bank connection; one whose integration stops is removed,
    as is one whose integration is gone. Callers pass ``previous_commit`` and
    ``pending_disconnects`` so retired integrations run their previous commit's
    `disconnect` hook after commit and before the previous commit is released.
    """
    scopes = [s.scope for s in manifest.api_scopes]
    rows = await session.scalars(
        select(PluginConnection)
        .where(
            PluginConnection.workspace_id == workspace_id,
            PluginConnection.plugin_id == manifest.id,
        )
        .order_by(PluginConnection.id)
    )
    integrations = {i.key: i for i in manifest.contributes.integrations}
    local_locks: list[str] = []
    try:
        for connection in rows.all():
            integration = integrations.get(connection.integration)
            if integration is None or (connection.bank_connection_id is not None and not integration.is_provider):
                # The new version dropped this integration, or no longer syncs it
                # as a bank: nothing can run it as it was set up anymore.
                lock = f"plugin-sync:{connection.id}"
                if not await _acquire(lock):
                    raise ConnectionBusy("this connection is syncing right now; try again in a moment")
                local_locks.append(lock)
                refreshed = await session.get(PluginConnection, connection.id, populate_existing=True)
                if refreshed is None:
                    continue
                connection = refreshed
                if pending_disconnects is not None:
                    target = await _capture_disconnect(session, connection, commit=previous_commit)
                    if target is not None:
                        pending_disconnects.append(target)
                await _drop_bank(session, connection, keep_records=True)
                await _revoke_token(session, connection)
                await _drop_routines(session, connection)
                await notification_service.connection_changed(session, connection, removed=True)
                await session.delete(connection)
                continue
            if integration.is_provider and connection.bank_connection_id is None and connection.created_by is not None:
                await _add_bank(session, connection, localized(manifest.name, lang), connection.created_by)
            connection.sync_minutes = integration.sync_minutes
            await _follow_routines(session, connection, integration)
            token = await session.get(AccessToken, connection.access_token_id) if connection.access_token_id else None
            if token is not None and token.revoked_at is None and scopes:
                token.scopes = list(scopes)
                continue
            lock = f"plugin-sync:{connection.id}"
            if not await _acquire(lock):
                raise ConnectionBusy("this connection is syncing right now; try again in a moment")
            local_locks.append(lock)
            refreshed = await session.get(PluginConnection, connection.id, populate_existing=True)
            if refreshed is None:
                continue
            connection = refreshed
            token = await session.get(AccessToken, connection.access_token_id) if connection.access_token_id else None
            if token is not None and token.revoked_at is None and scopes:
                token.scopes = list(scopes)
                continue
            # Revoked before anything else, so a token never outlives the scopes it was for.
            await _revoke_token(session, connection)
            connection.access_token_id = None
            try:
                secrets = vault.unseal(connection.secrets)
            except vault.SealBroken:
                continue  # set up again anyway; nothing to hand a token to
            secrets.pop(_API_TOKEN, None)
            connection.access_token_id = None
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
        if acquired_locks is not None:
            acquired_locks.extend(local_locks)
            local_locks.clear()
    finally:
        for lock in local_locks:
            await _release(lock)


async def _revoke_token(session: AsyncSession, connection: PluginConnection) -> None:
    if connection.access_token_id is None:
        return
    token = await session.get(AccessToken, connection.access_token_id)
    if token is not None and token.revoked_at is None:
        token.revoked_at = _now()
