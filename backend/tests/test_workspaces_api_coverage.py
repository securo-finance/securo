"""Coverage-focused API tests for app/api/workspaces.py.

Exercises list/create/get-current/update, member invite/list/role-change/
remove, stats, and archive — plus the error branches (404, 403, 400).
"""
import uuid

import pytest
from httpx import AsyncClient

from app.core.auth import get_jwt_strategy
from app.models.user import User
from tests.invitation_helpers import invite, join


async def _add_user(session, email: str) -> User:
    """An account stored exactly as typed, the way an import or an older
    provider can leave one."""
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password="not-used-here",
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


# ---------------------------------------------------------------------------
# list / create / current
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_list_my_workspaces(client: AsyncClient, auth_headers, test_user):
    resp = await client.get("/api/workspaces", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body, list)
    assert len(body) >= 1
    # The auto-created Personal workspace reports the owner role.
    assert any(w["role"] == "owner" for w in body)


@pytest.mark.asyncio
async def test_unauthenticated_returns_401(client: AsyncClient):
    resp = await client.get("/api/workspaces")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_create_workspace_with_self_membership(client: AsyncClient, auth_headers, test_user):
    resp = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={
            "name": "Side Business",
            "kind": "business",
            "default_currency": "EUR",
            "self_membership": True,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "Side Business"
    assert body["default_currency"] == "EUR"
    assert body["role"] == "owner"

    # It now shows up in the listing.
    resp = await client.get("/api/workspaces", headers=auth_headers)
    assert any(w["id"] == body["id"] for w in resp.json())


@pytest.mark.asyncio
async def test_create_workspace_manager_only(client: AsyncClient, auth_headers, test_user):
    resp = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Client Books", "self_membership": False},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["role"] == "manager"
    # Manager-only workspaces still appear in the listing via managed union.
    resp = await client.get("/api/workspaces", headers=auth_headers)
    assert any(w["id"] == body["id"] and w["role"] == "manager" for w in resp.json())


@pytest.mark.asyncio
async def test_create_workspace_validation_422(client: AsyncClient, auth_headers, test_user):
    resp = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "", "default_currency": "TOOLONG"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_get_current_workspace(client: AsyncClient, auth_headers, test_user):
    resp = await client.get("/api/workspaces/current", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "personal"
    assert body["role"] in {"owner", "manager", "editor", "viewer"}


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_update_workspace(client: AsyncClient, auth_headers, test_workspace):
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}",
        headers=auth_headers,
        json={"name": "Renamed", "color": "#123456"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "Renamed"
    assert body["color"] == "#123456"
    assert body["role"] == "owner"


@pytest.mark.asyncio
async def test_update_workspace_not_member_404(client: AsyncClient, auth_headers, test_user):
    # A random workspace id the user has no membership/management on.
    resp = await client.patch(
        f"/api/workspaces/{uuid.uuid4()}",
        headers=auth_headers,
        json={"name": "Nope"},
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# members
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_list_members(client: AsyncClient, auth_headers, test_workspace, test_user):
    resp = await client.get(
        f"/api/workspaces/{test_workspace.id}/members", headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert any(m["email"] == "test@example.com" and m["role"] == "owner" for m in body)


@pytest.mark.asyncio
async def test_list_members_survives_a_display_name_that_is_not_a_string(
    client: AsyncClient, auth_headers, test_workspace, session, test_user
):
    """Preferences is a JSON column an admin can write anything into, so a
    value of the wrong type must not take the members list down."""
    test_user.preferences = {**(test_user.preferences or {}), "display_name": 123}
    session.add(test_user)
    await session.commit()

    resp = await client.get(
        f"/api/workspaces/{test_workspace.id}/members", headers=auth_headers
    )

    assert resp.status_code == 200, resp.text
    owner = next(m for m in resp.json() if m["email"] == test_user.email)
    assert owner["display_name"] is None


@pytest.mark.asyncio
async def test_invited_address_with_a_capital_is_accepted_by_its_account(
    client: AsyncClient, auth_headers, test_workspace, session
):
    """The address is one mailbox however it was typed (#556): an account
    stored as `Capital@example.com` accepts an invitation for
    `capital@example.com`."""
    user = await _add_user(session, "Capital@example.com")

    user_id = await join(
        client, auth_headers, test_workspace.id, "capital@example.com", as_user=user
    )

    members = (
        await client.get(f"/api/workspaces/{test_workspace.id}/members", headers=auth_headers)
    ).json()
    assert any(m["user_id"] == user_id and m["email"] == "Capital@example.com" for m in members)


@pytest.mark.asyncio
async def test_invite_into_unknown_workspace_404(client: AsyncClient, auth_headers, test_user):
    resp = await invite(client, auth_headers, uuid.uuid4(), "x@example.com")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_change_member_role_and_remove(client: AsyncClient, auth_headers, test_workspace):
    member_user_id = await join(
        client, auth_headers, test_workspace.id, "rolechange@example.com"
    )

    # Promote them to viewer.
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}/members/{member_user_id}",
        headers=auth_headers,
        json={"role": "viewer"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "viewer"

    # Remove them.
    resp = await client.delete(
        f"/api/workspaces/{test_workspace.id}/members/{member_user_id}",
        headers=auth_headers,
    )
    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_change_role_invalid_role_400(client: AsyncClient, auth_headers, test_workspace):
    member_user_id = await join(client, auth_headers, test_workspace.id, "badrole@example.com")
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}/members/{member_user_id}",
        headers=auth_headers,
        json={"role": "supreme_leader"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_demote_sole_owner_400(client: AsyncClient, auth_headers, test_workspace, test_user):
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}/members/{test_user.id}",
        headers=auth_headers,
        json={"role": "editor"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_remove_sole_owner_400(client: AsyncClient, auth_headers, test_workspace, test_user):
    resp = await client.delete(
        f"/api/workspaces/{test_workspace.id}/members/{test_user.id}",
        headers=auth_headers,
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# stats / archive
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_workspace_stats(client: AsyncClient, auth_headers, test_workspace):
    resp = await client.get(
        f"/api/workspaces/{test_workspace.id}/stats", headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["members"] >= 1
    assert "accounts" in body
    assert "transactions" in body


@pytest.mark.asyncio
async def test_archive_last_workspace_400(client: AsyncClient, auth_headers, test_workspace):
    # The personal workspace is the user's only one -> can't archive it.
    resp = await client.post(
        f"/api/workspaces/{test_workspace.id}/archive", headers=auth_headers
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_archive_workspace_success(client: AsyncClient, auth_headers, test_workspace):
    # Create a second member-owned workspace so archiving the first is allowed.
    second = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Second", "self_membership": True},
    )
    assert second.status_code == 201, second.text

    resp = await client.post(
        f"/api/workspaces/{test_workspace.id}/archive", headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_archived"] is True
    assert resp.json()["role"] == "owner"


@pytest.mark.asyncio
async def test_archive_managed_workspace_returns_manager_role(
    client: AsyncClient, auth_headers, test_workspace
):
    managed = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Managed To Archive", "self_membership": False},
    )
    assert managed.status_code == 201, managed.text
    assert managed.json()["role"] == "manager"
    managed_id = managed.json()["id"]

    resp = await client.post(
        f"/api/workspaces/{managed_id}/archive", headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["is_archived"] is True
    assert body["role"] == "manager"


@pytest.mark.asyncio
async def test_manager_can_remove_members_while_preserving_last_owner_invariant(
    client: AsyncClient, auth_headers, test_workspace
):
    """An external workspace manager (`self_membership=False`, virtual role
    `manager`) has effective owner rights (ADR 0003): they can remove editors,
    viewers, and non-last owners, but cannot remove the sole owner."""
    managed = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Client Managed", "self_membership": False},
    )
    assert managed.status_code == 201, managed.text
    assert managed.json()["role"] == "manager"
    ws_id = managed.json()["id"]

    editor_id = await join(client, auth_headers, ws_id, "mgr-editor@example.com", "editor")
    viewer_id = await join(client, auth_headers, ws_id, "mgr-viewer@example.com", "viewer")
    owner1_id = await join(client, auth_headers, ws_id, "mgr-owner1@example.com", "owner")

    # Manager can remove editor and viewer members.
    assert (
        await client.delete(f"/api/workspaces/{ws_id}/members/{editor_id}", headers=auth_headers)
    ).status_code == 204
    assert (
        await client.delete(f"/api/workspaces/{ws_id}/members/{viewer_id}", headers=auth_headers)
    ).status_code == 204

    # Sole owner cannot be removed even by the external manager.
    sole_resp = await client.delete(
        f"/api/workspaces/{ws_id}/members/{owner1_id}", headers=auth_headers
    )
    assert sole_resp.status_code == 400
    assert "sole owner" in sole_resp.json()["detail"].lower()

    # With a second owner present, manager can remove one of them, leaving the other.
    owner2_id = await join(client, auth_headers, ws_id, "mgr-owner2@example.com", "owner")
    assert (
        await client.delete(f"/api/workspaces/{ws_id}/members/{owner2_id}", headers=auth_headers)
    ).status_code == 204

    # Remaining owner is now the sole owner again, so removal is blocked.
    sole_again = await client.delete(
        f"/api/workspaces/{ws_id}/members/{owner1_id}", headers=auth_headers
    )
    assert sole_again.status_code == 400

    members = (await client.get(f"/api/workspaces/{ws_id}/members", headers=auth_headers)).json()
    assert [m["user_id"] for m in members] == [owner1_id]


@pytest.mark.asyncio
async def test_non_owner_cannot_remove_other_members_but_can_leave(
    client: AsyncClient, session, auth_headers, test_workspace, test_user
):
    editor = await _add_user(session, "editor-nonowner@example.com")
    viewer = await _add_user(session, "viewer-nonowner@example.com")
    stranger = await _add_user(session, "stranger-nonowner@example.com")

    await join(client, auth_headers, test_workspace.id, editor.email, "editor", as_user=editor)
    await join(client, auth_headers, test_workspace.id, viewer.email, "viewer", as_user=viewer)

    editor_headers = {"Authorization": f"Bearer {await get_jwt_strategy().write_token(editor)}"}
    viewer_headers = {"Authorization": f"Bearer {await get_jwt_strategy().write_token(viewer)}"}
    stranger_headers = {"Authorization": f"Bearer {await get_jwt_strategy().write_token(stranger)}"}

    # Editor and viewer cannot remove anyone else (another member or the owner).
    for caller_headers, target_id in (
        (editor_headers, viewer.id),
        (editor_headers, test_user.id),
        (viewer_headers, editor.id),
        (viewer_headers, test_user.id),
    ):
        resp = await client.delete(
            f"/api/workspaces/{test_workspace.id}/members/{target_id}",
            headers=caller_headers,
        )
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Only the owner can remove other members"

    # Non-member/non-manager gets 404.
    stranger_resp = await client.delete(
        f"/api/workspaces/{test_workspace.id}/members/{editor.id}",
        headers=stranger_headers,
    )
    assert stranger_resp.status_code == 404

    # Editor and viewer cannot archive the workspace either.
    assert (
        await client.post(
            f"/api/workspaces/{test_workspace.id}/archive", headers=editor_headers
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/workspaces/{test_workspace.id}/archive", headers=viewer_headers
        )
    ).status_code == 403

    # Self-removal (leaving) still works for both viewer and editor.
    assert (
        await client.delete(
            f"/api/workspaces/{test_workspace.id}/members/{viewer.id}",
            headers=viewer_headers,
        )
    ).status_code == 204
    assert (
        await client.delete(
            f"/api/workspaces/{test_workspace.id}/members/{editor.id}",
            headers=editor_headers,
        )
    ).status_code == 204

    members = (
        await client.get(f"/api/workspaces/{test_workspace.id}/members", headers=auth_headers)
    ).json()
    assert [m["user_id"] for m in members] == [str(test_user.id)]
