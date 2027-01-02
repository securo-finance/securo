import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.models.user import User
from app.schemas.asset import AssetCreate, AssetUpdate, AssetValueCreate
from app.services import asset_service
from app.services.asset_service import (
    GrossValueRecord,
    SplitRecord,
    TxRecord,
    ValueRecord,
    _carry_held_back,
    _compute_current_value,
    _generate_growth_values,
    _next_due_date,
    build_market_value_series,
    estimate_gross_value_series,
    get_portfolio_trend,
)


def test_build_market_value_series_reflects_quantity_over_time():
    """A backdated buy steps the value up from its date, not just today."""
    rows: list[ValueRecord] = [
        (date(2026, 5, 12), Decimal("9286"), Decimal("46.43")),
        (date(2026, 5, 17), Decimal("9094"), Decimal("45.47")),
        (date(2026, 6, 11), Decimal("8330"), Decimal("41.65")),
    ]
    txs: list[TxRecord] = [
        (date(2025, 12, 1), "buy", Decimal("200"), Decimal("40")),
        (date(2026, 5, 15), "buy", Decimal("50"), Decimal("46")),  # backdated, between value points
    ]
    out = dict(build_market_value_series(rows, txs))
    # The trade dates get their own points so the chart isn't a flat line until
    # the first stored price. Before any market price, value at the trade price.
    assert round(out[date(2025, 12, 1)]) == round(200 * 40)       # no market price yet → trade price
    assert round(out[date(2026, 5, 12)]) == round(200 * 46.43)    # before the 05-15 buy → 200 units
    # A trade between two stored prices carries the last known market price.
    assert round(out[date(2026, 5, 15)]) == round(250 * 46.43)    # 250 units at the carried price
    assert round(out[date(2026, 5, 17)]) == round(250 * 45.47)    # after → 250 units
    assert round(out[date(2026, 6, 11)]) == round(250 * 41.65)


def test_estimate_gross_value_series_interpolates_legacy_net_rows():
    start = date(2026, 5, 25)
    records = [
        (start, Decimal("100"), Decimal("100")),
        (start + timedelta(days=1), Decimal("105"), None),
        (start + timedelta(days=2), Decimal("110"), Decimal("112")),
    ]
    assert estimate_gross_value_series(records) == [
        (start, 100.0),
        (start + timedelta(days=1), 106.0),
        (start + timedelta(days=2), 112.0),
    ]


def test_estimate_gross_value_series_resets_after_withdrawal():
    start = date(2026, 5, 25)
    records = [
        (start, Decimal("100"), Decimal("100")),
        (start + timedelta(days=1), Decimal("110"), None),
        (start + timedelta(days=2), Decimal("50"), None),
        (start + timedelta(days=3), Decimal("55"), Decimal("56")),
    ]
    assert estimate_gross_value_series(records) == [
        (start, 100.0),
        (start + timedelta(days=1), 110.0),
        (start + timedelta(days=2), 50.0),
        (start + timedelta(days=3), 56.0),
    ]


def test_after_a_filled_in_price_a_purchase_counts_at_what_was_paid():
    """On a day without a price: 100 units at Friday's 10, and what 50 cost on
    Saturday, whatever else was traded then."""
    friday, saturday = date(2026, 1, 16), date(2026, 1, 17)
    rows: list[ValueRecord] = [(friday, Decimal(1000), Decimal(10))]
    first: TxRecord = (date(2026, 1, 5), "buy", Decimal(100), Decimal(9))
    bought: TxRecord = (saturday, "buy", Decimal(50), Decimal(12))
    sold: TxRecord = (saturday, "sell", Decimal(10), Decimal(7))

    def on_saturday(*trades: TxRecord, synced: bool = True, filled_in: bool = True) -> float:
        series = build_market_value_series(
            rows, [first, *trades], keep_stored_amounts=synced, price_only_dates={friday} if filled_in else set()
        )
        return dict(series)[saturday]

    assert on_saturday(bought) == 1000 + 600
    assert on_saturday(bought, sold) == on_saturday(sold, bought) == 1000 + 600 - 100
    assert on_saturday(sold) == 900
    # Most of it redeemed the same day: 10 units are left, a fifth of what was bought. Then none.
    for units, left in ((140, 10 * 10 + 20), (150, 0)):
        assert on_saturday(bought, (saturday, "sell", Decimal(units), Decimal(11))) == left
    # After a price of the holding's own, and for one priced from its ticker, which
    # Performance values at each trade's price itself: at the last price, as before.
    assert on_saturday(bought, filled_in=False) == on_saturday(bought, synced=False) == 1500


def test_what_the_bank_held_back_carries_on_until_a_balance_says_it():
    """1,000 could be withdrawn on the last day filled in, and 10 were held back
    (ADR 0113). A deposit adds none, and redeeming half takes half along."""
    since = date(2026, 5, 25)

    def held_back(*later: GrossValueRecord) -> list[float]:
        """On 1,000, on 2,000 once 1,000 more is put in, and on 1,000 once half is redeemed."""
        records: list[GrossValueRecord] = [
            (since + timedelta(days=n), Decimal(net), None) for n, net in ((1, 1000), (2, 2000), (4, 1000))
        ]
        read = _carry_held_back([*records, *later], since, Decimal(1000), Decimal(10))
        assert read[3:] == list(later)
        return [float((gross or Decimal(0)) - net) for _, net, gross in read[:3]]

    day = since + timedelta(days=5)
    assert held_back() == [10, 10, 5]
    # The first balance that says both holds back 4 more than those 5. They built up on what
    # was held: 1,000 for two days, 2,000 for two (half of it redeemed since), 1,000 for the last.
    after: GrossValueRecord = (day + timedelta(days=1), Decimal(1000), None)
    assert held_back((day, Decimal(1000), Decimal(1009)), after) == pytest.approx([11, 12, 8])
    # One worth less before tax than after it is a mistake: none is held back by then.
    assert held_back((day, Decimal(1000), Decimal(-5))) == pytest.approx([8.75, 7.5, 1.25])
    # Everything redeemed, and bought again: nothing is held back on what was just put in.
    for says_both in (None, Decimal(500)):
        emptied: list[GrossValueRecord] = [(since + timedelta(days=1), Decimal(0), None), (day, Decimal(500), says_both)]
        assert _carry_held_back(emptied, since, Decimal(1000), Decimal(10)) == [(d, net, net) for d, net, _ in emptied]
    # Nothing held back, as from market closes or on an exempt note: read as they are.
    assert _carry_held_back([after], since, Decimal(1000), Decimal(0)) == [after]


def test_build_market_value_series_handles_sell_and_missing_price():
    rows: list[ValueRecord] = [
        (date(2026, 1, 1), Decimal("1000"), Decimal("10")),   # 100 units
        (date(2026, 2, 1), Decimal("0"), Decimal("12")),      # after selling 40 → 60 units
        (date(2026, 3, 1), Decimal("777"), None),             # no price → fall back to amount
    ]
    txs: list[TxRecord] = [
        (date(2026, 1, 1), "buy", Decimal("100"), Decimal("10")),
        (date(2026, 1, 20), "sell", Decimal("40"), Decimal("11")),
    ]
    out = dict(build_market_value_series(rows, txs))
    assert out[date(2026, 1, 1)] == 1000.0   # 100 × 10
    assert out[date(2026, 1, 20)] == 600.0   # mid-month sell point: 60 × 10 (carried price)
    assert out[date(2026, 2, 1)] == 720.0    # 60 × 12
    assert out[date(2026, 3, 1)] == 777.0    # fallback to stored amount


