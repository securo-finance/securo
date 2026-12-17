"""Filling in a fixed-income holding's days before its first value from its rate (ADR 0094)."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.user import User
from app.providers.index_rates import IndexRatesDisabled, IndexRatesUnavailable
from app.services import accrual_fill_service
from app.services.accrual_model import AccrualModel, br_business_days, growth_by_day, growth_on
from app.services.asset_service import _load_asset_native_values

D = Decimal
PURCHASE = date(2026, 8, 25)  # a Tuesday
FIRST_VALUE = date(2026, 9, 25)  # 22 business days later: 7 Sep is a holiday
C6_TERMS = {"type": "FIXED_INCOME", "subtype": "CDB", "rate": "0", "rateType": None, "fixedAnnualRate": "15.05"}
CDI_TERMS = {"type": "FIXED_INCOME", "subtype": "CDB", "rate": "100", "rateType": "CDI", "fixedAnnualRate": "0"}
FIXED_15 = {"kind": "fixed", "annual_rate": "15.05"}
CDI_100 = {"kind": "indexed", "index": "CDI", "index_percent": "100"}
CDI_DAILY = D("0.0517")


def fixed_growth(day: date, rate: str = "15.05", start: date = PURCHASE) -> Decimal:
    growth = growth_by_day(AccrualModel("fixed", annual_rate=D(rate)), start, day)
    assert growth is not None
    return growth_on(growth, start, day)


def cdi_growth(day: date, start: date = PURCHASE) -> Decimal:
    return (1 + CDI_DAILY / 100) ** len(list(br_business_days(start, day)))


def every_day_cdi(start: date, end: date) -> dict[date, Decimal]:
    rates, day = {}, start
    while day <= end:
        rates[day] = CDI_DAILY
        day = date.fromordinal(day.toordinal() + 1)
    return rates


@pytest.fixture
def index_rates(monkeypatch):
    """The CDI at 0.0517% every day; records what was asked for."""
    asked: list[tuple[str, date, date]] = []

    async def fake(index: str, start: date, end: date):
        asked.append((index, start, end))
        return every_day_cdi(start, end)

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", fake)
    return asked


async def _connection_id(session: AsyncSession, user: User, workspace) -> uuid.UUID:
    from app.models.bank_connection import BankConnection

    connection = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
        external_id=f"item-{uuid.uuid4()}", institution_name="Bank", credentials={"item_id": "item-1"},
        settings={"holding_trades": {}}, status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.flush()
    return connection.id


async def _cdb(
    session: AsyncSession,
    user: User,
    workspace,
    *,
    terms: Optional[dict] = None,
    gross: Optional[Decimal] = D("2024.62"),
    amount: Decimal = D("2019.08"),
    first_value: date = FIRST_VALUE,
    trades: bool = True,
    bought: date = PURCHASE,
    units: Decimal = D("2"),
    price: Decimal = D("1000"),
) -> Asset:
    """A CDB a connection syncs: 2 units bought at 1,000 on PURCHASE, the
    sync's placeholder on that day, and its first balance a month later
    (the C6 CDB at 15.05% a year, as its bank reported it)."""
    cost = units * price
    asset = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="CDB - BANCO C6", type="investment",
        currency="BRL", valuation_method="manual", source="pluggy", external_id=f"cdb-{uuid.uuid4()}",
        connection_id=await _connection_id(session, user, workspace), units=units,
        purchase_date=bought, purchase_price=cost, external_metadata=terms or C6_TERMS,
    )
    session.add(asset)
    await session.flush()
    session.add_all([
        AssetValue(asset_id=asset.id, workspace_id=workspace.id, amount=cost, gross_amount=cost,
                   date=bought, source="sync"),
        AssetValue(asset_id=asset.id, workspace_id=workspace.id, amount=amount, gross_amount=gross,
                   date=first_value, source="sync"),
        AssetValue(asset_id=asset.id, workspace_id=workspace.id, amount=amount, gross_amount=gross,
                   date=date(2026, 9, 27), source="sync"),
    ])
    if trades:
        session.add(AssetTransaction(asset_id=asset.id, workspace_id=workspace.id, kind="buy", quantity=units,
                                     price=price, date=bought, source="pluggy", external_id=f"t-{uuid.uuid4()}"))
    await session.commit()
    return asset


async def _values(session: AsyncSession, asset: Asset, source: Optional[str] = None) -> list[AssetValue]:
    query = (
        select(AssetValue)
        .where(AssetValue.asset_id == asset.id)
        .order_by(AssetValue.date)
        .execution_options(populate_existing=True)
    )
    if source:
        query = query.where(AssetValue.source == source)
    return list((await session.execute(query)).scalars())


async def _gaps(client: AsyncClient, headers) -> dict:
    resp = await client.get("/api/price-history/gaps", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _fill(client: AsyncClient, headers, asset: Asset, model: dict) -> dict:
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"model": model}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- What is offered ------------------------------------------------------------------


async def test_a_synced_cdb_is_offered_with_the_rate_its_connection_states(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    gaps = (await _gaps(client, auth_headers))["gaps"]
    assert [(g["asset_id"], g["kind"], g["start"], g["end"], g["symbol"]) for g in gaps] == [
        (str(asset.id), "accrual", "2026-08-25", "2026-09-24", None)
    ]
    assert gaps[0]["model"] == {"kind": "fixed", "annual_rate": 15.05, "index": None, "index_percent": 100.0}


async def test_terms_the_connection_does_not_state_are_left_to_the_person(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    await _cdb(session, test_user, test_workspace, terms={"type": "FIXED_INCOME", "subtype": "CDB", "rateType": "IGPM"})
    gaps = (await _gaps(client, auth_headers))["gaps"]
    assert [(g["kind"], g["model"]) for g in gaps] == [("accrual", None)]


@pytest.mark.parametrize(
    "change",
    [
        # A Treasury bond's price follows the market, not its rate.
        {"external_metadata": {**C6_TERMS, "subtype": "TREASURY"}},
        {"external_metadata": {**C6_TERMS, "type": "EQUITY"}},
        {"valuation_method": "market_price", "ticker": "CDB1"},
        {"is_archived": True},
        {"connection_id": None},
    ],
)
async def test_what_does_not_grow_at_its_rate_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, change
):
    asset = await _cdb(session, test_user, test_workspace)
    await session.execute(update(Asset).where(Asset.id == asset.id).values(**change))
    await session.commit()
    assert [g for g in (await _gaps(client, auth_headers))["gaps"] if g["kind"] == "accrual"] == []
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"model": FIXED_15}, headers=auth_headers)
    assert resp.json()["status"] == "no_gap"
    assert await _values(session, asset, "accrual") == []


async def test_a_holding_without_trades_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Without a ledger nothing says how many units were held each day (ADR 0080)."""
    await _cdb(session, test_user, test_workspace, trades=False)
    assert (await _gaps(client, auth_headers))["gaps"] == []


