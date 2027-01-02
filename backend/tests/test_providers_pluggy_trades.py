"""Trades of exchange-traded Pluggy positions, read from
/investments/{id}/transactions so the ledger can derive average price and
return (#811). The /investments payload itself carries no cost for equities.
"""

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.providers.pluggy import (
    PluggyProvider,
    _build_holding_trade_data,
    _build_trade_data,
    _sum_expenses,
)

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _tx(**overrides) -> dict:
    tx = {
        "id": "tx-1",
        "type": "BUY",
        "movementType": "DEBIT",
        "date": "2026-10-22T03:00:00.000Z",
        "tradeDate": "2026-10-22T03:00:00.000Z",
        "quantity": 2,
        "value": 115.58,
        "amount": 231.16,
        "expenses": {"settlementFee": 0.06, "stockExchangeFee": 0.16, "brokerageFee": 0, "iof": None},
    }
    tx.update(overrides)
    return tx


def test_buy_maps_price_quantity_date_and_fees():
    trade = _build_trade_data(_tx())
    assert trade is not None
    assert (trade.external_id, trade.kind, trade.date) == ("tx-1", "buy", date(2026, 10, 22))
    assert trade.quantity == Decimal("2")
    assert trade.price == Decimal("115.58")
    assert trade.fee == Decimal("0.22")


def test_sell_maps_to_sell():
    trade = _build_trade_data(_tx(type="SELL", movementType="CREDIT"))
    assert trade is not None and trade.kind == "sell"


@pytest.mark.parametrize(
    "overrides",
    [
        {"type": "INTEREST", "quantity": None, "value": None, "expenses": None},
        {"type": "TAX"},
        {"type": "TRANSFER"},
        {"type": None},
        {"type": 1},
        {"type": ["BUY"]},
        {"id": None},
        {"quantity": None},
        {"quantity": 0},
        {"quantity": -2},
        {"value": None, "amount": None},
        {"value": -1},
        {"tradeDate": None, "date": None},
        {"tradeDate": "not a date", "date": None},
        # Non-finite figures read as missing instead of raising.
        {"quantity": "NaN"},
        {"quantity": float("inf")},
        {"quantity": True},
        {"value": "NaN", "amount": "NaN"},
        {"value": "-Infinity", "amount": None},
    ],
)
def test_rows_that_are_not_trades_are_dropped(overrides):
    assert _build_trade_data(_tx(**overrides)) is None


def test_price_falls_back_to_amount_over_quantity():
    trade = _build_trade_data(_tx(value=None, amount=231.16))
    assert trade is not None and trade.price == Decimal("115.58")


def test_trade_date_is_preferred_over_settlement_date():
    trade = _build_trade_data(_tx(tradeDate="2026-10-22T03:00:00.000Z", date="2026-10-24T03:00:00.000Z"))
    assert trade is not None and trade.date == date(2026, 10, 22)


def test_non_finite_price_falls_back_to_amount():
    trade = _build_trade_data(_tx(value="NaN", amount=231.16))
    assert trade is not None and trade.price == Decimal("115.58")


def test_non_finite_fees_are_ignored():
    assert _sum_expenses(
        {"brokerageFee": "NaN", "clearingFee": float("inf"), "stockExchangeFee": "-Infinity", "settlementFee": 0.1}
    ) == Decimal("0.1")


@pytest.mark.asyncio
async def test_a_nan_row_does_not_block_the_holdings_refresh():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "PSSA3", "balance": 312.62, "quantity": 7}],
        {"eq": [_tx(id="bad", quantity="NaN", expenses={"settlementFee": "NaN"}), _tx(id="b1", quantity=7, value=44)]},
    )
    assert [t.external_id for t in holdings[0].trades] == ["b1"]


def test_expenses_sum_ignores_null_and_non_numeric_entries():
    assert _sum_expenses(
        {"settlementFee": 0.1, "brokerageFee": None, "clearingFee": "x", "stockExchangeFee": True, "other": "0.2"}
    ) == Decimal("0.3")
    assert _sum_expenses(None) == Decimal("0")
    assert _sum_expenses([]) == Decimal("0")


def test_expenses_sum_leaves_out_taxes_and_unknown_entries():
    # Income tax and IOF are withheld, not paid to execute the trade:
    # performance is measured on gross values.
    assert _sum_expenses({"settlementFee": 0.5, "incomeTax": 7.01, "iof": 1, "somethingNew": 3}) == Decimal("0.5")


