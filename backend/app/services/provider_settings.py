"""Write-only instance credentials and uncached runtime resolution."""

import hashlib
import uuid
from dataclasses import dataclass

from pydantic import SecretStr
from sqlalchemy import ColumnElement, delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.services.crypto import decrypt, encrypt
from app.core import row_security
from app.core.config import Settings, get_settings
from app.core.database import async_session_maker
from app.models.app_settings import AppSetting
from app.models.bank_connection import DISCONNECTED_STATUS, BankConnection
from app.models.member_provider_credential import MemberProviderCredential
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.models.workspace_provider_credential import WorkspaceProviderCredential
from app.providers.base import ProviderNotConfiguredError
from app.providers.credentials import (
    PROVIDER_FIELDS,
    SECRET_FIELDS,
    SETTING_FIELDS,
    field_present,
    is_configured,
)
from app.providers.enable_banking import enable_banking_redirect_uri


class SecretStorageUnavailable(ValueError):
    """SECRET_KEY is too weak to encrypt saved credentials."""


@dataclass(frozen=True)
class WorkspaceProvider:
    """A provider whose credentials a workspace, or one of its members, can replace.

    `account_field` names the account the provider's connections are created
    under (a Pluggy client, say). A workspace with connections of this
    provider can't move to another account: the provider only knows those
    connections under the account that created them.
    """

    fields: tuple[str, ...]
    account_field: str


#: Providers that take credentials per workspace and per member. To add one, list it here with
#: its fields from PROVIDER_FIELDS, cache anything keyed by credentials per
#: account rather than per process, and give it texts under
#: `providerSettings.workspaces.<provider>` in the frontend locales. The admin
#: screen reads the fields from `workspace_fields` in the provider status.
WORKSPACE_PROVIDERS: dict[str, WorkspaceProvider] = {
    "pluggy": WorkspaceProvider(fields=PROVIDER_FIELDS["pluggy"], account_field="pluggy_client_id"),
}


_WORKSPACE_FIELDS = {field for spec in WORKSPACE_PROVIDERS.values() for field in spec.fields}


class ProviderAccountChangeError(ValueError):
    """The change would strand connections created under another provider account."""


def _lock_key(provider: str) -> int:
    digest = hashlib.blake2b(f"securo:provider-account:{provider}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


async def lock_provider_accounts(session: AsyncSession, provider: str) -> None:
    """Serialize everything that decides or depends on a provider's account.

    Changing the instance account, a workspace's or a member's own values, and
    saving a new connection each read what the others write. A transaction lock per
    provider makes them run one after another, so a check never passes on a
    state another transaction is about to change. It is held until commit.
    """
    if provider not in WORKSPACE_PROVIDERS:
        return
    if session.get_bind().dialect.name != "postgresql":
        return
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _lock_key(provider)})


async def lock_every_provider_account(session: AsyncSession) -> None:
    """For someone leaving, whose own values go whatever the provider.

    Taken before the workspace's or the person's row, the order a new
    connection takes them in.
    """
    for provider in WORKSPACE_PROVIDERS:
        await lock_provider_accounts(session, provider)


async def ensure_account_unchanged(
    session: AsyncSession,
    provider: str,
    workspace_id: uuid.UUID,
    used: Settings,
    *,
    user_id: uuid.UUID | None = None,
    reconnect_id: uuid.UUID | None = None,
) -> str | None:
    """Before a connection is saved: does it still belong to the account it was made under?

    Reads that account again as `used` was read: for the connection
    `reconnect_id` names, or for a new one `user_id` is making. The lock is then
    held until the connection commits, so an admin can't move it to another
    account in between. Returns which account of a member's own it is, for
    `BankConnection.member_account_hash`, or None for the workspace's.
    """
    spec = WORKSPACE_PROVIDERS.get(provider)
    if spec is None:
        return None
    await lock_provider_accounts(session, provider)
    if reconnect_id is None:
        current = await resolve_settings(session, workspace_id, user_id)
        own = user_id and await _member_overrides(session, workspace_id, user_id, provider)
        member_account = account_hash(getattr(current, spec.account_field)) if own else None
    else:
        # Columns, not the loaded object: another reconnect may have committed
        # while this one waited for the lock.
        row = (
            await session.execute(
                select(BankConnection.user_id, BankConnection.member_account_hash).where(
                    BankConnection.id == reconnect_id
                )
            )
        ).one_or_none()
        if row is None:
            raise ValueError("Reconnect target connection not found")
        member_account = row.member_account_hash
        current = await _resolve_account(
            session, provider, workspace_id, row.user_id, member_account
        )
    if getattr(current, spec.account_field) != getattr(used, spec.account_field):
        raise ProviderAccountChangeError(
            "The provider account changed while connecting. Connect the bank again."
        )
    return member_account