async def test_a_taxed_balance_without_its_gross_value_checks_nothing_and_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    await _cdb(session, test_user, test_workspace, gross=None)
    assert (await _gaps(client, auth_headers))["gaps"] == []


async def test_a_taxed_balance_without_its_gross_value_is_not_offered_even_with_a_trade_to_check(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A deposit inside the gap could check the rate, but nothing would say
    what the bank holds back as tax on the filled-in days."""
    asset = await _cdb(session, test_user, test_workspace, gross=None, amount=D("3028.62"))
    deposit_day = date(2026, 9, 10)
    session.add(AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("1"),
                                 price=(1000 * fixed_growth(deposit_day)).quantize(D("0.01")), date=deposit_day,
                                 source="pluggy", external_id="t-deposit"))
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("3")))
    await session.commit()
    assert (await _gaps(client, auth_headers))["gaps"] == []
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "no_gap"
    assert await _values(session, asset, "accrual") == []


async def test_a_second_purchase_on_the_first_day_must_agree_too(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Two purchases on the first day are two unit values of that day: the
    growth starts from the first, and the second must be the same."""
    asset = await _cdb(session, test_user, test_workspace)
    session.add(AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("1"),
                                 price=D("1100"), date=PURCHASE, source="pluggy", external_id="t-same-day"))
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("3")))
    await session.execute(
        update(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date >= FIRST_VALUE)
        .values(amount=D("2019.08") / 2 * 3, gross_amount=D("2024.62") / 2 * 3)
    )
    await session.commit()
    result = await _fill(client, auth_headers, asset, FIXED_15)
    # Either purchase can be the one grown from: the other one's unit price misses it.
    assert (result["status"], result["on"], result["basis"]) == ("mismatch", PURCHASE.isoformat(), "trade")
    assert {result["expected"], result["reported"]} == {1000, 1100}
    assert await _values(session, asset, "accrual") == []


