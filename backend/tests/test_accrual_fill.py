"""Filling in a fixed-income holding's days before its first value from its rate (ADR 0113)."""

import types
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, cast

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.workspace_context import WorkspaceContext
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.providers import index_rates as index_rates_provider
from app.providers.base import AccrualRate, HoldingData
from app.providers.index_rates import INDEXES, IndexRatesUnavailable
from app.providers.market_price import DailyCloses
from app.providers.pluggy import _build_holding_data
from app.services import accrual_fill_service
from app.services.accrual_model import CONVENTIONS, Convention, growth_by_day
from app.services.asset_service import _get_value_as_of, _load_asset_native_values, get_asset_value_trend
from app.services.connection_service import _holding_metadata
from tests.test_price_history_backfill import _connection_id, _values

D = Decimal
PURCHASE = date(2026, 8, 25)  # a Tuesday
FIRST_VALUE = date(2026, 9, 25)  # 22 business days later: 7 Sep is a holiday
CDB_15 = {"type": "FIXED_INCOME", "subtype": "CDB", "rate": "0", "rateType": None, "fixedAnnualRate": "15.05"}
CDB_CDI = {"type": "FIXED_INCOME", "subtype": "CDB", "rate": "100", "rateType": "CDI", "fixedAnnualRate": "0"}
FIXED_15 = {"annual_rate": "15.05"}
CDI_100 = {"annual_rate": "0", "index": "CDI", "index_percent": "100"}
CDI_DAILY = D("0.0517")


def synced(terms: dict) -> Optional[dict]:
    """A holding's metadata as the sync keeps it from what Pluggy sends."""
    return _holding_metadata(_build_holding_data({"id": "cdb", **terms}))


def grown(
    rate: AccrualRate, start: date, day: date, published: Optional[dict[date, Decimal]] = None, convention: str = "BR"
) -> Decimal:
    growth = growth_by_day(rate, convention, start, day, published)
    assert growth is not None
    return growth[-1][1]


def at_15(day: date, start: date = PURCHASE) -> Decimal:
    return grown(AccrualRate(D("15.05")), start, day)


def at_cdi(day: date, percent: str = "100", start: date = PURCHASE) -> Decimal:
    return grown(AccrualRate(index="CDI", index_percent=D(percent)), start, day, every_day_cdi(start, day))


def every_day_cdi(start: date, end: date) -> dict[date, Decimal]:
    first = start - timedelta(days=10)
    return {first + timedelta(days=n): CDI_DAILY for n in range((end - first).days + 1)}


@pytest.fixture
def published(monkeypatch):
    """The CDI at 0.0517% every day; records what was asked for."""
    asked: list[tuple[str, date, date]] = []

    async def read(index: str, start: date, end: date):
        asked.append((index, start, end))
        return every_day_cdi(start, end)

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", read)
    return asked


async def _cdb(
    session: AsyncSession,
    user: User,
    workspace,
    *,
    terms: dict = CDB_15,
    gross: Optional[Decimal] = D("2024.62"),
    amount: Optional[Decimal] = None,
    first_value: date = FIRST_VALUE,
    trades: Sequence[tuple[date, str, Decimal, Decimal]] = ((PURCHASE, "buy", D(2), D(1000)),),
    issued: date = PURCHASE,
) -> Asset:
    """A CDB a connection syncs: 2 units bought at 1,000 on PURCHASE, the
    sync's placeholder on the day it was issued (what every purchase cost),
    and its first balance a month later (a CDB at 15.05% a year, as its bank
    reported it before and after tax)."""
    cost = sum((quantity * price for _, kind, quantity, price in trades if kind == "buy"), D(0)) or D(2000)
    cost = cost.quantize(D("0.01"))
    if amount is None:
        amount = D("2019.08") if gross == D("2024.62") else gross or D("2019.08")
    held = sum((quantity if kind == "buy" else -quantity for _, kind, quantity, _ in trades), D(0))
    asset = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="CDB - BANCO", type="investment",
        currency="BRL", valuation_method="manual", source="pluggy", external_id=f"cdb-{uuid.uuid4()}",
        connection_id=await _connection_id(session, user, workspace), units=held or D(2),
        purchase_date=issued, purchase_price=cost, external_metadata=synced(terms),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(asset_id=asset.id, workspace_id=workspace.id, amount=net, gross_amount=before_tax, date=day,
                   source="sync")
        for day, net, before_tax in (
            (issued, cost, cost), (first_value, amount, gross), (FIRST_VALUE + timedelta(days=2), amount, gross),
        )
    )
    session.add_all(
        AssetTransaction(asset_id=asset.id, workspace_id=workspace.id, kind=kind, quantity=quantity, price=price,
                         date=day, source="pluggy", external_id=f"t-{uuid.uuid4()}",
                         created_at=datetime(2026, 9, 25, 12, n, tzinfo=timezone.utc))
        for n, (day, kind, quantity, price) in enumerate(trades)
    )
    await session.commit()
    return asset


async def _gaps(client: AsyncClient, headers) -> list[dict]:
    resp = await client.get("/api/price-history/gaps", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["gaps"]


async def _fill(client: AsyncClient, headers, asset: Asset, rate: dict) -> dict:
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"rate": rate}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _prices(session: AsyncSession, asset: Asset) -> dict[date, Decimal]:
    return {value.date: D(str(value.price)) for value in await _values(session, asset, "accrual")}


async def _chart(session: AsyncSession, asset: Asset) -> dict[date, float]:
    """The holding's own chart."""
    points = await get_asset_value_trend(session, asset.id, asset.workspace_id)
    return {date.fromisoformat(point["date"]): point["amount"] for point in points or []}


async def _portfolio(session: AsyncSession, asset: Asset, **options) -> dict[date, float]:
    """The holding in the portfolio's chart and net worth."""
    return dict((await _load_asset_native_values(session, [asset], **options))[str(asset.id)])


async def _listed(client: AsyncClient, headers, asset: Asset) -> list[tuple[str, str, float]]:
    """The holding's list of values, oldest first."""
    resp = await client.get(f"/api/assets/{asset.id}/values", headers=headers)
    return [(value["date"], value["source"], value["amount"]) for value in reversed(resp.json())]


async def _units(session: AsyncSession, asset: Asset) -> dict[date, Decimal]:
    return {
        value.date: D(str(value.gross_amount)) / D(str(value.price))
        for value in await _values(session, asset, "accrual")
    }


# --- What is offered ------------------------------------------------------------------


