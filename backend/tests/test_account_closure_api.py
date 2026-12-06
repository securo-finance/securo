"""Tests for account closure and reopen endpoints (Phase 2)."""
import os
import time
from datetime import date, datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from app.models.account import Account


@pytest.mark.asyncio
async def test_close_manual_account(client: AsyncClient, auth_headers):
    """Closing a manual account sets is_closed=True and closed_at."""
    # Create a manual account
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Savings", "type": "savings", "balance": "1000.00", "currency": "BRL"},
    )
    assert resp.status_code == 201
    account_id = resp.json()["id"]

    # Close it
    close_resp = await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)
    assert close_resp.status_code == 200
    data = close_resp.json()
    assert data["is_closed"] is True
    assert data["closed_at"] is not None


@pytest.mark.asyncio
async def test_close_bank_connected_account_keeps_connection_link(
    client: AsyncClient, auth_headers, test_account: Account
):
    """Closing a bank-connected account preserves its connection link.

    The next sync looks up accounts by (connection_id, external_id); unlinking
    on close caused sync to treat the provider account as new and create a
    duplicate active row (issue #90). The closed flag alone is enough to keep
    sync from touching the account.
    """
    assert test_account.connection_id is not None
    original_connection_id = str(test_account.connection_id)

    close_resp = await client.post(
        f"/api/accounts/{test_account.id}/close", headers=auth_headers
    )
    assert close_resp.status_code == 200
    data = close_resp.json()
    assert data["is_closed"] is True
    assert data["connection_id"] == original_connection_id


@pytest.mark.asyncio
async def test_close_already_closed_account_fails(client: AsyncClient, auth_headers):
    """Closing an already-closed account returns 400."""
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Temp", "type": "checking", "currency": "BRL"},
    )
    account_id = resp.json()["id"]

    # Close it
    await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)

    # Try closing again
    close_resp = await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)
    assert close_resp.status_code == 400


@pytest.mark.asyncio
async def test_reopen_closed_account(client: AsyncClient, auth_headers):
    """Reopening a closed account sets is_closed=False and closed_at=None."""
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Reopen Test", "type": "checking", "currency": "BRL"},
    )
    account_id = resp.json()["id"]

    # Close then reopen
    await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)
    reopen_resp = await client.post(f"/api/accounts/{account_id}/reopen", headers=auth_headers)
    assert reopen_resp.status_code == 200
    data = reopen_resp.json()
    assert data["is_closed"] is False
    assert data["closed_at"] is None


@pytest.mark.asyncio
async def test_reopen_non_closed_account_fails(client: AsyncClient, auth_headers):
    """Reopening an account that is not closed returns 400."""
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Not Closed", "type": "checking", "currency": "BRL"},
    )
    account_id = resp.json()["id"]

    reopen_resp = await client.post(f"/api/accounts/{account_id}/reopen", headers=auth_headers)
    assert reopen_resp.status_code == 400


@pytest.mark.asyncio
async def test_closed_accounts_excluded_from_list(client: AsyncClient, auth_headers):
    """Closed accounts are excluded from the default account listing."""
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Will Close", "type": "checking", "currency": "BRL"},
    )
    account_id = resp.json()["id"]

    # Close it
    await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)

    # Default list should not include it
    list_resp = await client.get("/api/accounts", headers=auth_headers)
    ids = [a["id"] for a in list_resp.json()]
    assert account_id not in ids


@pytest.mark.asyncio
async def test_closed_accounts_included_when_requested(client: AsyncClient, auth_headers):
    """Closed accounts appear when include_closed=true."""
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Closed Visible", "type": "checking", "currency": "BRL"},
    )
    account_id = resp.json()["id"]

    await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)

    # With include_closed=true
    list_resp = await client.get(
        "/api/accounts", params={"include_closed": "true"}, headers=auth_headers
    )
    ids = [a["id"] for a in list_resp.json()]
    assert account_id in ids


@pytest.mark.asyncio
async def test_close_account_not_found(client: AsyncClient, auth_headers, clean_db):
    """Closing a nonexistent account returns 404."""
    resp = await client.post(
        "/api/accounts/00000000-0000-0000-0000-000000000000/close",
        headers=auth_headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_closed_account_excluded_from_dashboard_balance(client: AsyncClient, auth_headers):
    """Dashboard total balance should exclude closed accounts."""
    # Create account with balance
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Dashboard Test", "type": "checking", "balance": "5000.00", "currency": "BRL"},
    )
    account_id = resp.json()["id"]

    # Check balance is included
    summary_resp = await client.get("/api/dashboard/summary", headers=auth_headers)
    total_before = sum(float(v) for v in summary_resp.json()["total_balance"].values())
    assert total_before == 5000.0

    # Close account
    await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)

    # Balance should now be excluded
    summary_resp = await client.get("/api/dashboard/summary", headers=auth_headers)
    total_after = sum(float(v) for v in summary_resp.json()["total_balance"].values())
    assert total_after == 0.0


@pytest.fixture
def sao_paulo_process_zone():
    """Run the process in America/Sao_Paulo, as a host there would, then restore it."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "America/Sao_Paulo"
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


class _JustAfterMidnightUtc(datetime):
    """00:30 UTC on May 19 is still 21:30 on May 18 in São Paulo."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 5, 19, 0, 30, tzinfo=timezone.utc).astimezone(tz)


@pytest.mark.parametrize(
    ("closed_at", "open_on_may_18"),
    [
        # Closed at 21:30 on May 18 local time: gone from that day's snapshot.
        (datetime(2026, 5, 19, 0, 30), False),
        # Closed at 00:30 on May 19 local time: still open on May 18.
        (datetime(2026, 5, 19, 3, 30), True),
        (datetime(2026, 5, 19, 0, 30, tzinfo=timezone.utc), False),
        (datetime(2026, 5, 19, 3, 30, tzinfo=timezone.utc), True),
    ],
)
def test_open_on_reads_a_naive_closed_at_as_utc(
    sao_paulo_process_zone, closed_at, open_on_may_18
):
    """SQLite returns closed_at naive; it is UTC, whatever zone the process runs in."""
    from app.core.app_clock import use_resolved_timezone
    from app.services.dashboard_service import _open_on

    account = Account(type="checking", is_closed=True, closed_at=closed_at)
    with use_resolved_timezone(ZoneInfo("America/Sao_Paulo")):
        assert _open_on(account, date(2026, 5, 18)) is open_on_may_18


@pytest.mark.asyncio
async def test_closed_account_excluded_from_dashboard_balance_after_midnight_utc(
    client: AsyncClient, auth_headers, sao_paulo_process_zone
):
    """Closing at 21:30 in São Paulo (00:30 UTC) drops the account from today's total."""
    with patch("app.core.app_clock.datetime", _JustAfterMidnightUtc), \
         patch("app.services.account_service.datetime", _JustAfterMidnightUtc):
        resp = await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "R2286 Checking", "type": "checking", "balance": "5000.00", "currency": "BRL"},
        )
        account_id = resp.json()["id"]

        summary = await client.get("/api/dashboard/summary", headers=auth_headers)
        assert sum(float(v) for v in summary.json()["total_balance"].values()) == 5000.0

        close = await client.post(f"/api/accounts/{account_id}/close", headers=auth_headers)
        assert close.status_code == 200

        summary = await client.get("/api/dashboard/summary", headers=auth_headers)
        assert sum(float(v) for v in summary.json()["total_balance"].values()) == 0.0
