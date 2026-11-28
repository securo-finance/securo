"""A workspace's status: `active`, or `suspended` by an administrator (ADR 0052).

A suspended workspace can be read and exported, and nothing writes into it.
Requests are refused by `WorkspaceContext.require_write`; the scheduled jobs
leave it out of their queries with `in_active_workspace`, and hold it active
with `hold_active` where they write.
"""
import uuid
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


def in_active_workspace(workspace_id: Any) -> ColumnElement[bool]:
    """True for rows whose workspace is active.

    Written as "no workspace says otherwise" so that a row with no workspace
    keeps whatever treatment the caller already gives it.
    """
    workspace = aliased(Workspace)
    return ~(
        select(workspace.id)
        .where(workspace.id == workspace_id, workspace.status != WORKSPACE_ACTIVE)
        .exists()
    )


async def is_suspended(session: AsyncSession, workspace_id: Optional[uuid.UUID]) -> bool:
    # Read from the database, not the identity map: a job may have loaded the
    # workspace before the administrator suspended it.
    status = await session.scalar(select(Workspace.status).where(Workspace.id == workspace_id))
    return status is not None and status != WORKSPACE_ACTIVE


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
        select(Workspace.id, Workspace.status)
        .where(Workspace.id.in_(ids))
        .order_by(Workspace.id)
        .with_for_update(read=True)
    )
    return {row.id for row in rows if row.status == WORKSPACE_ACTIVE}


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
        status = await session.scalar(
            select(Workspace.status).where(Workspace.id == workspace_id).with_for_update()
        )
        suspended = status is not None and status != WORKSPACE_ACTIVE
    else:
        suspended = await is_suspended(session, workspace_id)
    if suspended:
        raise HTTPException(status_code=403, detail=SUSPENDED_DETAIL)


async def list_workspaces(
    session: AsyncSession,
    search: Optional[str] = None,
    page: int = 1,
    limit: int = 50,
) -> tuple[list[tuple[Workspace, list[str]]], int]:
    """Every workspace that is not archived, with its owners' emails."""
    conditions = [Workspace.is_archived.is_(False)]
    if search:
        # Two queries, for the same GUID/UUID reason as
        # `workspace_service.list_members`.
        matching_users = await session.scalars(
            select(User.id).where(User.email.icontains(search, autoescape=True))  # type: ignore[attr-defined]
        )
        owned_by_match = select(WorkspaceMember.workspace_id).where(
            WorkspaceMember.role == "owner", WorkspaceMember.user_id.in_(matching_users.all())
        )
        conditions.append(
            Workspace.name.icontains(search, autoescape=True)
            | Workspace.id.in_(owned_by_match)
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
    owners = await _owner_emails(session, [w.id for w in workspaces])
    return [(w, owners.get(w.id, [])) for w in workspaces], total or 0


async def set_status(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    status: str,
    *,
    actor_id: uuid.UUID,
    reason: str,
    ip: Optional[str] = None,
) -> Optional[tuple[Workspace, list[str]]]:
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
    owners = await _owner_emails(session, [workspace.id])
    await session.commit()
    return workspace, owners.get(workspace.id, [])


async def _owner_emails(
    session: AsyncSession, workspace_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    rows = await session.execute(
        select(WorkspaceMember.workspace_id, WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id.in_(workspace_ids), WorkspaceMember.role == "owner"
        )
    )
    members = rows.all()
    users = await session.scalars(select(User).where(User.id.in_({m.user_id for m in members})))  # type: ignore[attr-defined]
    emails = {u.id: u.email for u in users}
    owners: dict[uuid.UUID, list[str]] = {}
    for workspace_id, user_id in members:
        if user_id in emails:
            owners.setdefault(workspace_id, []).append(emails[user_id])
    return {workspace_id: sorted(found) for workspace_id, found in owners.items()}
