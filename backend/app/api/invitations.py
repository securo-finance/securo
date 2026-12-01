"""The invited person's side of a workspace invitation (ADR 0062).

The owner's side (send, list, revoke) is under `/api/workspaces`. Here the
holder of a link sees what it is for and accepts it: signed in with the
address it was sent to, or by creating the account for that address.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi_users import exceptions
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import UserManager, current_active_user, get_user_manager
from app.core.auth_policy import require_local_auth_enabled
from app.core.database import get_async_session
from app.core.rate_limit import register_rate_limit
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.user import UserCreate
from app.schemas.workspace import (
    InvitationAcceptWithNewAccount,
    InvitationPreview,
    InvitationToken,
    WorkspaceRead,
)
from app.services import (
    account_lookup_service,
    invitation_service,
    module_service,
    quota_service,
    session_service,
    workspace_service,
    workspace_status_service,
)

router = APIRouter(prefix="/api/invitations", tags=["invitations"])

ACCOUNT_EXISTS = "An account already uses this address. Sign in to accept the invitation."

# A guest's own limits on a managed instance: no workspace of their own. The
# other counters are charged to the workspace's owner, so they stay unset.
GUEST_LIMITS = {
    quota_service.PERSONAL_WORKSPACES: 0,
    quota_service.BUSINESS_WORKSPACES: 0,
}


def _joined(workspace: Workspace, role: str) -> WorkspaceRead:
    item = WorkspaceRead.model_validate(workspace)
    item.role = role
    item.enabled_modules = module_service.resolve_modules(workspace)
    return item


@router.get("/{token}", response_model=InvitationPreview)
async def preview_invitation(
    token: str,
    session: AsyncSession = Depends(get_async_session),
):
    """What the link is for, before the person decides.

    Needs no session: the token is the credential, and the page must show
    whom it came from before asking anyone to sign in or create an account.
    """
    invitation = await invitation_service.open_invitation(session, token)
    return await invitation_service.preview(session, invitation)


@router.post("/accept", response_model=WorkspaceRead)
async def accept_invitation(
    body: InvitationToken,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """Join the workspace as the signed-in account the invitation was sent to."""
    workspace_status_service.require_account_writable(user)
    invitation = await invitation_service.lock_for_acceptance(session, body.token)
    member = await invitation_service.accept(session, invitation, user)
    workspace = await session.get(Workspace, invitation.workspace_id)
    await session.commit()
    assert workspace is not None
    return _joined(workspace, member.role)


@router.post(
    "/accept-new",
    dependencies=[Depends(require_local_auth_enabled), Depends(register_rate_limit)],
)
async def accept_invitation_with_new_account(
    body: InvitationAcceptWithNewAccount,
    session: AsyncSession = Depends(get_async_session),
    user_manager: UserManager = Depends(get_user_manager),
):
    """Create the account the invitation was sent to and join, in one step.

    The person chooses the password; nobody else ever knew it. An address
    that already has an account is told to sign in instead: the holder of
    the link learns only what the invitation itself already says.
    Answers like sign-in: a session token, or the second-factor challenge.
    """
    invitation = await invitation_service.open_invitation(session, body.token)
    workspace_id = invitation.workspace_id
    if await account_lookup_service.find_account_by_email(session, invitation.email):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ACCOUNT_EXISTS)
    # Creating the account commits on its own, so the seat is checked first:
    # a refusal after it would leave an account that joined nothing.
    await workspace_status_service.require_not_suspended(session, workspace_id)
    await quota_service.check_new_member(session, workspace_id, None)
    workspace = await session.get(Workspace, workspace_id)
    preferences: dict = {}
    if workspace is not None:
        # The app comes up in the workspace's currency, not the USD default.
        preferences["currency_display"] = workspace.default_currency
    if body.language:
        preferences["language"] = body.language
    try:
        user = await user_manager.create(
            UserCreate(email=invitation.email, password=body.password, preferences=preferences)
        )
    except exceptions.UserAlreadyExists:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ACCOUNT_EXISTS)
    except exceptions.InvalidPasswordException as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.reason)
    user_id = user.id
    try:
        # The link reached this mailbox, which is what verifying it proves.
        user.is_verified = True
        session.add(user)
        if quota_service.enforced():
            # On a managed instance workspaces come with an account the
            # operator opens (ADR 0051); someone who only came in through an
            # invitation is a guest in the inviter's workspace, with none of
            # their own and no room to create one until the operator says so.
            await quota_service.set_quota(session, user.id, GUEST_LIMITS)
        else:
            await workspace_service.create_personal_workspace_for_user(session, user)
        invitation = await invitation_service.lock_for_acceptance(session, body.token)
        await invitation_service.accept(session, invitation, user)
    except HTTPException:
        # The seat went to someone else, the workspace was suspended or the
        # link was used meanwhile: the account made here goes with the refusal.
        await session.rollback()
        await workspace_service.drop_unattached_account(session, user_id)
        await session.commit()
        raise
    await session.commit()
    await session.refresh(user)
    return await session_service.issue_session(user, session)
