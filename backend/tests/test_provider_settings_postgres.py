"""Changes to a provider's account run one at a time (ADR 0058).

Each path takes the per-provider lock before it reads, so a change made in
another transaction is either already committed or still to come, never in
between.
"""

import asyncio
import secrets
import uuid

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.agents.services.crypto import _fernet
from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import (
    account_closing_service,
    admin_service,
    provider_settings,
    workspace_service,
)

pytestmark = pytest.mark.asyncio

OWN = {"pluggy_client_id": "own-client", "pluggy_client_secret": "own-secret"}


@pytest.fixture(autouse=True)
def instance_client(monkeypatch):
    monkeypatch.setattr(get_settings(), "secret_key", SecretStr(secrets.token_hex(32)))
    monkeypatch.setattr(get_settings(), "pluggy_client_id", "instance-client")
    monkeypatch.setattr(get_settings(), "pluggy_client_secret", SecretStr("instance-secret"))
    _fernet.cache_clear()
    yield
    _fernet.cache_clear()


async def _workspace(sessions) -> uuid.UUID:
    async with sessions() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x")
        session.add(user)
        await session.flush()
        workspace = Workspace(name="Mom", created_by_user_id=user.id)
        session.add(workspace)
        await session.commit()
        return workspace.id


async def _member(sessions, workspace_id) -> uuid.UUID:
    async with sessions() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x")
        session.add(user)
        await session.flush()
        session.add(WorkspaceMember(workspace_id=workspace_id, user_id=user.id, role="editor"))
        await session.commit()
        return user.id


async def _delete_person(session, workspace_id, user_id) -> None:
    admin = (await session.get(Workspace, workspace_id)).created_by_user_id
    assert await admin_service.delete_user(session, user_id, admin, reason="left")


async def _close_account(session, _workspace_id, user_id) -> None:
    """The operator's way of deleting a person, on the day their account closes."""
    (await session.get(User, user_id)).closing_on = app_today()
    await session.commit()
    await account_closing_service.close(session, user_id, reason="left")


async def _waits_for_the_lock(sessions, change) -> None:
    """`change` blocks while another transaction holds the lock, and runs once it ends."""
    async with sessions() as holder:
        await provider_settings.lock_provider_accounts(holder, "pluggy")
        task = asyncio.create_task(change())
        await asyncio.sleep(0.5)
        assert not task.done(), "ran without waiting for the lock"
        await holder.commit()
    await asyncio.wait_for(task, timeout=10)


@pytest.mark.parametrize("path", ["set", "remove", "instance", "connect"])
async def test_each_account_change_waits_for_the_provider_lock(postgres_sessions, path):
    workspace_id = await _workspace(postgres_sessions)
    if path == "remove":
        async with postgres_sessions() as session:
            await provider_settings.set_workspace_credentials(session, "pluggy", workspace_id, OWN)

    async def change():
        async with postgres_sessions() as session:
            if path == "set":
                await provider_settings.set_workspace_credentials(session, "pluggy", workspace_id, OWN)
            elif path == "remove":
                await provider_settings.remove_workspace_credentials(session, "pluggy", workspace_id)
            elif path == "instance":
                await provider_settings.update_provider(
                    session, "pluggy", {"pluggy_client_id": "other-client"}
                )
            else:
                used = await provider_settings.resolve_settings(session, workspace_id)
                await provider_settings.ensure_account_unchanged(session, "pluggy", workspace_id, used)
                await session.commit()

    await _waits_for_the_lock(postgres_sessions, change)