def account_hash(account: str) -> str:
    """Tells one provider account from another without keeping its ID readable."""
    return hashlib.sha256(account.strip().encode()).hexdigest()


def can_store_secrets() -> bool:
    # Both published development defaults are shorter than 32 characters.
    return len(get_settings().secret_key.get_secret_value().strip()) >= 32


async def _overrides(session: AsyncSession) -> dict[str, str]:
    rows = await session.execute(
        select(AppSetting.key, AppSetting.value).where(AppSetting.key.in_(SETTING_FIELDS))
    )
    return {key: value for key, value in rows.all()}


def _resolve(overrides: dict[str, str]) -> Settings:
    settings = get_settings().model_copy(deep=True)
    for key, value in overrides.items():
        if key == "simplefin_enabled":
            settings.simplefin_enabled = value == "true"
        else:
            # A broken override must not silently switch to another account.
            value = decrypt(value) or ""
            setattr(
                settings,
                key,
                SecretStr(value) if isinstance(getattr(settings, key), SecretStr) else value,
            )
    if "enable_banking_private_key" in overrides:
        settings.enable_banking_private_key_file = ""
    return settings


async def _workspace_overrides(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, str]:
    rows = await session.execute(
        select(WorkspaceProviderCredential.key, WorkspaceProviderCredential.value).where(
            WorkspaceProviderCredential.workspace_id == workspace_id,
            WorkspaceProviderCredential.key.in_(_WORKSPACE_FIELDS),
        )
    )
    return {key: value for key, value in rows.all()}


async def _member_overrides(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, provider: str
) -> dict[str, str]:
    """A member's own values for one provider: every field of it, or nothing.

    A field missing from a saved set stays blank instead of coming from the
    workspace, so two accounts' values never mix.
    """
    fields = WORKSPACE_PROVIDERS[provider].fields
    rows = await session.execute(
        select(MemberProviderCredential.key, MemberProviderCredential.value).where(
            MemberProviderCredential.workspace_id == workspace_id,
            MemberProviderCredential.user_id == user_id,
            MemberProviderCredential.key.in_(fields),
        )
    )
    saved = {key: value for key, value in rows.all()}
    return {field: saved.get(field, "") for field in fields} if saved else {}


class WorkspaceNotBound(RuntimeError):
    """Row security is on and the session works for another workspace, or none."""


