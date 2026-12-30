"""A provider's withdrawal closes a holding only with proof of the sale.

Pluggy reports a zeroed TOTAL_WITHDRAWAL both for a redemption and for a bank
whose investments it could not read. These payloads go through the real
Pluggy mapping and then the sync. The proof is a trade that empties the
position, a maturity date the bank was fully read after, or the person
confirming.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.providers import register_provider
from app.providers.base import (
    AccountData,
    BankProvider,
    ConnectionData,
    HoldingData,
    HoldingTradeData,
    TransactionData,
)
from app.providers.pluggy import PluggyProvider, _build_holding_data
from app.schemas.asset import AssetTransactionUpdate, AssetUpdate, MarketSymbolQuote
from app.services.asset_service import (
    get_asset,
    link_market_ticker,
    refresh_all_market_prices,
    refresh_market_price_asset,
    update_asset,
)
from app.services.asset_transaction_service import update_transaction
from app.services.connection_service import _sync_holdings, sync_connection
from app.services.report_service import get_net_worth_report

SOURCE = "withdrawals"


class _Provider(BankProvider):
    holdings: list[HoldingData] = []
    trades: dict[str, list[HoldingTradeData]] = {}
    trades_error: Exception | None = None
    asked: list[list[str]] = []
    full_read: date | None = None

    @property
    def name(self) -> str:
        return SOURCE

    async def get_oauth_url(self, redirect_uri: str, state: str, flow_params=None) -> str:
        raise NotImplementedError

    async def handle_oauth_callback(self, code: str) -> ConnectionData:
        raise NotImplementedError

    async def get_accounts(self, credentials: dict) -> list[AccountData]:
        return []

    async def get_transactions(
        self, credentials: dict, account_external_id: str, since=None, payee_source: str = "auto"
    ) -> list[TransactionData]:
        return []

    async def refresh_credentials(self, credentials: dict) -> dict:
        return credentials

    async def get_holdings(self, credentials: dict) -> list[HoldingData]:
        return list(_Provider.holdings)

    async def last_full_read(self, credentials: dict) -> date | None:
        return _Provider.full_read

    async def get_holding_trades(
        self, credentials: dict, holdings: list[HoldingData]
    ) -> dict[str, list[HoldingTradeData]]:
        _Provider.asked.append([h.external_id for h in holdings])
        if _Provider.trades_error is not None:
            raise _Provider.trades_error
        return {
            h.external_id: _Provider.trades[h.external_id]
            for h in holdings
            if h.external_id in _Provider.trades
        }


@pytest.fixture(autouse=True)
def _provider():
    register_provider(SOURCE, _Provider)
    _Provider.holdings = []
    _Provider.trades = {}
    _Provider.trades_error = None
    _Provider.asked = []
    _Provider.full_read = None
    yield


@pytest_asyncio.fixture
async def connection(session: AsyncSession, test_user: User) -> BankConnection:
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        provider=SOURCE,
        external_id="item-1",
        institution_name="Test Bank",
        credentials={"item_id": "item-1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn


def _active(external_id: str = "h-1", balance: float = 500, quantity: float | None = 10, **extra):
    return _build_holding_data(
        {
            "id": external_id,
            "name": "Fixed income",
            "type": "FIXED_INCOME",
            "currencyCode": "BRL",
            "status": "ACTIVE",
            "balance": balance,
            "quantity": quantity,
            **extra,
        }
    )


def _withdrawn(external_id: str = "h-1", **extra):
    return _active(external_id, balance=0, quantity=0, status="TOTAL_WITHDRAWAL", **extra)


def _trade(
    kind: str, days_ago: int, quantity: str, price: str = "50", external_id: str | None = None
) -> HoldingTradeData:
    return HoldingTradeData(
        external_id=external_id or f"{kind}-{days_ago}",
        kind="buy" if kind == "buy" else "sell",
        date=app_today() - timedelta(days=days_ago),
        quantity=Decimal(quantity),
        price=Decimal(price),
    )


async def _sync(session: AsyncSession, connection: BankConnection, *holdings: HoldingData) -> None:
    _Provider.holdings = list(holdings)
    await _sync_holdings(session, connection.user_id, connection, connection.credentials or {})
    await session.commit()


async def _asset(session: AsyncSession, external_id: str = "h-1") -> Asset:
    return (
        await session.execute(
            select(Asset)
            .where(Asset.source == SOURCE, Asset.external_id == external_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _values(session: AsyncSession, asset: Asset) -> list[AssetValue]:
    return list(
        await session.scalars(
            select(AssetValue).where(AssetValue.asset_id == asset.id).order_by(AssetValue.date)
        )
    )


async def _age_values(session: AsyncSession, asset: Asset, days: int) -> None:
    """Move the snapshots back, as if the holding was last read then."""
    for value in await _values(session, asset):
        value.date = value.date - timedelta(days=days)
    await session.commit()


async def _is_unconfirmed(session: AsyncSession, asset: Asset) -> bool:
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    return read.unconfirmed_withdrawal


async def _net_worth(session: AsyncSession, asset: Asset) -> float:
    report = await get_net_worth_report(session, asset.workspace_id, asset.user_id, months=1)
    return report.summary.primary_value


@pytest.mark.asyncio
async def test_all_withdrawn_at_once_stay_in_net_worth(session, connection):
    await _sync(session, connection, _active("a", 500), _active("b", 300))
    before = await _net_worth(session, await _asset(session, "a"))

    for _ in range(3):  # repeating the report proves nothing either
        await _sync(session, connection, _withdrawn("a"), _withdrawn("b"))

    for external_id, value in (("a", 500), ("b", 300)):
        asset = await _asset(session, external_id)
        assert asset.sell_date is None
        assert asset.is_archived is False
        assert asset.units == Decimal("10")
        assert [v.amount for v in await _values(session, asset)] == [Decimal(value)]
        assert await _is_unconfirmed(session, asset)
    assert before == 800
    assert await _net_worth(session, await _asset(session, "a")) == before


@pytest.mark.asyncio
async def test_one_withdrawn_among_healthy_ones_is_held_too(session, connection):
    await _sync(session, connection, _active("a", 500, date="2026-01-05"), _active("b", 300))
    await _sync(session, connection, _withdrawn("a", date="2026-02-05"), _active("b", 310))

    held, healthy = await _asset(session, "a"), await _asset(session, "b")
    assert held.sell_date is None
    assert await _is_unconfirmed(session, held)
    assert not await _is_unconfirmed(session, healthy)
    # The figure on screen keeps the date it was read on.
    read = await get_asset(session, held.id, held.workspace_id)
    assert read is not None
    assert read.current_value == 500
    assert read.provider_value_date == date(2026, 1, 5)


@pytest.mark.asyncio
async def test_active_again_clears_the_mark_and_updates_the_value(session, connection):
    await _sync(session, connection, _active())
    await _sync(session, connection, _withdrawn())
    await _sync(session, connection, _active(balance=525))

    asset = await _asset(session)
    assert asset.sell_date is None
    assert not await _is_unconfirmed(session, asset)
    assert [v.amount for v in await _values(session, asset)] == [Decimal("525")]


@pytest.mark.asyncio
async def test_trades_that_empty_the_position_close_it_on_their_date(session, connection):
    await _sync(session, connection, _active())
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 3, "10")]}
    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date == app_today() - timedelta(days=3)
    assert not await _is_unconfirmed(session, asset)
    # Still the provider's closure: an ACTIVE read takes it back.
    await _sync(session, connection, _active(balance=510))
    assert (await _asset(session)).sell_date is None


@pytest.mark.asyncio
async def test_sale_of_the_whole_quantity_closes_without_its_buys(session, connection):
    """The history often starts after the purchase: one sale, no buy."""
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 5)
    _Provider.trades = {"h-1": [_trade("sell", 2, "10")]}
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date == app_today() - timedelta(days=2)


@pytest.mark.asyncio
async def test_sale_reported_late_is_measured_against_the_day_before_it(session, connection):
    """The bank kept showing the position for a while after the sale."""
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 5)
    await _sync(session, connection, _active())
    _Provider.trades = {"h-1": [_trade("sell", 2, "10")]}
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date == app_today() - timedelta(days=2)


@pytest.mark.asyncio
async def test_partial_sale_does_not_close(session, connection):
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 5)
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 2, "4")]}
    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)


@pytest.mark.asyncio
async def test_partial_sale_already_in_the_quantity_does_not_close(session, connection):
    """Half was sold and read as 5 left: that sale says nothing of the rest."""
    await _sync(session, connection, _active(balance=500, quantity=10))
    await _age_values(session, await _asset(session), 5)
    await _sync(session, connection, _active(balance=250, quantity=5))
    _Provider.trades = {"h-1": [_trade("sell", 2, "5")]}
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date is None


@pytest.mark.asyncio
@pytest.mark.parametrize("read_days_ago", [5, 0])
async def test_a_history_that_adds_up_to_less_than_the_position_does_not_close(
    session, connection, read_days_ago
):
    """Buy 5, sell 5 replays to zero, but the bank last reported 10 units."""
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), read_days_ago)
    _Provider.trades = {"h-1": [_trade("buy", 60, "5"), _trade("sell", 30, "5")]}
    if not read_days_ago:
        _Provider.trades = {"h-1": [_trade("buy", 60, "5"), _trade("sell", 3, "5")]}
    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)
    assert await _net_worth(session, asset) == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trades", "read_before_the_sale"),
    [
        ([("buy", 60, "10"), ("sell", 30, "10")], True),
        ([("buy", 60, "10"), ("sell", 30, "10")], False),
        ([("sell", 30, "10")], True),
    ],
    ids=["round-trip", "round-trip-first-read-after-it", "sale-only"],
)
async def test_an_exit_the_bank_kept_reporting_units_after_does_not_close(
    session, connection, trades, read_before_the_sale
):
    """Units reported yesterday are not the ones sold a month ago."""
    await _sync(session, connection, _active())
    if read_before_the_sale:
        await _age_values(session, await _asset(session), 90)
        await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 1)
    _Provider.trades = {"h-1": [_trade(*trade) for trade in trades]}
    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)
    assert await _net_worth(session, asset) == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(("sold_days_ago", "closes"), [(7, True), (8, False)])
async def test_the_bank_may_report_the_units_for_a_week_after_the_sale(
    session, connection, sold_days_ago, closes
):
    await _sync(session, connection, _active())
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", sold_days_ago, "10")]}
    await _sync(session, connection, _withdrawn())

    assert ((await _asset(session)).sell_date is not None) is closes


@pytest.mark.asyncio
async def test_a_position_sold_in_parts_closes_on_the_last_one(session, connection):
    await _sync(session, connection, _active())
    _Provider.trades = {
        "h-1": [_trade("buy", 90, "10"), _trade("sell", 4, "6"), _trade("sell", 2, "4")]
    }
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date == app_today() - timedelta(days=2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("price", "closes"), [("505", True), ("200", False)])
async def test_an_unknown_quantity_closes_when_a_full_history_paid_the_balance(
    session, connection, price, closes
):
    await _sync(session, connection, _active(quantity=None))
    _Provider.trades = {"h-1": [_trade("buy", 90, "1"), _trade("sell", 2, "1", price)]}
    await _sync(session, connection, _withdrawn())

    assert ((await _asset(session)).sell_date is not None) is closes


@pytest.mark.asyncio
@pytest.mark.parametrize(("sold", "closes"), [("10", False), ("20", True)])
async def test_a_purchase_after_the_last_reading_counts_as_held(
    session, connection, sold, closes
):
    await _sync(session, connection, _active())
    asset = await _asset(session)
    await _age_values(session, asset, 4)
    _Provider.trades = {
        "h-1": [_trade("buy", 90, "10"), _trade("buy", 3, "10"), _trade("sell", 1, sold)]
    }

    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date == (app_today() - timedelta(days=1) if closes else None)
    assert await _is_unconfirmed(session, asset) is not closes


@pytest.mark.asyncio
@pytest.mark.parametrize("read_again", [False, True])
async def test_a_quote_after_a_purchase_does_not_hide_it(session, connection, read_again):
    """A quote is stored with the units already known, not with new ones."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    await _age_values(session, asset, 9)
    session.add(
        AssetValue(
            asset_id=asset.id,
            workspace_id=asset.workspace_id,
            amount=Decimal("520"),
            price=Decimal("52"),
            date=app_today() - timedelta(days=5),
            source="sync",
        )
    )
    await session.commit()
    if read_again:
        await _sync(session, connection, _active())
    # 10 read, 10 bought, the quote, 10 sold: 10 are left.
    _Provider.trades = {"h-1": [_trade("buy", 7, "10"), _trade("sell", 3, "10")]}

    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)

    _Provider.trades = {"h-1": [_trade("buy", 7, "10"), _trade("sell", 3, "20")]}
    await _sync(session, connection, _withdrawn())
    assert (await _asset(session)).sell_date == app_today() - timedelta(days=3)