async def test_a_synced_cdb_is_offered_with_the_rate_its_connection_states(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    [gap] = await _gaps(client, auth_headers)
    assert (gap["asset_id"], gap["start"], gap["end"], gap["symbol"]) == (
        str(asset.id), "2026-08-25", "2026-09-24", None,
    )
    assert gap["accrual"] == {
        "rate": {"annual_rate": 15.05, "index": None, "index_percent": 100.0},
        "indexes": ["CDI", "SELIC", "IPCA"],
    }


@pytest.mark.parametrize("terms", [CDB_15, {"type": "EQUITY", "code": "PETR4"}])
async def test_a_renamed_holding_is_offered_under_its_name(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, terms
):
    """Deposits of one bank come with the same name: the person's own tells them apart."""
    asset = await _cdb(session, test_user, test_workspace, terms=terms)
    await session.execute(update(Asset).where(Asset.id == asset.id).values(display_name="Reserve"))
    await session.commit()
    assert [gap["name"] for gap in await _gaps(client, auth_headers)] == ["Reserve"]


async def test_another_providers_deposit_needs_no_field_names_of_its_own(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """What `HoldingData` says is enough to offer it, once, and to fill it in."""
    asset = await _cdb(session, test_user, test_workspace)
    reported = HoldingData(external_id="deposit", name="Deposit", currency="BRL", current_value=D("2019.08"),
                           accrual_convention="BR", accrual_rate=AccrualRate(D("15.05")))
    asset.external_metadata = _holding_metadata(reported)
    await session.commit()
    [gap] = await _gaps(client, auth_headers)
    assert gap["accrual"]["rate"] == {"annual_rate": 15.05, "index": None, "index_percent": 100.0}
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"


async def test_a_deposit_of_another_country_is_filled_in_by_its_own_rules(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch, published
):
    """Beside a Brazilian one, which keeps its own: calendar, days a year and
    indexes come with the holding, not with the server. The other country's are
    made up, not how any bank counts."""
    rate = AccrualRate(D("15.05"))
    monkeypatch.setitem(CONVENTIONS, "MADE UP", Convention(calendar="US", days_a_year=300))
    monkeypatch.setitem(INDEXES, "OTHER", replace(INDEXES["CDI"], convention="MADE UP"))
    gross = (2000 * grown(rate, PURCHASE, FIRST_VALUE, convention="MADE UP")).quantize(D("0.01"))
    cd = await _cdb(session, test_user, test_workspace, gross=gross)
    cd.external_metadata = _holding_metadata(HoldingData(
        external_id="cd", name="CD", currency="BRL", current_value=gross, accrual_convention="MADE UP", accrual_rate=rate,
    ))
    cdb = await _cdb(session, test_user, test_workspace)
    await session.commit()
    offered = {gap["asset_id"]: gap["accrual"]["indexes"] for gap in await _gaps(client, auth_headers)}
    assert offered == {str(cd.id): ["OTHER"], str(cdb.id): ["CDI", "SELIC", "IPCA"]}

    # The other country's index is refused, and nothing is asked for it.
    assert (await _fill(client, auth_headers, cd, CDI_100))["status"] == "no_data"
    assert (await _fill(client, auth_headers, cdb, {**CDI_100, "index": "OTHER"}))["status"] == "no_data"
    assert published == []

    for asset, convention in ((cd, "MADE UP"), (cdb, "BR")):
        assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
        growth = growth_by_day(rate, convention, PURCHASE, FIRST_VALUE)
        prices = await _prices(session, asset)
        assert growth is not None
        # The bank's own values stand on the first day and the last.
        assert list(prices) == [day for day, _ in growth[1:-1]]
        assert all(abs(prices[day] - 1000 * grown_by) < D("0.02") for day, grown_by in growth[1:-1])
    # Both close on 7 September: what a day earns tells them apart.
    assert (await _prices(session, cd))[date(2026, 9, 24)] < (await _prices(session, cdb))[date(2026, 9, 24)]


def test_a_months_interest_is_counted_by_the_holdings_own_year(monkeypatch):
    """At most a month's interest and a day's may separate a rate's price from what was paid."""
    monkeypatch.setitem(CONVENTIONS, "MADE UP", Convention(calendar="US", days_a_year=360))
    closes = DailyCloses("BRL", [(date(2026, 8, 25), D(1000)), (date(2026, 8, 26), D(1001))])
    for convention, days in (("BR", 21), ("MADE UP", 30)):
        fillable = types.SimpleNamespace(unit_value=D(2000), convention=convention)
        allowed = accrual_fill_service._tolerance(cast(accrual_fill_service._Fillable, fillable), closes)
        assert allowed(D(1000)) == D("0.001") * days + D("0.001")


async def test_a_deposit_counted_in_a_way_securo_does_not_know_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    asset.external_metadata = _holding_metadata(HoldingData(
        external_id="cd", name="CD", currency="BRL", current_value=D("2019.08"), accrual_convention="XX",
        accrual_rate=AccrualRate(D("15.05")),
    ))
    await session.commit()
    assert await _gaps(client, auth_headers) == []
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "no_gap"


async def test_terms_the_connection_leaves_unclear_are_left_to_the_person(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    await _cdb(session, test_user, test_workspace, terms={"type": "FIXED_INCOME", "subtype": "CDB", "rateType": "CDI"})
    assert [gap["accrual"]["rate"] for gap in await _gaps(client, auth_headers)] == [None]


async def test_an_index_this_instance_does_not_read_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    asset = await _cdb(session, test_user, test_workspace, terms={**CDB_CDI, "rateType": "IGPM"})
    assert [gap["accrual"]["rate"] for gap in await _gaps(client, auth_headers)] == [None]

    monkeypatch.setattr(
        index_rates_provider, "get_settings", lambda: types.SimpleNamespace(performance_benchmarks_enabled=False)
    )
    await session.execute(update(Asset).where(Asset.id == asset.id).values(external_metadata=synced(CDB_CDI)))
    await session.commit()
    assert [gap["accrual"] for gap in await _gaps(client, auth_headers)] == [{"rate": None, "indexes": []}]
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "no_data"
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"


@pytest.mark.parametrize(
    "change",
    [
        # A Treasury bond's price follows the market, not its rate.
        {"external_metadata": synced({**CDB_15, "subtype": "TREASURY"})},
        {"external_metadata": synced({**CDB_15, "type": "MUTUAL_FUND"})},
        {"valuation_method": "market_price", "ticker": "CDB1"},
        {"is_archived": True},
        {"connection_id": None},
        # The trades no longer add up to the units reported.
        {"units": D(5)},
    ],
)
async def test_what_does_not_grow_at_its_rate_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, change
):
    asset = await _cdb(session, test_user, test_workspace)
    await session.execute(update(Asset).where(Asset.id == asset.id).values(**change))
    await session.commit()
    assert [gap for gap in await _gaps(client, auth_headers) if gap["accrual"]] == []
    assert await _fill(client, auth_headers, asset, FIXED_15) == {"status": "no_gap", "filled": 0, "checked_from": None}
    assert await _values(session, asset, "accrual") == []


@pytest.mark.parametrize(
    "holding",
    [
        # Without a ledger nothing says how many units were held each day (ADR 0080).
        {"trades": []},
        # A purchase at no price: nothing to check the rate against.
        {"trades": [(PURCHASE, "buy", D(2), D(0))]},
        # Nothing says what the bank holds back as tax, whatever the kind.
        {"gross": None},
        {"gross": None, "terms": {**CDB_15, "subtype": "LCA"}},
    ],
)
async def test_a_holding_that_says_too_little_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, holding
):
    asset = await _cdb(session, test_user, test_workspace, **holding)
    assert await _gaps(client, auth_headers) == []
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "no_gap"


# --- The fill ---------------------------------------------------------------------------


async def test_a_cdb_is_filled_at_its_rate(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Every business day between the purchase and the first balance gets what
    that balance makes a unit worth, taken back at 15.05% a year."""
    asset = await _cdb(session, test_user, test_workspace)
    assert await _fill(client, auth_headers, asset, FIXED_15) == {
        "status": "filled", "filled": 21, "checked_from": None,
    }

    filled = await _values(session, asset, "accrual")
    days = [day for day, _ in growth_by_day(AccrualRate(), "BR", PURCHASE, FIRST_VALUE) or []][1:-1]
    assert [value.date for value in filled] == days
    for value in filled:
        price = (D("1012.31") / at_15(FIRST_VALUE) * at_15(value.date)).quantize(D("0.000001"))
        assert D(str(value.price)) == price
        assert D(str(value.gross_amount)) == 2 * price
        # After the income tax the bank holds back on the gain: 22.5%, as its
        # first balance shows (2,019.08 of 2,024.62).
        assert D(str(value.amount)) == pytest.approx(2000 + (2 * price - 2000) * D("0.775"), abs=D("0.01"))
    # The placeholder and the provider's values are not this feature's to touch.
    assert [(v.date, v.source) for v in await _values(session, asset) if v.source != "accrual"] == [
        (PURCHASE, "sync"), (FIRST_VALUE, "sync"), (date(2026, 9, 27), "sync"),
    ]

    assert await _chart(session, asset) == await _portfolio(session, asset)
    for use_gross, reported in ((False, 2019.08), (True, 2024.62)):
        series = await _portfolio(session, asset, use_gross=use_gross)
        value = filled[10]
        assert series[value.date] == pytest.approx(float(str(value.gross_amount if use_gross else value.amount)))
        assert series[FIRST_VALUE] == reported
        # Both lines lead into the first balance: a day's yield (about R$ 1.13
        # before tax) short of it, no step either way.
        assert 0 < reported - series[date(2026, 9, 24)] < 1.2

    listed = [day for day, source, _ in await _listed(client, auth_headers, asset) if source == "accrual"]
    assert listed == [day.isoformat() for day in days]


async def test_a_rate_the_purchase_does_not_lead_to_the_balance_at_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    assert await _fill(client, auth_headers, asset, {"annual_rate": "30"}) == {
        "status": "trades_disagree", "filled": 0, "checked_from": FIRST_VALUE.isoformat(),
    }
    assert await _values(session, asset, "accrual") == []


@pytest.mark.parametrize("bought,annual_rate,status", [
    (PURCHASE, "12.8", "trades_disagree"), (PURCHASE, "12.9", "filled"),
    (PURCHASE, "17.5", "filled"), (PURCHASE, "17.6", "trades_disagree"),
    (date(2023, 9, 25), "15.5", "filled"), (date(2023, 9, 25), "15.6", "trades_disagree"),
])
async def test_how_far_off_a_rate_can_be(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, bought, annual_rate, status
):
    """Its price for the purchase may miss by a tenth of the 1.23% the balance
    gained, whatever the rate itself would have gained, and a day's interest.
    Over three years, by a month's interest instead of a tenth of 52%."""
    asset = await _cdb(
        session, test_user, test_workspace, issued=bought, trades=[(bought, "buy", D(2), D(1000))],
        gross=(2000 * at_15(FIRST_VALUE, bought)).quantize(D("0.01")),
    )
    assert (await _fill(client, auth_headers, asset, {"annual_rate": annual_rate}))["status"] == status


async def test_an_indexed_cdb_is_filled_from_its_index(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, published
):
    gross = (2000 * at_cdi(FIRST_VALUE)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_CDI, gross=gross)
    [gap] = await _gaps(client, auth_headers)
    assert gap["accrual"]["rate"] == {"annual_rate": 0.0, "index": "CDI", "index_percent": 100.0}
    assert published == []  # listing reads no index

    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "filled"
    [(index, start, end)] = published
    # From months before the purchase, for an index that applies late.
    assert index == "CDI" and start < PURCHASE - timedelta(days=90)
    # Up to today, so a later balance synced meanwhile finds its rates too.
    assert end == app_today()
    prices = await _prices(session, asset)
    assert prices[date(2026, 9, 10)] == pytest.approx(1000 * at_cdi(date(2026, 9, 10)), abs=D("0.01"))


async def test_a_first_value_stored_without_its_gross_takes_the_level_of_a_later_one(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, published
):
    """Values from before Securo kept the gross (v0.23.0) only say what could
    be withdrawn. The first later balance that says both fixes the level,
    taken back at the rate, here over a redemption."""
    redeemed, between, later, last = (date(2026, 10, day) for day in (5, 13, 20, 27))

    def reported(day: date, units: int) -> tuple[Decimal, Decimal]:
        gross = units * 1000 * at_cdi(day)
        return ((units * 1000 + (gross - units * 1000) * D("0.775")).quantize(D("0.01")), gross.quantize(D("0.01")))

    asset = await _cdb(
        session, test_user, test_workspace, terms=CDB_CDI, gross=None, amount=reported(FIRST_VALUE, 2)[0],
        trades=[(PURCHASE, "buy", D(2), D(1000)), (redeemed, "sell", D(1), (1000 * at_cdi(redeemed)).quantize(D("0.01")))],
    )
    assert await _gaps(client, auth_headers) == []  # nothing says yet what the bank holds back
    session.add_all([
        AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=reported(day, 1)[0],
                   gross_amount=reported(day, 1)[1] if day == later else None, date=day, source="sync")
        for day in (between, later, last)
    ])
    await session.commit()

    assert [gap["end"] for gap in await _gaps(client, auth_headers)] == ["2026-09-24"]
    never_filled = await _portfolio(session, asset, use_gross=True)
    assert await _fill(client, auth_headers, asset, CDI_100) == {"status": "filled", "filled": 21, "checked_from": None}
    assert published[0][2] >= later  # the index is read up to that balance
    for value in await _values(session, asset, "accrual"):
        before_tax = 2000 * at_cdi(value.date)
        assert D(str(value.gross_amount)) == pytest.approx(before_tax, abs=D("0.02"))
        assert D(str(value.amount)) == pytest.approx(2000 + (before_tax - 2000) * D("0.775"), abs=D("0.02"))

    # Performance reads what was held before tax: beside the days filled in, a
    # value that only says what could be withdrawn (5 less) is no loss.
    held = await _portfolio(session, asset, use_gross=True)
    for day, units in ((FIRST_VALUE, 2000), (date(2026, 9, 27), 2000), (between, 1000)):
        assert held[day] == pytest.approx(float(units * at_cdi(day)), abs=0.5)
    # A day reads the same when what is asked for ends before the balance that says both.
    until = {day: value for day, value in held.items() if day <= between}
    assert await _portfolio(session, asset, use_gross=True, up_to_date=between) == until
    # From that balance on, as on a holding never filled in.
    assert (held[later], held[last]) == (never_filled[later], never_filled[last])


@pytest.mark.parametrize("kind,units", [("buy", D(1)), ("sell", D("0.5"))])
@pytest.mark.parametrize("before", [0, 6])
async def test_a_balance_is_read_once_the_bank_had_a_week_to_count_the_trades(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, kind, units, before
):
    """The first balance leaves out a trade made up to six days before. The next
    one says what a unit is worth, and what part of the gain is held back."""
    on, later = FIRST_VALUE - timedelta(days=before), date(2026, 10, 9)
    price = (1000 * at_15(on)).quantize(D("0.000001"))
    held, cost = (2 + units, 2000 + units * price) if kind == "buy" else (2 - units, 2000 - units * 1000)
    asset = await _cdb(session, test_user, test_workspace,
                       trades=[(PURCHASE, "buy", D(2), D(1000)), (on, kind, units, price)])
    gross = (held * 1000 * at_15(later)).quantize(D("0.01"))
    await session.execute(delete(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date > FIRST_VALUE))
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=(gross - (gross - cost) * D("0.225")).quantize(D("0.01")),
                           gross_amount=gross, date=later, source="sync"))
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["checked_from"] is None
    values = [value for value in await _values(session, asset, "accrual") if value.date < on]
    assert values
    for value in values:
        before_tax = 2000 * at_15(value.date)
        assert D(str(value.gross_amount)) == pytest.approx(before_tax, abs=D("0.02"))
        assert D(str(value.amount)) == pytest.approx(2000 + (before_tax - 2000) * D("0.775"), abs=D("0.02"))


