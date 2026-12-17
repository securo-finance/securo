"""Brazilian index rates read for growing fixed income (ADR 0094)."""

import types
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

import httpx
import pytest

from app.providers import index_rates
from app.providers.index_rates import IndexRatesDisabled, IndexRatesUnavailable, get_index_rates

D = Decimal


def envelope(series: int, items: str) -> str:
    payload = f'<SERIES><SERIE ID="{series}">{items}</SERIE></SERIES>'
    return (
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        "<s:Body><getValoresSeriesXMLResponse><getValoresSeriesXMLReturn>"
        + escape(payload)
        + "</getValoresSeriesXMLReturn></getValoresSeriesXMLResponse>"
        "</s:Body></s:Envelope>"
    )


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(index_rates, "app_today", lambda: date(2026, 12, 15))


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_nothing_is_asked_while_the_instance_reads_no_index(monkeypatch):
    monkeypatch.setattr(
        index_rates, "get_settings", lambda: types.SimpleNamespace(performance_benchmarks_enabled=False)
    )

    def refuse(request):
        raise AssertionError("the Central Bank must not be called")

    async with client(refuse) as http:
        with pytest.raises(IndexRatesDisabled):
            await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)


async def test_a_year_is_read_once_and_kept():
    requests: list[httpx.Request] = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            text=envelope(12, "<ITEM><DATA>1/9/2026</DATA><VALOR>0.051660</VALOR></ITEM>"
                              "<ITEM><DATA>2/9/2026</DATA><VALOR>0,051660</VALOR></ITEM>"
                              "<ITEM><DATA>3/9/2026</DATA><VALOR /></ITEM>"),
        )

    async with client(respond) as http:
        first = await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)
        second = await get_index_rates("CDI", date(2026, 9, 2), date(2026, 9, 2), client=http)
    assert first == {date(2026, 9, 1): D("0.051660"), date(2026, 9, 2): D("0.051660")}
    assert second == {date(2026, 9, 2): D("0.051660")}
    assert len(requests) == 1
    # The whole year up to today is asked for, so every gap in it shares the answer.
    assert b"<in1 xsi:type=\"xsd:string\">01/01/2026</in1>" in requests[0].content
    assert b"<in2 xsi:type=\"xsd:string\">15/12/2026</in2>" in requests[0].content


@pytest.mark.parametrize("months,ttl", [
    # Asked in early January: December's IPCA is not out yet, so the year is kept briefly.
    ("<ITEM><DATA>11/2025</DATA><VALOR>0.36</VALOR></ITEM>", 60 * 60),
    ("<ITEM><DATA>11/2025</DATA><VALOR>0.36</VALOR></ITEM><ITEM><DATA>12/2025</DATA><VALOR>0.5</VALOR></ITEM>",
     7 * 24 * 60 * 60),
])
async def test_a_past_year_is_kept_long_only_once_its_last_rates_are_in(monkeypatch, months, ttl):
    from app.providers import market_data_guard

    monkeypatch.setattr(index_rates, "app_today", lambda: date(2026, 1, 5))
    kept: list[tuple[str, int]] = []

    async def miss(kind, key):
        return None

    async def write(kind, key, value, ttl):
        kept.append((key, ttl))

    monkeypatch.setattr(market_data_guard, "read", miss)
    monkeypatch.setattr(market_data_guard, "write", write)

    def respond(request):
        if b"01/01/2025" in request.content:
            return httpx.Response(200, text=envelope(433, months))
        return httpx.Response(200, text=envelope(433, ""))

    async with client(respond) as http:
        await get_index_rates("IPCA", date(2025, 10, 1), date(2026, 1, 5), client=http)
    assert kept == [("433:2025", ttl)]


