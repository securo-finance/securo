"""A member of a shared workspace connects banks under their own provider account (ADR 0118).

Two people share one workspace. `test_user` stays on the workspace's client and
`partner` has their own; every connection keeps the client it was made with,
whoever acts on it.
"""

import secrets
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import delete, func, select, update

from app.agents.services.crypto import _fernet
from app.core.auth import get_jwt_strategy
from app.core.config import get_settings
from app.models.account import Account
from app.models.bank_connection import DISCONNECTED_STATUS, BankConnection
from app.models.member_provider_credential import MemberProviderCredential
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.providers import get_provider as real_get_provider
from app.providers.base import AccountData, ConnectionData
from app.providers.pluggy import PluggyProvider
from app.services import (
    connection_service,
    pluggy_webhook_service,
    provider_settings,
    user_removal_service,
    workspace_service,
)
from app.services.provider_settings import ProviderAccountChangeError

pytestmark = pytest.mark.asyncio


#: What a connection under the partner's own client remembers of it.
PARTNERS = provider_settings.account_hash("partner-client")


def _values(client_id, client_secret="a-secret"):
    return {"pluggy_client_id": client_id, "pluggy_client_secret": client_secret}


@pytest.fixture(autouse=True)
def instance_client(monkeypatch):
    """A key that can store secrets, set before anything is encrypted or signed."""
    monkeypatch.setattr(get_settings(), "secret_key", SecretStr(secrets.token_hex(32)))
    monkeypatch.setattr(get_settings(), "pluggy_client_id", "instance-client")
    monkeypatch.setattr(get_settings(), "pluggy_client_secret", SecretStr("instance-secret"))
    _fernet.cache_clear()
    yield
    _fernet.cache_clear()


@pytest_asyncio.fixture
async def partner(session, test_workspace):
    user = User(
        email="partner@example.com",
        hashed_password="x",
        is_active=True,
        is_superuser=False,
        is_verified=True,
        preferences={"currency_display": "USD"},
    )
    session.add(user)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=test_workspace.id, user_id=user.id, role="editor"))
    await session.commit()
    return user


@pytest_asyncio.fixture
async def partner_client(session, test_workspace, partner):
    await provider_settings.set_member_credentials(
        session, "pluggy", test_workspace.id, partner.id, _values("partner-client")
    )


async def _connection(
    session, workspace, user, *, own, external_id="item-1", client="partner-client", **fields
):
    connection = BankConnection(
        user_id=user.id,
        workspace_id=workspace.id,
        provider="pluggy",
        external_id=external_id,
        institution_name=fields.pop("institution_name", "Banco"),
        credentials={"item_id": external_id},
        member_account_hash=provider_settings.account_hash(client) if own else None,
        **fields,
    )
    session.add(connection)
    await session.commit()
    return connection


async def _headers(user, workspace):
    token = await get_jwt_strategy().write_token(user)
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": str(workspace.id)}


def _url(workspace_id, user_id):
    return f"/api/admin/provider-settings/pluggy/workspaces/{workspace_id}/members/{user_id}"


@pytest.fixture
def built():
    """Client id of every Pluggy provider built, none of which reaches Pluggy."""
    clients: list[str] = []

    def recording(name, settings=None):
        provider = real_get_provider(name, settings=settings)
        if isinstance(provider, PluggyProvider):
            clients.append(provider.settings.pluggy_client_id)
        return provider

    async def no_network(self):
        raise RuntimeError("reached")

    with (
        patch.object(connection_service, "get_provider", recording),
        patch.object(pluggy_webhook_service, "get_provider", recording),
        patch.object(PluggyProvider, "_ensure_api_key", no_network),
    ):
        yield clients


def _bank(accounts=()):
    async def callback(self, code):
        return ConnectionData(
            external_id=code,
            institution_name="Banco",
            credentials={"item_id": code},
            accounts=list(accounts),
        )

    return patch.object(PluggyProvider, "handle_oauth_callback", callback)