async def test_what_comes_after_the_balance_does_not_matter(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A deposit made since, and interest paid out: the first balance still says what a unit was worth."""
    on, later = date(2026, 9, 28), date(2026, 10, 9)
    asset = await _cdb(session, test_user, test_workspace,
                       trades=[(PURCHASE, "buy", D(2), D(1000)), (on, "buy", D(1), (1000 * at_15(on)).quantize(D("0.000001")))])
    paid_out = (3000 * at_15(later) * D("0.98")).quantize(D("0.01"))
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=paid_out, gross_amount=paid_out, date=later, source="sync"))
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["checked_from"] is None
    values = await _values(session, asset, "accrual")
    assert D(str(values[-1].gross_amount)) == pytest.approx(2000 * at_15(date(2026, 9, 24)), abs=D("0.02"))


async def test_what_someone_enters_as_the_first_value_says_nothing_about_tax(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The 2,000 put in, typed for the day before the bank's first balance: it
    leaves out the whole gain, and the bank holds back 22.5% of it."""
    asset = await _cdb(session, test_user, test_workspace)
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D(2000), date=date(2026, 9, 24), source="manual"))
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for value in await _values(session, asset, "accrual"):
        gross = D(str(value.gross_amount))
        assert D(str(value.amount)) == pytest.approx(2000 + (gross - 2000) * D("0.775"), abs=D("0.01"))