async def resolve_settings(
    session: AsyncSession | None = None,
    workspace_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> Settings:
    """The credentials in force for the instance, a workspace, or a member of one.

    `user_id` is for making a new connection: that member's own values come
    first. An existing connection may live under another account, so its
    credentials come from `resolve_connection_settings`.
    """
    if session is None:
        async with async_session_maker() as owned_session:
            if workspace_id is not None:
                await row_security.bind_workspace(owned_session, workspace_id)
            return await resolve_settings(owned_session, workspace_id, user_id)
    overrides = await _account_overrides(session, workspace_id)
    if workspace_id is not None and user_id is not None:
        for provider in WORKSPACE_PROVIDERS:
            overrides |= await _member_overrides(session, workspace_id, user_id, provider)
    return _resolve(overrides)


async def _account_overrides(
    session: AsyncSession, workspace_id: uuid.UUID | None
) -> dict[str, str]:
    """The instance's saved values, with a workspace's own over them."""
    overrides = await _overrides(session)
    if workspace_id is not None:
        # Under row security a session bound elsewhere reads no workspace rows,
        # which would quietly fall back to the instance account.
        if row_security.enabled() and row_security.bound_to(session) != workspace_id:
            raise WorkspaceNotBound("Session is not bound to the workspace being resolved")
        overrides |= await _workspace_overrides(session, workspace_id)
    return overrides


async def _resolve_account(
    session: AsyncSession,
    provider: str,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    member_account: str | None,
) -> Settings:
    """The credentials of the workspace's account, or of `member_account`, one of `user_id`'s own.

    An account they no longer have here, or whose values can't be read, resolves
    to blank ones, which leaves the provider unavailable. It never falls back to
    another account, not even to another of theirs.
    """
    overrides = await _account_overrides(session, workspace_id)
    if member_account is not None:
        spec = WORKSPACE_PROVIDERS[provider]
        own = await _member_overrides(session, workspace_id, user_id, provider)
        if _hash_of_saved(spec, own) != member_account:
            own = dict.fromkeys(spec.fields, "")
        overrides |= own
    return _resolve(overrides)


def _hash_of_saved(spec: WorkspaceProvider, saved: dict[str, str]) -> str | None:
    """Which account a member's saved values are for. None without any, or when unreadable."""
    account = decrypt(saved[spec.account_field]) if spec.account_field in saved else None
    return account_hash(account) if account else None


async def resolve_connection_settings(
    session: AsyncSession, connection: BankConnection
) -> Settings:
    """The credentials of the account `connection` was created under, whoever is asking."""
    return await _resolve_account(
        session,
        connection.provider,
        connection.workspace_id,
        connection.user_id,
        connection.member_account_hash,
    )


class ConnectionAccountLost(ProviderNotConfiguredError):
    """The member's own account a connection lives under isn't available any more."""


async def has_lost_its_account(session: AsyncSession, connection: BankConnection) -> bool:
    """Whether the member's own account `connection` was created under can't be used any more."""
    if connection.member_account_hash is None:
        return False
    settings = await resolve_connection_settings(session, connection)
    return not getattr(settings, WORKSPACE_PROVIDERS[connection.provider].account_field)


async def _rows_by_workspace(
    session: AsyncSession, workspace_ids: list[uuid.UUID], query
) -> list:
    """Rows of a workspace table for each listed workspace.

    Off, one query reads them all. Under row security a session sees one
    workspace at a time, so it is bound to each in turn.
    """
    if not row_security.enabled():
        return list((await session.execute(query)).all())
    rows: list = []
    for workspace_id in workspace_ids:
        await row_security.bind_workspace(session, workspace_id)
        rows += (await session.execute(query)).all()
    return rows


async def _workspace_usage(
    session: AsyncSession, provider: str, workspace_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, int], dict[uuid.UUID, list[str]]]:
    """Each workspace's connections of `provider` under its own or the instance's
    account, and its saved values for it. Those under a member's are not counted."""
    spec = WORKSPACE_PROVIDERS[provider]
    counts = await _rows_by_workspace(
        session,
        workspace_ids,
        select(BankConnection.workspace_id, func.count())
        .where(
            BankConnection.provider == provider,
            BankConnection.member_account_hash.is_(None),
        )
        .group_by(BankConnection.workspace_id),
    )
    saved = await _rows_by_workspace(
        session,
        workspace_ids,
        select(WorkspaceProviderCredential.workspace_id, WorkspaceProviderCredential.value).where(
            WorkspaceProviderCredential.key.in_(spec.fields)
        ),
    )
    values: dict[uuid.UUID, list[str]] = {}
    for workspace_id, value in saved:
        values.setdefault(workspace_id, []).append(value)
    return {workspace_id: total for workspace_id, total in counts}, values


async def provider_status(session: AsyncSession) -> list[dict]:
    overrides = await _overrides(session)
    settings = _resolve(overrides)
    environment = get_settings()
    secret_storage_available = can_store_secrets()
    result = []
    for provider, fields in PROVIDER_FIELDS.items():
        statuses = {}
        for key in fields:
            present = field_present(settings, key)
            statuses[key] = {
                "configured": present,
                "source": "app" if key in overrides else "environment" if present else "none",
                "invalid": key in SECRET_FIELDS and key in overrides and not present,
                "environment_configured": field_present(environment, key),
            }
        result.append(
            {
                "name": provider,
                "configured": is_configured(provider, settings),
                "can_store_secrets": secret_storage_available,
                "fields": statuses,
                # The fields a workspace can replace with its own, if any.
                "workspace_fields": (
                    list(WORKSPACE_PROVIDERS[provider].fields)
                    if provider in WORKSPACE_PROVIDERS
                    else None
                ),
                # Read-only: derived from the server URL, shown so it can be
                # registered with the provider.
                "redirect_uri": (
                    enable_banking_redirect_uri() if provider == "enable_banking" else None
                ),
            }
        )
    return result