@pytest.mark.parametrize("path", ["set", "remove", "leave", "delete", "connect"])
async def test_each_member_account_change_waits_for_the_provider_lock(postgres_sessions, path):
    workspace_id = await _workspace(postgres_sessions)
    user_id = await _member(postgres_sessions, workspace_id)
    if path in ("remove", "connect"):
        async with postgres_sessions() as session:
            await provider_settings.set_member_credentials(session, "pluggy", workspace_id, user_id, OWN)

    async def change():
        async with postgres_sessions() as session:
            if path == "set":
                await provider_settings.set_member_credentials(
                    session, "pluggy", workspace_id, user_id, OWN
                )
            elif path == "remove":
                await provider_settings.remove_member_credentials(
                    session, "pluggy", workspace_id, user_id
                )
            elif path == "leave":
                await workspace_service.remove_member(session, workspace_id, user_id)
                await session.commit()
            elif path == "delete":
                await _delete_person(session, workspace_id, user_id)
            else:
                used = await provider_settings.resolve_settings(session, workspace_id, user_id)
                assert await provider_settings.ensure_account_unchanged(
                    session, "pluggy", workspace_id, used, user_id=user_id
                )
                await session.commit()

    await _waits_for_the_lock(postgres_sessions, change)


async def test_a_member_leaving_while_their_bank_connects_is_never_half_done(postgres_sessions):
    """The connection holds the lock until it commits, so the removal sees it and refuses."""
    workspace_id = await _workspace(postgres_sessions)
    user_id = await _member(postgres_sessions, workspace_id)
    async with postgres_sessions() as session:
        await provider_settings.set_member_credentials(session, "pluggy", workspace_id, user_id, OWN)

    async def leave():
        async with postgres_sessions() as session:
            await workspace_service.remove_member(session, workspace_id, user_id)
            await session.commit()

    async with postgres_sessions() as session:
        used = await provider_settings.resolve_settings(session, workspace_id, user_id)
        own = await provider_settings.ensure_account_unchanged(
            session, "pluggy", workspace_id, used, user_id=user_id
        )
        leaving = asyncio.create_task(leave())
        await asyncio.sleep(0.3)
        session.add(BankConnection(
            user_id=user_id, workspace_id=workspace_id, provider="pluggy", external_id="item-1",
            member_account_hash=own, institution_name="Banco", credentials={"item_id": "item-1"},
        ))
        await session.commit()
    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(leaving, timeout=10)
    assert refused.value.status_code == 409


@pytest.mark.parametrize("delete", [_delete_person, _close_account])
async def test_a_person_deleted_while_their_bank_connects_leaves_it_disconnected(
    postgres_sessions, delete
):
    """Without the lock the deletion would miss the connection, which would then
    stay active with no credentials to sync with."""
    workspace_id = await _workspace(postgres_sessions)
    user_id = await _member(postgres_sessions, workspace_id)
    async with postgres_sessions() as session:
        await provider_settings.set_member_credentials(session, "pluggy", workspace_id, user_id, OWN)

    async def delete_person():
        async with postgres_sessions() as session:
            await delete(session, workspace_id, user_id)

    async with postgres_sessions() as session:
        used = await provider_settings.resolve_settings(session, workspace_id, user_id)
        own = await provider_settings.ensure_account_unchanged(
            session, "pluggy", workspace_id, used, user_id=user_id
        )
        deleting = asyncio.create_task(delete_person())
        await asyncio.sleep(0.3)
        connection = BankConnection(
            user_id=user_id, workspace_id=workspace_id, provider="pluggy", external_id="item-1",
            member_account_hash=own, institution_name="Banco", credentials={"item_id": "item-1"},
        )
        session.add(connection)
        await session.commit()
        await asyncio.wait_for(deleting, timeout=10)
        await session.refresh(connection)
        assert (connection.status, connection.credentials) == ("disconnected", None)