# A BTG sale of 44 AUPO11 as Pluggy returns it: the costs come negative, and
# custodyFee carries the note's net cash (4938.56 - 1.22), not a fee.
_BTG_SELL = {
    "id": "btg-sell",
    "type": "SELL",
    "movementType": "DEBIT",
    "date": "2026-10-20T00:00:00.000Z",
    "tradeDate": "2026-10-20T00:00:00.000Z",
    "quantity": 44,
    "value": 112.24,
    "amount": 4938.56,
    "netAmount": 4938.56,
    "expenses": {
        "serviceTax": None, "brokerageFee": 0, "incomeTax": 0, "other": 0,
        "tradingAssetsNoticeFee": -0.24, "maintenanceFee": None, "settlementFee": -1.22,
        "clearingFee": 0, "stockExchangeFee": -0.24, "custodyFee": 4937.34,
        "operatingFee": None, "iof": None, "iofProvision": None,
    },
}

# The buy side of the same layout: the net cash in custodyFee is negative.
_BTG_BUY = {
    **_BTG_SELL,
    "id": "btg-buy",
    "type": "BUY",
    "movementType": "CREDIT",
    "date": "2026-09-28T00:00:00.000Z",
    "tradeDate": "2026-09-28T00:00:00.000Z",
    "quantity": 81,
    "value": 110.78,
    "amount": 8973.18,
    "netAmount": 8973.18,
    "expenses": {
        **_BTG_SELL["expenses"],
        "tradingAssetsNoticeFee": -0.44, "settlementFee": -2.23,
        "stockExchangeFee": -0.44, "custodyFee": -8975.41,
    },
}


@pytest.mark.parametrize(("tx", "fee"), [(_BTG_SELL, Decimal("1.70")), (_BTG_BUY, Decimal("3.11"))])
def test_negative_costs_count_and_the_net_cash_in_custody_fee_does_not(tx, fee):
    trade = _build_trade_data(tx)
    assert trade is not None
    assert trade.fee == fee


@pytest.mark.parametrize(("tx", "fee"), [(_BTG_SELL, Decimal("1.70")), (_BTG_BUY, Decimal("3.11"))])
def test_on_request_trades_read_the_costs_the_same_way(tx, fee):
    trade = _build_holding_trade_data(tx)
    assert trade is not None
    assert trade.fee == fee


def _routes(investments: list[dict], transactions: dict[str, object]):
    """MockTransport handler: /investments pages and per-investment trades.

    A transactions value that is an int is answered as that HTTP status.
    """
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/investments":
            return httpx.Response(200, json={"results": investments, "totalPages": 1})
        investment_id = request.url.path.split("/")[2]
        answer = transactions.get(investment_id, [])
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "nope"})
        return httpx.Response(200, json={"results": answer, "totalPages": 1})

    return handler, calls


async def _holdings(investments: list[dict], transactions: dict[str, object]):
    handler, calls = _routes(investments, transactions)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["base_url"] = "https://api.pluggy.ai"
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    with patch.object(PluggyProvider, "_headers", new=AsyncMock(return_value={"X-API-KEY": "k"})), \
         patch("app.providers.pluggy.PLUGGY_API_BASE", ""), \
         patch("app.providers.pluggy.httpx.AsyncClient", side_effect=client_factory):
        holdings = await PluggyProvider().get_holdings({"item_id": "item"})
    return holdings, calls


@pytest.mark.asyncio
async def test_exchange_traded_holdings_carry_their_trades():
    investments = [
        {"id": "eq", "type": "EQUITY", "code": "ITUB4", "balance": 280.49, "quantity": 7},
        {"id": "cdb", "type": "FIXED_INCOME", "code": "0001-02", "balance": 1000, "quantity": 1},
    ]
    holdings, calls = await _holdings(
        investments,
        {"eq": [_tx(id="b1", quantity=5, value=39.85), _tx(id="b2", quantity=2, value=48.59),
                {"id": "i1", "type": "INTEREST", "date": "2026-11-01", "quantity": None, "value": None}]},
    )

    by_id = {h.external_id: h for h in holdings}
    assert [t.external_id for t in by_id["eq"].trades] == ["b1", "b2"]
    assert sum(t.quantity for t in by_id["eq"].trades) == Decimal("7")
    # Fixed income is not asked: its quantity is not a share count.
    assert by_id["cdb"].trades is None
    assert "/investments/cdb/transactions" not in calls