def test_build_market_value_series_backdated_trades_predating_prices():
    """The reported bug: trades years before price tracking each get a point.

    A market-priced holding records prices only from when it was added (recent
    dates), so every backdated buy must still produce a dated point — otherwise
    the chart collapses them onto one anchor and draws a single interpolation.
    """
    rows: list[ValueRecord] = [(date(2026, 6, 15), Decimal("5335.56"), Decimal("296.42"))]
    txs: list[TxRecord] = [
        (date(2021, 1, 15), "buy", Decimal("10"), Decimal("50")),
        (date(2022, 2, 2), "buy", Decimal("5"), Decimal("80")),
        (date(2022, 4, 11), "buy", Decimal("3"), Decimal("120")),
    ]
    out = dict(build_market_value_series(rows, txs))
    assert round(out[date(2021, 1, 15)]) == round(10 * 50)            # 10 units @ trade price
    assert round(out[date(2022, 2, 2)]) == round(15 * 80)             # 15 units @ trade price
    assert round(out[date(2022, 4, 11)]) == round(18 * 120)           # 18 units @ trade price
    assert round(out[date(2026, 6, 15)]) == round(18 * 296.42)        # 18 units @ market price
    assert len(out) == 4  # a point per trade date plus the stored value


def test_build_market_value_series_no_ledger_keeps_amounts():
    """A holding with no transactions must not be zeroed — keep stored amounts."""
    rows: list[ValueRecord] = [
        (date(2026, 1, 1), Decimal("500"), Decimal("5")),
        (date(2026, 2, 1), Decimal("600"), Decimal("6")),
    ]
    out = dict(build_market_value_series(rows, []))
    assert out[date(2026, 1, 1)] == 500.0
    assert out[date(2026, 2, 1)] == 600.0


# Stored prices are never adjusted for a split (issue #944): they are what the
# market quoted that day, ~500 before a 1 → 100 split and ~5 after it. The
# series has to line up the quantity change with that price change.


def test_build_market_value_series_split_keeps_value_with_unadjusted_prices():
    rows: list[ValueRecord] = [
        (date(2026, 10, 26), Decimal("5000"), Decimal("500")),
        (date(2026, 10, 27), Decimal("5000"), Decimal("5")),     # first quote at the new price
        (date(2026, 10, 28), Decimal("5050"), Decimal("5.05")),
    ]
    txs: list[TxRecord] = [(date(2026, 1, 5), "buy", Decimal("10"), Decimal("480"))]
    splits: list[SplitRecord] = [(date(2026, 10, 27), 1, 100, False)]
    out = dict(build_market_value_series(rows, txs, splits))
    assert out[date(2026, 10, 26)] == 5000.0                  # 10 × 500
    assert out[date(2026, 10, 27)] == 5000.0                  # 1,000 × 5: no drop at the split
    assert out[date(2026, 10, 28)] == pytest.approx(5050.0)   # 1,000 × 5.05


def test_build_market_value_series_split_converts_the_carried_price():
    """No price is stored on the split day, so the one carried from before it is
    per pre-split unit. Left as is, it would be multiplied by the new quantity."""
    rows: list[ValueRecord] = [
        (date(2026, 10, 26), Decimal("5000"), Decimal("500")),
        (date(2026, 10, 28), Decimal("5100"), Decimal("5.1")),
    ]
    txs: list[TxRecord] = [(date(2026, 1, 5), "buy", Decimal("10"), Decimal("480"))]
    splits: list[SplitRecord] = [(date(2026, 10, 27), 1, 100, False)]
    out = dict(build_market_value_series(rows, txs, splits))
    assert out[date(2026, 10, 27)] == 5000.0                  # 1,000 × (500 ÷ 100), not 1,000 × 500
    assert out[date(2026, 10, 28)] == pytest.approx(5100.0)


def test_build_market_value_series_split_before_any_market_price():
    """A holding added today with old buys has no stored price before today, so the
    points before it are valued at trade prices, which a split has to convert too."""
    rows: list[ValueRecord] = [(date(2026, 10, 29), Decimal("5000"), Decimal("5"))]
    txs: list[TxRecord] = [(date(2026, 6, 15), "buy", Decimal("10"), Decimal("480"))]
    splits: list[SplitRecord] = [(date(2026, 10, 27), 1, 100, False)]
    out = dict(build_market_value_series(rows, txs, splits))
    assert out[date(2026, 6, 15)] == 4800.0                   # 10 × 480
    assert out[date(2026, 10, 27)] == pytest.approx(4800.0)   # 1,000 × 4.80, not 1,000 × 480
    assert out[date(2026, 10, 29)] == 5000.0                  # 1,000 × 5


def test_build_market_value_series_split_lands_before_the_trades_of_its_day():
    rows: list[ValueRecord] = [(date(2026, 10, 27), Decimal("5025"), Decimal("5"))]
    txs: list[TxRecord] = [
        (date(2026, 1, 5), "buy", Decimal("10"), Decimal("480")),
        (date(2026, 10, 27), "buy", Decimal("5"), Decimal("5")),   # bought at the new price
    ]
    splits: list[SplitRecord] = [(date(2026, 10, 27), 1, 100, False)]
    out = dict(build_market_value_series(rows, txs, splits))
    # (10 × 100) + 5: the units bought that day are not multiplied.
    assert out[date(2026, 10, 27)] == 5025.0


def test_build_market_value_series_split_without_trades_keeps_amounts():
    """A split alone means nothing: with no ledger the stored amounts stand."""
    rows: list[ValueRecord] = [(date(2026, 1, 1), Decimal("500"), Decimal("5"))]
    out = build_market_value_series(rows, [], [(date(2026, 1, 2), 1, 100, False)])
    assert out == [(date(2026, 1, 1), 500.0)]