@pytest.mark.parametrize("delete", [_delete_person, _close_account])
async def test_a_person_deleted_during_a_sync_waits_for_it(postgres_sessions, delete):
    """A sync holds its connection and then writes rows naming the person. The
    deletion waits for the connection first, so neither blocks the other."""
    workspace_id = await _workspace(postgres_sessions)
    user_id = await _member(postgres_sessions, workspace_id)
    async with postgres_sessions() as session:
        connection = BankConnection(
            user_id=user_id, workspace_id=workspace_id, provider="pluggy", external_id="item-1",
            member_account_hash=provider_settings.account_hash("own-client"), institution_name="Banco", credentials={"item_id": "item-1"},
        )
        session.add(connection)
        await session.commit()
        connection_id = connection.id

    async def delete_person():
        async with postgres_sessions() as session:
            await delete(session, workspace_id, user_id)

    async with postgres_sessions() as session:
        await session.get(BankConnection, connection_id, with_for_update=True)
        deleting = asyncio.create_task(delete_person())
        await asyncio.sleep(0.3)
        # What a sync does next: a row whose foreign key needs the person's row.
        session.add(Account(
            user_id=user_id, workspace_id=workspace_id, connection_id=connection_id,
            external_id="acc-1", name="Checking", type="checking", balance=0, currency="BRL",
        ))
        await asyncio.wait_for(session.commit(), timeout=5)
    await asyncio.wait_for(deleting, timeout=10)
    async with postgres_sessions() as session:
        assert (await session.get(BankConnection, connection_id)).status == "disconnected"


def _pause_after_check(monkeypatch):
    """Hold each account check open for a moment, so a concurrent change lands inside it."""
    real = provider_settings._ensure_keeps_account

    async def slow(*args, **kwargs):
        await real(*args, **kwargs)
        await asyncio.sleep(0.5)

    monkeypatch.setattr(provider_settings, "_ensure_keeps_account", slow)


async def test_two_first_saves_for_a_workspace_do_not_collide(postgres_sessions, monkeypatch):
    """Without the lock both would find no row, both insert, and one would fail."""
    workspace_id = await _workspace(postgres_sessions)
    _pause_after_check(monkeypatch)

    async def save(secret):
        async with postgres_sessions() as session:
            values = {"pluggy_client_id": "own-client", "pluggy_client_secret": secret}
            await provider_settings.set_workspace_credentials(session, "pluggy", workspace_id, values)

    await asyncio.gather(save("first"), save("second"))
    async with postgres_sessions() as session:
        await provider_settings.resolve_settings(session, workspace_id)


async def test_a_removal_and_an_instance_change_cannot_both_pass(postgres_sessions, monkeypatch):
    """The interleaving from review: W uses the instance client through its own
    values and has a connection. Removing W's values and moving the instance to
    another client are each allowed alone, but not together."""
    workspace_id = await _workspace(postgres_sessions)
    async with postgres_sessions() as session:
        same = {"pluggy_client_id": "instance-client", "pluggy_client_secret": "instance-secret"}
        await provider_settings.set_workspace_credentials(session, "pluggy", workspace_id, same)
        user_id = (await session.get(Workspace, workspace_id)).created_by_user_id
        session.add(BankConnection(
            user_id=user_id, workspace_id=workspace_id, provider="pluggy",
            external_id="item-1", institution_name="Banco", credentials={"item_id": "item-1"},
        ))
        await session.commit()

    async def remove():
        async with postgres_sessions() as session:
            await provider_settings.remove_workspace_credentials(session, "pluggy", workspace_id)

    async def move_instance():
        async with postgres_sessions() as session:
            await provider_settings.update_provider(
                session, "pluggy", {"pluggy_client_id": "other-client"}
            )

    # The removal checks first and pauses; the instance change comes in meanwhile.
    _pause_after_check(monkeypatch)

    async def move_instance_during_removal():
        await asyncio.sleep(0.2)
        await move_instance()

    results = await asyncio.gather(remove(), move_instance_during_removal(), return_exceptions=True)
    refused = [r for r in results if isinstance(r, provider_settings.ProviderAccountChangeError)]
    assert len(refused) == 1, results
    async with postgres_sessions() as session:
        # Whichever ran first, W still resolves to the client its item lives under.
        resolved = await provider_settings.resolve_settings(session, workspace_id)
        assert resolved.pluggy_client_id == "instance-client"