async def update_provider(session: AsyncSession, provider: str, values: dict) -> dict:
    if (
        provider not in PROVIDER_FIELDS
        or not values
        or set(values) - set(PROVIDER_FIELDS[provider])
    ):
        raise ValueError("Unknown provider or credential field")
    # Validate the whole patch before writing anything. Never echo submitted input.
    for key, value in values.items():
        if value is None:
            continue
        if key == "simplefin_enabled":
            if type(value) is not bool:
                raise ValueError("SimpleFIN enabled must be a boolean")
        elif not isinstance(value, str) or not value.strip() or len(value) > 16000:
            raise ValueError("Credentials must be nonempty strings of at most 16000 characters")
    if any(key in SECRET_FIELDS and value is not None for key, value in values.items()):
        if not can_store_secrets():
            raise SecretStorageUnavailable(
                "Set a unique SECRET_KEY of at least 32 characters before saving credentials"
            )
    await lock_provider_accounts(session, provider)
    await _ensure_fallback_keeps_account(session, provider, values)
    for key, value in values.items():
        row = await session.get(AppSetting, key)
        if value is None:
            if row is not None:
                await session.delete(row)
            continue
        stored = str(value).lower() if key == "simplefin_enabled" else encrypt(value.strip())
        if stored is None:
            raise ValueError("Credential cannot be empty")
        if row is None:
            session.add(AppSetting(key=key, value=stored))
        else:
            row.value = stored
    await session.commit()
    return next(item for item in await provider_status(session) if item["name"] == provider)


def _workspace_provider(provider: str) -> WorkspaceProvider:
    try:
        return WORKSPACE_PROVIDERS[provider]
    except KeyError:
        raise LookupError("Provider does not take workspace credentials") from None


async def _member_status(
    session: AsyncSession, provider: str, workspace_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[dict]]:
    """Each workspace's members and whose account their new connections go under."""
    counts = await _rows_by_workspace(
        session,
        workspace_ids,
        select(BankConnection.workspace_id, BankConnection.user_id, func.count())
        .where(
            BankConnection.provider == provider,
            BankConnection.member_account_hash.is_not(None),
            BankConnection.status != DISCONNECTED_STATUS,
        )
        .group_by(BankConnection.workspace_id, BankConnection.user_id),
    )
    connections = {(workspace_id, user_id): total for workspace_id, user_id, total in counts}
    rows = await _rows_by_workspace(
        session,
        workspace_ids,
        select(
            MemberProviderCredential.workspace_id,
            MemberProviderCredential.user_id,
            MemberProviderCredential.value,
        ).where(MemberProviderCredential.key.in_(WORKSPACE_PROVIDERS[provider].fields)),
    )
    saved: dict[tuple[uuid.UUID, uuid.UUID], list[str]] = {}
    for workspace_id, user_id, value in rows:
        saved.setdefault((workspace_id, user_id), []).append(value)
    members = await session.execute(
        select(WorkspaceMember.workspace_id, User.id, User.email)
        .join(User, User.id == WorkspaceMember.user_id)
        .order_by(User.email)
    )
    result: dict[uuid.UUID, list[dict]] = {}
    for workspace_id, user_id, email in members.all():
        values = saved.get((workspace_id, user_id), [])
        result.setdefault(workspace_id, []).append(
            {
                "user_id": user_id,
                "email": email,
                "connections": connections.get((workspace_id, user_id), 0),
                "has_credentials": bool(values),
                "invalid": not all(decrypt(value) for value in values),
            }
        )
    return result


async def workspace_provider_status(session: AsyncSession, provider: str) -> list[dict]:
    """Which credentials each workspace and member uses for `provider`. Never returns
    a value or ciphertext."""
    _workspace_provider(provider)
    workspaces = (
        await session.execute(
            select(Workspace.id, Workspace.name, User.email, Workspace.managed_by_user_id)
            .outerjoin(User, User.id == Workspace.created_by_user_id)
            .where(Workspace.is_archived.is_(False))
            .order_by(Workspace.name)
        )
    ).all()
    workspace_ids = [row[0] for row in workspaces]
    counts, saved = await _workspace_usage(session, provider, workspace_ids)
    members = await _member_status(session, provider, workspace_ids)
    return [
        {
            "workspace_id": workspace_id,
            "name": name,
            "creator_email": email,
            "connections": counts.get(workspace_id, 0),
            "has_credentials": workspace_id in saved,
            "invalid": not all(decrypt(value) for value in saved.get(workspace_id, [])),
            "members": members.get(workspace_id, []),
            # Whoever creates a workspace is its manager too, usually as a member.
            "has_manager": manager_id is not None
            and all(member["user_id"] != manager_id for member in members.get(workspace_id, [])),
        }
        for workspace_id, name, email, manager_id in workspaces
    ]