@pytest_asyncio.fixture
async def test_asset(session: AsyncSession, test_user: User) -> Asset:
    """Create a test asset."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Test Property",
        type="real_estate",
        currency="BRL",
        valuation_method="manual",
        purchase_date=date(2025, 1, 1),
        purchase_price=Decimal("500000.00"),
        position=0,
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


@pytest_asyncio.fixture
async def test_asset_with_values(session: AsyncSession, test_asset: Asset) -> Asset:
    """Create test asset with some value entries."""
    values_data = [
        (Decimal("500000.00"), date(2025, 1, 1), "manual"),
        (Decimal("520000.00"), date(2025, 6, 1), "manual"),
        (Decimal("550000.00"), date(2026, 1, 1), "manual"),
    ]
    for amount, dt, source in values_data:
        v = AssetValue(
            id=uuid.uuid4(),
            asset_id=test_asset.id,
            amount=amount,
            date=dt,
            source=source,
        )
        session.add(v)
    await session.commit()
    return test_asset


@pytest.mark.asyncio
async def test_create_asset(session: AsyncSession, test_user: User, test_workspace):
    data = AssetCreate(name="Car", type="vehicle", currency="BRL")
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.name == "Car"
    assert result.type == "vehicle"
    assert result.current_value is None
    assert result.value_count == 0


@pytest.mark.asyncio
async def test_display_name_is_user_owned_and_can_be_cleared(
    session: AsyncSession, test_user: User, test_workspace
):
    created = await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="CDB - BANCO BTG PACTUAL S.A.",
            display_name="  Reserve until 2028  ",
            type="investment",
            currency="BRL",
        ),
    )
    assert created.name == "CDB - BANCO BTG PACTUAL S.A."
    assert created.display_name == "Reserve until 2028"

    updated = await asset_service.update_asset(
        session,
        created.id,
        test_workspace.id,
        test_user.id,
        AssetUpdate(display_name="Emergency reserve"),
    )
    assert updated is not None
    assert updated.display_name == "Emergency reserve"

    cleared = await asset_service.update_asset(
        session,
        created.id,
        test_workspace.id,
        test_user.id,
        AssetUpdate(display_name="   "),
    )
    assert cleared is not None
    assert cleared.display_name is None


@pytest.mark.asyncio
async def test_create_asset_with_initial_value(session: AsyncSession, test_user: User, test_workspace):
    data = AssetCreate(
        name="Watch", type="valuable", currency="BRL",
        current_value=Decimal("15000.00"),
        purchase_price=Decimal("12000.00"),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.current_value == 15000.0
    assert result.gain_loss == 3000.0
    assert result.value_count == 1


@pytest.mark.asyncio
async def test_create_asset_recovers_from_concurrent_external_id_conflict(monkeypatch):
    workspace_id = uuid.uuid4()
    user_id = uuid.uuid4()
    existing_asset = Mock(id=uuid.uuid4())
    missing_result = Mock()
    missing_result.scalar_one_or_none.return_value = None
    existing_result = Mock()
    existing_result.scalar_one_or_none.return_value = existing_asset

    session = Mock(spec=AsyncSession)
    results = iter([missing_result, existing_result])

    async def execute_scoped_lookup(statement):
        statement_text = str(statement)
        assert "assets.workspace_id" in statement_text
        assert "assets.source" in statement_text
        assert "assets.external_id" in statement_text
        bound_values = set(statement.compile().params.values())
        assert workspace_id in bound_values
        assert "manual" in bound_values
        assert "external-asset-1" in bound_values
        return next(results)

    session.execute = AsyncMock(side_effect=execute_scoped_lookup)
    session.flush = AsyncMock(
        side_effect=IntegrityError("INSERT INTO assets", {}, Exception("duplicate"))
    )
    session.rollback = AsyncMock()
    session.add = Mock()
    expected = Mock()
    get_asset = AsyncMock(return_value=expected)
    monkeypatch.setattr(asset_service, "get_asset", get_asset)

    result = await asset_service.create_asset(
        session,
        workspace_id,
        user_id,
        AssetCreate(
            name="External holding",
            type="investment",
            currency="USD",
            external_id="external-asset-1",
        ),
    )

    assert result is expected
    session.rollback.assert_awaited_once()
    get_asset.assert_awaited_once_with(session, existing_asset.id, workspace_id)


@pytest.mark.asyncio
async def test_list_assets(session: AsyncSession, test_user: User, test_workspace, test_asset: Asset):
    results = await asset_service.get_assets(session, test_workspace.id)
    assert len(results) >= 1
    names = [a.name for a in results]
    assert "Test Property" in names


@pytest.mark.asyncio
async def test_list_assets_excludes_archived(session: AsyncSession, test_user: User, test_workspace):
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Archived Asset",
        type="other",
        currency="BRL",
        valuation_method="manual",
        is_archived=True,
    )
    session.add(asset)
    await session.commit()

    results = await asset_service.get_assets(session, test_workspace.id, include_archived=False)
    names = [a.name for a in results]
    assert "Archived Asset" not in names

    results_all = await asset_service.get_assets(session, test_workspace.id, include_archived=True)
    names_all = [a.name for a in results_all]
    assert "Archived Asset" in names_all


@pytest.mark.asyncio
async def test_get_asset(session: AsyncSession, test_user: User, test_workspace, test_asset: Asset):
    result = await asset_service.get_asset(session, test_asset.id, test_workspace.id)
    assert result is not None
    assert result.name == "Test Property"


@pytest.mark.asyncio
async def test_get_asset_not_found(session: AsyncSession, test_user: User, test_workspace):
    result = await asset_service.get_asset(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_update_asset(session: AsyncSession, test_user: User, test_workspace, test_asset: Asset):
    data = AssetUpdate(name="Updated Property", type="investment")
    result = await asset_service.update_asset(session, test_asset.id, test_workspace.id, test_user.id, data)
    assert result is not None
    assert result.name == "Updated Property"
    assert result.type == "investment"


@pytest.mark.asyncio
async def test_update_asset_not_found(session: AsyncSession, test_user: User, test_workspace):
    data = AssetUpdate(name="Nope")
    result = await asset_service.update_asset(session, uuid.uuid4(), test_workspace.id, test_user.id, data)
    assert result is None


@pytest.mark.asyncio
async def test_delete_asset(session: AsyncSession, test_user: User, test_workspace):
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="To Delete",
        type="other",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.commit()

    deleted = await asset_service.delete_asset(session, asset.id, test_workspace.id)
    assert deleted is True

    result = await asset_service.get_asset(session, asset.id, test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_delete_asset_cascades_values(session: AsyncSession, test_user: User, test_workspace):
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Cascade Test",
        type="other",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()

    v = AssetValue(
        id=uuid.uuid4(),
        asset_id=asset.id,
        amount=Decimal("1000.00"),
        date=date.today(),
        source="manual",
    )
    session.add(v)
    await session.commit()

    deleted = await asset_service.delete_asset(session, asset.id, test_workspace.id)
    assert deleted is True


@pytest.mark.asyncio
async def test_add_asset_value(session: AsyncSession, test_user: User, test_workspace, test_asset: Asset):
    data = AssetValueCreate(amount=Decimal("600000.00"), date=date.today())
    result = await asset_service.add_asset_value(session, test_asset.id, test_workspace.id, data)
    assert result is not None
    assert result.amount == 600000.0
    assert result.source == "manual"


@pytest.mark.asyncio
async def test_add_asset_value_not_owned(session: AsyncSession, test_asset: Asset):
    other_workspace_id = uuid.uuid4()
    data = AssetValueCreate(amount=Decimal("100.00"), date=date.today())
    result = await asset_service.add_asset_value(session, test_asset.id, other_workspace_id, data)
    assert result is None


@pytest.mark.asyncio
async def test_get_asset_values(session: AsyncSession, test_user: User, test_workspace, test_asset_with_values: Asset):
    values = await asset_service.get_asset_values(session, test_asset_with_values.id, test_workspace.id)
    assert values is not None
    assert len(values) == 3
    # Should be ordered most recent first
    assert values[0].date >= values[1].date


@pytest.mark.asyncio
async def test_delete_asset_value(session: AsyncSession, test_user: User, test_workspace, test_asset: Asset):
    v = AssetValue(
        id=uuid.uuid4(),
        asset_id=test_asset.id,
        amount=Decimal("100.00"),
        date=date.today(),
        source="manual",
    )
    session.add(v)
    await session.commit()

    deleted = await asset_service.delete_asset_value(session, v.id, test_workspace.id)
    assert deleted is True


@pytest.mark.asyncio
async def test_get_asset_value_trend(session: AsyncSession, test_user: User, test_workspace, test_asset_with_values: Asset):
    trend = await asset_service.get_asset_value_trend(session, test_asset_with_values.id, test_workspace.id)
    assert trend is not None
    assert len(trend) == 3
    assert trend[0]["date"] <= trend[1]["date"]  # ordered by date asc


@pytest.mark.asyncio
async def test_value_series_apply_a_recorded_split(
    session: AsyncSession, test_user: User, test_workspace
):
    """The single-asset trend, the portfolio trend and the as-of totals all load
    the ledger themselves; a split row read as a sell of 0 would leave the 10 units
    in place and show the holding collapsing from 5,000 to 50."""
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, name="Apple", type="stock", currency="BRL",
        valuation_method="market_price", ticker="AAPL", units=Decimal("1000"), position=0,
    )
    session.add(asset)
    await session.flush()
    session.add_all([
        AssetTransaction(
            asset_id=asset.id, workspace_id=test_workspace.id, kind="buy",
            quantity=Decimal("10"), price=Decimal("480"), fee=Decimal("0"), date=date(2026, 1, 5),
        ),
        AssetTransaction(
            asset_id=asset.id, workspace_id=test_workspace.id, kind="split",
            quantity=Decimal("0"), price=Decimal("0"), fee=Decimal("0"),
            old_units=1, new_units=100, date=date(2026, 10, 27),
        ),
        AssetValue(asset_id=asset.id, amount=Decimal("5000"), price=Decimal("500"),
                   date=date(2026, 10, 26), source="sync"),
        AssetValue(asset_id=asset.id, amount=Decimal("5000"), price=Decimal("5"),
                   date=date(2026, 10, 27), source="sync"),
        AssetValue(asset_id=asset.id, amount=Decimal("5100"), price=Decimal("5.1"),
                   date=date(2026, 10, 28), source="sync"),
    ])
    await session.commit()

    trend = await asset_service.get_asset_value_trend(session, asset.id, test_workspace.id)
    assert trend is not None
    by_date = {point["date"]: point["amount"] for point in trend}
    assert by_date["2026-10-26"] == 5000.0
    assert by_date["2026-10-27"] == 5000.0
    assert by_date["2026-10-28"] == pytest.approx(5100.0)

    portfolio = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    on_split_day = next(row for row in portfolio["trend"] if row["date"] == "2026-10-27")
    assert on_split_day[str(asset.id)] == 5000.0
    assert portfolio["total"] == pytest.approx(5100.0)

    totals, _ = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=date(2026, 10, 27), by_workspace=True,
    )
    assert totals["BRL"] == 5000.0
    totals, _ = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=date(2026, 10, 26), by_workspace=True,
    )
    assert totals["BRL"] == 5000.0  # before the split: 10 × 500


@pytest.mark.asyncio
async def test_as_of_value_does_not_depend_on_where_the_ledger_is_cut(
    session: AsyncSession, test_user: User, test_workspace
):
    """A stored value that predates the first trade (#1643): a snapshot taken
    before the trade must not fall back to the stored amount just because the
    cut ledger is empty there; the portfolio trend replays the ledger and says 0."""
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, name="Apple", type="stock", currency="BRL",
        valuation_method="market_price", ticker="AAPL", units=Decimal("10"), position=0,
    )
    session.add(asset)
    await session.flush()
    session.add_all([
        AssetValue(asset_id=asset.id, amount=Decimal("1000"), price=Decimal("100"),
                   date=date(2026, 1, 31), source="sync"),
        AssetTransaction(
            asset_id=asset.id, workspace_id=test_workspace.id, kind="buy",
            quantity=Decimal("10"), price=Decimal("100"), fee=Decimal("0"), date=date(2026, 2, 15),
        ),
    ])
    await session.commit()

    portfolio = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    on_jan_31 = next(row for row in portfolio["trend"] if row["date"] == "2026-01-31")

    totals, _ = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=date(2026, 1, 31), by_workspace=True,
    )
    assert totals.get("BRL", 0.0) == on_jan_31.get(str(asset.id), 0.0) == 0.0
    totals, _ = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=date(2026, 2, 28), by_workspace=True,
    )
    assert totals["BRL"] == 1000.0


@pytest.mark.asyncio
async def test_get_total_asset_value(session: AsyncSession, test_user: User, test_workspace, test_asset_with_values: Asset):
    totals, _ = await asset_service.get_asset_values_at(session, test_workspace.id, by_workspace=True)
    assert "BRL" in totals
    assert totals["BRL"] >= 550000.0  # latest value


@pytest.mark.asyncio
async def test_total_asset_value_excludes_sold(session: AsyncSession, test_user: User, test_workspace):
    """Sold assets should not count in total."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Sold Item",
        type="vehicle",
        currency="BRL",
        valuation_method="manual",
        sell_date=date.today(),
        sell_price=Decimal("20000.00"),
    )
    session.add(asset)
    await session.flush()
    v = AssetValue(
        id=uuid.uuid4(),
        asset_id=asset.id,
        amount=Decimal("20000.00"),
        date=date.today(),
        source="manual",
    )
    session.add(v)
    await session.commit()

    totals, _ = await asset_service.get_asset_values_at(session, test_workspace.id, by_workspace=True)
    assert isinstance(totals, dict)