async def _connect(session, workspace_id, user_id, code, **kwargs):
    async def no_holdings(self, credentials):
        return []

    with patch.object(PluggyProvider, "get_holdings", no_holdings):
        return await connection_service.handle_oauth_callback(
            session, workspace_id, user_id, code, provider_name="pluggy", **kwargs
        )


# --- Whose account ------------------------------------------------------------


async def test_new_connections_go_member_then_workspace_then_instance(
    session, test_user, test_workspace, partner, partner_client
):
    async def client_of(*args):
        return (await provider_settings.resolve_settings(session, *args)).pluggy_client_id

    assert await client_of(test_workspace.id, partner.id) == "partner-client"
    assert await client_of(test_workspace.id, test_user.id) == "instance-client"
    assert await client_of(test_workspace.id) == "instance-client"

    await provider_settings.set_workspace_credentials(
        session, "pluggy", test_workspace.id, _values("workspace-client")
    )
    assert await client_of(test_workspace.id, partner.id) == "partner-client"
    assert await client_of(test_workspace.id, test_user.id) == "workspace-client"


async def test_a_members_client_stays_in_the_workspace_it_was_set_in(
    session, partner, partner_client, test_user
):
    from app.models.workspace import Workspace

    other = Workspace(name="Other", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=other.id, user_id=partner.id, role="editor"))
    await session.commit()
    settings = await provider_settings.resolve_settings(session, other.id, partner.id)
    assert settings.pluggy_client_id == "instance-client"


async def test_routes_that_make_a_connection_use_the_callers_client(
    client, auth_headers, test_workspace, partner, partner_client, built
):
    async def make(headers):
        built.clear()
        await client.post("/api/connections/connect-token", headers=headers, json={"provider": "pluggy"})
        await client.get("/api/connections/pluggy/institutions", headers=headers)
        with pytest.raises(Exception):
            await client.post("/api/connections/oauth/url", headers=headers, json={"provider": "pluggy"})
        await client.post(
            "/api/connections/oauth/callback", headers=headers, json={"code": "item-2", "provider": "pluggy"}
        )
        assert len(built) >= 4
        return set(built)

    assert await make(await _headers(partner, test_workspace)) == {"partner-client"}
    assert await make({**auth_headers, "X-Workspace-Id": str(test_workspace.id)}) == {"instance-client"}


@pytest.mark.parametrize("own, expected", [(True, "partner-client"), (False, "instance-client")])
async def test_routes_on_a_connection_use_its_client_whoever_calls(
    client, auth_headers, session, test_workspace, partner, partner_client, built, own, expected
):
    connection = await _connection(session, test_workspace, partner, own=own)
    connection_id = connection.id
    for headers in (
        await _headers(partner, test_workspace),
        {**auth_headers, "X-Workspace-Id": str(test_workspace.id)},
    ):
        built.clear()
        await client.post(f"/api/connections/{connection_id}/reconnect-token", headers=headers)
        await client.post(f"/api/connections/{connection_id}/oauth/reauth-url", headers=headers)
        await client.post(
            "/api/connections/oauth/callback",
            headers=headers,
            json={"code": "item-1", "reconnect_connection_id": str(connection_id)},
        )
        await client.post(f"/api/connections/{connection_id}/sync", headers=headers)
        assert len(built) >= 4
        assert set(built) == {expected}


async def test_holdings_trades_and_the_webhook_use_the_connections_client(
    session, test_workspace, partner, partner_client, built
):
    connection = await _connection(session, test_workspace, partner, own=True)
    await connection_service._fetch_holdings(session, connection, connection.credentials)
    connection.settings = {connection_service._HOLDING_TRADES: {}}
    await session.commit()
    await session.refresh(connection)
    await connection_service._sync_holdings(
        session, partner.id, connection, connection.credentials, holdings=[]
    )
    with pytest.raises(RuntimeError, match="reached"):
        await pluggy_webhook_service.refresh_item_status(session, connection.id, "item/deleted")
    assert len(built) >= 3
    assert set(built) == {"partner-client"}


