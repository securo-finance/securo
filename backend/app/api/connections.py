import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.feature_flags import feature_flag
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.plugins import connections as plugin_connections
from app.plugins import runner as plugin_runner
from app.plugins.provider import is_plugin_provider
from app.providers import all_known_providers
from app.providers.base import (
    ProviderNotConfiguredError,
    ProviderUserActionRequired,
    SessionExpiredError,
)
from app.providers.psu import psu_context_from_request, psu_present
from app.schemas.bank_connection import (
    AccountConnectionLinkRead,
    AccountLinkActionRequest,
    BankConnectionRead,
    ConnectionSettingsUpdate,
    ConnectTokenRequest,
    ConnectTokenResponse,
    InstitutionListResponse,
    OAuthCallbackRequest,
    OAuthUrlRequest,
    OAuthUrlResponse,
    ReauthUrlResponse,
    ReconnectTokenRequest,
    ReconnectTokenResponse,
)
from app.services import connection_service, quota_service
from app.services.provider_settings import ConnectionAccountLost
from app.services.transfer_detection_service import detect_transfer_pairs, unlink_transfer_pair

router = APIRouter(prefix="/api/connections", tags=["connections"])

logger = logging.getLogger(__name__)

# What the client sees when a call fails in a way no handler above it shaped.
# The exception's own text can carry SQL and its parameters, or a provider's
# raw answer, so it goes to the server log and never into the response
# (task 645).
PROVIDER_FAILED = "The bank provider could not complete the request. Try again in a moment."
SYNC_FAILED = "The sync failed. Try again in a moment."


def _account_lost() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "connection_account_lost",
            "message": (
                "This bank was connected with a provider account that isn't available any more. "
                "Set that account again, or disconnect the bank and connect it again."
            ),
        },
    )


def _unexpected(status_code: int, detail: str, action: str) -> HTTPException:
    logger.exception("Connection call failed: %s", action)
    return HTTPException(status_code=status_code, detail=detail)