@pytest.mark.asyncio
async def test_a_failing_transactions_endpoint_leaves_trades_unknown():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "ETF", "code": "WRLD11", "balance": 797.6, "quantity": 5}],
        {"eq": 500},
    )
    # None, not []: the sync then keeps the ledger it has.
    assert holdings[0].trades is None


@pytest.mark.asyncio
async def test_a_position_without_trades_reports_an_empty_list():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "PSSA3", "balance": 312.62, "quantity": 7}],
        {"eq": []},
    )
    assert holdings[0].trades == []


# Pluggy repeats a brokerage note's fee total on every execution row of that
# note, across tickers (seen on real B3 data: three buys on one day, each with
# settlementFee 0.9 + stockExchangeFee 0.2, a 1.10 note).
_NOTE = {"settlementFee": 0.9, "stockExchangeFee": 0.2}


@pytest.mark.asyncio
async def test_a_note_fee_is_split_across_its_rows_by_amount_not_repeated():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "HGLG11", "balance": 4000, "quantity": 525}],
        {"eq": [
            _tx(id="a", quantity=77, value=7.73, expenses=_NOTE),
            _tx(id="b", quantity=99, value=7.73, expenses=_NOTE),
            _tx(id="c", quantity=349, value=7.73, expenses=_NOTE),
        ]},
    )
    fees = {t.external_id: t.fee for t in holdings[0].trades}
    assert sum(fees.values()) == Decimal("1.10")
    assert fees == {"a": Decimal("0.16"), "b": Decimal("0.21"), "c": Decimal("0.73")}


@pytest.mark.asyncio
async def test_one_note_spans_every_ticker_traded_that_day():
    holdings, _ = await _holdings(
        [
            {"id": "a", "type": "EQUITY", "code": "AAAA11", "balance": 1240, "quantity": 200},
            {"id": "b", "type": "EQUITY", "code": "BBBB11", "balance": 798, "quantity": 100},
        ],
        {
            "a": [_tx(id="a1", quantity=100, value=10, expenses=_NOTE)],
            "b": [_tx(id="b1", quantity=100, value=30, expenses=_NOTE)],
        },
    )
    by_id = {h.external_id: h.trades[0].fee for h in holdings}
    assert by_id == {"a": Decimal("0.28"), "b": Decimal("0.82")}


@pytest.mark.asyncio
async def test_a_failed_position_leaves_every_traded_position_of_the_item_unknown():
    # A and B share one note. With B unread, A alone would take the whole
    # 1.10 instead of its 0.28, and that fee would replace A's stored trade.
    holdings, _ = await _holdings(
        [
            {"id": "a", "type": "EQUITY", "code": "AAAA11", "balance": 1240, "quantity": 100},
            {"id": "b", "type": "EQUITY", "code": "BBBB11", "balance": 798, "quantity": 100},
            {"id": "cdb", "type": "FIXED_INCOME", "code": "0001-02", "balance": 1000, "quantity": 1},
        ],
        {"a": [_tx(id="a1", quantity=100, value=10, expenses=_NOTE)], "b": 503},
    )
    by_id = {h.external_id: h for h in holdings}
    # The holdings themselves still sync; only their trades are unknown.
    assert set(by_id) == {"a", "b", "cdb"}
    assert by_id["a"].trades is None
    assert by_id["b"].trades is None
    assert by_id["cdb"].trades is None


@pytest.mark.asyncio
async def test_a_note_split_never_hands_out_a_negative_fee():
    # Seven equal rows sharing 0.04: rounding each to the nearest cent gives
    # 0.01 apiece (0.07), and taking the excess off one row left it at -0.02.
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "HGLG11", "balance": 70, "quantity": 7}],
        {"eq": [
            _tx(id=f"r{i}", quantity=1, value=10, expenses={"settlementFee": 0.03, "stockExchangeFee": 0.01})
            for i in range(7)
        ]},
    )
    fees = [t.fee for t in holdings[0].trades]
    assert all(fee >= 0 for fee in fees)
    assert sum(fees) == Decimal("0.04")
    assert sorted(fees) == [Decimal("0.00")] * 3 + [Decimal("0.01")] * 4


@pytest.mark.asyncio
async def test_a_sub_cent_note_total_still_adds_up_exactly():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "HGLG11", "balance": 40, "quantity": 4}],
        {"eq": [
            _tx(id="a", quantity=1, value=10, expenses={"settlementFee": 0.025}),
            _tx(id="b", quantity=3, value=10, expenses={"settlementFee": 0.025}),
        ]},
    )
    fees = {t.external_id: t.fee for t in holdings[0].trades}
    assert all(fee >= 0 for fee in fees.values())
    assert sum(fees.values()) == Decimal("0.025")