async def test_the_picker_answers_for_the_member(
    client, auth_headers, test_workspace, partner, partner_client, monkeypatch
):
    monkeypatch.setattr(get_settings(), "pluggy_client_id", "")
    monkeypatch.setattr(get_settings(), "pluggy_client_secret", SecretStr(""))

    async def configured(headers):
        response = await client.get("/api/connections/providers", headers=headers)
        return next(p for p in response.json()["providers"] if p["name"] == "pluggy")["configured"]

    assert await configured(await _headers(partner, test_workspace)) is True
    assert await configured({**auth_headers, "X-Workspace-Id": str(test_workspace.id)}) is False


@pytest.mark.parametrize("damage", ["unreadable", "partial", "missing"])
async def test_a_members_connection_never_falls_back(
    session, test_workspace, partner, partner_client, damage
):
    connection = await _connection(session, test_workspace, partner, own=True)
    if damage == "unreadable":
        await session.execute(update(MemberProviderCredential).values(value="not-a-token"))
    elif damage == "partial":
        await session.execute(
            delete(MemberProviderCredential).where(MemberProviderCredential.key == "pluggy_client_secret")
        )
    else:
        await session.execute(delete(MemberProviderCredential))
    await session.commit()

    settings = await provider_settings.resolve_connection_settings(session, connection)
    assert settings.pluggy_client_secret.get_secret_value() == ""
    assert settings.pluggy_client_id in ("", "partner-client")
    with pytest.raises(ValueError):
        real_get_provider("pluggy", settings=settings)


async def test_a_members_unreadable_client_blocks_their_new_connections(
    session, test_workspace, partner, partner_client
):
    await session.execute(update(MemberProviderCredential).values(value="not-a-token"))
    await session.commit()
    settings = await provider_settings.resolve_settings(session, test_workspace.id, partner.id)
    assert settings.pluggy_client_id == ""


# --- Connecting ---------------------------------------------------------------


async def test_a_new_connection_records_whose_account_it_was_made_under(
    session, test_user, test_workspace, partner, partner_client
):
    with _bank():
        theirs = await _connect(session, test_workspace.id, partner.id, "item-partner")
        shared = await _connect(session, test_workspace.id, test_user.id, "item-shared")
    assert (theirs.user_id, theirs.member_account_hash) == (partner.id, PARTNERS)
    assert (shared.user_id, shared.member_account_hash) == (test_user.id, None)


async def test_a_bank_connected_before_the_member_had_a_client_stays_where_it_is(
    session, test_workspace, partner
):
    before = await _connection(session, test_workspace, partner, own=False)
    await provider_settings.set_member_credentials(
        session, "pluggy", test_workspace.id, partner.id, _values("partner-client")
    )
    settings = await provider_settings.resolve_connection_settings(session, before)
    assert settings.pluggy_client_id == "instance-client"
    # Reconnecting it from its own button keeps it there too.
    with _bank():
        after = await _connect(
            session, test_workspace.id, partner.id, "item-1", reconnect_connection_id=before.id
        )
    assert after.id == before.id
    assert after.member_account_hash is None


def _account_row(workspace, connection, **identity):
    return Account(
        user_id=connection.user_id, workspace_id=workspace.id, connection_id=connection.id,
        external_id="acc-1", name="Checking", type="checking", balance=0, currency="BRL", **identity,
    )


def _same_account(**identity):
    """The account as another item reports it: a new id, the same identity."""
    return AccountData(
        external_id="acc-1b", name="Checking", type="checking", balance=Decimal(0), currency="BRL",
        **identity,
    )


async def test_someone_else_reconnecting_a_members_bank_leaves_it_under_their_client(
    session, test_user, test_workspace, partner, partner_client
):
    connection = await _connection(session, test_workspace, partner, own=True)
    with _bank():
        after = await _connect(
            session, test_workspace.id, test_user.id, "item-1",
            reconnect_connection_id=connection.id,
        )
    assert (after.id, after.user_id) == (connection.id, partner.id)
    assert after.member_account_hash == PARTNERS


