"""Reserved balances synced as assets, per connection (ADR 0093, issue #2227)."""
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.providers.base import HoldingData
from app.schemas.asset import AssetUpdate
from app.services.asset_service import get_asset_values_at, update_asset
from app.models.asset import RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY
from app.models.asset import PROVIDER_SELL_DATE_METADATA_KEY
from app.services.connection_service import (
    _lock_reserves_switch,
    _rebind_account,
    _reserve_asset_external_id,
    _sync_reserve_assets,
    delete_connection,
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
    assert len(_reserve_asset_external_id(conn, long_id, pocket)) <= 255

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


@pytest.mark.asyncio
async def test_two_plugin_connections_keep_their_reserves_apart(
    session: AsyncSession, test_user, test_workspace
):
    """Every connection of a plugin shares its source; like their holdings,
    their reserve assets are keyed by connection, so equal ids don't merge."""
    pocket_ids = []
    for amount in ("100", "200"):
        conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
        conn.provider = "plugin:demo-bank"
        conn.settings = {"reserves_as_assets": True}
        await session.flush()
        account = Account(external_id="a", name="Plugin account")
        pocket = _reserved("r", "Pocket", "BRL", amount)
        await _sync_reserve_assets(session, test_user.id, conn, [(account, [pocket])])
        asset = (await _reserve_assets(session, conn))["Pocket"]
        assert await _value_today(session, asset) == Decimal(amount)
        pocket_ids.append(asset.id)

    assert pocket_ids[0] != pocket_ids[1]


@pytest.mark.asyncio
async def test_a_reconnect_restores_reserve_assets_a_delete_archived(
    session: AsyncSession, test_user, test_workspace
):
    """Deleting a connection archives its reserve assets as a sync would, so
    the reconnected bank brings them back; one the user archived stays so."""
    first = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, first, test_workspace, True)
    assets = await _reserve_assets(session, first)
    user_archived = assets[MP_POCKETS[0].name]
    await update_asset(
        session, user_archived.id, test_workspace.id, test_user.id,
        AssetUpdate(is_archived=True),
    )
    await session.commit()
    ids = {name: asset.id for name, asset in assets.items()}

    await delete_connection(session, first.id, test_workspace.id)
    second = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, second, test_workspace, True)

    adopted = await _reserve_assets(session, second)
    assert {name: asset.id for name, asset in adopted.items()} == ids
    assert adopted[MP_POCKETS[0].name].is_archived is True
    assert not any(a.is_archived for n, a in adopted.items() if n != MP_POCKETS[0].name)


@pytest.mark.asyncio
async def test_sync_reads_the_archive_marker_fresh(
    session: AsyncSession, test_user, test_workspace
):
    """An archive the user saved after the sync loaded the asset sticks: the
    sync re-reads the row instead of acting on the marker it cached."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    await _sync(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS[1:]))
    gone = MP_POCKETS[0]
    asset = (await _reserve_assets(session, conn))[gone.name]
    assert asset.external_metadata is not None
    assert asset.external_metadata[RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY] is True

    # Another request restores and archives it again: the row loses the
    # marker, the object in this session still has it.
    await session.execute(
        update(Asset)
        .where(Asset.id == asset.id)
        .values(is_archived=True, external_metadata=None)
        .execution_options(synchronize_session=False)
    )
    account = (await session.scalars(select(Account).where(Account.connection_id == conn.id))).one()
    await _sync_reserve_assets(session, test_user.id, conn, [(account, MP_POCKETS)])

    assert (await _reserve_assets(session, conn))[gone.name].is_archived is True


@pytest.mark.asyncio
async def test_sync_uses_the_reserves_switch_saved_meanwhile(
    session: AsyncSession, test_user, test_workspace
):
    """A save that turned the switch off while a sync was between commits
    wins: the sync reconciles with it and does not write the old one back."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    conn.settings = {**conn.settings, "payee_source": "none"}  # the sync's own change
    await session.execute(
        update(BankConnection)
        .where(BankConnection.id == conn.id)
        .values(settings={"reserves_as_assets": False})
        .execution_options(synchronize_session=False)
    )

    await _lock_reserves_switch(session, conn)

    assert conn.settings["reserves_as_assets"] is False
    assert conn.settings["payee_source"] == "none"


