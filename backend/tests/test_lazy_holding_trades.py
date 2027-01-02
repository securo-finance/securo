"""Provider trades are only fetched where they can change the ledger.

Fetching trades costs one provider request per holding, so a bank sync skips
them until a workspace owner turns trade import on, and afterwards only fetches
holdings whose stored trades no longer add up to the share count the provider
reports.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.services.connection_service import (
    _sync_holdings,
    enable_holding_trades,
    sync_connection,
)


def _adds_up(holding: HoldingData) -> list[HoldingTradeData]:
    """Trades that add up to the holding's position: one buy, and a sell once closed."""
    quantity = holding.quantity or Decimal("1")
    trades = [
        HoldingTradeData(
            external_id=f"buy-{holding.external_id}-{quantity}",
            kind="buy",
            date=date(2026, 1, 2),
            quantity=quantity,
            price=Decimal("10"),
        )
    ]
    if holding.is_withdrawn:
        trades.append(
            HoldingTradeData(
                external_id=f"sell-{holding.external_id}",
                kind="sell",
                date=date(2026, 2, 2),
                quantity=quantity,
                price=Decimal("11"),
            )
        )
    return trades


def _partial(holding: HoldingData) -> list[HoldingTradeData]:
    """Trades that miss most of the position: a single one-share buy."""
    return [
        HoldingTradeData(
            external_id=f"partial-{holding.external_id}",
            kind="buy",
            date=date(2026, 1, 2),
            quantity=Decimal("1"),
            price=Decimal("10"),
        )
    ]


class _TradesProvider(BankProvider):
    holdings: list[HoldingData] = []
    requests: list[list[str]] = []
    short: set[str] = set()  # holdings whose trades leave out a purchase
    empty: set[str] = set()  # holdings the provider has no trades for
    failing: set[str] = set()  # holdings whose request fails
    later: dict[str, list[HoldingTradeData]] = {}  # trades made after the first import
    exact: dict[str, list[HoldingTradeData]] = {}  # trades to report instead of the default

    @property
    def name(self) -> str:
        return "trades-mock"

    async def get_oauth_url(self, redirect_uri, state, flow_params=None):  # pragma: no cover
        return "http://mock"

    async def handle_oauth_callback(self, code) -> ConnectionData:  # pragma: no cover
        raise NotImplementedError

    async def get_accounts(self, credentials) -> list[AccountData]:  # pragma: no cover
        return []

    async def get_transactions(
        self, credentials, account_external_id, since=None, payee_source="auto"
    ) -> list[TransactionData]:  # pragma: no cover
        return []

    async def refresh_credentials(self, credentials):  # pragma: no cover
        return credentials

    async def get_holdings(self, credentials) -> list[HoldingData]:
        return list(_TradesProvider.holdings)

    async def get_holding_trades(self, credentials, holdings):
        _TradesProvider.requests.append(sorted(h.external_id for h in holdings))
        return {
            holding.external_id: (
                _TradesProvider.exact[holding.external_id]
                if holding.external_id in _TradesProvider.exact
                else []
                if holding.external_id in _TradesProvider.empty
                else _partial(holding)
                if holding.external_id in _TradesProvider.short
                else _adds_up(holding) + _TradesProvider.later.get(holding.external_id, [])
            )
            for holding in holdings
            if holding.external_id not in _TradesProvider.failing
        }


@pytest.fixture(autouse=True)
def _register_provider():
    register_provider("trades-mock", _TradesProvider)
    _TradesProvider.holdings = []
    _TradesProvider.requests = []
    _TradesProvider.short = set()
    _TradesProvider.empty = set()
    _TradesProvider.failing = set()
    _TradesProvider.later = {}
    _TradesProvider.exact = {}


@pytest_asyncio.fixture
async def connection(session: AsyncSession, test_user: User, test_workspace) -> BankConnection:
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="trades-mock",
        external_id="item-trades",
        institution_name="Mock Broker",
        credentials={"item_id": "item-trades"},
        settings={"import_pending": False},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    return conn


