import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.providers.base import (
    ProviderRateLimited,
    ProviderUserActionRequired,
    SessionExpiredError,
)


@pytest.mark.asyncio
async def test_list_providers(client: AsyncClient, auth_headers):
    """Should return all known providers with their configuration status."""
    response = await client.get("/api/connections/providers", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    by_name = {p["name"]: p for p in data["providers"]}
    assert "pluggy" in by_name
    assert by_name["pluggy"]["configured"] is False
    assert by_name["pluggy"]["flow_type"] == "widget"
    assert by_name["pluggy"]["supports_asset_sync"] is True
    assert "enable_banking" in by_name
    assert by_name["enable_banking"]["flow_type"] == "oauth"
    assert by_name["enable_banking"]["requires_institution_select"] is True
    # Enable Banking (PSD2) exposes no investment holdings, so the asset-sync
    # opt-out is hidden for it; connectors that import holdings advertise it.
    assert by_name["enable_banking"]["supports_asset_sync"] is False
    assert by_name["simplefin"]["supports_asset_sync"] is True
    assert data["managed"] is False


@pytest.mark.asyncio
async def test_list_providers_tells_a_managed_instance(
    client: AsyncClient, auth_headers, monkeypatch
):
    """A hosted instance's connect dialog speaks to a customer, not an admin."""
    monkeypatch.setattr(get_settings(), "managed_instance", True)

    response = await client.get("/api/connections/providers", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["managed"] is True


@pytest.mark.asyncio
async def test_list_connections(
    client: AsyncClient, auth_headers, test_connection: BankConnection
):
    response = await client.get("/api/connections", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["institution_name"] == "Banco Teste"
    assert data[0]["provider"] == "test"
    assert data[0]["status"] == "active"


@pytest.mark.asyncio
async def test_list_connections_empty(client: AsyncClient, auth_headers):
    response = await client.get("/api/connections", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_oauth_url_unknown_provider(client: AsyncClient, auth_headers):
    """Should fail for unregistered provider."""
    response = await client.post(
        "/api/connections/oauth/url",
        headers=auth_headers,
        json={"provider": "nonexistent"},
    )
    assert response.status_code == 400
    assert "Unknown provider" in response.json()["detail"]


@pytest.mark.asyncio
async def test_delete_connection(
    client: AsyncClient, auth_headers, test_connection: BankConnection
):
    response = await client.delete(
        f"/api/connections/{test_connection.id}",
        params={"keep_accounts": "false"},
        headers=auth_headers,
    )
    assert response.status_code == 204

    # Verify it's gone
    response = await client.get("/api/connections", headers=auth_headers)
    assert response.json() == []


@pytest.mark.asyncio
async def test_disconnect_keeps_accounts_and_history_by_default(
    client: AsyncClient, auth_headers, test_connection: BankConnection, test_transactions
):
    """Disconnecting without saying otherwise keeps the accounts and their
    transactions and archives the connection (#1018)."""
    accounts_before = (await client.get("/api/accounts", headers=auth_headers)).json()
    txs_before = (await client.get("/api/transactions", headers=auth_headers)).json()

    response = await client.delete(
        f"/api/connections/{test_connection.id}", headers=auth_headers
    )
    assert response.status_code == 204

    connections = (await client.get("/api/connections", headers=auth_headers)).json()
    assert [(c["id"], c["status"]) for c in connections] == [
        (str(test_connection.id), "disconnected")
    ]
    accounts_after = (await client.get("/api/accounts", headers=auth_headers)).json()
    assert [a["id"] for a in accounts_after] == [a["id"] for a in accounts_before]
    txs_after = (await client.get("/api/transactions", headers=auth_headers)).json()
    assert txs_after["total"] == txs_before["total"] > 0


@pytest.mark.asyncio
async def test_sync_of_disconnected_connection_is_refused(
    client: AsyncClient, auth_headers, test_connection: BankConnection
):
    await client.delete(f"/api/connections/{test_connection.id}", headers=auth_headers)

    with patch("app.services.connection_service.get_provider") as mock_gp:
        response = await client.post(
            f"/api/connections/{test_connection.id}/sync", headers=auth_headers
        )

    assert response.status_code == 409
    assert "disconnected" in response.json()["detail"]
    mock_gp.assert_not_called()


@pytest.mark.asyncio
async def test_delete_connection_not_found(client: AsyncClient, auth_headers, test_connection):
    response = await client.delete(
        "/api/connections/00000000-0000-0000-0000-000000000000",
        headers=auth_headers,
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_connections_unauthenticated(client: AsyncClient, clean_db):
    response = await client.get("/api/connections")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_update_settings_not_found(client: AsyncClient, auth_headers):
    resp = await client.patch(
        f"/api/connections/{uuid.uuid4()}/settings",
        json={"payee_source": "merchant"},
        headers=auth_headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_detect_transfers(client: AsyncClient, auth_headers):
    resp = await client.post("/api/connections/transfers/detect", headers=auth_headers)
    assert resp.status_code == 200
    assert "pairs_created" in resp.json()


@pytest.mark.asyncio
async def test_unlink_transfer_not_found(client: AsyncClient, auth_headers):
    resp = await client.delete(
        f"/api/connections/transfers/{uuid.uuid4()}", headers=auth_headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_create_connect_token_success(client: AsyncClient, auth_headers):
    mock_token = MagicMock()
    mock_token.access_token = "test-token-123"
    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.create_connect_token = AsyncMock(return_value=mock_token)
        resp = await client.post(
            "/api/connections/connect-token",
            json={"provider": "pluggy"},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["access_token"] == "test-token-123"


@pytest.mark.asyncio
async def test_connect_token_passes_the_app_return_address(client: AsyncClient, auth_headers):
    """A native app asks Pluggy to bring the user back after a bank's own page."""
    mock_token = MagicMock()
    mock_token.access_token = "app-token"
    with patch("app.services.connection_service.get_provider") as mock_gp:
        create = AsyncMock(return_value=mock_token)
        mock_gp.return_value.create_connect_token = create
        resp = await client.post(
            "/api/connections/connect-token",
            json={"provider": "pluggy", "oauth_redirect_uri": "com.usesecuro.securoapp://pluggy-oauth"},
            headers=auth_headers,
        )
    assert resp.status_code == 200
    assert create.await_args is not None
    assert create.await_args.kwargs["oauth_redirect_uri"] == "com.usesecuro.securoapp://pluggy-oauth"


@pytest.mark.asyncio
async def test_connect_token_refuses_a_return_address_not_listed(client: AsyncClient, auth_headers):
    """Any other address would let a token send the user's bank page elsewhere."""
    with patch("app.services.connection_service.get_provider") as mock_gp:
        create = AsyncMock()
        mock_gp.return_value.create_connect_token = create
        resp = await client.post(
            "/api/connections/connect-token",
            json={"provider": "pluggy", "oauth_redirect_uri": "https://evil.example/steal"},
            headers=auth_headers,
        )
    assert resp.status_code == 400
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_connect_token_value_error(client: AsyncClient, auth_headers):
    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.side_effect = ValueError("Unknown provider")
        resp = await client.post(
            "/api/connections/connect-token",
            json={"provider": "invalid"},
            headers=auth_headers,
        )
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_create_connect_token_server_error(client: AsyncClient, auth_headers):
    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.create_connect_token = AsyncMock(
            side_effect=RuntimeError("Provider down")
        )
        resp = await client.post(
            "/api/connections/connect-token",
            json={"provider": "pluggy"},
            headers=auth_headers,
        )
        assert resp.status_code == 500


@pytest.mark.asyncio
async def test_oauth_callback_success(client: AsyncClient, auth_headers):
    conn_data = MagicMock()
    conn_data.external_id = "ext-oauth-1"
    conn_data.institution_name = "Test Bank"
    conn_data.credentials = {"token": "abc"}
    conn_data.accounts = []

    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.handle_oauth_callback = AsyncMock(return_value=conn_data)
        resp = await client.post(
            "/api/connections/oauth/callback",
            json={"code": "auth-code-123", "provider": "pluggy"},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["institution_name"] == "Test Bank"


@pytest.mark.asyncio
async def test_oauth_callback_token_reconnect_updates_existing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User
):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="simplefin",
        external_id="old-simplefin", institution_name="Old SimpleFIN",
        credentials={"access_url_enc": "old"}, status="error",
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    conn_data = MagicMock()
    conn_data.external_id = "new-simplefin"
    conn_data.institution_name = "New SimpleFIN"
    conn_data.logo_url = None
    conn_data.credentials = {"access_url_enc": "new"}
    conn_data.accounts = []

    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.handle_oauth_callback = AsyncMock(return_value=conn_data)
        resp = await client.post(
            "/api/connections/oauth/callback",
            json={
                "code": "fresh-simplefin-setup-token",
                "provider": "simplefin",
                "reconnect_connection_id": str(conn.id),
            },
            headers=auth_headers,
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == str(conn.id)
    assert body["external_id"] == "new-simplefin"
    assert body["status"] == "active"
    await session.refresh(conn)
    assert conn.credentials == {"access_url_enc": "new"}


@pytest.mark.asyncio
async def test_oauth_callback_failure(client: AsyncClient, auth_headers):
    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.handle_oauth_callback = AsyncMock(
            side_effect=Exception("OAuth failed")
        )
        resp = await client.post(
            "/api/connections/oauth/callback",
            json={"code": "bad-code", "provider": "pluggy"},
            headers=auth_headers,
        )
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_sync_connection_not_found(client: AsyncClient, auth_headers):
    resp = await client.post(
        f"/api/connections/{uuid.uuid4()}/sync", headers=auth_headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_sync_connection_user_action_returns_conflict(
    client: AsyncClient, auth_headers
):
    with patch("app.services.connection_service.sync_connection") as mock_sync:
        mock_sync.side_effect = ProviderUserActionRequired(
            "SimpleFIN refused the request (403)",
            code="credentials_invalid",
            help_url="https://bridge.simplefin.org/",
        )
        resp = await client.post(
            f"/api/connections/{uuid.uuid4()}/sync", headers=auth_headers,
        )

    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "message": "SimpleFIN refused the request (403)",
        "code": "credentials_invalid",
        "help_url": "https://bridge.simplefin.org/",
    }


@pytest.mark.asyncio
async def test_sync_connection_session_expired_returns_gone(
    client: AsyncClient, auth_headers
):
    with patch("app.services.connection_service.sync_connection") as mock_sync:
        mock_sync.side_effect = SessionExpiredError("SimpleFIN access URL is missing")
        resp = await client.post(
            f"/api/connections/{uuid.uuid4()}/sync", headers=auth_headers,
        )

    assert resp.status_code == 410
    assert resp.json()["detail"] == "SimpleFIN access URL is missing"


@pytest.mark.asyncio
async def test_sync_connection_success_reports_refreshed_outcome(
    client: AsyncClient, auth_headers, test_connection: BankConnection
):
    """A completed sync reports sync_outcome='refreshed' (issue #736)."""
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "fake"})
    mock_provider.get_accounts = AsyncMock(return_value=[])
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        resp = await client.post(
            f"/api/connections/{test_connection.id}/sync", headers=auth_headers,
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["sync_outcome"] == "refreshed"
    assert body["merged_count"] == 0
    assert body["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize(("params", "retry"), [({}, False), ({"retry_trade_import": "true"}, True)])
async def test_sync_connection_retries_trade_import_only_when_asked(
    client: AsyncClient, auth_headers, test_connection: BankConnection, params, retry
):
    """A manual sync keeps the request-saving rule; only the Performance
    tab's retry asks for unresolved trade histories again."""
    with patch(
        "app.services.connection_service.sync_connection",
        new_callable=AsyncMock,
        return_value=(test_connection, 0, "refreshed"),
    ) as mock_sync:
        resp = await client.post(
            f"/api/connections/{test_connection.id}/sync",
            params=params,
            headers=auth_headers,
        )

    assert resp.status_code == 200
    assert mock_sync.await_args is not None
    assert mock_sync.await_args.kwargs["retry_trade_import"] is retry


async def _editor_headers(session: AsyncSession, client: AsyncClient, workspace_id) -> dict:
    import bcrypt

    from app.models.workspace import WorkspaceMember

    editor = User(
        id=uuid.uuid4(),
        email="editor-role@example.com",
        hashed_password=bcrypt.hashpw(b"editorpass123", bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(editor)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(), workspace_id=workspace_id, user_id=editor.id, role="editor"
        )
    )
    await session.commit()
    login = await client.post(
        "/api/auth/login",
        data={"username": "editor-role@example.com", "password": "editorpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert login.status_code == 200, login.text
    return {
        "Authorization": f"Bearer {login.json()['access_token']}",
        "X-Workspace-Id": str(workspace_id),
    }


@pytest.mark.asyncio
async def test_an_editor_syncs_but_cannot_retry_trade_import(
    client: AsyncClient,
    session: AsyncSession,
    test_workspace,
    test_connection: BankConnection,
):
    """Retrying trade histories spends provider requests the owner opted into."""
    headers = await _editor_headers(session, client, test_workspace.id)
    with patch(
        "app.services.connection_service.sync_connection",
        new_callable=AsyncMock,
        return_value=(test_connection, 0, "refreshed"),
    ) as mock_sync:
        retry = await client.post(
            f"/api/connections/{test_connection.id}/sync",
            params={"retry_trade_import": "true"},
            headers=headers,
        )
        assert retry.status_code == 403
        assert mock_sync.await_count == 0

        plain = await client.post(f"/api/connections/{test_connection.id}/sync", headers=headers)

    assert plain.status_code == 200
    assert mock_sync.await_args is not None
    assert mock_sync.await_args.kwargs["retry_trade_import"] is False


@pytest.mark.asyncio
async def test_sync_connection_rate_limited_reports_outcome(
    client: AsyncClient, auth_headers, test_connection: BankConnection
):
    """A provider 429 returns 200 with sync_outcome='rate_limited' so the UI
    does not show a success toast (issue #736)."""
    stale_sync_at = test_connection.last_sync_at
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "fake"})
    mock_provider.get_accounts = AsyncMock(
        side_effect=ProviderRateLimited("Daily request limit reached")
    )
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        resp = await client.post(
            f"/api/connections/{test_connection.id}/sync", headers=auth_headers,
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["sync_outcome"] == "rate_limited"
    assert body["merged_count"] == 0
    assert body["status"] == "active"
    # No fresh data was pulled, so the last sync timestamp is untouched.
    assert datetime.fromisoformat(
        body["last_sync_at"].replace("Z", "+00:00")
    ) == stale_sync_at


@pytest.mark.asyncio
async def test_reconnect_token_not_found(client: AsyncClient, auth_headers):
    resp = await client.post(
        f"/api/connections/{uuid.uuid4()}/reconnect-token", headers=auth_headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_reconnect_token_no_item_id(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User,
):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="test",
        external_id="ext-recon-no-item", institution_name="NoItem Bank",
        credentials={}, status="active",
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    resp = await client.post(
        f"/api/connections/{conn.id}/reconnect-token", headers=auth_headers,
    )
    assert resp.status_code == 400
    assert "item_id" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_reconnect_token_with_item_id(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User,
):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="test",
        external_id="ext-recon-ok", institution_name="Recon Bank",
        credentials={"item_id": "item-abc-123"}, status="error",
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    mock_token = MagicMock()
    mock_token.access_token = "recon-token"
    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.create_connect_token = AsyncMock(return_value=mock_token)
        resp = await client.post(
            f"/api/connections/{conn.id}/reconnect-token", headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["access_token"] == "recon-token"

    # The app sends its return address; anything not listed is refused.
    with patch("app.services.connection_service.get_provider") as mock_gp:
        create = AsyncMock(return_value=mock_token)
        mock_gp.return_value.create_connect_token = create
        resp = await client.post(
            f"/api/connections/{conn.id}/reconnect-token", headers=auth_headers,
            json={"oauth_redirect_uri": "com.usesecuro.securoapp://pluggy-oauth"},
        )
        assert resp.status_code == 200
        assert create.await_args is not None
        assert create.await_args.kwargs["oauth_redirect_uri"] == "com.usesecuro.securoapp://pluggy-oauth"
        assert create.await_args.kwargs["item_id"] == "item-abc-123"
        resp = await client.post(
            f"/api/connections/{conn.id}/reconnect-token", headers=auth_headers,
            json={"oauth_redirect_uri": "https://evil.example"},
        )
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_reconnect_token_after_disconnect_reopens_the_same_item(
    client: AsyncClient, auth_headers, test_connection: BankConnection,
):
    """Disconnecting drops the credentials, so the reconnect token has to find
    the widget item through the connection's external_id."""
    await client.delete(f"/api/connections/{test_connection.id}", headers=auth_headers)

    mock_token = MagicMock()
    mock_token.access_token = "recon-token"
    with patch("app.services.connection_service.get_provider") as mock_gp:
        mock_gp.return_value.create_connect_token = AsyncMock(return_value=mock_token)
        resp = await client.post(
            f"/api/connections/{test_connection.id}/reconnect-token", headers=auth_headers,
        )

    assert resp.status_code == 200
    mock_gp.return_value.create_connect_token.assert_awaited_once_with(
        str(test_connection.user_id), item_id="ext-123"
    )


@pytest.mark.asyncio
async def test_update_settings_success(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User,
):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="test",
        external_id="ext-settings-1", institution_name="Settings Bank",
        credentials={}, status="active", settings={"payee_source": "auto"},
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    resp = await client.patch(
        f"/api/connections/{conn.id}/settings",
        json={"payee_source": "merchant"},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["settings"]["payee_source"] == "merchant"


@pytest.mark.asyncio
async def test_resolve_account_link_endpoint_confirm_reject_and_viewer_gate(
    client: AsyncClient,
    auth_headers,
    viewer_auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
):
    from decimal import Decimal

    from app.models.account import Account
    from app.models.account_connection_link import AccountConnectionLink

    conn1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="ext-c1",
        institution_name="Bank",
        credentials={"token": "1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="ext-c2",
        institution_name="Bank",
        credentials={"token": "2"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn1, conn2])
    await session.flush()
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn1.id,
        external_id="a1",
        masked_number="9988",
        name="Joint Checking",
        type="checking",
        balance=Decimal("200.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()
    pending_link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn2.id,
        external_id="a2",
        is_primary_feed=False,
        status="pending",
    )
    session.add(pending_link)
    await session.commit()

    viewer_resp = await client.post(
        f"/api/connections/{conn2.id}/account-links/{pending_link.id}",
        json={"action": "confirm"},
        headers=viewer_auth_headers,
    )
    assert viewer_resp.status_code == 403

    confirm_resp = await client.post(
        f"/api/connections/{conn2.id}/account-links/{pending_link.id}",
        json={"action": "confirm"},
        headers=auth_headers,
    )
    assert confirm_resp.status_code == 200
    body = confirm_resp.json()
    assert body["status"] == "active"
    assert body["account_id"] == str(acc.id)

    conflict_resp = await client.post(
        f"/api/connections/{conn2.id}/account-links/{pending_link.id}",
        json={"action": "reject"},
        headers=auth_headers,
    )
    assert conflict_resp.status_code == 409


@pytest.mark.asyncio
async def test_sync_connection_with_account_link_serializes_on_success_and_rate_limit(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
):
    """POST /api/connections/{id}/sync on a connection with an AccountConnectionLink
    must refresh identity-map state (institutions, last_sync_at) and eager-load
    link.account on both success and ProviderRateLimited."""
    from decimal import Decimal

    from app.models.account import Account
    from app.models.account_connection_link import AccountConnectionLink
    from app.providers.base import AccountData

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="test",
        external_id="ext-link-sync",
        institution_name="Linked Bank",
        credentials={"token": "t"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="acc-link-1",
        name="Linked Checking",
        display_name="My Linked Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=acc.id,
            connection_id=conn.id,
            external_id="acc-link-1",
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()
    conn_id = conn.id
    acc_id = acc.id

    ok_provider = AsyncMock()
    ok_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    ok_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-link-1",
                name="Linked Checking",
                type="checking",
                balance=Decimal("100.00"),
                currency="USD",
                institution_external_id="INST-1",
                institution_name="Linked Bank",
            )
        ]
    )
    ok_provider.get_transactions = AsyncMock(return_value=[])
    ok_provider.get_holdings = AsyncMock(return_value=[])
    ok_provider.get_bills = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=ok_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        ok_resp = await client.post(
            f"/api/connections/{conn_id}/sync",
            headers=auth_headers,
        )

    assert ok_resp.status_code == 200, ok_resp.text
    ok_body = ok_resp.json()
    assert ok_body["sync_outcome"] == "refreshed"
    assert ok_body["last_sync_at"] is not None
    assert [i["name"] for i in ok_body["institutions"]] == ["Linked Bank"]
    assert len(ok_body["account_links"]) == 1
    assert ok_body["account_links"][0]["account_id"] == str(acc_id)
    assert ok_body["account_links"][0]["account_name"] == "My Linked Checking"

    rl_provider = AsyncMock()
    rl_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    rl_provider.get_accounts = AsyncMock(
        side_effect=ProviderRateLimited("Daily request limit reached")
    )
    with patch("app.services.connection_service.get_provider", return_value=rl_provider):
        rl_resp = await client.post(
            f"/api/connections/{conn_id}/sync",
            headers=auth_headers,
        )

    assert rl_resp.status_code == 200, rl_resp.text
    rl_body = rl_resp.json()
    assert rl_body["sync_outcome"] == "rate_limited"
    assert rl_body["last_sync_at"] == ok_body["last_sync_at"]
    assert [i["name"] for i in rl_body["institutions"]] == ["Linked Bank"]
    assert len(rl_body["account_links"]) == 1
    assert rl_body["account_links"][0]["account_id"] == str(acc_id)
    assert rl_body["account_links"][0]["account_name"] == "My Linked Checking"


@pytest.mark.asyncio
async def test_sync_connection_rate_limited_after_mid_sync_delete_returns_404(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
):
    """POST /api/connections/{id}/sync must return 404 (never 500 MissingGreenlet)
    when the connection is deleted mid-sync before ProviderRateLimited is raised."""
    from sqlalchemy import delete as sa_delete

    from tests.conftest import TestSessionLocal

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="test",
        external_id="ext-api-mid-delete",
        institution_name="API Mid-Delete Bank",
        credentials={"token": "t"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    conn_id = conn.id

    async def delete_then_rate_limit(_creds):
        async with TestSessionLocal() as other:
            await other.execute(
                sa_delete(BankConnection).where(BankConnection.id == conn_id)
            )
            await other.commit()
        raise ProviderRateLimited("Daily request limit reached")

    rl_provider = AsyncMock()
    rl_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    rl_provider.get_accounts = AsyncMock(side_effect=delete_then_rate_limit)

    with patch("app.services.connection_service.get_provider", return_value=rl_provider):
        resp = await client.post(
            f"/api/connections/{conn_id}/sync",
            headers=auth_headers,
        )

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Connection not found"


@pytest.mark.asyncio
async def test_plugin_payload_provider_server_hmacs_account_fingerprint(monkeypatch):
    """PluginPayloadProvider server-HMACs plugin-supplied account_fingerprint
    with secret_key + provider."""
    import hashlib
    import hmac

    from app.core.config import get_settings
    from app.plugins.contract import parse_payload
    from app.plugins.provider import PluginPayloadProvider
    from app.providers.base import hash_account_identifier

    test_secret = "plugin-fp-unit-test-secret-key"
    monkeypatch.setenv("SECRET_KEY", test_secret)
    get_settings.cache_clear()
    try:
        raw_fp = "deadbeef" * 8
        payload = parse_payload(
            {
                "contract": 1,
                "accounts": [
                    {
                        "external_id": "A1",
                        "name": "Checking",
                        "type": "checking",
                        "balance": "100.00",
                        "currency": "USD",
                        "institution_external_id": "bank-alpha",
                        "account_fingerprint": raw_fp,
                    },
                    {
                        "external_id": "A2",
                        "name": "Other Bank Checking",
                        "type": "checking",
                        "balance": "100.00",
                        "currency": "USD",
                        "institution_external_id": "bank-beta",
                        "account_fingerprint": raw_fp,
                    },
                    {
                        "external_id": "A3",
                        "name": "No Inst Checking",
                        "type": "checking",
                        "balance": "100.00",
                        "currency": "USD",
                        "account_fingerprint": raw_fp,
                    },
                ],
            },
            ["accounts"],
        )
        assert payload is not None
        p1 = PluginPayloadProvider("plugin:acme/one", payload)
        p2 = PluginPayloadProvider("plugin:acme/two", payload)
        a1, a1_other_inst, a1_no_inst = await p1.get_accounts({})
        a2, _, _ = await p2.get_accounts({})

        msg = f"plugin-account-fingerprint:v2:plugin:acme/one:bank-alpha:{raw_fp}".encode("utf-8")
        expected_hmac = hmac.new(
            test_secret.encode("utf-8"), msg, hashlib.sha256
        ).hexdigest()
        unkeyed_sha256 = hashlib.sha256(msg).hexdigest()

        assert a1.account_fingerprint is not None
        assert a1.account_fingerprint != raw_fp
        assert a1.account_fingerprint == expected_hmac
        assert a1.account_fingerprint != unkeyed_sha256
        assert a1.account_fingerprint != a2.account_fingerprint
        assert a1.account_fingerprint != a1_other_inst.account_fingerprint
        assert a1_no_inst.account_fingerprint is None
        assert a1.account_fingerprint != hash_account_identifier(
            "plugin:acme/one", raw_fp, institution="bank-alpha"
        )
    finally:
        monkeypatch.delenv("SECRET_KEY", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_sync_connection_reconnected_returns_coded_409_distinct_from_disconnected(
    client: AsyncClient, auth_headers, test_connection
):
    """Manual sync must return a coded 409 for ConnectionReconnectedError so the
    UI never misreports a concurrent reconnect as a disconnected feed."""
    from app.services import connection_service

    with patch(
        "app.api.connections.connection_service.sync_connection",
        new_callable=AsyncMock,
        side_effect=connection_service.ConnectionReconnectedError(
            "Connection was reconnected during sync"
        ),
    ):
        reconn_resp = await client.post(
            f"/api/connections/{test_connection.id}/sync",
            headers=auth_headers,
        )
    assert reconn_resp.status_code == 409
    assert reconn_resp.json()["detail"] == {
        "message": "Connection was reconnected during sync",
        "code": "connection_reconnected",
    }

    with patch(
        "app.api.connections.connection_service.sync_connection",
        new_callable=AsyncMock,
        side_effect=connection_service.ConnectionDisconnectedError(
            "Connection was disconnected"
        ),
    ):
        disc_resp = await client.post(
            f"/api/connections/{test_connection.id}/sync",
            headers=auth_headers,
        )
    assert disc_resp.status_code == 409
    assert disc_resp.json()["detail"] == "Connection was disconnected"


@pytest.mark.asyncio
async def test_resolve_account_link_suspended_workspace_returns_403(
    client: AsyncClient, auth_headers, session, test_user, test_workspace
):
    """resolve_account_link must recheck hold_active before committing and map
    WorkspaceSuspendedError to 403 without activating the pending link."""
    from datetime import datetime, timezone
    from decimal import Decimal
    from sqlalchemy import update as sa_update

    from app.models.account import Account
    from app.models.account_connection_link import AccountConnectionLink
    from app.models.bank_connection import BankConnection
    from app.models.workspace import Workspace
    from app.services import connection_service

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-susp-link",
        institution_name="Bank",
        credentials={"item_id": "item-sl"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="acc-sl",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()
    link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn.id,
        external_id="ext-sl-pending",
        is_primary_feed=False,
        status="pending",
    )
    session.add(link)
    await session.commit()
    link_id = link.id
    conn_id = conn.id
    ws_id = test_workspace.id

    real_hold_active = connection_service.hold_active

    async def suspend_before_commit(sess, workspace_ids):
        await sess.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return await real_hold_active(sess, workspace_ids)

    with patch(
        "app.services.connection_service.hold_active",
        side_effect=suspend_before_commit,
    ):
        resp = await client.post(
            f"/api/connections/{conn_id}/account-links/{link_id}",
            headers=auth_headers,
            json={"action": "confirm"},
        )

    assert resp.status_code == 403
    session.expunge_all()
    refreshed = await session.get(AccountConnectionLink, link_id)
    assert refreshed is not None and refreshed.status == "pending"


@pytest.mark.asyncio
async def test_oauth_callback_suspended_workspace_returns_403(
    client: AsyncClient, auth_headers, session, test_user, test_workspace
):
    """Suspension landing during OAuth provider I/O must return 403 (not 400
    PROVIDER_FAILED) and leave an expired primary account's owner and reserved
    balances untouched."""
    from datetime import datetime, timezone
    from decimal import Decimal
    from sqlalchemy import select, update as sa_update

    from app.models.account import Account
    from app.models.account_connection_link import AccountConnectionLink
    from app.models.account_reserved_balance import AccountReservedBalance
    from app.models.bank_connection import BankConnection
    from app.models.workspace import Workspace
    from app.providers.base import (
        AccountData,
        ConnectionData,
        ReservedBalanceData,
        hash_account_identifier,
    )

    ws_id = test_workspace.id
    uid = test_user.id
    fp = hash_account_identifier("pluggy", "88776655", institution="connector:201")
    assert fp is not None

    expired_conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-exp-oauth-susp",
        institution_name="Itaú",
        credentials={"item_id": "item-exp", "connector_id": "201"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    session.add(expired_conn)
    await session.flush()

    existing_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=expired_conn.id,
        external_id="acc-exp-1",
        account_fingerprint=fp,
        masked_number="6655",
        name="Joint Checking",
        type="checking",
        balance=Decimal("1000.00"),
        currency="BRL",
    )
    session.add(existing_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=existing_acc.id,
            connection_id=expired_conn.id,
            external_id="acc-exp-1",
            account_fingerprint=fp,
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()
    expired_conn_id = expired_conn.id
    existing_acc_id = existing_acc.id

    async def provider_oauth_during_suspension(_code: str):
        await session.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return ConnectionData(
            external_id="pluggy-new-takeover",
            institution_name="Itaú",
            credentials={"item_id": "item-new", "connector_id": "201"},
            accounts=[
                AccountData(
                    external_id="acc-new-1",
                    account_fingerprint=fp,
                    masked_number="6655",
                    name="Joint Checking",
                    type="checking",
                    balance=Decimal("1200.00"),
                    currency="BRL",
                    reserved_balances=[
                        ReservedBalanceData(
                            external_id="res-1",
                            name="Cofrinho",
                            currency="BRL",
                            amount=Decimal("250.00"),
                        )
                    ],
                )
            ],
        )

    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(
        side_effect=provider_oauth_during_suspension
    )
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    with patch(
        "app.services.connection_service.get_provider", return_value=mock_provider
    ):
        resp = await client.post(
            "/api/connections/oauth/callback",
            headers=auth_headers,
            json={"code": "auth-code-1", "provider": "pluggy"},
        )

    assert resp.status_code == 403
    session.expunge_all()
    acc_after = await session.get(Account, existing_acc_id)
    assert acc_after is not None
    assert acc_after.connection_id == expired_conn_id
    reserved_after = (
        await session.execute(
            select(AccountReservedBalance).where(
                AccountReservedBalance.account_id == existing_acc_id
            )
        )
    ).scalars().all()
    assert reserved_after == []
    conns_after = (
        await session.execute(
            select(BankConnection).where(BankConnection.workspace_id == ws_id)
        )
    ).scalars().all()
    assert [c.id for c in conns_after] == [expired_conn_id]


@pytest.mark.asyncio
async def test_manual_only_pluggy_reads_available_data_and_retries_without_duplicates(
    client, auth_headers, session, test_connection, monkeypatch,
):
    from decimal import Decimal

    from sqlalchemy import select

    from app.core.app_clock import app_today
    from app.models.transaction import Transaction
    from app.providers.base import AccountData, TransactionData
    from app.providers.pluggy import PluggyProvider

    monkeypatch.setattr(get_settings(), "bank_sync_automatic_enabled", False)
    monkeypatch.setattr(get_settings(), "pluggy_item_refresh_enabled", False)
    test_connection.provider = "pluggy"
    test_connection.credentials = {"item_id": "fixture-item"}
    test_connection.last_sync_at = None
    await session.commit()
    connection_id = test_connection.id

    provider = PluggyProvider()
    account = AccountData("fixture-account", "Checking", "checking", Decimal("90"), "BRL")
    transaction = TransactionData(
        "fixture-debit", "Example debit", Decimal("10"), app_today(), "debit", "BRL",
    )
    get_transactions = AsyncMock(side_effect=[
        ProviderRateLimited("Try again"), [transaction], [transaction],
    ])
    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch.object(provider, "get_accounts", AsyncMock(return_value=[account])),
        patch.object(provider, "get_holdings", AsyncMock(return_value=[])),
        patch.object(provider, "get_institution_logo", AsyncMock(return_value=None)),
        patch.object(provider, "get_transactions", get_transactions),
        patch.object(provider, "_headers", AsyncMock()) as headers_for_refresh,
    ):
        path = f"/api/connections/{connection_id}/sync"
        limited = await client.post(path, headers=auth_headers)
        assert limited.status_code == 200, limited.text
        assert limited.json()["last_sync_at"] is None
        for _ in range(2):
            synced = await client.post(path, headers=auth_headers)
            assert synced.status_code == 200, synced.text
            assert synced.json()["sync_outcome"] == "refreshed"
            assert synced.json()["last_sync_at"] is not None

    headers_for_refresh.assert_not_called()
    get_transactions.assert_awaited()
    rows = await session.scalars(select(Transaction).where(Transaction.external_id == "fixture-debit"))
    row = rows.one()
    assert row.amount == Decimal("10")
