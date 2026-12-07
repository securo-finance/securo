"""The financial months endpoint a client reads instead of repeating the rule (ADR 0086)."""
from datetime import date, timedelta

import pytest
from httpx import AsyncClient

URL = "/api/financial-months"


def _spans(body):
    """Keys, starts and ends the compact answer stands for."""
    starts = [date.fromisoformat(d) for d in body["starts"]]
    year, month = map(int, body["first_key"].split("-"))
    out = []
    for i, start in enumerate(starts[:-1]):  # the last start only ends the one before
        index = year * 12 + month - 1 + i
        out.append((f"{index // 12:04d}-{index % 12 + 1:02d}", start, starts[i + 1] - timedelta(days=1)))
    return out


@pytest.mark.asyncio
async def test_calendar_months_by_default(client: AsyncClient, auth_headers):
    resp = await client.get(URL, headers=auth_headers, params={"from_year": 2026, "to_year": 2026})
    assert resp.status_code == 200, resp.text
    spans = _spans(resp.json())
    assert spans[0] == ("2026-01", date(2026, 1, 1), date(2026, 1, 31))
    assert spans[1] == ("2026-02", date(2026, 2, 1), date(2026, 2, 28))


@pytest.mark.asyncio
async def test_holidays_move_a_start_off_a_closed_day(client: AsyncClient, auth_headers):
    params = {"mode": "fixed_day", "day": 25, "shift_to_banking_day": True, "from_year": 2026, "to_year": 2027}
    plain = _spans((await client.get(URL, headers=auth_headers, params=params)).json())
    finnish = _spans(
        (await client.get(URL, headers=auth_headers, params={**params, "holiday_calendar": "fi"})).json()
    )
    # Christmas Day 2026 is a Friday: weekends alone leave the start there,
    # the Finnish calendar also closes the 24th and falls back to the 23rd.
    assert ("2027-01", date(2026, 12, 25), date(2027, 1, 24)) in plain
    assert ("2027-01", date(2026, 12, 23), date(2027, 1, 24)) in finnish


@pytest.mark.asyncio
async def test_answer_is_cacheable_and_small(client: AsyncClient, auth_headers):
    resp = await client.get(URL, headers=auth_headers)
    assert resp.status_code == 200
    assert "max-age" in resp.headers["cache-control"]
    # Default window 2000-2040: a start date per month, a few kilobytes.
    assert len(resp.json()["starts"]) >= 12 * 41
    assert len(resp.content) < 10_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"holiday_calendar": "ZZ"},
        {"day": 0},
        {"from_year": 2030, "to_year": 2020},
        {"from_year": 1900, "to_year": 2100},
        {"from_year": 2103, "to_year": 2103, "holiday_calendar": "FI"},
        {"mode": "weekly"},
    ],
)
async def test_bad_questions_are_refused(client: AsyncClient, auth_headers, params):
    resp = await client.get(URL, headers=auth_headers, params=params)
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_signed_out_is_refused(client: AsyncClient):
    assert (await client.get(URL)).status_code == 401


@pytest.mark.asyncio
async def test_first_working_day_skips_a_holiday(client: AsyncClient, auth_headers):
    params = {"mode": "first_working_day", "holiday_calendar": "FI", "from_year": 2026, "to_year": 2026}
    spans = _spans((await client.get(URL, headers=auth_headers, params=params)).json())
    # 1 May 2026 is a Friday and Finland's Labour Day: May starts on Monday the 4th.
    assert ("2026-05", date(2026, 5, 4), date(2026, 5, 31)) in spans