async def _with_typed_value(session: AsyncSession, *later: AssetValue) -> None:
    """10 units read 9 days ago, a value typed 6 days ago, then `later`."""
    asset = await _asset(session)
    await _age_values(session, asset, 9)
    typed = AssetValue(
        amount=Decimal("1000"), date=app_today() - timedelta(days=6), source="manual"
    )
    for value in (typed, *later):
        value.asset_id = asset.id
        value.workspace_id = asset.workspace_id
        session.add(value)
    await session.commit()


async def _assert_only_a_full_sale_closes(session: AsyncSession, connection) -> None:
    """10 read and 10 bought: selling 10 leaves 10, selling 20 leaves none."""
    before = await _net_worth(session, await _asset(session))
    _Provider.trades = {"h-1": [_trade("buy", 7, "10"), _trade("sell", 3, "10")]}
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)
    assert await _net_worth(session, asset) == before > 0

    _Provider.trades = {"h-1": [_trade("buy", 7, "10"), _trade("sell", 3, "20")]}
    await _sync(session, connection, _withdrawn())
    assert (await _asset(session)).sell_date == app_today() - timedelta(days=3)


@pytest.mark.asyncio
async def test_a_typed_value_after_a_purchase_does_not_hide_it(session, connection):
    """A value the person types has no unit value: it says nothing of the units."""
    await _sync(session, connection, _active())
    await _with_typed_value(session)

    await _assert_only_a_full_sale_closes(session, connection)