@pytest.mark.parametrize("today,last_day,ttl", [
    # The current year is never done: its last days are published in the next.
    (date(2026, 12, 29), "28/12/2026", 60 * 60),
    # A past year with its last week in no longer changes.
    (date(2027, 1, 4), "30/12/2026", 7 * 24 * 60 * 60),
    # A past year that stops early is kept briefly, to be read again.
    (date(2027, 1, 4), "1/12/2026", 60 * 60),
])
async def test_a_daily_year_is_kept_long_only_once_it_is_over_and_in(monkeypatch, today, last_day, ttl):
    from app.providers import market_data_guard

    monkeypatch.setattr(index_rates, "app_today", lambda: today)
    kept: list[tuple[str, int]] = []

    async def miss(kind, key):
        return None

    async def write(kind, key, value, ttl):
        kept.append((key, ttl))

    monkeypatch.setattr(market_data_guard, "read", miss)
    monkeypatch.setattr(market_data_guard, "write", write)

    def respond(request):
        if b"01/01/2026" in request.content:
            return httpx.Response(200, text=envelope(12, f"<ITEM><DATA>{last_day}</DATA><VALOR>0.05</VALOR></ITEM>"))
        return httpx.Response(200, text=envelope(12, ""))

    async with client(respond) as http:
        await get_index_rates("CDI", date(2026, 12, 1), today, client=http)
    assert kept == [("12:2026", ttl)]


async def test_a_monthly_series_is_dated_by_its_month():
    def respond(request):
        return httpx.Response(
            200,
            text=envelope(433, "<ITEM><DATA>8/2026</DATA><VALOR>-0.32</VALOR></ITEM>"
                               "<ITEM><DATA>9/2026</DATA><VALOR>0.82</VALOR></ITEM>"),
        )

    async with client(respond) as http:
        rates = await get_index_rates("IPCA", date(2026, 6, 1), date(2026, 12, 15), client=http)
    assert rates == {date(2026, 8, 1): D("-0.32"), date(2026, 9, 1): D("0.82")}


async def test_the_json_service_answers_when_the_soap_one_fails():
    asked: list[str] = []

    def respond(request):
        asked.append(request.url.host)
        if request.method == "POST":
            return httpx.Response(503)
        assert request.url.params["dataInicial"] == "01/01/2025"
        assert request.url.params["dataFinal"] == "31/12/2025"
        return httpx.Response(200, json=[{"data": "02/01/2025", "valor": "0.045"}])

    async with client(respond) as http:
        rates = await get_index_rates("SELIC", date(2025, 1, 1), date(2025, 1, 31), client=http)
    assert rates == {date(2025, 1, 2): D("0.045")}
    assert len(asked) == 2


async def test_a_year_no_source_answers_for_is_unavailable():
    def respond(request):
        raise httpx.ConnectError("down")

    async with client(respond) as http:
        with pytest.raises(IndexRatesUnavailable):
            await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)


async def test_a_gap_across_new_year_reads_both_years():
    years: list[str] = []

    def respond(request):
        body = request.content.decode()
        year = "2025" if "01/01/2025" in body else "2026"
        years.append(year)
        return httpx.Response(
            200,
            text=envelope(12, f"<ITEM><DATA>30/12/{2025}</DATA><VALOR>0.05</VALOR></ITEM>" if year == "2025"
                          else "<ITEM><DATA>2/1/2026</DATA><VALOR>0.06</VALOR></ITEM>"),
        )

    async with client(respond) as http:
        rates = await get_index_rates("CDI", date(2025, 12, 20), date(2026, 1, 10), client=http)
    assert years == ["2025", "2026"]
    assert rates == {date(2025, 12, 30): D("0.05"), date(2026, 1, 2): D("0.06")}


async def test_an_empty_year_is_not_kept():
    calls: list[int] = []

    def respond(request):
        calls.append(1)
        return httpx.Response(200, text=envelope(12, ""))

    async with client(respond) as http:
        assert await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http) == {}
        await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)
    assert len(calls) == 2


async def test_an_unreadable_rate_is_no_answer():
    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, text=envelope(12, "<ITEM><DATA>1/9/2026</DATA><VALOR>-150</VALOR></ITEM>"))
        return httpx.Response(200, json=[{"data": "01/09/2026", "valor": "abc"}])

    async with client(respond) as http:
        with pytest.raises(IndexRatesUnavailable):
            await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)
