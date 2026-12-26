"""Cover the Asset lifecycle through `_sync_holdings`.

The sync contract is a bit subtle: provider data drives creation *and*
closure of Assets, but user-set fields are load-bearing — manual sell_date
is never overwritten, while provider closures reopen if the holding returns
ACTIVE; group_id is rewritten only between wallets the
sync itself owns (per-account re-attribution, issue #345); a wallet the
user chose is never touched (see test_connection_service.py for the
re-attribution matrix). These tests pin the rest: new/existing ×
active/withdrawn, same-day vs next-day re-syncs, historical seeding
idempotency, and sparse-field merging.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import (
    ARCHIVED_BY_SYNC_METADATA_KEY,
    PROVIDER_SELL_DATE_METADATA_KEY,
    PROVIDER_VALUE_DATE_METADATA_KEY,
    PROVIDER_VALUE_METADATA_KEY,
    Asset,
)
from app.models.asset_group import AssetGroup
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
    TransactionData,
)
from app.schemas.asset import AssetUpdate, AssetValueCreate
from app.services.asset_service import (
    add_asset_value,
    get_asset,
    get_portfolio_trend,
    update_asset,
    get_asset_values_at,
)
from app.services.connection_service import (
    _resolve_auto_invested_deductions,
    _sync_holdings,
)
from app.services.report_service import get_net_worth_report


# ---------------------------------------------------------------------------
# Mock provider — deterministic replacement for Pluggy/Belvo in tests.
# ---------------------------------------------------------------------------


class _MockProvider(BankProvider):
    """BankProvider that returns a caller-supplied list of holdings.

    We store the list on a class-level mutable slot so each test can
    reconfigure the response without juggling singleton re-registration.
    """

    _holdings: list[HoldingData] = []
    _raise: Optional[Exception] = None

    @property
    def name(self) -> str:
        return "mock"

    async def get_oauth_url(
        self, redirect_uri: str, state: str, flow_params=None
    ) -> str:  # pragma: no cover
        return "http://mock"

    async def handle_oauth_callback(self, code: str) -> ConnectionData:  # pragma: no cover
        raise NotImplementedError

    async def get_accounts(self, credentials: dict) -> list[AccountData]:  # pragma: no cover
        return []

    async def get_transactions(
        self, credentials: dict, account_external_id: str, since=None, payee_source: str = "auto"
    ) -> list[TransactionData]:  # pragma: no cover
        return []

    async def refresh_credentials(self, credentials: dict) -> dict:  # pragma: no cover
        return credentials

    async def get_holdings(self, credentials: dict) -> list[HoldingData]:
        if _MockProvider._raise is not None:
            raise _MockProvider._raise
        return list(_MockProvider._holdings)


@pytest.fixture(autouse=True)
def _register_mock_provider():
    """Auto-register mock provider for every test in this module."""
    register_provider("mock", _MockProvider)
    _MockProvider._holdings = []
    _MockProvider._raise = None
    yield


# ---------------------------------------------------------------------------
# Fixtures specific to holdings sync.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def mock_connection(session: AsyncSession, test_user: User) -> BankConnection:
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        provider="mock",
        external_id="item-abc",
        institution_name="Mock Bank",
        credentials={"item_id": "item-abc"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn


def _holding(
    *,
    external_id: str = "h-1",
    name: str = "CDB NU",
    currency: str = "BRL",
    current_value: Decimal = Decimal("1000.00"),
    purchase_price: Optional[Decimal] = Decimal("900.00"),
    purchase_date: Optional[date] = None,
    quantity: Optional[Decimal] = Decimal("1"),
    is_withdrawn: bool = False,
    metadata: Optional[dict] = None,
    value_date: Optional[date] = None,
) -> HoldingData:
    return HoldingData(
        external_id=external_id,
        name=name,
        currency=currency,
        current_value=current_value,
        quantity=quantity,
        purchase_price=purchase_price,
        purchase_date=purchase_date,
        value_date=value_date,
        is_withdrawn=is_withdrawn,
        metadata=(
            metadata
            if metadata is not None
            else {"status": "TOTAL_WITHDRAWAL" if is_withdrawn else "ACTIVE"}
        ),
    )


async def _assets_for(session: AsyncSession, user: User) -> list[Asset]:
    rows = await session.execute(select(Asset).where(Asset.user_id == user.id))
    return list(rows.scalars().all())


async def _values_for(session: AsyncSession, asset_id) -> list[AssetValue]:
    rows = await session.execute(
        select(AssetValue).where(AssetValue.asset_id == asset_id).order_by(AssetValue.date)
    )
    return list(rows.scalars().all())


async def _record_open_buy(
    session: AsyncSession,
    asset: Asset,
    quantity: Decimal = Decimal("10"),
    *,
    source: str = "manual",
) -> None:
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=asset.workspace_id,
            kind="buy",
            quantity=quantity,
            price=Decimal("400"),
            date=app_today() - timedelta(days=10),
            source=source,
        )
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_active_holding_creates_asset_wallet_and_today_value(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Happy path: one fresh ACTIVE holding → Asset + wallet + today's value."""
    today = date.today()
    _MockProvider._holdings = [
        _holding(current_value=Decimal("1234.56"), purchase_date=today - timedelta(days=10)),
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assets = await _assets_for(session, test_user)
    assert len(assets) == 1
    asset = assets[0]
    assert asset.external_id == "h-1"
    assert asset.source == "mock"
    assert asset.connection_id == mock_connection.id
    assert asset.sell_date is None
    assert asset.is_archived is False

    # Wallet auto-created and the asset attached.
    assert asset.group_id is not None
    wallet = await session.get(AssetGroup, asset.group_id)
    assert wallet is not None
    assert wallet.connection_id == mock_connection.id

    values = await _values_for(session, asset.id)
    # Historical seed at purchase_date + today's snapshot.
    dates = [v.date for v in values]
    assert today - timedelta(days=10) in dates
    assert today in dates


@pytest.mark.asyncio
async def test_new_withdrawn_holding_is_skipped_entirely(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A holding that's already TOTAL_WITHDRAWAL on first sight should not
    create a zero-balance Asset — there's no meaningful history to show."""
    _MockProvider._holdings = [
        _holding(external_id="dead-1", current_value=Decimal("0"), is_withdrawn=True),
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assert await _assets_for(session, test_user) == []


@pytest.mark.asyncio
async def test_withdrawn_existing_asset_gets_sell_date(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Position was ACTIVE on a prior sync, now TOTAL_WITHDRAWAL. We set
    sell_date to today, leave historical AssetValues intact, and do not
    append a fresh zero value."""
    today = date.today()

    # First sync: active.
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("500"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    values_before = await _values_for(session, asset.id)
    assert asset.sell_date is None
    assert len(values_before) >= 1

    # Second sync: withdrawn.
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("0"), is_withdrawn=True)
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == today
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"
    values_after = await _values_for(session, asset.id)
    # Historical values preserved; no zero appended.
    assert len(values_after) == len(values_before)
    assert all(v.amount != Decimal("0") for v in values_after)


@pytest.mark.asyncio
async def test_withdrawn_payload_keeps_existing_asset_with_open_ledger(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A total-withdrawal status cannot erase a position the ledger still holds.

    A provider can report TOTAL_WITHDRAWAL with zero quantity without a
    closing trade. The local ledger is stronger evidence that the position is
    still open.
    """
    purchase_date = app_today() - timedelta(days=10)
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("500"),
            quantity=Decimal("10"),
            purchase_price=Decimal("400"),
            purchase_date=purchase_date,
        )
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)
    values_before = [
        (value.id, value.date, value.amount)
        for value in await _values_for(session, asset.id)
    ]

    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date is None
    assert asset.units == Decimal("10")
    assert asset.is_archived is False
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"
    assert [
        (value.id, value.date, value.amount)
        for value in await _values_for(session, asset.id)
    ] == values_before


@pytest.mark.asyncio
async def test_withdrawn_payload_closes_existing_asset_with_provider_only_ledger(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """The provider's own trades are not independent evidence against withdrawal."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset, source="mock")

    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == app_today()
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"


@pytest.mark.asyncio
async def test_withdrawn_preserved_holding_deducts_auto_invested_balance(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Preserving a holding must keep its value out of the account cash total."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    account = AccountData(
        external_id="acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
        auto_invested_balance=Decimal("500"),
    )
    withdrawn = _holding(
        external_id="h-1",
        current_value=Decimal("0"),
        quantity=Decimal("0"),
        is_withdrawn=True,
    )

    deducted = await _resolve_auto_invested_deductions(
        session, mock_connection, [withdrawn], [account]
    )

    assert deducted == {"acc-1": Decimal("500")}


@pytest.mark.asyncio
async def test_withdrawn_preserved_holding_uses_stored_asset_currency(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A provider currency mismatch cannot relabel the retained valuation."""
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            currency="USD",
            current_value=Decimal("500"),
            quantity=Decimal("10"),
        )
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    account = AccountData(
        external_id="acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("1000"),
        currency="USD",
        auto_invested_balance=Decimal("500"),
    )
    withdrawn = _holding(
        external_id="h-1",
        currency="BRL",
        current_value=Decimal("0"),
        quantity=Decimal("0"),
        is_withdrawn=True,
    )

    deducted = await _resolve_auto_invested_deductions(
        session, mock_connection, [withdrawn], [account]
    )

    assert deducted == {"acc-1": Decimal("500")}


@pytest.mark.asyncio
async def test_withdrawn_preserved_holding_reopens_archived_reconnected_asset(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """The deduction decision and the reconnect lifecycle must agree."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    archived_connection = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=asset.workspace_id,
        provider="mock",
        external_id="old-item",
        institution_name="Old Mock Bank",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(archived_connection)
    asset.connection_id = archived_connection.id
    asset.is_archived = True
    await session.commit()

    account = AccountData(
        external_id="acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
        auto_invested_balance=Decimal("500"),
    )
    withdrawn = _holding(
        external_id="h-1",
        current_value=Decimal("0"),
        quantity=Decimal("0"),
        is_withdrawn=True,
    )
    deducted = await _resolve_auto_invested_deductions(
        session, mock_connection, [withdrawn], [account]
    )
    assert deducted == {"acc-1": Decimal("500")}

    _MockProvider._holdings = [withdrawn]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.is_archived is False
    assert asset.sell_date is None


@pytest.mark.asyncio
async def test_sync_archive_marker_survives_an_active_return_then_heals_on_withdrawal(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A sync-archived holding that comes back ACTIVE keeps the marker
    naming the sync as the one who archived it, so a later same-connection
    withdrawal with an open ledger still heals the archive."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    # The provider stops sending it: the sync archives it and stamps a date.
    _MockProvider._holdings = []
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)
    assert asset.is_archived is True
    assert (asset.external_metadata or {}).get(ARCHIVED_BY_SYNC_METADATA_KEY) is True

    # It returns ACTIVE, still archived; the snapshot replacement must
    # keep the archive marker, not just the sale-date marker.
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)
    assert asset.is_archived is True
    assert (asset.external_metadata or {}).get(ARCHIVED_BY_SYNC_METADATA_KEY) is True

    # Then it comes back withdrawn with the ledger still open: heal it.
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)
    assert asset.is_archived is False
    assert asset.sell_date is None


@pytest.mark.asyncio
async def test_withdrawn_preserved_holding_keeps_cached_provider_valuation(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A preserved position keeps the provider figure available for later unlinking."""
    value_date = app_today() - timedelta(days=1)
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("500"),
            quantity=Decimal("10"),
            value_date=value_date,
        )
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date is None
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"
    assert asset.external_metadata[PROVIDER_VALUE_METADATA_KEY] == "500"
    assert asset.external_metadata[PROVIDER_VALUE_DATE_METADATA_KEY] == value_date.isoformat()


@pytest.mark.asyncio
async def test_withdrawn_payload_heals_position_closed_by_sync_marker(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Existing false closures recover when their open ledger still disagrees."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    sync_sell_date = app_today() - timedelta(days=1)
    asset.sell_date = sync_sell_date
    asset.external_metadata = {
        "status": "TOTAL_WITHDRAWAL",
        PROVIDER_SELL_DATE_METADATA_KEY: sync_sell_date.isoformat(),
    }
    await session.commit()
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]

    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date is None
    assert asset.units == Decimal("10")


@pytest.mark.asyncio
async def test_withdrawn_payload_preserves_user_sell_date_with_open_ledger(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A user-entered sale remains authoritative over both provider and ledger."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    user_sell_date = app_today() - timedelta(days=5)
    asset.sell_date = user_sell_date
    await session.commit()
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]

    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == user_sell_date


@pytest.mark.asyncio
async def test_withdrawn_payload_keeps_rounding_closed_position_closed(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A ledger residual inside the trade tolerance is closed, not reopened."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)

    buy_date = app_today() - timedelta(days=10)
    sell_date = app_today() - timedelta(days=1)
    session.add_all(
        [
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                kind="buy",
                quantity=Decimal("10"),
                price=Decimal("100"),
                date=buy_date,
                source="manual",
            ),
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                kind="sell",
                quantity=Decimal("9.99999"),
                price=Decimal("110"),
                date=sell_date,
                source="manual",
            ),
        ]
    )
    asset.units = Decimal("0")
    asset.sell_date = sell_date
    asset.external_metadata = {
        "status": "TOTAL_WITHDRAWAL",
        PROVIDER_SELL_DATE_METADATA_KEY: sell_date.isoformat(),
    }
    await session.commit()
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]

    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == sell_date
    assert asset.units == Decimal("0")


