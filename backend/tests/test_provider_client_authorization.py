"""Who may set a provider client, asked of the API itself and never through the screens.

An instance admin sets anyone's. A member who can write sets their own, and
nothing they send makes it someone else's. An access token sets none.
"""

import uuid

import pytest
from sqlalchemy import select

from app.core.access_token_scopes import ALL_SCOPES
from app.core.config import get_settings
from app.models.member_provider_credential import MemberProviderCredential
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import provider_settings
from tests.test_member_provider_credentials import (  # noqa: F401
    _headers,
    _url,
    _values,
    instance_client,
    partner,
)

pytestmark = pytest.mark.asyncio

OWN = "/api/own-provider-credentials"
REFUSED = (401, 403)
BODY = {"values": _values("attacker-client")}


async def _person(session, email, workspace=None, role="editor"):
    user = User(email=email, hashed_password="x", is_active=True, is_superuser=False, is_verified=True)
    session.add(user)
    await session.flush()
    if workspace:
        session.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=role))
    await session.commit()
    return user


async def _saved(session):
    """Whose clients exist, by workspace and person."""
    rows = await session.execute(
        select(MemberProviderCredential.workspace_id, MemberProviderCredential.user_id).distinct()
    )
    return {tuple(row) for row in rows}


@pytest.mark.parametrize("who", ["nobody", "viewer", "editor", "owner", "outsider"])
async def test_only_an_admin_reaches_the_admin_routes(client, session, test_workspace, partner, who):  # noqa: F811
    headers = {}
    if who != "nobody":
        workspace = None if who == "outsider" else test_workspace
        headers = await _headers(await _person(session, "x@example.com", workspace, who), test_workspace)
    expected = 401 if who == "nobody" else 403
    workspace_url = _url(test_workspace.id, partner.id).split("/members/")[0]
    for url in (_url(test_workspace.id, partner.id), workspace_url):
        assert (await client.put(url, json=BODY, headers=headers)).status_code == expected
        assert (await client.delete(url, headers=headers)).status_code == expected
    listing = workspace_url.rsplit("/", 1)[0]
    assert (await client.get(listing, headers=headers)).status_code == expected
    assert await _saved(session) == set()


@pytest.mark.parametrize("who, expected", [("nobody", 401), ("viewer", 403), ("outsider", 404)])
async def test_who_has_no_client_of_their_own_to_set(client, session, test_workspace, who, expected):
    headers = {"X-Workspace-Id": str(test_workspace.id)}
    if who != "nobody":
        workspace = None if who == "outsider" else test_workspace
        headers = await _headers(await _person(session, "x@example.com", workspace, who), test_workspace)
    assert (await client.get(OWN, headers=headers)).status_code == expected
    assert (await client.put(f"{OWN}/pluggy", json=BODY, headers=headers)).status_code == expected
    assert (await client.delete(f"{OWN}/pluggy", headers=headers)).status_code == expected
    assert await _saved(session) == set()


async def test_naming_someone_else_changes_nothing_of_theirs(client, session, test_workspace, partner):  # noqa: F811
    """Every place a request could name another person: body, query, header and path."""
    workspace_id, victim_id = test_workspace.id, partner.id
    await provider_settings.set_member_credentials(
        session, "pluggy", workspace_id, victim_id, _values("victim-client")
    )
    attacker = await _person(session, "attacker@example.com", test_workspace)
    attacker_id, headers = attacker.id, await _headers(attacker, test_workspace)

    smuggled = {**BODY, "user_id": str(victim_id)}
    assert (await client.put(f"{OWN}/pluggy", json=smuggled, headers=headers)).status_code == 400
    nested = {"values": {**BODY["values"], "user_id": str(victim_id)}}
    assert (await client.put(f"{OWN}/pluggy", json=nested, headers=headers)).status_code == 400
    path = f"{OWN}/pluggy/{victim_id}"
    assert (await client.put(path, json=BODY, headers=headers)).status_code in (404, 405)

    named = {"params": {"user_id": str(victim_id)}, "headers": {**headers, "X-User-Id": str(victim_id)}}
    assert (await client.put(f"{OWN}/pluggy", json=BODY, **named)).status_code == 204
    assert await _saved(session) == {(workspace_id, victim_id), (workspace_id, attacker_id)}

    async def client_of(user_id):
        return (await provider_settings.resolve_settings(session, workspace_id, user_id)).pluggy_client_id

    assert (await client_of(victim_id), await client_of(attacker_id)) == ("victim-client", "attacker-client")
    assert (await client.delete(f"{OWN}/pluggy", **named)).status_code == 204
    assert await _saved(session) == {(workspace_id, victim_id)}


