"""Reserved balances synced as assets, per connection (ADR 0076, issue #2227)."""
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue
from app.providers.base import HoldingData
from app.schemas.asset import AssetUpdate
from app.services.asset_service import update_asset
from app.services.connection_service import (
    _reserve_asset_external_id,
    _sync_reserve_assets,
    holding_trade_import_status,
    sync_connection,
    update_connection_settings,
)
from tests.test_connection_service import (
    MP_POCKETS,
    _import_mp,
    _mp_account,
    _mp_account_row,
    _reserved,
)


async def _sync(session, conn, test_user, test_workspace, acc_data, holdings=None):
    """One sync of the Mercado Pago account; ``holdings`` is the /investments payload."""
    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    provider.get_accounts = AsyncMock(return_value=[acc_data])
    provider.get_transactions = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(return_value=list(holdings or []))
    provider.holdings_fetched = True
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        return await sync_connection(session, conn.id, test_workspace.id, test_user.id)


async def _switch(session, conn, test_workspace, on: bool):
    return await update_connection_settings(
        session, conn.id, test_workspace.id, {"reserves_as_assets": on}
    )


async def _reserve_assets(session, conn) -> dict[str, Asset]:
    rows = (
        await session.scalars(
            select(Asset)
            .where(Asset.connection_id == conn.id, Asset.external_id.startswith("reserved:"))
            .execution_options(populate_existing=True)
        )
    ).all()
    return {asset.name: asset for asset in rows}


async def _value_today(session, asset: Asset) -> Decimal | None:
    return await session.scalar(
        select(AssetValue.amount).where(
            AssetValue.asset_id == asset.id, AssetValue.date == app_today()
        )
    )


@pytest.mark.asyncio
async def test_reserves_stay_display_only_by_default(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS))

    assert await _reserve_assets(session, conn) == {}


@pytest.mark.asyncio
async def test_switch_on_makes_one_asset_per_reserve_right_away(
    session: AsyncSession, test_user, test_workspace
):
    """Turning the switch on reads the stored reserves: no sync needed."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))

    await _switch(session, conn, test_workspace, True)

    assets = await _reserve_assets(session, conn)
    assert set(assets) == {"Emergency fund", "Round-up savings", "Marketplace savings"}
    wallet = await session.get(AssetGroup, assets["Round-up savings"].group_id)
    assert wallet is not None
    assert wallet.name == "Mercado Pago"
    assert wallet.connection_id == conn.id
    assert {a.group_id for a in assets.values()} == {wallet.id}
    for asset in assets.values():
        assert asset.workspace_id == test_workspace.id
        assert asset.source == "pluggy"
        assert asset.currency == "BRL"
        assert asset.is_archived is False
    assert await _value_today(session, assets["Round-up savings"]) == Decimal("2000")
    # A zero reserve is still shown, like on the account.
    assert await _value_today(session, assets["Emergency fund"]) == Decimal("0")


@pytest.mark.asyncio
async def test_sync_values_reserves_and_archives_the_ones_gone(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    ids = {name: asset.id for name, asset in (await _reserve_assets(session, conn)).items()}

    await _sync(session, conn, test_user, test_workspace, _mp_account([
        _reserved("round-up", "Travel savings", "BRL", "2100.55"),
        _reserved("marketplace", "Marketplace savings", "BRL", "2000"),
    ]))

    assets = await _reserve_assets(session, conn)
    # A rename keeps the asset: identity is the provider's identification.
    assert assets["Travel savings"].id == ids["Round-up savings"]
    assert await _value_today(session, assets["Travel savings"]) == Decimal("2100.55")
    assert assets["Emergency fund"].is_archived is True

    # The reserve comes back: the sync archived it, so the sync restores it.
    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS))
    assets = await _reserve_assets(session, conn)
    assert assets["Emergency fund"].is_archived is False
    assert assets["Emergency fund"].id == ids["Emergency fund"]


@pytest.mark.asyncio
async def test_unreported_reserves_leave_their_assets_alone(
    session: AsyncSession, test_user, test_workspace
):
    """``None`` is an unreported or incomplete read (ADR 0022): nothing changes."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)

    await _sync(session, conn, test_user, test_workspace, _mp_account(None))

    assets = await _reserve_assets(session, conn)
    assert len(assets) == 3
    assert not any(asset.is_archived for asset in assets.values())


@pytest.mark.asyncio
async def test_switch_off_archives_and_on_restores_but_not_a_users_archive(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    assets = await _reserve_assets(session, conn)
    assets["Marketplace savings"].is_archived = True  # archived by the user
    await session.commit()

    await _switch(session, conn, test_workspace, False)
    assert all(a.is_archived for a in (await _reserve_assets(session, conn)).values())
    # Off, a sync keeps them archived and makes no new ones.
    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS))
    assets = await _reserve_assets(session, conn)
    assert len(assets) == 3
    assert all(a.is_archived for a in assets.values())

    await _switch(session, conn, test_workspace, True)
    assets = await _reserve_assets(session, conn)
    assert assets["Round-up savings"].is_archived is False
    assert assets["Emergency fund"].is_archived is False
    assert assets["Marketplace savings"].is_archived is True