@pytest.mark.asyncio
async def test_a_plugin_reserve_asset_keyed_before_the_scope_is_kept(
    session: AsyncSession, test_user, test_workspace
):
    """A plugin connection's asset stored under the unscoped key takes the new
    key with its id and history; its gone reserves are still archived."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    conn.provider = "plugin:demo-bank"
    conn.settings = {"reserves_as_assets": True}
    await session.flush()
    account = Account(external_id="a", name="Plugin account")
    kept, gone = _reserved("r", "Kept", "BRL", "100"), _reserved("g", "Gone", "BRL", "5")
    await _sync_reserve_assets(session, test_user.id, conn, [(account, [kept, gone])])
    before = await _reserve_assets(session, conn)
    for item in (kept, gone):  # what the earlier key looked like
        before[item.name].external_id = _reserve_asset_external_id(
            conn, "a", item, scoped=False
        )
    await session.flush()

    await _sync_reserve_assets(session, test_user.id, conn, [(account, [kept])])

    after = await _reserve_assets(session, conn)
    assert len(after) == 2
    assert after["Kept"].id == before["Kept"].id
    assert after["Kept"].external_id == _reserve_asset_external_id(conn, "a", kept)
    assert after["Kept"].is_archived is False
    assert after["Gone"].is_archived is True


@pytest.mark.asyncio
async def test_a_plugin_account_id_naming_the_connection_stays_apart(
    session: AsyncSession, test_user, test_workspace
):
    """Account "a" scoped by connection "c" and an account literally named
    "c:a" never share a key, so neither adopts nor archives the other's."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    conn.provider = "plugin:demo-bank"
    conn.external_id = "c"
    conn.settings = {"reserves_as_assets": True}
    await session.flush()
    plain = Account(external_id="a", name="Plain")
    named = Account(external_id="c:a", name="Named")
    reserve = _reserved("r", None, "BRL", "10")

    await _sync_reserve_assets(
        session, test_user.id, conn, [(plain, [reserve]), (named, [reserve])]
    )
    await _sync_reserve_assets(session, test_user.id, conn, [(named, [])])

    assets = await _reserve_assets(session, conn)
    assert len(assets) == 2
    assert assets["Plain"].is_archived is False
    assert assets["Named"].is_archived is True


async def _fifties(session, test_user, test_workspace):
    """A connection with the switch on and three reserves of 50 since 40 days ago."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    conn.settings = {"reserves_as_assets": True}
    await session.flush()
    account = Account(external_id="acc-50", name="Fifties")
    pockets = [_reserved(f"p{i}", f"Pocket {i}", "BRL", "50") for i in range(3)]
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets)])
    for asset in (await _reserve_assets(session, conn)).values():
        if asset.name.startswith("Pocket"):
            session.add(AssetValue(
                asset_id=asset.id, amount=Decimal("50"),
                date=app_today() - timedelta(days=40), source="manual",
            ))
    await session.commit()
    return conn, account, pockets


async def _total_on(session, test_workspace, day) -> float:
    totals, _ = await get_asset_values_at(
        session, test_workspace.id, as_of_date=day, by_workspace=True
    )
    return totals.get("BRL", 0.0)


@pytest.mark.asyncio
async def test_a_reserve_that_leaves_the_list_keeps_its_past(
    session: AsyncSession, test_user, test_workspace
):
    """Like a holding the sync archives (#2376), a reserve gone from a
    complete list is sold today, so the days it was held keep counting; the
    date goes when the reserve comes back."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    past = app_today() - timedelta(days=35)
    before = await _total_on(session, test_workspace, past)

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()

    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    assert gone.is_archived is True
    assert gone.sell_date == app_today()
    assert await _total_on(session, test_workspace, past) == before

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets)])
    await session.commit()

    back = (await _reserve_assets(session, conn))["Pocket 0"]
    assert back.is_archived is False
    assert back.sell_date is None


@pytest.mark.asyncio
async def test_switch_off_archives_reserves_without_a_sale_date(
    session: AsyncSession, test_user, test_workspace
):
    """Off, the owner says the reserves don't count: no sale date keeps them
    in the past totals."""
    conn, _, _ = await _fifties(session, test_user, test_workspace)

    await _switch(session, conn, test_workspace, False)

    for asset in (await _reserve_assets(session, conn)).values():
        assert asset.is_archived is True
        assert asset.sell_date is None