@pytest.mark.parametrize("kind", ["buy", "sell"])
@pytest.mark.parametrize("on", [FIRST_VALUE, date(2026, 10, 7)])
async def test_a_trade_the_bank_counts_a_day_late_is_no_gain(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance, on, kind
):
    """Among balances stored without their gross, on the day of the first one
    or later. Each day is read from the bank's own amount, so the trade counts
    when the bank counts it."""
    until, price = date(2026, 10, 9), (1000 * at_15(on)).quantize(D("0.000001"))

    def reported(day: date) -> tuple[Decimal, Decimal]:
        """After tax and before it."""
        units, cost = (2, D(2000)) if day <= on else (3, 2000 + price) if kind == "buy" else (1, D(1000))
        gross = units * 1000 * at_15(day)
        return (gross - (gross - cost) * D("0.225")).quantize(D("0.01")), gross.quantize(D("0.01"))

    asset = await _cdb(session, test_user, test_workspace, trades=[(PURCHASE, "buy", D(2), D(1000)), (on, kind, D(1), price)],
                       gross=None, amount=reported(FIRST_VALUE)[0])
    await session.execute(delete(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date > FIRST_VALUE))
    for later in range(1, (until - FIRST_VALUE).days + 1):
        day = FIRST_VALUE + timedelta(days=later)
        net, gross = reported(day)
        session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=net,
                               gross_amount=gross if day == until else None, date=day, source="sync"))
    await session.commit()

    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for value in await _values(session, asset, "accrual"):
        gross = 2000 * at_15(value.date)
        assert D(str(value.amount)) == pytest.approx(gross - (gross - 2000) * D("0.225"), abs=D("0.02"))
    body = await performance(asset, today=until)
    shown = {date.fromisoformat(point["date"]): point["portfolio"] for point in body["points"]}
    for day in (day for day in shown if day >= PURCHASE):
        assert shown[day] == pytest.approx(float((at_15(day) - 1) * 100), abs=0.1)


async def test_a_value_someone_enters_is_read_as_the_banks_are(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """In Performance: what they say could be withdrawn, and what is held back
    by then. Never a value worked out in its place (ADR 0080)."""
    complete = date(2026, 10, 9)
    gross = (2000 * at_15(complete)).quantize(D("0.01"))
    entered = {date(2026, 9, 10): 1700, date(2026, 10, 2): 1500}
    asset = await _cdb(session, test_user, test_workspace, gross=None)
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=2000 + (gross - 2000) * D("0.775"),
                           gross_amount=gross, date=complete, source="sync"))
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    session.add_all([
        AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D(amount), date=day, source="manual")
        for day, amount in entered.items()
    ])
    await session.commit()
    held = await _portfolio(session, asset, use_gross=True)
    for day, amount in entered.items():
        held_back = (2000 * at_15(day) - 2000) * D("0.225")
        assert held[day] == pytest.approx(amount + float(held_back), abs=1)


async def test_a_purchase_dated_by_another_issue_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, published
):
    """A connection can report the CDB's issue date for a purchase made weeks
    later: 100% of the CDI from then would have earned far more than the
    balance shows, so the rate cannot fill it."""
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_CDI, gross=D("2003.00"))
    result = await _fill(client, auth_headers, asset, CDI_100)
    assert (result["status"], result["filled"]) == ("trades_disagree", 0)


@pytest.mark.parametrize("worked_out_for,status", [
    (date(2026, 9, 3), "filled"),  # the next business day
    (date(2026, 9, 1), "filled"),  # the one before
    (date(2026, 9, 4), "trades_disagree"),  # two business days off
])
async def test_a_balance_may_be_dated_a_business_day_off(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, published,
    worked_out_for, status,
):
    """A connection can date a balance by the day it reports it. Over six
    business days one is a sixth of the gain, more than the tenth: the day's
    interest decides."""
    gross = (2000 * at_cdi(worked_out_for)).quantize(D("0.01"))
    asset = await _cdb(
        session, test_user, test_workspace, terms=CDB_CDI, gross=gross, first_value=date(2026, 9, 2),
    )
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == status


DEPOSIT = date(2026, 9, 10)


def _with_deposit(first_price: str, on: date = DEPOSIT) -> dict:
    """2 units bought at ``first_price`` and 1 more later, at what 15.05% a year made of 1,000."""
    price = (1000 * at_15(on)).quantize(D("0.000001"))
    return {
        "trades": [(PURCHASE, "buy", D(2), D(first_price)), (on, "buy", D(1), price)],
        "gross": (3000 * at_15(FIRST_VALUE)).quantize(D("0.01")),
    }


async def test_a_rate_is_trusted_back_to_the_trades_that_agree(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance
):
    """ADR 0096's rule: the first purchase disagrees and the deposit agrees, so
    the days from the deposit on are filled in, and the answer names it. The
    holding's return starts there too."""
    asset = await _cdb(session, test_user, test_workspace, **_with_deposit("950"))
    result = await _fill(client, auth_headers, asset, FIXED_15)
    prices = await _prices(session, asset)
    assert (result["status"], result["checked_from"]) == ("trades_disagree", DEPOSIT.isoformat())
    assert min(prices) == DEPOSIT and result["filled"] == len(prices) == 11
    [holding] = (await performance(asset))["holdings"]
    assert holding["start_date"] == DEPOSIT.isoformat()
    # The days before it are still offered, on the holding's own page.
    [gap] = await _gaps(client, auth_headers)
    assert (gap["start"], gap["end"], gap["has_filled_values"]) == ("2026-08-25", "2026-09-09", True)


