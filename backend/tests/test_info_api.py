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


@pytest.mark.asyncio
async def test_no_account_management_page_by_default(client: AsyncClient):
    response = await client.get("/api/info")

    assert response.json()["account_management_url"] is None


@pytest.mark.asyncio
async def test_a_self_hosted_instance_never_sends_the_account_management_page(
    client: AsyncClient, monkeypatch
):
    monkeypatch.setattr(get_settings(), "account_management_url", "https://example.com/account")

    response = await client.get("/api/info")

    assert response.json()["account_management_url"] is None


@pytest.mark.asyncio
async def test_a_hosted_instance_sends_its_account_management_page(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "account_management_url", " https://example.com/account ")

    response = await client.get("/api/info")

    assert response.json()["account_management_url"] == "https://example.com/account"


@pytest.mark.asyncio
async def test_a_hosted_instance_without_the_page_sends_none(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "account_management_url", "  ")

    response = await client.get("/api/info")

    assert response.json()["account_management_url"] is None
