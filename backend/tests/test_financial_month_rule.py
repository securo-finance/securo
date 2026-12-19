"""The financial month rule on the workspace API (ADR 0094)."""
import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_default_rule_is_all_null(client: AsyncClient, auth_headers, test_workspace):
    resp = await client.get("/api/workspaces/current", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["financial_month_mode"] is None
    assert body["financial_month_day"] is None
    assert body["financial_month_shift_to_banking_day"] is None
    assert body["financial_month_holiday_calendar"] is None


@pytest.mark.asyncio
async def test_owner_sets_and_clears_rule(client: AsyncClient, auth_headers, test_workspace):
    url = f"/api/workspaces/{test_workspace.id}"
    resp = await client.patch(
        url,
        headers=auth_headers,
        json={
            "financial_month_mode": "fixed_day",
            "financial_month_day": 21,
            "financial_month_shift_to_banking_day": True,
            "financial_month_holiday_calendar": "fi",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["financial_month_mode"], body["financial_month_day"]) == ("fixed_day", 21)
    assert body["financial_month_shift_to_banking_day"] is True
    # Stored in its canonical form, as the recurring schedules do.
    assert body["financial_month_holiday_calendar"] == "FI"

    resp = await client.patch(
        url,
        headers=auth_headers,
        json={
            "financial_month_mode": None,
            "financial_month_day": None,
            "financial_month_shift_to_banking_day": None,
            "financial_month_holiday_calendar": None,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["financial_month_mode"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["first_working_day", "last_working_day"])
async def test_working_day_mode_drops_day_and_shift(
    client: AsyncClient, auth_headers, test_workspace, mode
):
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}",
        headers=auth_headers,
        json={
            "financial_month_mode": mode,
            "financial_month_day": 25,
            "financial_month_shift_to_banking_day": True,
            "financial_month_holiday_calendar": "FI",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["financial_month_mode"] == mode
    assert body["financial_month_day"] is None
    assert body["financial_month_shift_to_banking_day"] is None
    # The calendar is what a working day mode needs.
    assert body["financial_month_holiday_calendar"] == "FI"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"financial_month_mode": "weekly"},
        {"financial_month_mode": "fixed_day", "financial_month_day": 0},
        {"financial_month_mode": "fixed_day", "financial_month_day": 32},
        {"financial_month_holiday_calendar": "ZZ"},
        {"financial_month_holiday_calendar": "-SP"},
    ],
)
async def test_invalid_rule_is_rejected(
    client: AsyncClient, auth_headers, test_workspace, payload
):
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}", headers=auth_headers, json=payload
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_viewer_cannot_change_rule(
    client: AsyncClient, viewer_auth_headers, test_workspace
):
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}",
        headers=viewer_auth_headers,
        json={"financial_month_mode": "fixed_day", "financial_month_day": 5},
    )
    assert resp.status_code in (403, 404), resp.text


@pytest.mark.parametrize(
    "body",
    [
        {"financial_month_day": 21},
        {"financial_month_shift_to_banking_day": True},
        {"financial_month_mode": None, "financial_month_day": 21},
    ],
)
async def test_rule_parts_need_a_mode(
    client: AsyncClient, auth_headers, test_workspace, body
):
    resp = await client.patch(
        f"/api/workspaces/{test_workspace.id}", headers=auth_headers, json=body
    )
    assert resp.status_code == 422, resp.text
