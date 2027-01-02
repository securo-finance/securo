"""The operator suspends an account, and lifts it, across the workspaces it created (#1970, ADR 0060).

The account keeps signing in, reading, exporting and deleting its data; only
writes stop, through the same checks as an administrator's suspension of one
workspace (`workspace_status_service`). The mark lives on each workspace the
account created, archived ones included, so reopening one does not escape it,
and in `workspaces.account_suspended_at`, apart from the administrator's
`status`, so neither lifts the other. A workspace the account was invited into
belongs to its own creator and is not touched.
"""
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_access_log import AdminAccessLog, AdminAccessLogViewer
from app.models.user import User
from app.models.workspace import Workspace
from app.services import admin_service, user_removal_service
from app.services.operator_account_service import OPERATOR_ACTOR

ACTION = "account.suspension"


@dataclass(frozen=True)
class Suspension:
    user_id: uuid.UUID
    suspended_at: Optional[datetime]
    #: Every workspace the account created, the ones that carry the mark.
    workspaces: list[uuid.UUID]


async def set_suspended(
    session: AsyncSession,
    user_id: uuid.UUID,
    suspended: bool,
    *,
    reason: str,
    ip: Optional[str] = None,
) -> Optional[Suspension]:
    """Suspend the account or lift its suspension, with a record of why. Commits.

    None when there is no such account. Asking for the state it already has
    changes nothing and leaves no record. The account row is locked first, the
    lock `workspace_service.create_workspace` waits on, so a workspace created
    meanwhile is either seen here or born with the mark; then its workspaces,
    the lock the jobs' `hold_active` waits on.
    """
    user = await session.scalar(
        select(User)
        .where(User.id == user_id, user_removal_service.not_removed())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        return None
    workspaces = list(
        await session.scalars(
            select(Workspace)
            .where(Workspace.created_by_user_id == user.id)
            .order_by(Workspace.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    was_suspended = user.suspended_at is not None
    if was_suspended != suspended:
        stamp = datetime.now(timezone.utc) if suspended else None
        user.suspended_at = stamp
        for workspace in workspaces:
            workspace.account_suspended_at = stamp
        await _record(session, user, workspaces, was_suspended, suspended, reason, ip)
    await session.commit()
    return Suspension(
        user_id=user.id,
        suspended_at=user.suspended_at,
        workspaces=[w.id for w in workspaces],
    )


async def _record(
    session: AsyncSession,
    user: User,
    workspaces: list[Workspace],
    was_suspended: bool,
    suspended: bool,
    reason: str,
    ip: Optional[str],
) -> None:
    """One record for the account (ADR 0042), read by it and by who answers for its workspaces."""
    entry = AdminAccessLog(
        id=uuid.uuid4(),
        actor_id=None,
        actor_email=OPERATOR_ACTOR,
        target_user_id=user.id,
        target_email=user.email,
        action=ACTION,
        changes={
            "suspended": {"from": was_suspended, "to": suspended},
            "workspaces": [str(w.id) for w in workspaces],
        },
        reason=reason,
        ip=ip,
    )
    session.add(entry)
    # Anyone else who answers for one of these workspaces stops writing too,
    # so they read why the same way an administrator's suspension tells them.
    audience = {user.id}
    for workspace in workspaces:
        audience |= await admin_service._workspace_audience(session, workspace)
    for viewer_id in audience:
        session.add(AdminAccessLogViewer(entry_id=entry.id, viewer_id=viewer_id))