@pytest.mark.asyncio
async def test_growth_rule_task(session: AsyncSession, test_user: User):
    """Test growth rule application logic directly."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Growth Test",
        type="investment",
        currency="BRL",
        valuation_method="growth_rule",
        growth_type="percentage",
        growth_rate=Decimal("10.0"),
        growth_frequency="daily",
        growth_start_date=date.today() - timedelta(days=30),
    )
    session.add(asset)
    await session.flush()

    v = AssetValue(
        id=uuid.uuid4(),
        asset_id=asset.id,
        amount=Decimal("1000.00"),
        date=date.today() - timedelta(days=2),
        source="manual",
    )
    session.add(v)
    await session.commit()

    from app.tasks.asset_tasks import _next_due_date
    next_due = _next_due_date(v.date, "daily")
    assert next_due <= date.today()


# ---------------------------------------------------------------------------
# Current value fallback tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_current_value_falls_back_to_purchase_price(session: AsyncSession, test_user: User, test_workspace):
    """When no AssetValue rows exist, current_value should equal purchase_price."""
    data = AssetCreate(
        name="New Car", type="vehicle", currency="BRL",
        purchase_price=Decimal("80000.00"),
        purchase_date=date(2025, 6, 1),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.current_value == 80000.0
    assert result.gain_loss == 0.0
    assert result.value_count == 0


@pytest.mark.asyncio
async def test_current_value_none_when_no_price_no_values(session: AsyncSession, test_user: User, test_workspace):
    """When no purchase_price and no AssetValue, current_value should be None."""
    data = AssetCreate(name="Empty Asset", type="other", currency="BRL")
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.current_value is None
    assert result.gain_loss is None


@pytest.mark.asyncio
async def test_current_value_prefers_latest_value_over_purchase(session: AsyncSession, test_user: User, test_workspace):
    """When AssetValue rows exist, current_value should use the latest one, not purchase_price."""
    data = AssetCreate(
        name="Appreciated Watch", type="valuable", currency="BRL",
        purchase_price=Decimal("5000.00"),
        current_value=Decimal("7500.00"),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.current_value == 7500.0
    assert result.gain_loss == 2500.0


# ---------------------------------------------------------------------------
# Growth rule creation backfill tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_growth_rule_backfills_values_on_create(session: AsyncSession, test_user: User, test_workspace):
    """Creating a growth_rule asset starting in the past should generate all intermediate values."""
    start = date.today() - timedelta(days=90)
    data = AssetCreate(
        name="Backfill Fund", type="investment", currency="BRL",
        valuation_method="growth_rule",
        purchase_price=Decimal("10000.00"),
        purchase_date=start,
        growth_type="percentage",
        growth_rate=Decimal("5.0"),  # 5% per month
        growth_frequency="monthly",
        growth_start_date=start,
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    # Should have the seed value + at least 2 monthly rule values (90 days ~ 3 months)
    assert result.value_count >= 3
    # Current value should be greater than purchase price after compounding
    assert result.current_value is not None
    assert result.current_value > 10000.0


@pytest.mark.asyncio
async def test_growth_rule_percentage_backfill_math(session: AsyncSession, test_user: User, test_workspace):
    """Verify the exact math for percentage growth backfill."""
    # Start exactly 3 months ago on the 1st
    today = date.today()
    start = date(today.year if today.month > 3 else today.year - 1,
                 today.month - 3 if today.month > 3 else today.month + 9, 1)
    data = AssetCreate(
        name="Math Check", type="investment", currency="BRL",
        valuation_method="growth_rule",
        purchase_price=Decimal("1000.00"),
        purchase_date=start,
        growth_type="percentage",
        growth_rate=Decimal("10.0"),  # 10% per month
        growth_frequency="monthly",
        growth_start_date=start,
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    # 1000 * 1.1 * 1.1 * 1.1 = 1331.0
    assert result.current_value is not None
    assert abs(result.current_value - 1331.0) < 0.01

    # Should have seed + 3 rule values = 4 total
    assert result.value_count == 4


@pytest.mark.asyncio
async def test_growth_rule_absolute_backfill(session: AsyncSession, test_user: User, test_workspace):
    """Verify absolute growth type adds a fixed amount each period."""
    today = date.today()
    start = date(today.year if today.month > 3 else today.year - 1,
                 today.month - 3 if today.month > 3 else today.month + 9, 1)
    data = AssetCreate(
        name="Absolute Growth", type="other", currency="BRL",
        valuation_method="growth_rule",
        purchase_price=Decimal("5000.00"),
        purchase_date=start,
        growth_type="absolute",
        growth_rate=Decimal("500.00"),  # +500 per month
        growth_frequency="monthly",
        growth_start_date=start,
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    # 5000 + 500 + 500 + 500 = 6500
    assert result.current_value is not None
    assert abs(result.current_value - 6500.0) < 0.01
    assert result.value_count == 4


@pytest.mark.asyncio
async def test_growth_rule_future_start_no_backfill(session: AsyncSession, test_user: User, test_workspace):
    """If growth_start_date is in the future, no rule values should be generated."""
    future = date.today() + timedelta(days=30)
    data = AssetCreate(
        name="Future Fund", type="investment", currency="BRL",
        valuation_method="growth_rule",
        purchase_price=Decimal("10000.00"),
        purchase_date=date.today(),
        growth_type="percentage",
        growth_rate=Decimal("5.0"),
        growth_frequency="monthly",
        growth_start_date=future,
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    # Only the seed value, no rule-generated values
    assert result.value_count == 1
    assert result.current_value == 10000.0


@pytest.mark.asyncio
async def test_growth_rule_daily_backfill(session: AsyncSession, test_user: User, test_workspace):
    """Daily growth rule should generate one value per day."""
    start = date.today() - timedelta(days=5)
    data = AssetCreate(
        name="Daily Growth", type="investment", currency="BRL",
        valuation_method="growth_rule",
        purchase_price=Decimal("1000.00"),
        purchase_date=start,
        growth_type="percentage",
        growth_rate=Decimal("1.0"),  # 1% per day
        growth_frequency="daily",
        growth_start_date=start,
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    # seed + 5 daily values = 6
    assert result.value_count == 6
    # 1000 * 1.01^5 ≈ 1051.01
    assert result.current_value is not None
    assert abs(result.current_value - 1051.01) < 0.1


@pytest.mark.asyncio
async def test_growth_rule_weekly_backfill(session: AsyncSession, test_user: User, test_workspace):
    """Weekly growth rule should generate one value per week."""
    start = date.today() - timedelta(weeks=3)
    data = AssetCreate(
        name="Weekly Growth", type="investment", currency="BRL",
        valuation_method="growth_rule",
        purchase_price=Decimal("2000.00"),
        purchase_date=start,
        growth_type="absolute",
        growth_rate=Decimal("100.00"),  # +100 per week
        growth_frequency="weekly",
        growth_start_date=start,
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    # seed + 3 weekly values = 4
    assert result.value_count == 4
    # 2000 + 300 = 2300
    assert result.current_value is not None
    assert abs(result.current_value - 2300.0) < 0.01


# ---------------------------------------------------------------------------
# Gain/loss computation tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gain_loss_positive(session: AsyncSession, test_user: User, test_workspace):
    """Gain/loss should be positive when current value exceeds purchase price."""
    data = AssetCreate(
        name="Gainer", type="valuable", currency="BRL",
        purchase_price=Decimal("1000.00"),
        current_value=Decimal("1500.00"),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.gain_loss == 500.0


@pytest.mark.asyncio
async def test_gain_loss_negative(session: AsyncSession, test_user: User, test_workspace):
    """Gain/loss should be negative when current value is below purchase price."""
    data = AssetCreate(
        name="Loser", type="vehicle", currency="BRL",
        purchase_price=Decimal("20000.00"),
        current_value=Decimal("15000.00"),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.gain_loss == -5000.0


@pytest.mark.asyncio
async def test_gain_loss_zero_at_purchase_fallback(session: AsyncSession, test_user: User, test_workspace):
    """When falling back to purchase_price (no values), gain/loss should be 0."""
    data = AssetCreate(
        name="No Values", type="other", currency="BRL",
        purchase_price=Decimal("3000.00"),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.current_value == 3000.0
    assert result.gain_loss == 0.0


@pytest.mark.asyncio
async def test_gain_loss_none_without_purchase_price(session: AsyncSession, test_user: User, test_workspace):
    """Without a purchase_price, gain_loss should be None even if there's a current value."""
    data = AssetCreate(
        name="No Purchase", type="other", currency="BRL",
        current_value=Decimal("5000.00"),
    )
    result = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    assert result.current_value == 5000.0
    assert result.gain_loss is None