async def test_a_disconnected_bank_connected_again_moves_to_the_members_client(
    session, test_workspace, partner
):
    """How a bank moves with Pluggy, which identifies an account by its fingerprint:
    disconnect it keeping the accounts, then connect it again."""
    before = await _connection(session, test_workspace, partner, own=False)
    row = _account_row(test_workspace, before, account_fingerprint="fp-1")
    session.add(row)
    await session.commit()
    before_id, account_id = before.id, row.id
    await provider_settings.set_member_credentials(
        session, "pluggy", test_workspace.id, partner.id, _values("partner-client")
    )
    await connection_service.delete_connection(
        session, before_id, test_workspace.id, keep_accounts=True
    )
    with _bank([_same_account(account_fingerprint="fp-1")]):
        after = await _connect(session, test_workspace.id, partner.id, "item-2")
    assert after.id != before_id
    assert after.member_account_hash == PARTNERS
    accounts = (await session.execute(select(Account.id, Account.connection_id))).all()
    assert [tuple(a) for a in accounts] == [(account_id, after.id)]


async def test_a_disconnected_bank_lets_its_member_change_client(
    client, session, test_workspace, partner, partner_client
):
    """It remembers its own, so it is never looked for under the new one, and
    the bank connected again takes its accounts over with their history."""
    workspace_id, partner_id = test_workspace.id, partner.id
    old = await _connection(session, test_workspace, partner, own=True)
    row = _account_row(test_workspace, old, account_fingerprint="fp-1")
    session.add(row)
    await session.commit()
    old_id, account_id = old.id, row.id
    headers = await _headers(partner, test_workspace)

    async def set_client(name):
        await provider_settings.set_member_credentials(
            session, "pluggy", workspace_id, partner_id, _values(name)
        )

    async def client_of_old():
        connection = await session.get(BankConnection, old_id, populate_existing=True)
        settings = await provider_settings.resolve_connection_settings(session, connection)
        return settings.pluggy_client_id

    with pytest.raises(ProviderAccountChangeError):
        await set_client("new-client")
    await connection_service.delete_connection(session, old_id, workspace_id, keep_accounts=True)

    await set_client("new-client")
    assert await client_of_old() == ""
    refused = await client.post(f"/api/connections/{old_id}/reconnect-token", headers=headers)
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "connection_account_lost"
    # Nothing is under the new one yet, so it can go again.
    await provider_settings.remove_member_credentials(session, "pluggy", workspace_id, partner_id)
    assert await client_of_old() == ""

    # Back to the one it was connected with, it can be reconnected.
    await set_client("partner-client")
    assert await client_of_old() == "partner-client"

    await set_client("new-client")
    with _bank([_same_account(account_fingerprint="fp-1")]):
        new = await _connect(session, workspace_id, partner_id, "item-2")
    assert new.member_account_hash == provider_settings.account_hash("new-client")
    accounts = (await session.execute(select(Account.id, Account.connection_id))).all()
    assert [tuple(a) for a in accounts] == [(account_id, new.id)]


async def test_someone_who_comes_back_with_another_client_is_not_held_by_the_old_one(
    session, test_workspace, partner, partner_client
):
    workspace_id, partner_id = test_workspace.id, partner.id
    old = await _connection(session, test_workspace, partner, own=True)
    old_id = old.id
    await connection_service.delete_connection(session, old_id, workspace_id, keep_accounts=True)
    await workspace_service.remove_member(session, workspace_id, partner_id)
    session.add(WorkspaceMember(workspace_id=workspace_id, user_id=partner_id, role="editor"))
    await session.commit()

    await provider_settings.set_member_credentials(
        session, "pluggy", workspace_id, partner_id, _values("new-client")
    )
    old = await session.get(BankConnection, old_id, populate_existing=True)
    settings = await provider_settings.resolve_connection_settings(session, old)
    assert settings.pluggy_client_id == ""
    await provider_settings.set_member_credentials(
        session, "pluggy", workspace_id, partner_id, _values("newer-client")
    )
    await provider_settings.remove_member_credentials(session, "pluggy", workspace_id, partner_id)