@pytest.mark.parametrize("net,kept", [
    # Bought while the law exempted it: the bank holds nothing back.
    (D("2024.62"), D("1")),
    # Bought after a change that taxes it at 5%: the bank holds back 5% of the gain.
    (D("2000") + D("24.62") * D("0.95"), D("0.95")),
])
async def test_a_notes_tax_is_what_its_bank_holds_back(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, net, kept
):
    """Whether an LCA is taxed depends on the law and on when it was bought,
    not on its kind: the bank's own before- and after-tax figures say it."""
    asset = await _cdb(
        session, test_user, test_workspace, terms={**C6_TERMS, "subtype": "LCA"}, gross=D("2024.62"), amount=net,
    )
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    for value in await _values(session, asset, "accrual"):
        gross = D(str(value.gross_amount))
        assert D(str(value.amount)) == pytest.approx(2000 + (gross - 2000) * kept, abs=D("0.01"))


async def test_a_note_reported_without_its_gross_value_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """No kind is taken for untaxed: without its gross value, nothing says
    what an LCA's bank holds back, whatever the law said when it was bought."""
    await _cdb(
        session, test_user, test_workspace, terms={**C6_TERMS, "subtype": "LCA"}, gross=None, amount=D("2024.62"),
    )
    assert (await _gaps(client, auth_headers))["gaps"] == []


# --- The fill ---------------------------------------------------------------------------