@pytest.mark.asyncio
async def test_a_typed_value_followed_by_a_quote_does_not_hide_a_purchase(session, connection):
    await _sync(session, connection, _active())
    quote = AssetValue(
        amount=Decimal("520"),
        price=Decimal("52"),
        date=app_today() - timedelta(days=5),
        source="sync",
    )
    await _with_typed_value(session, quote)

    await _assert_only_a_full_sale_closes(session, connection)


@pytest.mark.asyncio
@pytest.mark.parametrize(("sold", "closes"), [("99990000", False), ("99995000", True)])
async def test_a_small_sale_the_units_already_show_is_not_taken_off_again(
    session, connection, sold, closes
):
    """At a cent a unit, rounding hides that 5,000 units left between readings."""
    await _sync(session, connection, _active(balance=1_000_000, quantity=100_000_000))
    await _age_values(session, await _asset(session), 4)
    await _sync(session, connection, _active(balance=999_950, quantity=99_995_000))
    await _age_values(session, await _asset(session), 3)
    _Provider.trades = {
        "h-1": [_trade("sell", 5, "5000", "0.01"), _trade("sell", 1, sold, "0.01")]
    }

    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date == (
        app_today() - timedelta(days=1) if closes else None
    )


@pytest.mark.asyncio
async def test_a_buy_and_sale_after_the_last_reading_leave_the_units_it_had(session, connection):
    """The trades alone add up to zero, but not against the quantity reported."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    await _age_values(session, asset, 4)
    _Provider.trades = {"h-1": [_trade("buy", 3, "10"), _trade("sell", 1, "10")]}

    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)


@pytest.mark.asyncio
@pytest.mark.parametrize(("paid", "closes"), [("500", False), ("600", True)])
async def test_money_added_to_a_balance_after_the_last_reading_counts(
    session, connection, paid, closes
):
    await _sync(session, connection, _active(quantity=1))
    asset = await _asset(session)
    await _age_values(session, asset, 4)
    _Provider.trades = {"h-1": [_trade("buy", 3, "1", "100"), _trade("sell", 1, "1", paid)]}

    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert (asset.sell_date is not None) is closes


@pytest.mark.asyncio
async def test_a_trade_repeated_under_another_id_counts_once(session, connection):
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 5)
    _Provider.trades = {
        "h-1": [_trade("sell", 2, "5"), _trade("sell", 2, "5", external_id="again")]
    }
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date is None


@pytest.mark.asyncio
async def test_sale_and_buy_back_does_not_close(session, connection):
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 5)
    _Provider.trades = {"h-1": [_trade("sell", 3, "10"), _trade("buy", 2, "10")]}
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("price", "closes"), [("505", True), ("200", False)])
async def test_a_balance_held_as_one_unit_closes_when_the_money_covers_it(
    session, connection, price, closes
):
    """A quantity of 1 is the whole balance, so the units alone can't tell a
    partial redemption from a full one; the amount has to."""
    await _sync(session, connection, _active(balance=500, quantity=1))
    await _age_values(session, await _asset(session), 5)
    _Provider.trades = {"h-1": [_trade("sell", 2, "1", price)]}
    await _sync(session, connection, _withdrawn())

    assert ((await _asset(session)).sell_date is not None) is closes


@pytest.mark.asyncio
@pytest.mark.parametrize("price", ["45", "505"])
async def test_a_single_share_sold_at_any_price_closes(session, connection, price):
    """One share is one share: unlike a balance, its sale is the whole exit."""
    share = {"type": "EQUITY", "subtype": "STOCK"}
    await _sync(session, connection, _active(balance=500, quantity=1, **share))
    await _age_values(session, await _asset(session), 5)
    _Provider.trades = {"h-1": [_trade("sell", 2, "1", price)]}
    await _sync(session, connection, _withdrawn(**share))

    assert (await _asset(session)).sell_date == app_today() - timedelta(days=2)


@pytest.mark.asyncio
async def test_selling_down_to_a_single_share_does_not_close(session, connection):
    """Nine of ten were sold and read as 1 left: they don't cover the last one."""
    share = {"type": "EQUITY", "subtype": "STOCK"}
    await _sync(session, connection, _active(balance=500, quantity=10, **share))
    await _age_values(session, await _asset(session), 5)
    await _sync(session, connection, _active(balance=50, quantity=1, **share))
    _Provider.trades = {"h-1": [_trade("sell", 2, "9", "56")]}
    await _sync(session, connection, _withdrawn(**share))

    assert (await _asset(session)).sell_date is None