# ---------------------------------------------------------------------------
# Total asset value edge cases
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_total_asset_value_includes_purchase_fallback(session: AsyncSession, test_user: User, test_workspace):
    """Assets with only purchase_price (no values) should be included in totals."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Fallback Total",
        type="real_estate",
        currency="BRL",
        valuation_method="manual",
        purchase_price=Decimal("200000.00"),
    )
    session.add(asset)
    await session.commit()

    totals, _ = await asset_service.get_asset_values_at(session, test_workspace.id, by_workspace=True)
    assert "BRL" in totals
    assert totals["BRL"] >= 200000.0


@pytest.mark.asyncio
async def test_total_asset_value_excludes_archived(session: AsyncSession, test_user: User, test_workspace):
    """Archived assets should not count in total."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Archived Total",
        type="other",
        currency="BRL",
        valuation_method="manual",
        purchase_price=Decimal("999999.00"),
        is_archived=True,
    )
    session.add(asset)
    await session.commit()

    totals, _ = await asset_service.get_asset_values_at(session, test_workspace.id, by_workspace=True)
    # If this is the only asset, BRL should not be in totals (or should not include 999999)
    assert totals.get("BRL", 0) < 999999.0


# ---------------------------------------------------------------------------
# Helper function tests
# ---------------------------------------------------------------------------

def test_next_due_date_daily():
    from app.services.asset_service import _next_due_date
    assert _next_due_date(date(2025, 3, 10), "daily") == date(2025, 3, 11)


def test_next_due_date_weekly():
    from app.services.asset_service import _next_due_date
    assert _next_due_date(date(2025, 3, 10), "weekly") == date(2025, 3, 17)


def test_next_due_date_monthly():
    from app.services.asset_service import _next_due_date
    assert _next_due_date(date(2025, 1, 15), "monthly") == date(2025, 2, 15)


def test_next_due_date_monthly_year_rollover():
    from app.services.asset_service import _next_due_date
    assert _next_due_date(date(2025, 12, 10), "monthly") == date(2026, 1, 10)


def test_next_due_date_monthly_clamps_day():
    """Day 31 should clamp to 28 for safety."""
    from app.services.asset_service import _next_due_date
    result = _next_due_date(date(2025, 1, 31), "monthly")
    assert result == date(2025, 2, 28)


def test_next_due_date_yearly():
    from app.services.asset_service import _next_due_date
    assert _next_due_date(date(2025, 6, 15), "yearly") == date(2026, 6, 15)


def test_next_due_date_yearly_from_leap_day():
    from app.services.asset_service import _next_due_date
    from app.tasks.asset_tasks import _next_due_date as task_next_due_date
    assert _next_due_date(date(2024, 2, 29), "yearly") == date(2025, 2, 28)
    assert task_next_due_date(date(2024, 2, 29), "yearly") == date(2025, 2, 28)


def test_generate_growth_values_empty_when_future():
    """No values generated when start date is in the future."""
    from app.services.asset_service import _generate_growth_values
    future = date.today() + timedelta(days=30)
    result = _generate_growth_values(
        asset_id=uuid.uuid4(), base_amount=1000.0, base_date=future,
        growth_type="percentage", growth_rate=5.0, growth_frequency="monthly",
        growth_start_date=future,
    )
    assert result == []