@pytest.mark.asyncio
async def test_rows_with_their_own_fee_are_not_pooled():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "ITUB4", "balance": 280, "quantity": 7}],
        {"eq": [
            _tx(id="b1", quantity=5, value=39.85, expenses={"brokerageFee": 4.9}),
            _tx(id="b2", quantity=2, value=48.59, expenses={"brokerageFee": 2.5}),
            # Same block on another day is another note.
            _tx(id="b3", quantity=1, value=40, tradeDate="2026-10-23", expenses={"brokerageFee": 2.5}),
        ]},
    )
    fees = {t.external_id: t.fee for t in holdings[0].trades}
    assert fees == {"b1": Decimal("4.9"), "b2": Decimal("2.5"), "b3": Decimal("2.5")}


@pytest.mark.asyncio
async def test_a_zero_price_note_is_charged_once_split_by_quantity():
    # Two zero-price rows on one 1.10 note: keeping each row's full fee
    # charged the note twice (2.20).
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "HGLG11", "balance": 0, "quantity": 4}],
        {"eq": [
            _tx(id="a", quantity=1, value=0, expenses=_NOTE),
            _tx(id="b", quantity=3, value=0, expenses=_NOTE),
        ]},
    )
    fees = {t.external_id: t.fee for t in holdings[0].trades}
    assert sum(fees.values()) == Decimal("1.10")
    # Exact shares 0.275 and 0.825 lose the same to rounding; the tie keeps
    # row order, so the leftover cent goes to the first row.
    assert fees == {"a": Decimal("0.28"), "b": Decimal("0.82")}


@pytest.mark.asyncio
async def test_a_non_string_type_row_does_not_block_the_holdings_refresh():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "PSSA3", "balance": 312.62, "quantity": 7}],
        {"eq": [_tx(id="bad", type=1), _tx(id="b1", quantity=7, value=44)]},
    )
    assert [t.external_id for t in holdings[0].trades] == ["b1"]


@pytest.mark.asyncio
async def test_a_non_string_investment_type_does_not_block_the_holdings_refresh():
    holdings, calls = await _holdings(
        [
            {"id": "odd", "type": 7, "code": "PSSA3", "balance": 100, "quantity": 2},
            {"id": "eq", "type": "EQUITY", "code": "ITUB4", "balance": 280.49, "quantity": 7},
        ],
        {"eq": [_tx(id="b1", quantity=7, value=40.07)]},
    )

    by_id = {h.external_id: h for h in holdings}
    assert set(by_id) == {"odd", "eq"}
    # The unreadable type is not taken as exchange-traded: no trades asked.
    assert by_id["odd"].trades is None
    assert "/investments/odd/transactions" not in calls
    assert [t.external_id for t in by_id["eq"].trades] == ["b1"]


@pytest.mark.parametrize(
    ("currency", "expected_currency", "expected_ticker"),
    [
        (123, "BRL", None),
        ("REAIS", "BRL", None),
        ([], "BRL", None),
        (" brl ", "BRL", "PSSA3.SA"),
        ("USD", "USD", None),
    ],
)
@pytest.mark.asyncio
async def test_an_unreadable_currency_reads_as_brl_and_stays_provider_valued(
    currency, expected_currency, expected_ticker
):
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "PSSA3", "currencyCode": currency,
          "balance": 312.62, "quantity": 7}],
        {"eq": []},
    )

    # Asset.currency holds three characters: only a readable ISO code gets
    # through, and an unreadable one is not taken as B3-listed.
    assert holdings[0].currency == expected_currency
    assert holdings[0].ticker == expected_ticker