async def _store_trades(session, asset: Asset, *trades: HoldingTradeData) -> None:
    for trade in trades:
        session.add(
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                source=SOURCE,
                external_id=trade.external_id,
                kind=trade.kind,
                quantity=trade.quantity,
                price=trade.price,
                date=trade.date,
            )
        )
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("buys_reported", [True, False])
async def test_an_old_exit_does_not_close_a_position_bought_again(
    session, connection, buys_reported
):
    """The provider's answer stops before the purchase the ledger already has."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    await _age_values(session, asset, 100)
    await _sync(session, connection, _active())
    first = [_trade("buy", 90, "10"), _trade("sell", 60, "10")]
    await _store_trades(session, asset, *first, _trade("buy", 30, "10"))
    _Provider.trades = {"h-1": first if buys_reported else first[1:]}
    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("earlier_sale", "sell_price", "expected"),
    [
        # cost, proceeds, average buy, average sell, gain
        (False, "490", (400.0, 490.0, 40.0, 49.0, 90.0)),
        (False, None, (400.0, None, 40.0, None, None)),
        # 5 sold at 50 before the 10 confirmed now.
        (True, "490", (600.0, 740.0, 40.0, 49.333333, 140.0)),
        (True, None, (200.0, 250.0, 40.0, 50.0, 50.0)),
    ],
)
async def test_a_confirmed_sale_on_a_ledger_shows_its_result(
    session, connection, earlier_sale, sell_price, expected
):
    """The ledger has no record of this sale, so its result is what was entered."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    trades = [_trade("buy", 90, "15" if earlier_sale else "10", "40")]
    if earlier_sale:
        trades.append(_trade("sell", 60, "5", "50"))
    await _store_trades(session, asset, *trades)
    asset.average_price = Decimal("40")
    asset.purchase_price = Decimal("400")
    asset.realized_gain = Decimal("50") if earlier_sale else Decimal("0")
    await session.commit()
    await _sync(session, connection, _withdrawn())

    await update_asset(
        session,
        asset.id,
        asset.workspace_id,
        asset.user_id,
        AssetUpdate(sell_date=app_today(), sell_price=sell_price and Decimal(sell_price)),
    )
    read = await get_asset(session, asset.id, asset.workspace_id)

    assert read is not None
    assert (
        read.sold_cost,
        read.sale_proceeds,
        read.average_buy_price,
        read.average_sell_price,
        read.realized_gain,
    ) == expected


@pytest.mark.asyncio
async def test_failed_trade_request_proves_nothing(session, connection):
    await _sync(session, connection, _active(), _active("b"))
    _Provider.trades_error = RuntimeError("unavailable")
    await _sync(session, connection, _withdrawn(), _active("b", 510))

    assert (await _asset(session)).sell_date is None
    # The rest of the sync went on, and only the withdrawn one was asked about.
    other = await _asset(session, "b")
    assert [v.amount for v in await _values(session, other)] == [Decimal("510")]
    assert _Provider.asked == [["h-1"]]


@pytest.mark.asyncio
async def test_matured_closes_only_after_a_full_read_past_the_maturity(session, connection):
    """Until the bank is read again, the account the money went to is as
    stale as the holding, so closing it would lose the money."""
    matured = app_today() - timedelta(days=4)
    await _sync(session, connection, _active(dueDate=matured.isoformat()))

    # The withdrawn payload no longer carries the date.
    for read_on in (None, matured - timedelta(days=1), matured):
        _Provider.full_read = read_on
        await _sync(session, connection, _withdrawn())
        asset = await _asset(session)
        assert asset.sell_date is None
        assert await _is_unconfirmed(session, asset)
        assert await _net_worth(session, asset) == 500

    _Provider.full_read = matured + timedelta(days=1)
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    assert asset.sell_date == matured
    assert not await _is_unconfirmed(session, asset)


async def _date_ahead(session: AsyncSession, *, by_sync: bool = True) -> date:
    """Give the holding a sale date that has not come yet."""
    asset = await _asset(session)
    ahead = app_today() + timedelta(days=33)
    asset.sell_date = ahead
    metadata = {"status": "TOTAL_WITHDRAWAL"}
    if by_sync:
        metadata["_securo_provider_sell_date"] = ahead.isoformat()
    asset.external_metadata = metadata
    await session.commit()
    return ahead