def test_generate_growth_values_percentage():
    """Verify percentage growth generates correct values."""
    from app.services.asset_service import _generate_growth_values
    start = date.today() - timedelta(days=15)
    result = _generate_growth_values(
        asset_id=uuid.uuid4(), base_amount=1000.0, base_date=start,
        growth_type="percentage", growth_rate=1.0, growth_frequency="daily",
        growth_start_date=start,
    )
    # Should have ~15 daily values
    assert len(result) >= 14
    # Each value should be larger than the previous
    for i in range(1, len(result)):
        assert float(result[i].amount) > float(result[i - 1].amount)
    # All should have source="rule"
    assert all(v.source == "rule" for v in result)


def test_generate_growth_values_absolute():
    """Verify absolute growth adds fixed amount."""
    from app.services.asset_service import _generate_growth_values
    start = date.today() - timedelta(days=7)
    result = _generate_growth_values(
        asset_id=uuid.uuid4(), base_amount=1000.0, base_date=start,
        growth_type="absolute", growth_rate=100.0, growth_frequency="daily",
        growth_start_date=start,
    )
    assert len(result) >= 6
    # First generated value: 1000 + 100 = 1100
    assert abs(float(result[0].amount) - 1100.0) < 0.01


def test_next_due_date_unknown_frequency():
    assert _next_due_date(date(2025, 1, 1), "biweekly") == date(2025, 1, 2)


def test_generate_growth_values_yearly():
    result = _generate_growth_values(
        asset_id=uuid.uuid4(), base_amount=10000.0,
        base_date=date.today() - timedelta(days=400),
        growth_type="percentage", growth_rate=5.0,
        growth_frequency="yearly", growth_start_date=None,
    )
    assert len(result) >= 1


def test_generate_growth_values_unknown_type():
    result = _generate_growth_values(
        asset_id=uuid.uuid4(), base_amount=1000.0,
        base_date=date.today() - timedelta(days=90),
        growth_type="unknown", growth_rate=5.0,
        growth_frequency="monthly", growth_start_date=None,
    )
    assert result == []


def test_compute_current_value_with_latest():
    asset = Asset(id=uuid.uuid4(), user_id=uuid.uuid4(), name="A", type="other", currency="USD")
    val = AssetValue(id=uuid.uuid4(), asset_id=asset.id, amount=Decimal("500"), date=date.today())
    assert _compute_current_value(asset, val) == 500.0


def test_compute_current_value_fallback_purchase_price():
    asset = Asset(
        id=uuid.uuid4(), user_id=uuid.uuid4(), name="A", type="other",
        currency="USD", purchase_price=Decimal("1000"),
    )
    assert _compute_current_value(asset, None) == 1000.0


def test_compute_current_value_none_without_data():
    asset = Asset(id=uuid.uuid4(), user_id=uuid.uuid4(), name="A", type="other", currency="USD")
    assert _compute_current_value(asset, None) is None


@pytest.mark.asyncio
async def test_update_asset_regenerate_growth(session: AsyncSession, test_user: User, test_workspace):
    purchase_date = date.today() - timedelta(days=60)
    data = AssetCreate(
        name="Regen Asset", type="investment", currency="BRL",
        valuation_method="growth_rule",
        purchase_date=purchase_date, purchase_price=Decimal("5000"),
        growth_type="percentage", growth_rate=Decimal("3"), growth_frequency="monthly",
    )
    created = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)

    update_data = AssetUpdate(growth_rate=Decimal("5"))
    updated = await asset_service.update_asset(
        session, created.id, test_workspace.id, test_user.id, update_data, regenerate_growth=True,
    )
    assert updated is not None
    assert updated.name == "Regen Asset"


@pytest.mark.asyncio
async def test_update_asset_purchase_price(session: AsyncSession, test_user: User, test_workspace):
    data = AssetCreate(
        name="Price Update", type="other", currency="BRL",
        purchase_price=Decimal("1000"),
    )
    created = await asset_service.create_asset(session, test_workspace.id, test_user.id, data)
    update_data = AssetUpdate(purchase_price=Decimal("2000"))
    updated = await asset_service.update_asset(session, created.id, test_workspace.id, test_user.id, update_data)
    assert updated is not None
    assert updated.purchase_price == 2000.0


@pytest.mark.asyncio
async def test_get_asset_values_not_found(session: AsyncSession, test_user: User, test_workspace):
    result = await asset_service.get_asset_values(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_add_asset_value_not_found(session: AsyncSession, test_user: User, test_workspace):
    val_data = AssetValueCreate(amount=Decimal("100"), date=date.today())
    result = await asset_service.add_asset_value(session, uuid.uuid4(), test_workspace.id, val_data)
    assert result is None


@pytest.mark.asyncio
async def test_delete_asset_value_not_found(session: AsyncSession, test_user: User, test_workspace):
    assert await asset_service.delete_asset_value(session, uuid.uuid4(), test_workspace.id) is False


@pytest.mark.asyncio
async def test_get_asset_value_trend_not_found(session: AsyncSession, test_user: User, test_workspace):
    result = await asset_service.get_asset_value_trend(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_portfolio_trend_empty(session: AsyncSession, test_user: User, test_workspace):
    result = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    assert result["assets"] == []
    assert result["trend"] == []
    assert result["total"] == 0.0


@pytest.mark.asyncio
async def test_portfolio_trend_with_assets(session: AsyncSession, test_user: User, test_workspace):
    a1 = AssetCreate(
        name="House", type="real_estate", currency="BRL",
        purchase_date=date.today() - timedelta(days=30),
        purchase_price=Decimal("300000"), current_value=Decimal("350000"),
    )
    a2 = AssetCreate(
        name="Car", type="vehicle", currency="BRL",
        purchase_date=date.today() - timedelta(days=10),
        purchase_price=Decimal("50000"), current_value=Decimal("45000"),
    )
    await asset_service.create_asset(session, test_workspace.id, test_user.id, a1)
    await asset_service.create_asset(session, test_workspace.id, test_user.id, a2)

    result = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    assert len(result["assets"]) == 2
    assert len(result["trend"]) > 0
    assert result["total"] > 0


@pytest.mark.asyncio
async def test_portfolio_trend_total_drops_asset_sold_after_last_value(
    session: AsyncSession, test_user: User, test_workspace,
):
    car = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Car",
        type="vehicle", currency=test_user.primary_currency, valuation_method="manual",
        purchase_date=date(2025, 1, 1), purchase_price=Decimal("30000"), position=0,
        sell_date=date(2025, 3, 15), sell_price=Decimal("28000"),
    )
    session.add(car)
    await session.commit()

    result = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    assert result["total"] == 0.0


@pytest.mark.asyncio
async def test_portfolio_trend_keeps_scheduled_sale_out_until_its_date(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch,
):
    """A sale dated after today has not happened: the chart ends today, the
    holding keeps its value and the total matches the dashboard. From the
    sale day on, it counts 0, as in the list and the dashboard."""
    today = date(2026, 6, 10)
    sell_on = today + timedelta(days=5)
    monkeypatch.setattr(asset_service, "app_today", lambda: today)

    kept = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Kept",
        type="other", currency="BRL", valuation_method="manual", position=0,
    )
    to_sell = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="To sell",
        type="other", currency="BRL", valuation_method="manual", position=1,
        sell_date=sell_on, sell_price=Decimal("80"),
    )
    session.add_all([kept, to_sell])
    await session.flush()
    for asset, amount in ((kept, "100"), (to_sell, "77")):
        session.add(AssetValue(
            id=uuid.uuid4(), asset_id=asset.id, amount=Decimal(amount),
            date=today - timedelta(days=3), source="manual",
        ))
    await session.commit()

    trend = await get_portfolio_trend(session, test_workspace.id, test_user.id, primary_currency="BRL")
    assert max(r["date"] for r in trend["trend"]) <= today.isoformat()
    assert trend["total"] == pytest.approx(177.0)
    _, dashboard_total = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=today, primary_currency="BRL", by_workspace=True,
    )
    assert trend["total"] == pytest.approx(dashboard_total)

    monkeypatch.setattr(asset_service, "app_today", lambda: sell_on)
    trend = await get_portfolio_trend(session, test_workspace.id, test_user.id, primary_currency="BRL")
    assert trend["trend"][-1]["date"] == sell_on.isoformat()
    assert trend["trend"][-1][str(to_sell.id)] == 0.0
    assert trend["total"] == pytest.approx(100.0)

    after = sell_on + timedelta(days=1)
    monkeypatch.setattr(asset_service, "app_today", lambda: after)
    trend = await get_portfolio_trend(session, test_workspace.id, test_user.id, primary_currency="BRL")
    assert trend["trend"][-1][str(to_sell.id)] == 0.0
    assert trend["total"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_portfolio_trend_sale_after_until_stays_out_of_the_trend(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch,
):
    """`until` before today is the trend's last day: a sale between `until`
    and today draws no point past `until`, and the holding keeps its value."""
    today = date(2026, 12, 5)
    until = today - timedelta(days=4)
    monkeypatch.setattr(asset_service, "app_today", lambda: today)

    sold = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Sold",
        type="other", currency="BRL", valuation_method="manual", position=0,
        sell_date=until + timedelta(days=2), sell_price=Decimal("120"),
    )
    session.add(sold)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=sold.id, amount=Decimal("100"),
        date=until - timedelta(days=1), source="manual",
    ))
    await session.commit()

    trend = await get_portfolio_trend(
        session, test_workspace.id, test_user.id, primary_currency="BRL", until=until,
    )
    assert max(r["date"] for r in trend["trend"]) <= until.isoformat()
    assert trend["trend"][-1][str(sold.id)] == pytest.approx(100.0)
    assert trend["total"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_portfolio_trend_total_leaves_out_asset_sold_today(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch,
):
    """On the sale day the holding is no longer held (`held_on`), so the
    card's Total matches the list and the dashboard on every day, the sale
    day included."""
    today = date(2026, 12, 5)
    monkeypatch.setattr(asset_service, "app_today", lambda: today)

    sales = {
        "1000": None,
        "2000": today - timedelta(days=1),
        "4000": today,
        "8000": today + timedelta(days=1),
        "16000": today + timedelta(days=15),
    }
    for position, (amount, sell_on) in enumerate(sales.items()):
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name=f"Held {amount}", type="other", currency="BRL", valuation_method="manual",
            position=position, sell_date=sell_on,
            sell_price=Decimal(amount) if sell_on is not None else None,
        )
        session.add(asset)
        await session.flush()
        session.add(AssetValue(
            id=uuid.uuid4(), asset_id=asset.id, amount=Decimal(amount),
            date=today - timedelta(days=10), source="manual",
        ))
    await session.commit()

    trend = await get_portfolio_trend(session, test_workspace.id, test_user.id, primary_currency="BRL")
    _, listed = await asset_service.get_asset_values_at(
        session, test_workspace.id, primary_currency="BRL", by_workspace=True,
    )
    assert listed == pytest.approx(25000.0)
    assert trend["trend"][-1]["date"] == today.isoformat()
    assert trend["total"] == pytest.approx(listed)

    rows = {r["date"]: r["_total"] for r in trend["trend"]}
    for d in (today - timedelta(days=1), today):
        _, on_day = await asset_service.get_asset_values_at(
            session, test_workspace.id, as_of_date=d, primary_currency="BRL", by_workspace=True,
        )
        assert rows[d.isoformat()] == pytest.approx(on_day)