async def test_a_client_that_replaces_an_unreadable_one_is_not_used_for_its_banks(
    client, session, test_workspace, partner, partner_client
):
    """Another client may be typed in by mistake: the banks stay unavailable
    rather than be looked for where they don't exist."""
    workspace_id, partner_id = test_workspace.id, partner.id
    connection = await _connection(session, test_workspace, partner, own=True)
    connection_id, headers = connection.id, await _headers(partner, test_workspace)
    await session.execute(update(MemberProviderCredential).values(value="not-a-token"))
    await session.commit()

    async def set_client(name):
        await provider_settings.set_member_credentials(
            session, "pluggy", workspace_id, partner_id, _values(name)
        )
        bank = await session.get(BankConnection, connection_id, populate_existing=True)
        return (await provider_settings.resolve_connection_settings(session, bank)).pluggy_client_id

    assert await set_client("new-client") == ""
    synced = await client.post(f"/api/connections/{connection_id}/sync", headers=headers)
    assert synced.status_code == 409
    assert synced.json()["detail"]["code"] == "connection_account_lost"
    bank = await session.get(BankConnection, connection_id, populate_existing=True)
    assert bank.status == "active"
    # No bank lives under the new one, so the right one can take its place.
    assert await set_client("partner-client") == "partner-client"
    with pytest.raises(ProviderAccountChangeError):
        await set_client("new-client")


async def test_a_connection_that_takes_a_new_item_follows_its_account(
    session, test_workspace, partner
):
    """A provider with session-stable account ids reuses the matching connection
    for the new item (#1224), which lives under the member's client."""
    before = await _connection(session, test_workspace, partner, own=False)
    session.add(_account_row(test_workspace, before, stable_external_id="stable-1"))
    await session.commit()
    before_id = before.id
    await provider_settings.set_member_credentials(
        session, "pluggy", test_workspace.id, partner.id, _values("partner-client")
    )
    with _bank([_same_account(stable_external_id="stable-1")]):
        after = await _connect(session, test_workspace.id, partner.id, "item-2")
    assert (after.id, after.external_id, after.member_account_hash) == (before_id, "item-2", PARTNERS)


@pytest.mark.parametrize("reconnect", [False, True])
async def test_a_client_changed_while_connecting_is_refused(
    session, test_workspace, partner, partner_client, reconnect
):
    workspace_id, partner_id = test_workspace.id, partner.id
    kwargs = {}
    if reconnect:
        existing = await _connection(session, test_workspace, partner, own=True)
        kwargs["reconnect_connection_id"] = existing.id

    async def callback(self, code):
        # What an unreadable value lets an admin do, with or without connections.
        await session.execute(
            update(MemberProviderCredential)
            .where(MemberProviderCredential.key == "pluggy_client_id")
            .values(value=provider_settings.encrypt("moved-client"))
        )
        await session.commit()
        return ConnectionData(
            external_id=code, institution_name="Banco", credentials={"item_id": code}, accounts=[]
        )

    with patch.object(PluggyProvider, "handle_oauth_callback", callback):
        with pytest.raises(ProviderAccountChangeError):
            await _connect(session, workspace_id, partner_id, "item-9", **kwargs)
    await session.rollback()
    saved = await session.scalar(
        select(func.count()).select_from(BankConnection).where(BankConnection.external_id == "item-9")
    )
    assert saved == 0


# --- Changing a member's client -------------------------------------------------


async def test_a_member_with_connections_keeps_their_client(
    client, admin_auth_headers, session, test_workspace, partner, partner_client
):
    await _connection(session, test_workspace, partner, own=True)
    url = _url(test_workspace.id, partner.id)

    moved = await client.put(url, headers=admin_auth_headers, json={"values": _values("other-client")})
    assert (moved.status_code, moved.json()["detail"]) == (409, "provider_account_change")
    removed = await client.delete(url, headers=admin_auth_headers)
    assert (removed.status_code, removed.json()["detail"]) == (409, "provider_account_change")

    rotated = await client.put(
        url, headers=admin_auth_headers, json={"values": _values("partner-client", "new-secret")}
    )
    assert rotated.status_code == 204
    settings = await provider_settings.resolve_settings(session, test_workspace.id, partner.id)
    assert settings.pluggy_client_secret.get_secret_value() == "new-secret"