async def test_a_cdb_is_filled_at_its_rate(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Every business day between the purchase and the first balance gets the
    unit price grown at 15.05% a year, valued with the units held."""
    asset = await _cdb(session, test_user, test_workspace)
    result = await _fill(client, auth_headers, asset, FIXED_15)
    assert result["status"] == "filled", result

    filled = await _values(session, asset, "accrual")
    days = list(br_business_days(PURCHASE, date(2026, 9, 24)))
    assert [v.date for v in filled] == days
    assert result["filled"] == len(days) == 21
    for value in filled:
        price = (1000 * fixed_growth(value.date)).quantize(D("0.000001"))
        assert D(str(value.price)) == price
        assert D(str(value.gross_amount)) == 2 * price
        # After the income tax the bank holds back on the gain: 22.5%, as its
        # first balance shows (2,019.08 of 2,024.62).
        assert D(str(value.amount)) == pytest.approx(2000 + (2 * price - 2000) * D("0.775"), abs=D("0.01"))
    # The placeholder and the provider's values are not this feature's to touch.
    assert [(v.date, v.source) for v in await _values(session, asset) if v.source != "accrual"] == [
        (PURCHASE, "sync"), (FIRST_VALUE, "sync"), (date(2026, 9, 27), "sync"),
    ]

    mid_gap = date(2026, 9, 10)
    by_day = {v.date: v for v in filled}
    for use_gross, reported in ((False, 2019.08), (True, 2024.62)):
        series = dict((await _load_asset_native_values(session, [asset], use_gross=use_gross))[str(asset.id)])
        value = by_day[mid_gap]
        held_back = 1 if use_gross else D(str(value.amount)) / D(str(value.gross_amount))
        assert series[mid_gap] == pytest.approx(float(2 * D(str(value.price)) * held_back))
        assert series[FIRST_VALUE] == reported
        # Both lines lead into the first balance: a day's yield (about R$ 1.13
        # before tax) short of it, no step either way.
        assert 0 < reported - series[date(2026, 9, 24)] < 1.2

    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    assert [v["source"] for v in listed if v["date"] == mid_gap.isoformat()] == ["accrual"]


async def test_a_rate_that_misses_the_first_balance_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    result = await _fill(client, auth_headers, asset, {"kind": "fixed", "annual_rate": "30"})
    assert result["status"] == "mismatch"
    assert (result["on"], result["basis"]) == (FIRST_VALUE.isoformat(), "balance")
    assert result["expected"] == pytest.approx(float(2000 * fixed_growth(FIRST_VALUE, "30")), abs=0.01)
    assert result["reported"] == pytest.approx(2024.62)
    assert await _values(session, asset, "accrual") == []


async def test_an_indexed_cdb_is_filled_from_its_index(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, index_rates
):
    gross = (2000 * cdi_growth(FIRST_VALUE)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, terms=CDI_TERMS, gross=gross, amount=gross - 5)
    gaps = (await _gaps(client, auth_headers))["gaps"]
    assert gaps[0]["model"] == {"kind": "indexed", "annual_rate": 0.0, "index": "CDI", "index_percent": 100.0}
    assert index_rates == []  # listing reads no index

    result = await _fill(client, auth_headers, asset, CDI_100)
    assert result["status"] == "filled", result
    # From before the purchase, so the rate in force then is known, to a
    # business day past the first balance, for a balance dated a day late.
    [(index, start, end)] = index_rates
    assert index == "CDI" and start < PURCHASE and end == date(2026, 9, 28)
    by_day = {v.date: v for v in await _values(session, asset, "accrual")}
    assert D(str(by_day[date(2026, 9, 24)].price)) == (1000 * cdi_growth(date(2026, 9, 24))).quantize(D("0.000001"))


async def test_a_purchase_dated_by_another_issue_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, index_rates
):
    """A connection can report the CDB's issue date for a purchase made weeks
    later: 100% of the CDI from then would have earned far more than the
    balance shows, so the rate cannot fill it."""
    asset = await _cdb(session, test_user, test_workspace, terms=CDI_TERMS, gross=D("2003.00"), amount=D("2002.40"))
    result = await _fill(client, auth_headers, asset, CDI_100)
    assert result["status"] == "mismatch"
    assert result["reported"] == pytest.approx(2003.00)
    assert result["expected"] == pytest.approx(float(2000 * cdi_growth(FIRST_VALUE)), abs=0.01)
    assert await _values(session, asset, "accrual") == []


@pytest.mark.parametrize("computed_for,status", [
    (date(2026, 9, 3), "filled"),  # the next business day
    (date(2026, 9, 1), "filled"),  # the one before
    (date(2026, 9, 4), "mismatch"),  # two business days off
])
async def test_a_balance_may_be_dated_a_business_day_off(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, index_rates,
    computed_for, status,
):
    """A connection can date a balance by the day it reports it, a business
    day before or after the one it was computed for. Over six business days
    one is a sixth of the gain, more than the tolerance: the day decides."""
    first_value = date(2026, 9, 2)
    gross = (2000 * cdi_growth(computed_for)).quantize(D("0.01"))
    asset = await _cdb(
        session, test_user, test_workspace, terms=CDI_TERMS, gross=gross, amount=gross, first_value=first_value,
    )
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == status


async def test_a_trade_inside_the_gap_must_agree_too(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A deposit is made at the unit value of its day: one at another price
    says the rate is not the holding's."""
    asset = await _cdb(session, test_user, test_workspace)
    deposit_day = date(2026, 9, 10)
    trade = AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("1"),
                             price=D("1100"), date=deposit_day, source="pluggy", external_id="t-deposit")
    session.add(trade)
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("3")))
    await session.execute(
        update(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date >= FIRST_VALUE)
        .values(amount=D("2019.08") / 2 * 3, gross_amount=D("2024.62") / 2 * 3)
    )
    await session.commit()

    result = await _fill(client, auth_headers, asset, FIXED_15)
    assert (result["status"], result["on"]) == ("mismatch", deposit_day.isoformat())
    assert result["reported"] == pytest.approx(1100)

    await session.execute(
        update(AssetTransaction).where(AssetTransaction.id == trade.id)
        .values(price=(1000 * fixed_growth(deposit_day)).quantize(D("0.01")))
    )
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    values = {v.date: v for v in await _values(session, asset, "accrual")}
    # Units held each day come from the ledger: 2, then 3 from the deposit on.
    assert D(str(values[date(2026, 9, 9)].gross_amount)) == 2 * D(str(values[date(2026, 9, 9)].price))
    assert D(str(values[deposit_day].gross_amount)) == 3 * D(str(values[deposit_day].price))