@pytest.mark.asyncio
async def test_a_future_date_the_sync_set_is_dropped_without_proof(
    session, connection, monkeypatch
):
    await _sync(session, connection, _active())
    ahead = await _date_ahead(session)

    for _ in range(2):
        await _sync(session, connection, _withdrawn())
        asset = await _asset(session)
        assert asset.sell_date is None
        assert "_securo_provider_sell_date" not in (asset.external_metadata or {})
        assert await _is_unconfirmed(session, asset)

    # The day it used to leave net worth comes and goes.
    for module in ("connection_service", "report_service", "asset_service"):
        monkeypatch.setattr(
            f"app.services.{module}.app_today", lambda: ahead + timedelta(days=1)
        )
    await _sync(session, connection, _withdrawn())
    assert await _net_worth(session, await _asset(session)) == 500


@pytest.mark.asyncio
async def test_a_future_date_the_sync_set_gives_way_to_the_proof(session, connection):
    await _sync(session, connection, _active())
    await _date_ahead(session)
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 3, "10")]}
    await _sync(session, connection, _withdrawn())

    assert (await _asset(session)).sell_date == app_today() - timedelta(days=3)


@pytest.mark.asyncio
async def test_a_future_date_the_sync_set_goes_when_active_again(session, connection):
    await _sync(session, connection, _active())
    await _date_ahead(session)
    await _sync(session, connection, _active(balance=530))

    asset = await _asset(session)
    assert asset.sell_date is None
    assert not await _is_unconfirmed(session, asset)
    assert [v.amount for v in await _values(session, asset)] == [Decimal("530")]


@pytest.mark.asyncio
async def test_a_future_date_of_the_person_is_kept(session, connection):
    await _sync(session, connection, _active())
    ahead = await _date_ahead(session, by_sync=False)
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 3, "10")]}
    for holding in (_withdrawn(), _active(balance=530), _withdrawn()):
        await _sync(session, connection, holding)
        assert (await _asset(session)).sell_date == ahead


@pytest.mark.asyncio
async def test_withdrawn_before_maturity_is_held(session, connection):
    due = (app_today() + timedelta(days=1)).isoformat()
    await _sync(session, connection, _active(dueDate=due))
    await _sync(session, connection, _withdrawn(dueDate=due))

    assert (await _asset(session)).sell_date is None


@pytest.mark.asyncio
async def test_confirmed_sale_is_the_persons_and_later_syncs_keep_it(session, connection):
    await _sync(session, connection, _active())
    await _age_values(session, await _asset(session), 30)
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    sold_on = app_today() - timedelta(days=7)

    read = await update_asset(
        session,
        asset.id,
        asset.workspace_id,
        asset.user_id,
        AssetUpdate(sell_date=sold_on, sell_price=Decimal("490")),
    )

    assert read is not None
    assert (read.sell_date, read.sell_price, read.is_sold) == (sold_on, 490.0, True)
    assert read.unconfirmed_withdrawal is False
    assert await _net_worth(session, asset) == 0
    # A proof found later, or the holding coming back, does not move the date.
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 3, "10")]}
    for holding in (_withdrawn(), _withdrawn(), _active(balance=520), _withdrawn()):
        await _sync(session, connection, holding)
        asset = await _asset(session)
        assert (asset.sell_date, asset.sell_price) == (sold_on, Decimal("490"))