@pytest.mark.asyncio
async def test_withdrawn_payload_preserves_trade_importer_closed_position(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A cached zero from reconciled trades outranks a conflicting ledger replay."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500"), quantity=Decimal("10"))
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    await _record_open_buy(session, asset)

    sync_sell_date = app_today() - timedelta(days=1)
    asset.units = Decimal("0")
    asset.sell_date = sync_sell_date
    asset.external_metadata = {
        "status": "TOTAL_WITHDRAWAL",
        PROVIDER_SELL_DATE_METADATA_KEY: sync_sell_date.isoformat(),
    }
    await session.commit()
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            quantity=Decimal("0"),
            is_withdrawn=True,
        )
    ]

    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == sync_sell_date
    assert asset.units == Decimal("0")


@pytest.mark.asyncio
async def test_withdrawn_existing_does_not_overwrite_user_sell_date(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """If the user manually marked sell_date (e.g. they know the exact
    redemption date), a later provider-reported withdrawal must not clobber it."""
    user_sell_date = date.today() - timedelta(days=30)

    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=mock_connection.id,
        source="mock",
        external_id="h-1",
        name="CDB NU",
        type="investment",
        currency="BRL",
        sell_date=user_sell_date,
    )
    session.add(asset)
    await session.commit()

    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("0"), is_withdrawn=True)
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == user_sell_date