IPCA_TERMS = {"type": "FIXED_INCOME", "subtype": "CDB", "rate": "100", "rateType": "IPCA", "fixedAnnualRate": "8.7"}
IPCA_8_7 = {"kind": "indexed", "index": "IPCA", "annual_rate": "8.7"}


def ipca_monthly(last_month: int) -> dict[date, Decimal]:
    return {date(2026, month, 1): D("0.40") for month in range(1, last_month + 1)}


def serve_ipca(monkeypatch, rates: dict[date, Decimal]) -> list[tuple[str, date, date]]:
    asked: list[tuple[str, date, date]] = []

    async def fake(index: str, start: date, end: date):
        asked.append((index, start, end))
        return {d: r for d, r in rates.items() if start <= d <= end}

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", fake)
    return asked


async def test_an_ipca_cdb_is_filled_with_the_ipca_a_month_late(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """September's days earn August's IPCA: the rates are read from three
    months before the purchase's month, for the carry to have something."""
    rates = ipca_monthly(9)
    asked = serve_ipca(monkeypatch, rates)
    model = AccrualModel("indexed", annual_rate=D("8.7"), index="IPCA")
    growth = growth_by_day(model, PURCHASE, FIRST_VALUE, rates)
    assert growth is not None
    gross = (2000 * growth_on(growth, PURCHASE, FIRST_VALUE)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, terms=IPCA_TERMS, gross=gross, amount=gross - D("1"))
    assert (await _gaps(client, auth_headers))["gaps"][0]["model"] == {
        "kind": "indexed", "annual_rate": 8.7, "index": "IPCA", "index_percent": 100.0,
    }
    result = await _fill(client, auth_headers, asset, IPCA_8_7)
    assert result["status"] == "filled", result
    assert asked == [("IPCA", date(2026, 5, 1), date(2026, 9, 28))]
    filled = {v.date: v for v in await _values(session, asset, "accrual")}
    assert D(str(filled[date(2026, 9, 24)].price)) == (1000 * growth_on(growth, PURCHASE, date(2026, 9, 24))).quantize(D("0.000001"))


async def test_an_ipca_too_old_to_stand_in_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """September needs August's IPCA; with nothing after May published, the
    last one is more than two months old."""
    serve_ipca(monkeypatch, ipca_monthly(5))
    asset = await _cdb(session, test_user, test_workspace, terms=IPCA_TERMS)
    assert (await _fill(client, auth_headers, asset, IPCA_8_7))["status"] == "no_data"
    assert await _values(session, asset, "accrual") == []


async def test_a_redemption_inside_the_gap_is_checked_and_followed(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A redemption is made at its day's unit value before tax: it checks the
    rate, and the units held drop from that day on."""
    asset = await _cdb(session, test_user, test_workspace, gross=D("1012.31"), amount=D("1009.54"))
    sale_day = date(2026, 9, 10)
    sale = AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="sell", quantity=D("1"),
                            price=D("1100"), date=sale_day, source="pluggy", external_id="t-sale")
    session.add(sale)
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("1")))
    await session.commit()
    result = await _fill(client, auth_headers, asset, FIXED_15)
    assert (result["status"], result["on"], result["basis"], result["reported"]) == (
        "mismatch", sale_day.isoformat(), "trade", 1100,
    )

    await session.execute(
        update(AssetTransaction).where(AssetTransaction.id == sale.id)
        .values(price=(1000 * fixed_growth(sale_day)).quantize(D("0.000001")))
    )
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    values = {v.date: v for v in await _values(session, asset, "accrual")}
    assert D(str(values[date(2026, 9, 9)].gross_amount)) == 2 * D(str(values[date(2026, 9, 9)].price))
    assert D(str(values[sale_day].gross_amount)) == D(str(values[sale_day].price))


async def test_a_purchase_on_a_closed_day_starts_growing_on_the_next_business_day(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    saturday = date(2026, 8, 22)
    gross = (2000 * fixed_growth(FIRST_VALUE, start=saturday)).quantize(D("0.01"))
    asset = await _cdb(session, test_user, test_workspace, bought=saturday, gross=gross, amount=gross)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    values = {v.date: v for v in await _values(session, asset, "accrual")}
    assert D(str(values[date(2026, 8, 24)].price)) == 1000  # Monday: just received
    assert D(str(values[date(2026, 8, 25)].price)) > 1000


async def test_a_holding_that_changes_while_the_rates_are_read_is_read_again(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """A balance synced while the index is read moves the first value: the
    fill reads the rates again and fills up to the new one."""
    holder: dict[str, Asset] = {}
    asked: list[tuple[date, date]] = []
    synced_on = date(2026, 9, 15)

    async def fake(index: str, start: date, end: date):
        asked.append((start, end))
        if len(asked) == 1:
            gross = (2000 * cdi_growth(synced_on)).quantize(D("0.01"))
            session.add(AssetValue(asset_id=holder["asset"].id, workspace_id=test_workspace.id, amount=gross,
                                   gross_amount=gross, date=synced_on, source="sync"))
            await session.commit()
        return every_day_cdi(start, end)

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", fake)
    gross = (2000 * cdi_growth(FIRST_VALUE)).quantize(D("0.01"))
    holder["asset"] = await _cdb(session, test_user, test_workspace, terms=CDI_TERMS, gross=gross, amount=gross)
    assert (await _fill(client, auth_headers, holder["asset"], CDI_100))["status"] == "filled"
    assert [end for _, end in asked] == [date(2026, 9, 28), date(2026, 9, 16)]
    assert max(v.date for v in await _values(session, holder["asset"], "accrual")) == date(2026, 9, 14)


async def test_a_small_holding_gets_a_cent_of_rounding_not_a_free_pass(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """R$ 1 bought, R$ 1.06 a month later: 6% is not 15.05% a year, however
    small the sums. A cent either way is all the rounding a balance gets."""
    asset = await _cdb(session, test_user, test_workspace, units=D("1"), price=D("1"), gross=D("1.06"), amount=D("1.05"))
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "mismatch"
    await session.execute(
        update(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date >= FIRST_VALUE)
        .values(gross_amount=D("1.01"), amount=D("1.01"))
    )
    await session.commit()
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"


async def test_without_index_rates_only_a_fixed_rate_fills(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    async def disabled(*args):
        raise IndexRatesDisabled

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", disabled)
    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "indexes_disabled"
    assert await _values(session, asset, "accrual") == []
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"


async def test_an_index_no_source_answers_for_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    async def unavailable(*args):
        raise IndexRatesUnavailable("CDI")

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", unavailable)
    asset = await _cdb(session, test_user, test_workspace, terms=CDI_TERMS)
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "no_data"
    assert await _values(session, asset, "accrual") == []


async def test_index_rates_that_stop_too_early_store_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    async def stale(index, start, end):
        return every_day_cdi(start, date(2026, 9, 1))

    monkeypatch.setattr(accrual_fill_service, "get_index_rates", stale)
    asset = await _cdb(session, test_user, test_workspace, terms=CDI_TERMS)
    assert (await _fill(client, auth_headers, asset, CDI_100))["status"] == "no_data"


async def test_a_filled_gap_is_not_filled_twice_and_can_be_removed(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    gaps = await _gaps(client, auth_headers)
    assert gaps["gaps"] == []
    assert gaps["filled_asset_ids"] == gaps["accrual_asset_ids"] == [str(asset.id)]
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "no_gap"
    assert len(await _values(session, asset, "accrual")) == 21

    resp = await client.delete(f"/api/price-history/assets/{asset.id}", headers=auth_headers)
    assert resp.json() == {"removed": 21}
    gaps = await _gaps(client, auth_headers)
    assert [g["asset_id"] for g in gaps["gaps"]] == [str(asset.id)]
    assert gaps["filled_asset_ids"] == gaps["accrual_asset_ids"] == []


async def test_a_market_symbol_does_not_fill_a_cdb(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    asset = await _cdb(session, test_user, test_workspace)
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers)
    assert resp.json()["status"] == "no_gap"


@pytest.mark.parametrize(
    "body",
    [
        {"symbol": "AAPL", "model": FIXED_15},
        {},
        {"model": {"kind": "fixed", "annual_rate": "10", "index": "CDI"}},
        {"model": {"kind": "indexed", "index_percent": "100"}},
        {"model": {"kind": "indexed", "index": "IGPM"}},
        {"model": {"kind": "indexed", "index": "CDI", "index_percent": "0"}},
        {"model": {"kind": "fixed", "annual_rate": "5000"}},
        {"model": {"kind": "fixed", "annual_rate": "10", "day_count": "act365"}},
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
    viewer = await client.post(url, json={"model": FIXED_15}, headers=viewer_auth_headers)
    assert viewer.status_code == 403
    other = await client.post(url, json={"model": FIXED_15}, headers={**auth_headers, "X-Workspace-Id": str(other_workspace.id)})
    assert other.status_code == 404
    assert await _values(session, asset, "accrual") == []


def test_the_tax_held_back_is_the_share_the_first_balance_shows():
    """Its net and gross values give the share of the gain the bank holds
    back; the filled-in days take the same share."""
    from app.services.accrual_fill_service import AverageCost, tax_share
    from app.services.price_history_service import Gap, Shares, StoredPoint

    trades = [(PURCHASE, "buy", D(2), D(1000))]
    shares, costs = Shares(trades, []), AverageCost(trades, D(1000))

    def gap(amount: Decimal, gross: Optional[Decimal]) -> Gap:
        day_before = FIRST_VALUE - timedelta(days=1)
        return Gap(PURCHASE, day_before, StoredPoint(FIRST_VALUE, amount, None, "sync", gross), day_before)

    assert tax_share(gap(D("2019.08"), D("2024.62")), shares, costs) == pytest.approx(D("0.225"), abs=D("0.001"))
    assert tax_share(gap(D("2024.62"), D("2024.62")), shares, costs) == 0
    # Reported without its gross value: nothing says what is held back.
    assert tax_share(gap(D("2019.08"), None), shares, costs) is None
    # Never more than the whole gain, nor anything without one.
    assert tax_share(gap(D("1500"), D("2024.62")), shares, costs) == 1
    assert tax_share(gap(D("1990"), D("1999")), shares, costs) == 0


def test_the_gain_taxed_is_over_what_was_paid_for_the_units_held():
    """A deposit at a later, higher unit value has made less gain than the
    first purchase: the tax share is measured against the average cost."""
    from app.services.accrual_fill_service import AverageCost, tax_share
    from app.services.price_history_service import Gap, Shares, StoredPoint

    first, second, value_day = date(2026, 3, 2), date(2026, 6, 1), date(2026, 9, 1)
    trades = [(first, "buy", D(1), D(1000)), (second, "buy", D(1), D("1034.33"))]
    costs = AverageCost(trades, D(1000))
    assert costs.on(date(2026, 5, 29)) == 1000
    assert costs.on(value_day) == D("1017.165")
    # Gross 2,140 on 2,034.33 paid: a 105.67 gain, 22.5% of it held back.
    net = D("2140") - D("105.67") * D("0.225")
    reference = StoredPoint(value_day, net, None, "sync", D("2140"))
    gap = Gap(first, value_day - timedelta(days=1), reference, value_day - timedelta(days=1))
    assert tax_share(gap, Shares(trades, []), costs) == pytest.approx(D("0.225"), abs=D("0.0001"))
    # A redemption takes its units out at the average, leaving the average as it was.
    costs = AverageCost([*trades, (value_day, "sell", D(1), D(1070))], D(1000))
    assert costs.on(value_day) == D("1017.165")


# --- Readers ----------------------------------------------------------------------------


async def test_a_value_reported_on_a_filled_day_wins(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    from app.services.asset_service import _get_value_as_of, get_asset_value_trend

    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    statement_day = date(2026, 9, 10)
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("2010"), date=statement_day,
                           source="sync"))
    await session.commit()

    series = (await _load_asset_native_values(session, [asset]))[str(asset.id)]
    assert [v for d, v in series if d == statement_day] == [2010.0]
    trend = await get_asset_value_trend(session, asset.id, test_workspace.id)
    assert trend is not None
    assert [p["amount"] for p in trend if p["date"] == statement_day.isoformat()] == [2010.0]
    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    assert [(v["source"], v["amount"]) for v in listed if v["date"] == statement_day.isoformat()] == [("sync", 2010.0)]
    latest = await _get_value_as_of(session, asset.id, date(2026, 9, 11))
    assert latest is not None and latest.source == "sync"


async def test_filled_values_count_nowhere_once_the_ledger_no_longer_adds_up(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """As in ADR 0080: units the trades no longer explain mean the filled-in
    prices say nothing about the value held, in every reader at once."""
    asset = await _cdb(session, test_user, test_workspace)
    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("5")))
    await session.commit()
    series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
    assert date(2026, 9, 10) not in series
    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    assert [v for v in listed if v["source"] == "accrual"] == []


async def test_performance_follows_the_filled_days(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """Before the fill the holding is observed from its first balance, and
    the month's yield lands on that day; after it, from the purchase on."""
    from app.services import asset_service, portfolio_performance_service

    for module in (asset_service, portfolio_performance_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 9, 28))

    async def performance() -> dict:
        resp = await client.get(
            "/api/assets/performance", params={"period": "1y", "asset_ids": [str(asset.id)]}, headers=auth_headers
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    asset = await _cdb(session, test_user, test_workspace)
    before = await performance()
    assert before["valuation_start_date"] == FIRST_VALUE.isoformat()

    assert (await _fill(client, auth_headers, asset, FIXED_15))["status"] == "filled"
    after = await performance()
    assert after["valuation_start_date"] < "2026-09-01"
    assert after["portfolio_return"] == pytest.approx(before["portfolio_return"], abs=0.01)
    inside = [p["portfolio"] for p in after["points"] if "2026-08-26" <= p["date"] < FIRST_VALUE.isoformat()]
    assert inside and inside == sorted(inside) and 0 < inside[-1] < after["portfolio_return"]
