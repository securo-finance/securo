"""A workspace's status: `active`, or `suspended` by an administrator (ADR 0052).

A suspended workspace can be read and exported, and nothing writes into it.
Requests are refused by `WorkspaceContext.require_write`; the scheduled jobs
leave it out of their queries with `in_active_workspace`, and hold it active
with `hold_active` where they write.

The operator of a managed instance suspends an account instead (#1970, ADR
0060): every workspace the account created carries `account_suspended_at`.
Every check here reads both marks, so either one holds the workspace, and
lifting one leaves the other in place. `write_hold` is the one answer the
request and MCP gates ask.
"""
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.user import User
from app.models.workspace import WORKSPACE_ACTIVE, Workspace, WorkspaceMember

#: Shown to the person whose write was refused; the frontend translates it by
#: this exact text (`lib/api-error-translations.ts`).
SUSPENDED_DETAIL = "This workspace is suspended, so it can be read and exported but not changed"
#: The same for an account the operator is closing (ADR 0059).
CLOSING_DETAIL = "This account is being closed, so it can be read and exported but not changed"


def account_write_refusal(user: User) -> Optional[str]:
    """Why this person writes in no workspace at all, or None when they may.

    The one place for account-level holds, on top of the workspace's own
    status: the HTTP write gate and the MCP tools both ask it.
    """
    if user.closing_on is not None:
        return CLOSING_DETAIL
    return None


def require_account_writable(user: User) -> None:
    """For the routes that check ownership instead of the write gate (ADR 0059)."""
    refusal = account_write_refusal(user)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)


def is_held(workspace: Workspace) -> bool:
    """Whether nothing may write into this workspace, whoever suspended it."""
    return workspace.status != WORKSPACE_ACTIVE or workspace.account_suspended_at is not None


def write_hold(workspace: Workspace, user: Optional[User] = None) -> Optional[str]:
    """Why a write by `user` into `workspace` is held, as the refusal's text; None when it is not.

    The one place the request gate (`WorkspaceContext.require_write`) and the
    MCP gate (`mcp_server.auth.authorize_call`) ask. The text is the same for
    both suspensions and never says why: a reason the operator wants shown is
    theirs to give.
    """
    if is_held(workspace):
        return SUSPENDED_DETAIL
    return None


def _held_clause(workspace: Any) -> ColumnElement[bool]:
    return (workspace.status != WORKSPACE_ACTIVE) | workspace.account_suspended_at.is_not(None)


def in_active_workspace(workspace_id: Any) -> ColumnElement[bool]:
    """True for rows whose workspace is active.

    Written as "no workspace says otherwise" so that a row with no workspace
    keeps whatever treatment the caller already gives it.
    """
    workspace = aliased(Workspace)
    return ~(
        select(workspace.id)
        .where(workspace.id == workspace_id, _held_clause(workspace))
        .exists()
    )


async def is_suspended(session: AsyncSession, workspace_id: Optional[uuid.UUID]) -> bool:
    # Read from the database, not the identity map: a job may have loaded the
    # workspace before the administrator suspended it.
    held = await session.scalar(select(_held_clause(Workspace)).where(Workspace.id == workspace_id))
    return bool(held)


async def hold_active(
    session: AsyncSession, workspace_ids: Iterable[Optional[uuid.UUID]]
) -> set[uuid.UUID]:
    """The workspaces among these that are active, held so until this transaction ends.

    A job calls it right before it writes. The shared row lock makes
    `set_status`, which locks the row for update, wait for the job's commit,
    and a suspension that committed first is read here. Checking without the
    lock leaves a window: a suspension that commits after the check and
    before the job's commit would not stop the write (ADR 0052). Jobs do not
    block each other, the lock is shared. SQLite has no row locks and ignores
    it.
    """
    ids = sorted({i for i in workspace_ids if i is not None}, key=str)
    if not ids:
        return set()
    rows = await session.execute(
        select(Workspace.id, Workspace.status, Workspace.account_suspended_at)
        .where(Workspace.id.in_(ids))
        .order_by(Workspace.id)
        .with_for_update(read=True)
    )
    return {
        row.id for row in rows if row.status == WORKSPACE_ACTIVE and row.account_suspended_at is None
    }