@pytest.mark.asyncio
async def test_user_sold_active_on_provider_stops_value_updates(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """User marked the asset sold but the provider still reports it active.
    Respect the user: no new AssetValues should be appended, so dashboards
    don't keep moving for a position the user considers closed."""
    user_sell_date = date.today() - timedelta(days=5)

    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=mock_connection.id,
        source="mock",
        external_id="h-1",
        name="CDB NU",
        type="investment",
        currency="BRL",
        sell_date=user_sell_date,
    )
    session.add(asset)
    await session.commit()

    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("999.99"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == user_sell_date  # untouched
    values = await _values_for(session, asset.id)
    assert values == []  # no new values recorded


@pytest.mark.asyncio
async def test_provider_withdrawn_holding_reopens_when_active_again(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A transient TOTAL_WITHDRAWAL must not leave an ACTIVE holding sold."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500")),
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)

    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("0"), is_withdrawn=True),
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)
    assert asset.sell_date == date.today()
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"

    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("525")),
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date is None
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "ACTIVE"
    values = await _values_for(session, asset.id)
    assert any(v.date == date.today() and v.amount == Decimal("525") for v in values)


@pytest.mark.asyncio
async def test_withdrawal_status_with_positive_balance_keeps_asset_active(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Issue #819: the provider can deliver a contradictory payload whose
    raw status says TOTAL_WITHDRAWAL while the position still reports a
    positive balance and quantity. The payload goes through the real
    provider mapping and then the sync, which must keep the asset active
    and keep recording today's value, with the raw status preserved in
    metadata."""
    from app.providers.pluggy import _build_holding_data

    def _raw(status: str, balance: float) -> dict:
        return {
            "id": "h-1",
            "name": "Fixed income fund",
            "type": "FIXED_INCOME",
            "currencyCode": "BRL",
            "status": status,
            "balance": balance,
            "quantity": 10,
            "value": balance / 10,
        }

    _MockProvider._holdings = [_build_holding_data(_raw("ACTIVE", 500))]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    assert asset.sell_date is None

    _MockProvider._holdings = [_build_holding_data(_raw("TOTAL_WITHDRAWAL", 510))]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date is None
    assert asset.is_archived is False
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"
    values = await _values_for(session, asset.id)
    assert any(v.date == date.today() and v.amount == Decimal("510") for v in values)


@pytest.mark.asyncio
async def test_active_holding_preserves_sell_date_edited_after_provider_withdrawal(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A user correction after withdrawal must survive provider reactivation."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500")),
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)

    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("0"), is_withdrawn=True),
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    corrected_sell_date = date.today() - timedelta(days=14)
    asset.sell_date = corrected_sell_date
    await session.commit()

    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("525")),
    ]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date == corrected_sell_date
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "ACTIVE"


@pytest.mark.asyncio
async def test_same_day_resync_updates_asset_value_in_place(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Running sync twice in one day must not duplicate the day's AssetValue —
    the second pass updates the amount in the existing row."""
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("100"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)

    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("110"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    values = await _values_for(session, asset.id)
    today = date.today()
    today_rows = [v for v in values if v.date == today]
    assert len(today_rows) == 1
    assert today_rows[0].amount == Decimal("110")


@pytest.mark.asyncio
async def test_a_sync_value_keeps_the_reported_unit_price(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """The day's value keeps the provider's price per unit, so a chart built
    from the ledger can value each day's units at the provider's own price."""
    holding = _holding(external_id="h-1", current_value=Decimal("125"), quantity=Decimal("10"))
    holding.unit_price = Decimal("12.5")
    _MockProvider._holdings = [holding]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)

    again = _holding(external_id="h-1", current_value=Decimal("130"), quantity=Decimal("10"))
    again.unit_price = Decimal("13")
    _MockProvider._holdings = [again]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    [today] = [v for v in await _values_for(session, asset.id) if v.date == date.today()]
    assert (today.amount, today.price) == (Decimal("130"), Decimal("13"))


@pytest.mark.asyncio
async def test_a_balance_reported_as_one_unit_stores_no_unit_price(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A CDB the bank reports as quantity 1 is a balance, not one share: a
    price equal to the balance would make every deposit read as return."""
    _MockProvider._holdings = [
        _holding(
            external_id="cdb",
            current_value=Decimal("1500"),
            quantity=Decimal("1"),
            metadata={"status": "ACTIVE", "type": "FIXED_INCOME"},
        )
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    [asset] = await _assets_for(session, test_user)
    [today] = [v for v in await _values_for(session, asset.id) if v.date == app_today()]
    assert (today.amount, today.price) == (Decimal("1500"), None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"metadata": {"status": "ACTIVE", "type": "ETF"}},
        {"ticker": "IVVB11"},
        {"asset_type": "stock"},
    ],
)
async def test_one_exchange_traded_unit_keeps_its_unit_price(
    session: AsyncSession, test_user: User, mock_connection: BankConnection, fields: dict
):
    """One share of an ETF is a real share count, so its price is kept."""
    holding = _holding(
        external_id="etf",
        current_value=Decimal("320"),
        quantity=Decimal("1"),
        metadata=fields.get("metadata", {"status": "ACTIVE"}),
    )
    holding.ticker = fields.get("ticker")
    holding.asset_type = fields.get("asset_type")
    _MockProvider._holdings = [holding]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    [asset] = await _assets_for(session, test_user)
    [today] = [v for v in await _values_for(session, asset.id) if v.date == app_today()]
    assert (today.amount, today.price) == (Decimal("320"), Decimal("320"))


@pytest.mark.asyncio
async def test_sparse_fields_are_preserved_on_later_sync(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Pluggy returns purchase_price/purchase_date/units on some syncs and
    null on others. Earlier non-null values must not be clobbered by later
    nulls — otherwise the user loses provenance data permanently."""
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("500"),
            purchase_price=Decimal("450"),
            quantity=Decimal("10"),
            purchase_date=date.today() - timedelta(days=100),
        )
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    assert asset.purchase_price == Decimal("450")
    assert asset.units == Decimal("10")

    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("520"),
            purchase_price=None,
            quantity=None,
            purchase_date=None,
        )
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.purchase_price == Decimal("450")
    assert asset.units == Decimal("10")


@pytest.mark.asyncio
async def test_historical_seed_is_idempotent(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Historical seed at purchase_date should be inserted exactly once —
    running sync 3× still leaves a single row at that date."""
    purchase = date.today() - timedelta(days=60)
    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("1000"),
            purchase_price=Decimal("900"),
            purchase_date=purchase,
        )
    ]

    assert mock_connection.credentials is not None
    for _ in range(3):
        await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
        await session.commit()

    [asset] = await _assets_for(session, test_user)
    purchase_rows = [v for v in await _values_for(session, asset.id) if v.date == purchase]
    assert len(purchase_rows) == 1
    assert purchase_rows[0].amount == Decimal("900")


@pytest.mark.asyncio
async def test_historical_seed_respects_prior_manual_value(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """If a manual AssetValue already exists at purchase_date, the seed must
    not overwrite it. Users' numbers always win over provider defaults."""
    purchase = date.today() - timedelta(days=60)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=mock_connection.id,
        source="mock",
        external_id="h-1",
        name="CDB NU",
        type="investment",
        currency="BRL",
    )
    session.add(asset)
    session.add(
        AssetValue(
            asset_id=asset.id,
            amount=Decimal("777"),
            date=purchase,
            source="manual",
        )
    )
    await session.commit()

    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("1000"),
            purchase_price=Decimal("900"),
            purchase_date=purchase,
        )
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    rows = [v for v in await _values_for(session, asset.id) if v.date == purchase]
    assert len(rows) == 1
    assert rows[0].amount == Decimal("777")
    assert rows[0].source == "manual"


