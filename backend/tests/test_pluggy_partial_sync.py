"""Pluggy items that finish with only part of their data (issue #2481).

An Open Finance item can end UPDATED with executionStatus PARTIAL_SUCCESS:
``statusDetail`` marks transactions and credit cards ``isUpdated: false``
with warning 004 (the monthly Open Finance limit). The sync must say so on
the connection, keep its window open for the accounts left out, and clear
the warning once a later sync brings the history.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.notification import Notification
from app.models.transaction import Transaction
from app.providers.base import AccountData, TransactionData
from app.providers.pluggy import PartialProducts, PluggyProvider, _partial_products
from app.services.connection_service import sync_connection

pytestmark = pytest.mark.asyncio


def _status(updated: bool, *codes: str) -> dict:
    return {
        "isUpdated": updated,
        "lastUpdatedAt": "2026-12-01T10:00:00.000Z",
        "warnings": [
            {"code": code, "message": "Limite mensal atingido", "providerMessage": "x"}
            for code in codes
        ],
    }


PARTIAL_ITEM = {
    "id": "item-1",
    "status": "UPDATED",
    "executionStatus": "PARTIAL_SUCCESS",
    "connector": {"id": 612, "name": "Nubank"},
    "statusDetail": {
        "accounts": _status(True),
        "creditCards": _status(False, "004", "CC_007"),
        "transactions": _status(False, "004"),
        "investments": None,
        "identity": _status(True),
    },
}


def _response(body: dict) -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value=body)
    return response


def _client(item: dict, accounts: list[dict]) -> MagicMock:
    async def get(url, **_kw):
        return _response(item if "/items/" in url else {"results": accounts})

    client = MagicMock()
    client.get = AsyncMock(side_effect=get)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


RAW_ACCOUNTS = [
    {"id": "nu-checking", "type": "BANK", "subtype": "CHECKING_ACCOUNT", "name": "Conta", "balance": 10, "currencyCode": "BRL"},
    {"id": "nu-card", "type": "CREDIT", "subtype": "CREDIT_CARD", "name": "Cartão", "balance": 0, "currencyCode": "BRL"},
]


async def _get_accounts(item: dict) -> PluggyProvider:
    provider = PluggyProvider()
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=_client(item, RAW_ACCOUNTS)), patch(
        "app.providers.pluggy._annotate_institutions", new=AsyncMock()
    ):
        await provider.get_accounts({"item_id": "item-1", "connector_id": "612"})
    return provider


async def test_pluggy_reads_what_a_partial_item_left_out():
    provider = await _get_accounts(PARTIAL_ITEM)
    assert provider.partial_products == PartialProducts(
        frozenset({"transactions", "creditCards"}), ("004", "CC_007")
    )
    # Transactions were not updated, so every account came back short.
    assert provider.incomplete_account_ids == {"nu-checking", "nu-card"}


async def test_only_cards_are_short_when_only_card_data_was_left_out():
    item = {
        **PARTIAL_ITEM,
        "statusDetail": {"creditCards": _status(False, "CC_007"), "transactions": _status(True)},
    }
    provider = await _get_accounts(item)
    assert provider.incomplete_account_ids == {"nu-card"}
    assert provider.partial_products is not None
    assert provider.partial_products.warning_codes == ("CC_007",)


async def test_an_item_that_updated_everything_is_not_partial():
    item = {**PARTIAL_ITEM, "executionStatus": "SUCCESS", "statusDetail": None}
    provider = await _get_accounts(item)
    assert provider.partial_products is None
    assert provider.incomplete_account_ids == set()
    assert _partial_products({"statusDetail": {"transactions": _status(True)}}) is None


async def test_an_item_that_could_not_be_read_is_unknown_not_complete():
    provider = PluggyProvider()

    async def get(url, **_kw):
        if "/items/" in url:
            raise TimeoutError("item read timed out")
        return _response({"results": RAW_ACCOUNTS})

    client = MagicMock()
    client.get = AsyncMock(side_effect=get)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client), patch(
        "app.providers.pluggy._annotate_institutions", new=AsyncMock()
    ):
        await provider.get_accounts({"item_id": "item-1", "connector_id": "612"})
    assert provider.item_status_unknown is True
    assert provider.partial_products is None

    # A later fetch by the same provider that reads the item clears it again.
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch(
        "app.providers.pluggy.httpx.AsyncClient", return_value=_client(PARTIAL_ITEM, RAW_ACCOUNTS)
    ), patch("app.providers.pluggy._annotate_institutions", new=AsyncMock()):
        await provider.get_accounts({"item_id": "item-1", "connector_id": "612"})
    assert provider.item_status_unknown is False


# --- The sync ----------------------------------------------------------------


def _account_data() -> AccountData:
    return AccountData(
        external_id="nu-checking",
        name="Conta",
        type="checking",
        balance=Decimal("10.00"),
        currency="BRL",
    )


def _mock_provider(
    *,
    partial: PartialProducts | None,
    transactions: list[TransactionData],
    calls: list,
    item_status_unknown: bool = False,
) -> AsyncMock:
    provider = AsyncMock()
    provider.name = "pluggy"
    provider.rereads_by_date = False
    provider.partial_products = partial
    provider.item_status_unknown = item_status_unknown
    provider.incomplete_account_ids = {"nu-checking"} if partial else set()
    provider.refresh_credentials = AsyncMock(return_value={"item_id": "item-1"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_accounts = AsyncMock(return_value=[_account_data()])
    provider.get_bills = AsyncMock(return_value=[])

    async def get_transactions(_creds, _acc_id, since=None, **_kw):
        calls.append(since)
        return list(transactions)

    provider.get_transactions = AsyncMock(side_effect=get_transactions)
    return provider


async def _reload(session: AsyncSession, conn_id: uuid.UUID) -> BankConnection:
    conn = await session.get(BankConnection, conn_id)
    assert conn is not None
    await session.refresh(conn)
    return conn


async def _sync(session: AsyncSession, conn: BankConnection, workspace_id, user_id, provider) -> None:
    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, workspace_id, user_id)


def _aware(value: datetime) -> datetime:
    # SQLite hands timestamps back without their zone; they are stored in UTC.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _open_notifications(session: AsyncSession) -> list[Notification]:
    return list(
        (
            await session.execute(
                select(Notification).where(
                    Notification.kind == "connection_error",
                    Notification.resolved_at.is_(None),
                )
            )
        ).scalars()
    )


async def test_a_partial_sync_is_told_and_the_next_full_one_brings_the_history(
    session: AsyncSession, test_user, test_workspace
):
    last_sync = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-1",
        institution_name="Nubank",
        credentials={"item_id": "item-1"},
        status="active",
        last_sync_at=last_sync,
        created_at=last_sync,
    )
    session.add(conn)
    session.add(
        Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn.id,
            external_id="nu-checking",
            name="Conta",
            type="checking",
            balance=Decimal("10.00"),
            currency="BRL",
        )
    )
    await session.commit()
    conn_id = conn.id

    # 1) Pluggy left transactions out: nothing comes, and the sync says why.
    calls: list = []
    partial = PartialProducts(frozenset({"transactions", "creditCards"}), ("004", "CC_007"))
    await _sync(session, conn, test_workspace.id, test_user.id, _mock_provider(partial=partial, transactions=[], calls=calls))
    conn = await _reload(session, conn_id)
    assert conn.status == "active"
    assert conn.last_sync_failure is not None
    assert conn.last_sync_failure["code"] == "partial_sync"
    assert conn.last_sync_failure["detail"] == "004,CC_007"
    assert (conn.settings or {})["partial_sync_pending"]["code"] == "partial_sync"
    # The window stays where it was, so the history is asked for again.
    assert conn.last_sync_at is not None and _aware(conn.last_sync_at) == last_sync
    [told] = await _open_notifications(session)
    assert told.data["code"] == "partial_sync"
    assert told.data["connection_id"] == str(conn_id)

    # 2) Pluggy has it all now: the same window brings the older rows.
    older = TransactionData(
        external_id="tx-nov-25",
        description="MERCADO",
        amount=Decimal("42.10"),
        date=date(2026, 11, 25),
        type="debit",
        currency="BRL",
        status="posted",
    )
    calls_after: list = []
    await _sync(session, conn, test_workspace.id, test_user.id, _mock_provider(partial=None, transactions=[older], calls=calls_after))
    assert calls_after == [last_sync.date() - timedelta(days=14)]
    conn = await _reload(session, conn_id)
    assert conn.last_sync_failure is None
    assert "partial_sync_pending" not in (conn.settings or {})
    assert conn.last_sync_at is not None and _aware(conn.last_sync_at) > last_sync
    assert await _open_notifications(session) == []
    rows = (
        await session.execute(select(Transaction).where(Transaction.external_id == "tx-nov-25"))
    ).scalars().all()
    assert len(rows) == 1


async def _partial_connection(session: AsyncSession, test_user, test_workspace, last_sync):
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-1",
        institution_name="Nubank",
        credentials={"item_id": "item-1"},
        status="active",
        last_sync_at=last_sync,
        created_at=last_sync,
        settings={
            "last_sync_failure": {
                "code": "partial_sync",
                "detail": "004",
                "at": "2026-11-20T12:00:00+00:00",
            },
            "partial_sync_pending": {
                "code": "partial_sync",
                "detail": "004",
                "at": "2026-11-20T12:00:00+00:00",
            },
        },
    )
    session.add(conn)
    session.add(
        Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn.id,
            external_id="nu-checking",
            name="Conta",
            type="checking",
            balance=Decimal("10.00"),
            currency="BRL",
        )
    )
    await session.commit()
    return conn


async def test_an_unreadable_item_keeps_the_window_and_warning_of_a_partial_sync(
    session: AsyncSession, test_user, test_workspace
):
    last_sync = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    conn = await _partial_connection(session, test_user, test_workspace, last_sync)
    conn_id = conn.id

    provider = _mock_provider(partial=None, transactions=[], calls=[], item_status_unknown=True)
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    conn = await _reload(session, conn_id)
    assert conn.last_sync_failure is not None
    assert conn.last_sync_failure["code"] == "partial_sync"
    assert conn.last_sync_failure["detail"] == "004"
    assert conn.last_sync_at is not None and _aware(conn.last_sync_at) == last_sync


async def test_a_provider_error_in_between_does_not_erase_the_partial_sync(
    session: AsyncSession, test_user, test_workspace
):
    last_sync = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    conn = await _partial_connection(session, test_user, test_workspace, last_sync)
    # A failed sync after the partial one replaced the failure shown.
    conn.settings = {
        **conn.settings,
        "last_sync_failure": {"code": "provider_error", "detail": None, "at": "2026-11-21T12:00:00+00:00"},
    }
    await session.commit()
    conn_id = conn.id

    provider = _mock_provider(partial=None, transactions=[], calls=[], item_status_unknown=True)
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    conn = await _reload(session, conn_id)
    assert conn.last_sync_failure is not None
    assert conn.last_sync_failure["code"] == "partial_sync"
    assert conn.last_sync_at is not None and _aware(conn.last_sync_at) == last_sync


async def test_an_unreadable_item_with_no_accounts_keeps_the_window(
    session: AsyncSession, test_user, test_workspace
):
    last_sync = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    conn = await _partial_connection(session, test_user, test_workspace, last_sync)
    conn_id = conn.id

    provider = _mock_provider(partial=None, transactions=[], calls=[], item_status_unknown=True)
    provider.get_accounts = AsyncMock(return_value=[])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    conn = await _reload(session, conn_id)
    assert conn.last_sync_at is not None and _aware(conn.last_sync_at) == last_sync
    assert (conn.settings or {})["partial_sync_pending"]["code"] == "partial_sync"


async def test_an_unreadable_item_without_a_partial_sync_moves_on(
    session: AsyncSession, test_user, test_workspace
):
    last_sync = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    conn = await _partial_connection(session, test_user, test_workspace, last_sync)
    conn.settings = {}
    await session.commit()
    conn_id = conn.id

    provider = _mock_provider(partial=None, transactions=[], calls=[], item_status_unknown=True)
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    conn = await _reload(session, conn_id)
    assert conn.last_sync_failure is None
    assert conn.last_sync_at is not None and _aware(conn.last_sync_at) > last_sync


@pytest.mark.parametrize(
    ("status", "told"), [("active", "partial_sync"), ("expired", "consent_expired")]
)
async def test_an_expired_consent_outranks_a_partial_sync(status, told):
    from app.services.notification_service import _connection_problem

    conn = BankConnection(
        provider="pluggy",
        status=status,
        settings={"last_sync_failure": {"code": "partial_sync", "detail": "004", "at": "2026-12-01T10:00:00+00:00"}},
    )
    assert _connection_problem(conn) == told
