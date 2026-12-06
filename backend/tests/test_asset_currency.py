"""An asset's currency must be one the instance supports.

"QQQ" used to be stored as typed (POST /api/assets answered 201) and the
assistant's asset proposals built a preview with it.
"""
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401
from app.models.asset import Asset
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.asset import MarketSymbolQuote
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

INVALID = ["QQQ", "ZZZ", "US1", "BRLX", "", "   "]


async def _asset_count(session: AsyncSession) -> int:
    return (await session.execute(select(func.count()).select_from(Asset))).scalar_one()


def _payload(**overrides) -> dict:
    return {"name": "House", "type": "real_estate", "currency": "BRL", **overrides}


@pytest_asyncio.fixture
async def asset(session: AsyncSession, test_user: User, test_workspace: Workspace) -> Asset:
    row = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="House",
        type="real_estate",
        currency="BRL",
        valuation_method="manual",
        position=0,
    )
    session.add(row)
    await session.commit()
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", [*INVALID, None])
async def test_create_refuses_an_unsupported_currency(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, currency
):
    response = await client.post(
        "/api/assets", json=_payload(currency=currency), headers=auth_headers
    )
    assert response.status_code == 422, response.text
    assert await _asset_count(session) == 0


@pytest.mark.asyncio
async def test_create_stores_the_code_upper_case(
    client: AsyncClient, auth_headers: dict
):
    response = await client.post(
        "/api/assets", json=_payload(currency=" brl "), headers=auth_headers
    )
    assert response.status_code == 201, response.text
    assert response.json()["currency"] == "BRL"


@pytest.mark.asyncio
async def test_create_validates_the_default_currency_too(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "supported_currencies", "EUR")
    payload = _payload()
    del payload["currency"]
    response = await client.post("/api/assets", json=payload, headers=auth_headers)
    assert response.status_code == 422, response.text
    assert "unsupported currency code" in response.text
    assert await _asset_count(session) == 0


@pytest.mark.asyncio
async def test_market_priced_holding_keeps_the_quote_currency(
    client: AsyncClient, auth_headers: dict, monkeypatch
):
    """A ticker takes the quote's currency, even one the instance does not
    list, so the form's currency is not checked for it."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "supported_currencies", "USD,BRL")
    provider = AsyncMock()
    provider.get_quote.return_value = MarketSymbolQuote(
        symbol="005930.KS",
        name="Samsung Electronics",
        exchange="KSC",
        currency="KRW",
        price=55000.0,
        quote_type="EQUITY",
    )
    with patch(
        "app.services.asset_service.get_market_price_provider", return_value=provider
    ):
        response = await client.post(
            "/api/assets",
            json={
                "name": "Samsung",
                "type": "stock",
                "valuation_method": "market_price",
                "ticker": "005930.KS",
                "units": 2,
                "currency": "KRW",
            },
            headers=auth_headers,
        )
    assert response.status_code == 201, response.text
    assert response.json()["currency"] == "KRW"


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", [*INVALID, None])
async def test_update_refuses_an_unsupported_currency(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, asset: Asset, currency
):
    response = await client.patch(
        f"/api/assets/{asset.id}", json={"currency": currency}, headers=auth_headers
    )
    assert response.status_code == 422, response.text
    await session.refresh(asset)
    assert asset.currency == "BRL"


@pytest.mark.asyncio
async def test_update_to_a_supported_currency(
    client: AsyncClient, auth_headers: dict, asset: Asset
):
    response = await client.patch(
        f"/api/assets/{asset.id}", json={"currency": "eur"}, headers=auth_headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "EUR"


@pytest.mark.asyncio
async def test_asset_stored_with_a_bad_code_still_saves_other_edits(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, asset: Asset
):
    """The edit form sends the stored currency back unchanged."""
    asset.currency = "QQQ"
    await session.commit()

    listed = await client.get("/api/assets", headers=auth_headers)
    assert listed.status_code == 200
    response = await client.patch(
        f"/api/assets/{asset.id}",
        json={"name": "Old house", "currency": "QQQ"},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "Old house"

    fixed = await client.patch(
        f"/api/assets/{asset.id}", json={"currency": "BRL"}, headers=auth_headers
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["currency"] == "BRL"


@pytest.mark.asyncio
async def test_stale_form_cannot_write_a_bad_code_back_over_a_fix(
    session: AsyncSession, test_user: User, test_workspace: Workspace, asset: Asset
):
    """The form read "QQQ" as the asset's own code, but someone fixed it to
    BRL before this edit took the row lock: "QQQ" is a change again."""
    from fastapi import HTTPException
    from sqlalchemy import update

    from app.schemas.asset import AssetUpdate
    from app.services.asset_service import update_asset

    asset.currency = "QQQ"
    await session.commit()

    real_execute = session.execute
    fixed = False

    async def execute_then_fix(statement, *args, **kwargs):
        nonlocal fixed
        result = await real_execute(statement, *args, **kwargs)
        if not fixed:
            # Right after the unlocked pre-read, another edit commits BRL.
            fixed = True
            await real_execute(
                update(Asset).where(Asset.id == asset.id).values(currency="BRL")
            )
        return result

    with patch.object(session, "execute", execute_then_fix):
        with pytest.raises(HTTPException) as exc_info:
            await update_asset(
                session,
                asset.id,
                test_workspace.id,
                test_user.id,
                AssetUpdate(name="Old house", currency="QQQ"),
            )
    assert fixed
    assert exc_info.value.status_code == 422
    assert "unsupported currency code" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_proposal_accepts_the_assets_own_lowercase_code(
    session: AsyncSession, test_user: User, test_workspace: Workspace, asset: Asset
):
    """Codes were stored as typed: an asset kept as "qqq" can still be
    renamed by the assistant, as PATCH /api/assets allows."""
    asset.currency = "qqq"
    await session.commit()
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)

    updated = await REGISTRY["propose_update_asset"].handler(
        session=session, ctx=ctx, asset_id=str(asset.id), name="Renamed", currency="qqq"
    )
    assert updated.get("error") is None, updated
    assert "currency" not in updated["changes"]

    other = await REGISTRY["propose_update_asset"].handler(
        session=session, ctx=ctx, asset_id=str(asset.id), currency="ZZZ"
    )
    assert "unsupported currency code" in other["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", INVALID)
async def test_proposals_refuse_an_unsupported_currency(
    session: AsyncSession, test_user: User, test_workspace: Workspace, asset: Asset, currency
):
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)

    created = await REGISTRY["propose_create_asset"].handler(
        session=session, ctx=ctx, name="Car", type="vehicle", currency=currency
    )
    assert "unsupported currency code" in created["error"]

    updated = await REGISTRY["propose_update_asset"].handler(
        session=session, ctx=ctx, asset_id=str(asset.id), currency=currency
    )
    assert "unsupported currency code" in updated["error"]
    assert await _asset_count(session) == 1


@pytest.mark.asyncio
async def test_proposals_accept_a_supported_currency(
    session: AsyncSession, test_user: User, test_workspace: Workspace, asset: Asset
):
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)

    created = await REGISTRY["propose_create_asset"].handler(
        session=session, ctx=ctx, name="Car", type="vehicle", currency="eur",
        current_value=10.0,
    )
    assert created.get("error") is None, created
    assert created["proposed"]["currency"] == "EUR"

    updated = await REGISTRY["propose_update_asset"].handler(
        session=session, ctx=ctx, asset_id=str(asset.id), currency="usd"
    )
    assert updated.get("error") is None, updated