@pytest.mark.parametrize(
    "body",
    [
        {"results": None},
        {"results": "x"},
        [],
        {"totalPages": 1},
        # A page of rows whose paging cannot be read may not be the last one.
        {"results": [_tx()], "totalPages": None},
        {"results": [_tx()], "totalPages": "2"},
        {"results": [_tx()], "totalPages": True},
        {"results": [_tx()], "totalPages": 0},
    ],
)
@pytest.mark.asyncio
async def test_an_unreadable_transactions_page_leaves_trades_unknown(body):
    investments = [{"id": "eq", "type": "EQUITY", "code": "PSSA3", "balance": 312.62, "quantity": 7}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/investments":
            return httpx.Response(200, json={"results": investments, "totalPages": 1})
        return httpx.Response(200, json=body)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["base_url"] = "https://api.pluggy.ai"
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    with patch.object(PluggyProvider, "_headers", new=AsyncMock(return_value={"X-API-KEY": "k"})), \
         patch("app.providers.pluggy.PLUGGY_API_BASE", ""), \
         patch("app.providers.pluggy.httpx.AsyncClient", side_effect=client_factory):
        holdings = await PluggyProvider().get_holdings({"item_id": "item"})

    # The holding itself still syncs; only its trades are unknown.
    assert len(holdings) == 1 and holdings[0].trades is None


@pytest.mark.asyncio
async def test_non_object_rows_are_skipped():
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "PSSA3", "balance": 312.62, "quantity": 7}],
        {"eq": [None, "row", _tx(id="b1", quantity=7, value=44)]},
    )
    assert [t.external_id for t in holdings[0].trades] == ["b1"]


@pytest.mark.asyncio
async def test_a_btg_note_across_tickers_is_charged_its_costs_once():
    # One BTG note on two tickers: each row repeats the note's costs and its
    # net cash (custodyFee). Only the costs, 0.73, are split.
    note = {
        "tradingAssetsNoticeFee": -0.1, "settlementFee": -0.53,
        "stockExchangeFee": -0.1, "custodyFee": -2184.57, "brokerageFee": 0,
    }
    holdings, _ = await _holdings(
        [
            {"id": "a", "type": "EQUITY", "code": "WEGE3", "balance": 603, "quantity": 13},
            {"id": "b", "type": "EQUITY", "code": "SAPR4", "balance": 186, "quantity": 23},
        ],
        {
            "a": [_tx(id="a1", quantity=13, value=46.36, expenses=note)],
            "b": [_tx(id="b1", quantity=23, value=8.08, expenses=note)],
        },
    )
    fees = {h.external_id: h.trades[0].fee for h in holdings}
    # 602.68 and 185.84 traded: the costs split by amount.
    assert fees == {"a": Decimal("0.56"), "b": Decimal("0.17")}


def test_a_rebate_nets_out_of_the_fee():
    assert _sum_expenses({"brokerageFee": 4.9, "other": -2}) == Decimal("2.9")
    assert _sum_expenses({"settlementFee": -1.22, "other": 0.22}) == Decimal("1.00")


@pytest.mark.asyncio
async def test_a_row_with_only_net_cash_has_no_fee_and_is_not_pooled():
    # Zero costs: the net cash in custodyFee neither becomes a fee nor ties
    # the two rows into one note.
    block = {"settlementFee": 0, "custodyFee": -500}
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "HGLG11", "balance": 500, "quantity": 50}],
        {"eq": [
            _tx(id="a", quantity=25, value=10, expenses=block),
            _tx(id="b", quantity=25, value=10, expenses={**block, "settlementFee": -0.4}),
        ]},
    )
    fees = {t.external_id: t.fee for t in holdings[0].trades}
    assert fees == {"a": Decimal("0"), "b": Decimal("0.4")}


@pytest.mark.asyncio
async def test_two_btg_notes_on_one_day_stay_apart():
    # Same costs, different net cash: two notes, each charged its own costs.
    costs = {"settlementFee": -0.53, "stockExchangeFee": -0.1}
    holdings, _ = await _holdings(
        [{"id": "eq", "type": "EQUITY", "code": "HGLG11", "balance": 300, "quantity": 30}],
        {"eq": [
            _tx(id="a", quantity=10, value=10, expenses={**costs, "custodyFee": -100.63}),
            _tx(id="b", quantity=20, value=10, expenses={**costs, "custodyFee": -200.63}),
        ]},
    )
    fees = {t.external_id: t.fee for t in holdings[0].trades}
    assert fees == {"a": Decimal("0.63"), "b": Decimal("0.63")}


def test_an_on_request_fixed_income_sale_leaves_out_its_taxes():
    # Pluggy's fixed-income rows carry only the tax withheld.
    trade = _build_holding_trade_data(
        {
            "id": "cdb-sell", "type": "SELL", "date": "2026-11-03T00:00:00.000Z",
            "quantity": 196961, "value": 0.01007794, "amount": 1984.96,
            "expenses": {"incomeTax": 2.41, "iof": 4.6, "custodyFee": None},
        }
    )
    assert trade is not None
    assert trade.fee == Decimal("0")
