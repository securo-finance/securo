"""FastAPI dependency that resolves the current workspace for a request.

Resolution order:
  1. `X-Workspace-Id` header — explicit selection from the frontend.
  2. The user's first/default workspace (`get_default_workspace`).

If neither resolves, raises 404. Returns a `WorkspaceContext` value
object that carries the workspace + the requester's membership + the
inferred role. Routes that mutate data check `ctx.role` to enforce
viewer/editor/owner restrictions; routes that just read use any
membership.
"""
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_token_scopes import grants
from app.core.app_clock import use_resolved_timezone, workspace_timezone
from app.core.auth import current_active_user
from app.core.database import get_async_session
from app.core.row_security import bind_workspace
from app.core.shared_scope import bound_to_workspace
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services.workspace_service import (
    _virtual_manager_member,
    get_default_workspace,
    get_membership,
    is_workspace_manager,
)
from app.services.workspace_status_service import account_write_refusal, write_hold


@dataclass
class WorkspaceContext:
    workspace: Workspace
    member: WorkspaceMember
    user: User
    # The scopes of the access token the request came with; None for a
    # signed-in session, which reaches everything its role does.
    token_scopes: Optional[list[str]] = None

    def token_grants(self, scope: str) -> bool:
        """Whether the request may read or write `scope` (`assets:read`).

        The route's own scope is checked before the request gets here; this
        is for a response that would also carry another resource's data,
        such as the holdings a credit pays out for on a transaction.
        """
        return self.token_scopes is None or grants(self.token_scopes, scope)

    @property
    def id(self) -> uuid.UUID:
        return self.workspace.id

    @property
    def user_id(self) -> uuid.UUID:
        """The current human's user_id — used as `created_by` on new rows."""
        return self.user.id

    @property
    def role(self) -> str:
        return self.member.role

    @property
    def can_write(self) -> bool:
        return self.role in ("owner", "editor", "manager")

    @property
    def is_owner(self) -> bool:
        # Workspace managers get effective owner rights for permission gates.
        return self.role in ("owner", "manager")

    def require_write(self) -> None:
        if not self.can_write:
            raise HTTPException(status_code=403, detail="Read-only role")
        # Outlives the role: not even the owner writes into a suspended
        # workspace (ADR 0052), or one of an account the operator suspended
        # (ADR 0060).
        held = write_hold(self.workspace, self.user)
        if held is not None:
            raise HTTPException(status_code=403, detail=held)
        # An account the operator is closing writes nowhere (ADR 0059).
        refusal = account_write_refusal(self.user)
        if refusal is not None:
            raise HTTPException(status_code=403, detail=refusal)

    def require_owner(self) -> None:
        if not self.is_owner:
            raise HTTPException(status_code=403, detail="Owner role required")


async def current_workspace(
    request: Request,
    x_workspace_id: Optional[str] = Header(default=None, alias="X-Workspace-Id"),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
) -> AsyncIterator[WorkspaceContext]:
    """Dependency: resolve and validate the current workspace + membership.

    The rest of the request then runs on the workspace's calendar: a
    workspace with a timezone of its own keeps its books there, any other
    follows the application timezone the session already captured.

    A request made with an access token always runs in the token's
    workspace; naming any other one is refused, and it doesn't see what
    other workspaces share with its creator (see `app.core.shared_scope`).
    Membership is still checked as usual, so a token stops working once its
    creator leaves.
    """
    access_token = getattr(request.state, "access_token", None)
    if access_token is not None:
        if x_workspace_id:
            try:
                named = uuid.UUID(x_workspace_id)
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="Invalid X-Workspace-Id")
            if named != access_token.workspace_id:
                raise HTTPException(status_code=403, detail="This access token belongs to another workspace")
        x_workspace_id = str(access_token.workspace_id)
    ctx = await resolve_workspace(x_workspace_id, user, session)
    if access_token is not None:
        ctx.token_scopes = list(access_token.scopes or [])
    # A token gets nothing shared from other workspaces, here as in shared_scope.
    await bind_workspace(session, ctx.id, user.id if access_token is None else None)
    with (
        use_resolved_timezone(workspace_timezone(ctx.workspace.timezone)),
        bound_to_workspace(ctx.workspace.id if access_token is not None else None),
    ):
        yield ctx


async def resolve_workspace(
    x_workspace_id: Optional[str],
    user: User,
    session: AsyncSession,
) -> WorkspaceContext:
    """Resolve the workspace a request addresses, without side effects."""
    if x_workspace_id:
        try:
            ws_uuid = uuid.UUID(x_workspace_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Invalid X-Workspace-Id")
        workspace = await session.get(Workspace, ws_uuid)
        if workspace is None or workspace.is_archived:
            raise HTTPException(status_code=404, detail="Workspace not found")
        member = await get_membership(session, ws_uuid, user.id)
        if member is None:
            # Fall back to manager-of access.
            if await is_workspace_manager(session, ws_uuid, user.id):
                member = _virtual_manager_member(ws_uuid, user.id)
            else:
                raise HTTPException(status_code=404, detail="Workspace not found")
        return WorkspaceContext(workspace=workspace, member=member, user=user)

    # Fallback: user's first non-archived workspace (member-of or managed).
    default = await get_default_workspace(session, user.id)
    if default is None:
        raise HTTPException(status_code=404, detail="No workspace available")
    member = await get_membership(session, default.id, user.id)
    if member is None:
        # Managed-only workspace path.
        if await is_workspace_manager(session, default.id, user.id):
            member = _virtual_manager_member(default.id, user.id)
        else:
            raise HTTPException(status_code=500, detail="Workspace state inconsistent")
    return WorkspaceContext(workspace=default, member=member, user=user)


# Convenience: write-gated context. Raises 403 if the user can't write.
async def current_writable_workspace(
    ctx: WorkspaceContext = Depends(current_workspace),
) -> WorkspaceContext:
    ctx.require_write()
    return ctx
