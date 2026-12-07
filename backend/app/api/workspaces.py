"""Workspace + member management endpoints.

Every user gets a Personal workspace at registration. `POST` here
creates the additional ones and is the only place `kind` is ever set;
`PATCH` edits the rest of the workspace and deliberately cannot touch
it.
"""
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import is_valid_timezone
from app.core.auth import current_active_user
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.row_security import bind_workspace
from app.core.workspace_context import WorkspaceContext, current_workspace
from app.models.user import User
from app.models.workspace import MANAGER_VIRTUAL_ROLE, Workspace, WorkspaceMember
from app.schemas.workspace import (
    InvitationCreate,
    InvitationRead,
    MemberRead,
    MemberRoleUpdate,
    WorkspaceCreate,
    WorkspaceRead,
    WorkspaceUpdate,
)
from app.services import (
    email_service,
    invitation_service,
    module_service,
    quota_service,
    workspace_service,
    workspace_status_service,
)
from app.services.primary_restamp_service import (
    fetch_missing_today_rates,
    restamp_user_primary_amounts,
)

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


def _workspace_read(workspace: Workspace, role: str | None) -> WorkspaceRead:
    """Build the read model for a workspace.

    Every response that returns a workspace goes through here, so a new
    read path cannot ship without `enabled_modules` — forgetting it
    would leave the frontend hiding modules the server enabled.
    """
    item = WorkspaceRead.model_validate(workspace)
    # The person sees one notice whoever suspended it (ADR 0060).
    if workspace_status_service.is_held(workspace):
        item.status = "suspended"
    item.role = role
    item.enabled_modules = module_service.resolve_modules(workspace)
    return item


