"""A member's own provider account in a workspace, set by nobody but them.

Kept out of `/api/connections` so that no access token reaches it: with one, a
leaked token could send its owner's next bank to another provider account.
"""

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin import credential_refusals, refuse_managed_write, submitted_credentials
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_writable_workspace
from app.schemas.admin import OwnProviderCredentialRead
from app.services import provider_settings

router = APIRouter(prefix="/api/own-provider-credentials", tags=["connections"])


@router.get("", response_model=list[OwnProviderCredentialRead])
async def get_own_credentials(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The signed-in member's own provider accounts in this workspace."""
    if get_settings().managed_instance:
        return []
    return await provider_settings.own_credentials(session, ctx.workspace.id, ctx.user_id)


@router.put("/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def set_own_credentials(
    provider: str,
    request: Request,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    refuse_managed_write(provider)
    with credential_refusals():
        values = await submitted_credentials(request)
        await provider_settings.set_member_credentials(
            session, provider, ctx.workspace.id, ctx.user_id, values
        )


@router.delete("/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_own_credentials(
    provider: str,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    refuse_managed_write(provider)
    with credential_refusals():
        await provider_settings.remove_member_credentials(
            session, provider, ctx.workspace.id, ctx.user_id
        )