@pytest.mark.asyncio
async def test_disappeared_holding_gets_archived(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """If a previously-synced holding is no longer in the provider response
    at all (e.g. broker removed it), archive the Asset so it stops cluttering
    the UI — but don't delete it, history matters."""
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500")),
        _holding(external_id="h-2", current_value=Decimal("200")),
    ]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    # Only h-1 comes back on the next sync. h-2 must be archived.
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("510"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    assert assets["h-1"].is_archived is False
    assert assets["h-2"].is_archived is True


@pytest.mark.asyncio
async def test_disappeared_holding_keeps_the_months_it_was_held(
    session: AsyncSession, test_user: User, test_workspace, mock_connection: BankConnection
):
    """Archiving a vanished holding must not rewrite the past (#2279).

    The sync dates the sale on the day it stops seeing the holding, so the
    portfolio trend and the net worth report keep its earlier months.
    """
    today = app_today()
    start = today - timedelta(days=10)
    _MockProvider._holdings = [
        _holding(
            external_id="h-1", current_value=Decimal("500"),
            purchase_date=today - timedelta(days=5),
        ),
        _holding(
            external_id="h-2", current_value=Decimal("200"),
            purchase_price=Decimal("200"), purchase_date=start,
        ),
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("510"))]
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    gone = assets["h-2"]
    assert gone.is_archived is True
    assert gone.sell_date == today

    trend = await get_portfolio_trend(
        session, test_workspace.id, test_user.id, primary_currency="BRL"
    )
    assert str(gone.id) in {a["id"] for a in trend["assets"]}
    assert trend["total"] == 510.0
    past = [row for row in trend["trend"] if str(row["date"]) == start.isoformat()]
    assert past and past[0][str(gone.id)] == 200.0

    current, _ = await get_asset_values_at(
        session, test_workspace.id, by_workspace=True
    )
    assert current == {"BRL": 510.0}
    then, _ = await get_asset_values_at(
        session, test_workspace.id, as_of_date=start, by_workspace=True
    )
    assert then == {"BRL": 200.0}

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, currency="BRL",
        interval="daily", start_date=start, end_date=today,
    )
    by_day = {point.date: point for point in report.trend}
    assert by_day[start.isoformat()].breakdowns["assets"] == 200.0
    assert by_day[today.isoformat()].breakdowns["assets"] == 510.0