async def require_not_suspended(
    session: AsyncSession, workspace_id: uuid.UUID, *, lock: bool = False
) -> None:
    """For the workspace routes that check ownership instead of the write gate.

    With `lock`, the workspace row is locked for update until the caller
    commits, the same lock `set_status` and the owner changes take: a
    suspension waits for the change, or commits first and is read here. The
    lock is exclusive so that a route which locks the row again for update
    later in the same transaction never has to upgrade a shared lock, which
    two parallel requests would deadlock on.
    """
    if lock:
        held = await session.scalar(
            select(_held_clause(Workspace)).where(Workspace.id == workspace_id).with_for_update()
        )
        suspended = bool(held)
    else:
        suspended = await is_suspended(session, workspace_id)
    if suspended:
        raise HTTPException(status_code=403, detail=SUSPENDED_DETAIL)


async def list_workspaces(
    session: AsyncSession,
    search: Optional[str] = None,
    page: int = 1,
    limit: int = 50,
) -> tuple[list[tuple[Workspace, "People"]], int]:
    """Every workspace that is not archived, with who answers for it.

    A managed workspace may have no member with the owner role: its manager
    acts with owner rights from outside the roster (ADR 0003), so the list
    names them and the search finds the workspace by their email too.
    """
    conditions = [Workspace.is_archived.is_(False)]
    if search:
        # Two queries, for the same GUID/UUID reason as
        # `workspace_service.list_members`.
        matching = (
            await session.scalars(
                select(User.id).where(User.email.icontains(search, autoescape=True))  # type: ignore[attr-defined]
            )
        ).all()
        owned_by_match = select(WorkspaceMember.workspace_id).where(
            WorkspaceMember.role == "owner", WorkspaceMember.user_id.in_(matching)
        )
        conditions.append(
            Workspace.name.icontains(search, autoescape=True)
            | Workspace.id.in_(owned_by_match)
            | Workspace.managed_by_user_id.in_(matching)
        )
    total = await session.scalar(select(func.count()).select_from(Workspace).where(*conditions))
    workspaces = list(
        await session.scalars(
            select(Workspace)
            .where(*conditions)
            .order_by(Workspace.name, Workspace.id)
            .offset((page - 1) * limit)
            .limit(limit)
        )
    )
    people = await _people(session, workspaces)
    return [(w, people[w.id]) for w in workspaces], total or 0


async def set_status(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    status: str,
    *,
    actor_id: uuid.UUID,
    reason: str,
    ip: Optional[str] = None,
) -> Optional[tuple[Workspace, "People"]]:
    """Suspend or reactivate a workspace, and record who did it and why.

    The record goes in the same commit as the change (ADR 0042): either the
    workspace moved and the log says so, or neither happened. Asking for the
    status it already has changes nothing and leaves no record.
    """
    from app.services import admin_service

    workspace = await session.get(Workspace, workspace_id, with_for_update=True)
    if workspace is None or workspace.is_archived:
        return None
    if workspace.status != status:
        previous = workspace.status
        workspace.status = status
        workspace.status_changed_at = datetime.now(timezone.utc)
        await admin_service.record_workspace_access(
            session,
            actor_id,
            workspace,
            "workspace.status",
            reason,
            ip,
            changes={"status": {"from": previous, "to": status}},
        )
    # Read before the commit: a failed lookup then leaves the status as it was.
    people = await _people(session, [workspace])
    await session.commit()
    return workspace, people[workspace.id]


@dataclass(frozen=True)
class People:
    """Who answers for a workspace: its owners' emails, and its manager's when it is managed."""

    owners: list[str]
    manager: Optional[str] = None


async def _people(session: AsyncSession, workspaces: list[Workspace]) -> dict[uuid.UUID, People]:
    rows = await session.execute(
        select(WorkspaceMember.workspace_id, WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id.in_([w.id for w in workspaces]), WorkspaceMember.role == "owner"
        )
    )
    members = rows.all()
    user_ids = {m.user_id for m in members} | {w.managed_by_user_id for w in workspaces if w.managed_by_user_id}
    users = await session.scalars(select(User).where(User.id.in_(user_ids)))  # type: ignore[attr-defined]
    emails = {u.id: u.email for u in users}
    owners: dict[uuid.UUID, list[str]] = {}
    for workspace_id, user_id in members:
        if user_id in emails:
            owners.setdefault(workspace_id, []).append(emails[user_id])
    return {
        w.id: People(owners=sorted(owners.get(w.id, [])), manager=emails.get(w.managed_by_user_id))
        for w in workspaces
    }
