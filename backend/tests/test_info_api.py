import pytest
from httpx import AsyncClient

from app.core.config import get_settings


@pytest.mark.asyncio
async def test_info_says_a_self_hosted_instance_is_not_managed(client: AsyncClient):
    response = await client.get("/api/info")

    assert response.status_code == 200
    assert response.json()["features"]["managed"] is False


@pytest.mark.asyncio
async def test_info_says_a_hosted_instance_is_managed(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)

    response = await client.get("/api/info")

    assert response.json()["features"]["managed"] is True
