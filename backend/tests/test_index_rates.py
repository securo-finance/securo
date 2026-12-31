"""Index rates read for growing fixed income (ADR 0112)."""

import types
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.providers import index_rates
from app.providers.benchmark import DailyRateSource
from app.providers.index_rates import INDEXES, Index, IndexRatesUnavailable, available_indexes, get_index_rates
from tests.test_sgs_soap_source import envelope

D = Decimal


def sgs(series: int, items: str) -> httpx.Response:
    return httpx.Response(200, text=envelope(f'<SERIES><SERIE ID="{series}">{items}</SERIE></SERIES>'))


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

    assert available_indexes("BR") == []
    async with client(refuse) as http:
        with pytest.raises(IndexRatesUnavailable):
            await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)


async def test_a_year_is_read_once_and_kept():
    requests: list[httpx.Request] = []

    def respond(request):
        requests.append(request)
        return sgs(12, "<ITEM><DATA>1/9/2026</DATA><VALOR>0.051660</VALOR></ITEM>"
                       "<ITEM><DATA>2/9/2026</DATA><VALOR>0,051660</VALOR></ITEM>"
                       "<ITEM><DATA>3/9/2026</DATA><VALOR /></ITEM>")

    async with client(respond) as http:
        first = await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)
        second = await get_index_rates("CDI", date(2026, 9, 2), date(2026, 9, 2), client=http)
    assert first == {date(2026, 9, 1): D("0.051660"), date(2026, 9, 2): D("0.051660")}
    assert second == {date(2026, 9, 2): D("0.051660")}
    assert len(requests) == 1
    # The whole year up to today is asked for, so every gap in it shares the answer.
    assert b"<in1 xsi:type=\"xsd:string\">01/01/2026</in1>" in requests[0].content
    assert b"<in2 xsi:type=\"xsd:string\">15/12/2026</in2>" in requests[0].content


async def test_a_monthly_series_is_dated_by_its_month():
    def respond(request):
        return sgs(433, "<ITEM><DATA>8/2026</DATA><VALOR>-0.32</VALOR></ITEM>"
                        "<ITEM><DATA>9/2026</DATA><VALOR>0.82</VALOR></ITEM>")

    async with client(respond) as http:
        rates = await get_index_rates("IPCA", date(2026, 6, 1), date(2026, 12, 15), client=http)
    assert rates == {date(2026, 8, 1): D("-0.32"), date(2026, 9, 1): D("0.82")}


async def test_the_json_service_answers_when_the_soap_one_fails():
    """And is asked first for the next year, so a service that hangs is waited for once."""
    asked: list[str] = []

    def respond(request):
        if request.method == "POST":
            asked.append("soap")
            return httpx.Response(503)
        first, last = request.url.params["dataInicial"], request.url.params["dataFinal"]
        asked.append(f"json {first} to {last}")
        return httpx.Response(200, json=[{"data": f"02/01/{first[-4:]}", "valor": "0.045"}])

    async with client(respond) as http:
        rates = await get_index_rates("SELIC", date(2025, 1, 1), date(2026, 1, 31), client=http)
    assert rates == {date(2025, 1, 2): D("0.045"), date(2026, 1, 2): D("0.045")}
    assert asked == ["soap", "json 01/01/2025 to 31/12/2025", "json 01/01/2026 to 15/12/2026"]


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
        return sgs(12, "<ITEM><DATA>30/12/2025</DATA><VALOR>0.05</VALOR></ITEM>" if year == "2025"
                       else "<ITEM><DATA>2/1/2026</DATA><VALOR>0.06</VALOR></ITEM>")

    async with client(respond) as http:
        rates = await get_index_rates("CDI", date(2025, 12, 20), date(2026, 1, 10), client=http)
    assert years == ["2025", "2026"]
    assert rates == {date(2025, 12, 30): D("0.05"), date(2026, 1, 2): D("0.06")}


@pytest.mark.parametrize("soap_answers", [True, False])
async def test_a_year_with_nothing_published_yet_is_an_answer(soap_answers):
    """On 1 January the new year has no rate: the last one of the old year still stands."""
    nothing = "br.gov.bcb.pec.sgs.comum.excecoes.SGSNegocioException: Value(s) not found"

    def respond(request):
        if request.method == "POST":
            return sgs(12, "") if soap_answers else httpx.Response(503)
        return httpx.Response(404, json={"erro": {"statusCode": 404, "detail": nothing}})

    async with client(respond) as http:
        assert await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http) == {}


async def test_an_unreadable_rate_is_no_answer():
    def respond(request):
        if request.method == "POST":
            return sgs(12, "<ITEM><DATA>1/9/2026</DATA><VALOR>-150</VALOR></ITEM>")
        return httpx.Response(200, json=[{"data": "01/09/2026", "valor": "abc"}])

    async with client(respond) as http:
        with pytest.raises(IndexRatesUnavailable):
            await get_index_rates("CDI", date(2026, 9, 1), date(2026, 9, 30), client=http)


async def test_an_index_of_another_country_is_read_from_its_own_source(monkeypatch):
    source = DailyRateSource(name="Fed", url="https://rates.example/sofr", date_field="day", rate_field="rate")
    monkeypatch.setitem(INDEXES, "SOFR", Index("US", (source,)))
    asked: list[str] = []

    def respond(request):
        asked.append(request.url.host)
        return httpx.Response(200, json=[{"day": "2026-09-01", "rate": "0.012"}])

    assert available_indexes("US") == ["SOFR"]
    assert available_indexes("BR") == ["CDI", "SELIC", "IPCA"]
    async with client(respond) as http:
        rates = await get_index_rates("SOFR", date(2026, 9, 1), date(2026, 9, 30), client=http)
    assert rates == {date(2026, 9, 1): D("0.012")}
    assert asked == ["rates.example"]


async def test_two_indexes_never_share_a_kept_answer():
    def respond(request):
        body = request.content.decode()
        series, rate = ("12", "0.05") if ">12</item>" in body else ("11", "0.06")
        return sgs(int(series), f"<ITEM><DATA>1/9/2026</DATA><VALOR>{rate}</VALOR></ITEM>")

    day = date(2026, 9, 1)
    async with client(respond) as http:
        assert await get_index_rates("CDI", day, day, client=http) == {day: D("0.05")}
        assert await get_index_rates("SELIC", day, day, client=http) == {day: D("0.06")}