@router.get("/providers")
async def get_available_providers(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """List all known open finance providers, configured as this member of the workspace sees them.

    `managed` tells the connect dialog it speaks to a customer of a hosted
    instance, whose operator sets the providers up (ADR 0045).
    """
    from app.services.provider_settings import resolve_settings

    return {
        "providers": all_known_providers(await resolve_settings(session, ctx.workspace.id, ctx.user_id)),
        "managed": get_settings().managed_instance,
    }


@router.post("/connect-token", response_model=ConnectTokenResponse)
async def create_connect_token(
    data: ConnectTokenRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Create a connect token for widget-based bank connection flows."""
    try:
        token_data = await connection_service.create_connect_token(
            data.provider, ctx.user_id, session=session, workspace_id=ctx.workspace.id,
            oauth_redirect_uri=data.oauth_redirect_uri,
        )
        return ConnectTokenResponse(**token_data)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        raise _unexpected(
            status.HTTP_500_INTERNAL_SERVER_ERROR, PROVIDER_FAILED, "create connect token"
        )


def _serialize_link(link, *, connection=None) -> AccountConnectionLinkRead:
    conn = connection or getattr(link, "connection", None)
    acc = getattr(link, "account", None)
    return AccountConnectionLinkRead(
        id=link.id,
        account_id=link.account_id,
        connection_id=link.connection_id,
        external_id=link.external_id,
        is_primary_feed=link.is_primary_feed,
        status=link.status,
        last_synced_at=link.last_synced_at,
        created_at=link.created_at,
        account_name=(acc.display_name or acc.name) if acc is not None else None,
        account_masked_number=acc.masked_number if acc is not None else None,
        account_currency=acc.currency if acc is not None else None,
        connection_name=(
            (conn.display_name or conn.institution_name) if conn is not None else None
        ),
        institution_name=conn.institution_name if conn is not None else None,
        provider=conn.provider if conn is not None else None,
        connection_status=conn.status if conn is not None else None,
    )


def _serialize_connection(row, plugin=None) -> BankConnectionRead:
    read = BankConnectionRead.model_validate(row)
    links = [
        _serialize_link(link, connection=row)
        for link in (getattr(row, "account_links", None) or [])
        if link.status != "rejected"
    ]
    updates: dict = {"account_links": links}
    if plugin is not None:
        updates.update(
            {
                "plugin_connection_id": plugin.id,
                "plugin_id": plugin.plugin_id,
                "integration": plugin.integration,
            }
        )
    return read.model_copy(update=updates)


@router.get("", response_model=list[BankConnectionRead])
async def list_connections(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    rows = await connection_service.get_connections(session, ctx.workspace.id)
    plugins = {
        c.bank_connection_id: c for c in await plugin_connections.list_connections(session, ctx.workspace.id)
        if c.bank_connection_id is not None
    }
    return [_serialize_connection(row, plugins.get(row.id)) for row in rows]


@router.post("/oauth/url", response_model=OAuthUrlResponse)
async def get_oauth_url(
    data: OAuthUrlRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        url = await connection_service.get_oauth_url(
            data.provider, ctx.user_id, ctx.workspace.id,
            flow_params=data.flow_params, session=session,
        )
        return OAuthUrlResponse(url=url)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/{provider}/institutions", response_model=InstitutionListResponse)
async def list_provider_institutions(
    provider: str,
    country: str | None = None,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await connection_service.list_provider_institutions(
            provider, country, session=session, workspace_id=ctx.workspace.id, user_id=ctx.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        raise _unexpected(status.HTTP_502_BAD_GATEWAY, PROVIDER_FAILED, "load institutions")


@router.post("/oauth/callback", response_model=BankConnectionRead)
async def oauth_callback(
    data: OAuthCallbackRequest,
    request: Request,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        # The user just came back from their bank and is waiting for the
        # first import, so it is made as a user-present request.
        with psu_present(psu_context_from_request(request)):
            connection = await connection_service.handle_oauth_callback(
                session,
                ctx.workspace.id,
                ctx.user_id,
                data.code,
                provider_name=data.provider,
                state=data.state,
                sync_assets=data.sync_assets,
                reconnect_connection_id=data.reconnect_connection_id,
            )
        return _serialize_connection(connection)
    except HTTPException:
        # A refusal already shaped for the client, such as the quota (ADR 0049).
        raise
    except connection_service.WorkspaceSuspendedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ProviderUserActionRequired as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(e),
                "code": e.code,
                "help_url": e.help_url,
            },
        )
    except SessionExpiredError as e:
        raise HTTPException(
            status_code=status.HTTP_410_GONE, detail=str(e)
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        raise _unexpected(status.HTTP_400_BAD_REQUEST, PROVIDER_FAILED, "oauth callback")


@router.post(
    "/{connection_id}/oauth/reauth-url", response_model=ReauthUrlResponse
)
async def get_reauth_url(
    connection_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        url = await connection_service.get_reauth_url(
            session, connection_id, ctx.workspace.id, ctx.user_id
        )
        return ReauthUrlResponse(url=url)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        raise _unexpected(
            status.HTTP_500_INTERNAL_SERVER_ERROR, PROVIDER_FAILED, "build reauth URL"
        )


@router.post("/{connection_id}/sync")
async def sync_connection(
    connection_id: uuid.UUID,
    request: Request,
    retry_trade_import: bool = False,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if retry_trade_import:
        # Retrying spends provider requests on trade histories, which the
        # owner turned on; an editor can sync but not ask for that.
        ctx.require_owner()
    plugin_connection = await _plugin_connection(session, connection_id, ctx.workspace.id)
    if plugin_connection is not None:
        return await _sync_through_plugin(session, plugin_connection, connection_id)
    try:
        # Manual sync is user-initiated, so ask the provider to pull fresh
        # data from the bank before we read, and tell the bank the user is
        # present. Scheduled syncs (Celery) keep the default behaviour: read
        # whatever the provider already has, as background requests.
        with psu_present(psu_context_from_request(request)):
            connection, merged_count, sync_outcome = await connection_service.sync_connection(
                session,
                connection_id,
                ctx.workspace.id,
                ctx.user_id,
                trigger_provider_refresh=True,
                # Asked for from the Performance tab: fetch trade histories
                # that did not add up last time, even if no position moved.
                retry_trade_import=retry_trade_import,
            )
        result = _serialize_connection(connection)
        return {
            **result.model_dump(mode="json"),
            "merged_count": merged_count,
            "sync_outcome": sync_outcome,
        }
    except ConnectionAccountLost:
        raise _account_lost() from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except quota_service.SyncPausedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=e.detail())
    except connection_service.ConnectionDisconnectedError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except connection_service.ConnectionReconnectedError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(e),
                "code": "connection_reconnected",
            },
        )
    except connection_service.WorkspaceSuspendedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ProviderUserActionRequired as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(e),
                "code": e.code,
                "help_url": e.help_url,
            },
        )
    except SessionExpiredError as e:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=str(e))
    except ProviderNotConfiguredError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except Exception:
        raise _unexpected(status.HTTP_500_INTERNAL_SERVER_ERROR, SYNC_FAILED, "sync")


@router.post("/{connection_id}/reconnect-token", response_model=ReconnectTokenResponse)
async def get_reconnect_token(
    connection_id: uuid.UUID,
    data: Optional[ReconnectTokenRequest] = None,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Get a connect token for reconnecting an errored/expired connection.

    The body is optional: a native app sends its ``oauth_redirect_uri``.

    Write-gated: the token this hands out re-links a bank connection, which
    is the same capability `get_reauth_url` above grants and gates. A
    read-only member has no business minting one.
    """
    connection = await connection_service.get_connection(session, connection_id, ctx.workspace.id)
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")

    item_id = connection.credentials.get("item_id") if connection.credentials else None
    # A disconnected connection has no credentials left, but the widget item
    # it was linked to is its external_id, so it can still be reopened.
    if not item_id and connection.status == connection_service.DISCONNECTED_STATUS:
        item_id = connection.external_id
    if not item_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Connection has no item_id for reconnection",
        )

    try:
        token_data = await connection_service.create_connect_token(
            connection.provider, ctx.user_id, item_id=item_id, session=session,
            workspace_id=ctx.workspace.id,
            oauth_redirect_uri=data.oauth_redirect_uri if data else None,
            connection=connection,
        )
        return ReconnectTokenResponse(**token_data)
    except ConnectionAccountLost:
        raise _account_lost() from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        raise _unexpected(
            status.HTTP_500_INTERNAL_SERVER_ERROR, PROVIDER_FAILED, "create reconnect token"
        )


@router.patch("/{connection_id}/settings", response_model=BankConnectionRead)
async def update_settings(
    connection_id: uuid.UUID,
    data: ConnectionSettingsUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    connection = await connection_service.update_connection_settings(
        session, connection_id, ctx.workspace.id, data.model_dump(exclude_unset=True)
    )
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    return _serialize_connection(connection)


@router.post(
    "/{connection_id}/account-links/{link_id}",
    response_model=AccountConnectionLinkRead,
)
async def resolve_account_link(
    connection_id: uuid.UUID,
    link_id: uuid.UUID,
    data: AccountLinkActionRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Confirm or reject a pending cross-connection joint-account link."""
    try:
        link = await connection_service.resolve_account_link(
            session, ctx.workspace.id, connection_id, link_id, data.action
        )
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except connection_service.WorkspaceSuspendedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    return _serialize_link(link, connection=link.connection)


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection(
    connection_id: uuid.UUID,
    keep_accounts: bool = True,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Disconnect a bank.

    By default the accounts and their history stay and the connection is
    archived so it can be reconnected later. keep_accounts=false deletes the
    connection with its accounts and transactions. A connection a plugin
    syncs goes with the plugin's connection either way, so the accounts it
    keeps become manual ones.
    """
    plugin_connection = await _plugin_connection(session, connection_id, ctx.workspace.id)
    if plugin_connection is not None:
        # The plugin's connection goes with it: nothing would sync into it anymore.
        deleted = await plugin_connections.delete(session, plugin_connection, keep_records=keep_accounts)
    else:
        deleted = await connection_service.delete_connection(
            session, connection_id, ctx.workspace.id, keep_accounts=keep_accounts
        )
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")


@router.post("/transfers/detect")
async def detect_transfers(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """One-time backfill scan: detect transfer pairs across all existing transactions in this workspace."""
    pairs_created = await detect_transfer_pairs(session, ctx.workspace.id)
    await session.commit()
    return {"pairs_created": pairs_created}


@router.delete("/transfers/{pair_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_transfer(
    pair_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Manual unlink: remove a transfer pair link so both transactions are treated normally."""
    unlinked = await unlink_transfer_pair(session, ctx.workspace.id, pair_id)
    if not unlinked:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transfer pair not found")
    await session.commit()


async def _plugin_connection(session: AsyncSession, connection_id: uuid.UUID, workspace_id: uuid.UUID):
    """The plugin connection behind a bank connection a plugin syncs, or None for a native one."""
    connection = await connection_service.get_connection(session, connection_id, workspace_id)
    if connection is None or not is_plugin_provider(connection.provider):
        return None
    plugin_connection = await plugin_connections.for_bank_connection(session, workspace_id, connection_id)
    if plugin_connection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    return plugin_connection


async def _sync_through_plugin(session: AsyncSession, plugin_connection, connection_id: uuid.UUID) -> dict:
    """Sync now through the plugin, answering as the native sync does."""
    if not feature_flag("PLUGINS_ENABLED") or not plugin_runner.configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Plugins are turned off on this server."
        )
    try:
        plugin_connection = await plugin_connections.sync(session, plugin_connection)
    except plugin_connections.ConnectionBusy as exc:
        # With a code: a 409 without one reads as a connection disconnected meanwhile.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail={"code": "connection_busy", "message": str(exc)}
        )
    except plugin_connections.PluginOff as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.detail())
    except quota_service.SyncPausedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=exc.detail())
    except connection_service.WorkspaceSuspendedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    if plugin_connection.status == "needs_auth":
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=plugin_connection.last_error or "Sign in again.")
    if plugin_connection.status == "error":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Sync failed: {plugin_connection.last_error or 'the plugin failed'}",
        )
    bank = await connection_service.get_connection(session, connection_id, plugin_connection.workspace_id)
    if bank is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    result = _serialize_connection(bank, plugin_connection)
    return {
        **result.model_dump(mode="json"),
        "merged_count": 0,
        "sync_outcome": "rate_limited" if plugin_connections.rate_limited(plugin_connection) else "refreshed",
    }