@pytest.mark.parametrize("deposit", [date(2026, 8, 26), date(2026, 8, 28), date(2026, 8, 31)])
async def test_a_return_leaves_out_a_purchase_the_rate_disagrees_with_days_before(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance, deposit
):
    """Its price, 5% under the rate's, would otherwise read as a gain the
    holding made by the day of the deposit, the first one filled in. The
    portfolio's return counts what was paid, filled in or not."""
    asset = await _cdb(session, test_user, test_workspace, **_with_deposit("950", on=deposit))
    never_filled = (await performance(asset))["portfolio_return"]
    assert (await _fill(client, auth_headers, asset, FIXED_15))["checked_from"] == deposit.isoformat()
    returns = await performance(asset)
    [holding] = returns["holdings"]
    assert holding["start_date"] == deposit.isoformat()
    earned = float(at_15(FIRST_VALUE) / at_15(deposit) - 1) * 100
    assert holding["period_return_pct"] == pytest.approx(earned, abs=0.01)
    assert returns["portfolio_return"] == pytest.approx(never_filled, abs=0.001)


async def test_a_refused_purchase_stays_out_of_the_return_after_a_redemption(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance
):
    """The sync then lowers what the units held cost, and the placeholder of the
    purchase day keeps the old figure."""
    asset = await _cdb(session, test_user, test_workspace, **_with_deposit("950"))
    assert (await _fill(client, auth_headers, asset, FIXED_15))["checked_from"] == DEPOSIT.isoformat()
    assert asset.purchase_price is not None
    await session.execute(
        update(Asset).where(Asset.id == asset.id).values(purchase_price=asset.purchase_price - D(950))
    )
    await session.commit()
    [holding] = (await performance(asset))["holdings"]
    assert holding["start_date"] == DEPOSIT.isoformat()


@pytest.mark.parametrize("filled", [False, True])
async def test_only_a_placeholder_beside_filled_in_days_is_told_by_its_day(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance, filled
):
    """With a cost that has changed since, a holding never filled in is observed
    from its purchase day as before, and so is one whose bank reported a balance
    on it, with its unit price."""
    asset = await _cdb(session, test_user, test_workspace, **_with_deposit("950"))
    if filled:
        assert (await _fill(client, auth_headers, asset, FIXED_15))["checked_from"] == DEPOSIT.isoformat()
        [on_purchase, *_] = await _values(session, asset, "sync")
        on_purchase.price = D(950)
    asset.purchase_price = D(2000)
    await session.commit()
    [holding] = (await performance(asset))["holdings"]
    assert holding["start_date"] == PURCHASE.isoformat()


@pytest.mark.parametrize("source", ["pluggy", "manual"])
async def test_only_a_purchase_the_bank_reports_moves_the_start_of_a_return(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance, source
):
    """A redemption the next day, or a purchase entered by hand, does not say
    that the first purchase was refused. Neither does another holding's deposit."""
    next_day = date(2026, 8, 26)
    other = await _cdb(session, test_user, test_workspace, **_with_deposit("950", on=next_day))
    trades = [(PURCHASE, "buy", D(3), D(1000)), (next_day, "sell", D(1), D(980))]
    asset = await _cdb(session, test_user, test_workspace, trades=trades if source == "pluggy" else trades[:1],
                       gross=((2 if source == "pluggy" else 3) * 1000 * at_15(FIRST_VALUE)).quantize(D("0.01")))
    for holding in (other, asset):
        await _fill(client, auth_headers, holding, FIXED_15)
    if source == "manual":
        session.add(AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D(1),
                                     price=D(1000), date=next_day, source="manual"))
        await session.commit()
    starts = {h["asset_id"]: h["start_date"] for h in (await performance(other, asset))["holdings"]}
    assert starts == {str(other.id): next_day.isoformat(), str(asset.id): PURCHASE.isoformat()}


async def test_units_follow_the_trades(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace, **_with_deposit("1000"))
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    held = await _units(session, asset)
    assert (held[date(2026, 9, 9)], held[DEPOSIT]) == (2, 3)


async def test_a_redemption_priced_after_tax_changes_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """What a redemption paid can be after tax or at a discount: only what a
    unit was bought for is held against the rate."""
    redeemed = date(2026, 9, 15)
    trades = [(PURCHASE, "buy", D(3), D(1000)), (redeemed, "sell", D(1), D(990))]
    asset = await _cdb(session, test_user, test_workspace, trades=trades)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    held = await _units(session, asset)
    assert (held[date(2026, 9, 14)], held[redeemed]) == (3, 2)