async def test_a_members_other_connections_do_not_hold_their_client(
    client, admin_auth_headers, session, test_user, test_workspace, partner, partner_client
):
    """Only what lives under the member's client keeps it: not their banks under
    the workspace's, nor somebody else's."""
    await _connection(session, test_workspace, partner, own=False)
    await _connection(session, test_workspace, test_user, own=True, external_id="item-2")
    url = _url(test_workspace.id, partner.id)
    response = await client.put(url, headers=admin_auth_headers, json={"values": _values("other-client")})
    assert response.status_code == 204
    assert (await client.delete(url, headers=admin_auth_headers)).status_code == 204
    settings = await provider_settings.resolve_settings(session, test_workspace.id, partner.id)
    assert settings.pluggy_client_id == "instance-client"


async def test_an_unreadable_member_client_stays_replaceable(
    session, test_workspace, partner, partner_client
):
    await _connection(session, test_workspace, partner, own=True)
    await session.execute(update(MemberProviderCredential).values(value="not-a-token"))
    await session.commit()
    await provider_settings.set_member_credentials(
        session, "pluggy", test_workspace.id, partner.id, _values("partner-client")
    )
    settings = await provider_settings.resolve_settings(session, test_workspace.id, partner.id)
    assert settings.pluggy_client_id == "partner-client"


async def test_connections_under_a_members_client_do_not_hold_the_others(
    session, test_workspace, partner, partner_client
):
    """The workspace's and the instance's client can change: nothing lives under them."""
    await _connection(session, test_workspace, partner, own=True)
    await provider_settings.update_provider(session, "pluggy", _values("new-instance"))
    await provider_settings.set_workspace_credentials(
        session, "pluggy", test_workspace.id, _values("workspace-client")
    )
    await provider_settings.remove_workspace_credentials(session, "pluggy", test_workspace.id)

    await _connection(session, test_workspace, partner, own=False, external_id="item-2")
    with pytest.raises(ProviderAccountChangeError):
        await provider_settings.set_workspace_credentials(
            session, "pluggy", test_workspace.id, _values("workspace-client")
        )
    with pytest.raises(ProviderAccountChangeError):
        await provider_settings.update_provider(session, "pluggy", _values("another-instance"))


async def test_member_client_changes_take_the_provider_lock_first(
    session, test_workspace, partner, monkeypatch
):
    events = []
    real_lock = provider_settings.lock_provider_accounts

    async def lock(session, provider):
        events.append("lock")
        await real_lock(session, provider)

    monkeypatch.setattr(provider_settings, "lock_provider_accounts", lock)
    for name in ("execute", "scalar", "scalars", "get"):
        real = getattr(session, name)

        def recording(*args, _real=real, **kwargs):
            events.append("read")
            return _real(*args, **kwargs)

        monkeypatch.setattr(session, name, recording)

    workspace_id, partner_id = test_workspace.id, partner.id
    for change in (
        provider_settings.set_member_credentials(
            session, "pluggy", workspace_id, partner_id, _values("partner-client")
        ),
        provider_settings.remove_member_credentials(session, "pluggy", workspace_id, partner_id),
        workspace_service.remove_member(session, workspace_id, partner_id),
    ):
        events.clear()
        await change
        assert events[0] == "lock", events


# --- The admin routes -----------------------------------------------------------