@router.get("", response_model=list[WorkspaceRead])
async def list_my_workspaces(
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """Return every workspace the current user can access.

    Unions two sets:
      - workspaces where the user has a `workspace_members` row (role
        comes from that row)
      - workspaces where `workspaces.managed_by_user_id` matches the
        user but they have no membership (role = 'manager')

    A user who is both a member AND the external manager is reported
    with their concrete membership role (not the virtual manager one)
    since their explicit role is the more specific signal.
    """
    member_rows = await session.execute(
        select(Workspace, WorkspaceMember.role)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(
            WorkspaceMember.user_id == user.id,
            Workspace.is_archived.is_(False),
        )
        .order_by(Workspace.created_at.asc())
    )
    out: list[WorkspaceRead] = []
    seen_ids: set[uuid.UUID] = set()
    for ws, role in member_rows.all():
        out.append(_workspace_read(ws, role))
        seen_ids.add(ws.id)

    managed_rows = await session.execute(
        select(Workspace)
        .where(
            Workspace.managed_by_user_id == user.id,
            Workspace.is_archived.is_(False),
        )
        .order_by(Workspace.created_at.asc())
    )
    for ws in managed_rows.scalars().all():
        if ws.id in seen_ids:
            continue
        out.append(_workspace_read(ws, "manager"))
    return out


@router.post("", response_model=WorkspaceRead, status_code=status.HTTP_201_CREATED)
async def create_workspace_endpoint(
    body: WorkspaceCreate,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """Create a new workspace; the caller becomes its manager.

    Use case: a user provisioning a workspace they'll operate (either
    for themselves as a second container, or on behalf of someone else
    who'll be invited later as the day-to-day owner).
    """
    workspace_status_service.require_account_writable(user)
    workspace = await workspace_service.create_workspace(
        session,
        name=body.name,
        creator=user,
        kind=body.kind,
        default_currency=body.default_currency,
        locale=body.locale,
        tax_jurisdiction=body.tax_jurisdiction,
        icon=body.icon,
        color=body.color,
        self_membership=body.self_membership,
    )
    await session.commit()
    return _workspace_read(workspace, "owner" if body.self_membership else "manager")


@router.get("/current", response_model=WorkspaceRead)
async def get_current_workspace(ctx: WorkspaceContext = Depends(current_workspace)):
    """Return the workspace resolved from X-Workspace-Id (or the default)."""
    return _workspace_read(ctx.workspace, ctx.role)


@router.patch("/{workspace_id}", response_model=WorkspaceRead)
async def update_workspace(
    workspace_id: uuid.UUID,
    body: WorkspaceUpdate,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    member = await workspace_service.require_membership(
        session, workspace_id, user.id, min_role="owner"
    )
    member_role = member.role
    workspace_status_service.require_account_writable(user)
    updates = body.model_dump(exclude_unset=True)
    timezone = updates.get("timezone")
    new_currency = updates.get("default_currency")
    restamp = bool(new_currency) and (user.preferences or {}).get("currency_display") != new_currency
    if restamp:
        # Fast unlocked pre-check so suspended workspaces skip the external FX
        # fetch, which commits on its own via `sync_rates` (ADR 0052).
        await workspace_status_service.require_not_suspended(session, workspace_id)
        if timezone is not None and not is_valid_timezone(timezone):
            raise HTTPException(status_code=400, detail="Invalid IANA timezone")
        await fetch_missing_today_rates(session, user.id, new_currency)
    # Lock the workspace row after any FX commit so the status check and every
    # mutation below stay in one transaction (ADR 0052).
    await workspace_status_service.require_not_suspended(session, workspace_id, lock=True)
    workspace = await session.get(Workspace, workspace_id, populate_existing=True)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if timezone is not None and not is_valid_timezone(timezone):
        raise HTTPException(status_code=400, detail="Invalid IANA timezone")
    # The day, the shift and the calendar are parts of a rule, not settings of
    # their own (ADR 0094): without a mode they would be stored and do nothing.
    rule_parts = (
        "financial_month_day",
        "financial_month_shift_to_banking_day",
        "financial_month_holiday_calendar",
    )
    if updates.get("financial_month_mode", workspace.financial_month_mode) is None:
        if any(updates.get(part) is not None for part in rule_parts):
            raise HTTPException(
                status_code=422, detail="Set financial_month_mode to use the other financial month fields"
            )
        if "financial_month_mode" in updates:
            updates.update(dict.fromkeys(rule_parts, None))
    for key, value in updates.items():
        setattr(workspace, key, value)
    # A day and a shift only mean something for `fixed_day`; a working day mode
    # never keeps them, and keeps the holiday calendar (ADR 0094).
    if workspace.financial_month_mode in ("first_working_day", "last_working_day"):
        workspace.financial_month_day = None
        workspace.financial_month_shift_to_banking_day = None
    # Changing the workspace currency follows through to the acting
    # owner's display currency, so the whole app re-renders in the new
    # currency (display is driven by user.currency_display, not the
    # workspace). Other members keep their own currency_display override.
    if restamp:
        prefs = dict(user.preferences or {})
        prefs["currency_display"] = new_currency
        user.preferences = prefs
        session.add(user)
        # The owner's stored primary amounts follow, or their totals would
        # keep the old currency's numbers under the new symbol (#1381).
        await restamp_user_primary_amounts(session, user.id)
    await session.commit()
    await session.refresh(workspace)
    return _workspace_read(workspace, member_role)


@router.get("/{workspace_id}/members", response_model=list[MemberRead])
async def list_workspace_members(
    workspace_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    # Any member can list members of their own workspace.
    await workspace_service.require_membership(session, workspace_id, user.id)
    rows = await workspace_service.list_members(session, workspace_id)
    return [
        MemberRead(
            id=m.id,
            user_id=u.id,
            email=u.email,
            display_name=u.display_name,
            role=m.role,
            joined_at=m.joined_at,
        )
        for m, u in rows
    ]


async def _require_owner_who_can_write(
    session: AsyncSession, workspace_id: uuid.UUID, user: User
) -> None:
    await workspace_service.require_membership(
        session, workspace_id, user.id, min_role="owner"
    )
    workspace_status_service.require_account_writable(user)


@router.post(
    "/{workspace_id}/invitations",
    response_model=InvitationRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_invitation(
    workspace_id: uuid.UUID,
    body: InvitationCreate,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """Invite an address to the workspace (ADR 0062).

    The address is never looked up: the answer is the same whether it has
    an account or not, and nobody joins until they accept the link.
    """
    await _require_owner_who_can_write(session, workspace_id, user)
    await workspace_status_service.require_not_suspended(session, workspace_id, lock=True)
    # Told now rather than when the person accepts; acceptance checks again,
    # since the seat can be taken meanwhile.
    await quota_service.check_new_member(session, workspace_id, None)
    invitation, token = await invitation_service.create_invitation(
        session,
        workspace_id=workspace_id,
        email=body.email,
        role=body.role,
        invited_by=user,
    )
    await session.commit()
    settings = get_settings()
    link = invitation_service.invitation_link(token, settings)
    out = InvitationRead.model_validate(invitation)
    if settings.email_enabled:
        message = email_service.invitation_email(
            invitation.email,
            link,
            (user.preferences or {}).get("language"),
            invitation_service.INVITATION_DAYS,
        )
        background_tasks.add_task(
            email_service.deliver, message, kind="workspace invitation"
        )
    else:
        # No way to send it: the owner passes the link on themselves.
        out.link = link
    return out


@router.get("/{workspace_id}/invitations", response_model=list[InvitationRead])
async def list_invitations(
    workspace_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """The invitations still waiting for an answer."""
    await workspace_service.require_membership(
        session, workspace_id, user.id, min_role="owner"
    )
    rows = await invitation_service.list_open(session, workspace_id)
    return [InvitationRead.model_validate(row) for row in rows]


@router.delete(
    "/{workspace_id}/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_invitation(
    workspace_id: uuid.UUID,
    invitation_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """Withdraw an invitation that was not accepted yet; its link stops working."""
    await _require_owner_who_can_write(session, workspace_id, user)
    await workspace_status_service.require_not_suspended(session, workspace_id, lock=True)
    await invitation_service.revoke(session, workspace_id, invitation_id)
    await session.commit()


@router.patch(
    "/{workspace_id}/members/{member_user_id}",
    response_model=MemberRead,
)
async def change_member_role(
    workspace_id: uuid.UUID,
    member_user_id: uuid.UUID,
    body: MemberRoleUpdate,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    await workspace_service.require_membership(
        session, workspace_id, user.id, min_role="owner"
    )
    await workspace_status_service.require_not_suspended(session, workspace_id, lock=True)
    # Not refused while the account is closing (ADR 0059): handing a workspace
    # over to another owner is how the person settles what blocks the close.
    member = await workspace_service.update_member_role(
        session, workspace_id, member_user_id, body.role
    )
    await session.commit()

    target = await session.get(User, member_user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Could not find user")

    return MemberRead(
        id=member.id,
        user_id=target.id,
        email=target.email,
        display_name=target.display_name,
        role=member.role,
        joined_at=member.joined_at,
    )


@router.get("/{workspace_id}/stats")
async def workspace_stats(
    workspace_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """KPIs surfaced on the settings page (members / accounts / transactions)."""
    await workspace_service.require_membership(session, workspace_id, user.id)
    await bind_workspace(session, workspace_id, user.id)
    return await workspace_service.get_workspace_stats(session, workspace_id)


@router.post("/{workspace_id}/archive", response_model=WorkspaceRead)
async def archive_workspace_endpoint(
    workspace_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    """Soft-delete: flips is_archived. Requires owner role. Refuses to
    archive the requester's last accessible workspace."""
    requester = await workspace_service.require_membership(
        session, workspace_id, user.id, min_role="owner"
    )
    workspace_status_service.require_account_writable(user)
    workspace = await workspace_service.archive_workspace(session, workspace_id, user.id)
    await session.commit()
    return _workspace_read(workspace, requester.role)


@router.delete(
    "/{workspace_id}/members/{member_user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_workspace_member(
    workspace_id: uuid.UUID,
    member_user_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(current_active_user),
):
    # Owner or external manager can remove anyone; other members can remove themselves only.
    requester = await workspace_service.require_membership(session, workspace_id, user.id)
    if requester.role not in ("owner", MANAGER_VIRTUAL_ROLE) and member_user_id != user.id:
        raise HTTPException(status_code=403, detail="Only the owner can remove other members")
    # Allowed while the account is closing, like a role change (ADR 0059).
    await workspace_service.remove_member(session, workspace_id, member_user_id)
    await session.commit()
    return None