@pytest.mark.asyncio
async def test_confirming_works_on_a_holding_with_trades(session, connection):
    """A ledger derives its sale dates, but this ledger knows of no sale."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=asset.workspace_id,
            source=SOURCE,
            external_id="b1",
            kind="buy",
            quantity=Decimal("10"),
            price=Decimal("40"),
            date=app_today() - timedelta(days=90),
        )
    )
    asset.average_price = Decimal("40")
    await session.commit()
    await _sync(session, connection, _withdrawn())

    today = app_today()
    read = await update_asset(
        session, asset.id, asset.workspace_id, asset.user_id, AssetUpdate(sell_date=today)
    )
    assert read is not None and read.sell_date == today
    await _sync(session, connection, _withdrawn())
    assert (await _asset(session)).sell_date == today


async def _with_buy(session: AsyncSession, *, source: str = SOURCE) -> AssetTransaction:
    """Give the synced holding a ledger that still holds its 10 units."""
    asset = await _asset(session)
    trade = AssetTransaction(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        source=source,
        external_id="b1",
        kind="buy",
        quantity=Decimal("10"),
        price=Decimal("40"),
        date=app_today() - timedelta(days=90),
    )
    session.add(trade)
    asset.average_price = Decimal("40")
    asset.purchase_price = Decimal("400")
    await session.commit()
    return trade


async def _edit(session: AsyncSession, asset: Asset, **changes):
    read = await update_asset(
        session, asset.id, asset.workspace_id, asset.user_id, AssetUpdate(**changes)
    )
    assert read is not None
    return read


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", [True, False])
async def test_the_person_can_clear_their_date_once_the_bank_reports_it_again(
    session, connection, ledger
):
    await _sync(session, connection, _active())
    if ledger:
        await _with_buy(session)
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    read = await _edit(session, asset, sell_date=app_today(), sell_price=Decimal("490"))
    assert read.sale_can_be_undone
    await _sync(session, connection, _active(balance=520))
    assert await _net_worth(session, asset) == 0

    read = await _edit(session, asset, sell_date=None, sell_price=None)

    assert (read.sell_date, read.sell_price, read.sale_can_be_undone) == (None, None, False)
    await _sync(session, connection, _active(balance=520))
    assert await _net_worth(session, asset) == 520


@pytest.mark.asyncio
async def test_a_sale_the_ledger_or_the_sync_recorded_is_not_the_persons_to_undo(
    session, connection
):
    await _sync(session, connection, _active())
    trade = await _with_buy(session)
    asset = await _asset(session)
    sold_on = app_today() - timedelta(days=3)
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=asset.workspace_id,
            source=SOURCE,
            external_id="s1",
            kind="sell",
            quantity=trade.quantity,
            price=Decimal("50"),
            date=sold_on,
        )
    )
    # As the ledger's replay leaves a position it sold out.
    asset.units, asset.purchase_price, asset.sell_date = Decimal("0"), None, sold_on
    await session.commit()

    read = await _edit(session, asset, sell_date=None)

    assert (read.sell_date, read.sale_can_be_undone) == (sold_on, False)


@pytest.mark.asyncio
async def test_a_note_on_a_trade_keeps_the_confirmed_sale(session, connection):
    await _sync(session, connection, _active())
    trade = await _with_buy(session, source="manual")
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    await _edit(session, asset, sell_date=app_today(), sell_price=Decimal("490"))

    await update_transaction(
        session, trade.id, asset.workspace_id, AssetTransactionUpdate(notes="From the statement")
    )

    asset = await _asset(session)
    assert (asset.sell_date, asset.sell_price) == (app_today(), Decimal("490"))
    await session.refresh(trade)
    assert trade.notes == "From the statement"


@pytest.mark.asyncio
async def test_confirming_answers_with_what_the_holding_then_reads(session, connection):
    """Half was sold for 250 before; the rest is confirmed at 290."""
    await _sync(session, connection, _active(balance=250, quantity=5))
    trade = await _with_buy(session)
    asset = await _asset(session)
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=asset.workspace_id,
            source=SOURCE,
            external_id="s1",
            kind="sell",
            quantity=Decimal("5"),
            price=Decimal("50"),
            date=trade.date + timedelta(days=30),
        )
    )
    asset.purchase_price, asset.realized_gain = Decimal("200"), Decimal("50")
    await session.commit()
    await _sync(session, connection, _withdrawn())

    read = await _edit(session, asset, sell_date=app_today(), sell_price=Decimal("290"))

    assert read.realized_gain == 140
    assert read.sale_proceeds == 540
    assert read == await get_asset(session, asset.id, asset.workspace_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", ["before", "while-the-quote-is-fetched"])
async def test_a_quote_does_not_revalue_an_unconfirmed_withdrawal(session, connection, marked):
    """Its units may be gone, so only the bank or the person moves its value."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    asset.ticker, asset.valuation_method = "TEST11.SA", "market_price"
    asset.last_price = Decimal("50")
    await session.commit()

    async def withdraw(*_args):
        if not await _is_unconfirmed(session, asset):
            await _sync(session, connection, _withdrawn())

    if marked == "before":
        await withdraw()
    market = MagicMock()
    market.get_daily_closes = AsyncMock(return_value=None)

    async def quote(*args):
        await withdraw()
        return MarketSymbolQuote(symbol="TEST11.SA", name="Test", price=80.0, currency="BRL")

    async def closes(*args):
        await withdraw()
        return {}

    market.get_quote = AsyncMock(side_effect=quote)
    market.get_latest_closes = AsyncMock(side_effect=closes)

    if marked == "before":
        assert await refresh_market_price_asset(session, asset, market_provider=market) is False
        result = await refresh_all_market_prices(session, market_provider=market)
        assert result["refreshed"] == 0
        market.get_quote.assert_not_awaited()
    else:
        result = await refresh_all_market_prices(session, market_provider=market)
        assert result["refreshed"] == 0

    asset = await _asset(session)
    assert asset.last_price == Decimal("50")
    assert [v.amount for v in await _values(session, asset)] == [Decimal("500")]
    assert await _net_worth(session, asset) == 500


@pytest.mark.asyncio
async def test_the_refresh_action_says_why_the_value_stays(
    session, connection, client, auth_headers
):
    await _sync(session, connection, _active())
    asset = await _asset(session)
    asset.ticker, asset.valuation_method = "TEST11.SA", "market_price"
    await session.commit()
    await _sync(session, connection, _withdrawn())

    response = await client.post(f"/api/assets/{asset.id}/refresh-price", headers=auth_headers)

    assert response.status_code == 422
    assert "withdrawal" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_single_refresh_rechecks_the_withdrawal_after_the_quote(session, connection):
    await _sync(session, connection, _active())
    asset = await _asset(session)
    asset.ticker, asset.valuation_method = "TEST11.SA", "market_price"
    asset.last_price = Decimal("50")
    await session.commit()
    market = MagicMock()
    market.get_daily_closes = AsyncMock(return_value=None)

    async def quote(*args):
        await _sync(session, connection, _withdrawn())
        return MarketSymbolQuote(symbol="TEST11.SA", name="Test", price=80.0, currency="BRL")

    market.get_quote = AsyncMock(side_effect=quote)

    assert await refresh_market_price_asset(session, asset, market_provider=market) is False
    assert (await _asset(session)).last_price == Decimal("50")


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", ["before", "while-the-quote-is-fetched"])
@pytest.mark.parametrize("linked", [None, "OLD11.SA"])
async def test_linking_a_ticker_keeps_the_value_of_an_unconfirmed_withdrawal(
    session, connection, linked, marked
):
    """The link is kept, and prices the holding once the bank reports it again."""
    await _sync(session, connection, _active())
    asset = await _asset(session)
    if linked:
        asset.ticker, asset.valuation_method = linked, "market_price"
        asset.last_price = Decimal("50")
        await session.commit()
    if marked == "before":
        await _sync(session, connection, _withdrawn())

    async def quote(*args):
        if not await _is_unconfirmed(session, asset):
            await _sync(session, connection, _withdrawn())
        return MarketSymbolQuote(symbol="TEST11.SA", name="Test", price=80.0, currency="BRL")

    market = MagicMock()
    market.get_quote = AsyncMock(side_effect=quote)
    await link_market_ticker(session, asset, "TEST11.SA", market_provider=market)
    await session.commit()

    async def worth() -> tuple:
        asset = await _asset(session)
        read = await get_asset(session, asset.id, asset.workspace_id)
        assert read is not None
        values = [v.amount for v in await _values(session, asset)]
        return read.current_value, values, await _net_worth(session, asset)

    assert (await _asset(session)).ticker == "TEST11.SA"
    assert await worth() == (500, [Decimal("500")], 500)
    await _sync(session, connection, _withdrawn())
    assert await worth() == (500, [Decimal("500")], 500)

    await _sync(session, connection, _active())
    asset = await _asset(session)
    market.get_quote = AsyncMock(
        return_value=MarketSymbolQuote(symbol="TEST11.SA", name="Test", price=80.0, currency="BRL")
    )
    market.get_daily_closes = AsyncMock(return_value=None)
    assert await refresh_market_price_asset(session, asset, market_provider=market) is True
    assert await worth() == (800, [Decimal("800")], 800)