async def _active_workspace(session: AsyncSession, workspace_id: uuid.UUID) -> Workspace:
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or workspace.is_archived:
        raise LookupError("Workspace not found")
    return workspace


async def _ensure_keeps_account(
    session: AsyncSession,
    provider: str,
    workspace_id: uuid.UUID,
    next_account: str,
) -> None:
    # A connection only exists under the account that created it. An unreadable
    # current value stays replaceable, or the workspace could never recover.
    field = WORKSPACE_PROVIDERS[provider].account_field
    current = getattr(await resolve_settings(session, workspace_id), field)
    if not current or current == next_account:
        return
    connected = await session.scalar(
        select(func.count())
        .select_from(BankConnection)
        .where(
            BankConnection.workspace_id == workspace_id,
            BankConnection.provider == provider,
            BankConnection.member_account_hash.is_(None),
        )
    )
    if connected:
        raise ProviderAccountChangeError("Workspace has connections under another account")


def _encrypted(spec: WorkspaceProvider, values: dict) -> dict[str, str]:
    """A full set of a provider's values, checked and ready to store. Never echoes them."""
    if set(values) != set(spec.fields):
        raise ValueError("Every credential field of the provider is required")
    for value in values.values():
        if not isinstance(value, str) or not value.strip() or len(value) > 16000:
            raise ValueError("Credentials must be nonempty strings of at most 16000 characters")
    if not can_store_secrets():
        raise SecretStorageUnavailable(
            "Set a unique SECRET_KEY of at least 32 characters before saving credentials"
        )
    stored = {key: encrypt(value.strip()) for key, value in values.items()}
    if None in stored.values():
        raise ValueError("Credential cannot be empty")
    return {key: value for key, value in stored.items() if value is not None}


async def set_workspace_credentials(
    session: AsyncSession, provider: str, workspace_id: uuid.UUID, values: dict
) -> None:
    spec = _workspace_provider(provider)
    await lock_provider_accounts(session, provider)
    await _active_workspace(session, workspace_id)
    await row_security.bind_workspace(session, workspace_id)
    encrypted = _encrypted(spec, values)
    await _ensure_keeps_account(
        session, provider, workspace_id, values[spec.account_field].strip()
    )
    for key, stored in encrypted.items():
        row = await session.get(WorkspaceProviderCredential, (workspace_id, key))
        if row is None:
            session.add(
                WorkspaceProviderCredential(workspace_id=workspace_id, key=key, value=stored)
            )
        else:
            row.value = stored
    await session.commit()


async def remove_workspace_credentials(
    session: AsyncSession, provider: str, workspace_id: uuid.UUID
) -> None:
    spec = _workspace_provider(provider)
    await lock_provider_accounts(session, provider)
    await _active_workspace(session, workspace_id)
    await row_security.bind_workspace(session, workspace_id)
    # Without its own values the workspace falls back to the instance account.
    instance_account = getattr(await resolve_settings(session), spec.account_field)
    await _ensure_keeps_account(session, provider, workspace_id, instance_account)
    await session.execute(
        delete(WorkspaceProviderCredential).where(
            WorkspaceProviderCredential.workspace_id == workspace_id,
            WorkspaceProviderCredential.key.in_(spec.fields),
        )
    )
    await session.commit()


def _under_member_account(
    workspace_id: uuid.UUID, user_id: uuid.UUID
) -> tuple[ColumnElement[bool], ...]:
    """The connections of a member in a workspace that sync under a provider account of their own."""
    return (
        BankConnection.workspace_id == workspace_id,
        BankConnection.user_id == user_id,
        BankConnection.member_account_hash.is_not(None),
        BankConnection.status != DISCONNECTED_STATUS,
    )


async def _has_member_connections(
    session: AsyncSession,
    provider: str,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    account: str | None,
) -> bool:
    """Whether a bank still syncs under this account of the member's own.

    With None, an account that can't be read, any of theirs counts.

    A disconnected one doesn't hold them to it: its accounts and their history
    stay, and it knows which account it needs should they come back to it.
    """
    query = select(BankConnection.id).where(
        *_under_member_account(workspace_id, user_id), BankConnection.provider == provider
    )
    if account:
        query = query.where(BankConnection.member_account_hash == account_hash(account))
    return await session.scalar(query.limit(1)) is not None