@pytest.mark.asyncio
async def test_switch_off_clears_the_sale_date_of_a_reserve_already_gone(
    session: AsyncSession, test_user, test_workspace
):
    """A reserve that left the list was sold that day to keep its past; off,
    the owner says it never counted, so that date goes too."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    past = app_today() - timedelta(days=35)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()

    await _switch(session, conn, test_workspace, False)

    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    assert gone.is_archived is True
    assert gone.sell_date is None
    assert await _total_on(session, test_workspace, past) == 0.0


@pytest.mark.asyncio
async def test_a_user_restore_still_clears_the_syncs_sale_date(
    session: AsyncSession, test_user, test_workspace
):
    """Archived again by the user, a gone reserve keeps the sync's sale date
    marked while the reserve comes back, so restoring it later clears it."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    await update_asset(
        session, gone.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=True)
    )
    await session.commit()

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets)])
    await session.commit()
    kept = (await _reserve_assets(session, conn))["Pocket 0"]
    assert kept.is_archived is True
    assert kept.sell_date == app_today()

    await update_asset(
        session, kept.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=False)
    )
    await session.commit()

    restored = (await _reserve_assets(session, conn))["Pocket 0"]
    assert restored.is_archived is False
    assert restored.sell_date is None


@pytest.mark.asyncio
async def test_switch_off_clears_the_syncs_sale_date_after_a_user_archive(
    session: AsyncSession, test_user, test_workspace
):
    """A gone reserve the user archived again keeps the sync's sale date;
    switching off clears it all the same and leaves the archive alone."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    await update_asset(
        session, gone.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=True)
    )
    await session.commit()

    await _switch(session, conn, test_workspace, False)

    after = (await _reserve_assets(session, conn))["Pocket 0"]
    assert after.is_archived is True
    assert after.sell_date is None


async def _left_days_ago(session, asset: Asset, days: int) -> None:
    """Date the sync's sale of a gone reserve back by ``days``."""
    left_on = app_today() - timedelta(days=days)
    asset.sell_date = left_on
    asset.external_metadata = {
        **(asset.external_metadata or {}),
        PROVIDER_SELL_DATE_METADATA_KEY: left_on.isoformat(),
    }
    await session.commit()


@pytest.mark.asyncio
async def test_a_reserve_back_after_days_away_keeps_those_days_out(
    session: AsyncSession, test_user, test_workspace
):
    """Clearing the sale date when a reserve returns must not count it on
    the days it was gone at the value it had before it left."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    await _left_days_ago(session, (await _reserve_assets(session, conn))["Pocket 0"], 10)
    away = app_today() - timedelta(days=5)
    held = app_today() - timedelta(days=35)
    away_total = await _total_on(session, test_workspace, away)
    held_total = await _total_on(session, test_workspace, held)

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets)])
    await session.commit()

    back = (await _reserve_assets(session, conn))["Pocket 0"]
    assert back.is_archived is False and back.sell_date is None
    assert await _total_on(session, test_workspace, away) == away_total == 100.0
    assert await _total_on(session, test_workspace, held) == held_total == 150.0
    assert await _value_today(session, back) == Decimal("50")


@pytest.mark.asyncio
async def test_a_reserve_the_user_keeps_archived_still_records_its_amount(
    session: AsyncSession, test_user, test_workspace
):
    """Back at 200 while the user keeps it archived, a gone reserve stays
    archived and sold, yet stores 200, so a later restore shows it."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    await update_asset(
        session, gone.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=True)
    )
    await session.commit()
    await _left_days_ago(session, gone, 10)
    left_on = gone.sell_date

    grown = [_reserved("p0", "Pocket 0", "BRL", "200"), *pockets[1:]]
    await _sync_reserve_assets(session, test_user.id, conn, [(account, grown)])
    await session.commit()

    kept = (await _reserve_assets(session, conn))["Pocket 0"]
    assert kept.is_archived is True
    assert kept.sell_date == left_on
    assert await _value_today(session, kept) == Decimal("200")

    await update_asset(
        session, kept.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=False)
    )
    await session.commit()
    away = app_today() - timedelta(days=5)
    assert await _total_on(session, test_workspace, away) == 100.0
    assert await _total_on(session, test_workspace, app_today()) == 300.0