@pytest.mark.asyncio
async def test_cleared_sale_date_does_not_come_back(session, connection):
    """Clearing it answers the proof the sync found, until an ACTIVE read."""
    await _sync(session, connection, _active())
    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 3, "10")]}
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    assert asset.sell_date is not None

    await update_asset(
        session, asset.id, asset.workspace_id, asset.user_id, AssetUpdate(sell_date=None)
    )
    for _ in range(2):
        await _sync(session, connection, _withdrawn())
        asset = await _asset(session)
        assert asset.sell_date is None
        assert await _is_unconfirmed(session, asset)

    await _sync(session, connection, _active())
    await _sync(session, connection, _withdrawn())
    assert (await _asset(session)).sell_date == app_today() - timedelta(days=3)


@pytest.mark.asyncio
async def test_a_sale_undone_while_active_is_not_proved_again(session, connection):
    await _sync(session, connection, _active())
    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    await _edit(session, asset, sell_date=app_today() - timedelta(days=3))
    await _sync(session, connection, _active())
    await _edit(session, asset, sell_date=None)

    _Provider.trades = {"h-1": [_trade("buy", 90, "10"), _trade("sell", 3, "10")]}
    await _sync(session, connection, _withdrawn())

    asset = await _asset(session)
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)


@pytest.mark.asyncio
async def test_holding_sold_by_an_earlier_sync_does_not_reopen_by_itself(session, connection):
    await _sync(session, connection, _active())
    asset = await _asset(session)
    sold_on = app_today() - timedelta(days=20)
    asset.sell_date = sold_on
    asset.external_metadata = {
        "status": "TOTAL_WITHDRAWAL",
        "_securo_provider_sell_date": sold_on.isoformat(),
    }
    await session.commit()

    await _sync(session, connection, _withdrawn())
    asset = await _asset(session)
    assert asset.sell_date == sold_on
    assert not await _is_unconfirmed(session, asset)

    await _sync(session, connection, _active())
    assert (await _asset(session)).sell_date is None


@pytest.mark.asyncio
async def test_a_provider_that_states_the_closure_still_closes(session, connection):
    """`is_withdrawn` from a plugin is a statement, not a status to interpret."""
    await _sync(session, connection, _active())
    stated = HoldingData(
        external_id="h-1",
        name="Fixed income",
        currency="BRL",
        current_value=Decimal("0"),
        is_withdrawn=True,
    )
    await _sync(session, connection, stated)

    assert (await _asset(session)).sell_date == app_today()
    assert _Provider.asked == []


@pytest.mark.asyncio
async def test_the_providers_metadata_cannot_set_the_marks(session, connection):
    keys = {"_securo_unconfirmed_withdrawal": True, "_securo_sale_dismissed": True}
    await _sync(session, connection, _active("h-1", 500, 10, **keys))

    asset = await _asset(session)
    assert not keys.keys() & (asset.external_metadata or {}).keys()


def _pluggy_client(item: dict, investments: list[dict]) -> MagicMock:
    async def get(url, **_kw):
        response = MagicMock()
        if "/items/" in url:
            body: dict = item
        elif url.endswith("/investments"):
            body = {"results": investments}
        else:  # accounts, and the movements of an investment
            body = {"results": []}
        response.json = MagicMock(return_value=body)
        return response

    client = MagicMock()
    client.get = AsyncMock(side_effect=get)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


_HEALTHY = {"id": "item-1", "status": "UPDATED", "executionStatus": "SUCCESS"}


async def _full_sync(session, connection, workspace, item: dict, investments: list[dict]) -> None:
    """The whole sync, through the real Pluggy provider."""
    connection.provider = "pluggy"
    await session.commit()
    with (
        patch.object(PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake")),
        patch("app.services.connection_service.get_provider", return_value=PluggyProvider()),
        patch(
            "app.providers.pluggy.httpx.AsyncClient",
            return_value=_pluggy_client(item, investments),
        ),
    ):
        await sync_connection(session, connection.id, workspace.id, connection.user_id)
    await session.refresh(connection)


async def _pluggy_asset(session: AsyncSession, external_id: str) -> Asset:
    return (
        await session.scalars(
            select(Asset)
            .where(Asset.external_id == external_id)
            .execution_options(populate_existing=True)
        )
    ).one()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item",
    [
        {"status": "OUTDATED", "executionStatus": "ERROR", "statusDetail": None},
        {
            "status": "UPDATED",
            "executionStatus": "PARTIAL_SUCCESS",
            "statusDetail": {
                "investments": {
                    "isUpdated": True,
                    "warnings": [{"code": "INV_005", "message": "Unavailable"}],
                }
            },
        },
        {"status": "UPDATED", "executionStatus": "SUCCESS", "statusDetail": None},
    ],
    ids=["failing", "inv-005-marked-updated", "healthy"],
)
async def test_no_item_status_turns_a_withdrawal_into_a_sale(
    session, connection, test_workspace, item
):
    raw = {
        "id": "h-1", "name": "Fixed income", "type": "FIXED_INCOME", "currencyCode": "BRL",
        "status": "ACTIVE", "balance": 500, "quantity": 10,
    }
    zeroed = {**raw, "status": "TOTAL_WITHDRAWAL", "balance": 0, "quantity": 0}
    await _full_sync(session, connection, test_workspace, _HEALTHY, [raw])
    await _full_sync(session, connection, test_workspace, {"id": "item-1", **item}, [zeroed])

    asset = await _pluggy_asset(session, "h-1")
    assert asset.sell_date is None
    assert await _is_unconfirmed(session, asset)
    assert await _net_worth(session, asset) == 500


