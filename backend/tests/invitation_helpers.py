"""Put a person into a workspace the way the app does: invite, then accept (ADR 0062)."""

from typing import Optional
from urllib.parse import parse_qs, urlparse

from httpx import AsyncClient

from app.core.auth import get_jwt_strategy
from app.models.user import User


async def invite(client: AsyncClient, headers: dict, workspace_id, email: str, role: str = "editor"):
    return await client.post(
        f"/api/workspaces/{workspace_id}/invitations",
        headers=headers,
        json={"email": email, "role": role},
    )


def token_of(invitation: dict) -> str:
    """The token in the link an instance without email hands the owner."""
    return parse_qs(urlparse(invitation["link"]).query)["token"][0]


async def join(
    client: AsyncClient,
    headers: dict,
    workspace_id,
    email: str,
    role: str = "editor",
    *,
    as_user: Optional[User] = None,
    password: str = "supersecret123",
) -> str:
    """Invite `email` and accept it; returns the new member's user id.

    With `as_user`, that existing account accepts while signed in; without,
    the account is created from the link.
    """
    sent = await invite(client, headers, workspace_id, email, role)
    assert sent.status_code == 201, sent.text
    token = token_of(sent.json())
    if as_user is not None:
        session_token = await get_jwt_strategy().write_token(as_user)
        accepted = await client.post(
            "/api/invitations/accept",
            headers={"Authorization": f"Bearer {session_token}"},
            json={"token": token},
        )
        assert accepted.status_code == 200, accepted.text
        return str(as_user.id)
    created = await client.post(
        "/api/invitations/accept-new", json={"token": token, "password": password}
    )
    assert created.status_code == 200, created.text
    me = await client.get(
        "/api/users/me", headers={"Authorization": f"Bearer {created.json()['access_token']}"}
    )
    assert me.status_code == 200, me.text
    return me.json()["id"]