async def test_the_list_shows_each_members_client_and_never_a_value(
    client, admin_auth_headers, session, test_user, test_workspace, partner, partner_client
):
    await _connection(session, test_workspace, partner, own=True)
    await _connection(session, test_workspace, partner, own=False, external_id="item-2")
    # Disconnected, it holds the member to nothing.
    await _connection(
        session, test_workspace, partner, own=True, external_id="item-3", status=DISCONNECTED_STATUS
    )
    response = await client.get(
        "/api/admin/provider-settings/pluggy/workspaces", headers=admin_auth_headers
    )
    assert response.status_code == 200
    row = next(w for w in response.json() if w["workspace_id"] == str(test_workspace.id))
    assert row["connections"] == 1
    assert row["has_credentials"] is False
    assert row["members"] == [
        {
            "user_id": str(partner.id), "email": "partner@example.com",
            "connections": 1, "has_credentials": True, "invalid": False,
        },
        {
            "user_id": str(test_user.id), "email": test_user.email,
            "connections": 0, "has_credentials": False, "invalid": False,
        },
    ]
    assert "partner-client" not in response.text and "a-secret" not in response.text
    stored = (await session.scalars(select(MemberProviderCredential.value))).all()
    assert stored and not {"partner-client", "a-secret"} & set(stored)

    await session.execute(update(MemberProviderCredential).values(value="not-a-token"))
    await session.commit()
    response = await client.get(
        "/api/admin/provider-settings/pluggy/workspaces", headers=admin_auth_headers
    )
    row = next(w for w in response.json() if w["workspace_id"] == str(test_workspace.id))
    assert row["members"][0]["invalid"] is True


async def test_the_list_says_when_someone_manages_the_workspace_from_outside(
    client, admin_auth_headers, session, test_workspace, partner
):
    """Not when it is one of its members, as whoever created it usually is."""

    async def has_manager():
        listing = await client.get(
            "/api/admin/provider-settings/pluggy/workspaces", headers=admin_auth_headers
        )
        return next(
            w["has_manager"] for w in listing.json() if w["workspace_id"] == str(test_workspace.id)
        )

    assert await has_manager() is False
    test_workspace.managed_by_user_id = partner.id
    await session.commit()
    assert await has_manager() is False
    await session.execute(delete(WorkspaceMember).where(WorkspaceMember.user_id == partner.id))
    await session.commit()
    assert await has_manager() is True


async def test_a_member_sees_how_their_own_client_stands(
    client, session, test_workspace, partner, monkeypatch
):
    headers = await _headers(partner, test_workspace)

    async def mine():
        response = await client.get("/api/own-provider-credentials", headers=headers)
        assert response.status_code == 200
        return response.json()

    nothing = {
        "provider": "pluggy", "fields": ["pluggy_client_id", "pluggy_client_secret"],
        "has_credentials": False, "invalid": False,
        "shared_available": True, "can_store_secrets": True,
    }
    assert await mine() == [nothing]

    body = {"values": _values("partner-client")}
    saved = await client.put("/api/own-provider-credentials/pluggy", json=body, headers=headers)
    assert saved.status_code == 204
    assert await mine() == [{**nothing, "has_credentials": True}]

    # An ID without its secret connects nothing.
    monkeypatch.setattr(get_settings(), "pluggy_client_secret", None)
    assert (await mine())[0]["shared_available"] is False
    await session.execute(update(MemberProviderCredential).values(value="not-a-token"))
    await session.commit()
    assert (await mine())[0]["invalid"] is True


async def test_a_member_keeps_a_client_their_banks_live_under(
    client, session, test_workspace, partner, partner_client
):
    await _connection(session, test_workspace, partner, own=True)
    url, headers = "/api/own-provider-credentials/pluggy", await _headers(partner, test_workspace)
    for request in (client.put(url, json={"values": _values("other")}, headers=headers), client.delete(url, headers=headers)):
        refused = await request
        assert (refused.status_code, refused.json()["detail"]) == (409, "provider_account_change")
    # A new secret for the same client is fine, and an unknown provider isn't there.
    rotated = {"values": _values("partner-client", "new-secret")}
    assert (await client.put(url, json=rotated, headers=headers)).status_code == 204
    unknown = await client.put("/api/own-provider-credentials/simplefin", json=rotated, headers=headers)
    assert unknown.status_code == 404