@pytest.mark.asyncio
async def test_a_rebound_account_keeps_its_reserve_assets(
    session: AsyncSession, test_user, test_workspace
):
    """A provider that gives the account a new id keeps its reserves: the
    assets take the new keys, so a changed amount replaces the old one."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    before = {name: a.id for name, a in (await _reserve_assets(session, conn)).items()}

    await _rebind_account(session, conn, account, "acc-50-new")
    grown = [_reserved("p0", "Pocket 0", "BRL", "120"), *pockets[1:]]
    await _sync_reserve_assets(session, test_user.id, conn, [(account, grown)])
    await session.commit()

    after = await _reserve_assets(session, conn)
    assert {name: a.id for name, a in after.items()} == before
    assert all(not a.is_archived for a in after.values())
    assert after["Pocket 0"].external_id == _reserve_asset_external_id(
        conn, "acc-50-new", grown[0]
    )
    assert await _total_on(session, test_workspace, app_today()) == 220.0


@pytest.mark.asyncio
async def test_a_rebound_plugin_account_takes_its_unscoped_reserve_keys(
    session: AsyncSession, test_user, test_workspace
):
    """A plugin asset still under the key from before the connection scope
    moves with its account, so the next sync does not add it again."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    conn.provider = "plugin:demo-bank"
    conn.settings = {"reserves_as_assets": True}
    await session.flush()
    account = Account(external_id="a", name="Plugin account")
    kept = _reserved("r", "Kept", "BRL", "100")
    await _sync_reserve_assets(session, test_user.id, conn, [(account, [kept])])
    asset = (await _reserve_assets(session, conn))["Kept"]
    asset.external_id = _reserve_asset_external_id(conn, "a", kept, scoped=False)
    await session.flush()

    await _rebind_account(session, conn, account, "b")
    await _sync_reserve_assets(session, test_user.id, conn, [(account, [kept])])

    after = await _reserve_assets(session, conn)
    assert len(after) == 1
    assert after["Kept"].id == asset.id
    assert after["Kept"].external_id == _reserve_asset_external_id(conn, "b", kept)


@pytest.mark.asyncio
@pytest.mark.parametrize("old_id, new_id", [("a", "bb"), ("bb", "a")])
async def test_a_rebind_across_the_key_length_limit_keeps_the_asset(
    session: AsyncSession, test_user, test_workspace, old_id, new_id
):
    """A key of exactly 255 characters is hashed under a longer account id,
    and a hashed one turns plain under a shorter one: either way the same
    asset carries on."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    await _switch(session, conn, test_workspace, True)
    account = Account(external_id=old_id, name="Edge")
    fill = 255 - len(_reserve_asset_external_id(conn, "a", _reserved("", "x", "BRL", "1")))
    pocket = _reserved("r" * fill, "Edge pocket", "BRL", "50")
    assert len(_reserve_asset_external_id(conn, "a", pocket)) == 255
    await _sync_reserve_assets(session, test_user.id, conn, [(account, [pocket])])
    asset = (await _reserve_assets(session, conn))["Edge pocket"]

    await _rebind_account(session, conn, account, new_id)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, [pocket])])

    edges = (
        await session.scalars(
            select(Asset)
            .where(Asset.connection_id == conn.id, Asset.name == "Edge pocket")
            .execution_options(populate_existing=True)
        )
    ).all()
    assert [a.id for a in edges] == [asset.id]
    assert edges[0].is_archived is False
    assert edges[0].external_id == _reserve_asset_external_id(conn, new_id, pocket)


@pytest.mark.asyncio
async def test_switching_off_and_on_keeps_the_past_of_a_reserve_already_gone(
    session: AsyncSession, test_user, test_workspace
):
    """Off drops the sync's sale date; back on puts it back, so the days the
    reserve was held count again and the days since it left still do not."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    await _left_days_ago(session, (await _reserve_assets(session, conn))["Pocket 0"], 10)
    held = app_today() - timedelta(days=35)
    away = app_today() - timedelta(days=5)
    assert await _total_on(session, test_workspace, held) == 150.0

    await _switch(session, conn, test_workspace, False)
    await _switch(session, conn, test_workspace, True)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()

    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    assert gone.is_archived is True
    assert gone.sell_date == app_today() - timedelta(days=10)
    assert await _total_on(session, test_workspace, held) == 150.0
    assert await _total_on(session, test_workspace, away) == 100.0

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets)])
    await session.commit()
    assert await _total_on(session, test_workspace, away) == 100.0
    back = (await _reserve_assets(session, conn))["Pocket 0"]
    assert back.is_archived is False and back.sell_date is None


