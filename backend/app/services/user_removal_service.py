"""Removing a person from the instance without touching other people's data.

A row belongs to its workspace (ADR 0002), so a deletion takes the person's own
rows and the workspaces only they reach, and keeps what they wrote anywhere
else. When something kept still names them as its author, the users row stays
as a closed shell with nothing of the person in it (ADR 0047).
"""

import secrets
import uuid

import sqlalchemy as sa
from fastapi_users.password import PasswordHelper
from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import row_security
from app.core.database import Base
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.group import GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import provider_settings

# Reserved by RFC 2606: no account can be registered or receive mail there.
_REMOVED_EMAIL = "removed-{id}@removed.invalid"
_REMOVED_EMAIL_PATTERN = _REMOVED_EMAIL.format(id="%")

# Rows that are the person's own wherever they sit: deleted with them.
PERSONAL_TABLES = (
    "access_tokens",
    "agent_conversations",
    "agent_llm_connections",
    "agent_llm_usage",
    # A routine acts as the person who set it up (ADR 0070): it goes with them.
    "agent_routines",
    "member_provider_credentials",
    "notification_preferences",
    "notifications",
    "ui_layouts",
    "user_module_limits",
    "user_passkeys",
    "user_quotas",
    "workspace_members",
)

# Rows about the person in a column that may be empty for rows about no one:
# deleted with them all the same, even when their own row stays behind as an
# author. What an agent learned about them (ADR 0071) goes; what it knows in
# general (no user_id) stays.
PERSONAL_OPTIONAL_TABLES = ("agent_memories",)

# Rows of a workspace that name their author in a required column: kept, with
# the author's row kept behind them. Tables where the column is nullable need
# no entry, their foreign key clears it.
AUTHORED_TABLES = (
    "accounts",
    "agent_knowledge_docs",
    "agents",
    "asset_classes",
    "asset_groups",
    "assets",
    "bank_connections",
    "budgets",
    "categories",
    "category_groups",
    "collections",
    "credit_card_bills",
    "document_extractions",
    "goals",
    "groups",
    "import_logs",
    "payee_mapping",
    "recurring_transactions",
    "rules",
    "transaction_attachments",
    "transactions",
)


class SoleOwnerError(ValueError):
    """The person is the only owner of a workspace that has other members."""

    def __init__(self, workspace_name: str):
        self.workspace_name = workspace_name
        super().__init__(
            f"{workspace_name} has other members and no other owner. "
            "Make one of them an owner, or remove them, before deleting this user"
        )


def not_removed()-> sa.ColumnElement[bool]:
    # An active account is never hidden, whatever its address says.
    return or_(User.is_active.is_(True), User.email.not_like(_REMOVED_EMAIL_PATTERN))


def is_removed(user: User) -> bool:
    """`not_removed()` for a row already loaded: the closed shell of a deleted person."""
    prefix, suffix = _REMOVED_EMAIL_PATTERN.split("%")
    return not user.is_active and user.email.startswith(prefix) and user.email.endswith(suffix)


def _table(name: str) -> sa.TableClause:
    """The table by name: the agents models are only imported when that module is on."""
    loaded = Base.metadata.tables.get(name)
    if loaded is not None:
        return loaded
    return sa.table(name, sa.column("user_id", UUID(as_uuid=True)))


async def workspaces_to_settle(session: AsyncSession, user_id: uuid.UUID) -> list[Workspace]:
    """Every workspace that refuses this person's deletion: other members and no other owner."""
    _, blocked = await _classify(session, user_id)
    return blocked