@pytest.mark.asyncio
async def test_archive_without_sale_date_stays_out_of_history(
    session: AsyncSession, test_user: User, test_workspace, mock_connection: BankConnection
):
    """An asset archived by hand with no sale date is not counted anywhere."""
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("500"))]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    (asset,) = await _assets_for(session, test_user)
    asset.is_archived = True
    await session.commit()

    trend = await get_portfolio_trend(
        session, test_workspace.id, test_user.id, primary_currency="BRL"
    )
    assert trend["assets"] == []


@pytest.mark.asyncio
async def test_restoring_an_archived_holding_clears_only_the_sale_date_the_sync_set(
    session: AsyncSession, test_user: User, test_workspace, mock_connection: BankConnection
):
    _MockProvider._holdings = [
        _holding(external_id="h-1", current_value=Decimal("500")),
        _holding(external_id="h-2", current_value=Decimal("200")),
    ]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    user_date = app_today() - timedelta(days=3)
    assets["h-2"].sell_date = user_date
    await session.commit()

    _MockProvider._holdings = []
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    assert assets["h-1"].sell_date == app_today()

    restore = AssetUpdate(is_archived=False)
    for asset in assets.values():
        await update_asset(session, asset.id, test_workspace.id, test_user.id, restore)
        await session.refresh(asset)
        assert asset.is_archived is False

    assert assets["h-1"].sell_date is None
    assert assets["h-2"].sell_date == user_date