def _fund(
    external_id: str,
    quantity: Optional[str],
    value: str = "100",
    *,
    withdrawn: bool = False,
) -> HoldingData:
    return HoldingData(
        external_id=external_id,
        name=f"Fund {external_id}",
        currency="BRL",
        current_value=Decimal(value),
        quantity=Decimal(quantity) if quantity is not None else None,
        is_withdrawn=withdrawn,
        metadata={"status": "TOTAL_WITHDRAWAL" if withdrawn else "ACTIVE"},
    )


async def _sync(
    session: AsyncSession,
    user: User,
    connection: BankConnection,
    *holdings,
    retry: bool = False,
):
    _TradesProvider.holdings = list(holdings)
    await _sync_holdings(
        session,
        user.id,
        connection,
        {"item_id": "item-trades"},
        retry_unresolved_trades=retry,
    )
    await session.commit()


async def _stored_holdings(session: AsyncSession) -> dict[Optional[str], tuple]:
    """Each synced asset's units and stored values, by external id."""
    assets = (
        await session.execute(select(Asset).where(Asset.source == "trades-mock"))
    ).scalars().all()
    stored = {}
    for asset in assets:
        values = (
            await session.execute(
                select(AssetValue.amount).where(AssetValue.asset_id == asset.id)
            )
        ).scalars().all()
        stored[asset.external_id] = (
            Decimal(str(asset.units)) if asset.units is not None else None,
            sorted(Decimal(str(value)) for value in values),
        )
    return stored


@pytest.mark.asyncio
async def test_no_trade_requests_until_trade_import_is_on(
    session: AsyncSession, test_user: User, connection: BankConnection
):
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    await _sync(session, test_user, connection, _fund("a", "12", "120"), _fund("b", "5"))

    assert _TradesProvider.requests == []
    # The holdings themselves still synced; only their trades were skipped.
    assert await _stored_holdings(session) == {
        "a": (Decimal("12"), [Decimal("120")]),
        "b": (Decimal("5"), [Decimal("100")]),
    }


@pytest.mark.asyncio
async def test_trades_are_fetched_only_when_a_share_count_moves(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)

    # First sync: nothing is stored yet, so every holding is fetched.
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    assert _TradesProvider.requests == [["a", "b"]]

    # Only prices moved: the stored trades still add up, no requests.
    await _sync(session, test_user, connection, _fund("a", "10", "104"), _fund("b", "5", "52"))
    assert _TradesProvider.requests == [["a", "b"]]

    # More shares of "a" were bought, so only "a" is fetched.
    await _sync(session, test_user, connection, _fund("a", "12", "130"), _fund("b", "5", "53"))
    assert _TradesProvider.requests == [["a", "b"], ["a"]]