async def test_another_workspace_is_out_of_reach(client, session, test_workspace, partner):  # noqa: F811
    stranger = await _person(session, "stranger@example.com")
    other = Workspace(name="Theirs", created_by_user_id=stranger.id)
    session.add(other)
    await session.commit()
    headers = await _headers(partner, other)
    assert (await client.put(f"{OWN}/pluggy", json=BODY, headers=headers)).status_code == 404
    assert await _saved(session) == set()


async def test_no_access_token_sets_a_client(client, session, test_workspace, partner):  # noqa: F811
    """A leaked token must not point its owner's next bank at someone else's Pluggy account."""
    headers = await _headers(partner, test_workspace)
    made = await client.post(
        "/api/access-tokens", headers=headers, json={"name": "script", "scopes": list(ALL_SCOPES)}
    )
    token = {"Authorization": f"Bearer {made.json()['token']}"}
    assert (await client.get("/api/connections", headers=token)).status_code == 200
    for url in (f"{OWN}/pluggy", _url(test_workspace.id, partner.id)):
        assert (await client.put(url, json=BODY, headers=token)).status_code in REFUSED
        assert (await client.delete(url, headers=token)).status_code in REFUSED
    assert (await client.get(OWN, headers=token)).status_code in REFUSED
    assert await _saved(session) == set()


async def test_an_admins_access_token_is_no_admin(client, session, test_workspace, partner):  # noqa: F811
    admin = await _person(session, "admin-token@example.com", test_workspace)
    admin.is_superuser = True
    await session.commit()
    headers = await _headers(admin, test_workspace)
    made = await client.post(
        "/api/access-tokens", headers=headers, json={"name": "script", "scopes": list(ALL_SCOPES)}
    )
    token = {"Authorization": f"Bearer {made.json()['token']}"}
    url = _url(test_workspace.id, partner.id)
    assert (await client.put(url, json=BODY, headers=token)).status_code in REFUSED
    assert (await client.delete(url, headers=token)).status_code in REFUSED
    assert await _saved(session) == set()
    # The same person, signed in, may.
    assert (await client.put(url, json=BODY, headers=headers)).status_code == 204


async def test_a_manager_from_outside_has_no_client_to_set(client, session, test_workspace):
    manager = await _person(session, "manager@example.com")
    test_workspace.managed_by_user_id = manager.id
    await session.commit()
    headers = await _headers(manager, test_workspace)
    assert (await client.get(OWN, headers=headers)).json() == []
    assert (await client.put(f"{OWN}/pluggy", json=BODY, headers=headers)).status_code == 404
    assert (await client.delete(f"{OWN}/pluggy", headers=headers)).status_code == 404
    assert await _saved(session) == set()


async def test_a_suspended_workspace_takes_no_client(client, session, test_workspace, partner):  # noqa: F811
    headers = await _headers(partner, test_workspace)
    test_workspace.status = "suspended"
    await session.commit()
    assert (await client.put(f"{OWN}/pluggy", json=BODY, headers=headers)).status_code == 403
    assert (await client.delete(f"{OWN}/pluggy", headers=headers)).status_code == 403
    assert await _saved(session) == set()


async def test_a_hosted_instance_leaves_it_to_the_operator(client, session, test_workspace, partner, monkeypatch):  # noqa: F811
    headers = await _headers(partner, test_workspace)
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    assert (await client.get(OWN, headers=headers)).json() == []
    assert (await client.put(f"{OWN}/pluggy", json=BODY, headers=headers)).status_code == 403
    assert (await client.delete(f"{OWN}/pluggy", headers=headers)).status_code == 403


async def test_a_value_never_comes_back(client, session, test_workspace, partner):  # noqa: F811
    headers = await _headers(partner, test_workspace)
    secret = f"secret-{uuid.uuid4().hex}"
    body = {"values": _values("partner-client", secret)}
    assert (await client.put(f"{OWN}/pluggy", json=body, headers=headers)).status_code == 204
    shown = (await client.get(OWN, headers=headers)).text
    assert secret not in shown and "partner-client" not in shown
