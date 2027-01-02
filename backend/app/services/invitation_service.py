"""Workspace invitations: sent by an owner, accepted by the person (ADR 0062).

Adding a member by email used to resolve the address to an account, answer
with its id and name, and attach it to the workspace at once (#2097). On an
instance shared by several households that told an owner who else had an
account, and put people into workspaces they never agreed to join.

An invitation names an address, never an account. The owner gets the same
answer whether the address has an account or not. The person opens the link,
signs in (or creates the account the link is for) and accepts; only then is a
membership written.
"""

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.user import User
from app.models.workspace import WORKSPACE_ROLES, Workspace, WorkspaceMember
from app.models.workspace_invitation import WorkspaceInvitation
from app.services import workspace_service, workspace_status_service

#: How long a link works.
INVITATION_DAYS = 7

#: One answer for a token that never existed, expired, was revoked or was
#: already used: telling them apart helps nobody who holds a stale link.
GONE = "This invitation is no longer valid."
OTHER_ADDRESS = "This invitation was sent to another address. Sign in with that address to accept it."
ALREADY_MEMBER = "This address already belongs to a member of the workspace."
NOT_FOUND = "Invitation not found"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    """SQLite hands timestamps back without a zone; they were written in UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def is_open(invitation: WorkspaceInvitation) -> bool:
    return (
        invitation.accepted_at is None
        and invitation.revoked_at is None
        and _aware(invitation.expires_at) > _now()
    )


def invitation_link(token: str, settings: Settings) -> str:
    return f"{settings.frontend_url.rstrip('/')}/invitation?token={quote(token, safe='')}"


async def create_invitation(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    email: str,
    role: str,
    invited_by: User,
) -> tuple[WorkspaceInvitation, str]:
    """A new invitation and the token for its link; the caller commits.

    An earlier invitation still open for the same address is revoked, so
    sending again replaces the link instead of leaving two that work. Only
    the members of this workspace are compared with the address, which the
    owner already sees in the member list.
    """
    if role not in WORKSPACE_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role: {role}")
    address = email.strip().lower()
    member = await session.scalar(
        select(WorkspaceMember.id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace_id, func.lower(User.email) == address)
        .limit(1)
    )
    if member is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_MEMBER)

    now = _now()
    await session.execute(
        update(WorkspaceInvitation)
        .where(
            WorkspaceInvitation.workspace_id == workspace_id,
            WorkspaceInvitation.email == address,
            WorkspaceInvitation.accepted_at.is_(None),
            WorkspaceInvitation.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    token = secrets.token_urlsafe(32)
    invitation = WorkspaceInvitation(
        workspace_id=workspace_id,
        email=address,
        role=role,
        token_hash=hash_token(token),
        invited_by_user_id=invited_by.id,
        created_at=now,
        expires_at=now + timedelta(days=INVITATION_DAYS),
    )
    session.add(invitation)
    await session.flush()
    return invitation, token


async def list_open(session: AsyncSession, workspace_id: uuid.UUID) -> list[WorkspaceInvitation]:
    rows = await session.scalars(
        select(WorkspaceInvitation)
        .where(
            WorkspaceInvitation.workspace_id == workspace_id,
            WorkspaceInvitation.accepted_at.is_(None),
            WorkspaceInvitation.revoked_at.is_(None),
            WorkspaceInvitation.expires_at > _now(),
        )
        .order_by(WorkspaceInvitation.created_at)
    )
    return list(rows)


async def revoke(session: AsyncSession, workspace_id: uuid.UUID, invitation_id: uuid.UUID) -> None:
    """End an open invitation; the caller commits."""
    invitation = await session.scalar(
        select(WorkspaceInvitation)
        .where(
            WorkspaceInvitation.id == invitation_id,
            WorkspaceInvitation.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    if invitation is None or not is_open(invitation):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)
    invitation.revoked_at = _now()
    await session.flush()


async def open_invitation(
    session: AsyncSession, token: str, *, lock: bool = False
) -> WorkspaceInvitation:
    """The invitation the token opens, or 404 with one answer for every refusal.

    With `lock`, the row is held until the caller commits, so two acceptances
    of one link cannot both pass. The locked read reloads the row: one loaded
    earlier in the request keeps its old values across a commit, and would
    miss a revocation that landed in between.
    """
    statement = select(WorkspaceInvitation).where(
        WorkspaceInvitation.token_hash == hash_token(token)
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    invitation = await session.scalar(statement)
    if invitation is None or not is_open(invitation):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=GONE)
    return invitation


async def lock_for_acceptance(session: AsyncSession, token: str) -> WorkspaceInvitation:
    """The open invitation, held for `accept` until the caller commits.

    The workspace row is locked before the invitation, the order the owner's
    routes take when they send or revoke one, so an acceptance and a resend
    to the same address wait for each other instead of deadlocking. A
    suspended workspace takes no one.
    """
    invitation = await open_invitation(session, token)
    await workspace_status_service.require_not_suspended(
        session, invitation.workspace_id, lock=True
    )
    return await open_invitation(session, token, lock=True)


async def preview(session: AsyncSession, invitation: WorkspaceInvitation) -> dict:
    workspace = await session.get(Workspace, invitation.workspace_id)
    inviter = (
        await session.get(User, invitation.invited_by_user_id)
        if invitation.invited_by_user_id
        else None
    )
    return {
        "workspace_name": workspace.name if workspace else "",
        "invited_by": (inviter.display_name or inviter.email) if inviter else None,
        "email": invitation.email,
        "role": invitation.role,
        "expires_at": invitation.expires_at,
    }


async def accept(
    session: AsyncSession, invitation: WorkspaceInvitation, user: User
) -> WorkspaceMember:
    """Make the signed-in person a member; the caller commits.

    `invitation` comes from `lock_for_acceptance`, which also refused a
    suspended workspace. Only the account the invitation was sent to can
    accept it. The member limit of a managed instance is checked here, when
    the seat is taken (`workspace_service.add_member`).
    """
    if user.email.strip().lower() != invitation.email:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=OTHER_ADDRESS)
    member = await workspace_service.add_member(
        session,
        workspace_id=invitation.workspace_id,
        user_id=user.id,
        role=invitation.role,
        invited_by_user_id=invitation.invited_by_user_id,
    )
    mark_accepted(invitation, user.id)
    await session.flush()
    return member


def mark_accepted(invitation: WorkspaceInvitation, user_id: Optional[uuid.UUID]) -> None:
    invitation.accepted_at = _now()
    invitation.accepted_by_user_id = user_id