@pytest.mark.asyncio
async def test_a_restore_while_off_is_not_undone_by_switching_on(
    session: AsyncSession, test_user, test_workspace
):
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    await _switch(session, conn, test_workspace, False)
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    await update_asset(
        session, gone.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=False)
    )
    await session.commit()

    await _switch(session, conn, test_workspace, True)

    restored = (await _reserve_assets(session, conn))["Pocket 0"]
    assert restored.is_archived is False
    assert restored.sell_date is None


@pytest.mark.asyncio
async def test_a_second_absence_while_user_archived_stays_out_of_the_past(
    session: AsyncSession, test_user, test_workspace
):
    """Gone, back at 200 and gone again while the user keeps it archived:
    restored later, the second absence reads zero, not 200."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    await update_asset(
        session, gone.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=True)
    )
    await session.commit()
    await _left_days_ago(session, gone, 10)
    session.add(AssetValue(
        asset_id=gone.id, amount=Decimal("200"),
        date=app_today() - timedelta(days=5), source="sync",
    ))
    await session.commit()

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    await update_asset(
        session, gone.id, test_workspace.id, test_user.id, AssetUpdate(is_archived=False)
    )
    await session.commit()

    assert await _value_today(session, gone) == Decimal("0")
    assert await _total_on(session, test_workspace, app_today()) == 100.0


@pytest.mark.asyncio
async def test_a_sync_values_reserves_in_cents_like_the_switch(
    session: AsyncSession, test_user, test_workspace
):
    conn, account, _ = await _fifties(session, test_user, test_workspace)
    odd = _reserved("odd", "Odd", "BRL", "1.234567")

    await _sync_reserve_assets(session, test_user.id, conn, [(account, [odd])])
    await session.commit()

    assert await _value_today(session, (await _reserve_assets(session, conn))["Odd"]) == Decimal("1.23")


@pytest.mark.asyncio
async def test_a_user_archive_while_off_drops_the_kept_sale_date(
    session: AsyncSession, test_user, test_workspace
):
    """Restored then archived again by the user while off, a gone reserve is
    the user's: switching on does not bring the sync's sale date back."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    await _switch(session, conn, test_workspace, False)
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    for archived in (False, True):
        await update_asset(
            session, gone.id, test_workspace.id, test_user.id,
            AssetUpdate(is_archived=archived),
        )
        await session.commit()

    await _switch(session, conn, test_workspace, True)

    after = (await _reserve_assets(session, conn))["Pocket 0"]
    assert after.is_archived is True
    assert after.sell_date is None


@pytest.mark.asyncio
async def test_a_reserve_amount_past_any_column_does_not_stop_the_sync(
    session: AsyncSession, test_user, test_workspace
):
    conn, account, _ = await _fifties(session, test_user, test_workspace)
    huge = _reserved("huge", "Huge", "BRL", "1")
    huge.amount = Decimal("1e30")

    await _sync_reserve_assets(session, test_user.id, conn, [(account, [huge])])

    assert await _value_today(session, (await _reserve_assets(session, conn))["Huge"]) is None


@pytest.mark.asyncio
async def test_a_deleted_connections_reserve_takes_its_kept_sale_date_back(
    session: AsyncSession, test_user, test_workspace
):
    """Gone, switched off, then left behind by a deleted connection: the
    reserve that adopts it again keeps the days it was gone at zero."""
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    await _left_days_ago(session, (await _reserve_assets(session, conn))["Pocket 0"], 10)
    await _switch(session, conn, test_workspace, False)
    orphan = (await _reserve_assets(session, conn))["Pocket 0"]
    orphan.connection_id = None  # what deleting the connection leaves
    await session.commit()
    await _switch(session, conn, test_workspace, True)  # the new connection's
    assert orphan.sell_date is None

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets)])
    await session.commit()

    back = (await _reserve_assets(session, conn))["Pocket 0"]
    assert back.id == orphan.id
    assert back.is_archived is False and back.sell_date is None
    assert await _total_on(session, test_workspace, app_today() - timedelta(days=5)) == 100.0
    assert await _total_on(session, test_workspace, app_today() - timedelta(days=35)) == 150.0