async def workspaces_to_delete(session: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    """The workspaces this person owns and nobody else reaches.

    Locks every workspace they are in, so nobody becomes or stops being an
    owner until this commits. Refuses when one has members but no other owner: they would lose it, or be
    left with a workspace nobody can administer.
    """
    doomed, blocked = await _classify(session, user_id)
    if blocked:
        raise SoleOwnerError(blocked[0].name)
    return doomed


async def _classify(session: AsyncSession, user_id: uuid.UUID) -> tuple[list[uuid.UUID], list[Workspace]]:
    joined = select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == user_id)
    workspaces = (
        await session.scalars(
            select(Workspace)
            .where(or_(Workspace.managed_by_user_id == user_id, Workspace.id.in_(joined)))
            .order_by(Workspace.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    doomed: list[uuid.UUID] = []
    blocked: list[Workspace] = []
    for workspace in workspaces:
        members = await session.execute(
            select(WorkspaceMember.user_id, WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace.id
            )
        )
        roles = {member_id: role for member_id, role in members}
        own_role = roles.pop(user_id, None)
        if own_role != "owner" and workspace.managed_by_user_id != user_id:
            continue
        if "owner" in roles.values() or workspace.managed_by_user_id not in (None, user_id):
            continue
        if roles:
            blocked.append(workspace)
            continue
        doomed.append(workspace.id)
    return doomed, blocked


async def _delete_workspaces(session: AsyncSession, workspace_ids: list[uuid.UUID]) -> None:
    # What other workspaces hold on these ones and the cascade can't pass over.
    members = select(GroupMember.id).where(GroupMember.workspace_id.in_(workspace_ids))
    await session.execute(
        delete(TransactionSplit).where(TransactionSplit.group_member_id.in_(members))
    )
    await session.execute(
        delete(GroupSettlement).where(
            or_(
                GroupSettlement.from_member_id.in_(members),
                GroupSettlement.to_member_id.in_(members),
            )
        )
    )
    connections = select(BankConnection.id).where(BankConnection.workspace_id.in_(workspace_ids))
    await session.execute(
        update(Account)
        .where(Account.connection_id.in_(connections), Account.workspace_id.not_in(workspace_ids))
        .values(connection_id=None)
        .execution_options(synchronize_session=False)
    )
    # Every workspace_id cascades, so one statement takes the rest in any order.
    await session.execute(delete(Workspace).where(Workspace.id.in_(workspace_ids)))


async def hold_own_provider_accounts(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Lock what `remove_user` ends in the person's own provider accounts (ADR 0118).

    Call it before locking the person's row. A bank being connected holds the
    provider's lock, and a sync its connection's row, while each still has rows
    to write that name the person: the other order would deadlock with them.
    """
    await provider_settings.lock_every_provider_account(session)
    joined = select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == user_id)
    for workspace_id in sorted((await session.scalars(joined)).all()):
        async with row_security.bound(session, workspace_id):
            await provider_settings.member_account_connections(
                session, workspace_id, user_id, for_update=True
            )


async def _end_own_provider_accounts(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Disconnect the banks that synced through the person's own provider account.

    That account is theirs and goes with them (ADR 0118). The accounts and
    their history stay with the workspace, like after any disconnect.
    """
    # Imported here: connection_service reaches this module through admin_service.
    from app.services import connection_service

    joined = select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == user_id)
    for workspace_id in (await session.scalars(joined)).all():
        async with row_security.bound(session, workspace_id):
            for connection in await provider_settings.member_account_connections(
                session, workspace_id, user_id
            ):
                await connection_service.delete_connection(
                    session, connection.id, workspace_id, keep_accounts=True, commit=False
                )
            await provider_settings.forget_member(session, workspace_id, user_id)


async def _is_author(session: AsyncSession, user_id: uuid.UUID) -> bool:
    for name in AUTHORED_TABLES:
        table = _table(name)
        row = await session.execute(
            select(sa.literal(1)).select_from(table).where(table.c.user_id == user_id).limit(1)
        )
        if row.first() is not None:
            return True
    return False


def _close(user: User) -> None:
    """Strip the row to what the kept data reads: who wrote it, and in which currency."""
    currency = (user.preferences or {}).get("currency_display")
    # Every optional column, so one added later is stripped too.
    for column in User.__table__.columns:
        if column.nullable:
            setattr(user, column.key, None)
    user.email =_REMOVED_EMAIL.format(id=user.id)
    user.hashed_password = PasswordHelper().hash(secrets.token_urlsafe(32))
    user.is_active = False
    user.is_superuser = False
    user.is_verified = False
    user.preferences = {"currency_display": currency} if currency else {}
    user.is_2fa_enabled = False


async def remove_user(session: AsyncSession, user: User) -> None:
    """Delete the person; the caller has checked that they may be deleted and holds, in this
    order, `hold_own_provider_accounts` and their row."""
    user_id = user.id
    workspace_ids = await workspaces_to_delete(session, user_id)
    if workspace_ids:
        await _delete_workspaces(session, workspace_ids)
    await _end_own_provider_accounts(session, user_id)
    for name in (*PERSONAL_TABLES, *PERSONAL_OPTIONAL_TABLES):
        table = _table(name)
        await session.execute(delete(table).where(table.c.user_id == user_id))
    await session.execute(
        update(Workspace)
        .where(Workspace.managed_by_user_id == user_id)
        .values(managed_by_user_id=None)
    )
    # A workspace another owner keeps outlives the account, and nobody could
    # lift the operator's mark on it afterwards (ADR 0060). Before the user row
    # goes, while created_by_user_id still names it.
    await session.execute(
        update(Workspace)
        .where(Workspace.created_by_user_id == user_id)
        .values(account_suspended_at=None)
    )
    if await _is_author(session, user_id):
        _close(user)
    else:
        # Core, not session.delete(): the relationships on User cascade to
        # rows that belong to workspaces.
        await session.execute(delete(User).where(User.id == user_id))
    await session.commit()
