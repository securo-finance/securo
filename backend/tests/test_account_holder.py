"""The current user says whether the operator opened the account (#2093),
without handing out the reference it gave the account."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User


@pytest.mark.asyncio
async def test_a_person_without_a_reference_is_not_the_holder(
    client: AsyncClient, auth_headers: dict
):
    response = await client.get("/api/users/me", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["is_account_holder"] is False


@pytest.mark.asyncio
async def test_the_account_the_operator_opened_is_the_holder(
    client: AsyncClient, session: AsyncSession, test_user: User, auth_headers: dict
):
    test_user.external_reference = "ref-2093"
    await session.commit()

    response = await client.get("/api/users/me", headers=auth_headers)

    body = response.json()
    assert body["is_account_holder"] is True
    assert "external_reference" not in body
    assert "ref-2093" not in response.text