async def _bound_member(
    session: AsyncSession, provider: str, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Take the provider's lock and work for the workspace this person is a member of."""
    await lock_provider_accounts(session, provider)
    await _active_workspace(session, workspace_id)
    member = await session.scalar(
        select(WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id
        )
    )
    if member is None:
        raise LookupError("Member not found")
    await row_security.bind_workspace(session, workspace_id)


async def set_member_credentials(
    session: AsyncSession,
    provider: str,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    values: dict,
) -> None:
    """Give one member of a workspace their own provider account for new connections.

    The connections they already have keep the account they were made under.
    """
    spec = _workspace_provider(provider)
    await _bound_member(session, provider, workspace_id, user_id)
    encrypted = _encrypted(spec, values)
    saved = await _member_overrides(session, workspace_id, user_id, provider)
    # An unreadable current value stays replaceable, as for a workspace.
    current = decrypt(saved[spec.account_field]) if saved else None
    if (
        current
        and current != values[spec.account_field].strip()
        and await _has_member_connections(session, provider, workspace_id, user_id, current)
    ):
        raise ProviderAccountChangeError("Member has connections under another account")
    for key, stored in encrypted.items():
        row = await session.get(MemberProviderCredential, (workspace_id, user_id, key))
        if row is None:
            session.add(
                MemberProviderCredential(
                    workspace_id=workspace_id, user_id=user_id, key=key, value=stored
                )
            )
        else:
            row.value = stored
    await session.commit()


async def remove_member_credentials(
    session: AsyncSession, provider: str, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    spec = _workspace_provider(provider)
    await _bound_member(session, provider, workspace_id, user_id)
    saved = await _member_overrides(session, workspace_id, user_id, provider)
    current = decrypt(saved[spec.account_field]) if saved else None
    if await _has_member_connections(session, provider, workspace_id, user_id, current):
        raise ProviderAccountChangeError("Member has connections under their own account")
    await session.execute(
        delete(MemberProviderCredential).where(
            MemberProviderCredential.workspace_id == workspace_id,
            MemberProviderCredential.user_id == user_id,
            MemberProviderCredential.key.in_(spec.fields),
        )
    )
    await session.commit()


async def own_credentials(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> list[dict]:
    """What one member sees of their own provider accounts in a workspace, never a value.

    Empty for someone who works in it without being a member.
    """
    membership = select(WorkspaceMember.user_id).where(
        WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id
    )
    if await session.scalar(membership) is None:
        return []
    shared = await resolve_settings(session, workspace_id)
    result = []
    for name, spec in WORKSPACE_PROVIDERS.items():
        saved = await _member_overrides(session, workspace_id, user_id, name)
        result.append(
            {
                "provider": name,
                "fields": list(spec.fields),
                "has_credentials": bool(saved),
                "invalid": not all(decrypt(value) for value in saved.values()),
                "shared_available": is_configured(name, shared),
                "can_store_secrets": can_store_secrets(),
            }
        )
    return result


async def member_account_connections(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, *, for_update: bool = False
) -> list[BankConnection]:
    """The connections that stop working without this member's own provider account.

    A disconnected one is left out: it holds only accounts and their history.
    """
    query = (
        select(BankConnection)
        .where(*_under_member_account(workspace_id, user_id))
        .order_by(BankConnection.institution_name, BankConnection.id)
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list(await session.scalars(query))


async def forget_member(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Delete everything a member who is leaving saved here. The caller commits."""
    await session.execute(
        delete(MemberProviderCredential).where(
            MemberProviderCredential.workspace_id == workspace_id,
            MemberProviderCredential.user_id == user_id,
        )
    )


async def _ensure_fallback_keeps_account(session: AsyncSession, provider: str, values: dict) -> None:
    """Refuse an instance account change that would strand connections.

    Workspaces without their own credentials use the instance ones, so moving
    the instance to another account moves them too.
    """
    spec = WORKSPACE_PROVIDERS.get(provider)
    if spec is None or spec.account_field not in values:
        return
    current = getattr(_resolve(await _overrides(session)), spec.account_field)
    value = values[spec.account_field]
    next_account = (
        value.strip() if isinstance(value, str) else getattr(get_settings(), spec.account_field)
    )
    # An unreadable current value stays replaceable, as for a workspace.
    if not current or current == next_account:
        return
    workspace_ids = list((await session.scalars(select(Workspace.id))).all())
    counts, saved = await _workspace_usage(session, provider, workspace_ids)
    if any(total and workspace_id not in saved for workspace_id, total in counts.items()):
        raise ProviderAccountChangeError(
            "Workspaces on the instance account have connections under it"
        )