@pytest.mark.asyncio
async def test_a_reserve_gone_for_good_gets_one_zero_per_absence(
    session: AsyncSession, test_user, test_workspace
):
    conn, account, pockets = await _fifties(session, test_user, test_workspace)
    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()
    gone = (await _reserve_assets(session, conn))["Pocket 0"]
    await _left_days_ago(session, gone, 10)
    await session.execute(
        delete(AssetValue).where(AssetValue.asset_id == gone.id, AssetValue.date == app_today())
    )
    session.add(AssetValue(
        asset_id=gone.id, amount=Decimal("0"),
        date=app_today() - timedelta(days=9), source="sync",
    ))
    await session.commit()

    await _sync_reserve_assets(session, test_user.id, conn, [(account, pockets[1:])])
    await session.commit()

    assert await _value_today(session, gone) is None


# Timelines: each sync runs as if today were that many days back, so a test
# follows a reserve the way the daily syncs see it.


@contextmanager
def _on(days_ago: int):
    day = app_today() - timedelta(days=days_ago)
    with patch("app.services.connection_service.app_today", return_value=day):
        yield day


async def _timeline(session, test_user, test_workspace):
    """A connection with the switch on and one account, its reserves to come."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account([]))
    conn.settings = {**(conn.settings or {}), "reserves_as_assets": True}
    await session.commit()
    return conn, Account(external_id="acc-tl", name="Timeline")


async def _report(session, test_user, conn, account, days_ago, *amounts):
    """A sync that day whose complete list has the pocket at ``amounts``, or not."""
    reserves = [_reserved("p", "Pocket", "BRL", amount) for amount in amounts]
    with _on(days_ago):
        await _sync_reserve_assets(session, test_user.id, conn, [(account, reserves)])
    await session.commit()


async def _switch_on_day(session, conn, test_workspace, on: bool, days_ago: int):
    with _on(days_ago):
        await _switch(session, conn, test_workspace, on)


async def _set_archived(session, test_user, test_workspace, asset, archived: bool):
    await update_asset(
        session, asset.id, test_workspace.id, test_user.id,
        AssetUpdate(is_archived=archived),
    )
    await session.commit()


async def _pocket(session, conn) -> Asset:
    return (await _reserve_assets(session, conn))["Pocket"]


async def _day_total(session, test_workspace, days_ago: int) -> float:
    return await _total_on(session, test_workspace, app_today() - timedelta(days=days_ago))


@pytest.mark.asyncio
async def test_a_restore_while_off_survives_the_syncs_and_the_switch_back_on(
    session: AsyncSession, test_user, test_workspace
):
    """Off, a sync archives nothing: the asset the user restored stays, with
    the amounts the syncs report, and switching on leaves it be."""
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    await _switch_on_day(session, conn, test_workspace, False, 30)
    await _set_archived(session, test_user, test_workspace, await _pocket(session, conn), False)

    await _report(session, test_user, conn, account, 20, "120")

    assert (await _pocket(session, conn)).is_archived is False
    assert await _day_total(session, test_workspace, 15) == 120.0

    await _switch_on_day(session, conn, test_workspace, True, 10)

    after = await _pocket(session, conn)
    assert after.is_archived is False and after.sell_date is None


@pytest.mark.asyncio
async def test_a_reserve_the_user_archived_while_there_records_its_absence(
    session: AsyncSession, test_user, test_workspace
):
    """Archived by the user while still reported, a reserve that leaves and
    comes back is restored with the days it was gone at zero."""
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    await _set_archived(session, test_user, test_workspace, await _pocket(session, conn), True)

    await _report(session, test_user, conn, account, 30)
    await _report(session, test_user, conn, account, 20, "150")
    kept = await _pocket(session, conn)
    assert kept.is_archived is True and kept.sell_date is None
    await _set_archived(session, test_user, test_workspace, kept, False)

    assert await _day_total(session, test_workspace, 35) == 100.0
    assert await _day_total(session, test_workspace, 25) == 0.0
    assert await _day_total(session, test_workspace, 15) == 150.0


@pytest.mark.asyncio
async def test_a_reserve_that_leaves_while_off_is_sold_that_day_once_back_on(
    session: AsyncSession, test_user, test_workspace
):
    """Gone while the switch is off: back on, its past counts up to the day
    it left and not after, like one that left before the switch went off."""
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    await _switch_on_day(session, conn, test_workspace, False, 30)
    await _report(session, test_user, conn, account, 20)
    await _report(session, test_user, conn, account, 15)

    await _switch_on_day(session, conn, test_workspace, True, 10)

    gone = await _pocket(session, conn)
    assert gone.is_archived is True
    assert gone.sell_date == app_today() - timedelta(days=20)
    assert await _day_total(session, test_workspace, 35) == 100.0
    assert await _day_total(session, test_workspace, 25) == 100.0
    assert await _day_total(session, test_workspace, 18) == 0.0


@pytest.mark.asyncio
async def test_a_reserve_back_while_off_keeps_its_days_away_at_zero(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    await _switch_on_day(session, conn, test_workspace, False, 30)
    await _report(session, test_user, conn, account, 25)
    await _report(session, test_user, conn, account, 20, "80")
    await _switch_on_day(session, conn, test_workspace, True, 10)

    await _report(session, test_user, conn, account, 5, "80")

    back = await _pocket(session, conn)
    assert back.is_archived is False and back.sell_date is None
    assert await _day_total(session, test_workspace, 35) == 100.0
    assert await _day_total(session, test_workspace, 22) == 0.0
    assert await _day_total(session, test_workspace, 15) == 80.0


@pytest.mark.asyncio
async def test_a_sync_with_the_switch_off_makes_restores_and_adopts_nothing(
    session: AsyncSession, test_user, test_workspace
):
    """Off, a new reserve gets no asset, an archived one stays archived, and
    a deleted connection's asset is neither adopted nor valued."""
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    await _switch_on_day(session, conn, test_workspace, False, 30)
    archived = await _pocket(session, conn)

    with _on(20):
        await _sync_reserve_assets(session, test_user.id, conn, [(account, [
            _reserved("p", "Pocket", "BRL", "100"), _reserved("n", "New", "BRL", "50"),
        ])])
    await session.commit()

    assets = await _reserve_assets(session, conn)
    assert set(assets) == {"Pocket"}
    assert assets["Pocket"].is_archived is True
    assert assets["Pocket"].id == archived.id

    assets["Pocket"].connection_id = None  # what deleting the connection leaves
    await session.commit()
    await _report(session, test_user, conn, account, 10, "90")

    orphan = await session.get(Asset, archived.id, populate_existing=True)
    assert orphan.connection_id is None
    day_ten = app_today() - timedelta(days=10)
    assert await session.scalar(
        select(AssetValue.amount).where(
            AssetValue.asset_id == orphan.id, AssetValue.date == day_ten
        )
    ) is None


