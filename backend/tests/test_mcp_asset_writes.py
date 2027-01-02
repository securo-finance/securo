"""Manual-asset MCP writes: sale fields, ticker, dated value, purchase lots (#1260)."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_value import FILLED_SOURCES, AssetValue
from app.models.transaction import Transaction
from app.schemas.asset import AssetValueCreate
from app.services import asset_service
import mcp_server.tools  # noqa: F401 - registers the tools
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

PREFIX = "Buy order - "


@pytest_asyncio.fixture
async def external(test_user, test_workspace) -> CallContext:
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)


async def _run(tool_name, session, ctx, **kwargs):
    return await REGISTRY[tool_name].handler(session=session, ctx=ctx, **kwargs)


async def _asset(session, test_user, test_workspace, **fields) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        **{
            "name": "ACME",
            "type": "investment",
            "currency": "USD",
            "valuation_method": "manual",
            "source": "manual",
            **fields,
        },
    )
    session.add(asset)
    await session.commit()
    return asset


async def _values(session, asset_id) -> list[tuple[date, Decimal]]:
    rows = await session.execute(
        select(AssetValue.date, AssetValue.amount)
        .where(AssetValue.asset_id == asset_id)
        .order_by(AssetValue.date, AssetValue.amount)
    )
    return [(d, a) for d, a in rows.all()]


async def _debit(session, account, description, day, amount, **fields):
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=account.user_id,
            workspace_id=account.workspace_id,
            account_id=account.id,
            description=description,
            amount=Decimal(amount),
            currency=fields.pop("currency", "USD"),
            date=day,
            effective_date=day,
            type=fields.pop("type", "debit"),
            source="manual",
            **fields,
        )
    )
    await session.commit()


@pytest.mark.parametrize(
    ("kwargs", "gain", "basis"),
    [
        ({"sell_date": "2025-03-01", "sell_price": 130.1, "current_value": 90}, 30.0, "sell_price"),
        ({"current_value": 90}, -10.1, "current_value"),
        ({"sell_date": "2025-03-01", "current_value": 90}, None, None),
    ],
)
async def test_create_previews_implied_gain_and_stores_sale(
    session, external, kwargs, gain, basis
):
    args = {"name": "Car", "type": "vehicle", "currency": "USD", "purchase_price": 100.1, **kwargs}
    preview = await _run("propose_create_asset", session, external, **args)
    if gain is None:
        assert "implied_gain_loss" not in preview
    else:
        assert preview["implied_gain_loss"] == {"amount": gain, "currency": "USD", "basis": basis}
    assert (await session.scalars(select(Asset))).all() == []

    applied = await _run("propose_create_asset", session, external, apply=True, **args)
    asset = await session.get(Asset, uuid.UUID(applied["id"]))
    assert asset.sell_date == (date(2025, 3, 1) if "sell_date" in kwargs else None)
    assert asset.sell_price == (Decimal("130.10") if "sell_price" in kwargs else None)


async def test_create_refuses_sale_before_purchase(session, external):
    result = await _run(
        "propose_create_asset",
        session,
        external,
        name="Car",
        type="vehicle",
        purchase_date="2025-02-01",
        sell_date="2025-01-01",
    )
    assert "cannot be after" in result["error"]


async def test_update_sets_todays_value_replacing_the_same_day(
    session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    session.add(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("10"),
            date=app_today(),
            source="manual",
        )
    )
    await session.commit()
    args = {"asset_id": str(asset.id), "current_value": 25}

    preview = await _run("propose_update_asset", session, external, **args)
    assert preview["changes"]["value_entry"] == {"amount": 25.0, "date": app_today().isoformat()}
    assert preview["replaced_values"] == [10.0]
    assert await _values(session, asset.id) == [(app_today(), Decimal("10"))]

    applied = await _run("propose_update_asset", session, external, apply=True, **args)
    assert applied["applied"] is True
    assert await _values(session, asset.id) == [(app_today(), Decimal("25"))]


async def test_update_ticker_and_dated_value_together(
    session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    applied = await _run(
        "propose_update_asset",
        session,
        external,
        asset_id=str(asset.id),
        ticker=" acme3 ",
        ticker_exchange="B3",
        current_value=40,
        current_value_date="2025-05-05",
        apply=True,
    )
    assert applied["applied"] is True
    assert applied["warnings"]
    await session.refresh(asset)
    assert (asset.ticker, asset.ticker_exchange) == ("ACME3", "B3")
    assert asset.valuation_method == "manual"
    assert await _values(session, asset.id) == [(date(2025, 5, 5), Decimal("40"))]

    again = await _run(
        "propose_update_asset", session, external, asset_id=str(asset.id), current_value=1
    )
    assert "market-priced" in again["error"]


async def test_update_value_date_rules(session, external, test_user, test_workspace):
    asset = await _asset(session, test_user, test_workspace)
    for kwargs, message in (
        ({"current_value_date": "2025-01-01"}, "requires current_value"),
        (
            {"current_value": 1, "current_value_date": str(app_today() + timedelta(days=1))},
            "future",
        ),
        ({"current_value": -1}, "negative"),
    ):
        result = await _run(
            "propose_update_asset", session, external, asset_id=str(asset.id), **kwargs
        )
        assert message in result["error"]


LOTS = [
    {"ticker": "acme", "date": "2025-02-01", "amount": 50.25},
    {"ticker": "ACME", "date": "2025-01-01", "amount": 100},
    {"ticker": "ACME", "date": "2025-02-01", "amount": 0.25},
    {"ticker": "OTHER", "date": "2025-01-15", "amount": 999},
]


async def test_backfill_lots_writes_one_cumulative_value_per_date(
    session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    args = {"asset_id": str(asset.id), "lots": LOTS}

    preview = await _run("propose_asset_purchase_backfill", session, external, **args)
    assert preview["changes"] == {"purchase_date": "2025-01-01", "purchase_price": 150.5}
    assert preview["other_tickers"] == ["OTHER"]
    assert await _values(session, asset.id) == []

    applied = await _run(
        "propose_asset_purchase_backfill", session, external, apply=True, **args
    )
    assert applied["values_created"] == 2
    assert await _values(session, asset.id) == [
        (date(2025, 1, 1), Decimal("100")),
        (date(2025, 2, 1), Decimal("150.5")),
    ]

    again = await _run("propose_asset_purchase_backfill", session, external, apply=True, **args)
    assert again["error"] == "no changes provided"


def _lot(day, amount=100):
    return {"ticker": "ACME", "date": day, "amount": amount}


async def _backfill(session, ctx, asset, lots, **kwargs):
    return await _run(
        "propose_asset_purchase_backfill",
        session,
        ctx,
        asset_id=str(asset.id),
        lots=lots,
        apply=True,
        **kwargs,
    )


async def _figures(client, auth_headers, asset):
    read = (await client.get(f"/api/assets/{asset.id}", headers=auth_headers)).json()
    return read["purchase_price"], read["current_value"], read["gain_loss"]


async def _value(session, asset, day, amount, source="manual"):
    session.add(
        AssetValue(
            asset_id=asset.id,
            workspace_id=asset.workspace_id,
            amount=Decimal(amount),
            date=day,
            source=source,
        )
    )
    await session.commit()


async def test_second_backfill_keeps_price_and_totals_in_step(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01")])
    both = [_lot("2025-01-01"), _lot("2025-02-01")]

    refused = await _backfill(session, external, asset, both)
    assert "overwrite_purchase_fields" in refused["error"]
    assert await _figures(client, auth_headers, asset) == (100.0, 100.0, 0.0)

    await _backfill(session, external, asset, both, overwrite_purchase_fields=True)
    assert await _figures(client, auth_headers, asset) == (200.0, 200.0, 0.0)


async def test_earlier_lot_rewrites_the_later_totals(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    later = [_lot("2025-02-01"), _lot("2025-03-01")]
    await _backfill(session, external, asset, later)

    result = await _backfill(
        session,
        external,
        asset,
        [_lot("2025-01-01"), *later],
        overwrite_purchase_fields=True,
    )
    assert [v["date"] for v in result["removed_values"]] == ["2025-02-01", "2025-03-01"]
    assert await _values(session, asset.id) == [
        (date(2025, 1, 1), Decimal("100")),
        (date(2025, 2, 1), Decimal("200")),
        (date(2025, 3, 1), Decimal("300")),
    ]
    assert await _figures(client, auth_headers, asset) == (300.0, 300.0, 0.0)


async def test_purchase_after_a_valuation_leaves_it_unless_asked(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    yesterday = app_today() - timedelta(days=1)
    await _value(session, asset, yesterday, "1500")
    lots = [_lot(str(app_today()), 1000)]

    kept = await _backfill(session, external, asset, lots)
    assert kept["skipped_values"] == [
        {"date": str(app_today()), "amount": 1000.0, "existing": 1500.0}
    ]
    assert kept["result"] == {"purchase_price": 1000.0, "current_value": 1500.0}
    assert await _figures(client, auth_headers, asset) == (1000.0, 1500.0, 500.0)

    replaced = await _backfill(session, external, asset, lots, replace_valuations=True)
    assert replaced["result"]["current_value"] == 1000.0
    assert await _figures(client, auth_headers, asset) == (1000.0, 1000.0, 0.0)


@pytest.mark.parametrize("source", sorted(FILLED_SOURCES))
async def test_a_filled_in_price_is_not_a_valuation(
    session, external, test_user, test_workspace, source
):
    asset = await _asset(session, test_user, test_workspace, source="pluggy")
    yesterday = app_today() - timedelta(days=1)
    await _value(session, asset, yesterday, "1500", source=source)

    dated = await _run(
        "propose_asset_purchase_backfill",
        session,
        external,
        asset_id=str(asset.id),
        values=[{"date": str(yesterday - timedelta(days=1)), "amount": 900}],
        force=True,
    )
    assert dated["result"]["current_value"] == 900.0

    # One bought before the filled-in day, whose price is then the newest row.
    earlier = _lot(str(yesterday - timedelta(days=1)), 1000)
    lots = await _backfill(session, external, asset, [earlier], force=True)
    assert lots["result"]["current_value"] == 1000.0

    both = [earlier, _lot(str(app_today()), 500)]
    lots = await _backfill(
        session, external, asset, both, force=True, overwrite_purchase_fields=True
    )
    assert lots["skipped_values"] == []
    assert lots["result"]["current_value"] == 1500.0


async def test_backfill_refuses_differing_fields_without_overwrite(
    session, external, test_user, test_workspace
):
    asset = await _asset(
        session,
        test_user,
        test_workspace,
        purchase_date=date(2024, 6, 1),
        purchase_price=Decimal("7"),
    )
    refused = await _backfill(session, external, asset, LOTS)
    assert "purchase_price is 7" in refused["error"]
    assert await _values(session, asset.id) == []


async def test_apply_from_an_old_preview_respects_later_edits(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    preview = await _run(
        "propose_asset_purchase_backfill",
        session,
        external,
        asset_id=str(asset.id),
        lots=[_lot("2025-01-01")],
    )
    url = f"/api/assets/{asset.id}/backfill"
    await _value(session, asset, date(2025, 1, 1), "80")
    asset.purchase_price = Decimal("7")
    await session.commit()

    stale = await client.post(url, headers=auth_headers, json=preview["lot_backfill"])
    assert stale.status_code == 422
    assert await _values(session, asset.id) == [(date(2025, 1, 1), Decimal("80"))]

    asset.purchase_price = None
    await session.commit()
    applied = await client.post(url, headers=auth_headers, json=preview["lot_backfill"])
    assert applied.json()["values_created"] == 0
    assert await _values(session, asset.id) == [(date(2025, 1, 1), Decimal("80"))]


async def test_a_valuation_takes_over_the_cost_total_of_its_day(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01")])
    response = await client.post(
        f"/api/assets/{asset.id}/values",
        headers=auth_headers,
        json={"amount": 130, "date": "2025-01-01"},
    )
    assert response.status_code == 201
    assert await _values(session, asset.id) == [(date(2025, 1, 1), Decimal("130"))]


@pytest.mark.parametrize("path", ["add", "replace_day", "explicit_backfill"])
async def test_a_valuation_takes_over_later_cost_totals(
    client, auth_headers, session, external, test_user, test_workspace, path
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01"), _lot("2025-03-01")])
    base = f"/api/assets/{asset.id}"
    value = {"amount": 150, "date": "2025-02-01"}
    if path == "explicit_backfill":
        response = await client.post(f"{base}/backfill", headers=auth_headers, json={"values": [value]})
    else:
        query = "?replace_day=true" if path == "replace_day" else ""
        response = await client.post(f"{base}/values{query}", headers=auth_headers, json=value)
    assert response.is_success
    assert await _values(session, asset.id) == [
        (date(2025, 1, 1), Decimal("100")),
        (date(2025, 2, 1), Decimal("150")),
    ]
    assert await _figures(client, auth_headers, asset) == (200.0, 150.0, -50.0)


async def test_regenerating_a_growth_rule_takes_over_the_cost_totals(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01"), _lot("2026-03-01")])
    asset.valuation_method = "growth_rule"
    asset.growth_type, asset.growth_rate, asset.growth_frequency = "percentage", Decimal("10"), "yearly"
    await session.commit()

    response = await client.patch(
        f"/api/assets/{asset.id}?regenerate_growth=true", headers=auth_headers, json={}
    )
    assert response.is_success
    rows = await session.execute(
        select(AssetValue.date, AssetValue.source)
        .where(AssetValue.asset_id == asset.id, AssetValue.date <= date(2026, 3, 1))
        .order_by(AssetValue.date)
    )
    # The first growth value is a year after the purchase: the total before it stays.
    assert rows.all() == [(date(2025, 1, 1), "cost"), (date(2026, 1, 1), "rule")]


async def test_explicit_backfill_preview_names_the_cost_totals_it_deletes(
    session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01"), _lot("2025-03-01")])

    preview = await _run(
        "propose_asset_purchase_backfill",
        session,
        external,
        asset_id=str(asset.id),
        values=[{"date": "2025-02-01", "amount": 150}],
    )
    assert [row["date"] for row in preview["removed_values"]] == ["2025-03-01"]


async def test_regenerate_preview_names_the_cost_totals_it_deletes(
    session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01"), _lot("2026-03-01")])
    asset.valuation_method = "growth_rule"
    asset.growth_type, asset.growth_frequency = "percentage", "yearly"
    asset.growth_rate = Decimal("10")
    await session.commit()

    preview = await _run(
        "propose_update_asset",
        session,
        external,
        asset_id=str(asset.id),
        regenerate_growth=True,
    )
    assert [row["date"] for row in preview["removed_values"]] == ["2026-03-01"]


async def test_explicit_value_equal_to_a_cost_total_is_saved(
    client, auth_headers, session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01"), _lot("2025-03-01")])

    response = await client.post(
        f"/api/assets/{asset.id}/backfill",
        headers=auth_headers,
        json={"values": [{"date": "2025-01-01", "amount": 100}]},
    )
    assert response.json()["values_created"] == 1
    assert await _values(session, asset.id) == [(date(2025, 1, 1), Decimal("100"))]
    assert (await _figures(client, auth_headers, asset))[1] == 100.0


async def test_update_preview_names_the_cost_totals_it_replaces(
    session, external, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _backfill(session, external, asset, [_lot("2025-01-01"), _lot("2025-03-01")])

    preview = await _run(
        "propose_update_asset",
        session,
        external,
        asset_id=str(asset.id),
        current_value=130,
        current_value_date="2025-01-01",
    )
    assert preview["replaced_values"] == [100.0]
    assert [row["date"] for row in preview["removed_values"]] == ["2025-03-01"]


async def test_backfill_preview_value_matches_what_is_read(
    session, external, test_user, test_workspace
):
    async def preview(asset, **kwargs):
        result = await _run(
            "propose_asset_purchase_backfill", session, external, asset_id=str(asset.id), **kwargs
        )
        return result["result"]["current_value"]

    # No value rows: the holding reads as its purchase price.
    bare = await _asset(session, test_user, test_workspace)
    assert await preview(bare, purchase_price=100) == 100.0

    # Two amounts on the newest day have no order, so none is promised.
    valued = await _asset(session, test_user, test_workspace, name="B")
    await _value(session, valued, date(2025, 1, 1), "100")
    assert await preview(valued, values=[{"date": "2025-01-01", "amount": 200}]) is None


async def test_replaced_day_is_answered_even_if_replaced_again_at_once(
    session, test_user, test_workspace, monkeypatch
):
    """Another request for the same day deletes the row right after the commit."""
    asset = await _asset(session, test_user, test_workspace)
    commit = session.commit

    async def commit_then_replaced():
        await commit()
        await session.execute(delete(AssetValue).where(AssetValue.asset_id == asset.id))
        await commit()

    monkeypatch.setattr(session, "commit", commit_then_replaced)
    saved = await asset_service.replace_asset_value_for_day(
        session,
        asset.id,
        test_workspace.id,
        AssetValueCreate(amount=Decimal("5"), date=date(2025, 1, 1)),
    )
    assert saved is not None and saved.amount == 5.0


async def test_backfill_derives_lots_from_matching_debits_only(
    session, external, test_user, test_workspace, test_account
):
    asset = await _asset(session, test_user, test_workspace, name="ACME holding")
    day = date(2025, 4, 1)
    await _debit(session, test_account, "buy ORDER - ACME, 3 units", day, "30")
    await _debit(session, test_account, f"{PREFIX}ACME", day, "20", is_ignored=True)
    await _debit(session, test_account, f"{PREFIX}ACME", day, "40", type="credit")
    await _debit(session, test_account, f"Fee {PREFIX}ACME", day, "50")
    await _debit(session, test_account, f"{PREFIX}OTHER", day, "60")
    args = {"asset_id": str(asset.id), "description_prefix": PREFIX}

    unmatched = await _run("propose_asset_purchase_backfill", session, external, **args)
    assert unmatched["other_tickers"] == ["ACME", "OTHER"]

    preview = await _run(
        "propose_asset_purchase_backfill", session, external, ticker="ACME", **args
    )
    assert preview["values"] == [{"date": "2025-04-01", "amount": 30.0}]
    assert preview["changes"]["purchase_price"] == 30.0


async def test_backfill_refuses_other_currency_debits(
    session, external, test_user, test_workspace, test_account
):
    asset = await _asset(session, test_user, test_workspace)
    await _debit(
        session, test_account, f"{PREFIX}ACME", date(2025, 4, 1), "30", currency="BRL"
    )
    result = await _run(
        "propose_asset_purchase_backfill",
        session,
        external,
        asset_id=str(asset.id),
        description_prefix=PREFIX,
    )
    assert "BRL" in result["error"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"description_prefix": "  "},
        {"lots": []},
        {"lots": LOTS, "description_prefix": PREFIX},
        {"lots": LOTS, "purchase_price": 1},
        {"purchase_price": 1, "overwrite_purchase_fields": True},
        {"lots": [{"ticker": "ACME", "date": "2999-01-01", "amount": 1}]},
        {"lots": [{"ticker": "ACME", "date": "2025-01-01", "amount": 0}]},
    ],
)
async def test_backfill_argument_errors(session, external, test_user, test_workspace, kwargs):
    asset = await _asset(session, test_user, test_workspace)
    result = await _run(
        "propose_asset_purchase_backfill", session, external, asset_id=str(asset.id), **kwargs
    )
    assert "error" in result


async def test_force_allows_synced_but_not_market_priced(
    session, external, test_user, test_workspace
):
    synced = await _asset(session, test_user, test_workspace, source="pluggy")
    priced = await _asset(
        session, test_user, test_workspace, name="P", source="pluggy", ticker="ACME"
    )
    args = {"lots": LOTS, "apply": True}

    refused = await _run(
        "propose_asset_purchase_backfill", session, external, asset_id=str(synced.id), **args
    )
    assert "synced" in refused["error"]
    market = await _run(
        "propose_asset_purchase_backfill",
        session,
        external,
        asset_id=str(priced.id),
        force=True,
        **args,
    )
    assert "market-priced" in market["error"]
    forced = await _run(
        "propose_asset_purchase_backfill",
        session,
        external,
        asset_id=str(synced.id),
        force=True,
        **args,
    )
    assert forced["applied"] is True
    assert forced["force"] is True


async def test_internal_caller_never_writes(session, test_user, test_workspace):
    asset = await _asset(session, test_user, test_workspace)
    internal = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)
    await _run(
        "propose_update_asset",
        session,
        internal,
        asset_id=str(asset.id),
        current_value=5,
        apply=True,
    )
    await _run(
        "propose_asset_purchase_backfill",
        session,
        internal,
        asset_id=str(asset.id),
        lots=LOTS,
        apply=True,
    )
    assert await _values(session, asset.id) == []


async def test_rest_replace_day_and_forced_backfill(
    client, auth_headers, viewer_auth_headers, session, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    url = f"/api/assets/{asset.id}/values?replace_day=true"
    for amount in (10, 25):
        response = await client.post(
            url, headers=auth_headers, json={"amount": amount, "date": "2025-01-01"}
        )
        assert response.status_code == 201
    assert await _values(session, asset.id) == [(date(2025, 1, 1), Decimal("25"))]
    denied = await client.post(
        url, headers=viewer_auth_headers, json={"amount": 1, "date": "2025-01-01"}
    )
    assert denied.status_code == 403

    synced = await _asset(session, test_user, test_workspace, name="S", source="pluggy")
    refused = await client.post(
        f"/api/assets/{synced.id}/values?replace_day=true",
        headers=auth_headers,
        json={"amount": 1, "date": "2025-01-01"},
    )
    assert refused.status_code == 422
    body = {"purchase_price": 5}
    assert (
        await client.post(f"/api/assets/{synced.id}/backfill", headers=auth_headers, json=body)
    ).status_code == 422
    assert (
        await client.post(
            f"/api/assets/{synced.id}/backfill",
            headers=auth_headers,
            json={**body, "force": True},
        )
    ).status_code == 200