@pytest.mark.asyncio
async def test_disappeared_holding_keeps_a_sale_date_already_set(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("500"))]
    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    (asset,) = await _assets_for(session, test_user)
    sold_on = app_today() - timedelta(days=3)
    asset.sell_date = sold_on
    await session.commit()

    _MockProvider._holdings = []
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    await session.refresh(asset)
    assert asset.is_archived is True
    assert asset.sell_date == sold_on


@pytest.mark.asyncio
async def test_returned_holding_is_unarchived_after_reconnect(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A holding archived on unlink should become active again when reconnected."""
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("500"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    # Next sync does not include h-1 -> archived.
    _MockProvider._holdings = []

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    assert assets["h-1"].is_archived is True

    # Simulate unlink/reconnect: old connection disappears and a new one syncs.
    await session.delete(mock_connection)
    await session.commit()

    reconnected = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        provider="mock",
        external_id="item-reconnected",
        institution_name="Mock Bank",
        credentials={"item_id": "item-reconnected"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(reconnected)
    await session.commit()

    # Later sync includes h-1 again -> should unarchive.
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("525"))]

    assert reconnected.credentials is not None
    await _sync_holdings(session, test_user.id, reconnected, reconnected.credentials)
    await session.commit()

    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    assert assets["h-1"].is_archived is False
    # The sale date the sync gave it while it was gone goes with the archive.
    assert assets["h-1"].sell_date is None


@pytest.mark.asyncio
async def test_user_archived_holding_stays_archived_on_same_connection_sync(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Sync must not override a user archive decision on the same connection."""
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("500"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    assets["h-1"].is_archived = True
    await session.commit()

    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("510"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    assets = {a.external_id: a for a in await _assets_for(session, test_user)}
    assert assets["h-1"].is_archived is True


@pytest.mark.asyncio
async def test_user_moved_asset_to_custom_wallet_not_overridden(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """If the user moves a synced asset to a custom wallet, later syncs must
    not drag it back to the provider's default wallet."""
    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("500"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    [asset] = await _assets_for(session, test_user)
    default_wallet_id = asset.group_id

    # Simulate user moving to a custom wallet.
    custom_wallet = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="US Stocks",
        icon="briefcase",
        color="#000",
        position=5,
        source="manual",
    )
    session.add(custom_wallet)
    await session.commit()
    asset.group_id = custom_wallet.id
    await session.commit()

    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("520"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()
    await session.refresh(asset)

    assert asset.group_id == custom_wallet.id
    assert asset.group_id != default_wallet_id


@pytest.mark.asyncio
async def test_provider_error_is_swallowed_without_side_effects(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """/investments errors must not crash the account/transaction sync that
    just succeeded — silent failure here is intentional."""
    _MockProvider._raise = RuntimeError("provider 500")

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    # No assets, no exception.
    assert await _assets_for(session, test_user) == []


@pytest.mark.asyncio
async def test_next_day_sync_appends_new_asset_value(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """Value history accumulates: a pre-existing yesterday row must remain
    alongside today's new row."""
    yesterday = date.today() - timedelta(days=1)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=mock_connection.id,
        source="mock",
        external_id="h-1",
        name="CDB NU",
        type="investment",
        currency="BRL",
    )
    session.add(asset)
    session.add(AssetValue(asset_id=asset.id, amount=Decimal("100"), date=yesterday, source="sync"))
    await session.commit()

    _MockProvider._holdings = [_holding(external_id="h-1", current_value=Decimal("105"))]

    assert mock_connection.credentials is not None
    await _sync_holdings(session, test_user.id, mock_connection, mock_connection.credentials)
    await session.commit()

    rows = await _values_for(session, asset.id)
    assert len(rows) == 2
    assert rows[0].date == yesterday and rows[0].amount == Decimal("100")
    assert rows[1].date == date.today() and rows[1].amount == Decimal("105")


@pytest.mark.asyncio
async def test_provider_value_date_reaches_the_asset_and_follows_each_sync(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A provider can keep serving a frozen balance while the sync writes a
    fresh value row dated today. The provider's own value date is what exposes
    that, so it must reach the API, move with each payload, and clear when the
    provider stops reporting one.
    """
    assert mock_connection.credentials is not None
    frozen = date(2026, 3, 17)
    _MockProvider._holdings = [_holding(value_date=frozen)]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()

    (asset,) = await _assets_for(session, test_user)
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.provider_value_date == frozen
    # The Securo marker sits next to the provider blob, not in place of it.
    assert asset.external_metadata is not None
    assert asset.external_metadata["status"] == "ACTIVE"

    _MockProvider._holdings = [_holding(value_date=date(2026, 3, 18))]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.provider_value_date == date(2026, 3, 18)

    _MockProvider._holdings = [_holding()]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.provider_value_date is None


@pytest.mark.asyncio
async def test_provider_cannot_write_the_reserved_value_date_marker(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """The marker belongs to Securo, so a payload that sends the reserved key
    without reporting a value date is not taken at its word."""
    assert mock_connection.credentials is not None
    _MockProvider._holdings = [
        _holding(
            metadata={
                "status": "ACTIVE",
                PROVIDER_VALUE_DATE_METADATA_KEY: "2026-01-01",
            }
        )
    ]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()

    (asset,) = await _assets_for(session, test_user)
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.provider_value_date is None
    assert asset.external_metadata is not None
    assert PROVIDER_VALUE_DATE_METADATA_KEY not in asset.external_metadata
    # The rest of the provider blob is kept as it came.
    assert asset.external_metadata["status"] == "ACTIVE"


@pytest.mark.asyncio
async def test_withdrawal_drops_the_reserved_value_date_from_the_payload(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A closed position carries no provider date: the withdrawal payload goes
    through the same strip as the active one, so a smuggled key cannot date the
    last valuation of a holding the provider has just closed."""
    assert mock_connection.credentials is not None
    _MockProvider._holdings = [
        _holding(external_id="h-1", value_date=date(2026, 3, 17))
    ]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()
    (asset,) = await _assets_for(session, test_user)

    _MockProvider._holdings = [
        _holding(
            external_id="h-1",
            current_value=Decimal("0"),
            is_withdrawn=True,
            metadata={
                "status": "TOTAL_WITHDRAWAL",
                PROVIDER_VALUE_DATE_METADATA_KEY: "2026-01-01",
            },
        )
    ]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()
    await session.refresh(asset)

    assert asset.sell_date is not None
    assert asset.external_metadata is not None
    assert PROVIDER_VALUE_DATE_METADATA_KEY not in asset.external_metadata
    assert asset.external_metadata["status"] == "TOTAL_WITHDRAWAL"
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.provider_value_date is None


@pytest.mark.asyncio
async def test_manual_valuation_on_a_synced_asset_hides_the_provider_date(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """The warning is about the provider's figure. Once a manual valuation is
    the one on screen, pointing at the connection describes another number.
    """
    assert mock_connection.credentials is not None
    frozen = date(2026, 3, 17)
    _MockProvider._holdings = [_holding(value_date=frozen)]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    await session.commit()

    (asset,) = await _assets_for(session, test_user)
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.provider_value_date == frozen

    # The sync ran yesterday; the user values the holding by hand today. A
    # valuation dated after today would not be on screen yet (#646).
    for value in await _values_for(session, asset.id):
        if value.source == "sync":
            value.date = app_today() - timedelta(days=1)
    await session.commit()
    await add_asset_value(
        session,
        asset.id,
        asset.workspace_id,
        AssetValueCreate(amount=Decimal("1200.00"), date=app_today()),
    )

    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.current_value == 1200.0
    assert read.provider_value_date is None


@pytest.mark.asyncio
async def test_market_priced_holding_keeps_the_provider_date_until_it_has_a_quote(
    session: AsyncSession, test_user: User, mock_connection: BankConnection
):
    """A market-priced holding shows units times its quote once there is one;
    before that the sync's amount is what the row displays, so the date that
    describes it stays.
    """
    assert mock_connection.credentials is not None
    frozen = date(2026, 3, 17)
    _MockProvider._holdings = [_holding(value_date=frozen)]
    await _sync_holdings(
        session, test_user.id, mock_connection, mock_connection.credentials
    )
    asset = (await _assets_for(session, test_user))[0]
    asset.valuation_method = "market_price"
    asset.units = Decimal("100")
    await session.commit()

    # No cached quote yet: the displayed value is still the provider's amount.
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.current_value == 1000.0
    assert read.provider_value_date == frozen

    # With a quote, the row shows units times that quote instead.
    asset.last_price = Decimal("12")
    await session.commit()
    read = await get_asset(session, asset.id, asset.workspace_id)
    assert read is not None
    assert read.current_value == 1200.0
    assert read.provider_value_date is None