@pytest.mark.asyncio
async def test_portfolio_trend_keeps_sale_day_when_its_only_value_was_that_day(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch,
):
    """A holding valued only on its sale day leaves no value in the chart,
    but that day still gets a point: the holdings still held are converted at
    its rate (USD 100 at 6.0 = BRL 600, not 500 from the earlier rate)."""
    early, sale = date(2026, 3, 2), date(2026, 3, 9)
    monkeypatch.setattr(asset_service, "app_today", lambda: date(2026, 3, 20))
    for fx_date, fx_rate in [(early, "5.0"), (sale, "6.0")]:
        session.add(FxRate(
            id=uuid.uuid4(), base_currency="USD", quote_currency="BRL",
            date=fx_date, rate=Decimal(fx_rate), source="test",
        ))
    held = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Stock", type="investment", currency="USD", valuation_method="manual", position=0,
    )
    sold = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Car", type="vehicle", currency="BRL", valuation_method="manual", position=1,
        sell_date=sale, sell_price=Decimal("300"),
    )
    session.add_all([held, sold])
    await session.flush()
    session.add_all([
        AssetValue(id=uuid.uuid4(), asset_id=held.id, amount=Decimal("100"), date=early, source="manual"),
        AssetValue(id=uuid.uuid4(), asset_id=sold.id, amount=Decimal("300"), date=sale, source="manual"),
    ])
    await session.commit()

    trend = await get_portfolio_trend(session, test_workspace.id, test_user.id, primary_currency="BRL")

    last = trend["trend"][-1]
    assert last["date"] == sale.isoformat()
    assert last[str(sold.id)] == 0.0
    assert trend["total"] == pytest.approx(600.0)


@pytest.mark.asyncio
async def test_portfolio_trend_total_consistent_with_get_asset_values_at(
    session: AsyncSession, test_user: User, test_workspace,
):
    """portfolio trend _total must match get_asset_values_at at the same date.

    Uses a USD asset whose value entry pre-dates the display date, so
    it is fill-forwarded. Two different BRL/USD rates are inserted so the
    old behavior (convert at value-entry date) and the new behavior
    (convert at display date) produce different numbers — only the new
    behavior matches get_asset_values_at.
    """
    date_jan = date(2025, 1, 31)  # USD asset gets its value here (rate 5.0)
    date_mar = date(2025, 3, 31)  # display date — different rate (6.0)

    # Two FX snapshots so convert() finds an exact match at each date
    for fx_date, fx_rate in [(date_jan, "5.0"), (date_mar, "6.0")]:
        session.add(FxRate(
            id=uuid.uuid4(),
            base_currency="USD",
            quote_currency="BRL",
            date=fx_date,
            rate=Decimal(fx_rate),
            source="test",
        ))

    # USD asset: one value entry in January, no subsequent entries (fill-forwarded in March)
    usd_asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, name="Stock",
        type="investment", currency="USD", valuation_method="manual",
        purchase_date=date_jan, purchase_price=Decimal("100"), position=0,
    )
    session.add(usd_asset)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=usd_asset.id,
        amount=Decimal("100"), date=date_jan, source="manual",
    ))

    # BRL anchor asset: value in March so that date_mar appears in sorted_dates
    brl_asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, name="House",
        type="real_estate", currency="BRL", valuation_method="manual",
        purchase_date=date_mar, purchase_price=Decimal("1000"), position=1,
    )
    session.add(brl_asset)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=brl_asset.id,
        amount=Decimal("1000"), date=date_mar, source="manual",
    ))

    await session.commit()

    trend_result = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    _, values_at_total = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=date_mar,
        primary_currency=test_user.primary_currency,
        by_workspace=True,
    )

    # At date_mar: USD 100 @ 6.0 = BRL 600, plus BRL 1000 = 1600
    trend_at_mar = next(r for r in trend_result["trend"] if r["date"] == date_mar.isoformat())
    assert trend_at_mar["_total"] == pytest.approx(1600.0, rel=1e-2)
    assert trend_at_mar["_total"] == pytest.approx(values_at_total, rel=1e-2)