@pytest.mark.asyncio
async def test_a_reserve_gets_one_zero_on_the_day_it_leaves_each_time(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    for day in (30, 29, 28):
        await _report(session, test_user, conn, account, day)
    await _report(session, test_user, conn, account, 20, "70")
    for day in (10, 9):
        await _report(session, test_user, conn, account, day)

    pocket = await _pocket(session, conn)
    zeros = (await session.scalars(
        select(AssetValue.date).where(
            AssetValue.asset_id == pocket.id, AssetValue.amount == 0
        ).order_by(AssetValue.date)
    )).all()
    assert zeros == [app_today() - timedelta(days=30), app_today() - timedelta(days=10)]
    assert pocket.sell_date == app_today() - timedelta(days=10)
    assert await _day_total(session, test_workspace, 25) == 0.0
    assert await _day_total(session, test_workspace, 15) == 70.0


@pytest.mark.asyncio
async def test_a_sale_date_the_user_entered_stops_the_record(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _timeline(session, test_user, test_workspace)
    await _report(session, test_user, conn, account, 40, "100")
    pocket = await _pocket(session, conn)
    sold_on = app_today() - timedelta(days=35)
    await update_asset(
        session, pocket.id, test_workspace.id, test_user.id, AssetUpdate(sell_date=sold_on)
    )
    await session.commit()

    await _report(session, test_user, conn, account, 30)
    await _report(session, test_user, conn, account, 20, "60")

    pocket = await _pocket(session, conn)
    assert pocket.sell_date == sold_on
    count = await session.scalar(
        select(func.count()).select_from(AssetValue).where(AssetValue.asset_id == pocket.id)
    )
    assert count == 1