async def test_member_routes_are_for_admins_and_real_members(
    client, admin_auth_headers, auth_headers, session, test_workspace, partner, test_superuser, monkeypatch
):
    url = _url(test_workspace.id, partner.id)
    body = {"values": _values("partner-client", "do-not-echo")}
    assert (await client.put(url, headers=auth_headers, json=body)).status_code == 403
    assert (await client.delete(url, headers=auth_headers)).status_code == 403
    # Not a member, no such workspace, no such provider.
    outsider = _url(test_workspace.id, test_superuser.id)
    nowhere = _url(uuid.uuid4(), partner.id)
    for wrong in (outsider, nowhere, url.replace("pluggy", "simplefin")):
        assert (await client.put(wrong, headers=admin_auth_headers, json=body)).status_code == 404
        assert (await client.delete(wrong, headers=admin_auth_headers)).status_code == 404
    partial = {"values": {"pluggy_client_secret": "do-not-echo"}}
    response = await client.put(url, headers=admin_auth_headers, json=partial)
    assert response.status_code == 400
    assert "do-not-echo" not in response.text

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    assert (await client.put(url, headers=admin_auth_headers, json=body)).status_code == 403
    assert (await client.delete(url, headers=admin_auth_headers)).status_code == 403
    assert await session.scalar(select(func.count()).select_from(MemberProviderCredential)) == 0


# --- A member who leaves ----------------------------------------------------------


async def test_a_member_is_not_removed_while_banks_sync_under_their_client(
    client, auth_headers, session, test_workspace, partner, partner_client
):
    connection = await _connection(
        session, test_workspace, partner, own=True, institution_name="Nubank"
    )
    url = f"/api/workspaces/{test_workspace.id}/members/{partner.id}"
    refused = await client.delete(url, headers=auth_headers)
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "member_bank_connections"
    assert refused.json()["detail"]["banks"] == "Nubank"

    # Any writer can disconnect it, keeping the accounts; then the member can go.
    disconnected = await client.delete(
        f"/api/connections/{connection.id}",
        headers={**auth_headers, "X-Workspace-Id": str(test_workspace.id)},
    )
    assert disconnected.status_code == 204
    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    assert await session.scalar(select(func.count()).select_from(MemberProviderCredential)) == 0


async def test_a_member_under_the_workspace_client_leaves_as_before(
    session, test_workspace, partner, partner_client
):
    connection = await _connection(session, test_workspace, partner, own=False)
    await workspace_service.remove_member(session, test_workspace.id, partner.id)
    await session.commit()
    await session.refresh(connection)
    assert connection.status == "active"


async def test_the_sole_owner_is_told_so_before_anything_else(session, test_user, test_workspace):
    await _connection(session, test_workspace, test_user, own=True)
    with pytest.raises(HTTPException) as refused:
        await workspace_service.remove_member(session, test_workspace.id, test_user.id)
    assert refused.value.detail == "Cannot remove the sole owner"


async def test_deleting_a_person_disconnects_only_the_banks_under_their_client(
    session, test_workspace, partner, partner_client
):
    own = await _connection(session, test_workspace, partner, own=True)
    shared = await _connection(session, test_workspace, partner, own=False, external_id="item-2")
    session.add(
        Account(
            user_id=partner.id, workspace_id=test_workspace.id, connection_id=own.id,
            external_id="acc-1", name="Checking", type="checking", balance=0, currency="BRL",
        )
    )
    await session.commit()
    own_id = own.id

    await user_removal_service.remove_user(session, partner)

    await session.refresh(own)
    await session.refresh(shared)
    assert (own.status, own.credentials) == (DISCONNECTED_STATUS, None)
    assert shared.status == "active" and shared.credentials
    assert await session.scalar(select(Account.connection_id).where(Account.external_id == "acc-1")) == own_id
    assert await session.scalar(select(func.count()).select_from(MemberProviderCredential)) == 0