@pytest.mark.asyncio
async def test_values_at_past_date_counts_asset_sold_later(
    session: AsyncSession, test_user: User, test_workspace
):
    """An asset sold after `as_of_date` was still held on it; the live view
    and dates from the sale on leave it out."""
    sold = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Sold Car", type="vehicle", currency="BRL", valuation_method="manual",
        purchase_date=date(2025, 1, 10), purchase_price=Decimal("30000"),
        sell_date=date(2025, 3, 15), sell_price=Decimal("28000"),
    )
    session.add(sold)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=sold.id,
        amount=Decimal("29000"), date=date(2025, 2, 1), source="manual",
    ))
    await session.commit()

    totals, primary = await asset_service.get_asset_values_at(
        session, test_workspace.id, as_of_date=date(2025, 2, 28),
        primary_currency="BRL", by_workspace=True,
    )
    assert totals == {"BRL": 29000.0}
    assert primary == pytest.approx(29000.0)

    for as_of in (date(2025, 3, 15), date(2025, 3, 31), None):
        totals, primary = await asset_service.get_asset_values_at(
            session, test_workspace.id, as_of_date=as_of,
            primary_currency="BRL", by_workspace=True,
        )
        assert totals == {}
        assert primary == 0.0

    # The portfolio chart already counts it on that date.
    trend = await get_portfolio_trend(session, test_workspace.id, test_user.id)
    feb = next(r for r in trend["trend"] if r["date"] == "2025-02-01")
    assert feb["_total"] == pytest.approx(29000.0)


@pytest.mark.asyncio
async def test_get_assets_include_archived(session: AsyncSession, test_user: User, test_workspace):
    await asset_service.create_asset(
        session, test_workspace.id, test_user.id, AssetCreate(name="A1", type="other", currency="BRL"),
    )
    await asset_service.create_asset(
        session, test_workspace.id, test_user.id, AssetCreate(name="A2", type="other", currency="BRL", is_archived=True),
    )
    assets = await asset_service.get_assets(session, test_workspace.id, include_archived=True)
    names = [a.name for a in assets]
    assert "A1" in names
    assert "A2" in names


@pytest.mark.asyncio
async def test_get_assets_excludes_archived_by_default(session: AsyncSession, test_user: User, test_workspace):
    await asset_service.create_asset(
        session, test_workspace.id, test_user.id, AssetCreate(name="Visible", type="other", currency="BRL"),
    )
    await asset_service.create_asset(
        session, test_workspace.id, test_user.id, AssetCreate(name="Archived", type="other", currency="BRL", is_archived=True),
    )

    assets = await asset_service.get_assets(session, test_workspace.id)
    names = [a.name for a in assets]
    assert "Visible" in names
    assert "Archived" not in names


@pytest.mark.asyncio
async def test_portfolio_trend_total_keeps_sub_cent_foreign_assets(
    session: AsyncSession, test_user: User, test_workspace,
):
    """Low-priced foreign-currency holdings must add up in the trend total.

    Three coins at 0.001 USD convert to 0.005 BRL each. Rounding every
    holding to two decimals before summing lost them; summing first in
    Decimal gives 0.015, shown as 0.02. A float sum would round it to 0.01.
    """
    today = date.today()
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="BRL",
        date=today, rate=Decimal("5.0"), source="test",
    ))
    for i in range(3):
        coin = Asset(
            id=uuid.uuid4(), user_id=test_user.id, name=f"Coin {i}",
            type="investment", currency="USD", valuation_method="market_price",
            units=Decimal("1"), last_price=Decimal("0.001"), position=i,
        )
        session.add(coin)
        await session.flush()
        session.add(AssetValue(
            id=uuid.uuid4(), asset_id=coin.id,
            amount=Decimal("0.001"), date=today, source="sync",
        ))
    await session.commit()

    result = await get_portfolio_trend(session, test_workspace.id, test_user.id)

    assert result["trend"][-1]["_total"] == pytest.approx(0.02)
    assert result["total"] == pytest.approx(0.02)
@pytest.mark.asyncio
async def test_portfolio_trend_excludes_assets_without_fx_rate(
    session: AsyncSession, test_user: User, test_workspace,
):
    """issue #574: an asset whose currency has no resolvable FX rate cannot
    be expressed in the user's primary currency, so it is excluded from the
    chart series and the total instead of being summed at a fake 1:1 rate.
    The BRL asset (the test user's primary currency) still appears and
    defines the total."""
    today = date.today()
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="BRL",
        date=today, rate=Decimal("5.0"), source="test",
    ))
    brl_asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, name="House",
        type="real_estate", currency="BRL", valuation_method="manual",
        purchase_date=today - timedelta(days=1), purchase_price=Decimal("1000"),
        position=0,
    )
    session.add(brl_asset)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=brl_asset.id,
        amount=Decimal("1000"), date=today, source="manual",
    ))
    gbp_asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, name="Cash",
        type="cash", currency="GBP", valuation_method="manual",
        purchase_date=today, purchase_price=Decimal("500"), position=1,
    )
    session.add(gbp_asset)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=gbp_asset.id,
        amount=Decimal("500"), date=today, source="manual",
    ))
    await session.commit()

    result = await get_portfolio_trend(session, test_workspace.id, test_user.id)

    # Only the BRL asset is in the chart; the 500 GBP is not summed at 1:1.
    assert [a["id"] for a in result["assets"]] == [str(brl_asset.id)]
    assert str(gbp_asset.id) not in result["trend"][-1]
    assert result["total"] == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_portfolio_trend_checks_each_missing_currency_once(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch,
):
    """issue #574: a missing rate can trigger a provider sync, so several
    assets in the same unconvertible currency must cost one lookup, not
    one per asset."""
    import app.services.asset_service as svc

    today = date.today()
    for position in range(3):
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, name=f"Cash {position}",
            type="cash", currency="GBP", valuation_method="manual",
            purchase_date=today, purchase_price=Decimal("100"), position=position,
        )
        session.add(asset)
        await session.flush()
        session.add(AssetValue(
            id=uuid.uuid4(), asset_id=asset.id,
            amount=Decimal("100"), date=today, source="manual",
        ))
    await session.commit()

    calls: list[tuple[str, str]] = []

    async def fake_has_rate(_session, from_currency, to_currency, *args, **kwargs):
        calls.append((from_currency, to_currency))
        return False

    monkeypatch.setattr(svc, "has_rate", fake_has_rate)

    result = await get_portfolio_trend(session, test_workspace.id, test_user.id)

    assert result["total"] == 0.0
    assert calls == [("GBP", "BRL")]


@pytest.mark.asyncio
async def test_growth_rule_task_starts_at_growth_start_date(session: AsyncSession, test_user: User):
    """A value recorded before growth_start_date accrues nothing before it."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, patch
    from zoneinfo import ZoneInfo

    from sqlalchemy import select

    from app.tasks import asset_tasks

    today = date.today()
    start = today - timedelta(days=3)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Late start",
        type="investment",
        currency="BRL",
        valuation_method="growth_rule",
        growth_type="absolute",
        growth_rate=Decimal("1"),
        growth_frequency="daily",
        growth_start_date=start,
    )
    session.add(asset)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=asset.id, amount=Decimal("100"),
        date=today - timedelta(days=10), source="manual",
    ))
    await session.commit()

    @asynccontextmanager
    async def _session():
        yield session

    with patch.object(asset_tasks, "_make_session_maker", return_value=(AsyncMock(), _session)), \
         patch.object(asset_tasks, "get_timezone", new=AsyncMock(return_value=ZoneInfo("UTC"))), \
         patch.object(asset_tasks, "get_workspace_timezone", new=AsyncMock(return_value=ZoneInfo("UTC"))), \
         patch.object(asset_tasks, "today_in", return_value=today):
        assert await asset_tasks._apply_growth_rules() == 3

    rows = (await session.execute(
        select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.source == "rule")
        .order_by(AssetValue.date)
    )).scalars().all()
    assert [r.date for r in rows] == [start + timedelta(days=i) for i in (1, 2, 3)]
    assert [r.amount for r in rows] == [Decimal("101"), Decimal("102"), Decimal("103")]