@pytest.mark.asyncio
async def test_a_closed_holding_is_fetched_once(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    await _sync(session, test_user, connection, _fund("a", "10"))
    closed = _fund("a", "10", "0", withdrawn=True)

    # The closure is fetched to record the redemption, and never again.
    await _sync(session, test_user, connection, closed)
    await _sync(session, test_user, connection, closed)
    assert _TradesProvider.requests == [["a"], ["a"]]


@pytest.mark.asyncio
async def test_trades_that_do_not_add_up_wait_for_the_share_count_to_change(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.short = {"a"}

    await _sync(session, test_user, connection, _fund("a", "10"))
    await _sync(session, test_user, connection, _fund("a", "10", "105"))
    assert _TradesProvider.requests == [["a"]]
    assert (connection.settings or {})["holding_trades"] == {"a": "10"}

    await _sync(session, test_user, connection, _fund("a", "11", "116"))
    assert _TradesProvider.requests == [["a"], ["a"]]

    # Once they add up, the holding is no longer remembered.
    _TradesProvider.short = set()
    await _sync(session, test_user, connection, _fund("a", "12", "127"))
    assert (connection.settings or {})["holding_trades"] == {}
    assert (connection.settings or {})["holding_trade_issues"] == {}


@pytest.mark.asyncio
async def test_a_retry_asks_again_without_a_share_count_change(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    """A provider can complete a history without the position moving."""
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.short = {"a"}
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    assert _TradesProvider.requests == [["a", "b"]]

    # Only the unresolved holding is asked for again, not the one that adds up.
    _TradesProvider.short = set()
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"), retry=True)
    assert _TradesProvider.requests == [["a", "b"], ["a"]]
    assert (connection.settings or {})["holding_trades"] == {}
    assert (connection.settings or {})["holding_trade_issues"] == {}


@pytest.mark.asyncio
async def test_a_failed_retry_keeps_the_holding_unresolved(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.empty = {"a"}
    await _sync(session, test_user, connection, _fund("a", "10"))

    _TradesProvider.failing = {"a"}
    await _sync(session, test_user, connection, _fund("a", "10"), retry=True)

    assert _TradesProvider.requests == [["a"], ["a"]]
    assert (connection.settings or {})["holding_trades"] == {"a": "10"}
    assert (connection.settings or {})["holding_trade_issues"] == {"a": "no_history"}


@pytest.mark.asyncio
async def test_a_failed_request_is_retried_on_the_next_sync(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.failing = {"b"}

    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    _TradesProvider.failing = set()
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))

    assert _TradesProvider.requests == [["a", "b"], ["b"]]


@pytest.mark.asyncio
async def test_holdings_without_a_share_count_are_never_fetched(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    """Their trades could never be checked against a position."""
    await enable_holding_trades(session, test_workspace.id)

    await _sync(session, test_user, connection, _fund("cdb", None, "1000"))
    await _sync(session, test_user, connection, _fund("cdb", None, "1500"))

    assert _TradesProvider.requests == []
    assert await _stored_holdings(session) == {"cdb": (None, [Decimal("1500")])}


@pytest.mark.asyncio
async def test_enabling_keeps_other_settings_and_what_was_learned(
    session: AsyncSession, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    assert connection.settings == {"import_pending": False, "holding_trades": {}}

    connection.settings = {**(connection.settings or {}), "holding_trades": {"a": "10"}}
    await session.commit()
    await enable_holding_trades(session, test_workspace.id)
    assert connection.settings == {"import_pending": False, "holding_trades": {"a": "10"}}


@pytest.mark.asyncio
async def test_opening_performance_leaves_trade_import_off(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, connection: BankConnection
):
    response = await client.get(
        "/api/assets/performance", params={"period": "3m"}, headers=auth_headers
    )
    assert response.status_code == 200
    await session.refresh(connection)
    assert "holding_trades" not in (connection.settings or {})


@pytest.mark.asyncio
async def test_trade_import_is_available_once_a_connection_has_holdings(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    connection: BankConnection,
):
    endpoint = "/api/assets/performance/trade-import"
    response = await client.get(endpoint, headers=auth_headers)
    assert response.json() == {"available": False, "enabled": False, "issues": []}

    await _sync(session, test_user, connection, _fund("a", "10"))
    response = await client.get(endpoint, headers=auth_headers)
    assert response.json() == {"available": True, "enabled": False, "issues": []}


@pytest.mark.asyncio
async def test_trade_import_lists_the_holdings_it_could_not_import(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    connection: BankConnection,
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.short = {"b"}
    _TradesProvider.empty = {"c"}
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"), _fund("c", "3"))

    response = await client.get("/api/assets/performance/trade-import", headers=auth_headers)

    body = response.json()
    assert body["enabled"] is True
    assert [(issue["name"], issue["status"]) for issue in body["issues"]] == [
        ("Fund b", "incomplete"),
        ("Fund c", "no_history"),
    ]
    assert {issue["connection_id"] for issue in body["issues"]} == {str(connection.id)}


@pytest.mark.asyncio
async def test_a_holding_checked_before_reasons_were_kept_shows_as_incomplete(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    connection: BankConnection,
):
    await _sync(session, test_user, connection, _fund("a", "10"))
    connection.settings = {**(connection.settings or {}), "holding_trades": {"a": "10"}}
    await session.commit()

    response = await client.get("/api/assets/performance/trade-import", headers=auth_headers)

    assert [issue["status"] for issue in response.json()["issues"]] == ["incomplete"]


@pytest.mark.asyncio
async def test_owner_turns_trade_import_on(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    connection: BankConnection,
):
    await _sync(session, test_user, connection, _fund("a", "10"))

    response = await client.post("/api/assets/performance/trade-import", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {"available": True, "enabled": True, "issues": []}
    await session.refresh(connection)
    assert (connection.settings or {})["holding_trades"] == {}


@pytest.mark.asyncio
async def test_a_viewer_cannot_turn_trade_import_on(
    client: AsyncClient,
    viewer_auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    connection: BankConnection,
):
    await _sync(session, test_user, connection, _fund("a", "10"))

    response = await client.post(
        "/api/assets/performance/trade-import", headers=viewer_auth_headers
    )

    assert response.status_code == 403
    await session.refresh(connection)
    assert "holding_trades" not in (connection.settings or {})


@pytest.mark.asyncio
async def test_a_synced_trade_cannot_be_edited_or_deleted(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    connection: BankConnection,
):
    await enable_holding_trades(session, test_workspace.id)
    await _sync(session, test_user, connection, _fund("a", "10"))
    trade = (
        await session.execute(select(AssetTransaction).where(AssetTransaction.source == "trades-mock"))
    ).scalar_one()

    edited = await client.patch(
        f"/api/assets/transactions/{trade.id}", json={"quantity": 5}, headers=auth_headers
    )
    deleted = await client.delete(f"/api/assets/transactions/{trade.id}", headers=auth_headers)

    assert edited.status_code == 409
    assert deleted.status_code == 409
    await session.refresh(trade)
    assert trade.quantity == Decimal("10")


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_sync_connection_passes_the_retry_to_the_trade_import(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection, retry
):
    """The Performance tab's retry reaches the trade import through a full sync."""
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.holdings = [_fund("a", "10")]

    with patch(
        "app.services.connection_service._import_holding_trades", new_callable=AsyncMock
    ) as import_trades:
        await sync_connection(
            session, connection.id, test_workspace.id, test_user.id, retry_trade_import=retry
        )

    assert import_trades.await_args is not None
    assert import_trades.await_args.kwargs["retry_unresolved"] is retry


@pytest.mark.asyncio
async def test_a_same_day_resync_replaces_the_gross_value(
    session: AsyncSession, test_user: User, connection: BankConnection
):
    """A gross the provider stopped reporting must not sit next to the new net."""
    morning = _fund("a", "10", "100")
    morning.gross_value = Decimal("104")
    await _sync(session, test_user, connection, morning)

    await _sync(session, test_user, connection, _fund("a", "10", "101"))

    rows = (
        await session.execute(
            select(AssetValue.amount, AssetValue.gross_amount)
            .join(Asset, Asset.id == AssetValue.asset_id)
            .where(Asset.external_id == "a")
        )
    ).all()
    assert [(Decimal(str(amount)), gross) for amount, gross in rows] == [(Decimal("101"), None)]


def _offsetting(external_id: str) -> list[HoldingTradeData]:
    """A sale and a buy-back of five shares: the share count doesn't move."""
    return [
        HoldingTradeData(
            external_id=f"sell-{external_id}-later",
            kind="sell",
            date=date(2026, 3, 2),
            quantity=Decimal("5"),
            price=Decimal("12"),
        ),
        HoldingTradeData(
            external_id=f"buy-{external_id}-later",
            kind="buy",
            date=date(2026, 3, 3),
            quantity=Decimal("5"),
            price=Decimal("12"),
        ),
    ]


async def _ledger(session: AsyncSession, external_id: str) -> list[str]:
    rows = await session.execute(
        select(AssetTransaction.external_id)
        .join(Asset, Asset.id == AssetTransaction.asset_id)
        .where(Asset.external_id == external_id)
    )
    return sorted(row for row in rows.scalars() if row is not None)


def _move_clock(monkeypatch, today: date) -> None:
    monkeypatch.setattr("app.services.connection_service.app_today", lambda: today)


@pytest.mark.asyncio
async def test_a_holding_first_listed_closed_gets_its_trades(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    closed = _fund("old", "10", "0", withdrawn=True)

    await _sync(session, test_user, connection, closed)
    await _sync(session, test_user, connection, closed)

    assert _TradesProvider.requests == [["old"]]
    assert await _ledger(session, "old") == ["buy-old-10", "sell-old"]
    asset = await session.scalar(select(Asset).where(Asset.external_id == "old"))
    assert asset is not None and asset.sell_date == date(2026, 2, 2)


@pytest.mark.asyncio
async def test_a_holding_first_listed_closed_is_not_fetched_without_trade_import(
    session: AsyncSession, test_user: User, connection: BankConnection
):
    await _sync(session, test_user, connection, _fund("old", "10", "0", withdrawn=True))

    assert _TradesProvider.requests == []
    assert await _stored_holdings(session) == {}


@pytest.mark.asyncio
async def test_a_holding_first_listed_closed_without_a_usable_history_is_fetched_once(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.empty = {"old"}
    _TradesProvider.short = {"partial"}
    holdings = (
        _fund("old", "10", "0", withdrawn=True),
        _fund("partial", "10", "0", withdrawn=True),
    )

    await _sync(session, test_user, connection, *holdings)
    await _sync(session, test_user, connection, *holdings)

    assert _TradesProvider.requests == [["old", "partial"]]
    assert await _stored_holdings(session) == {}

    # A retry asks again, since a provider can complete a history later.
    _TradesProvider.empty = set()
    await _sync(session, test_user, connection, *holdings, retry=True)
    assert _TradesProvider.requests == [["old", "partial"], ["old", "partial"]]
    assert await _ledger(session, "old") == ["buy-old-10", "sell-old"]


@pytest.mark.asyncio
async def test_a_failed_request_for_a_holding_first_listed_closed_is_retried(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.failing = {"old"}
    closed = _fund("old", "10", "0", withdrawn=True)

    await _sync(session, test_user, connection, closed)
    _TradesProvider.failing = set()
    await _sync(session, test_user, connection, closed)

    assert _TradesProvider.requests == [["old"], ["old"]]
    assert await _ledger(session, "old") == ["buy-old-10", "sell-old"]


@pytest.mark.asyncio
async def test_offsetting_trades_are_imported_by_the_monthly_refresh(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection, monkeypatch
):
    await enable_holding_trades(session, test_workspace.id)
    _move_clock(monkeypatch, date(2026, 3, 1))
    await _sync(session, test_user, connection, _fund("a", "10"))

    # A sale and a buy-back leave the share count at 10: nothing is fetched.
    _TradesProvider.later = {"a": _offsetting("a")}
    _move_clock(monkeypatch, date(2026, 3, 30))
    await _sync(session, test_user, connection, _fund("a", "10", "120"))
    assert _TradesProvider.requests == [["a"]]

    # Thirty days after the last full fetch, every open holding is asked again.
    _move_clock(monkeypatch, date(2026, 3, 31))
    await _sync(session, test_user, connection, _fund("a", "10", "121"))
    await _sync(session, test_user, connection, _fund("a", "10", "122"))
    assert _TradesProvider.requests == [["a"], ["a"]]
    assert await _ledger(session, "a") == ["buy-a-10", "buy-a-later", "sell-a-later"]


@pytest.mark.asyncio
async def test_the_monthly_refresh_leaves_closed_holdings_alone(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection, monkeypatch
):
    await enable_holding_trades(session, test_workspace.id)
    _move_clock(monkeypatch, date(2026, 3, 1))
    await _sync(session, test_user, connection, _fund("a", "10"), _fund("b", "5"))
    await _sync(
        session, test_user, connection, _fund("a", "10"), _fund("b", "5", "0", withdrawn=True)
    )

    _move_clock(monkeypatch, date(2026, 4, 15))
    await _sync(
        session, test_user, connection, _fund("a", "10"), _fund("b", "5", "0", withdrawn=True)
    )
    assert _TradesProvider.requests == [["a", "b"], ["b"], ["a"]]


@pytest.mark.asyncio
async def test_a_monthly_refresh_that_does_not_add_up_keeps_the_ledger(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection, monkeypatch
):
    await enable_holding_trades(session, test_workspace.id)
    _move_clock(monkeypatch, date(2026, 3, 1))
    await _sync(session, test_user, connection, _fund("a", "10"))

    _TradesProvider.short = {"a"}
    _move_clock(monkeypatch, date(2026, 4, 15))
    await _sync(session, test_user, connection, _fund("a", "10"))

    assert _TradesProvider.requests == [["a"], ["a"]]
    assert await _ledger(session, "a") == ["buy-a-10"]
    # The stored trades still add up, so nothing is reported as an issue.
    assert (connection.settings or {})["holding_trades"] == {}
    assert (connection.settings or {}).get("holding_trade_issues", {}) == {}


@pytest.mark.asyncio
async def test_a_holding_first_listed_closed_whose_request_keeps_failing_stops_costing_requests(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.failing = {"old"}
    closed = _fund("old", "10", "0", withdrawn=True)

    for _ in range(5):
        await _sync(session, test_user, connection, closed)

    assert _TradesProvider.requests == [["old"], ["old"], ["old"]]

    # The owner's retry still asks again.
    _TradesProvider.failing = set()
    await _sync(session, test_user, connection, closed, retry=True)
    assert await _ledger(session, "old") == ["buy-old-10", "sell-old"]


@pytest.mark.asyncio
async def test_a_holding_first_listed_closed_gets_no_value_dated_today(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    await _sync(session, test_user, connection, _fund("old", "10", "0", withdrawn=True))

    asset = await session.scalar(select(Asset).where(Asset.external_id == "old"))
    assert asset is not None
    values = (
        await session.execute(select(AssetValue).where(AssetValue.asset_id == asset.id))
    ).scalars().all()
    assert values == []
    assert asset.realized_gain == Decimal("10.00")


@pytest.mark.asyncio
async def test_imported_trades_update_the_average_price_and_realized_gain(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection, monkeypatch
):
    await enable_holding_trades(session, test_workspace.id)
    _move_clock(monkeypatch, date(2026, 3, 1))
    await _sync(session, test_user, connection, _fund("a", "10"))

    _TradesProvider.later = {"a": _offsetting("a")}
    _move_clock(monkeypatch, date(2026, 4, 15))
    await _sync(session, test_user, connection, _fund("a", "10"))

    asset = await session.scalar(select(Asset).where(Asset.external_id == "a"))
    assert asset is not None
    # Five shares bought at 10 sold at 12, five bought back at 12.
    assert asset.realized_gain == Decimal("10.00")
    assert Decimal(str(asset.average_price)) == Decimal("11")
    assert Decimal(str(asset.units)) == Decimal("10")


@pytest.mark.asyncio
async def test_the_monthly_refresh_asks_again_for_holdings_that_did_not_add_up(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection, monkeypatch
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.short = {"a"}
    _move_clock(monkeypatch, date(2026, 3, 1))
    await _sync(session, test_user, connection, _fund("a", "10"))
    await _sync(session, test_user, connection, _fund("a", "10"))
    assert _TradesProvider.requests == [["a"]]

    _TradesProvider.short = set()
    _move_clock(monkeypatch, date(2026, 4, 15))
    await _sync(session, test_user, connection, _fund("a", "10"))
    assert _TradesProvider.requests == [["a"], ["a"]]
    assert (connection.settings or {})["holding_trades"] == {}


@pytest.mark.asyncio
async def test_a_sale_date_the_user_entered_survives_the_closing_import(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    await _sync(session, test_user, connection, _fund("a", "10"))
    asset = await session.scalar(select(Asset).where(Asset.external_id == "a"))
    assert asset is not None
    asset.sell_date = date(2026, 2, 10)
    await session.commit()

    # The provider's history sells on 2026-02-02; the user's date stays.
    await _sync(session, test_user, connection, _fund("a", "10", "0", withdrawn=True))

    await session.refresh(asset)
    assert await _ledger(session, "a") == ["buy-a-10", "sell-a"]
    assert asset.sell_date == date(2026, 2, 10)


@pytest.mark.asyncio
async def test_a_closed_holding_whose_trades_leave_a_rounding_residual_is_stored_closed(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.exact = {
        "old": [
            HoldingTradeData(
                external_id="buy-old",
                kind="buy",
                date=date(2026, 1, 2),
                quantity=Decimal("10"),
                price=Decimal("10"),
            ),
            HoldingTradeData(
                external_id="sell-old",
                kind="sell",
                date=date(2026, 2, 2),
                quantity=Decimal("9.99999"),
                price=Decimal("11"),
            ),
        ]
    }

    await _sync(session, test_user, connection, _fund("old", "10", "0", withdrawn=True))

    asset = await session.scalar(select(Asset).where(Asset.external_id == "old"))
    assert asset is not None
    assert asset.sell_date == date(2026, 2, 2)
    assert Decimal(str(asset.units)) == Decimal("0")
    assert asset.purchase_price is None


@pytest.mark.asyncio
async def test_a_holding_closed_with_a_rounding_residual_reopens_when_bought_again(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    closing = [
        HoldingTradeData(
            external_id="buy-old",
            kind="buy",
            date=date(2026, 1, 2),
            quantity=Decimal("10"),
            price=Decimal("10"),
        ),
        HoldingTradeData(
            external_id="sell-old",
            kind="sell",
            date=date(2026, 2, 2),
            quantity=Decimal("9.99999"),
            price=Decimal("11"),
        ),
    ]
    _TradesProvider.exact = {"old": closing}
    await _sync(session, test_user, connection, _fund("old", "10", "0", withdrawn=True))

    # Bought again: the sale date the sync set is not mistaken for the user's.
    _TradesProvider.exact = {
        "old": closing
        + [
            HoldingTradeData(
                external_id="rebuy-old",
                kind="buy",
                date=date(2026, 3, 2),
                quantity=Decimal("5"),
                price=Decimal("12"),
            )
        ]
    }
    await _sync(session, test_user, connection, _fund("old", "5", "60"))

    asset = await session.scalar(select(Asset).where(Asset.external_id == "old"))
    assert asset is not None
    await session.refresh(asset)
    assert await _ledger(session, "old") == ["buy-old", "rebuy-old", "sell-old"]
    assert asset.sell_date is None
    assert Decimal(str(asset.units)) == Decimal("5")


def _residual_closing() -> list[HoldingTradeData]:
    """A buy of 10 and a sale of 9.99999: closed within the rounding tolerance."""
    return [
        HoldingTradeData(
            external_id="buy-old",
            kind="buy",
            date=date(2026, 1, 2),
            quantity=Decimal("10"),
            price=Decimal("10"),
        ),
        HoldingTradeData(
            external_id="sell-old",
            kind="sell",
            date=date(2026, 2, 2),
            quantity=Decimal("9.99999"),
            price=Decimal("11"),
        ),
    ]


def _rebuy() -> HoldingTradeData:
    return HoldingTradeData(
        external_id="rebuy-old",
        kind="buy",
        date=date(2026, 3, 2),
        quantity=Decimal("5"),
        price=Decimal("12"),
    )


@pytest.mark.asyncio
async def test_a_residual_closing_reopens_for_a_provider_that_reports_no_status(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    _TradesProvider.exact = {"old": _residual_closing()}
    closed = replace(_fund("old", "10", "0", withdrawn=True), metadata=None)
    await _sync(session, test_user, connection, closed)

    # A plugin may flag the withdrawal without a status in its metadata: the
    # sale date the sync set is still the sync's when the holding is bought again.
    _TradesProvider.exact = {"old": _residual_closing() + [_rebuy()]}
    await _sync(session, test_user, connection, replace(_fund("old", "5", "60"), metadata=None))

    asset = await session.scalar(select(Asset).where(Asset.external_id == "old"))
    assert asset is not None
    await session.refresh(asset)
    assert asset.sell_date is None
    assert Decimal(str(asset.units)) == Decimal("5")


@pytest.mark.asyncio
async def test_a_user_sale_on_the_day_of_a_residual_closing_stays_the_users(
    session: AsyncSession, test_user: User, test_workspace, connection: BankConnection
):
    await enable_holding_trades(session, test_workspace.id)
    await _sync(session, test_user, connection, _fund("old", "10"))
    asset = await session.scalar(select(Asset).where(Asset.external_id == "old"))
    assert asset is not None
    asset.sell_date = date(2026, 2, 2)
    await session.commit()

    _TradesProvider.exact = {"old": _residual_closing()}
    await _sync(session, test_user, connection, _fund("old", "10", "0", withdrawn=True))
    # The provider lists it again: the date the user entered is not the sync's to clear.
    _TradesProvider.exact = {"old": _residual_closing() + [_rebuy()]}
    await _sync(session, test_user, connection, _fund("old", "5", "60"))

    await session.refresh(asset)
    assert asset.sell_date == date(2026, 2, 2)