@pytest.mark.asyncio
async def test_reserve_assets_never_stand_for_the_auto_invested_balance(
    session: AsyncSession, test_user, test_workspace
):
    """A reserve worth exactly the auto-invested balance must not take it off
    the account: the reserve is not in the balance (issue #843 deduction)."""
    pocket = [_reserved("round-up", "Round-up savings", "BRL", "1000.00")]
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(pocket))
    # No holdings payload: the deduction is read from the stored assets.
    await update_connection_settings(
        session, conn.id, test_workspace.id,
        {"reserves_as_assets": True, "sync_assets": False},
    )

    await _sync(session, conn, test_user, test_workspace, _mp_account(pocket))

    account = await _mp_account_row(session, conn)
    await session.refresh(account)
    assert account.balance == Decimal("1000.00")
    assert len(await _reserve_assets(session, conn)) == 1


@pytest.mark.asyncio
async def test_holdings_sync_leaves_reserve_assets_alone(
    session: AsyncSession, test_user, test_workspace
):
    """The holdings sync archives assets missing from /investments; the
    reserves are never in that payload."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    cdb = HoldingData(
        external_id="cdb-1", name="CDB", currency="BRL", current_value=Decimal("500"),
    )

    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS), [cdb])

    assets = await _reserve_assets(session, conn)
    assert len(assets) == 3
    assert not any(asset.is_archived for asset in assets.values())
    holding = await session.scalar(select(Asset).where(Asset.external_id == "cdb-1"))
    assert holding is not None and holding.is_archived is False


@pytest.mark.asyncio
async def test_reserve_assets_do_not_offer_trade_import(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)

    has_holdings, _, _ = await holding_trade_import_status(session, test_workspace.id)

    assert has_holdings is False


@pytest.mark.asyncio
async def test_settings_api_accepts_the_switch(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))

    resp = await client.patch(
        f"/api/connections/{conn.id}/settings",
        headers=auth_headers,
        json={"reserves_as_assets": True},
    )

    assert resp.status_code == 200
    assert resp.json()["settings"]["reserves_as_assets"] is True
    assert len(await _reserve_assets(session, conn)) == 3



@pytest.mark.asyncio
async def test_a_colon_in_an_account_id_does_not_mix_up_reserves(
    session: AsyncSession, test_user, test_workspace
):
    """Plugin ids may hold ":", so account "a" must not reach "a:b"'s reserves."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    a = Account(external_id="a", name="A")
    ab = Account(external_id="a:b", name="AB")

    await _sync_reserve_assets(session, test_user.id, conn, [
        (a, [_reserved("b:c", "Pocket of a", "BRL", "100")]),
        (ab, [_reserved("c", "Pocket of a:b", "BRL", "200")]),
    ])
    assets = await _reserve_assets(session, conn)
    assert await _value_today(session, assets["Pocket of a"]) == Decimal("100")
    assert await _value_today(session, assets["Pocket of a:b"]) == Decimal("200")

    # "a" now has no reserves; "a:b" was not read this time.
    await _sync_reserve_assets(session, test_user.id, conn, [(a, []), (ab, None)])
    assets = await _reserve_assets(session, conn)
    assert assets["Pocket of a"].is_archived is True
    assert assets["Pocket of a:b"].is_archived is False


@pytest.mark.asyncio
async def test_a_long_account_id_still_archives_its_gone_reserves(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    long_id = "x" * 255
    account = Account(external_id=long_id, name="Long")
    pocket = _reserved("r" * 255, "Long pocket", "BRL", "50")
    assert len(_reserve_asset_external_id(long_id, pocket)) <= 255

    await _sync_reserve_assets(session, test_user.id, conn, [(account, [pocket])])
    await _sync_reserve_assets(session, test_user.id, conn, [(account, [])])

    assert (await _reserve_assets(session, conn))["Long pocket"].is_archived is True


@pytest.mark.asyncio
async def test_switch_off_leaves_a_deleted_connections_assets_alone(
    session: AsyncSession, test_user, test_workspace
):
    """A deleted connection's reserve assets keep counting; another connection
    with the switch off must not archive them."""
    first = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, first, test_workspace, True)
    ids = [asset.id for asset in (await _reserve_assets(session, first)).values()]
    for asset in (await _reserve_assets(session, first)).values():
        asset.connection_id = None  # what deleting the connection leaves
    await session.commit()
    second = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))

    await _sync_reserve_assets(session, test_user.id, second, [])

    orphans = (await session.scalars(
        select(Asset).where(Asset.id.in_(ids)).execution_options(populate_existing=True)
    )).all()
    assert len(orphans) == 3
    assert not any(asset.is_archived for asset in orphans)


@pytest.mark.asyncio
async def test_a_user_archive_after_a_sync_archive_sticks(
    session: AsyncSession, test_user, test_workspace
):
    """Restored and archived again by the user, a reserve asset is the user's:
    the sync's marker is gone, so the reserve coming back does not restore it."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS[1:]))
    gone = next(a for a in MP_POCKETS if a not in MP_POCKETS[1:])
    asset = (await _reserve_assets(session, conn))[gone.name]
    assert asset.is_archived is True

    for archived in (False, True):
        await update_asset(
            session, asset.id, test_workspace.id, test_user.id,
            AssetUpdate(is_archived=archived),
        )
        await session.commit()
    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS))

    assert (await _reserve_assets(session, conn))[gone.name].is_archived is True
