"""Manual holdings valued from their trades: units held x latest price (ADR 0095)."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.user import User
from app.services.asset_service import build_hand_value_series


def _day(ago: int) -> str:
    return (app_today() - timedelta(days=ago)).isoformat()


async def _create(client: AsyncClient, headers: dict, **fields) -> dict:
    body = {"name": "Private Co", "type": "stock", "currency": "BRL", "valuation_method": "manual", **fields}
    r = await client.post("/api/assets", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def _trade(client: AsyncClient, headers: dict, asset_id: str, **fields) -> dict:
    body = {"kind": "buy", "quantity": 10, "price": 2, "date": _day(100), **fields}
    r = await client.post(f"/api/assets/{asset_id}/transactions", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def _value(client: AsyncClient, headers: dict, asset_id: str, **fields):
    return await client.post(f"/api/assets/{asset_id}/values", headers=headers, json=fields)


async def _trend(client: AsyncClient, headers: dict, asset_id: str) -> dict:
    r = await client.get(f"/api/assets/{asset_id}/value-trend", headers=headers)
    return {p["date"]: p["amount"] for p in r.json()}


@pytest.mark.asyncio
async def test_quantity_on_create_opens_the_ledger(client: AsyncClient, auth_headers: dict):
    asset = await _create(
        client, auth_headers, units=100, purchase_price=200, purchase_date=_day(100)
    )
    assert asset["transaction_count"] == 1
    assert asset["units"] == 100
    assert asset["average_price"] == 2
    assert asset["current_value"] == 200
    assert asset["last_price"] == 2


@pytest.mark.asyncio
async def test_without_a_quantity_nothing_changes(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers, purchase_price=200, current_value=500)
    assert asset["transaction_count"] == 0
    assert asset["current_value"] == 500


@pytest.mark.asyncio
async def test_value_per_unit_on_a_buy_is_the_price_from_that_day(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], price=4, date=_day(200))
    out = await _trade(client, auth_headers, asset["id"], price=2, unit_value=4, date=_day(100))

    assert out["current_value"] == 80  # 20 units x 4, not x the 2 paid
    assert out["gain_loss"] == 20  # 80 - (40 + 20)
    trend = await _trend(client, auth_headers, asset["id"])
    assert trend == {_day(200): 40, _day(100): 80}


@pytest.mark.asyncio
async def test_latest_price_wins_and_backdated_trades_move_priced_values(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, date=_day(300))
    r = await _value(client, auth_headers, aid, price=5, date=_day(100))
    assert r.status_code == 201, r.text
    assert r.json()["amount"] == 50

    out = await _trade(client, auth_headers, aid, price=3, date=_day(200))
    assert out["current_value"] == 100  # 20 units x the later 5
    values = (await client.get(f"/api/assets/{aid}/values", headers=auth_headers)).json()
    assert values[0]["amount"] == 100 and values[0]["price"] == 5

    out = await _trade(client, auth_headers, aid, price=7, date=_day(50))
    assert out["current_value"] == 210  # a newer trade price replaces the entered one


@pytest.mark.asyncio
async def test_a_total_stays_the_total(client: AsyncClient, auth_headers: dict):
    """An earlier buy or split recorded later must not multiply it."""
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, date=_day(300))
    await _value(client, auth_headers, aid, amount=80, date=_day(100))
    out = await _trade(client, auth_headers, aid, price=1, date=_day(200))
    assert out["current_value"] == 80
    assert out["last_price"] == 4
    r = await client.post(
        f"/api/assets/{aid}/transactions", headers=auth_headers,
        json={"kind": "split", "old_units": 1, "new_units": 10, "date": _day(150)},
    )
    assert r.json()["current_value"] == 80
    assert r.json()["last_price"] == 0.4


@pytest.mark.asyncio
async def test_a_trade_on_the_day_of_a_total_adds_to_it(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, date=_day(300))
    await _value(client, auth_headers, aid, amount=80, date=_day(100))
    out = await _trade(client, auth_headers, aid, price=1, date=_day(100))
    assert out["current_value"] == 160


@pytest.mark.asyncio
async def test_a_price_dated_before_the_first_trade_shows_its_total(
    client: AsyncClient, auth_headers: dict
):
    """A buy moved later must not zero the valuations it left behind."""
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, date=_day(300))
    await _value(client, auth_headers, aid, price=5, date=_day(200))
    [tx] = (await client.get(f"/api/assets/{aid}/transactions", headers=auth_headers)).json()
    r = await client.patch(
        f"/api/assets/transactions/{tx['id']}", headers=auth_headers, json={"date": _day(100)}
    )
    assert r.status_code == 200, r.text
    assert (await _trend(client, auth_headers, aid))[_day(200)] == 50


@pytest.mark.asyncio
async def test_the_last_trade_waits_for_its_splits(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, date=_day(300))
    await client.post(
        f"/api/assets/{aid}/transactions", headers=auth_headers,
        json={"kind": "split", "old_units": 1, "new_units": 10, "date": _day(150)},
    )
    txs = (await client.get(f"/api/assets/{aid}/transactions", headers=auth_headers)).json()
    buy = next(t for t in txs if t["kind"] == "buy")
    r = await client.delete(f"/api/assets/transactions/{buy['id']}", headers=auth_headers)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_price_needs_units_held(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers)
    r = await _value(client, auth_headers, asset["id"], price=5, date=_day(1))
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_first_trade_turns_the_purchase_into_an_opening_buy(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(
        client, auth_headers, purchase_price=200, purchase_date=_day(300), current_value=400
    )
    # Same day as the total above: it described the opening units only.
    out = await _trade(
        client, auth_headers, asset["id"], quantity=50, price=4, date=_day(0), opening_quantity=100
    )
    assert out["transaction_count"] == 2
    assert out["units"] == 150
    assert out["total_invested"] == 400
    assert out["current_value"] == 600  # 150 x (400 / 100)


@pytest.mark.asyncio
async def test_totals_stored_before_trades_are_read_per_unit(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user: User
):
    """Data written before this change: trades through the API, totals only."""
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, date=_day(300))
    stored = await session.get(Asset, uuid.UUID(aid))
    assert stored is not None
    session.add(
        AssetValue(
            asset_id=uuid.UUID(aid),
            workspace_id=stored.workspace_id,
            amount=Decimal("90"), date=app_today() - timedelta(days=200), source="manual",
        )
    )
    await session.commit()
    out = await _trade(client, auth_headers, aid, price=3, date=_day(250))
    assert out["current_value"] == 90  # the total of its day: 20 units x 4.5
    assert out["last_price"] == 4.5


@pytest.mark.asyncio
async def test_split_on_a_manual_holding(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers)
    aid = asset["id"]
    await _trade(client, auth_headers, aid, price=20, date=_day(300))
    r = await client.post(
        f"/api/assets/{aid}/transactions", headers=auth_headers,
        json={"kind": "split", "old_units": 1, "new_units": 10, "date": _day(100)},
    )
    assert r.status_code == 201, r.text
    assert r.json()["units"] == 100
    assert r.json()["current_value"] == 200
    assert r.json()["last_price"] == 2


@pytest.mark.asyncio
async def test_deleting_the_last_trade_keeps_the_total(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers, units=10, purchase_price=20, purchase_date=_day(100))
    aid = asset["id"]
    await _value(client, auth_headers, aid, price=5, date=_day(50))
    [tx] = (await client.get(f"/api/assets/{aid}/transactions", headers=auth_headers)).json()
    r = await client.delete(f"/api/assets/transactions/{tx['id']}", headers=auth_headers)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["transaction_count"] == 0
    assert out["units"] is None
    assert out["current_value"] == 50
    assert out["purchase_price"] == 20


@pytest.mark.asyncio
async def test_wallet_net_worth_and_performance_use_the_ledger(
    client: AsyncClient, auth_headers: dict
):
    group = (
        await client.post("/api/asset-groups", headers=auth_headers, json={"name": "Private"})
    ).json()
    asset = await _create(
        client, auth_headers, units=10, purchase_price=20, purchase_date=_day(100), group_id=group["id"]
    )
    await _trade(client, auth_headers, asset["id"], price=2, unit_value=4, date=_day(20))

    groups = (await client.get("/api/asset-groups", headers=auth_headers)).json()
    assert groups[0]["current_value"] == 80
    trend = (await client.get("/api/assets/portfolio-trend", headers=auth_headers)).json()
    assert trend["trend"][-1]["_total"] == pytest.approx(80, rel=0.2)

    perf = await client.get("/api/assets/performance?period=1y", headers=auth_headers)
    assert perf.status_code == 200, perf.text
    # +100% on the first 10 units (2 -> 4), then 20 paid for what is worth 40.
    assert perf.json()["portfolio_return"] == pytest.approx(166.666667)


@pytest.mark.asyncio
async def test_a_later_valuation_replaces_the_one_of_its_day(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], date=_day(100))
    await _value(client, auth_headers, asset["id"], amount=80, date=_day(0))
    await _trade(client, auth_headers, asset["id"], date=_day(0))
    r = await _value(client, auth_headers, asset["id"], amount=200, date=_day(0))
    assert r.status_code == 201, r.text
    assert (await _trend(client, auth_headers, asset["id"]))[_day(0)] == 200


@pytest.mark.asyncio
async def test_a_split_left_before_the_first_buy_does_not_zero_a_price(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    out = await _trade(client, auth_headers, asset["id"], date=_day(100))
    split = {"kind": "split", "old_units": 1, "new_units": 10, "date": _day(90)}
    r = await client.post(
        f"/api/assets/{asset['id']}/transactions", headers=auth_headers, json=split
    )
    assert r.status_code == 201, r.text
    await _value(client, auth_headers, asset["id"], price=5, date=_day(80))
    txs = await client.get(f"/api/assets/{out['id']}/transactions", headers=auth_headers)
    buy = next(t for t in txs.json() if t["kind"] == "buy")
    r = await client.patch(
        f"/api/assets/transactions/{buy['id']}", headers=auth_headers, json={"date": _day(70)}
    )
    assert r.status_code == 200, r.text
    assert (await _trend(client, auth_headers, asset["id"]))[_day(80)] == 500


@pytest.mark.asyncio
async def test_an_opening_price_past_the_ceiling_is_refused(
    client: AsyncClient, auth_headers: dict
):
    body = {
        "name": "Private Co", "type": "stock", "currency": "BRL", "valuation_method": "manual",
        "units": 0.00000001, "purchase_price": 1000000000,
    }
    r = await client.post("/api/assets", headers=auth_headers, json=body)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_quantity_given_on_edit_opens_the_ledger(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers, purchase_price=200, purchase_date=_day(100))
    r = await client.patch(
        f"/api/assets/{asset['id']}", headers=auth_headers, json={"opening_quantity": 100}
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["transaction_count"], out["units"], out["average_price"]) == (1, 100, 2)
    assert out["current_value"] == 200

    again = await client.patch(
        f"/api/assets/{asset['id']}", headers=auth_headers, json={"opening_quantity": 5}
    )
    assert again.status_code == 422, again.text


@pytest.mark.asyncio
async def test_a_quantity_on_edit_needs_a_purchase_price(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers, current_value=500)
    r = await client.patch(
        f"/api/assets/{asset['id']}", headers=auth_headers, json={"opening_quantity": 5}
    )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_replacement_total_stays_a_total(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], date=_day(100))
    await _value(client, auth_headers, asset["id"], amount=80, date=_day(50))
    await _value(client, auth_headers, asset["id"], amount=100, date=_day(50))
    await _trade(client, auth_headers, asset["id"], date=_day(70))
    assert (await _trend(client, auth_headers, asset["id"]))[_day(50)] == 100
    values = await client.get(f"/api/assets/{asset['id']}/values", headers=auth_headers)
    assert [v["amount"] for v in values.json() if v["date"] == _day(50)] == [100]


@pytest.mark.asyncio
async def test_a_price_the_column_would_round_is_refused(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"])
    r = await _value(client, auth_headers, asset["id"], price="0.0000000000001", date=_day(0))
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("unit_value", [100000000, 100000])  # far past, and exactly 1e13
async def test_a_value_past_the_column_is_refused(
    client: AsyncClient, auth_headers: dict, unit_value: int
):
    asset = await _create(client, auth_headers)
    body = {
        "kind": "buy", "quantity": 100000000, "price": 0, "unit_value": unit_value,
        "date": _day(10),
    }
    r = await client.post(
        f"/api/assets/{asset['id']}/transactions", headers=auth_headers, json=body
    )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_day_without_units_keeps_one_total(client: AsyncClient, auth_headers: dict):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], date=_day(50))
    await _value(client, auth_headers, asset["id"], amount=80, date=_day(100))
    await _value(client, auth_headers, asset["id"], amount=100, date=_day(100))
    values = await client.get(f"/api/assets/{asset['id']}/values", headers=auth_headers)
    assert [v["amount"] for v in values.json() if v["date"] == _day(100)] == [100]


@pytest.mark.asyncio
async def test_a_huge_total_on_a_tiny_position_still_reads(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], quantity=0.00000001)
    r = await _value(client, auth_headers, asset["id"], amount=1000000000, date=_day(0))
    assert r.status_code == 201, r.text
    r = await client.get(f"/api/assets/{asset['id']}", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["current_value"] == 1000000000


@pytest.mark.asyncio
async def test_a_total_hiding_an_oversized_price_cannot_be_deleted(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    total = (await _value(client, auth_headers, asset["id"], amount=100, date=_day(10))).json()
    await _trade(
        client, auth_headers, asset["id"],
        quantity=100000000, price=0, unit_value=100000000, date=_day(10),
    )
    r = await client.delete(f"/api/assets/values/{total['id']}", headers=auth_headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_deleting_a_sale_cannot_leave_an_oversized_value(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], quantity=200000000, price=0, date=_day(30))
    out = await _trade(
        client, auth_headers, asset["id"], kind="sell", quantity=100000000, price=0, date=_day(20)
    )
    await _value(client, auth_headers, asset["id"], price=90000, date=_day(10))
    txs = await client.get(f"/api/assets/{out['id']}/transactions", headers=auth_headers)
    sale = next(t for t in txs.json() if t["kind"] == "sell")
    r = await client.delete(f"/api/assets/transactions/{sale['id']}", headers=auth_headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_value_just_under_the_ceiling_survives_the_exit(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    out = await _trade(client, auth_headers, asset["id"], quantity=10, price=0, date=_day(30))
    r = await _value(
        client, auth_headers, asset["id"], price="999999999999.999", date=_day(10)
    )
    assert r.status_code == 201, r.text
    txs = await client.get(f"/api/assets/{out['id']}/transactions", headers=auth_headers)
    r = await client.delete(
        f"/api/assets/transactions/{txs.json()[0]['id']}", headers=auth_headers
    )
    assert r.status_code == 200, r.text


def test_an_exact_replay_gives_a_typed_total_back():
    buy = AssetTransaction(kind="buy", quantity=Decimal("7"), price=Decimal("1"), date=date(2026, 1, 1))
    total = Decimal("9999999999999.999999")
    series = build_hand_value_series([(date(2026, 1, 2), total, None)], [buy], exact=True)
    assert series[-1][1] == total


@pytest.mark.asyncio
async def test_the_ceiling_is_checked_on_the_stored_price(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    body = {
        # Under the ceiling as typed; rounded to 12 decimals, over it.
        "kind": "buy", "quantity": 100000000, "price": 0,
        "unit_value": "99999.9999999999999999", "date": _day(10),
    }
    r = await client.post(
        f"/api/assets/{asset['id']}/transactions", headers=auth_headers, json=body
    )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_price_later_trades_cannot_carry_is_refused(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], quantity=1, price=0, date=_day(30))
    await _trade(client, auth_headers, asset["id"], quantity=100000000, price=0, date=_day(10))
    r = await _value(client, auth_headers, asset["id"], price=100000, date=_day(20))
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_total_too_small_to_price_stays_a_total(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], quantity=100000000, price=0, date=_day(30))
    await _value(client, auth_headers, asset["id"], amount="0.000001", date=_day(10))
    await _trade(client, auth_headers, asset["id"], quantity=1, price=0, date=_day(10))
    values = await client.get(f"/api/assets/{asset['id']}/values", headers=auth_headers)
    row = next(v for v in values.json() if v["date"] == _day(10))
    assert row["price"] is None


@pytest.mark.asyncio
async def test_a_total_too_large_to_price_refuses_a_same_day_trade(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], quantity=0.00000001, price=0, date=_day(30))
    r = await _value(client, auth_headers, asset["id"], amount=-1000000000, date=_day(10))
    assert r.status_code == 201, r.text
    body = {"kind": "buy", "quantity": 1, "price": 0, "date": _day(10)}
    r = await client.post(
        f"/api/assets/{asset['id']}/transactions", headers=auth_headers, json=body
    )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_stated_zero_is_a_write_off_in_performance(
    client: AsyncClient, auth_headers: dict
):
    asset = await _create(client, auth_headers)
    await _trade(client, auth_headers, asset["id"], date=_day(100))
    await _trade(client, auth_headers, asset["id"], price=2, unit_value=0, date=_day(20))
    perf = await client.get("/api/assets/performance?period=1y", headers=auth_headers)
    assert perf.status_code == 200, perf.text
    assert perf.json()["portfolio_return"] == pytest.approx(-100)