@pytest.mark.asyncio
async def test_only_the_stocks_withdrawn_on_a_healthy_item(session, connection, test_workspace):
    """The item is updated with no warnings, and its fund and CDB go on."""
    item = {
        **_HEALTHY,
        "lastUpdatedAt": f"{app_today().isoformat()}T15:00:00.000Z",
        "statusDetail": {"investments": {"isUpdated": True, "warnings": []}},
    }

    def position(external_id, kind, subtype, balance, quantity, status="ACTIVE", **extra):
        return {
            "id": external_id, "name": external_id, "type": kind, "subtype": subtype,
            "currencyCode": "BRL", "status": status, "balance": balance, "amount": balance,
            "quantity": quantity, **extra,
        }

    def stocks(status, first, second):
        return [
            position("stock-0", "EQUITY", "STOCK", first, first / 10, status, code="ABCD3"),
            position("stock-1", "EQUITY", "STOCK", second, second / 10, status, code="EFGH4"),
        ]

    def others(fund, cdb):
        return [
            position("fund", "EQUITY", "REAL_ESTATE_FUND", fund, 10, code="ABCD11"),
            position("cdb", "FIXED_INCOME", "CDB", cdb, 1),
        ]

    await _full_sync(
        session, connection, test_workspace, item, stocks("ACTIVE", 400, 250) + others(1000, 2000)
    )
    assert await _net_worth(session, await _pluggy_asset(session, "cdb")) == 3650

    for _ in range(3):
        payload = stocks("TOTAL_WITHDRAWAL", 0, 0) + others(1010, 2005)
        await _full_sync(session, connection, test_workspace, item, payload)
        for external_id, value, units in (("stock-0", 400, 40), ("stock-1", 250, 25)):
            asset = await _pluggy_asset(session, external_id)
            assert (asset.sell_date, asset.is_archived) == (None, False)
            assert asset.units == Decimal(units)
            assert await _is_unconfirmed(session, asset)
            assert [v.amount for v in await _values(session, asset)] == [Decimal(value)]
        for external_id, value in (("fund", 1010), ("cdb", 2005)):
            asset = await _pluggy_asset(session, external_id)
            assert not await _is_unconfirmed(session, asset)
            assert [v.amount for v in await _values(session, asset)] == [Decimal(value)]
        assert await _net_worth(session, asset) == 3665


@pytest.mark.asyncio
async def test_matured_while_the_bank_fails_closes_on_the_first_healthy_read(
    session, connection, test_workspace
):
    """The sync itself finishes and moves `last_sync_at`; only the item tells."""
    matured = app_today() - timedelta(days=4)
    raw = {
        "id": "h-1", "name": "CDB", "type": "FIXED_INCOME", "subtype": "CDB",
        "currencyCode": "BRL", "status": "ACTIVE", "balance": 500, "quantity": 10,
        "dueDate": f"{matured.isoformat()}T00:00:00.000Z",
    }
    zeroed = {**raw, "status": "TOTAL_WITHDRAWAL", "balance": 0, "quantity": 0}
    await _full_sync(session, connection, test_workspace, _HEALTHY, [raw])

    def read_on(day: date, **state) -> dict:
        return {**_HEALTHY, "lastUpdatedAt": f"{day.isoformat()}T15:00:00.000Z", **state}

    failing = read_on(matured - timedelta(days=1), status="OUTDATED", executionStatus="ERROR")
    for _ in range(2):
        connection.last_sync_at = datetime.now(timezone.utc) - timedelta(days=30)
        await _full_sync(session, connection, test_workspace, failing, [zeroed])
        assert connection.last_sync_at.date() > matured
        asset = await _pluggy_asset(session, "h-1")
        assert await _is_unconfirmed(session, asset)
        assert await _net_worth(session, asset) == 500

    await _full_sync(session, connection, test_workspace, read_on(app_today()), [zeroed])
    assert (await _pluggy_asset(session, "h-1")).sell_date == matured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item", "day"),
    [
        ({}, date(2026, 3, 10)),
        ({"statusDetail": {"creditCards": {"isUpdated": False}}}, date(2026, 3, 10)),
        # 01:00Z is still the day before in Brazil.
        ({"lastUpdatedAt": "2026-03-10T01:00:00.000Z"}, date(2026, 3, 9)),
        ({"statusDetail": {"accounts": {"isUpdated": False}}}, None),
        ({"statusDetail": {"transactions": {"isUpdated": False}}}, None),
        ({"statusDetail": {"investments": {"isUpdated": False}}}, None),
        ({"status": "OUTDATED"}, None),
        ({"status": None}, None),
        ({"lastUpdatedAt": None}, None),
        ({"lastUpdatedAt": "soon"}, None),
    ],
)
async def test_pluggy_last_full_read(item, day):
    body = {"status": "UPDATED", "lastUpdatedAt": "2026-03-10T15:00:00.000Z", **item}
    with patch.object(PluggyProvider, "get_item", new=AsyncMock(return_value=body)):
        assert await PluggyProvider().last_full_read({"item_id": "item-1"}) == day