async def test_days_nothing_was_held_on_have_no_value(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Redeemed the day after it was bought, and bought again on the day of
    the first balance: the rate has nothing to price in between."""
    trades = [(day, kind, D(2), (1000 * at_15(day)).quantize(D("0.000001")))
              for day, kind in ((PURCHASE, "buy"), (date(2026, 8, 26), "sell"), (FIRST_VALUE, "buy"))]
    asset = await _cdb(session, test_user, test_workspace, trades=trades)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "no_gap"
    assert await _values(session, asset, "accrual") == []


@pytest.mark.parametrize("prices", [(1000, 1010), (1010, 1000)])
async def test_trades_of_one_day_are_read_together(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, prices
):
    """Two lots bought on the first day come in no order: what they cost on
    average is what the rate must lead from, whichever is stored first."""
    asset = await _cdb(session, test_user, test_workspace, trades=[(PURCHASE, "buy", D(1), D(p)) for p in prices])
    assert await _fill(client, auth_headers, asset, FIXED_15) == {
        "status": "trades_disagree", "filled": 0, "checked_from": FIRST_VALUE.isoformat(),
    }


async def test_a_trade_days_before_the_first_balance_proves_no_rate(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Over a few days, a day's interest either way is more than one rate
    differs from another: 25% a year agrees with a deposit that close."""
    late = date(2026, 9, 22)
    asset = await _cdb(
        session, test_user, test_workspace,
        trades=[(PURCHASE, "buy", D(2), D(1000)), (late, "buy", D(1), (1000 * at_15(late)).quantize(D("0.000001")))],
        gross=(3000 * at_15(FIRST_VALUE)).quantize(D("0.01")),
    )
    assert await _fill(client, auth_headers, asset, {"annual_rate": "25"}) == {
        "status": "trades_disagree", "filled": 0, "checked_from": FIRST_VALUE.isoformat(),
    }
    assert (await _fill(client, auth_headers, asset, FIXED_15))["filled"] == 21


async def test_a_trade_is_weighed_against_the_balance_the_prices_come_from(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The same late deposit, with a first value stored without its gross: the
    prices come from a balance four weeks later, long enough for it to prove
    the rate, so the days from it on are filled in."""
    late, later = date(2026, 9, 22), date(2026, 10, 20)
    asset = await _cdb(
        session, test_user, test_workspace, gross=None, amount=D("3030"),
        trades=[(PURCHASE, "buy", D(2), D(950)), (late, "buy", D(1), (1000 * at_15(late)).quantize(D("0.000001")))],
    )
    gross = (3000 * at_15(later)).quantize(D("0.01"))
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=gross, gross_amount=gross, date=later,
                           source="sync"))
    await session.commit()
    assert await _fill(client, auth_headers, asset, FIXED_15) == {
        "status": "trades_disagree", "filled": 3, "checked_from": late.isoformat(),
    }


async def test_another_rate_starts_over(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A rate is typed by hand. One a little high can agree with a later trade
    only; the days it filled in must not stay beside the right one's."""
    asset = await _cdb(session, test_user, test_workspace, **_with_deposit("1000"))
    high = await _fill(client, auth_headers, asset, {"annual_rate": "18"})
    assert (high["status"], high["checked_from"]) == ("trades_disagree", DEPOSIT.isoformat())
    assert high["filled"] == len(await _prices(session, asset)) == 11

    # One that agrees with no trade stores nothing, and takes nothing away.
    assert (await _fill(client, auth_headers, asset, {"annual_rate": "90"}))["filled"] == 0
    assert len(await _prices(session, asset)) == 11

    # The right one, then one close enough to pass and the right one again.
    for annual_rate in ("15.05", "14", "15.05"):
        assert (await _fill(client, auth_headers, asset, {"annual_rate": annual_rate}))["status"] == "filled"
        prices = await _prices(session, asset)
        assert len(prices) == len(await _values(session, asset, "accrual")) == 21
        right = all(abs(prices[day] - 1000 * at_15(day)) < D("0.01") for day in (date(2026, 9, 9), DEPOSIT))
        assert right == (annual_rate == "15.05")


CDB_IPCA = {"type": "FIXED_INCOME", "subtype": "CDB", "rate": "100", "rateType": "IPCA", "fixedAnnualRate": "8.7"}
IPCA_8_7 = {"index": "IPCA", "annual_rate": "8.7"}


def _publish_ipca(monkeypatch, last_month: int) -> dict[date, Decimal]:
    rates = {date(2026, month, 1): D("0.40") for month in range(1, last_month + 1)}

    async def read(index: str, start: date, end: date):
        assert index == "IPCA"
        return {day: rate for day, rate in rates.items() if start <= day <= end}

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", read)
    return rates


async def test_an_ipca_cdb_is_filled_with_the_ipca_a_month_late(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    rates = _publish_ipca(monkeypatch, last_month=8)
    rate = AccrualRate(D("8.7"), "IPCA")
    gross = (2000 * grown(rate, PURCHASE, FIRST_VALUE, rates)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_IPCA, gross=gross)
    [gap] = await _gaps(client, auth_headers)
    assert gap["accrual"]["rate"] == {"annual_rate": 8.7, "index": "IPCA", "index_percent": 100.0}
    assert (await _fill(client, auth_headers, asset, IPCA_8_7))["status"] == "filled"
    day = date(2026, 9, 10)
    assert (await _prices(session, asset))[day] == pytest.approx(1000 * grown(rate, PURCHASE, day, rates), abs=D("0.01"))


async def test_an_ipca_too_old_to_stand_in_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """September needs August's IPCA; with nothing after May published, the
    last one is more than two months old."""
    _publish_ipca(monkeypatch, last_month=5)
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_IPCA)
    assert (await _fill(client, auth_headers, asset, IPCA_8_7))["status"] == "no_data"
    assert await _values(session, asset, "accrual") == []


async def test_a_purchase_on_a_closed_day_starts_growing_after_the_next_business_day(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    saturday = date(2026, 8, 22)
    asset = await _cdb(
        session, test_user, test_workspace, trades=[(saturday, "buy", D(2), D(1000))], issued=saturday,
        gross=(2000 * at_15(FIRST_VALUE, start=saturday)).quantize(D("0.01")),
    )
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    prices = await _prices(session, asset)
    assert prices[date(2026, 8, 24)] == pytest.approx(D(1000), abs=D("0.01"))  # Monday: just received
    assert prices[date(2026, 8, 25)] > D("1000.5")


async def test_a_balance_synced_while_the_rates_are_read_ends_the_gap(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    synced_on = date(2026, 9, 15)
    asset = await _cdb(
        session, test_user, test_workspace, terms=CDB_CDI, gross=(2000 * at_cdi(FIRST_VALUE)).quantize(D("0.01")),
    )

    async def read(index: str, start: date, end: date):
        gross = (2000 * at_cdi(synced_on)).quantize(D("0.01"))
        session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=gross, gross_amount=gross,
                               date=synced_on, source="sync"))
        await session.commit()
        return every_day_cdi(start, end)

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", read)
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "filled"
    assert max(await _prices(session, asset)) == date(2026, 9, 14)


def test_rates_are_read_from_early_enough_for_every_index():
    """A gap can start on a month's last day, which earns a rate `months_late`
    months older than its month's first, or the one that stands in for it."""
    for index in INDEXES.values():
        assert accrual_fill_service.RATES_BEFORE >= timedelta(days=31 * (1 + index.months_late)) + index.carry


async def test_an_index_that_cannot_be_read_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_CDI)

    async def unavailable(index: str, start: date, end: date):
        raise IndexRatesUnavailable(index)

    async def stops_early(index: str, start: date, end: date):
        return every_day_cdi(start, date(2026, 9, 1))

    for read in (unavailable, stops_early):
        monkeypatch.setattr(accrual_fill_service, "get_index_rates", read)
        assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "no_data"
    assert await _values(session, asset, "accrual") == []


async def test_a_filled_gap_is_not_offered_again_and_can_be_removed(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    listed = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()
    assert listed == {"gaps": [], "filled_asset_ids": [str(asset.id)], "accrual_asset_ids": [str(asset.id)]}

    resp = await client.delete(f"/api/price-history/assets/{asset.id}", headers=auth_headers)
    assert resp.json() == {"removed": 21}
    listed = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()
    assert [gap["asset_id"] for gap in listed["gaps"]] == [str(asset.id)]
    assert listed["filled_asset_ids"] == listed["accrual_asset_ids"] == []


async def test_a_market_symbol_does_not_fill_a_cdb(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    resp = await client.post(
        f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers
    )
    assert resp.json()["status"] == "no_gap"


@pytest.mark.parametrize(
    "body",
    [
        {"symbol": "AAPL", "rate": FIXED_15},
        {},
        {"rate": {}},
        {"rate": {"annual_rate": "-1"}},
        {"rate": {"annual_rate": "5000"}},
        {"rate": {**CDI_100, "index": "IGPM"}},
        {"rate": {**CDI_100, "index_percent": "0"}},
        {"rate": {**CDI_100, "index_percent": "0.0000004"}},
        {"rate": {**FIXED_15, "day_count": "act365"}},
    ],
)
async def test_a_fill_takes_one_valid_source(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, body
):
    asset = await _cdb(session, test_user, test_workspace)
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json=body, headers=auth_headers)
    assert resp.status_code == 422


async def test_a_viewer_and_another_workspace_cannot_fill(
    client: AsyncClient, auth_headers, viewer_auth_headers, session: AsyncSession, test_user, test_workspace
):
    from app.services import workspace_service

    asset = await _cdb(session, test_user, test_workspace)
    other_workspace = await workspace_service.create_workspace(session, name="Other", creator=test_user, kind="business")
    await session.commit()
    url = f"/api/price-history/assets/{asset.id}/fill"
    viewer = await client.post(url, json={"rate": FIXED_15}, headers=viewer_auth_headers)
    assert viewer.status_code == 403
    other = await client.post(url, json={"rate": FIXED_15}, headers={**auth_headers, "X-Workspace-Id": str(other_workspace.id)})
    assert other.status_code == 404
    assert await _values(session, asset, "accrual") == []


async def test_nothing_is_written_in_a_workspace_suspended_while_the_index_is_read(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """The write takes the workspace held active (ADR 0052), as a symbol's does."""
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_CDI)
    member = (await session.execute(
        select(WorkspaceMember).where(WorkspaceMember.workspace_id == test_workspace.id)
    )).scalars().first()
    assert member is not None

    async def suspended_meanwhile(index: str, start: date, end: date):
        assert not session.in_transaction()  # a slow answer holds nothing up
        await session.execute(update(Workspace).where(Workspace.id == test_workspace.id).values(status="suspended"))
        await session.commit()
        return every_day_cdi(start, end)

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", suspended_meanwhile)
    ctx = WorkspaceContext(workspace=test_workspace, member=member, user=test_user)
    with pytest.raises(HTTPException) as refused:
        await accrual_fill_service.fill_from_rate(session, ctx, asset.id, AccrualRate(index="CDI"))
    assert refused.value.status_code == 403
    assert await _values(session, asset, "accrual") == []


# --- Tax ----------------------------------------------------------------------------------


@pytest.mark.parametrize("net,kept", [
    # Bought while the law exempted it: the bank holds nothing back.
    (D("2024.62"), D("1")),
    # Bought after a change that taxes it at 5%: the bank holds back 5% of the gain.
    (D("2000") + D("24.62") * D("0.95"), D("0.95")),
    # Reported above its gross value: nothing is held back, and nothing added.
    (D("2030"), D("1")),
    # Reported far below what was paid: never more is held back than was gained.
    (D("1500"), D("0")),
])
async def test_a_notes_tax_is_what_its_bank_holds_back(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, net, kept
):
    """Whether an LCA is taxed depends on the law and on when it was bought,
    not on its kind: the bank's own before- and after-tax figures say it."""
    asset = await _cdb(session, test_user, test_workspace, terms={**CDB_15, "subtype": "LCA"}, amount=net)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for value in await _values(session, asset, "accrual"):
        gross = D(str(value.gross_amount))
        assert D(str(value.amount)) == pytest.approx(2000 + (gross - 2000) * kept, abs=D("0.01"))


@pytest.mark.parametrize("on", [DEPOSIT, date(2026, 9, 12)])  # and a Saturday
async def test_no_tax_is_held_back_on_what_was_just_put_in(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, on
):
    """Each day holds back the bank's part of its own gain, over what the
    units held by then had cost: a deposit adds all that was put in."""
    terms = _with_deposit("1000", on)
    [_, (_, _, _, deposit)] = terms["trades"]
    net = terms["gross"] - (terms["gross"] - 2000 - deposit) * D("0.225")
    asset = await _cdb(session, test_user, test_workspace, amount=net.quantize(D("0.01")), **terms)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for value in await _values(session, asset, "accrual"):
        cost = 2000 if value.date < on else 2000 + deposit
        gross = D(str(value.gross_amount))
        assert D(str(value.amount)) == pytest.approx(gross - (gross - cost) * D("0.225"), abs=D("0.01"))
    chart = await _chart(session, asset)
    assert -0.001 < chart[on] - chart[on - timedelta(days=1)] - float(deposit) < 1


async def test_a_trade_entered_by_hand_is_no_cost_of_the_banks(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The holding is valued from its provider's trades: so is its gain."""
    asset = await _cdb(session, test_user, test_workspace)
    session.add(AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D(1), price=D(500),
                                 date=date(2026, 9, 1), source="manual"))
    asset.units = D(3)
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for value in await _values(session, asset, "accrual"):
        gross = D(str(value.gross_amount))
        assert D(str(value.amount)) == pytest.approx(2000 + (gross - 2000) * D("0.775"), abs=D("0.01"))


async def test_a_day_worth_less_than_was_paid_has_no_tax_on_it(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """August earns July's IPCA, below zero, and September August's."""
    rates = {date(2026, 7, 1): D("-0.68"), date(2026, 8, 1): D("1.50")}

    async def read(index: str, start: date, end: date):
        return rates

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", read)
    gross = (2000 * grown(AccrualRate(index="IPCA"), PURCHASE, FIRST_VALUE, rates)).quantize(D("0.01"))
    net = (gross - (gross - 2000) * D("0.225")).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, terms=CDB_IPCA, gross=gross, amount=net)
    assert (await _fill(client, auth_headers, asset, {"index": "IPCA", "annual_rate": "0"}))["status"] == "filled"
    values = [(D(str(value.gross_amount)), D(str(value.amount))) for value in await _values(session, asset, "accrual")]
    below = [(before, after) for before, after in values if before < 2000]
    assert below and all(before == after for before, after in below)
    assert all(after < before for before, after in values if before > 2001)


# --- Readers ----------------------------------------------------------------------------


async def test_a_value_reported_on_a_filled_day_wins(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    statement_day = date(2026, 9, 10)
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("2010"), date=statement_day,
                           source="sync"))
    await session.commit()

    assert (await _portfolio(session, asset))[statement_day] == 2010.0
    assert (await _chart(session, asset))[statement_day] == 2010.0
    listed = await _listed(client, auth_headers, asset)
    assert [row for row in listed if row[0] == statement_day.isoformat()] == [("2026-09-10", "sync", 2010.0)]
    latest = await _get_value_as_of(session, asset.id, date(2026, 9, 11))
    assert latest is not None and latest.source == "sync"


async def test_a_filled_price_ends_where_the_banks_balances_begin(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A balance reported as one unit has no unit price. A deposit on a day
    without one is then worth what it paid, not the last filled-in price."""
    deposited = date(2026, 10, 8)
    asset = await _cdb(
        session, test_user, test_workspace,
        trades=[(PURCHASE, "buy", D(2), D(1000)), (deposited, "buy", D(1), D(1017))],
    )
    before = await _chart(session, asset)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for view in (await _chart(session, asset), await _portfolio(session, asset)):
        assert view[deposited] == before[deposited] == 3 * 1017


async def test_filled_values_count_nowhere_once_the_ledger_no_longer_adds_up(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """As in ADR 0080: units the trades no longer explain mean the filled-in
    prices say nothing about the value held, in every reader at once. A payout
    counts on the first day a price can show it (ADR 0100), filled in or not."""
    from app.services.portfolio_performance_service import _valuation_dates

    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    assert date(2026, 9, 10) in (await _valuation_dates(session, [asset], PURCHASE))[asset.id]
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("5")))
    await session.commit()
    await session.refresh(asset)
    assert (await _valuation_dates(session, [asset], PURCHASE))[asset.id] == {
        PURCHASE, FIRST_VALUE, FIRST_VALUE + timedelta(days=2),
    }
    # Every view is back to the values the bank reported, its placeholder first.
    reported = {PURCHASE: 2000.0, FIRST_VALUE: 2019.08, FIRST_VALUE + timedelta(days=2): 2019.08}
    assert await _chart(session, asset) == await _portfolio(session, asset) == reported
    assert await _listed(client, auth_headers, asset) == [(day.isoformat(), "sync", v) for day, v in reported.items()]


@pytest.fixture
def performance(client: AsyncClient, auth_headers, monkeypatch):
    from app.services import asset_service, portfolio_performance_service

    async def read(*assets: Asset, today: date = date(2026, 9, 28)) -> dict:
        for module in (asset_service, portfolio_performance_service):
            monkeypatch.setattr(module, "app_today", lambda: today)
        resp = await client.get(
            "/api/assets/performance",
            params={"period": "1y", "asset_ids": [str(asset.id) for asset in assets], "include_holdings": True},
            headers=auth_headers,
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    return read


async def test_performance_follows_the_filled_days(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance
):
    """Before the fill the holding is observed from its first balance, and
    the month's yield lands on that day; after it, from the purchase on."""
    asset = await _cdb(session, test_user, test_workspace)
    before = await performance(asset)
    assert before["valuation_start_date"] == FIRST_VALUE.isoformat()

    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    after = await performance(asset)
    assert after["valuation_start_date"] == PURCHASE.isoformat()
    assert after["portfolio_return"] == pytest.approx(before["portfolio_return"], abs=0.01)
    inside = [p["portfolio"] for p in after["points"] if "2026-08-26" <= p["date"] < FIRST_VALUE.isoformat()]
    assert inside and inside == sorted(inside) and 0 < inside[-1] < after["portfolio_return"]


@pytest.mark.parametrize("issued", [PURCHASE, date(2026, 8, 27)])
async def test_the_first_day_is_worth_what_was_paid_then(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, issued
):
    """The sync's placeholder holds the cost of every purchase, a later one
    included, on the day the bank issued the CDB. Once the days around it are
    filled in it would show as a jump, so no view reads it as a value."""
    asset = await _cdb(session, test_user, test_workspace, issued=issued, **_with_deposit("1000"))
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    portfolio = await _portfolio(session, asset)
    assert await _chart(session, asset) == portfolio
    assert (min(portfolio), portfolio[PURCHASE]) == (PURCHASE, pytest.approx(2000, abs=0.01))
    assert all(1999.9 < value < 2020 for day, value in portfolio.items() if day < DEPOSIT)
    listed = [day for day, source, _ in await _listed(client, auth_headers, asset) if source == "sync"]
    assert listed == [FIRST_VALUE.isoformat(), "2026-09-27"]


@pytest.mark.parametrize("kind,units", [("buy", D(1)), ("buy", D(100)), ("sell", D(1))])
async def test_a_trade_on_the_day_of_issue_changes_no_return(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance, kind, units
):
    """The sync's placeholder is on that day, so no price is filled in for it.
    What is put in counts at what was paid, however much more than was held."""
    price = (1000 * at_15(DEPOSIT)).quantize(D("0.000001"))
    held, cost = (2 + units, 2000 + units * price) if kind == "buy" else (2 - units, 2000 - units * 1000)
    gross = (held * 1000 * at_15(FIRST_VALUE)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, issued=DEPOSIT, gross=gross,
                       amount=(gross - (gross - cost) * D("0.225")).quantize(D("0.01")),
                       trades=[(PURCHASE, "buy", D(2), D(1000)), (DEPOSIT, kind, units, price)])
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    before_tax = held * 1000 * at_15(DEPOSIT)
    after_tax = float(before_tax - (before_tax - cost) * D("0.225"))
    # What was held already is worth the day before's price: 0.87 less, after tax, for the 2 units.
    assert (await _chart(session, asset))[DEPOSIT] == pytest.approx(after_tax, abs=1)
    shown = {date.fromisoformat(point["date"]): point["portfolio"] for point in (await performance(asset))["points"]}
    assert shown[FIRST_VALUE] == pytest.approx(float((at_15(FIRST_VALUE) - 1) * 100), abs=0.08)


@pytest.mark.parametrize("typed_id", [uuid.UUID(int=1), uuid.UUID(int=2**128 - 1)])  # read first, or last
@pytest.mark.parametrize("before_the_fill", [True, False])
async def test_a_value_entered_beside_the_placeholder_counts_and_it_does_not(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, before_the_fill, typed_id
):
    issued = date(2026, 9, 3)
    asset = await _cdb(session, test_user, test_workspace, issued=issued)
    typed = AssetValue(id=typed_id, asset_id=asset.id, workspace_id=test_workspace.id, amount=D(2005), date=issued, source="manual")
    if before_the_fill:
        session.add(typed)
        await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    if not before_the_fill:
        session.add(typed)
        await session.commit()
    assert (await _chart(session, asset))[issued] == (await _portfolio(session, asset))[issued] == 2005


async def test_the_purchase_day_stays_listed_where_the_chart_reads_the_same(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """With a single purchase the placeholder is what was paid: 3 units of
    333.333333 are the 1,000.00 it says."""
    trades = [(PURCHASE, "buy", D(3), D("333.333333"))]
    gross = (1000 * at_15(FIRST_VALUE)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, trades=trades, gross=gross)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    assert (await _listed(client, auth_headers, asset))[0] == ("2026-08-25", "sync", 1000.0)


async def test_a_placeholder_a_few_cents_off_is_not_listed(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """R$ 0.05 put in later is in it from the first day."""
    trades = [(PURCHASE, "buy", D(2), D(1000)), (DEPOSIT, "buy", D("0.00005"), (1000 * at_15(DEPOSIT)).quantize(D("0.000001")))]
    gross = (D("2000.05") * at_15(FIRST_VALUE)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, trades=trades, gross=gross)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    assert (await _listed(client, auth_headers, asset))[0][:2] == ("2026-08-26", "accrual")


async def test_a_fill_changes_nothing_before_the_first_purchase(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A CDB issued before it was bought is worth its cost until then, in both
    charts and in its list, filled in or not."""
    asset = await _cdb(session, test_user, test_workspace, issued=date(2026, 8, 20), **_with_deposit("1000"))

    async def before_the_purchase() -> list:
        views = (await _chart(session, asset), await _portfolio(session, asset))
        listed = [row for row in await _listed(client, auth_headers, asset) if row[0] < PURCHASE.isoformat()]
        return [*({day: value for day, value in view.items() if day < PURCHASE} for view in views), listed]

    before = await before_the_purchase()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    assert await before_the_purchase() == before
    assert await _chart(session, asset) == await _portfolio(session, asset)


@pytest.mark.parametrize("by", ["person", "bank"])
async def test_a_value_reported_for_the_purchase_day_is_kept(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, by
):
    """Neither a value someone entered for that day nor a balance the bank
    reported on it, with its unit price, is the sync's placeholder."""
    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    if by == "person":
        entered = {"amount": 1990, "date": PURCHASE.isoformat()}
        resp = await client.post(f"/api/assets/{asset.id}/values", json=entered, headers=auth_headers)
        assert resp.status_code == 201, resp.text
    else:
        [placeholder, *_] = await _values(session, asset, "sync")
        placeholder.amount, placeholder.price = D("1990"), D("995")
        await session.commit()
    assert (await _chart(session, asset))[PURCHASE] == 1990.0
    source = "manual" if by == "person" else "sync"
    assert (await _listed(client, auth_headers, asset))[0] == ("2026-08-25", source, 1990.0)


@pytest.mark.parametrize("issued", [date(2026, 8, 20), PURCHASE, date(2026, 8, 27)])
async def test_a_holdings_return_starts_with_its_purchase(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance, issued
):
    """Whatever day its bank issued it on, so the first day's interest counts
    in the holding's return as it does in the portfolio's."""
    asset = await _cdb(session, test_user, test_workspace, issued=issued, **_with_deposit("1000"))
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    returns = await performance(asset)
    [holding] = returns["holdings"]
    assert holding["start_date"] == PURCHASE.isoformat()
    assert holding["period_return_pct"] == pytest.approx(returns["portfolio_return"], abs=0.001)


async def test_a_holding_never_filled_in_is_observed_from_its_first_balance(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, performance
):
    """Also beside one that was, and days after its purchase."""
    filled = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, filled, FIXED_15))["status"] == "filled"
    first_value = date(2026, 8, 31)
    gross = (2000 * at_15(first_value)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, first_value=first_value, gross=gross)
    starts = {h["asset_id"]: h["start_date"] for h in (await performance(filled, asset))["holdings"]}
    assert starts == {str(filled.id): PURCHASE.isoformat(), str(asset.id): first_value.isoformat()}
