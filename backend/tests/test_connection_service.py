import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.account_connection_link import AccountConnectionLink
from app.models.account_reserved_balance import AccountReservedBalance
from app.models.asset import Asset
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.import_log import ImportLog
from app.models.institution import Institution
from app.models.transaction import USER_EDITED_KEY, Transaction
from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
from app.providers.base import (
    AccountData,
    BillData,
    ConnectionData,
    ConnectTokenData,
    HoldingData,
    ProviderRateLimited,
    ProviderUserActionRequired,
    ReservedBalanceData,
    TransactionData,
)
from app.providers.enable_banking import (
    EnableBankingProvider,
    _repeat_external_id,
    _txn_fingerprint,
    strip_card_hold_stamp,
)
from app.services.text_similarity import token_overlap
from app.services.connection_service import (
    _find_existing_connected_account,
    PREVIOUS_VERSIONS_KEY,
    _eb_scored_pair,
    _merge_sync_metadata,
    _match_pluggy_category,
    create_connect_token,
    delete_connection,
    get_connection,
    get_connections,
    handle_oauth_callback,
    sync_connection,
    update_connection_settings,
)
from app.services.rule_service import create_rule


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_connection(
    session: AsyncSession, user_id: uuid.UUID, name: str = "Test Bank",
    settings: dict | None = None,
) -> BankConnection:
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user_id, provider="test",
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        institution_name=name, credentials={"token": "fake"},
        status="active", settings=settings,
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn


async def _make_category(
    session: AsyncSession, user_id: uuid.UUID, name: str,
) -> Category:
    cat = Category(
        id=uuid.uuid4(), user_id=user_id, name=name,
        icon="tag", color="#000", is_system=False,
    )
    session.add(cat)
    await session.commit()
    await session.refresh(cat)
    return cat


# ---------------------------------------------------------------------------
# _description_similarity (pure function)
# ---------------------------------------------------------------------------


def test_description_similarity_identical():
    assert token_overlap("hello world", "hello world") == 1.0


def test_description_similarity_partial():
    score = token_overlap("hello world foo", "hello world bar")
    assert 0.0 < score < 1.0


def test_description_similarity_no_overlap():
    assert token_overlap("abc", "xyz") == 0.0


def test_merge_sync_metadata_repairs_invalid_epoch_date():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        description="Pending",
        amount=Decimal("5"),
        date=date(1970, 1, 1),
        effective_date=date(1970, 1, 1),
        type="debit",
        source="sync",
        status="pending",
    )
    txn_data = TransactionData(
        external_id="provider-id",
        description="Pending",
        amount=Decimal("5"),
        date=date(2026, 6, 27),
        type="debit",
    )

    _merge_sync_metadata(tx, txn_data)

    assert tx.date == date(2026, 6, 27)
    assert tx.effective_date == date(2026, 6, 27)


def test_merge_sync_metadata_rekey_preserves_old_raw_fields():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="old-id",
        description="Coffee",
        amount=Decimal("5"),
        date=date(2026, 6, 27),
        type="debit",
        source="sync",
        status="posted",
        raw_data={"posted": 1, "old_only": True},
    )
    txn_data = TransactionData(
        external_id="new-id",
        description="Coffee",
        amount=Decimal("5"),
        date=date(2026, 6, 27),
        type="debit",
        raw_data={"posted": 2, "new_only": True},
    )

    _merge_sync_metadata(tx, txn_data, replace_external_id=True)

    assert tx.external_id == "new-id"
    assert tx.raw_data == {
        "posted": 2, "old_only": True, "new_only": True,
        PREVIOUS_VERSIONS_KEY: [{"external_id": "old-id", "remittance": None}],
    }


def test_merge_sync_metadata_refreshes_an_enriched_provider_description():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="provider-id",
        description="Compra a Vista sem Juros MasterCard",
        original_description="Compra a Vista sem Juros MasterCard",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="pending",
        description_is_rule_managed=False,
    )
    txn_data = TransactionData(
        external_id="provider-id",
        description="IFD*LETICIA ALVES DE O",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        status="pending",
    )

    _merge_sync_metadata(tx, txn_data)

    assert tx.description == "IFD*LETICIA ALVES DE O"
    assert tx.original_description == "IFD*LETICIA ALVES DE O"


def test_merge_sync_metadata_preserves_a_manually_edited_description():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="provider-id",
        description="Jantar da Letícia",
        original_description="Compra a Vista sem Juros MasterCard",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="pending",
        description_is_rule_managed=False,
    )
    txn_data = TransactionData(
        external_id="provider-id",
        description="IFD*LETICIA ALVES DE O",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        status="pending",
    )

    _merge_sync_metadata(tx, txn_data)

    assert tx.description == "Jantar da Letícia"
    assert tx.original_description == "IFD*LETICIA ALVES DE O"


def test_merge_sync_metadata_preserves_a_rule_managed_description():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="provider-id",
        description="iFood",
        original_description="iFood",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="pending",
        description_is_rule_managed=True,
    )
    txn_data = TransactionData(
        external_id="provider-id",
        description="IFD*LETICIA ALVES DE O",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        status="pending",
    )

    _merge_sync_metadata(tx, txn_data)

    assert tx.description == "iFood"
    assert tx.original_description == "IFD*LETICIA ALVES DE O"
    assert tx.description_is_rule_managed is True


def test_merge_sync_metadata_preserves_legacy_descriptions_without_provenance():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="provider-id",
        description="Jantar da Letícia",
        original_description=None,
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="pending",
        description_is_rule_managed=False,
    )
    txn_data = TransactionData(
        external_id="provider-id",
        description="IFD*LETICIA ALVES DE O",
        amount=Decimal("118.90"),
        date=date(2026, 11, 6),
        type="debit",
        status="pending",
    )

    _merge_sync_metadata(tx, txn_data)

    assert tx.description == "Jantar da Letícia"
    assert tx.original_description == "IFD*LETICIA ALVES DE O"


def test_merge_sync_metadata_does_not_store_an_empty_provider_description():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="provider-id",
        description="Manual description",
        original_description=None,
        amount=Decimal("5"),
        date=date(2026, 6, 27),
        type="debit",
        source="sync",
        status="pending",
    )

    _merge_sync_metadata(
        tx,
        TransactionData(
            external_id="provider-id",
            description="   ",
            amount=Decimal("5"),
            date=date(2026, 6, 27),
            type="debit",
        ),
    )

    assert tx.description == "Manual description"
    assert tx.original_description is None


def test_merge_sync_metadata_ignores_empty_or_unchanged_descriptions():
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="provider-id",
        description="Coffee",
        original_description="Coffee",
        amount=Decimal("5"),
        date=date(2026, 6, 27),
        type="debit",
        source="sync",
        status="posted",
        description_is_rule_managed=False,
    )

    _merge_sync_metadata(
        tx,
        TransactionData(
            external_id="provider-id",
            description="",
            amount=Decimal("5"),
            date=date(2026, 6, 27),
            type="debit",
        ),
    )
    _merge_sync_metadata(
        tx,
        TransactionData(
            external_id="provider-id",
            description="Coffee",
            amount=Decimal("5"),
            date=date(2026, 6, 27),
            type="debit",
        ),
    )

    assert tx.description == "Coffee"
    assert tx.original_description == "Coffee"


def test_description_similarity_none():
    assert token_overlap(None, "hello") == 0.0
    assert token_overlap("hello", None) == 0.0
    assert token_overlap(None, None) == 0.0


def test_description_similarity_empty():
    assert token_overlap("", "hello") == 0.0
    assert token_overlap("hello", "") == 0.0


def test_description_similarity_case_insensitive():
    score = token_overlap("Hello World", "hello world")
    assert score == 1.0


def test_description_similarity_reads_a_cut_name_only_when_asked():
    held, booked = "BRYGGEN PARKE BERGEN NO", "BRYGGEN PARKERINGSSELSK BERGEN NO"
    assert token_overlap(held, booked) == 0.75
    assert token_overlap(held, booked, truncated=True) == 1.0
    assert token_overlap(booked, held, truncated=True) == 1.0


@pytest.mark.parametrize(
    ("held", "booked"),
    [
        ("SHOP OSLO NO", "SHOPPING OSLO NO"),  # under five letters
        ("ALPHA KAFE OSLO NO", "BETA BAKERI OSLO NO"),
        # A word the exact matches already took is not paired again.
        ("SHELL SHELLFISH OSLO NO", "SHELLFISH BERGEN NO"),
    ],
)
def test_description_similarity_cut_name_needs_the_start_of_a_word(held, booked):
    assert token_overlap(held, booked, truncated=True) == token_overlap(held, booked)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("11-27 12:30:34 Vipps*Alpha nettbutikk Oslo NO", "Vipps*Alpha nettbutikk Oslo NO"),
        ("Vipps*Alpha nettbutikk Oslo NO", "Vipps*Alpha nettbutikk Oslo NO"),
        # Only a stamp that opens the text, as the bank puts it.
        ("ALPHA 11-27 12:30:34 OSLO", "ALPHA 11-27 12:30:34 OSLO"),
        ("2026-11-27 ALPHA", "2026-11-27 ALPHA"),
    ],
)
def test_strip_card_hold_stamp(text, expected):
    assert strip_card_hold_stamp(text) == expected


# ---------------------------------------------------------------------------
# _match_pluggy_category
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_pluggy_exact(session: AsyncSession, test_user, test_workspace):
    """Exact Pluggy category match maps to the workspace's category."""
    await _make_category(session, test_user.id, "Alimentação")
    cat_id = await _match_pluggy_category(session, test_workspace.id, "Eating out")
    assert cat_id is not None


@pytest.mark.asyncio
async def test_match_pluggy_prefix(session: AsyncSession, test_user, test_workspace):
    """Pluggy category with ' - ' prefix matches via split."""
    await _make_category(session, test_user.id, "Transferências")
    cat_id = await _match_pluggy_category(session, test_workspace.id, "Transfer - PIX")
    assert cat_id is not None


@pytest.mark.asyncio
async def test_match_pluggy_no_match(session: AsyncSession, test_workspace):
    """Unknown Pluggy category returns None."""
    cat_id = await _match_pluggy_category(
        session, test_workspace.id, "Unknown Category XYZ"
    )
    assert cat_id is None


@pytest.mark.asyncio
async def test_match_pluggy_none(session: AsyncSession, test_workspace):
    """None category returns None."""
    cat_id = await _match_pluggy_category(session, test_workspace.id, None)
    assert cat_id is None


@pytest.mark.asyncio
async def test_match_pluggy_disabled_short_circuits(
    session: AsyncSession, test_user, test_workspace
):
    """When the global use_provider_categories flag is off, the matcher returns
    None even on inputs that would otherwise resolve. This is the contract
    sync_connection / handle_oauth_callback rely on to leave transactions
    uncategorized so user Rules are the only source of truth."""
    await _make_category(session, test_user.id, "Alimentação")
    # Sanity: enabled=True still matches.
    enabled_match = await _match_pluggy_category(
        session, test_workspace.id, "Eating out", enabled=True
    )
    assert enabled_match is not None

    # enabled=False short-circuits before any DB lookup.
    disabled_match = await _match_pluggy_category(
        session, test_workspace.id, "Eating out", enabled=False
    )
    assert disabled_match is None


@pytest.mark.asyncio
async def test_match_pluggy_user_has_no_category(session: AsyncSession, test_workspace):
    """Pluggy category maps but the workspace doesn't have the target category."""
    # "Eating out" maps to "Alimentação" but we don't create it
    cat_id = await _match_pluggy_category(session, test_workspace.id, "Eating out")
    assert cat_id is None


# ---------------------------------------------------------------------------
# get_connections / get_connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_connections_returns_list(session: AsyncSession, test_user, test_workspace):
    """Returns list of connections for user."""
    await _make_connection(session, test_user.id, "Bank A")
    await _make_connection(session, test_user.id, "Bank B")

    connections = await get_connections(session, test_workspace.id)
    assert len(connections) >= 2
    names = {c.institution_name for c in connections}
    assert "Bank A" in names
    assert "Bank B" in names


@pytest.mark.asyncio
async def test_get_connections_empty(session: AsyncSession, test_user, test_workspace):
    """Returns empty list when no connections."""
    connections = await get_connections(session, test_workspace.id)
    # May have connections from other fixtures; just verify it's a list
    assert isinstance(connections, list)


@pytest.mark.asyncio
async def test_get_connection_found(session: AsyncSession, test_user, test_workspace):
    """Returns a specific connection."""
    conn = await _make_connection(session, test_user.id, "Specific Bank")
    result = await get_connection(session, conn.id, test_workspace.id)
    assert result is not None
    assert result.institution_name == "Specific Bank"


@pytest.mark.asyncio
async def test_get_connection_not_found(session: AsyncSession, test_user, test_workspace):
    """Returns None for nonexistent connection."""
    result = await get_connection(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_get_connection_wrong_user(session: AsyncSession, test_user, test_workspace):
    """Returns None when connection belongs to another user."""
    conn = await _make_connection(session, test_user.id, "Other User Bank")
    result = await get_connection(session, conn.id, uuid.uuid4())
    assert result is None


# ---------------------------------------------------------------------------
# update_connection_settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_settings_new(session: AsyncSession, test_user, test_workspace):
    """Updates settings on a connection with no prior settings."""
    conn = await _make_connection(session, test_user.id, "Settings Test")

    updated = await update_connection_settings(
        session, conn.id, test_workspace.id, {"payee_source": "merchant"},
    )
    assert updated is not None
    assert updated.settings is not None
    assert updated.settings["payee_source"] == "merchant"


@pytest.mark.asyncio
async def test_update_settings_preserves_existing(session: AsyncSession, test_user, test_workspace):
    """Updates one setting without clobbering others."""
    conn = await _make_connection(
        session, test_user.id, "Preserve Test",
        settings={"payee_source": "auto", "import_pending": True},
    )

    updated = await update_connection_settings(
        session, conn.id, test_workspace.id, {"import_pending": False},
    )
    assert updated is not None
    assert updated.settings is not None
    assert updated.settings["payee_source"] == "auto"
    assert updated.settings["import_pending"] is False


@pytest.mark.asyncio
async def test_update_settings_sync_assets(session: AsyncSession, test_user, test_workspace):
    """Per-connection asset sync can be disabled without clobbering other settings."""
    conn = await _make_connection(
        session, test_user.id, "Asset Settings Test",
        settings={"payee_source": "auto", "import_pending": True},
    )

    updated = await update_connection_settings(
        session, conn.id, test_workspace.id, {"sync_assets": False},
    )
    assert updated is not None
    assert updated.settings is not None
    assert updated.settings["payee_source"] == "auto"
    assert updated.settings["import_pending"] is True
    assert updated.settings["sync_assets"] is False


@pytest.mark.asyncio
async def test_oauth_callback_respects_initial_asset_sync_opt_out(
    session: AsyncSession, test_user, test_workspace
):
    """Initial connection creation can opt out before holdings are imported."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-no-assets",
        institution_name="No Assets Bank",
        credentials={"token": "x"},
        accounts=[],
    ))
    mock_provider.get_holdings = AsyncMock(return_value=[
        HoldingData(
            external_id="holding-1", name="Provider Fund",
            currency="BRL", current_value=Decimal("1234.56"),
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock):
        connection = await handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            "code",
            "pluggy",
            sync_assets=False,
        )

    assert connection is not None
    assert connection.settings is not None
    assert connection.settings["sync_assets"] is False
    mock_provider.get_holdings.assert_not_awaited()
    assets = (await session.execute(select(Asset))).scalars().all()
    assert assets == []


@pytest.mark.asyncio
async def test_oauth_callback_respects_state_asset_sync_opt_out(
    session: AsyncSession, test_user, test_workspace
):
    """Redirect OAuth stores the initial opt-out in state before the callback."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-oauth-no-assets",
        institution_name="OAuth No Assets Bank",
        credentials={"token": "x"},
        accounts=[],
    ))
    mock_provider.get_holdings = AsyncMock(return_value=[
        HoldingData(
            external_id="holding-1", name="Provider Fund",
            currency="BRL", current_value=Decimal("1234.56"),
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.oauth_state.consume_state", new_callable=AsyncMock, return_value={
             "user_id": str(test_user.id),
             "workspace_id": str(test_workspace.id),
             "provider": "test",
             "flow_params": {
                 "country": "BR",
                 "institution_name": "OAuth No Assets Bank",
                 "sync_assets": False,
             },
         }), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock):
        connection = await handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            "code",
            state="stored-state",
        )

    assert connection is not None
    assert connection.settings is not None
    assert connection.settings["sync_assets"] is False
    assert connection.settings["flow_params"] == {
        "country": "BR",
        "institution_name": "OAuth No Assets Bank",
    }
    mock_provider.get_holdings.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_reconnect_updates_existing_connection_without_deleting_accounts(
    session: AsyncSession, test_user, test_workspace
):
    """SimpleFIN token reconnect refreshes credentials in place."""
    existing = await _make_connection(session, test_user.id, "Old SimpleFIN")
    existing.provider = "simplefin"
    existing.external_id = "old-simplefin-conn"
    existing.credentials = {"access_url_enc": "old-encrypted-url"}
    existing.status = "error"
    existing.last_sync_at = datetime.now(timezone.utc)
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=existing.id,
        external_id="existing-account",
        name="Checking",
        type="checking",
        balance=Decimal("10.00"),
        currency="USD",
    )
    session.add(account)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="new-simplefin-conn",
        institution_name="New SimpleFIN Bank",
        credentials={"access_url_enc": "new-encrypted-url"},
        accounts=[],
    ))

    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        reconnected = await handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            "fresh-setup-token",
            provider_name="simplefin",
            reconnect_connection_id=existing.id,
        )

    assert reconnected.id == existing.id
    assert reconnected.external_id == "new-simplefin-conn"
    assert reconnected.institution_name == "New SimpleFIN Bank"
    assert reconnected.credentials == {"access_url_enc": "new-encrypted-url"}
    assert reconnected.status == "active"
    assert reconnected.last_sync_at is None
    remaining_accounts = (
        await session.execute(select(Account).where(Account.connection_id == existing.id))
    ).scalars().all()
    assert [a.external_id for a in remaining_accounts] == ["existing-account"]
    mock_provider.handle_oauth_callback.assert_awaited_once_with("fresh-setup-token")


# ---------------------------------------------------------------------------
# handle_oauth_callback: a second consent re-uses the connection (#1224)
# ---------------------------------------------------------------------------


def _linked_account(
    session: AsyncSession, user_id, workspace_id, connection: BankConnection,
    external_id: str, stable_external_id: str | None, name: str = "Giro",
) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id,
        connection_id=connection.id, external_id=external_id,
        stable_external_id=stable_external_id, name=name, type="checking",
        balance=Decimal("0"), currency="EUR",
    )
    session.add(account)
    return account


async def _connect_again(
    session: AsyncSession, workspace_id, user_id, connection_data: ConnectionData,
) -> BankConnection:
    """Run the callback of a fresh Enable Banking consent."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=connection_data)
    mock_provider.get_transactions = AsyncMock(return_value=[])
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        return await handle_oauth_callback(
            session, workspace_id, user_id, "auth-code", "enable_banking"
        )


@pytest.mark.asyncio
async def test_handle_oauth_callback_reuses_the_connection_holding_the_same_account(
    session: AsyncSession, test_user, test_workspace,
):
    """#1224: connecting again re-authorises the connection already holding the bank.

    The user closed one account at the bank, opened another and connected DKB
    again from the Accounts page. Enable Banking scopes an account's `uid` to
    one session, so the unchanged checking account that anchors the consent
    comes back under a new uid; the identification hash names the same real
    account. Nothing matched on the old connect path, so it created a second
    connection and a second row for the anchor and its siblings.
    """
    conn = await _make_connection(session, test_user.id, "DKB")
    conn.provider = "enable_banking"
    conn.workspace_id = test_workspace.id
    conn.external_id = "old-session"
    conn.credentials = {"session_id_enc": "old"}
    conn.last_sync_at = datetime.now(timezone.utc)
    checking = _linked_account(
        session, test_user.id, test_workspace.id, conn, "uid-old", "hash-checking",
    )
    retired = _linked_account(
        session, test_user.id, test_workspace.id, conn, "uid-retired", "hash-retired",
        name="Money market",
    )
    await session.commit()

    reconnected = await _connect_again(
        session, test_workspace.id, test_user.id,
        ConnectionData(
            external_id="new-session",
            institution_name="DKB",
            credentials={"session_id_enc": "new"},
            accounts=[
                AccountData(
                    external_id="uid-new", name="Giro", type="checking",
                    balance=Decimal("12"), currency="EUR",
                    stable_external_id="hash-checking",
                ),
                AccountData(
                    external_id="uid-market", name="Money market", type="savings",
                    balance=Decimal("0"), currency="EUR",
                    stable_external_id="hash-market-new",
                ),
            ],
        ),
    )

    assert reconnected.id == conn.id
    assert reconnected.external_id == "new-session"
    assert reconnected.credentials == {"session_id_enc": "new"}
    assert reconnected.status == "active"
    # The next sync reconciles the accounts against the new session's ids.
    assert reconnected.last_sync_at is None
    connections = (await session.execute(select(BankConnection))).scalars().all()
    assert [c.id for c in connections] == [conn.id]
    rows = (await session.execute(select(Account).order_by(Account.name))).scalars().all()
    assert [a.id for a in rows] == [checking.id, retired.id]


@pytest.mark.asyncio
async def test_rebind_rekeys_fingerprinted_entries_to_the_new_uid(
    session: AsyncSession, test_user, test_workspace,
):
    """#2193: a reauthorised account keeps matching its entries without a reference.

    Such an entry is keyed by a fingerprint of the account uid, and the uid
    changes on every reauthorisation. Unless the held rows move to the new
    uid's id, the first sync after the reconnect inserts them all again.
    """
    conn = await _make_connection(session, test_user.id, "Trade Republic")
    conn.provider = "enable_banking"
    conn.workspace_id = test_workspace.id
    account = _linked_account(
        session, test_user.id, test_workspace.id, conn, "uid-old", "hash-checking",
    )
    no_ref = {
        "booking_date": "2026-11-20",
        "transaction_amount": {"amount": "12.50", "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "remittance_information": ["Coffee"],
    }
    with_ref = {**no_ref, "entry_reference": "ref-1"}
    rows = []
    for raw, external_id in (
        (no_ref, _txn_fingerprint("uid-old", no_ref)), (with_ref, "ref-1-id"),
    ):
        tx = Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
            external_id=external_id, description="Coffee", amount=Decimal("12.50"),
            date=date(2026, 11, 20), effective_date=date(2026, 11, 20),
            type="debit", source="sync", status="posted", raw_data=raw,
        )
        session.add(tx)
        rows.append(tx)
    await session.commit()

    found = await _find_existing_connected_account(
        session, conn,
        AccountData(
            external_id="uid-new", name="Giro", type="checking",
            balance=Decimal("0"), currency="EUR", stable_external_id="hash-checking",
        ),
        None, {"uid-new"},
    )

    assert found is not None and found.id == account.id
    assert rows[0].external_id == _txn_fingerprint("uid-new", no_ref)
    assert rows[1].external_id == "ref-1-id"


@pytest.mark.asyncio
async def test_first_sync_after_reauth_keeps_an_identical_pair(
    session: AsyncSession, test_user, test_workspace,
):
    """#2193: two identical same-day entries keep their rows after a reauth.

    The second of the pair is stored under a repeat of the old uid's
    fingerprint. It has to move to the same repeat of the new one, or the
    first sync after the reconnect inserts it again.
    """
    raw = {
        "entry_reference": None, "status": "BOOK", "credit_debit_indicator": "DBIT",
        "booking_date": "2026-11-20",
        "transaction_amount": {"amount": "12.50", "currency": "EUR"},
    }
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        provider="enable_banking", external_id="sess-new",
        institution_name="Trade Republic", credentials={"token": "fake"},
        status="active",
    )
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="uid-old", stable_external_id="hash-1",
        name="Giro", type="checking", balance=Decimal("0"), currency="EUR",
    )
    old_id = _txn_fingerprint("uid-old", raw)
    held = [
        Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
            external_id=external_id, description="Transaction",
            amount=Decimal("12.50"), currency="EUR", date=date(2026, 11, 20),
            effective_date=date(2026, 11, 20), type="debit", source="sync",
            status="posted", raw_data=raw, notes=notes,
        )
        for external_id, notes in (
            (old_id, "first"), (_repeat_external_id(old_id, 1), "second"),
        )
    ]
    session.add_all([conn, account, *held])
    await session.commit()
    account_id = account.id
    expected = sorted((tx.id, tx.notes) for tx in held)

    new_id = _txn_fingerprint("uid-new", raw)
    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "fake"})
    provider.get_accounts = AsyncMock(return_value=[AccountData(
        external_id="uid-new", name="Giro", type="checking",
        balance=Decimal("-25.00"), currency="EUR", stable_external_id="hash-1",
    )])
    provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id=external_id, description="Transaction",
            amount=Decimal("12.50"), date=date(2026, 11, 20), type="debit",
            currency="EUR", status="posted", raw_data=raw,
        )
        for external_id in (new_id, _repeat_external_id(new_id, 1))
    ])
    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(Transaction.account_id == account_id)
    )).scalars().all()
    assert sorted((r.id, r.notes) for r in rows) == expected


@pytest.mark.asyncio
async def test_handle_oauth_callback_opens_a_connection_for_other_accounts(
    session: AsyncSession, test_user, test_workspace,
):
    """A login naming accounts no connection holds is a new connection."""
    conn = await _make_connection(session, test_user.id, "DKB")
    conn.provider = "enable_banking"
    conn.workspace_id = test_workspace.id
    _linked_account(
        session, test_user.id, test_workspace.id, conn, "uid-old", "hash-other",
    )
    await session.commit()

    created = await _connect_again(
        session, test_workspace.id, test_user.id,
        ConnectionData(
            external_id="other-session",
            institution_name="DKB",
            credentials={"session_id_enc": "other"},
            accounts=[
                AccountData(
                    external_id="uid-own", name="Giro", type="checking",
                    balance=Decimal("0"), currency="EUR",
                    stable_external_id="hash-own",
                ),
            ],
        ),
    )

    assert created.id != conn.id
    connections = (await session.execute(select(BankConnection))).scalars().all()
    assert len(connections) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "situation", ["two connections hold the account", "the holder is disconnected"],
)
async def test_handle_oauth_callback_does_not_guess_between_connections(
    session: AsyncSession, test_user, test_workspace, situation,
):
    """A shared hash (a joint account) or a dead connection picks nothing."""
    first = await _make_connection(session, test_user.id, "DKB")
    first.provider = "enable_banking"
    first.workspace_id = test_workspace.id
    _linked_account(
        session, test_user.id, test_workspace.id, first, "uid-joint", "hash-joint",
    )
    if situation == "two connections hold the account":
        second = await _make_connection(session, test_user.id, "DKB")
        second.provider = "enable_banking"
        second.workspace_id = test_workspace.id
        _linked_account(
            session, test_user.id, test_workspace.id, second, "uid-joint-2", "hash-joint",
        )
    else:
        first.status = "disconnected"
    await session.commit()

    created = await _connect_again(
        session, test_workspace.id, test_user.id,
        ConnectionData(
            external_id="third-session",
            institution_name="DKB",
            credentials={"session_id_enc": "third"},
            accounts=[
                AccountData(
                    external_id="uid-joint-3", name="Giro", type="checking",
                    balance=Decimal("0"), currency="EUR",
                    stable_external_id="hash-joint",
                ),
            ],
        ),
    )

    assert created.id != first.id
    connections = (await session.execute(select(BankConnection))).scalars().all()
    expected_connections = 3 if situation == "two connections hold the account" else 2
    assert len(connections) == expected_connections


@pytest.mark.asyncio
async def test_token_reconnect_rejects_provider_mismatch(
    session: AsyncSession, test_user, test_workspace
):
    existing = await _make_connection(session, test_user.id, "SimpleFIN")
    existing.provider = "simplefin"
    existing.status = "error"
    await session.commit()

    with pytest.raises(ValueError, match="provider does not match"):
        await handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            "fresh-setup-token",
            provider_name="pluggy",
            reconnect_connection_id=existing.id,
        )


@pytest.mark.asyncio
async def test_update_settings_ignores_none(session: AsyncSession, test_user, test_workspace):
    """None values in settings_update are not written."""
    conn = await _make_connection(
        session, test_user.id, "None Test",
        settings={"payee_source": "auto"},
    )
    updated = await update_connection_settings(
        session, conn.id, test_workspace.id, {"payee_source": None},
    )
    assert updated is not None
    assert updated.settings is not None
    assert updated.settings["payee_source"] == "auto"


@pytest.mark.asyncio
async def test_update_settings_not_found(session: AsyncSession, test_user, test_workspace):
    """Returns None when connection not found."""
    result = await update_connection_settings(
        session, uuid.uuid4(), test_workspace.id, {"payee_source": "auto"},
    )
    assert result is None


# ---------------------------------------------------------------------------
# delete_connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_connection_found(session: AsyncSession, test_user, test_workspace):
    """Deletes an existing connection."""
    conn = await _make_connection(session, test_user.id, "To Delete")
    result = await delete_connection(session, conn.id, test_workspace.id)
    assert result is True

    assert await get_connection(session, conn.id, test_workspace.id) is None


@pytest.mark.asyncio
async def test_delete_connection_not_found(session: AsyncSession, test_user, test_workspace):
    """Returns False for nonexistent connection."""
    result = await delete_connection(session, uuid.uuid4(), test_workspace.id)
    assert result is False


@pytest.mark.asyncio
async def test_delete_connection_archives_linked_assets(session: AsyncSession, test_user, test_workspace):
    """Deleting a connection archives linked assets before removing the connection."""
    from app.models.asset import Asset

    conn = await _make_connection(session, test_user.id, "Asset Bank")
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Synced ETF",
        type="etf",
        currency="BRL",
        source="pluggy",
        external_id="asset-ext-1",
        connection_id=conn.id,
        is_archived=False,
    )
    session.add(asset)
    await session.commit()

    result = await delete_connection(session, conn.id, test_workspace.id)
    assert result is True

    refreshed = (await session.execute(select(Asset).where(Asset.id == asset.id))).scalar_one()
    assert refreshed.is_archived is True


@pytest.mark.asyncio
async def test_delete_connection_deletes_orphan_payees(session: AsyncSession, test_user, test_workspace):
    """Unlink should remove payees that become orphaned after tx deletion."""
    from app.models.account import Account
    from app.models.payee import Payee

    conn = await _make_connection(session, test_user.id, "Cleanup Bank")
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=conn.id,
        name="Connected Account",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    payee = Payee(id=uuid.uuid4(), user_id=test_user.id, name="Ghost Payee")
    session.add_all([account, payee])
    await session.flush()

    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=account.id,
            description="Synced tx",
            amount=Decimal("10"),
            date=date.today(),
            type="debit",
            source="sync",
            payee_id=payee.id,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    assert await delete_connection(session, conn.id, test_workspace.id) is True

    refreshed = (await session.execute(select(Payee).where(Payee.id == payee.id))).scalar_one_or_none()
    assert refreshed is None


@pytest.mark.asyncio
async def test_delete_connection_keeps_a_payee_a_bill_expects(session: AsyncSession, test_user, test_workspace):
    """A payee a recurring bill expects stays, or the bill would silently lose it."""
    from app.models.account import Account
    from app.models.payee import Payee
    from app.models.recurring_transaction import RecurringTransaction

    conn = await _make_connection(session, test_user.id, "Bill Bank")
    synced = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id, name="Connected Account",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    manual = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Wallet",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    payee = Payee(id=uuid.uuid4(), user_id=test_user.id, name="Expected Utility")
    session.add_all([synced, manual, payee])
    await session.flush()
    bill = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=manual.id,
        description="Synthetic utility", amount=Decimal("100"), currency="BRL", type="debit",
        frequency="monthly", start_date=date(2026, 1, 10), next_occurrence=date(2026, 1, 10),
        payee_id=payee.id,
    )
    session.add_all([bill, Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=synced.id, description="Synced tx",
        amount=Decimal("10"), date=date.today(), type="debit", source="sync", payee_id=payee.id,
        created_at=datetime.now(timezone.utc),
    )])
    await session.commit()

    assert await delete_connection(session, conn.id, test_workspace.id) is True

    assert (await session.execute(select(Payee).where(Payee.id == payee.id))).scalar_one_or_none() is not None
    await session.refresh(bill)
    assert bill.payee_id == payee.id


@pytest.mark.asyncio
async def test_delete_connection_keeps_payees_with_external_mappings(session: AsyncSession, test_user, test_workspace):
    """Unlink should not remove payees that still have external mappings."""
    from app.models.account import Account
    from app.models.payee import Payee, PayeeMapping

    conn = await _make_connection(session, test_user.id, "Mapped Bank")
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=conn.id,
        name="Connected Account",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    payee = Payee(id=uuid.uuid4(), user_id=test_user.id, name="Mapped Payee")
    session.add_all([account, payee])
    await session.flush()

    session.add_all(
        [
            PayeeMapping(id=payee.id, user_id=test_user.id, target_id=payee.id),
            PayeeMapping(id=uuid.uuid4(), user_id=test_user.id, target_id=payee.id),
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                account_id=account.id,
                description="Synced tx",
                amount=Decimal("15"),
                date=date.today(),
                type="debit",
                source="sync",
                payee_id=payee.id,
                created_at=datetime.now(timezone.utc),
            ),
        ]
    )
    await session.commit()

    assert await delete_connection(session, conn.id, test_workspace.id) is True

    refreshed = (await session.execute(select(Payee).where(Payee.id == payee.id))).scalar_one_or_none()
    assert refreshed is not None


async def _connected_payee(session: AsyncSession, user_id, name: str):
    """A connection whose only account holds one synced row naming a payee
    that nothing else references."""
    from app.models.payee import Payee

    conn = await _make_connection(session, user_id, f"{name} Bank")
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        connection_id=conn.id,
        name="Connected Account",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    payee = Payee(id=uuid.uuid4(), user_id=user_id, name=name)
    session.add_all([account, payee])
    await session.flush()
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            account_id=account.id,
            description="Synced tx",
            amount=Decimal("10"),
            date=date.today(),
            type="debit",
            source="sync",
            payee_id=payee.id,
            created_at=datetime.now(timezone.utc),
        )
    )
    return conn, account, payee


@pytest.mark.asyncio
async def test_delete_connection_keeps_payee_a_rule_assigns(
    session: AsyncSession, test_user, test_workspace,
):
    """A payee a rule assigns survives the disconnect, so the rule still
    works when the bank is connected again (#1018)."""
    from app.models.payee import Payee
    from app.models.rule import Rule

    conn, _account, payee = await _connected_payee(session, test_user.id, "Rule Payee")
    session.add(
        Rule(
            user_id=test_user.id,
            name="Name the payee",
            conditions=[{"field": "description", "op": "contains", "value": "Synced"}],
            actions=[{"op": "set_payee", "value": str(payee.id)}],
        )
    )
    await session.commit()

    assert await delete_connection(session, conn.id, test_workspace.id) is True

    refreshed = (await session.execute(select(Payee).where(Payee.id == payee.id))).scalar_one_or_none()
    assert refreshed is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["invoice", "invoice_schedule"])
async def test_delete_connection_keeps_payee_an_invoice_names(
    session: AsyncSession, test_user, test_workspace, reference,
):
    """Invoices and invoice schedules hold their payee under a RESTRICT
    foreign key. Purging such a payee failed the disconnect on PostgreSQL,
    so it is left alone."""
    from app.models.invoice import Invoice
    from app.models.invoice_schedule import InvoiceSchedule
    from app.models.payee import Payee

    conn, _account, payee = await _connected_payee(session, test_user.id, "Client")
    if reference == "invoice":
        session.add(
            Invoice(
                workspace_id=test_workspace.id, user_id=test_user.id, payee_id=payee.id,
                issue_date=date.today(), due_date=date.today(), currency="BRL",
            )
        )
    else:
        session.add(
            InvoiceSchedule(
                workspace_id=test_workspace.id, payee_id=payee.id, name="Retainer",
                frequency="monthly", start_date=date.today(), currency="BRL",
            )
        )
    await session.commit()

    assert await delete_connection(session, conn.id, test_workspace.id) is True

    refreshed = (await session.execute(select(Payee).where(Payee.id == payee.id))).scalar_one_or_none()
    assert refreshed is not None


@pytest.mark.asyncio
async def test_delete_connection_unpairs_transfer_partner_on_manual_account(
    session: AsyncSession, test_user, test_workspace,
):
    """A transfer between a connected and a manual account loses its
    connected leg on disconnect, so the manual leg is unpaired instead of
    pointing at a deleted row. Other pairs are left alone (#1018)."""
    conn = await _make_connection(session, test_user.id, "Transfer Bank")
    connected = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id,
        name="Connected", type="checking", balance=Decimal("0"), currency="BRL",
    )
    manual = Account(
        id=uuid.uuid4(), user_id=test_user.id,
        name="Manual", type="checking", balance=Decimal("0"), currency="BRL",
    )
    other_manual = Account(
        id=uuid.uuid4(), user_id=test_user.id,
        name="Other manual", type="savings", balance=Decimal("0"), currency="BRL",
    )
    session.add_all([connected, manual, other_manual])
    await session.flush()

    def _leg(account, tx_type: str, pair_id) -> Transaction:
        return Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
            description="Transfer", amount=Decimal("50"), date=date.today(),
            type=tx_type, source="sync" if account is connected else "manual",
            transfer_pair_id=pair_id, created_at=datetime.now(timezone.utc),
        )

    pair_id, other_pair_id = uuid.uuid4(), uuid.uuid4()
    partner = _leg(manual, "credit", pair_id)
    other_debit = _leg(manual, "debit", other_pair_id)
    other_credit = _leg(other_manual, "credit", other_pair_id)
    session.add_all([_leg(connected, "debit", pair_id), partner, other_debit, other_credit])
    await session.commit()

    assert await delete_connection(session, conn.id, test_workspace.id) is True

    pairs = dict(
        (
            await session.execute(
                select(Transaction.id, Transaction.transfer_pair_id).where(
                    Transaction.id.in_([partner.id, other_debit.id, other_credit.id])
                )
            )
        ).tuples().all()
    )
    assert pairs == {
        partner.id: None, other_debit.id: other_pair_id, other_credit.id: other_pair_id,
    }


async def _connection_with_history(session: AsyncSession, user_id):
    """A connection whose account holds one synced transaction with a payee
    and one recurring, plus a synced asset."""
    from app.models.recurring_transaction import RecurringTransaction

    conn, account, payee = await _connected_payee(session, user_id, "Kept Payee")
    account.external_id = "keep-acc-1"
    tx = (
        await session.execute(select(Transaction).where(Transaction.account_id == account.id))
    ).scalar_one()
    tx.external_id = "keep-tx-1"
    recurring = RecurringTransaction(
        id=uuid.uuid4(), user_id=user_id, account_id=account.id,
        description="Rent", amount=Decimal("100"), currency="BRL", type="debit",
        frequency="monthly", start_date=date.today(), next_occurrence=date.today(),
    )
    asset = Asset(
        id=uuid.uuid4(), user_id=user_id, name="Synced ETF", type="etf",
        currency="BRL", source="test", external_id="keep-asset-1",
        connection_id=conn.id, is_archived=False,
    )
    session.add_all([recurring, asset])
    await session.commit()
    return conn, account, tx, payee, recurring, asset


@pytest.mark.asyncio
async def test_disconnect_keeping_accounts_preserves_history(
    session: AsyncSession, test_user, test_workspace,
):
    """keep_accounts archives the connection and leaves its accounts,
    transactions, payees, recurrings and assets in place (#1018)."""
    from app.models.payee import Payee
    from app.models.recurring_transaction import RecurringTransaction

    conn, account, tx, payee, recurring, asset = await _connection_with_history(
        session, test_user.id
    )

    workspace_id, conn_id, account_id = test_workspace.id, conn.id, account.id
    tx_id, payee_id, recurring_id, asset_id = tx.id, payee.id, recurring.id, asset.id

    assert await delete_connection(
        session, conn_id, workspace_id, keep_accounts=True
    ) is True

    session.expire_all()
    kept = await get_connection(session, conn_id, workspace_id)
    assert kept is not None
    assert kept.status == "disconnected"
    assert kept.credentials is None
    kept_account = await session.get(Account, account_id)
    assert kept_account is not None
    assert kept_account.connection_id == conn_id
    assert kept_account.external_id == "keep-acc-1"
    assert await session.get(Transaction, tx_id) is not None
    assert await session.get(Payee, payee_id) is not None
    assert await session.get(RecurringTransaction, recurring_id) is not None
    kept_asset = await session.get(Asset, asset_id)
    assert kept_asset is not None and kept_asset.is_archived is False


@pytest.mark.asyncio
async def test_disconnected_connection_does_not_sync(
    session: AsyncSession, test_user, test_workspace,
):
    from app.services.connection_service import ConnectionDisconnectedError

    conn = await _make_connection(session, test_user.id, "Archived Bank")
    await delete_connection(session, conn.id, test_workspace.id, keep_accounts=True)

    mock_provider = AsyncMock()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         pytest.raises(ConnectionDisconnectedError):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
    mock_provider.get_accounts.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("provider down"),
        ProviderUserActionRequired("reconnect", code="credentials_invalid"),
        ProviderRateLimited("slow down"),
    ],
)
@pytest.mark.asyncio
async def test_failed_sync_keeps_a_disconnect_made_meanwhile(
    session: AsyncSession, test_user, test_workspace, failure,
):
    """A disconnect that commits while a sync is failing stays disconnected:
    the failure handler must not stamp the archived row back to error or
    active, or its reconnect token would have no item to reopen."""
    from sqlalchemy import update

    conn = await _make_connection(session, test_user.id, "Racing Bank")
    conn_id = conn.id
    workspace_id = test_workspace.id
    user_id = test_user.id

    async def disconnect_then_fail(_credentials):
        await session.execute(
            update(BankConnection)
            .where(BankConnection.id == conn_id)
            .values(status="disconnected", credentials=None)
        )
        await session.commit()
        raise failure

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(side_effect=disconnect_then_fail)
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        try:
            await sync_connection(session, conn_id, workspace_id, user_id)
        except Exception:
            pass

    session.expire_all()
    kept = await get_connection(session, conn_id, workspace_id)
    assert kept is not None
    assert kept.status == "disconnected"


@pytest.mark.asyncio
async def test_reconnect_after_disconnect_resyncs_without_duplicates(
    session: AsyncSession, test_user, test_workspace,
):
    """Reconnecting a connection disconnected with keep_accounts and syncing
    the same data again updates the kept rows instead of importing them a
    second time."""
    conn, account, tx, _payee, _recurring, _asset = await _connection_with_history(
        session, test_user.id
    )
    await delete_connection(session, conn.id, test_workspace.id, keep_accounts=True)

    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id=conn.external_id,
        institution_name="Kept Payee Bank",
        credentials={"token": "fresh"},
        accounts=[],
    ))
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "fresh"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="keep-acc-1", name="Connected Account",
            type="checking", balance=Decimal("123.45"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="keep-tx-1", description="Synced tx",
            amount=Decimal("10"), date=date.today(), type="debit", currency="BRL",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        reconnected = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code",
            reconnect_connection_id=conn.id,
        )
        assert reconnected.status == "active"
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    accounts = (
        await session.execute(select(Account).where(Account.user_id == test_user.id))
    ).scalars().all()
    assert [a.id for a in accounts] == [account.id]
    # The resumed sync really ran against the kept account: it took the
    # balance the provider reports now.
    await session.refresh(accounts[0])
    assert accounts[0].balance == Decimal("123.45")
    synced = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.external_id.isnot(None),
            )
        )
    ).scalars().all()
    assert [t.id for t in synced] == [tx.id]


# ---------------------------------------------------------------------------
# create_connect_token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_connect_token_success(session, test_user):
    mock_provider = AsyncMock()
    mock_provider.create_connect_token = AsyncMock(
        return_value=ConnectTokenData(access_token="tok-123")
    )
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        result = await create_connect_token("pluggy", test_user.id, session=session)
    assert result == {"access_token": "tok-123"}


# ---------------------------------------------------------------------------
# handle_oauth_callback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_oauth_callback_creates_connection(session: AsyncSession, test_user, test_workspace):
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-oauth-1",
        institution_name="Test Bank",
        credentials={"token": "abc"},
        accounts=[
            AccountData(
                external_id="acc-1", name="Checking",
                type="checking", balance=Decimal("1000"), currency="BRL",
            ),
        ],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="tx-1", description="UBER", amount=Decimal("25"),
            date=date.today(), type="debit", currency="BRL",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        conn = await handle_oauth_callback(session, test_workspace.id, test_user.id, "auth-code", "pluggy")

    assert conn.institution_name == "Test Bank"
    assert conn.external_id == "ext-oauth-1"
    assert conn.status == "active"
    transaction = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "tx-1")
        )
    ).scalar_one()
    assert transaction.description == "UBER"
    assert transaction.original_description == "UBER"
    assert transaction.description_is_rule_managed is False


@pytest.mark.asyncio
async def test_handle_oauth_callback_stores_a_simplefin_card_as_debt(
    session: AsyncSession, test_user, test_workspace,
):
    """SimpleFIN reports a card's debt as negative; the first import stores it
    positive, as every later sync does, so the card never reads as credit."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="sfin-1",
        institution_name="Test Bank",
        credentials={"token": "abc"},
        accounts=[
            AccountData(
                external_id="card-1", name="Everyday Visa",
                type="credit_card", balance=Decimal("-250.00"), currency="USD",
            ),
        ],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        conn = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "auth-code", "simplefin"
        )

    card = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert card.balance == Decimal("250.00")


@pytest.mark.asyncio
async def test_handle_oauth_callback_names_disambiguated_account_from_institution(
    session: AsyncSession, test_user, test_workspace,
):
    """A connection spanning a banking group's brokerage arm (issue #723) sends
    a per-account institution hint. The account's display_name adopts it on
    creation, since the raw provider name alone ("XP" for both) can't tell the
    two apart in the account list (issue #724)."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-oauth-3",
        institution_name="XP",
        credentials={"token": "xyz"},
        accounts=[
            AccountData(
                external_id="acc-broker", name="XP",
                type="checking", balance=Decimal("100"), currency="BRL",
                institution_external_id="348",
                institution_name="XP Investimentos CCTVM S/A",
            ),
        ],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await handle_oauth_callback(session, test_workspace.id, test_user.id, "auth-code", "pluggy")

    account = (
        await session.execute(select(Account).where(Account.external_id == "acc-broker"))
    ).scalar_one()
    assert account.name == "XP"
    assert account.display_name == "XP Investimentos CCTVM S/A"


@pytest.mark.asyncio
async def test_handle_oauth_callback_deduplicates_initial_transactions(
    session: AsyncSession, test_user, test_workspace
):
    """Repeated provider pages cannot create duplicate external ids on setup."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-oauth-duplicate",
        institution_name="Test Bank",
        credentials={"token": "abc"},
        accounts=[AccountData(
            external_id="acc-duplicate", name="Checking",
            type="checking", balance=Decimal("1000"), currency="BRL",
        )],
    ))
    duplicate = TransactionData(
        external_id="tx-duplicate", description="UBER", amount=Decimal("25"),
        date=date.today(), type="debit", currency="BRL",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[duplicate, duplicate])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "auth-code", "enable_banking"
        )

    rows = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-duplicate")
    )).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_handle_oauth_callback_with_payee(session: AsyncSession, test_user, test_workspace):
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-oauth-2",
        institution_name="Payee Bank",
        credentials={"token": "def"},
        accounts=[
            AccountData(
                external_id="acc-2", name="Savings",
                type="savings", balance=Decimal("500"), currency="BRL",
            ),
        ],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="tx-2", description="IFOOD", amount=Decimal("30"),
            date=date.today(), type="debit", currency="BRL",
            payee="iFood Restaurant",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        conn = await handle_oauth_callback(session, test_workspace.id, test_user.id, "code2", "pluggy")

    assert conn.institution_name == "Payee Bank"


@pytest.mark.asyncio
async def test_first_import_refused_keeps_connection_and_accounts(
    session: AsyncSession, test_user, test_workspace
):
    """A refused first import must not spend the bank authorization (#1406).

    The connection, its credentials and its accounts are committed before the
    import, so the retry the accounts page offers uses the same consent
    instead of sending the user through the bank's login again.
    """
    account_data = AccountData(
        external_id="acc-refused", name="Checking",
        type="checking", balance=Decimal("500.00"), currency="BRL",
    )
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-refused",
        institution_name="Refusing Bank",
        credentials={"token": "kept"},
        accounts=[account_data],
    ))
    mock_provider.get_holdings = AsyncMock(return_value=[])
    mock_provider.get_transactions = AsyncMock(
        side_effect=RuntimeError("transactions refused")
    )

    # The failed import's rollback expires every object in the session, the
    # fixtures included, so their ids are read before it.
    workspace_id, user_id = test_workspace.id, test_user.id
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        connection = await handle_oauth_callback(
            session, workspace_id, user_id, "auth-code", "pluggy"
        )

    assert connection.status == "error"
    assert connection.last_sync_at is None
    stored = await session.get(BankConnection, connection.id)
    assert stored is not None
    assert stored.credentials == {"token": "kept"}
    account = (
        await session.execute(
            select(Account).where(Account.connection_id == connection.id)
        )
    ).scalar_one()
    assert account.external_id == "acc-refused"
    # The half-import was rolled back whole.
    transactions = (
        await session.execute(
            select(Transaction).where(Transaction.account_id == account.id)
        )
    ).scalars().all()
    assert transactions == []

    # The retry syncs the stored connection: no new bank login, no new row.
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="tx-after-retry", description="GROCERY",
            amount=Decimal("80"), date=date.today(), type="debit", currency="BRL",
        ),
    ])
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "kept"})
    mock_provider.get_accounts = AsyncMock(return_value=[account_data])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        retried, _merged, _outcome = await sync_connection(
            session, connection.id, workspace_id, user_id
        )

    assert retried.id == connection.id
    assert retried.status == "active"
    assert retried.last_sync_at is not None
    imported = await session.scalar(
        select(Transaction).where(Transaction.external_id == "tx-after-retry")
    )
    assert imported is not None
    accounts = (
        await session.execute(
            select(Account).where(Account.connection_id == connection.id)
        )
    ).scalars().all()
    assert [a.external_id for a in accounts] == ["acc-refused"]


def _first_import_provider(accounts, transactions) -> AsyncMock:
    """A provider for a new connection. ``transactions`` maps an account's
    external id to its transactions, or to an exception its fetch raises."""
    provider = AsyncMock()
    provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        institution_name="First Import Bank",
        credentials={"token": "kept"},
        accounts=accounts,
    ))
    provider.refresh_credentials = AsyncMock(return_value={"token": "kept"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_accounts = AsyncMock(return_value=accounts)
    provider.get_holdings = AsyncMock(return_value=[_AUTO_INVEST_HOLDING])

    async def get_transactions(_credentials, account_external_id, _since, **_options):
        found = transactions[account_external_id]
        if isinstance(found, Exception):
            raise found
        return found

    provider.get_transactions = AsyncMock(side_effect=get_transactions)
    return provider


def _first_import_patches(provider):
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch(
        "app.services.connection_service.get_provider", return_value=provider
    ))
    for name in ("detect_transfer_pairs", "stamp_primary_amount", "apply_rules_to_transaction"):
        stack.enter_context(patch(
            f"app.services.connection_service.{name}", new_callable=AsyncMock
        ))
    return stack


@pytest.mark.asyncio
async def test_first_import_refused_keeps_full_balance(
    session: AsyncSession, test_user, test_workspace
):
    """The balance committed before the first import counts the auto-invested
    money: the holding that would replace it is stored only by the import, so
    a refused import must not leave the account at 600 with no asset."""
    provider = _first_import_provider(
        [_auto_invested_account_data()],
        {"auto-inv-acc-1": RuntimeError("transactions refused")},
    )
    with _first_import_patches(provider):
        connection = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy"
        )

    assert connection.status == "error"
    account = (
        await session.execute(select(Account).where(Account.connection_id == connection.id))
    ).scalar_one()
    assert account.balance == Decimal("1000")
    assets = (
        await session.execute(select(Asset).where(Asset.connection_id == connection.id))
    ).scalars().all()
    assert assets == []


@pytest.mark.asyncio
async def test_first_import_deducts_auto_invested_with_its_holding(
    session: AsyncSession, test_user, test_workspace
):
    """When the first import succeeds the holding is stored and the account
    balance loses that part in the same commit (issue #843)."""
    provider = _first_import_provider([_auto_invested_account_data()], {"auto-inv-acc-1": []})
    with _first_import_patches(provider):
        connection = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy"
        )

    assert connection.status == "active"
    account = (
        await session.execute(select(Account).where(Account.connection_id == connection.id))
    ).scalar_one()
    assert account.balance == Decimal("600")
    asset = (
        await session.execute(select(Asset).where(Asset.connection_id == connection.id))
    ).scalar_one()
    assert asset.external_id == "auto-inv-holding-1"


@pytest.mark.asyncio
async def test_first_import_refused_on_second_account_records_error(
    session: AsyncSession, test_user, test_workspace
):
    """One account imports, the next is refused: the rollback expires the
    connection, and recording the failure must not read it lazily."""
    first = AccountData(
        external_id="acc-ok", name="Checking", type="checking",
        balance=Decimal("100"), currency="BRL",
    )
    second = AccountData(
        external_id="acc-refused-2", name="Savings", type="savings",
        balance=Decimal("200"), currency="BRL",
    )
    provider = _first_import_provider([first, second], {
        "acc-ok": [TransactionData(
            external_id="tx-ok", description="COFFEE", amount=Decimal("5"),
            date=date.today(), type="debit", currency="BRL",
        )],
        "acc-refused-2": RuntimeError("transactions refused"),
    })
    with _first_import_patches(provider):
        connection = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy"
        )

    assert connection.status == "error"
    assert connection.last_sync_at is None
    assert await session.scalar(
        select(Transaction).where(Transaction.external_id == "tx-ok")
    ) is None


@pytest.mark.asyncio
async def test_first_import_skipped_when_a_sync_finished_first(
    session: AsyncSession, test_user, test_workspace
):
    """A sync that runs on the newly committed connection before the first
    import gets its lock imports the history; the first import must then not
    insert the same transaction again."""
    from app.services import connection_service
    from tests.conftest import TestSessionLocal

    acc = AccountData(
        external_id="acc-race", name="Checking", type="checking",
        balance=Decimal("100"), currency="BRL",
    )
    provider = _first_import_provider([acc], {"acc-race": [TransactionData(
        external_id="tx-race", description="RENT", amount=Decimal("900"),
        date=date.today(), type="debit", currency="BRL",
    )]})
    real_claim = connection_service._claim_first_import

    async def sync_wins_the_lock(claim_session, connection_id):
        async with TestSessionLocal() as other:
            await sync_connection(other, connection_id, test_workspace.id, test_user.id)
        return await real_claim(claim_session, connection_id)

    with _first_import_patches(provider), patch(
        "app.services.connection_service._claim_first_import",
        side_effect=sync_wins_the_lock,
    ):
        connection = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy"
        )

    assert connection.status == "active"
    assert connection.last_sync_at is not None
    rows = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "tx-race")
        )
    ).scalars().all()
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# sync_connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_connection_new_transactions(session: AsyncSession, test_user, test_workspace):
    conn = await _make_connection(session, test_user.id, "Sync Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="sync-acc-1", name="Checking",
            type="checking", balance=Decimal("2000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="sync-tx-1", description="GROCERY",
            amount=Decimal("80"), date=date.today(), type="debit", currency="BRL",
            card_masked_number="8172",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, merged, outcome = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    assert merged == 0
    assert outcome == "refreshed"
    transaction = await session.scalar(
        select(Transaction).where(Transaction.external_id == "sync-tx-1")
    )
    assert transaction is not None
    assert transaction.original_description == "GROCERY"
    assert transaction.card_masked_number == "8172"


@pytest.mark.asyncio
async def test_sync_connection_registers_linked_credit_cards(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _make_connection(session, test_user.id, "Credit card bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="credit-card-1", name="Cartão",
            type="credit_card", balance=Decimal("2000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="credit-card-tx-1", description="Compra",
            amount=Decimal("80"), date=date.today(), type="debit", currency="BRL",
            card_masked_number="8172",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
        # A later sync has an empty in-memory card cache. It must reuse the
        # card persisted by the first sync instead of failing on the unique
        # constraint or adding a duplicate.
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    linked_cards = (await session.scalars(
        select(AccountCard).where(AccountCard.masked_number == "8172")
    )).all()
    assert len(linked_cards) == 1
    assert linked_cards[0].label is None


@pytest.mark.asyncio
async def test_sync_moves_linked_cards_with_a_reassigned_account(
    session: AsyncSession, test_user, test_workspace
):
    """A card registered under an account left in another workspace follows
    the account back, label included, so its picker and filter still find it."""
    from app.models.workspace import Workspace

    conn = await _make_connection(session, test_user.id, "Card mover bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="moved-card-1", name="Cartão",
            type="credit_card", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="moved-card-tx-1", description="Compra",
            amount=Decimal("80"), date=date.today(), type="debit", currency="BRL",
            card_masked_number="5062",
        ),
    ])
    other_ws = Workspace(
        id=uuid.uuid4(), name="Old Home", kind="personal",
        created_by_user_id=test_user.id, default_currency="USD", locale="en-US",
    )
    session.add(other_ws)
    await session.commit()

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
        account = await session.scalar(
            select(Account).where(Account.external_id == "moved-card-1")
        )
        card = await session.scalar(
            select(AccountCard).where(AccountCard.masked_number == "5062")
        )
        assert account is not None and card is not None
        account.workspace_id = other_ws.id
        card.workspace_id = other_ws.id
        card.label = "Travel"
        await session.commit()

        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(card)
    assert card.workspace_id == test_workspace.id
    assert card.label == "Travel"


@pytest.mark.asyncio
async def test_sync_moving_a_credit_lets_go_of_its_payouts(
    session: AsyncSession, test_user, test_workspace
):
    """The heal that brings an account back to its connection's workspace
    moves its synced credits; a payout stays in its holding's workspace, so
    the link is released (#2457): the payout keeps its figures and is paid on
    the credit's date. Left linked, the other workspace could read or delete
    it, and the holding's workspace backup would no longer restore."""
    from app.models.asset import Asset
    from app.models.asset_income import AssetIncome
    from app.models.workspace import Workspace
    from app.schemas.asset_income import AssetIncomeLinkInput
    from app.services import asset_income_service

    conn = await _make_connection(session, test_user.id, "Dividend mover bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="moved-broker-1", name="Corretora",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="moved-div-1", description="DIVIDENDOS ACME",
            amount=Decimal("55"), date=date(2026, 10, 10), type="credit", currency="BRL",
        ),
    ])
    other_ws = Workspace(
        id=uuid.uuid4(), name="Old Home", kind="personal",
        created_by_user_id=test_user.id, default_currency="BRL", locale="pt-BR",
    )
    session.add(other_ws)
    await session.commit()

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
        account = await session.scalar(select(Account).where(Account.external_id == "moved-broker-1"))
        credit = await session.scalar(select(Transaction).where(Transaction.external_id == "moved-div-1"))
        assert account is not None and credit is not None
        # The drift the heal repairs: the account and its rows sit elsewhere,
        # and the credit was linked to a holding there.
        account.workspace_id = other_ws.id
        credit.workspace_id = other_ws.id
        holding = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=other_ws.id, name="Acme",
            type="stock", currency="BRL", valuation_method="manual", position=0,
        )
        session.add(holding)
        await session.flush()
        await asset_income_service.replace_links(
            session, other_ws.id, credit,
            [AssetIncomeLinkInput(asset_id=holding.id, income_type="dividend", tax_withheld=Decimal("5"))],
        )
        # A payout already in the connection's workspace, linked to a credit
        # of the same account: the move brings the credit to it, so it stays.
        home = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Home",
            type="stock", currency="BRL", valuation_method="manual", position=0,
        )
        session.add(home)
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=other_ws.id, account_id=account.id,
            description="JCP HOME", amount=Decimal("20"), currency="BRL", date=date(2026, 10, 11),
            type="credit", source="sync", external_id="moved-div-2", status="posted",
        ))
        await session.flush()
        second = await session.scalar(select(Transaction).where(Transaction.external_id == "moved-div-2"))
        assert second is not None
        session.add(AssetIncome(
            workspace_id=test_workspace.id, asset_id=home.id, income_type="interest_on_equity",
            currency="BRL", cash_transaction_id=second.id, cash_amount=Decimal("20"),
            tax_withheld=Decimal("0"), amount=Decimal("20"),
        ))
        await session.commit()

        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(credit)
    assert credit.workspace_id == test_workspace.id
    payout = await session.scalar(
        select(AssetIncome).where(AssetIncome.asset_id == holding.id).execution_options(populate_existing=True)
    )
    assert payout is not None
    assert (payout.workspace_id, payout.cash_transaction_id, payout.cash_amount, payout.date) == (
        other_ws.id, None, None, date(2026, 10, 10),
    )
    assert (payout.amount, payout.tax_withheld) == (Decimal("60.00"), Decimal("5.00"))
    kept = await session.scalar(
        select(AssetIncome).where(AssetIncome.asset_id == home.id).execution_options(populate_existing=True)
    )
    assert kept is not None
    assert (kept.cash_transaction_id, kept.date) == (second.id, None)


@pytest.mark.asyncio
async def test_sync_connection_rate_limited_reports_outcome_and_keeps_last_sync(
    session: AsyncSession, test_user, test_workspace,
):
    """A provider 429 must not look like a successful sync (issue #736).

    The connection stays active, nothing is merged, last_sync_at is left
    untouched so the next sync retries the same window, and the caller gets
    an explicit "rate_limited" outcome to show instead of a success toast.
    """
    conn = await _make_connection(session, test_user.id, "Limited Bank")
    stale_sync_at = conn.last_sync_at
    assert stale_sync_at is not None

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "fake"})
    mock_provider.get_accounts = AsyncMock(
        side_effect=ProviderRateLimited("Daily request limit reached")
    )

    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        result_conn, merged, outcome = await sync_connection(
            session, conn.id, test_workspace.id, test_user.id
        )

    assert outcome == "rate_limited"
    assert merged == 0
    assert result_conn.status == "active"
    assert result_conn.last_sync_at == stale_sync_at


@pytest.mark.asyncio
async def test_sync_connection_partial_user_action_warning_marks_connection_error(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "Partial SimpleFIN")
    mock_provider = AsyncMock()
    mock_provider.action_required_warnings = [
        {"code": "credentials_invalid", "message": "Apple Card auth required"}
    ]
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="partial-acc-1", name="Checking",
            type="checking", balance=Decimal("2000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="partial-tx-1", description="GROCERY",
            amount=Decimal("80"), date=date.today(), type="debit", currency="BRL",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, merged, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "error"
    assert merged == 0
    synced_tx = (await session.execute(
        select(Transaction).where(Transaction.external_id == "partial-tx-1")
    )).scalar_one()
    assert synced_tx.description == "GROCERY"


@pytest.mark.asyncio
async def test_sync_connection_simplefin_partial_expiry_keeps_healthy_account(
    session: AsyncSession, test_user, test_workspace,
):
    """One expired sub-connection must not block the rest (issue #1077).

    The real SimpleFinProvider runs against a fake bridge where one of the
    two accounts needs reauthorization. The healthy account's new
    transaction must still land, and the connection comes back flagged
    (status "error") so the UI offers retry plus bridge reauthorization,
    instead of the sync aborting and rolling the healthy account back.
    """
    import httpx

    from app.providers.simplefin import SimpleFinProvider
    from tests.test_providers_simplefin import _patched_client

    conn = await _make_connection(session, test_user.id, "Bridge Bank")
    conn.provider = "simplefin"
    conn.credentials = {"access_url": "https://u:p@bridge.example/simplefin"}
    previous_sync = datetime.now(timezone.utc) - timedelta(days=5)
    conn.last_sync_at = previous_sync
    await session.commit()
    await session.refresh(conn)

    now_epoch = int(datetime.now(timezone.utc).timestamp())
    day = 86400
    conn_a = {
        "conn_id": "C-A", "name": "Bank A", "org_id": "A",
        "org_url": "https://bank-a.example",
    }
    conn_b = {
        "conn_id": "C-B", "name": "Bank B", "org_id": "B",
        "org_url": "https://bank-b.example",
    }
    auth_err = {"code": "con.auth", "msg": "Authentication required", "conn_id": "C-B"}

    def handler(request: httpx.Request) -> httpx.Response:
        account = request.url.params.get("account")
        if account == "acc-healthy":
            return httpx.Response(200, json={
                "errlist": [],
                "connections": [conn_a],
                "accounts": [{
                    "id": "acc-healthy", "name": "Checking", "currency": "USD",
                    "balance": "100.00",
                    "transactions": [{
                        "id": "tx-healthy-new", "posted": now_epoch - day,
                        "transacted_at": now_epoch - day,
                        "amount": "-42.10", "description": "STORE PURCHASE",
                    }],
                }],
            })
        if account == "acc-expired":
            # The bridge's documented partial-expiry shape for the per-account
            # query: no data, con.auth in the errlist.
            return httpx.Response(200, json={
                "errlist": [auth_err],
                "connections": [conn_b],
                "accounts": [],
            })
        # Whole-connection query: both accounts still listed, B flagged stale.
        return httpx.Response(200, json={
            "errlist": [auth_err],
            "connections": [conn_a, conn_b],
            "accounts": [
                {
                    "id": "acc-healthy", "name": "Checking", "currency": "USD",
                    "balance": "100.00", "balance-date": now_epoch - day,
                },
                {
                    "id": "acc-expired", "name": "Savings", "currency": "USD",
                    "balance": "50.00", "balance-date": now_epoch - 10 * day,
                },
            ],
        })

    provider = SimpleFinProvider()
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock), \
         _patched_client(handler):
        result_conn, merged, outcome = await sync_connection(
            session, conn.id, test_workspace.id, test_user.id
        )

    # The sync itself succeeds (no 409, no rollback of the healthy account)...
    assert outcome == "refreshed"
    healthy_tx = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-healthy-new")
    )).scalar_one()
    assert healthy_tx.description == "STORE PURCHASE"
    # ...and the connection is flagged for reauthorization instead of the
    # whole link being dead.
    assert result_conn.status == "error"
    assert any(w.get("code") == "con.auth" for w in provider.action_required_warnings)
    # The expired account fetched nothing, so the sync cursor stays put: once
    # the bank is reauthorized, the next sync still covers the missed days.
    kept = result_conn.last_sync_at
    assert kept is not None
    assert kept.replace(tzinfo=timezone.utc) == previous_sync


@pytest.mark.asyncio
async def test_sync_connection_simplefin_rekey_does_not_duplicate_account_or_tx(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN Bank")
    conn.provider = "simplefin"

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="old-account-id",
        name="High Yield Savings Account (9402)",
        display_name="Albert · Amex HYSA",
        type="savings",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(account)
    existing = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="old-tx-id",
        description="ROBINHOOD FUNDS",
        amount=Decimal("3086.00"),
        date=date(2026, 6, 16),
        type="credit",
        currency="USD",
        source="sync",
        status="posted",
        raw_data={"posted": 1781618248, "transacted_at": 1781611200},
        created_at=datetime.now(timezone.utc),
    )
    session.add(existing)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="new-account-id",
            name="High Yield Savings Account (9402)",
            type="checking",
            balance=Decimal("100.00"),
            currency="USD",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="new-tx-id",
            description="ROBINHOOD FUNDS",
            amount=Decimal("3086.00"),
            date=date(2026, 6, 16),
            type="credit",
            currency="USD",
            status="posted",
            payee="Robinhood",
            raw_data={"posted": 1781618248, "transacted_at": 1781611200},
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, merged, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    assert merged == 0

    accounts = (await session.execute(
        select(Account).where(Account.connection_id == conn.id)
    )).scalars().all()
    assert len(accounts) == 1
    assert accounts[0].id == account.id
    assert accounts[0].external_id == "new-account-id"
    assert accounts[0].display_name == "Albert · Amex HYSA"
    assert accounts[0].type == "savings"

    txs = (await session.execute(
        select(Transaction).where(Transaction.account_id == account.id)
    )).scalars().all()
    sync_txs = [tx for tx in txs if tx.source == "sync"]
    assert len(sync_txs) == 1
    assert sync_txs[0].id == existing.id
    assert sync_txs[0].external_id == "new-tx-id"


def _eb_payload(
    entry_ref: str,
    amount: str,
    *,
    booking_date: str = "2026-08-31",
    remittance: str = "E-COMM 1006,45 AT K3",
) -> dict:
    return {
        "entry_reference": entry_ref,
        "transaction_amount": {"currency": "EUR", "amount": amount},
        "credit_debit_indicator": "DBIT",
        "booking_date": booking_date,
        "value_date": booking_date,
        "remittance_information": [remittance],
    }


def _eb_txn(raw: dict, status: str = "posted") -> TransactionData:
    parsed = EnableBankingProvider()._build_transaction("eb-account", raw, status, "auto")
    assert parsed is not None
    return parsed


async def _sync_eb(
    session, conn, workspace_id, user_id, txns: list[TransactionData], *,
    incomplete=False, truncated=False, cancelled: set[str] | None = None,
    rules=False, complete_feed=False, fetched_since: date | None = None,
):
    """One Enable Banking sync of `txns`. The user's rules run only with
    `rules=True`."""
    import app.services.connection_service as connection_module

    apply_rules = connection_module.apply_rules_to_transaction if rules else AsyncMock()
    mock_provider = AsyncMock()
    mock_provider.incomplete_account_ids = {"eb-account"} if incomplete else set()
    mock_provider.truncated_account_ids = {"eb-account"} if truncated else set()
    mock_provider.cancelled_transaction_ids = {"eb-account": cancelled or set()}
    if fetched_since is not None:
        mock_provider.fetched_since_by_account = {"eb-account": fetched_since}
    if complete_feed:
        mock_provider.complete_feed = True
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="eb-account", name="Giro", type="checking",
            balance=Decimal("0"), currency="EUR",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=txns)
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new=apply_rules):
        await sync_connection(session, conn.id, workspace_id, user_id)


async def _eb_account(session, user_id, workspace_id) -> tuple[BankConnection, Account]:
    conn = await _make_connection(session, user_id, "Enable Banking")
    conn.provider = "enable_banking"
    conn.last_sync_at = None
    account = Account(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id,
        connection_id=conn.id, external_id="eb-account", name="Giro",
        type="checking", balance=Decimal("0"), currency="EUR",
    )
    session.add(account)
    return conn, account


def _eb_row(user_id, workspace_id, account, external_id, raw, amount, **overrides):
    fields = dict(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id,
        account_id=account.id, external_id=external_id, description="E-COMM",
        amount=Decimal(amount), date=date(2026, 8, 31), type="debit",
        currency="EUR", source="sync", status="posted", raw_data=raw,
        created_at=datetime.now(timezone.utc),
    )
    fields.update(overrides)
    return Transaction(**fields)


async def _account_rows(session, account_id) -> list[Transaction]:
    return list((await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source != "opening_balance",
        )
        .order_by(Transaction.amount)
    )).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["sync", "import"])
async def test_sync_connection_enable_banking_rekeys_changed_payload(
    session: AsyncSession, test_user, test_workspace, source,
):
    """A richer remittance and a later booking date change the EB id. The
    held row (synced, or imported and linked to EB) moves to the new id
    instead of gaining a twin."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_raw = _eb_payload("ref-1", "12.00")
    held = _eb_row(
        test_user.id, test_workspace.id, account,
        _eb_txn(first_raw).external_id, first_raw, "12.00", source=source,
    )
    session.add(held)
    await session.commit()
    held_id = held.id

    refetched = _eb_txn(_eb_payload(
        "ref-1", "12.00", booking_date="2026-09-01",
        remittance="E-COMM 1006,45 AT K3 26.08. 12:53 SHOP",
    ))
    assert refetched.external_id != held.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == refetched.external_id


# The references Bankinter sends for one of its own entries on three fetches
# in a row: the long prefix holds and its tail is re-minted every time (#612).
_BANKINTER_REFS = (
    "000000000000948TAB040031669678",
    "000000000000948TAB040031673544",
    "000000000000948TAB040031675001",
)


def _bankinter_row(user_id, workspace_id, account, txn: TransactionData):
    return _eb_row(
        user_id, workspace_id, account, txn.external_id, txn.raw_data,
        str(txn.amount), description=txn.description,
        original_description=txn.description, date=txn.date,
        currency=txn.currency,
    )


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_rekeys_a_reissued_reference(
    session: AsyncSession, test_user, test_workspace,
):
    """#612: Bankinter gives every entry of the last weeks a new
    entry_reference on each fetch, and the EB id hashes the reference, so a
    second sync used to insert the same rows again and a third tripled them.
    The held row takes the new id instead of gaining a twin."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_eb_payload(
        _BANKINTER_REFS[0], "80.00", remittance="COMPRA 4455 PINGO DOCE",
    ))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    session.add(held)
    await session.commit()
    held_id = held.id

    for reference in _BANKINTER_REFS[1:]:
        refetched = _eb_txn(_eb_payload(
            reference, "80.00", remittance="COMPRA 4455 PINGO DOCE",
        ))
        assert refetched.external_id != held.external_id
        await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

        rows = await _account_rows(session, account_id)
        assert [row.id for row in rows] == [held_id]
        assert rows[0].external_id == refetched.external_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_leaves_another_purchase_alone(
    session: AsyncSession, test_user, test_workspace,
):
    """Same day and amount, another merchant: a purchase the feed carries for
    the first time is its own row, even though its reference is re-issued
    like every other one."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_eb_payload(
        _BANKINTER_REFS[0], "80.00", remittance="COMPRA 4455 PINGO DOCE",
    ))
    session.add(_bankinter_row(test_user.id, test_workspace.id, account, first))
    await session.commit()

    other = _eb_txn(_eb_payload(
        _BANKINTER_REFS[1], "80.00", remittance="COMPRA 9001 FARMACIA SOL",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [other])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {first.external_id, other.external_id}


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_pairs_identical_purchases(
    session: AsyncSession, test_user, test_workspace,
):
    """Two equal purchases on one day stay two rows: each re-issued reference
    takes one of the held rows and none is inserted again."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    for reference in (
        _BANKINTER_REFS[0], "000000000000948TAB040031669999",
    ):
        txn = _eb_txn(_eb_payload(
            reference, "80.00", remittance="COMPRA 4455 PINGO DOCE",
        ))
        session.add(_bankinter_row(test_user.id, test_workspace.id, account, txn))
    await session.commit()

    incoming = [
        _eb_txn(_eb_payload(
            _BANKINTER_REFS[1], "80.00", remittance="COMPRA 4455 PINGO DOCE",
        )),
        _eb_txn(_eb_payload(
            "000000000000948TAB040031677777", "80.00",
            remittance="COMPRA 4455 PINGO DOCE",
        )),
    ]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, incoming)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    assert {row.external_id for row in rows} == {txn.external_id for txn in incoming}


def _santander_payload(
    entry_ref: str | None,
    amount: str = "71.4",
    *,
    booking_date: str = "2026-09-21",
    value_date: str | None = "2026-09-21",
    transaction_date: str | None = None,
    transaction_id: str | None = None,
    remittance: str | None = "COMPRA  4658 7737589",
    creditor: dict | None = None,
    creditor_account: dict | None = None,
) -> dict:
    """Santander Totta (PT) booked payload as seen through Enable Banking (#995)."""
    payload: dict = {
        "entry_reference": entry_ref,
        "transaction_id": transaction_id,
        "status": "BOOK",
        "transaction_amount": {"currency": "EUR", "amount": amount},
        "credit_debit_indicator": "DBIT",
        "booking_date": booking_date,
        "debtor_account": {"iban": "PT50001800030000000000001"},
    }
    if value_date is not None:
        payload["value_date"] = value_date
    if transaction_date is not None:
        payload["transaction_date"] = transaction_date
    if remittance is not None:
        payload["remittance_information"] = [remittance]
    if creditor is not None:
        payload["creditor"] = creditor
    if creditor_account is not None:
        payload["creditor_account"] = creditor_account
    return payload


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_with_revised_booking_date(
    session: AsyncSession, test_user, test_workspace,
):
    """#995: Santander PT rotates the trailing 4-digit sequence of
    entry_reference on re-fetch and can revise booking_date while keeping
    value_date fixed (with transaction_date absent). Re-keying preserves the
    held row and its user edits across subsequent syncs, including if
    booking_date flaps back."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Groceries", icon="tag", color="#000000", is_system=False,
    )
    session.add(category)
    first = _eb_txn(_santander_payload(
        "202609211430250992980001",
        booking_date="2026-09-22",
        value_date="2026-09-21",
    ))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    held.category_id = category.id
    held.notes = "Weekly groceries"
    held.description = "Supermarket"
    session.add(held)
    await session.commit()
    held_id = held.id

    revised = _eb_txn(_santander_payload(
        "202609211430250992980002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    assert revised.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [revised])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == revised.external_id
    assert rows[0].category_id == category.id
    assert rows[0].notes == "Weekly groceries"
    assert rows[0].description == "Supermarket"
    assert rows[0].raw_data is not None
    assert rows[0].raw_data["booking_date"] == "2026-09-21"
    assert rows[0].raw_data["entry_reference"] == "202609211430250992980002"

    # A third sync where booking_date flaps back to Sep 22 with a new sequence
    # still re-keys the same row without duplicating it.
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    flapped = _eb_txn(_santander_payload(
        "202609211430250992980003",
        booking_date="2026-09-22",
        value_date="2026-09-21",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [flapped])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == flapped.external_id
    assert rows[0].category_id == category.id
    assert rows[0].notes == "Weekly groceries"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_live_rekey_refreshes_moved_entry_date(
    session: AsyncSession, test_user, test_workspace,
):
    """Live Path 4 re-key refreshes date and effective_date when the bank's
    revised entry moves its derived date (e.g. forward-dated value_date ->
    back-valued revision, or credit-card cycle shift), while preserving user
    work, manual effective_bill_date overrides, and manually edited dates."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account.type = "credit_card"
    account.statement_close_day = 20
    account.payment_due_day = 5
    account_id = account.id
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Dining", icon="tag", color="#000000", is_system=False,
    )
    session.add(category)

    # Initial booked entry: value_date > booking_date, so entry_date == 2026-09-19
    # (before close day 20 -> cycle effective_date == 2026-10-05).
    first = _eb_txn(_santander_payload(
        "202609191430250992980001",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA CAFE CENTRAL",
    ))
    assert first.date == date(2026, 9, 19)
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    held.effective_date = date(2026, 10, 5)
    held.category_id = category.id
    held.notes = "Morning coffee"
    held.description = "Cafe Central"

    # Second row with a manual effective_bill_date override: date refreshes,
    # but effective_date stays pinned to the manual override.
    first_override = _eb_txn(_santander_payload(
        "202609191430250992990001",
        amount="25.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA LIVRARIA SUL",
    ))
    held_override = _bankinter_row(test_user.id, test_workspace.id, account, first_override)
    held_override.effective_bill_date = date(2026, 12, 5)
    held_override.effective_date = date(2026, 12, 5)

    # Third row whose date was manually edited away from entry_date(old_raw):
    # live re-key keeps the user's edited date.
    first_edited = _eb_txn(_santander_payload(
        "202609191430250993000001",
        amount="35.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA FARMACIA NORTE",
    ))
    held_edited = _bankinter_row(test_user.id, test_workspace.id, account, first_edited)
    held_edited.date = date(2026, 9, 18)
    held_edited.effective_date = date(2026, 10, 5)

    session.add_all([held, held_override, held_edited])
    await session.commit()
    held_id, override_id, edited_id = held.id, held_override.id, held_edited.id

    # Bank revises booking_date to 2026-09-22 (value_date stays 2026-09-21),
    # moving derived entry_date to 2026-09-21 (after close day 20 -> 2026-11-05).
    revised = _eb_txn(_santander_payload(
        "202609191430250992980002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA CAFE CENTRAL",
    ))
    revised_override = _eb_txn(_santander_payload(
        "202609191430250992990002",
        amount="25.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA LIVRARIA SUL",
    ))
    revised_edited = _eb_txn(_santander_payload(
        "202609191430250993000002",
        amount="35.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA FARMACIA NORTE",
    ))
    assert revised.date == date(2026, 9, 21)

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [revised, revised_override, revised_edited],
    )

    by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(by_id) == {held_id, override_id, edited_id}

    assert by_id[held_id].external_id == revised.external_id
    assert by_id[held_id].date == date(2026, 9, 21)
    assert by_id[held_id].effective_date == date(2026, 11, 5)
    assert by_id[held_id].category_id == category.id
    assert by_id[held_id].notes == "Morning coffee"
    assert by_id[held_id].description == "Cafe Central"

    assert by_id[override_id].external_id == revised_override.external_id
    assert by_id[override_id].date == date(2026, 9, 21)
    assert by_id[override_id].effective_date == date(2026, 12, 5)

    assert by_id[edited_id].external_id == revised_edited.external_id
    assert by_id[edited_id].date == date(2026, 9, 18)
    assert by_id[edited_id].effective_date == date(2026, 10, 5)

    # Subsequent sync matching by the new external_id keeps the refreshed dates.
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [revised, revised_override, revised_edited],
    )
    by_id_after = {row.id: row for row in await _account_rows(session, account_id)}
    assert by_id_after[held_id].date == date(2026, 9, 21)
    assert by_id_after[held_id].effective_date == date(2026, 11, 5)


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_rekey_restamps_derived_fx_and_preserves_manual_and_bank_fx(
    session: AsyncSession, test_user, test_workspace,
):
    """Moving a booked Enable Banking row's derived date during live Path 4
    re-key or deferred complete-fetch reconciliation refreshes rate-derived FX
    for the new date while preserving user-typed and bank-supplied conversions."""
    from app.models.fx_rate import FxRate
    from app.services.fx_rate_service import ACCOUNT_AMOUNT_FROM_BANK

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add_all([
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=date(2026, 9, 19),
            rate=Decimal("0.80"),  # 1 EUR = 1.25 USD -> EUR 100 = USD 125.00
            source="test",
        ),
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=date(2026, 9, 21),
            rate=Decimal("0.50"),  # 1 EUR = 2.00 USD -> EUR 100 = USD 200.00
            source="test",
        ),
    ])

    async def _sync_eb_real_fx(
        conn, account_currency, txns, *, truncated=False,
    ):
        mock_provider = AsyncMock()
        mock_provider.incomplete_account_ids = set()
        mock_provider.truncated_account_ids = {"eb-account"} if truncated else set()
        mock_provider.cancelled_transaction_ids = {"eb-account": set()}
        mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
        mock_provider.get_accounts = AsyncMock(return_value=[
            AccountData(
                external_id="eb-account", name="Giro", type="checking",
                balance=Decimal("0"), currency=account_currency,
            ),
        ])
        mock_provider.get_transactions = AsyncMock(return_value=txns)
        with (
            patch("app.services.connection_service.get_provider", return_value=mock_provider),
            patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
            patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
        ):
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # 1. Live Path 4 re-key on EUR account: rate-derived row refreshes to USD 200.00;
    #    user-entered FX row keeps USD 115.00.
    conn_eur, acc_eur = await _eb_account(session, test_user.id, test_workspace.id)
    acc_eur_id = acc_eur.id

    first_derived = _eb_txn(_santander_payload(
        "202609191430250994010001",
        amount="100.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX DERIVED",
    ))
    row_derived = _bankinter_row(test_user.id, test_workspace.id, acc_eur, first_derived)
    row_derived.amount_primary = Decimal("125.00")
    row_derived.fx_rate_used = Decimal("1.250000")

    first_typed = _eb_txn(_santander_payload(
        "202609191430250994020001",
        amount="100.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX TYPED",
    ))
    row_typed = _bankinter_row(test_user.id, test_workspace.id, acc_eur, first_typed)
    row_typed.amount_primary = Decimal("115.00")
    row_typed.fx_rate_used = Decimal("1.150000")
    row_typed.amount_primary_typed = Decimal("115.00")
    row_typed.amount_primary_typed_currency = "USD"

    session.add_all([row_derived, row_typed])
    await session.commit()
    derived_id, typed_id = row_derived.id, row_typed.id

    rev_derived = _eb_txn(_santander_payload(
        "202609191430250994010002",
        amount="100.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX DERIVED",
    ))
    rev_typed = _eb_txn(_santander_payload(
        "202609191430250994020002",
        amount="100.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX TYPED",
    ))
    await _sync_eb_real_fx(conn_eur, "EUR", [rev_derived, rev_typed])

    by_id = {row.id: row for row in await _account_rows(session, acc_eur_id)}
    assert by_id[derived_id].date == date(2026, 9, 21)
    assert by_id[derived_id].amount_primary == Decimal("200.00")
    assert by_id[derived_id].fx_rate_used == Decimal("2")

    assert by_id[typed_id].date == date(2026, 9, 21)
    assert by_id[typed_id].amount_primary == Decimal("115.00")
    assert by_id[typed_id].amount_primary_typed == Decimal("115.00")

    # 2. Live Path 4 re-key on USD account for USD user with bank-supplied
    #    conversion: keeps bank-settled amount_primary & amount_account.
    conn_usd, acc_usd = await _eb_account(session, test_user.id, test_workspace.id)
    acc_usd.currency = "USD"
    acc_usd_id = acc_usd.id
    first_bank = _eb_txn(_santander_payload(
        "202609191430250994030001",
        amount="100.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX BANK",
    ))
    row_bank = _bankinter_row(test_user.id, test_workspace.id, acc_usd, first_bank)
    row_bank.amount_primary = Decimal("112.50")
    row_bank.fx_rate_used = Decimal("1.125000")
    row_bank.amount_account = Decimal("112.50")
    row_bank.amount_account_source = ACCOUNT_AMOUNT_FROM_BANK
    session.add(row_bank)
    await session.commit()
    bank_id = row_bank.id

    rev_bank = _eb_txn(_santander_payload(
        "202609191430250994030002",
        amount="100.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX BANK",
    ))
    await _sync_eb_real_fx(conn_usd, "USD", [rev_bank])

    rows_usd = await _account_rows(session, acc_usd_id)
    assert [row.id for row in rows_usd] == [bank_id]
    assert rows_usd[0].date == date(2026, 9, 21)
    assert rows_usd[0].amount_primary == Decimal("112.50")
    assert rows_usd[0].amount_account == Decimal("112.50")
    assert rows_usd[0].amount_account_source == ACCOUNT_AMOUNT_FROM_BANK

    # 3. Deferred complete-fetch reconciliation also restamps rate-derived FX
    #    when collapsing a truncated-fetch revision onto the held row.
    conn_def, acc_def = await _eb_account(session, test_user.id, test_workspace.id)
    acc_def_id = acc_def.id
    first_def = _eb_txn(_santander_payload(
        "202609191430250994040001",
        amount="100.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX DEFERRED",
    ))
    row_def = _bankinter_row(test_user.id, test_workspace.id, acc_def, first_def)
    row_def.notes = "keep note"
    row_def.amount_primary = Decimal("125.00")
    row_def.fx_rate_used = Decimal("1.250000")
    session.add(row_def)
    await session.commit()
    def_id = row_def.id

    rev_def = _eb_txn(_santander_payload(
        "202609191430250994040002",
        amount="100.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA LOJA FX DEFERRED",
    ))
    # Truncated fetch inserts the revised copy alongside the held row.
    await _sync_eb_real_fx(conn_def, "EUR", [rev_def], truncated=True)
    assert len(await _account_rows(session, acc_def_id)) == 2

    # Subsequent complete fetch reconciles onto row_def and refreshes FX.
    conn_def.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb_real_fx(conn_def, "EUR", [rev_def], truncated=False)

    rows_def = await _account_rows(session, acc_def_id)
    assert [row.id for row in rows_def] == [def_id]
    assert rows_def[0].external_id == rev_def.external_id
    assert rows_def[0].notes == "keep note"
    assert rows_def[0].date == date(2026, 9, 21)
    assert rows_def[0].amount_primary == Decimal("200.00")


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_deferred_reconciliation_preserves_adopted_and_edited_dates(
    session: AsyncSession, test_user, test_workspace,
):
    """Deferred complete-fetch reconciliation uses the same date-ownership guard
    as live Path 4 re-key: adopted manual dates and manually edited dates stay
    intact while the provider external_id and raw_data move forward."""
    from app.services.connection_service import ADOPTED_MANUAL_KEY

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    # Row A: manual debit on Sep 19 adopted against a Sep 19 booking (its date
    # matches `entry_date(old_raw)`, so only `ADOPTED_MANUAL_KEY` prevents the
    # deferred reconciliation from moving it to Sep 21).
    first_adopted = _eb_txn(_santander_payload(
        "202609191430250995010001",
        amount="42.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA PADARIA SUL",
    ))
    assert first_adopted.date == date(2026, 9, 19)
    row_adopted = _bankinter_row(test_user.id, test_workspace.id, account, first_adopted)
    row_adopted.date = date(2026, 9, 19)
    row_adopted.effective_date = date(2026, 9, 19)
    row_adopted.raw_data = {**(first_adopted.raw_data or {}), ADOPTED_MANUAL_KEY: True}

    # Row B: synced row whose date the user manually edited from Sep 19 to Sep 18.
    first_edited = _eb_txn(_santander_payload(
        "202609191430250995020001",
        amount="55.00",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA LIVRARIA NORTE",
    ))
    row_edited = _bankinter_row(test_user.id, test_workspace.id, account, first_edited)
    row_edited.date = date(2026, 9, 18)
    row_edited.effective_date = date(2026, 9, 18)
    row_edited.notes = "edited date"

    session.add_all([row_adopted, row_edited])
    await session.commit()
    adopted_id, edited_id = row_adopted.id, row_edited.id

    rev_adopted = _eb_txn(_santander_payload(
        "202609191430250995010002",
        amount="42.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA PADARIA SUL",
    ))
    rev_edited = _eb_txn(_santander_payload(
        "202609191430250995020002",
        amount="55.00",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA LIVRARIA NORTE",
    ))
    assert rev_adopted.date == date(2026, 9, 21)

    # Truncated fetch inserts the revisions alongside the existing rows.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [rev_adopted, rev_edited],
        truncated=True,
    )
    assert len(await _account_rows(session, account_id)) == 4

    # Subsequent complete fetch reconciles both pairs without overwriting Sep 18.
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [rev_adopted, rev_edited],
        truncated=False,
    )

    by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(by_id) == {adopted_id, edited_id}
    assert by_id[adopted_id].external_id == rev_adopted.external_id
    assert by_id[adopted_id].date == date(2026, 9, 19)
    assert by_id[adopted_id].effective_date == date(2026, 9, 19)
    assert by_id[edited_id].external_id == rev_edited.external_id
    assert by_id[edited_id].date == date(2026, 9, 18)
    assert by_id[edited_id].effective_date == date(2026, 9, 18)


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_second_date_revision_after_omitted_transaction_date(
    session: AsyncSession, test_user, test_workspace,
):
    """When a live Enable Banking re-key omits a previously sent
    `transaction_date`, `raw_data` drops the stale date key so a subsequent
    date revision still recognizes the row as tracking the provider date."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    entry_ref = "2026-09-19.1"

    first = _eb_txn(_santander_payload(
        entry_ref,
        booking_date="2026-09-19",
        value_date=None,
        transaction_date="2026-09-19",
        remittance="COMPRA MERCADO CENTRAL",
    ))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    session.add(held)
    await session.commit()
    held_id = held.id

    # Revision 1 omits transaction_date and moves booking_date to Sep 20.
    rev1 = _eb_txn(_santander_payload(
        entry_ref,
        booking_date="2026-09-20",
        value_date=None,
        transaction_date=None,
        remittance="COMPRA MERCADO CENTRAL",
    ))
    assert rev1.date == date(2026, 9, 20)
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [rev1])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].date == date(2026, 9, 20)
    assert rows[0].effective_date == date(2026, 9, 20)
    assert rows[0].raw_data is not None
    assert "transaction_date" not in rows[0].raw_data

    # Revision 2 moves booking_date again to Sep 21: must still refresh.
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    rev2 = _eb_txn(_santander_payload(
        entry_ref,
        booking_date="2026-09-21",
        value_date=None,
        transaction_date=None,
        remittance="COMPRA MERCADO CENTRAL",
    ))
    assert rev2.date == date(2026, 9, 21)
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [rev2])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == rev2.external_id
    assert rows[0].date == date(2026, 9, 21)
    assert rows[0].effective_date == date(2026, 9, 21)


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_pairs_by_longest_prefix(
    session: AsyncSession, test_user, test_workspace,
):
    """#995: Two identical same-day Santander purchases share a 20-char prefix
    only with their own re-issued reference. Pairing by longest common prefix
    keeps each row's category and notes attached to the right purchase even
    when the feed returns them in reverse order."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat_morning = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Morning", icon="tag", color="#000000", is_system=False,
    )
    cat_afternoon = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Afternoon", icon="tag", color="#111111", is_system=False,
    )
    session.add_all([cat_morning, cat_afternoon])

    first_a = _eb_txn(_santander_payload("202609211000001111110001"))
    first_b = _eb_txn(_santander_payload("202609211500002222220001"))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.category_id = cat_morning.id
    held_a.notes = "morning"
    held_a.created_at = datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc)
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, first_b)
    held_b.category_id = cat_afternoon.id
    held_b.notes = "afternoon"
    held_b.created_at = datetime(2026, 9, 21, 15, 0, tzinfo=timezone.utc)
    session.add_all([held_a, held_b])
    await session.commit()
    id_a, id_b = held_a.id, held_b.id

    next_b = _eb_txn(_santander_payload("202609211500002222220002"))
    next_a = _eb_txn(_santander_payload("202609211000001111110002"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [next_b, next_a])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_b}
    assert rows_by_id[id_a].external_id == next_a.external_id
    assert rows_by_id[id_a].category_id == cat_morning.id
    assert rows_by_id[id_a].notes == "morning"
    assert rows_by_id[id_b].external_id == next_b.external_id
    assert rows_by_id[id_b].category_id == cat_afternoon.id
    assert rows_by_id[id_b].notes == "afternoon"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_new_purchase_does_not_steal_held_row(
    session: AsyncSession, test_user, test_workspace,
):
    """#995: A brand-new identical same-day purchase arriving ahead of an
    existing purchase whose trailing sequence was re-issued does not steal the
    held row's category and notes."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_a = _eb_txn(_santander_payload("202609211000001111110001"))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "original purchase"
    session.add(held_a)
    await session.commit()
    id_a = held_a.id

    new_b = _eb_txn(_santander_payload("202609211500002222220001"))
    reissued_a = _eb_txn(_santander_payload("202609211000001111110002"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [new_b, reissued_a])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_ext = {row.external_id: row for row in rows}
    assert set(by_ext) == {new_b.external_id, reissued_a.external_id}
    assert by_ext[reissued_a.external_id].id == id_a
    assert by_ext[reissued_a.external_id].notes == "original purchase"
    assert by_ext[new_b.external_id].notes is None


@pytest.mark.asyncio
@pytest.mark.parametrize("new_first", [True, False], ids=["new_first", "reissued_first"])
async def test_sync_connection_enable_banking_value_date_revision_yields_to_exact_date_twin(
    session: AsyncSession, test_user, test_workspace, new_first,
):
    """A new purchase booked on Sep 22 sharing value_date Sep 21 with a held
    Sep 21 purchase yields to the held purchase's exact-date copy in the same
    fetch, regardless of arrival order."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_a = _eb_txn(_santander_payload(
        "202609211000001111110001", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "day-1 purchase"
    session.add(held_a)
    await session.commit()
    id_a = held_a.id

    new_b = _eb_txn(_santander_payload(
        "202609220900002222220001", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    reissued_a = _eb_txn(_santander_payload(
        "202609211000001111110002", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    batch = [new_b, reissued_a] if new_first else [reissued_a, new_b]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, batch)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_ext = {row.external_id: row for row in rows}
    assert set(by_ext) == {new_b.external_id, reissued_a.external_id}
    assert by_ext[reissued_a.external_id].id == id_a
    assert by_ext[reissued_a.external_id].notes == "day-1 purchase"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_value_date_revision_with_same_day_siblings(
    session: AsyncSession, test_user, test_workspace,
):
    """When two identical rows are held on one day and only one shifts
    booking_date while the other stays (unchanged or re-issued), neither is
    duplicated and each keeps its own identity."""
    # Case 1: Row A shifts Sep 21 -> Sep 22 while unchanged Row C stays on Sep 21.
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_a = _eb_txn(_santander_payload(
        "202609211000001111110001", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    first_c = _eb_txn(_santander_payload(
        "202609211500003333330001", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "shifted"
    held_c = _bankinter_row(test_user.id, test_workspace.id, account, first_c)
    held_c.notes = "unchanged"
    session.add_all([held_a, held_c])
    await session.commit()
    id_a, id_c = held_a.id, held_c.id

    shifted_a = _eb_txn(_santander_payload(
        "202609211000001111110002", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [shifted_a, first_c])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_c}
    assert rows_by_id[id_a].external_id == shifted_a.external_id
    assert rows_by_id[id_c].external_id == first_c.external_id

    # Case 2: Both held on Sep 22 (value Sep 21); one shifts to Sep 21 and the
    # other stays on Sep 22 with a re-issued reference, shifted arriving first.
    conn2, account2 = await _eb_account(session, test_user.id, test_workspace.id)
    account2_id = account2.id
    held_d_txn = _eb_txn(_santander_payload(
        "202609211000001111110001", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    held_e_txn = _eb_txn(_santander_payload(
        "202609211500002222220001", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    held_d = _bankinter_row(test_user.id, test_workspace.id, account2, held_d_txn)
    held_d.notes = "row-d"
    held_e = _bankinter_row(test_user.id, test_workspace.id, account2, held_e_txn)
    held_e.notes = "row-e"
    session.add_all([held_d, held_e])
    await session.commit()
    id_d, id_e = held_d.id, held_e.id

    shifted_d = _eb_txn(_santander_payload(
        "202609211000001111110002", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    stayed_e = _eb_txn(_santander_payload(
        "202609211500002222220002", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [shifted_d, stayed_e])

    rows2_by_id = {row.id: row for row in await _account_rows(session, account2_id)}
    assert set(rows2_by_id) == {id_d, id_e}
    assert rows2_by_id[id_d].external_id == shifted_d.external_id
    assert rows2_by_id[id_d].notes == "row-d"
    assert rows2_by_id[id_e].external_id == stayed_e.external_id
    assert rows2_by_id[id_e].notes == "row-e"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_mixed_exact_and_value_date(
    session: AsyncSession, test_user, test_workspace,
):
    """Held A on Sep 21 and held B on Sep 22 (value Sep 21): when B revises
    booking_date to Sep 21 and arrives ahead of re-issued A, B yields A to A's
    stronger prefix and re-keys B via value_date instead."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_a = _eb_txn(_santander_payload(
        "202609211000001111110001", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    first_b = _eb_txn(_santander_payload(
        "202609211500002222220001", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "row-a"
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, first_b)
    held_b.notes = "row-b"
    session.add_all([held_a, held_b])
    await session.commit()
    id_a, id_b = held_a.id, held_b.id

    revised_b = _eb_txn(_santander_payload(
        "202609211500002222220002", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    reissued_a = _eb_txn(_santander_payload(
        "202609211000001111110002", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [revised_b, reissued_a])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_b}
    assert rows_by_id[id_a].external_id == reissued_a.external_id
    assert rows_by_id[id_a].notes == "row-a"
    assert rows_by_id[id_b].external_id == revised_b.external_id
    assert rows_by_id[id_b].notes == "row-b"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_kwargs", "incoming_kwargs", "sync_kwargs"),
    [
        # Two consecutive-day purchases have different value_dates.
        (
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-22"},
            {},
        ),
        # Two weekend purchases settling Monday share value_date but have
        # distinct transaction_dates.
        (
            {
                "transaction_date": "2026-09-19",
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
            },
            {
                "transaction_date": "2026-09-20",
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
            },
            {},
        ),
        # Booking date shift past Path 4's 3-day window stays a new row.
        (
            {"booking_date": "2026-09-25", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {},
        ),
        # Same day, amount, and generic remittance, but different counterparties.
        (
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "remittance": "COMPRA CARTAO",
                "creditor": {"name": "PINGO DOCE"},
            },
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "remittance": "COMPRA CARTAO",
                "creditor": {"name": "CONTINENTE"},
            },
            {},
        ),
        # Generic remittance with different recipient IBANs stays two rows.
        (
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "remittance": "TRANSFERENCIA",
                "creditor_account": {"iban": "PT50001800030000000000010"},
            },
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "remittance": "TRANSFERENCIA",
                "creditor_account": {"iban": "PT50001800030000000000020"},
            },
            {},
        ),
        # Blank payloads that only share the "Transaction" placeholder never
        # collapse across different booking dates.
        (
            {"booking_date": "2026-09-22", "value_date": "2026-09-21", "remittance": None},
            {"booking_date": "2026-09-21", "value_date": "2026-09-21", "remittance": None},
            {},
        ),
        # Placeholder value_date (<= 1970) never collapses distinct booking dates.
        (
            {"booking_date": "2026-09-22", "value_date": "1970-01-01"},
            {"booking_date": "2026-09-21", "value_date": "1970-01-01"},
            {},
        ),
        # Partial or truncated feeds do not match across revised booking_dates.
        (
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"incomplete": True},
        ),
        (
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"truncated": True},
        ),
    ],
    ids=[
        "different-value-date",
        "different-transaction-date",
        "past-3-day-window",
        "different-counterparty",
        "different-counterparty-iban",
        "placeholder-text-only",
        "placeholder-value-date",
        "incomplete-fetch",
        "truncated-fetch",
    ],
)
async def test_sync_connection_enable_banking_reissued_reference_safeguards(
    session: AsyncSession, test_user, test_workspace,
    held_kwargs, incoming_kwargs, sync_kwargs,
):
    """Distinct transactions that fail value_date, transaction_date, window,
    counterparty, merchant-text, or complete-fetch guards remain separate rows."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_santander_payload("202609211430250992980001", **held_kwargs))
    session.add(_bankinter_row(test_user.id, test_workspace.id, account, first))
    await session.commit()

    second = _eb_txn(_santander_payload("202609211430250992980002", **incoming_kwargs))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [second], **sync_kwargs)

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {first.external_id, second.external_id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_ref", "incoming_ref", "held_booking", "incoming_booking"),
    [
        # Same-day reissued reference with rotated detail lookup transaction_id.
        ("202609211000001111110001", "202609211000001111110002", "2026-09-21", "2026-09-21"),
        # Revised booking_date with shared Santander stem and rotated transaction_id.
        ("202609211430250992980001", "202609211430250992980002", "2026-09-22", "2026-09-21"),
        # Same-day late entry_reference with rotated transaction_id.
        (None, "2026-09-21.1", "2026-09-21", "2026-09-21"),
    ],
    ids=[
        "same-day-reissued-ref",
        "revised-booking-date-shared-stem",
        "same-day-late-ref",
    ],
)
async def test_sync_connection_enable_banking_changed_transaction_id_does_not_veto_rekey(
    session: AsyncSession, test_user, test_workspace,
    held_ref, incoming_ref, held_booking, incoming_booking,
):
    """Enable Banking documents `transaction_id` as a detail-lookup value that
    can change between fetches. Rotating `transaction_id` from `detail-A` to
    `detail-B` must not veto an otherwise valid re-key or insert a duplicate."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_santander_payload(
        held_ref,
        booking_date=held_booking,
        value_date="2026-09-21",
        transaction_id="detail-A",
    ))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    held.notes = "keep me"
    session.add(held)
    await session.commit()
    held_id = held.id

    refetched = _eb_txn(_santander_payload(
        incoming_ref,
        booking_date=incoming_booking,
        value_date="2026-09-21",
        transaction_id="detail-B",
    ))
    assert refetched.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.external_id, row.notes) for row in rows] == [
        (held_id, refetched.external_id, "keep me"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_ref", "incoming_ref", "held_kwargs", "incoming_kwargs"),
    [
        # Santander distinct stems, back-valued (value_date = Sep 21).
        (
            "202609211000001111110001",
            "202609220900002222220001",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Santander distinct stems, forward-valued (value_date = Sep 22).
        (
            "202609211000001111110001",
            "202609220900002222220001",
            {"booking_date": "2026-09-21", "value_date": "2026-09-22"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-22"},
        ),
        # Santander same timestamp, adjacent 6-digit block (5 trailing chars differ).
        (
            "202609211000001111110001",
            "202609211000001111120001",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Date-based sequential references on the same value_date.
        (
            "2026-09-21.1",
            "2026-09-21.2",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Short sequential references without a transaction-specific stem.
        (
            "ref-1",
            "ref-2",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Date-prefixed sequential references (12-char stem < 20).
        (
            "TXN-20260921-0001",
            "TXN-20260921-0002",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Bankinter zero-padded account prefix + sequential counter.
        (
            "000000000000948TAB040031669678",
            "000000000000948TAB040031669999",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Long account prefix + wide zero-padded sequential counter (> 4 digits).
        (
            "LONG-ACCOUNT-PREFIX-HERE-00000001",
            "LONG-ACCOUNT-PREFIX-HERE-00000002",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Long account prefix + wide nonzero sequential counter (> 4 digits).
        (
            "LONG-ACCOUNT-PREFIX-HERE-10000001",
            "LONG-ACCOUNT-PREFIX-HERE-10000002",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Long account prefix + 5-digit nonzero counter (> 4 digits).
        (
            "LONG-ACCOUNT-PREFIX-HERE-12345",
            "LONG-ACCOUNT-PREFIX-HERE-12346",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Date prefix + 16-digit zero-padded counter (not a Santander timestamp+block).
        (
            "20260921-0000000000000001",
            "20260921-0000000000000002",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Date prefix + 16-digit counter with zero transaction block.
        (
            "20260921-1000000000000001",
            "20260921-1000000000000002",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Undelimited long account prefix + wide nonzero sequential counter.
        (
            "LONGACCOUNTPREFIXHERE10000001",
            "LONGACCOUNTPREFIXHERE10000002",
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Short references with equal `transaction_id` (not a cross-fetch anchor).
        (
            "ref-1",
            "ref-2",
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "transaction_id": "detail-shared",
            },
            {
                "booking_date": "2026-09-22",
                "value_date": "2026-09-21",
                "transaction_id": "detail-shared",
            },
        ),
        # Late reference without a ref-stem anchor (even if transaction_id matches).
        (
            None,
            "2026-09-22.1",
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "transaction_id": "detail-shared",
            },
            {
                "booking_date": "2026-09-22",
                "value_date": "2026-09-21",
                "transaction_id": "detail-shared",
            },
        ),
        # Reference-less across booking_dates (back-valued).
        (
            None,
            None,
            {"booking_date": "2026-09-21", "value_date": "2026-09-21"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-21"},
        ),
        # Reference-less across booking_dates (forward-valued).
        (
            None,
            None,
            {"booking_date": "2026-09-21", "value_date": "2026-09-22"},
            {"booking_date": "2026-09-22", "value_date": "2026-09-22"},
        ),
        # Reference-less across booking_dates even with matching transaction_id.
        (
            None,
            None,
            {
                "booking_date": "2026-09-21",
                "value_date": "2026-09-21",
                "transaction_id": "detail-shared",
            },
            {
                "booking_date": "2026-09-22",
                "value_date": "2026-09-21",
                "transaction_id": "detail-shared",
            },
        ),
    ],
    ids=[
        "santander-distinct-stem-back-valued",
        "santander-distinct-stem-forward-valued",
        "santander-adjacent-6-digit-block",
        "date-sequential-ref",
        "short-sequential-ref",
        "date-prefixed-sequential-ref",
        "bankinter-zero-padded-counter",
        "long-zero-padded-delimited-counter",
        "long-nonzero-delimited-counter",
        "five-digit-nonzero-delimited-counter",
        "date-plus-16-zero-padded-counter",
        "date-plus-16-zero-block-counter",
        "undelimited-long-nonzero-counter",
        "short-refs-same-transaction-id",
        "late-ref-same-transaction-id",
        "referenceless-back-valued",
        "referenceless-forward-valued",
        "referenceless-same-transaction-id",
    ],
)
async def test_sync_connection_enable_banking_next_day_purchase_missing_held_stays_two_rows(
    session: AsyncSession, test_user, test_workspace,
    held_ref, incoming_ref, held_kwargs, incoming_kwargs,
):
    """Review on #2071: a held booked purchase missing from a complete fetch
    (for example right at the edge of the sync window) plus a genuine new
    purchase the next day at the same shop, same amount and same value_date
    stays two rows unless an explicit reference-stem anchor ties them
    together (never based on Enable Banking's mutable `transaction_id`)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_santander_payload(held_ref, **held_kwargs))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    held.notes = "day-1 purchase"
    session.add(held)
    await session.commit()

    second = _eb_txn(_santander_payload(incoming_ref, **incoming_kwargs))
    assert second.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [second])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {first.external_id, second.external_id}
    assert next(row for row in rows if row.external_id == first.external_id).notes == (
        "day-1 purchase"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_ref", "incoming_ref", "extra_kwargs"),
    [
        # Santander 4-digit sequence rollover across all 4 trailing digits.
        ("202609211430250992980999", "202609211430250992981000", {}),
        # Santander 6-digit block ending in zero.
        ("202609211430250992900001", "202609211430250992900002", {}),
        # Delimited long stem with variable-width sequence rollover.
        ("20260921143025099298.9", "20260921143025099298.10", {}),
        # Delimited long stem with prefix-sharing variable-width rollover.
        ("20260921143025099298.1", "20260921143025099298.10", {}),
        # Delimited long stem with 4-digit nonzero trailing sequence.
        ("20260921143025099298-1001", "20260921143025099298-1002", {}),
        # Long account prefix with <= 4-digit delimited counter.
        ("LONG-ACCOUNT-PREFIX-HERE-1001", "LONG-ACCOUNT-PREFIX-HERE-1002", {}),
        # Hyphen inside stem + fixed-width 4-digit trailing sequence.
        ("20260921-1430250992980001", "20260921-1430250992980002", {}),
    ],
    ids=[
        "santander-sequence-rollover",
        "santander-block-ending-zero",
        "delimited-long-stem-rollover",
        "delimited-long-stem-prefix-rollover",
        "delimited-long-stem-4-digit-nonzero",
        "delimited-account-prefix-4-digit-nonzero",
        "hyphen-in-stem-fixed-width",
    ],
)
async def test_sync_connection_enable_banking_value_date_revision_tied_anchors(
    session: AsyncSession, test_user, test_workspace,
    held_ref, incoming_ref, extra_kwargs,
):
    """Revised booking_date entries tied by a shared reference stem (varying
    only in a short trailing numeric sequence) re-key onto the held row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-22",
        value_date="2026-09-21",
        **extra_kwargs,
    ))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    held.notes = "keep me"
    session.add(held)
    await session.commit()
    held_id = held.id

    revised = _eb_txn(_santander_payload(
        incoming_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        **extra_kwargs,
    ))
    assert revised.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [revised])

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.external_id, row.notes) for row in rows] == [
        (held_id, revised.external_id, "keep me"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("shifted_first", [True, False], ids=["shifted_first", "exact_first"])
async def test_sync_connection_enable_banking_same_stem_value_date_revision_yields_to_exact_date_twin(
    session: AsyncSession, test_user, test_workspace, shifted_first,
):
    """Even when a revised-booking_date entry shares the 20-char reference stem,
    an unclaimed exact-date twin in the same fetch still claims the held row
    regardless of arrival order."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_a = _eb_txn(_santander_payload(
        "202609211000001111110001", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "day-1 purchase"
    session.add(held_a)
    await session.commit()
    id_a = held_a.id

    shifted = _eb_txn(_santander_payload(
        "202609211000001111110009", booking_date="2026-09-22", value_date="2026-09-21",
    ))
    exact = _eb_txn(_santander_payload(
        "202609211000001111110002", booking_date="2026-09-21", value_date="2026-09-21",
    ))
    batch = [shifted, exact] if shifted_first else [exact, shifted]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, batch)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_ext = {row.external_id: row for row in rows}
    assert set(by_ext) == {shifted.external_id, exact.external_id}
    assert by_ext[exact.external_id].id == id_a
    assert by_ext[exact.external_id].notes == "day-1 purchase"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held_a_ref",
    ["202609211000001111110001", None],
    ids=["date-only-rewritten-ref-on-A", "date-only-late-ref-on-A"],
)
async def test_sync_connection_enable_banking_ref_stem_beats_date_only_match(
    session: AsyncSession, test_user, test_workspace, held_a_ref,
):
    """When two equal purchases exist (A on Sep 21, B on Sep 22 with value_date
    Sep 21) and only B returns with a reissued reference sharing B's stem and
    its booking_date moved to Sep 21 (A's day), sync must re-key B by reference
    stem rather than stealing A's date-only row (even when `transaction_id`
    rotates across fetches)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat_a = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Category A", icon="tag", color="#000000", is_system=False,
    )
    cat_b = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Category B", icon="tag", color="#111111", is_system=False,
    )
    session.add_all([cat_a, cat_b])

    first_a = _eb_txn(_santander_payload(
        held_a_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        transaction_id="detail-A1",
    ))
    first_b = _eb_txn(_santander_payload(
        "202609211500002222220001",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        transaction_id="detail-B1",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.category_id = cat_a.id
    held_a.notes = "purchase A"
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, first_b)
    held_b.category_id = cat_b.id
    held_b.notes = "purchase B"
    session.add_all([held_a, held_b])
    await session.commit()
    id_a, id_b = held_a.id, held_b.id

    revised_b = _eb_txn(_santander_payload(
        "202609211500002222220002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        transaction_id="detail-B2",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [revised_b])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_id = {row.id: row for row in rows}
    assert by_id[id_a].external_id == first_a.external_id
    assert by_id[id_a].category_id == cat_a.id
    assert by_id[id_a].notes == "purchase A"
    row_b = by_id[id_b]
    assert row_b.external_id == revised_b.external_id
    assert row_b.category_id == cat_b.id
    assert row_b.notes == "purchase B"
    assert row_b.raw_data is not None
    assert row_b.raw_data["booking_date"] == "2026-09-21"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_same_day_new_purchase_yields_to_ref_stem_revised_booking_date(
    session: AsyncSession, test_user, test_workspace,
):
    """A date-only new purchase arriving ahead of a ref-stem-anchored
    booking_date revision in the same complete fetch must yield the held row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_b = _eb_txn(_santander_payload(
        "202609211500002222220001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, first_b)
    held_b.notes = "purchase B"
    session.add(held_b)
    await session.commit()
    id_b = held_b.id

    new_same_day = _eb_txn(_santander_payload(
        "202609211000001111110001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    revised_b = _eb_txn(_santander_payload(
        "202609211500002222220002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [new_same_day, revised_b])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_ext = {row.external_id: row for row in rows}
    assert set(by_ext) == {new_same_day.external_id, revised_b.external_id}
    assert by_ext[revised_b.external_id].id == id_b
    assert by_ext[revised_b.external_id].notes == "purchase B"
    assert by_ext[new_same_day.external_id].notes is None


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_out_of_window_held_ref_does_not_block_reissued_claimant(
    session: AsyncSession, test_user, test_workspace,
):
    """An out-of-window held row (4-8 days earlier) whose entry_reference
    happens to equal an incoming re-issued reference must not reserve that
    reference and suppress the reissued claimant, while an in-window held row
    (<= 3 days from the claimant) still reserves its reference."""
    # Case 1: 6-day-old held row (within the 8-day query, outside the 3-day
    # re-key window) must not block `reissued_a` from claiming `held_a`.
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    old_held_txn = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-15",
        value_date="2026-09-15",
    ))
    old_held = _bankinter_row(test_user.id, test_workspace.id, account, old_held_txn)
    old_held.notes = "old sep-15 purchase"

    first_a = _eb_txn(_santander_payload(
        "202609211000001111110001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "sep-21 original"
    session.add_all([old_held, held_a])
    await session.commit()
    id_old, id_a = old_held.id, held_a.id

    new_b = _eb_txn(_santander_payload(
        "202609211500002222220001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    reissued_a = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    old_held.external_id = f"{old_held_txn.external_id}-sep15"
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [new_b, reissued_a])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 3
    by_id = {row.id: row for row in rows}
    assert by_id[id_old].external_id == f"{old_held_txn.external_id}-sep15"
    assert by_id[id_old].notes == "old sep-15 purchase"
    assert by_id[id_a].external_id == reissued_a.external_id
    assert by_id[id_a].notes == "sep-21 original"
    remaining = [row for row in rows if row.id not in (id_old, id_a)]
    assert len(remaining) == 1
    assert remaining[0].external_id == new_b.external_id

    # Case 2: 2-day-old held row (within the 3-day re-key window) still
    # reserves its reference so `exact_for_in_window` pairs with it and
    # `reissued_today` pairs with `held_today` without duplicating either.
    conn2, account2 = await _eb_account(session, test_user.id, test_workspace.id)
    account2_id = account2.id
    in_window_txn = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-19",
        value_date="2026-09-19",
    ))
    today_txn = _eb_txn(_santander_payload(
        "202609211000001111110001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    held_in_window = _bankinter_row(test_user.id, test_workspace.id, account2, in_window_txn)
    held_in_window.notes = "sep-19 purchase"
    held_today = _bankinter_row(test_user.id, test_workspace.id, account2, today_txn)
    held_today.notes = "sep-21 purchase"
    session.add_all([held_in_window, held_today])
    await session.commit()
    id_in_window, id_today = held_in_window.id, held_today.id

    reissued_today = _eb_txn(_santander_payload(
        "202609211500002222220001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    exact_for_in_window = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    await _sync_eb(
        session, conn2, test_workspace.id, test_user.id,
        [reissued_today, exact_for_in_window],
    )

    rows2_by_id = {row.id: row for row in await _account_rows(session, account2_id)}
    assert set(rows2_by_id) == {id_in_window, id_today}
    assert rows2_by_id[id_today].external_id == reissued_today.external_id
    assert rows2_by_id[id_today].notes == "sep-21 purchase"
    assert rows2_by_id[id_in_window].external_id == exact_for_in_window.external_id
    assert rows2_by_id[id_in_window].notes == "sep-19 purchase"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reissued_reference_single_better_claimant_does_not_block_pair(
    session: AsyncSession, test_user, test_workspace,
):
    """When two identical rows are held and one incoming entry happens to share
    a longer prefix with both than the other incoming entry does, the single
    stronger claimant cannot reserve both held rows: both still pair cleanly
    without duplicating either."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    for reference in (
        "000000000000948TAB040031669678",
        "000000000000948TAB040031669999",
    ):
        txn = _eb_txn(_eb_payload(
            reference, "80.00", remittance="COMPRA 4455 PINGO DOCE",
        ))
        session.add(_bankinter_row(test_user.id, test_workspace.id, account, txn))
    await session.commit()

    incoming = [
        _eb_txn(_eb_payload(
            "000000000000948TAB040031673544", "80.00",
            remittance="COMPRA 4455 PINGO DOCE",
        )),
        _eb_txn(_eb_payload(
            "000000000000948TAB040031669700", "80.00",
            remittance="COMPRA 4455 PINGO DOCE",
        )),
    ]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, incoming)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    assert {row.external_id for row in rows} == {txn.external_id for txn in incoming}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stem_row_is_older",
    [True, False],
    ids=["stem-row-older", "stem-row-newer"],
)
async def test_sync_connection_enable_banking_reserves_stem_row_for_stronger_claimant_before_tie_break(
    session: AsyncSession, test_user, test_workspace, stem_row_is_older,
):
    """When the first incoming entry ties on two held rows and a later entry
    outranks it on both while sharing a reference stem with only one of them,
    the stem-matched row is reserved for the later claimant so the tie-break
    assigns the other eligible row instead of swapping both rows' notes and
    categories."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat_a = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Morning", icon="tag", color="#000000", is_system=False,
    )
    cat_b = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Afternoon", icon="tag", color="#111111", is_system=False,
    )
    session.add_all([cat_a, cat_b])

    first_a = _eb_txn(_santander_payload("202609211000001111110001"))
    first_b = _eb_txn(_santander_payload("202609211005002222220001"))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.category_id = cat_a.id
    held_a.notes = "purchase A"
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, first_b)
    held_b.category_id = cat_b.id
    held_b.notes = "purchase B"
    earlier = datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc)
    later = datetime(2026, 9, 21, 10, 5, tzinfo=timezone.utc)
    held_a.created_at = earlier if stem_row_is_older else later
    held_b.created_at = later if stem_row_is_older else earlier
    session.add_all([held_a, held_b])
    await session.commit()
    id_a, id_b = held_a.id, held_b.id

    # `first_entry` ties on both held rows (9-char prefix "202609211", no stem);
    # `stem_entry` outranks it on both (23-char stem match on A, 10-char prefix
    # "2026092110" on B).
    first_entry = _eb_txn(_santander_payload("202609211500003333330001"))
    stem_entry = _eb_txn(_santander_payload("202609211000001111110002"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [first_entry, stem_entry])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_b}
    assert rows_by_id[id_a].external_id == stem_entry.external_id
    assert rows_by_id[id_a].category_id == cat_a.id
    assert rows_by_id[id_a].notes == "purchase A"
    assert rows_by_id[id_b].external_id == first_entry.external_id
    assert rows_by_id[id_b].category_id == cat_b.id
    assert rows_by_id[id_b].notes == "purchase B"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reserves_multiple_stronger_claimants_distinct_stem_rows(
    session: AsyncSession, test_user, test_workspace,
):
    """When three equal rows are held and two later entries each outrank the
    first entry on all three while sharing stems with the first two rows, both
    stem-matched rows are reserved so the first entry lands on the third row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_a = _eb_txn(_santander_payload("202609211000001111110001"))
    first_b = _eb_txn(_santander_payload("202609211005002222220001"))
    first_c = _eb_txn(_santander_payload("202609211009003333330001"))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, first_a)
    held_a.notes = "row A"
    held_a.created_at = datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc)
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, first_b)
    held_b.notes = "row B"
    held_b.created_at = datetime(2026, 9, 21, 10, 5, tzinfo=timezone.utc)
    held_c = _bankinter_row(test_user.id, test_workspace.id, account, first_c)
    held_c.notes = "row C"
    held_c.created_at = datetime(2026, 9, 21, 10, 9, tzinfo=timezone.utc)
    session.add_all([held_a, held_b, held_c])
    await session.commit()
    id_a, id_b, id_c = held_a.id, held_b.id, held_c.id

    entry_c = _eb_txn(_santander_payload("202609211500004444440001"))
    entry_a = _eb_txn(_santander_payload("202609211000001111110002"))
    entry_b = _eb_txn(_santander_payload("202609211005002222220002"))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [entry_c, entry_a, entry_b],
    )

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_b, id_c}
    assert (rows_by_id[id_a].external_id, rows_by_id[id_a].notes) == (
        entry_a.external_id, "row A",
    )
    assert (rows_by_id[id_b].external_id, rows_by_id[id_b].notes) == (
        entry_b.external_id, "row B",
    )
    assert (rows_by_id[id_c].external_id, rows_by_id[id_c].notes) == (
        entry_c.external_id, "row C",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_stem_booking", "exact_remittance"),
    [
        ("2026-09-21", "COMPRA  4658 7737589 LISBOA"),
        ("2026-09-22", "COMPRA  4658 7737589"),
    ],
    ids=["exact-date-stem-yields", "value-date-stem-yields"],
)
async def test_sync_connection_enable_banking_late_ref_falls_back_after_stem_match_yields(
    session: AsyncSession, test_user, test_workspace, held_stem_booking, exact_remittance,
):
    """When a late-reference entry matches its own reference-less held row and
    also shares a reference stem with another held row reserved for a later
    exact-reference entry, both stem picks yield and Path 4 still falls back to
    the valid late-reference match instead of inserting a duplicate."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat_late = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Late Ref", icon="tag", color="#000000", is_system=False,
    )
    cat_exact = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Exact Ref", icon="tag", color="#111111", is_system=False,
    )
    session.add_all([cat_late, cat_exact])

    first_late = _eb_txn(_santander_payload(
        None, booking_date="2026-09-21", value_date="2026-09-21",
    ))
    first_stem = _eb_txn(_santander_payload(
        "202609211500002222220001",
        booking_date=held_stem_booking,
        value_date="2026-09-21",
    ))
    held_late = _bankinter_row(test_user.id, test_workspace.id, account, first_late)
    held_late.category_id = cat_late.id
    held_late.notes = "late ref row"
    held_stem = _bankinter_row(test_user.id, test_workspace.id, account, first_stem)
    held_stem.category_id = cat_exact.id
    held_stem.notes = "exact ref row"
    session.add_all([held_late, held_stem])
    await session.commit()
    id_late, id_stem = held_late.id, held_stem.id

    late_entry = _eb_txn(_santander_payload(
        "202609211500002222220002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
    ))
    exact_entry = _eb_txn(_santander_payload(
        "202609211500002222220001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance=exact_remittance,
    ))
    assert exact_entry.external_id != first_stem.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [late_entry, exact_entry])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_late, id_stem}
    assert rows_by_id[id_late].external_id == late_entry.external_id
    assert rows_by_id[id_late].category_id == cat_late.id
    assert rows_by_id[id_late].notes == "late ref row"
    assert rows_by_id[id_stem].external_id == exact_entry.external_id
    assert rows_by_id[id_stem].category_id == cat_exact.id
    assert rows_by_id[id_stem].notes == "exact ref row"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_ref", "reissued_ref", "reissued_booking"),
    [
        ("202609211000001111110001", "202609211000001111110002", "2026-09-21"),
        ("202609211000001111110001", "202609211000001111110002", "2026-09-22"),
        (_BANKINTER_REFS[0], _BANKINTER_REFS[1], "2026-09-21"),
    ],
    ids=[
        "santander-stem-same-day",
        "santander-stem-value-date",
        "bankinter-rewritten-same-day",
    ],
)
async def test_sync_connection_enable_banking_pending_settled_entry_does_not_reserve_booked_row(
    session: AsyncSession, test_user, test_workspace,
    held_ref, reissued_ref, reissued_booking,
):
    """A later entry that settles its own stored pending row through Path 2
    never reaches Path 4, so it must not reserve a booked ALPHA row even when
    it carries ALPHA's old entry_reference."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat_alpha = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Alpha Market", icon="tag", color="#000000", is_system=False,
    )
    cat_beta = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Beta Bakery", icon="tag", color="#111111", is_system=False,
    )
    session.add_all([cat_alpha, cat_beta])

    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_alpha = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_alpha.category_id = cat_alpha.id
    held_alpha.notes = "alpha note"

    beta_pending_raw = {
        **_santander_payload(
            None,
            booking_date="2026-09-21",
            value_date="2026-09-21",
            remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
        ),
        "status": "PDNG",
    }
    beta_pending_txn = _eb_txn(beta_pending_raw)
    held_beta_pending = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        beta_pending_txn.external_id,
        beta_pending_txn.raw_data,
        str(beta_pending_txn.amount),
        description=beta_pending_txn.description,
        original_description=beta_pending_txn.description,
        date=beta_pending_txn.date,
        currency=beta_pending_txn.currency,
        status="pending",
        category_id=cat_beta.id,
        notes="beta note",
    )
    session.add_all([held_alpha, held_beta_pending])
    await session.commit()
    id_alpha, id_beta = held_alpha.id, held_beta_pending.id

    reissued_alpha = _eb_txn(_santander_payload(
        reissued_ref,
        booking_date=reissued_booking,
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    booked_beta = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [reissued_alpha, booked_beta],
    )

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_alpha, id_beta}
    assert rows_by_id[id_alpha].external_id == reissued_alpha.external_id
    assert rows_by_id[id_alpha].status == "posted"
    assert rows_by_id[id_alpha].category_id == cat_alpha.id
    assert rows_by_id[id_alpha].notes == "alpha note"
    assert rows_by_id[id_beta].external_id == booked_beta.external_id
    assert rows_by_id[id_beta].status == "posted"
    assert rows_by_id[id_beta].category_id == cat_beta.id
    assert rows_by_id[id_beta].notes == "beta note"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_exact_ref_entry_without_pending_still_reserves_booked_row(
    session: AsyncSession, test_user, test_workspace,
):
    """Control case: without a matching pending row for the compatible enriched
    exact-ref entry, it actually reaches Path 4 and keeps exact-reference
    priority over ALPHA's reissued reference."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_ref = "202609211000001111110001"
    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_alpha = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_alpha.notes = "alpha note"
    session.add(held_alpha)
    await session.commit()
    id_alpha = held_alpha.id

    reissued_alpha = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    booked_beta = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [reissued_alpha, booked_beta],
    )

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_ext = {row.external_id: row for row in rows}
    assert set(by_ext) == {reissued_alpha.external_id, booked_beta.external_id}
    assert by_ext[booked_beta.external_id].id == id_alpha
    assert by_ext[reissued_alpha.external_id].id != id_alpha


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exact_ref_first",
    [False, True],
    ids=["other-beta-settles-pending-first", "exact-ref-beta-settles-pending-first"],
)
async def test_sync_connection_enable_banking_single_pending_row_excludes_only_first_settling_claimant(
    session: AsyncSession, test_user, test_workspace, exact_ref_first,
):
    """Pending settlement is 1:1 in batch order: when two later enriched ALPHA
    entries both match a single stored pending row, only the first one settles
    it through Path 2; the second still reaches Path 4 and keeps exact-ref
    priority when it carries ALPHA's old reference."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_ref = "202609211000001111110001"

    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_alpha = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_alpha.notes = "alpha note"

    beta_pending_txn = _eb_txn({
        **_santander_payload(
            None,
            booking_date="2026-09-21",
            value_date="2026-09-21",
            remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
        ),
        "status": "PDNG",
    })
    held_beta_pending = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        beta_pending_txn.external_id,
        beta_pending_txn.raw_data,
        str(beta_pending_txn.amount),
        description=beta_pending_txn.description,
        original_description=beta_pending_txn.description,
        date=beta_pending_txn.date,
        currency=beta_pending_txn.currency,
        status="pending",
        notes="beta pending",
    )
    session.add_all([held_alpha, held_beta_pending])
    await session.commit()
    id_alpha, id_beta_pending = held_alpha.id, held_beta_pending.id

    reissued_alpha = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    beta_other = _eb_txn(_santander_payload(
        "202609211500009999990001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    beta_exact_ref = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    batch = (
        [reissued_alpha, beta_exact_ref, beta_other]
        if exact_ref_first
        else [reissued_alpha, beta_other, beta_exact_ref]
    )
    await _sync_eb(session, conn, test_workspace.id, test_user.id, batch)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 3
    by_ext = {row.external_id: row for row in rows}
    assert set(by_ext) == {
        reissued_alpha.external_id,
        beta_other.external_id,
        beta_exact_ref.external_id,
    }
    if exact_ref_first:
        assert by_ext[reissued_alpha.external_id].id == id_alpha
        assert by_ext[reissued_alpha.external_id].notes == "alpha note"
        assert by_ext[beta_exact_ref.external_id].id == id_beta_pending
        assert by_ext[beta_exact_ref.external_id].notes == "beta pending"
        assert by_ext[beta_other.external_id].id not in {id_alpha, id_beta_pending}
    else:
        assert by_ext[beta_other.external_id].id == id_beta_pending
        assert by_ext[beta_other.external_id].notes == "beta pending"
        assert by_ext[beta_exact_ref.external_id].id == id_alpha
        assert by_ext[reissued_alpha.external_id].id not in {id_alpha, id_beta_pending}


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_manual_adopted_entry_does_not_reserve_booked_row(
    session: AsyncSession, test_user, test_workspace,
):
    """A later entry that adopts its own manual row in Pass 2 never reaches
    Path 4 and must not reserve ALPHA's booked row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_ref = "202609211000001111110001"

    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_alpha = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_alpha.notes = "alpha note"

    manual_beta = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id=None,
        description="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
        amount=Decimal("71.40"),
        date=date(2026, 9, 21),
        effective_date=date(2026, 9, 21),
        type="debit",
        currency="EUR",
        source="manual",
        status="posted",
        notes="manual beta",
    )
    session.add_all([held_alpha, manual_beta])
    await session.commit()
    id_alpha, id_manual = held_alpha.id, manual_beta.id

    reissued_alpha = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    booked_beta = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [reissued_alpha, booked_beta],
    )

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_alpha, id_manual}
    assert rows_by_id[id_alpha].external_id == reissued_alpha.external_id
    assert rows_by_id[id_alpha].notes == "alpha note"
    assert rows_by_id[id_manual].external_id == booked_beta.external_id
    assert rows_by_id[id_manual].notes == "manual beta"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_payload_date_pending_settlement_does_not_reserve_booked_row(
    session: AsyncSession, test_user, test_workspace,
):
    """When a compatible exact-ref entry's pending row was stored under its
    booking_date only and settles via Path 2's Enable Banking payload-date
    fallback (`_eb_same_entry_day`), it is still excluded from reserving
    ALPHA's booked row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_ref = "202609211000001111110001"

    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_alpha = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_alpha.notes = "alpha note"

    beta_pending_txn = _eb_txn({
        **_santander_payload(
            None,
            booking_date="2026-09-23",
            value_date=None,
            remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
        ),
        "status": "PDNG",
    })
    held_beta_pending = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        beta_pending_txn.external_id,
        beta_pending_txn.raw_data,
        str(beta_pending_txn.amount),
        description=beta_pending_txn.description,
        original_description=beta_pending_txn.description,
        date=date(2026, 9, 23),
        currency=beta_pending_txn.currency,
        status="pending",
        notes="beta payload-date pending",
    )
    session.add_all([held_alpha, held_beta_pending])
    await session.commit()
    id_alpha, id_beta = held_alpha.id, held_beta_pending.id

    reissued_alpha = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    booked_beta = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-23",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [reissued_alpha, booked_beta],
    )

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_alpha, id_beta}
    assert rows_by_id[id_alpha].external_id == reissued_alpha.external_id
    assert rows_by_id[id_alpha].notes == "alpha note"
    assert rows_by_id[id_beta].external_id == booked_beta.external_id
    assert rows_by_id[id_beta].status == "posted"
    assert rows_by_id[id_beta].notes == "beta payload-date pending"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_referenceless_same_day_repeat_stays_two_rows(
    session: AsyncSession, test_user, test_workspace,
):
    """Identical reference-less booked purchases on the same day keep separate
    rows across complete multi-copy fetches, single-copy truncated replays
    (where the provider occurrence counter resets to `first.external_id`), and
    multi-copy truncated fetches."""
    from app.providers.enable_banking import _repeat_external_id

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first_raw = _santander_payload(None, booking_date="2026-09-21", value_date="2026-09-21")
    first = _eb_txn(first_raw)
    second = replace(first, external_id=_repeat_external_id(first.external_id, 1))
    session.add(_bankinter_row(test_user.id, test_workspace.id, account, first))
    await session.commit()

    # Complete fetch returning both copies keeps both rows.
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [first, second])
    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {first.external_id, second.external_id}

    # Single-copy truncated replay emits `first.external_id` (occurrence counter
    # resets per fetch): matches the existing first row and preserves the second.
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [first], truncated=True
    )
    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {first.external_id, second.external_id}

    # Multi-copy truncated fetch containing a third identical purchase emits
    # `_repeat_external_id(first.external_id, 2)` and inserts it separately.
    third = replace(first, external_id=_repeat_external_id(first.external_id, 2))
    conn.last_sync_at = datetime(2026, 9, 25, 13, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [first, second, third], truncated=True
    )
    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {
        first.external_id, second.external_id, third.external_id
    }


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_rekeys_explicit_transaction_date_without_value_date(
    session: AsyncSession, test_user, test_workspace,
):
    """A booked entry with an unchanged explicit `transaction_date` and no
    `value_date` still re-keys through the same-day path when its reference
    rotates and `booking_date` is revised (#995)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_santander_payload(
        "202609211430250992980001",
        booking_date="2026-09-22",
        value_date=None,
        transaction_date="2026-09-21",
    ))
    held = _bankinter_row(test_user.id, test_workspace.id, account, first)
    held.notes = "explicit txn date"
    session.add(held)
    await session.commit()
    held_id = held.id

    second = _eb_txn(_santander_payload(
        "202609211430250992980002",
        booking_date="2026-09-23",
        value_date=None,
        transaction_date="2026-09-21",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [second])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 1
    assert rows[0].id == held_id
    assert rows[0].external_id == second.external_id
    assert rows[0].notes == "explicit txn date"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_unrelated_pending_gamma_does_not_skip_pending_beta_insert(
    session: AsyncSession, test_user, test_workspace,
):
    """An unrelated same-day pending GAMMA row must not make the batch
    simulation skip inserting pending BETA: BETA still inserts and posted
    BETA settles it in Path 2 instead of reserving ALPHA's booked row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_alpha_ref = "202609211000001111110001"

    alpha_first = _eb_txn(_santander_payload(
        held_alpha_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_alpha = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_alpha.notes = "alpha note"

    gamma_pending_txn = _eb_txn(
        {
            **_santander_payload(
                "202609211200003333330001",
                booking_date="2026-09-21",
                value_date="2026-09-21",
                remittance="COMPRA GAMMA PHARMACY",
            ),
            "status": "PDNG",
        },
        status="pending",
    )
    held_gamma = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        gamma_pending_txn.external_id,
        gamma_pending_txn.raw_data,
        str(gamma_pending_txn.amount),
        description=gamma_pending_txn.description,
        original_description=gamma_pending_txn.description,
        date=gamma_pending_txn.date,
        currency=gamma_pending_txn.currency,
        status="pending",
        notes="gamma pending",
    )
    session.add_all([held_alpha, held_gamma])
    await session.commit()
    id_alpha, id_gamma = held_alpha.id, held_gamma.id

    reissued_alpha = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    pending_beta = _eb_txn(
        {
            **_santander_payload(
                "202609211400004444440001",
                booking_date="2026-09-21",
                value_date="2026-09-21",
                remittance="COMPRA BETA BAKERY",
            ),
            "status": "PDNG",
        },
        status="pending",
    )
    posted_beta = _eb_txn(_santander_payload(
        held_alpha_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA BETA BAKERY",
    ))
    # Verify lookahead directly: posted_beta (index 1 in remaining_batch) must
    # resolve to the synthetic simulated pending_beta row (`resolved[1] is None`),
    # not be absent from `resolved` (which would happen if pending_beta's
    # simulated insert were skipped).
    from app.services.connection_service import _eb_earlier_resolved_claimants

    batch = [reissued_alpha, pending_beta, posted_beta]
    incoming_ids = {t.external_id for t in batch}
    resolved, _ = await _eb_earlier_resolved_claimants(
        session,
        account_id,
        reissued_alpha,
        [pending_beta, posted_beta],
        full_batch=batch,
        matched_incoming_ids=set(),
        incoming_external_ids=incoming_ids,
        live_external_ids=incoming_ids,
        eb_payload_dates=True,
    )
    assert 1 in resolved and resolved[1] is None

    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        batch,
    )

    rows = await _account_rows(session, account_id)
    assert len(rows) == 3
    by_id = {row.id: row for row in rows}
    assert by_id[id_alpha].external_id == reissued_alpha.external_id
    assert by_id[id_alpha].notes == "alpha note"
    assert by_id[id_gamma].status == "pending"
    assert by_id[id_gamma].notes == "gamma pending"
    beta_rows = [row for row in rows if row.id not in {id_alpha, id_gamma}]
    assert len(beta_rows) == 1
    assert beta_rows[0].external_id == posted_beta.external_id
    assert beta_rows[0].status == "posted"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_lookahead_uses_ordered_sync_batch(
    session: AsyncSession, test_user, test_workspace,
):
    """When a feed lists [reissue_A, referenceless_D, exact_ref_B], live sync
    reorders Enable Banking entries via `_order_sync_batch` so exact_ref_B runs
    before referenceless_D. Lookahead must run in that same ordered sequence so
    exact_ref_B settles the pending hold first and releases held_booked for
    reissue_A instead of letting referenceless_D steal the hold in lookahead."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_ref = "202609211000001111110001"

    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_booked = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_booked.notes = "booked alpha"

    beta_pending_txn = _eb_txn({
        **_santander_payload(
            None,
            booking_date="2026-09-21",
            value_date="2026-09-21",
            remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
        ),
        "status": "PDNG",
    })
    held_pending = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        beta_pending_txn.external_id,
        beta_pending_txn.raw_data,
        str(beta_pending_txn.amount),
        description=beta_pending_txn.description,
        original_description=beta_pending_txn.description,
        date=beta_pending_txn.date,
        currency=beta_pending_txn.currency,
        status="pending",
        notes="beta hold",
    )
    session.add_all([held_booked, held_pending])
    await session.commit()
    id_booked, id_pending = held_booked.id, held_pending.id

    entry_a = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    # Reference-less booking listed BEFORE exact-ref entry_b in the raw feed:
    # live sync moves exact-ref entry_b ahead of refless_d via _order_sync_batch.
    refless_d = _eb_txn(_santander_payload(
        None,
        booking_date="2026-09-23",
        value_date="2026-09-23",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    entry_b = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))

    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [entry_a, refless_d, entry_b],
    )

    rows = await _account_rows(session, account_id)
    assert len(rows) == 3
    by_ext = {row.external_id: row for row in rows}
    assert by_ext[entry_a.external_id].id == id_booked
    assert by_ext[entry_a.external_id].notes == "booked alpha"
    assert by_ext[entry_b.external_id].id == id_pending
    assert by_ext[entry_b.external_id].status == "posted"
    assert by_ext[entry_b.external_id].notes == "beta hold"
    assert refless_d.external_id in by_ext


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "include_settler",
    [True, False],
    ids=["with-path6-settler-D", "without-settler-D"],
)
async def test_sync_connection_enable_banking_path6_hold_settlement_keeps_exact_ref_claimant(
    session: AsyncSession, test_user, test_workspace, include_settler: bool,
):
    """When entry D settles a pending hold via Path 6 before entry B arrives,
    B no longer settles that hold in Path 2 and still reserves its exact-ref
    booked row against A. Without D, B settles the hold and A takes the
    booked row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_ref = "202609211000001111110001"

    alpha_first = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    held_booked = _bankinter_row(test_user.id, test_workspace.id, account, alpha_first)
    held_booked.notes = "booked alpha"

    beta_pending_txn = _eb_txn({
        **_santander_payload(
            None,
            booking_date="2026-09-21",
            value_date="2026-09-21",
            remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
        ),
        "status": "PDNG",
    })
    held_pending = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        beta_pending_txn.external_id,
        beta_pending_txn.raw_data,
        str(beta_pending_txn.amount),
        description=beta_pending_txn.description,
        original_description=beta_pending_txn.description,
        date=beta_pending_txn.date,
        currency=beta_pending_txn.currency,
        status="pending",
        notes="beta hold",
    )
    session.add_all([held_booked, held_pending])
    await session.commit()
    id_booked, id_pending = held_booked.id, held_pending.id

    entry_a = _eb_txn(_santander_payload(
        "202609211000001111110002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    entry_d = _eb_txn(_santander_payload(
        "202609231800007777770001",
        booking_date="2026-09-23",
        value_date="2026-09-23",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    entry_b = _eb_txn(_santander_payload(
        held_ref,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET LISBOA PORTUGAL CENTRO LOJA",
    ))
    batch = [entry_a, entry_d, entry_b] if include_settler else [entry_a, entry_b]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, batch)

    rows = await _account_rows(session, account_id)
    by_ext = {row.external_id: row for row in rows}
    if include_settler:
        assert len(rows) == 3
        assert by_ext[entry_d.external_id].id == id_pending
        assert by_ext[entry_d.external_id].notes == "beta hold"
        assert by_ext[entry_b.external_id].id == id_booked
        assert by_ext[entry_b.external_id].notes == "booked alpha"
        assert by_ext[entry_a.external_id].id not in {id_booked, id_pending}
    else:
        assert len(rows) == 2
        assert by_ext[entry_b.external_id].id == id_pending
        assert by_ext[entry_b.external_id].notes == "beta hold"
        assert by_ext[entry_a.external_id].id == id_booked
        assert by_ext[entry_a.external_id].notes == "booked alpha"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_later_value_date_stem_claimant_does_not_block_date_only_match(
    session: AsyncSession, test_user, test_workspace,
):
    """A later entry L that will re-key row B through the higher-priority
    value-date stem pool must not reserve row A in the date-only fallback
    pool against current entry X."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    row_a_txn = _eb_txn(_santander_payload(
        "202609211430250992980001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA COFFEE SHOP",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, row_a_txn)
    held_a.notes = "row A"

    row_b_txn = _eb_txn(_santander_payload(
        "202609211430250992990001",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA COFFEE SHOP",
    ))
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, row_b_txn)
    held_b.notes = "row B"

    session.add_all([held_a, held_b])
    await session.commit()
    id_a, id_b = held_a.id, held_b.id

    entry_x = _eb_txn(_santander_payload(
        "999999999999999999990001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA COFFEE SHOP",
    ))
    entry_l = _eb_txn(_santander_payload(
        "202609211430250992990002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA COFFEE SHOP",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [entry_x, entry_l])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_b}
    assert rows_by_id[id_a].external_id == entry_x.external_id
    assert rows_by_id[id_a].notes == "row A"
    assert rows_by_id[id_b].external_id == entry_l.external_id
    assert rows_by_id[id_b].notes == "row B"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_later_claimant_with_higher_prefix_sibling_does_not_block_alpha(
    session: AsyncSession, test_user, test_workspace,
):
    """Held A (`BANK-10001`, no creditor) and held B (`BANK-10098`, creditor
    BETA) share a date and remittance. ALPHA's reissue `OTHER-1` can match only
    A, while BETA's later `BANK-10099` ranks B strictly higher than A by
    reference prefix even without a qualifying stem. BETA must not reserve A
    away from `OTHER-1`."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    row_a_txn = _eb_txn(_santander_payload(
        "BANK-10001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    ))
    held_a = _bankinter_row(test_user.id, test_workspace.id, account, row_a_txn)
    held_a.notes = "row A"

    row_b_payload = _santander_payload(
        "BANK-10098",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    )
    row_b_payload["creditor"] = {"name": "BETA"}
    row_b_txn = _eb_txn(row_b_payload)
    held_b = _bankinter_row(test_user.id, test_workspace.id, account, row_b_txn)
    held_b.notes = "row B"

    session.add_all([held_a, held_b])
    await session.commit()
    id_a, id_b = held_a.id, held_b.id

    alpha_payload = _santander_payload(
        "OTHER-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    )
    alpha_payload["creditor"] = {"name": "ALPHA"}
    alpha_txn = _eb_txn(alpha_payload)

    beta_payload = _santander_payload(
        "BANK-10099",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    )
    beta_payload["creditor"] = {"name": "BETA"}
    beta_txn = _eb_txn(beta_payload)

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [alpha_txn, beta_txn])

    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {id_a, id_b}
    assert rows_by_id[id_a].external_id == alpha_txn.external_id
    assert rows_by_id[id_a].notes == "row A"
    assert rows_by_id[id_b].external_id == beta_txn.external_id
    assert rows_by_id[id_b].notes == "row B"


def test_sim_rekey_path4_reserves_at_most_one_row_per_claimant():
    """`_sim_rekey_path4` must mirror `_pick_eb_rewritten_ref_match`'s
    one-row-per-claimant reservation: when one later `BETA-13` outranks
    `OTHER-1` on both `BETA-11` and `BETA-12`, `BETA-13` reserves only one row
    and `OTHER-1` still re-keys the other."""
    from app.services.connection_service import _sim_rekey_path4, _sim_row_from_incoming

    held_1 = _sim_row_from_incoming(_eb_txn(_santander_payload(
        "BETA-11",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    )))
    held_1.row_id = uuid.uuid4()
    held_2 = _sim_row_from_incoming(_eb_txn(_santander_payload(
        "BETA-12",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    )))
    held_2.row_id = uuid.uuid4()

    other_1 = _eb_txn(_santander_payload(
        "OTHER-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    ))
    beta_13 = _eb_txn(_santander_payload(
        "BETA-13",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    ))
    picked = _sim_rekey_path4(
        [held_1, held_2],
        other_1,
        [beta_13],
        incoming_external_ids={other_1.external_id, beta_13.external_id},
        live_external_ids={other_1.external_id, beta_13.external_id},
    )
    assert picked is not None
    assert picked.row_id == held_2.row_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_lookahead_honors_path5_local_import_before_path6(
    session: AsyncSession, test_user, test_workspace,
):
    """When an earlier entry `D` in the simulated lookahead matches an
    unclaimed local import row (Path 5), the lookahead must not run simulated
    Path 6 to settle a pending hold that live sync leaves pending."""
    from app.services.connection_service import _eb_earlier_resolved_claimants

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    hold_payload = _santander_payload(
        "HOLD-REF-1",
        booking_date="2026-09-19",
        value_date="2026-09-19",
        remittance="COMPRA CAFE",
    )
    hold_payload["status"] = "PDNG"
    hold_txn = _eb_txn(hold_payload, status="pending")
    held_pending = _bankinter_row(test_user.id, test_workspace.id, account, hold_txn)
    held_pending.status = "pending"

    local_import = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        external_id=None,
        description="COMPRA CAFE",
        original_description="COMPRA CAFE",
        amount=hold_txn.amount,
        currency=hold_txn.currency,
        date=date(2026, 9, 21),
        effective_date=date(2026, 9, 21),
        type=hold_txn.type,
        status="posted",
        source="ofx",
    )
    session.add_all([held_pending, local_import])
    await session.commit()
    local_id = local_import.id

    entry_a = _eb_txn(_santander_payload(
        "ALPHA-NEW",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA OTHER",
    ))
    entry_d = _eb_txn(_santander_payload(
        "D-REF-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA CAFE",
    ))
    # Later entry carries the pending hold's exact reference; because D claims
    # `local_import` in Path 5 rather than settling `held_pending` in Path 6,
    # `held_pending` keeps its reference and is NOT marked replaced before turn 1.
    entry_later = _eb_txn(_santander_payload(
        "HOLD-REF-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA CAFE",
    ))
    batch = [entry_d, entry_later]
    live_ids = {entry_a.external_id, entry_d.external_id, entry_later.external_id}
    resolved, replaced_turns = await _eb_earlier_resolved_claimants(
        session,
        account_id,
        entry_a,
        batch,
        full_batch=[entry_a, *batch],
        matched_incoming_ids=set(),
        incoming_external_ids=live_ids,
        live_external_ids=live_ids,
        eb_payload_dates=True,
    )
    assert resolved.get(0) == local_id
    # Turn 0 claimed `local_import` instead of settling `held_pending`, so
    # `held_pending` was NOT replaced before turn 1 (turn 1 itself settles it).
    assert replaced_turns.get(held_pending.id, 1) >= 1


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_complete_fetch_reconciles_truncated_revised_booking_date(
    session: AsyncSession, test_user, test_workspace,
):
    """A truncated Enable Banking fetch defers re-keying a revised booking date,
    temporarily inserting a second row. The next complete fetch must reconcile
    the unambiguous value-date revision back into one row while preserving user
    edits (and leaving both rows intact if both carry distinct user edits)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    # Pair 1: user edited the original row; truncated fetch inserts pristine revised copy.
    orig_txn = _eb_txn(_santander_payload(
        "202609211430250992990001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA COFFEE SHOP",
    ))
    orig_row = _bankinter_row(test_user.id, test_workspace.id, account, orig_txn)
    orig_row.notes = "morning espresso"

    # Pair 2: both original and revised copy carry user edits -> keep both.
    conflict_orig_txn = _eb_txn(_santander_payload(
        "202609211430250888880001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA BOOKSTORE",
        amount="35.00",
    ))
    conflict_orig = _bankinter_row(test_user.id, test_workspace.id, account, conflict_orig_txn)
    conflict_orig.notes = "user note old"

    session.add_all([orig_row, conflict_orig])
    await session.commit()
    orig_id, conflict_orig_id = orig_row.id, conflict_orig.id

    revised_txn = _eb_txn(_santander_payload(
        "202609211430250992990002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA COFFEE SHOP",
    ))
    conflict_revised_txn = _eb_txn(_santander_payload(
        "202609211430250888880002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA BOOKSTORE",
        amount="35.00",
    ))

    # Sync 2 (truncated): guard defers re-keying, inserting both revised rows.
    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [revised_txn, conflict_revised_txn],
        truncated=True,
    )
    rows_after_trunc = await _account_rows(session, account_id)
    assert len(rows_after_trunc) == 4
    conflict_new = next(r for r in rows_after_trunc if r.external_id == conflict_revised_txn.external_id)
    conflict_new.notes = "user note new"
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    conflict_new_id = conflict_new.id

    # Sync 3 (complete): Pair 1 merges into `orig_id` preserving `notes` and
    # taking `revised_txn.external_id`; Pair 2 keeps both user-edited rows.
    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [revised_txn, conflict_revised_txn],
        truncated=False,
    )
    rows_by_id = {row.id: row for row in await _account_rows(session, account_id)}
    assert set(rows_by_id) == {orig_id, conflict_orig_id, conflict_new_id}
    assert rows_by_id[orig_id].external_id == revised_txn.external_id
    assert rows_by_id[orig_id].date == revised_txn.date
    orig_raw = rows_by_id[orig_id].raw_data
    assert isinstance(orig_raw, dict)
    assert orig_raw["booking_date"] == "2026-09-22"
    assert rows_by_id[orig_id].notes == "morning espresso"
    assert rows_by_id[conflict_orig_id].notes == "user note old"
    assert rows_by_id[conflict_new_id].notes == "user note new"


@pytest.mark.asyncio
async def test_eb_lookahead_stops_reserving_ref_when_settlement_takes_external_id(
    session: AsyncSession, test_user, test_workspace,
):
    """When a simulated Path 2 settlement updates a pending hold's `external_id`
    to a batch entry's ID without changing `entry_reference`, `replaced_ref_turns`
    must record that turn so later claimants on the same reference are no longer
    suppressed by the settled hold."""
    from app.services.connection_service import _eb_earlier_resolved_claimants

    _, account = await _eb_account(session, test_user.id, test_workspace.id)

    hold_payload = _santander_payload(
        "SAME-REF-99",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    )
    hold_payload.pop("booking_date", None)
    hold_payload["status"] = "PDNG"
    hold_txn = _eb_txn(hold_payload, status="pending")
    held_pending = _bankinter_row(test_user.id, test_workspace.id, account, hold_txn)
    held_pending.status = "pending"
    session.add(held_pending)
    await session.commit()

    posted_settling = _eb_txn(_santander_payload(
        "SAME-REF-99",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    ))
    assert hold_txn.external_id != posted_settling.external_id
    current_txn = _eb_txn(_santander_payload(
        "OTHER-REF-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    ))
    later_claimant = _eb_txn(_santander_payload(
        "SAME-REF-99",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA SHOP",
    ))
    later_claimant.external_id = "eb-later-claimant"

    incoming_ids = {current_txn.external_id, posted_settling.external_id, later_claimant.external_id}
    resolved, replaced_turns = await _eb_earlier_resolved_claimants(
        session,
        account.id,
        current_txn,
        [posted_settling, later_claimant],
        full_batch=[current_txn, posted_settling, later_claimant],
        matched_incoming_ids=set(),
        incoming_external_ids=incoming_ids,
        live_external_ids=incoming_ids,
        eb_payload_dates=True,
    )
    assert resolved.get(0) == held_pending.id
    assert replaced_turns.get(held_pending.id) == 0


@pytest.mark.asyncio
async def test_eb_lookahead_pending_entry_honors_path5_local_import_before_synthetic_insert(
    session: AsyncSession, test_user, test_workspace,
):
    """When a pending entry in `remaining_batch` matches an unclaimed local-import
    row via Path 5, the lookahead must adopt that local row instead of inserting a
    synthetic pending row that a subsequent posted entry would falsely settle."""
    from app.services.connection_service import _eb_earlier_resolved_claimants

    _, account = await _eb_account(session, test_user.id, test_workspace.id)

    local_row = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="COMPRA CAFE",
        original_description="COMPRA CAFE",
        amount=Decimal("71.40"),
        currency="EUR",
        date=date(2026, 9, 21),
        effective_date=date(2026, 9, 21),
        type="debit",
        source="csv",
        status="posted",
    )
    session.add(local_row)
    await session.commit()
    local_id = local_row.id

    current_txn = _eb_txn(_santander_payload(
        "CUR-REF-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA OTHER",
    ))
    pending_payload = _santander_payload(
        "PEND-LOCAL-1",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA CAFE",
    )
    pending_payload["status"] = "PDNG"
    pending_entry = _eb_txn(pending_payload, status="pending")

    posted_after = _eb_txn(_santander_payload(
        "POSTED-AFTER-2",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA CAFE",
    ))

    incoming_ids = {current_txn.external_id, pending_entry.external_id, posted_after.external_id}
    resolved, _ = await _eb_earlier_resolved_claimants(
        session,
        account.id,
        current_txn,
        [pending_entry, posted_after],
        full_batch=[current_txn, pending_entry, posted_after],
        matched_incoming_ids=set(),
        incoming_external_ids=incoming_ids,
        live_external_ids=incoming_ids,
        eb_payload_dates=True,
    )
    # Pending entry adopts the local import (status="posted"); posted_after must NOT
    # settle a phantom pending row on turn 1.
    assert resolved.get(0) == local_id
    assert 1 not in resolved


@pytest.mark.asyncio
async def test_eb_reconciliation_legacy_window_and_since_lower_bound(
    session: AsyncSession, test_user, test_workspace,
):
    """1. Complete-fetch reconciliation loads legacy booking-date rows up to
    `+3 + MAX_VALUE_DATE_LEAD` (10) days after the live value date.
    2. Complete-fetch reconciliation never deletes a genuine earlier payment
    whose booking date sits before the fetch's `since` lower bound."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    # Case 1: Legacy row stored on booking_date 2026-09-28 with value_date 2026-09-21
    # (7 days after the revised live row's date 2026-09-21).
    legacy_orig_txn = _eb_txn(_santander_payload(
        "202609281430250991110001",
        booking_date="2026-09-28",
        value_date="2026-09-21",
        remittance="COMPRA LEGACY SHOP",
        amount="42.00",
    ))
    legacy_row = _bankinter_row(test_user.id, test_workspace.id, account, legacy_orig_txn)
    legacy_row.date = date(2026, 9, 28)
    legacy_row.effective_date = date(2026, 9, 28)
    legacy_row.notes = "legacy note"
    session.add(legacy_row)
    await session.commit()
    legacy_id = legacy_row.id

    legacy_revised_txn = _eb_txn(_santander_payload(
        "202609281430250991110002",
        booking_date="2026-09-27",
        value_date="2026-09-21",
        remittance="COMPRA LEGACY SHOP",
        amount="42.00",
    ))
    # Truncated fetch inserts revised copy; complete fetch reconciles into legacy_id.
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [legacy_revised_txn], truncated=True)
    assert len(await _account_rows(session, account_id)) == 2
    conn.last_sync_at = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [legacy_revised_txn], truncated=False)
    rows_after_legacy = await _account_rows(session, account_id)
    assert [r.id for r in rows_after_legacy] == [legacy_id]
    assert rows_after_legacy[0].external_id == legacy_revised_txn.external_id
    assert rows_after_legacy[0].notes == "legacy note"

    # Case 2: Legacy row stored on 2026-09-23 whose payload date is 2026-09-21
    # (value_date 2026-09-24). Because the stored date (Sep 23) passes the SQL
    # lower bound (Sep 22), only reconciliation's separate payload-date check
    # (`_eb_within_fetch_window`) keeps it separate at a Sep 22 cutoff; once the
    # cutoff includes Sep 21, the pair reconciles cleanly.
    await session.refresh(account)
    pay1_txn = _eb_txn(_santander_payload(
        "CARD-PURCHASE-REFERENCE-1",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="COMPRA SUPERMERCADO",
        amount="71.40",
    ))
    pay2_txn = _eb_txn(_santander_payload(
        "CARD-PURCHASE-REFERENCE-2",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="COMPRA SUPERMERCADO",
        amount="71.40",
    ))
    pay1_row = _bankinter_row(test_user.id, test_workspace.id, account, pay1_txn)
    pay1_row.date = date(2026, 9, 23)
    pay1_row.effective_date = date(2026, 9, 23)
    pay2_row = _bankinter_row(test_user.id, test_workspace.id, account, pay2_txn)
    conn.last_sync_at = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)  # since = 2026-09-22
    session.add_all([pay1_row, pay2_row])
    await session.commit()
    pay1_id, pay2_id = pay1_row.id, pay2_row.id

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [pay2_txn], truncated=False)
    by_id = {r.id: r for r in await _account_rows(session, account_id)}
    assert pay1_id in by_id
    assert pay2_id in by_id

    # Case 3: When `provider.fetched_since_by_account` records a narrower lower
    # bound than `since` (e.g. Enable Banking's 90-day fallback), reconciliation
    # honors the provider's actual fetched lower bound.
    conn.last_sync_at = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)  # old since = 2026-06-17
    await session.commit()
    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [pay2_txn],
        truncated=False,
        fetched_since=date(2026, 9, 22),
    )
    by_id_90d = {r.id: r for r in await _account_rows(session, account_id)}
    assert pay1_id in by_id_90d
    assert pay2_id in by_id_90d

    # Once the cutoff reaches Sep 21, the payload date is inside the window and
    # the pair reconciles into one row.
    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [pay2_txn],
        truncated=False,
        fetched_since=date(2026, 9, 21),
    )
    by_id_incl = {r.id: r for r in await _account_rows(session, account_id)}
    assert pay1_id in by_id_incl
    assert pay2_id not in by_id_incl
    assert by_id_incl[pay1_id].external_id == pay2_txn.external_id


@pytest.mark.asyncio
async def test_eb_reconciliation_preserves_rejected_category_suggestion_and_read_state(
    session: AsyncSession, test_user, test_workspace,
):
    """Deferred complete-fetch reconciliation must:
    1. Protect a revised copy carrying a rejected CategorySuggestion (deleting
       the pristine original instead of cascading away the rejection).
    2. Keep `is_read=True` on whichever copy survives if either copy was
       marked read."""
    from app.models.category_suggestion import CategorySuggestion

    # Case 1: Revised copy has a rejected CategorySuggestion; original is pristine.
    conn1, acc1 = await _eb_account(session, test_user.id, test_workspace.id)
    acc1_id = acc1.id
    old1 = _eb_txn(_santander_payload(
        "202609211430250996010001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA REJECTED CAT",
    ))
    new1 = _eb_txn(_santander_payload(
        "202609211430250996010002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA REJECTED CAT",
    ))
    old1_row = _bankinter_row(test_user.id, test_workspace.id, acc1, old1)
    old1_row.is_read = True
    new1_row = _bankinter_row(test_user.id, test_workspace.id, acc1, new1)
    new1_row.is_read = False
    session.add_all([old1_row, new1_row])
    await session.flush()
    rej_suggestion = CategorySuggestion(
        workspace_id=test_workspace.id,
        transaction_id=new1_row.id,
        status="rejected",
    )
    session.add(rej_suggestion)
    await session.commit()
    new1_id = new1_row.id
    rej_id = rej_suggestion.id

    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [new1], truncated=False)

    rows1 = await _account_rows(session, acc1_id)
    assert [r.id for r in rows1] == [new1_id]
    # Survivor also inherits `is_read=True` from the deleted original copy.
    assert rows1[0].is_read is True
    kept_suggestion = await session.get(CategorySuggestion, rej_id)
    assert kept_suggestion is not None
    assert kept_suggestion.status == "rejected"

    # Case 2: Original is unread, revised copy is marked read (pristine) ->
    # original survives and inherits `is_read=True`.
    conn2, acc2 = await _eb_account(session, test_user.id, test_workspace.id)
    acc2_id = acc2.id
    old2 = _eb_txn(_santander_payload(
        "202609211430250996020001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA READ MERGE",
    ))
    new2 = _eb_txn(_santander_payload(
        "202609211430250996020002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA READ MERGE",
    ))
    old2_row = _bankinter_row(test_user.id, test_workspace.id, acc2, old2)
    old2_row.is_read = False
    new2_row = _bankinter_row(test_user.id, test_workspace.id, acc2, new2)
    new2_row.is_read = True
    session.add_all([old2_row, new2_row])
    await session.commit()
    old2_id = old2_row.id

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [new2], truncated=False)

    rows2 = await _account_rows(session, acc2_id)
    assert [r.id for r in rows2] == [old2_id]
    assert rows2[0].external_id == new2.external_id
    assert rows2[0].is_read is True


@pytest.mark.asyncio
async def test_eb_reconciliation_skips_cancelled_entry_in_live_feed(
    session: AsyncSession, test_user, test_workspace,
):
    """A cancellation-only complete fetch whose cancelled id shares a stem with
    a genuine booked row must NOT reconcile the CNCL payload onto the genuine
    row (which would cause `_remove_cancelled_posted_rows` to delete both)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    genuine = _eb_txn(_santander_payload(
        "202609211430250997010001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
    ))
    cncl_payload = {
        **_santander_payload(
            "202609211430250997010002",
            booking_date="2026-09-22",
            value_date="2026-09-21",
            remittance="COMPRA ALPHA MARKET",
        ),
        "status": "CNCL",
    }
    cncl = _eb_txn(cncl_payload)

    genuine_row = _bankinter_row(test_user.id, test_workspace.id, account, genuine)
    genuine_row.notes = "real debit"
    cncl_row = _bankinter_row(test_user.id, test_workspace.id, account, cncl)
    session.add_all([genuine_row, cncl_row])
    await session.commit()
    genuine_id = genuine_row.id

    # Complete fetch returning only the cancelled entry in cancelled_transaction_ids.
    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [],
        cancelled={cncl.external_id},
        truncated=False,
    )

    rows = await _account_rows(session, account_id)
    assert [r.id for r in rows] == [genuine_id]
    assert rows[0].external_id == genuine.external_id
    assert rows[0].notes == "real debit"


@pytest.mark.asyncio
async def test_eb_reconciliation_copies_source_connection_id_after_takeover(
    session: AsyncSession, test_user, test_workspace,
):
    """After an OAuth takeover, a truncated fetch on the new connection inserts
    the revised copy under `conn_new.id`; when the next complete fetch folds it
    into `old_tx`, `old_tx.source_connection_id` moves to `conn_new.id` so a
    subsequent replay on `conn_new` matches Pass 1 instead of duplicating."""
    from app.services.connection_service import FAILOVER_DEDUP_ACCOUNTS_KEY

    conn_old, account = await _eb_account(session, test_user.id, test_workspace.id)
    conn_new = await _make_connection(session, test_user.id, "Enable Banking New")
    conn_new.provider = "enable_banking"
    conn_new.last_sync_at = None
    conn_new.settings = {FAILOVER_DEDUP_ACCOUNTS_KEY: [str(account.id)]}
    account.connection_id = conn_new.id
    account_id = account.id

    first = _eb_txn(_santander_payload(
        "202609211430250997020001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA TAKEOVER SHOP",
    ))
    revised = _eb_txn(_santander_payload(
        "202609211430250997020002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA TAKEOVER SHOP",
    ))
    old_row = _bankinter_row(test_user.id, test_workspace.id, account, first)
    old_row.source_connection_id = conn_old.id
    old_row.notes = "keep note"
    session.add(old_row)
    await session.commit()
    old_id = old_row.id

    # Truncated fetch on conn_new inserts revised row tagged with conn_new.id.
    await _sync_eb(
        session, conn_new, test_workspace.id, test_user.id, [revised], truncated=True
    )
    assert len(await _account_rows(session, account_id)) == 2

    # Complete fetch on conn_new reconciles onto old_row and copies source_connection_id.
    conn_new.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn_new, test_workspace.id, test_user.id, [revised], truncated=False
    )
    rows = await _account_rows(session, account_id)
    assert [r.id for r in rows] == [old_id]
    assert rows[0].external_id == revised.external_id
    assert rows[0].source_connection_id == conn_new.id
    assert rows[0].notes == "keep note"

    # Replaying conn_new matches by (external_id, source_connection_id) without duplicating.
    conn_new.last_sync_at = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn_new, test_workspace.id, test_user.id, [revised], truncated=False
    )
    rows_after = await _account_rows(session, account_id)
    assert [r.id for r in rows_after] == [old_id]
    assert rows_after[0].external_id == revised.external_id


def test_eb_simulated_path2_matches_live_two_party_and_card_hold_stamp():
    """`_matches_pending_posted_twin` mirrors live Path 2: rejects two-party
    Enable Banking entries whose parties disagree under a generic remittance,
    and matches card-hold stamps / truncated merchant names when
    `eb_payload_dates=True`."""
    from app.services.connection_service import _matches_pending_posted_twin

    pending_gamma = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="pend-gamma",
        description="CARD PAYMENT",
        original_description="CARD PAYMENT",
        amount=Decimal("25.00"),
        currency="EUR",
        date=date(2026, 9, 21),
        type="debit",
        source="sync",
        status="pending",
        raw_data={
            "status": "PDNG",
            "credit_debit_indicator": "DBIT",
            "creditor": {"name": "GAMMA STORE"},
            "remittance_information": ["CARD PAYMENT"],
        },
    )
    posted_beta = TransactionData(
        external_id="post-beta",
        description="CARD PAYMENT",
        amount=Decimal("25.00"),
        date=date(2026, 9, 21),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={
            "status": "BOOK",
            "credit_debit_indicator": "DBIT",
            "creditor": {"name": "BETA BAKERY"},
            "remittance_information": ["CARD PAYMENT"],
        },
    )
    assert _matches_pending_posted_twin(
        pending_gamma, posted_beta, live_external_ids=set(), eb_payload_dates=True
    ) is False

    pending_trunc = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="pend-trunc",
        description="09-21 12:30:34 STAVANGER PARKE",
        original_description="09-21 12:30:34 STAVANGER PARKE",
        amount=Decimal("25.00"),
        currency="EUR",
        date=date(2026, 9, 21),
        type="debit",
        source="sync",
        status="pending",
        raw_data={"status": "PDNG"},
    )
    posted_full = TransactionData(
        external_id="post-full",
        description="STAVANGER PARKERINGSSELSK",
        amount=Decimal("25.00"),
        date=date(2026, 9, 21),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={"status": "BOOK"},
    )
    assert _matches_pending_posted_twin(
        pending_trunc, posted_full, live_external_ids=set(), eb_payload_dates=True
    ) is True
    assert _matches_pending_posted_twin(
        pending_trunc, posted_full, live_external_ids=set(), eb_payload_dates=False
    ) is False


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_same_day_colliding_stem_keeps_distinct_paypal_submerchants(
    session: AsyncSession, test_user, test_workspace,
):
    """Two same-day €11.99 PAYPAL rows with distinct sub-merchants in
    `additional_information` (`SPOTIFY AB` vs `NETFLIX INTL`) must not swap or
    take over each other even when reissued references share a colliding stem."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    sp_old_raw = _santander_payload(
        "202609211200000888880001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="PAYPAL",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    sp_old_raw["additional_information"] = "SPOTIFY AB"
    nf_old_raw = _santander_payload(
        "202609211200000999990001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="PAYPAL",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    nf_old_raw["additional_information"] = "NETFLIX INTL"

    sp_row = _bankinter_row(test_user.id, test_workspace.id, account, _eb_txn(sp_old_raw))
    sp_row.notes = "spotify note"
    nf_row = _bankinter_row(test_user.id, test_workspace.id, account, _eb_txn(nf_old_raw))
    nf_row.notes = "netflix note"
    session.add_all([sp_row, nf_row])
    await session.commit()
    sp_id, nf_id = sp_row.id, nf_row.id

    # Reissued Netflix shares Spotify's stem, and reissued Spotify shares
    # Netflix's stem: each must still re-key only its own sub-merchant row.
    nf_new_raw = _santander_payload(
        "202609211200000888880002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="PAYPAL",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    nf_new_raw["additional_information"] = "NETFLIX INTL"
    sp_new_raw = _santander_payload(
        "202609211200000999990002",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="PAYPAL",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    sp_new_raw["additional_information"] = "SPOTIFY AB"
    nf_new = _eb_txn(nf_new_raw)
    sp_new = _eb_txn(sp_new_raw)

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [nf_new, sp_new]
    )

    by_id = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(by_id) == {sp_id, nf_id}
    assert by_id[sp_id].external_id == sp_new.external_id
    assert by_id[sp_id].notes == "spotify note"
    assert by_id[nf_id].external_id == nf_new.external_id
    assert by_id[nf_id].notes == "netflix note"


@pytest.mark.asyncio
async def test_bulk_update_category_respects_mark_user_edit_flag(
    session: AsyncSession, test_user, test_workspace,
):
    """Automatic category fallback apply mode (`mark_user_edit=False`) must
    categorize posted synced rows without setting `USER_EDITED_KEY`, while
    human bulk edits (`mark_user_edit=True`, default) still set it."""
    from app.models.transaction import USER_EDITED_KEY
    from app.services.transaction_service import bulk_update_category

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Dining", icon="tag", color="#000000", is_system=False,
    )
    session.add(cat)
    tx_auto = _bankinter_row(
        test_user.id, test_workspace.id, account,
        _eb_txn(_santander_payload("202609211430250998010001", booking_date="2026-09-21", value_date="2026-09-21")),
    )
    tx_human = _bankinter_row(
        test_user.id, test_workspace.id, account,
        _eb_txn(_santander_payload("202609211430250998020001", booking_date="2026-09-21", value_date="2026-09-21")),
    )
    session.add_all([tx_auto, tx_human])
    await session.commit()
    auto_id, human_id, cat_id = tx_auto.id, tx_human.id, cat.id

    await bulk_update_category(
        session, test_workspace.id, [auto_id], cat_id,
        only_uncategorized=True, mark_user_edit=False,
    )
    await bulk_update_category(
        session, test_workspace.id, [human_id], cat_id,
    )

    session.expire_all()
    refreshed_auto = await session.get(Transaction, auto_id)
    refreshed_human = await session.get(Transaction, human_id)
    assert refreshed_auto is not None and refreshed_auto.category_id == cat_id
    assert not (refreshed_auto.raw_data or {}).get(USER_EDITED_KEY)
    assert refreshed_human is not None and refreshed_human.category_id == cat_id
    assert (refreshed_human.raw_data or {}).get(USER_EDITED_KEY) is True


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_settled_hold_date_stays_pinned_across_multiple_revisions(
    session: AsyncSession, test_user, test_workspace,
):
    """When a pending hold settles onto a differently dated booked entry,
    `SETTLED_HOLD_DATE_KEY` keeps the hold's original date pinned even if a
    booking revision temporarily lands on the hold date and then moves again."""
    from app.services.connection_service import SETTLED_HOLD_DATE_KEY

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    hold_raw = {
        **_santander_payload(
            None,
            booking_date="2026-09-19",
            value_date="2026-09-19",
            remittance="COMPRA HOLD CAFE",
        ),
        "status": "PDNG",
    }
    hold_txn = _eb_txn(hold_raw, status="pending")
    hold_row = _eb_row(
        test_user.id,
        test_workspace.id,
        account,
        hold_txn.external_id,
        hold_txn.raw_data,
        str(hold_txn.amount),
        description=hold_txn.description,
        original_description=hold_txn.description,
        date=date(2026, 9, 19),
        currency=hold_txn.currency,
        status="pending",
    )
    session.add(hold_row)
    await session.commit()
    hold_id = hold_row.id

    # Step 1: Booked entry on Sep 22 settles the Sep 19 hold -> keeps Sep 19
    # and stamps SETTLED_HOLD_DATE_KEY.
    settled = _eb_txn(_santander_payload(
        "202609221430250999010001",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="COMPRA HOLD CAFE",
    ))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [settled])
    rows = await _account_rows(session, account_id)
    assert [r.id for r in rows] == [hold_id]
    assert rows[0].status == "posted"
    assert rows[0].date == date(2026, 9, 19)
    assert (rows[0].raw_data or {}).get(SETTLED_HOLD_DATE_KEY) is True

    # Step 2: Revision 1 lands derived entry_date on Sep 19 (matching hold date).
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    rev1 = _eb_txn(_santander_payload(
        "202609221430250999010001",
        booking_date="2026-09-19",
        value_date="2026-09-21",
        remittance="COMPRA HOLD CAFE",
    ))
    assert rev1.date == date(2026, 9, 19)
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [rev1])

    # Step 3: Revision 2 moves derived entry_date to Sep 21 -> hold date must
    # STILL stay pinned to Sep 19 because SETTLED_HOLD_DATE_KEY was preserved.
    conn.last_sync_at = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    rev2 = _eb_txn(_santander_payload(
        "202609221430250999010002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA HOLD CAFE",
    ))
    assert rev2.date == date(2026, 9, 21)
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [rev2])

    rows_final = await _account_rows(session, account_id)
    assert [r.id for r in rows_final] == [hold_id]
    assert rows_final[0].external_id == rev2.external_id
    assert rows_final[0].date == date(2026, 9, 19)
    assert (rows_final[0].raw_data or {}).get(SETTLED_HOLD_DATE_KEY) is True


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_same_day_paypal_reworded_channel_phrase_rekeys_and_keeps_distinct_submerchants(
    session: AsyncSession, test_user, test_workspace,
):
    """Payment-channel wording changes in `additional_information` (e.g.
    `SPOTIFY AB CARD NOT PRESENT` -> `SPOTIFY AB ONLINE CARD PURCHASE`) must
    re-key the same PayPal debit in both live matching and lookahead without
    duplicating it, while distinct sub-merchants (`SPOTIFY AB` vs `NETFLIX INTL`)
    stay separate."""
    from app.services.connection_service import _sim_rekey_path4, _sim_row_from_tx

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    def _pp_payload(ref: str, additional: str) -> dict:
        return {
            **_santander_payload(
                ref,
                booking_date="2026-09-21",
                value_date=None,
                remittance="PAYPAL",
            ),
            "creditor": {"name": "PAYPAL"},
            "additional_information": additional,
        }

    sp_old = _eb_txn(_pp_payload("202609211430250997010001", "SPOTIFY AB CARD NOT PRESENT"))
    sp_row = _bankinter_row(test_user.id, test_workspace.id, account, sp_old)
    sp_row.notes = "spotify subscription"
    session.add(sp_row)
    await session.commit()
    sp_id = sp_row.id

    # Live Path 4: same-stem rotated ref with reworded channel phrase must re-key
    # in place and preserve the note; a distinct Netflix sub-merchant must insert.
    sp_reworded = _eb_txn(_pp_payload("202609211430250997010002", "SPOTIFY AB ONLINE CARD PURCHASE"))
    nf_new = _eb_txn(_pp_payload("202609211430250997010003", "NETFLIX INTL ONLINE CARD PURCHASE"))

    # Also verify simulated lookahead directly for both cases.
    sim_sp = _sim_row_from_tx(sp_row)
    live_ids = {sp_reworded.external_id, nf_new.external_id}
    assert _sim_rekey_path4(
        [sim_sp],
        sp_reworded,
        [],
        incoming_external_ids=live_ids,
        live_external_ids=live_ids,
    ) is sim_sp
    assert _sim_rekey_path4(
        [sim_sp],
        nf_new,
        [],
        incoming_external_ids=live_ids,
        live_external_ids=live_ids,
    ) is None

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [sp_reworded, nf_new])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    kept_sp = next(r for r in rows if r.id == sp_id)
    assert kept_sp.external_id == sp_reworded.external_id
    assert kept_sp.notes == "spotify subscription"
    other = next(r for r in rows if r.id != sp_id)
    assert other.external_id == nf_new.external_id


@pytest.mark.asyncio
async def test_first_import_enable_banking_passes_fetch_since_for_value_date_stem(
    session: AsyncSession, test_user, test_workspace,
):
    """`_run_first_import` after an OAuth takeover passes `provider.fetched_since_by_account`
    as `fetch_since`, so a fallback fetch starting Sep 22 does not overwrite a
    Sep 21 debit with a distinct Sep 22 debit sharing amount, merchant, value
    date, and reference stem."""
    from app.services.connection_service import _run_first_import

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    old_txn = _eb_txn(_santander_payload(
        "202609211430250996010001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        remittance="COMPRA FALLBACK CAFE",
    ))
    old_row = _bankinter_row(test_user.id, test_workspace.id, account, old_txn)
    old_row.notes = "sep 21 debit"
    session.add(old_row)
    await session.commit()
    old_id = old_row.id

    sep22_txn = _eb_txn(_santander_payload(
        "202609211430250996010002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        remittance="COMPRA FALLBACK CAFE",
    ))
    acc_data = AccountData(
        external_id="eb-account", name="Giro", type="checking",
        balance=Decimal("0"), currency="EUR",
    )
    mock_provider = AsyncMock()
    mock_provider.incomplete_account_ids = set()
    mock_provider.truncated_account_ids = set()
    mock_provider.under_covered_account_ids = set()
    mock_provider.cancelled_transaction_ids = {}
    mock_provider.fetched_since_by_account = {"eb-account": date(2026, 9, 22)}
    mock_provider.get_transactions = AsyncMock(return_value=[sep22_txn])

    with patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await _run_first_import(
            session,
            connection=conn,
            accounts=[(account, acc_data)],
            provider=mock_provider,
            credentials={"token": "ok"},
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            user_currency="EUR",
            use_provider_cats=False,
            holdings=None,
        )
        await session.commit()

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_id = {r.id: r for r in rows}
    assert by_id[old_id].external_id == old_txn.external_id
    assert by_id[old_id].notes == "sep 21 debit"
    assert {r.external_id for r in rows} == {old_txn.external_id, sep22_txn.external_id}


@pytest.mark.asyncio
async def test_first_import_enable_banking_stamps_settled_hold_date_in_pass1_and_pass3(
    session: AsyncSession, test_user, test_workspace,
):
    """`_run_first_import` stamps `SETTLED_HOLD_DATE_KEY` in both Pass 1 (same
    external_id) and Pass 3 (twin match) when settling an Enable Banking pending
    hold onto a differently dated booked entry, keeping the hold date pinned."""
    from app.services.connection_service import SETTLED_HOLD_DATE_KEY, _run_first_import

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    # Hold 1: will match in Pass 1 by exact external_id with a different hold date.
    settled1 = _eb_txn(_santander_payload(
        "202609221430250995010001",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="COMPRA FIRST PASS1",
    ))
    hold1_raw = {
        **_santander_payload(
            "202609221430250995010001",
            booking_date="2026-09-19",
            value_date="2026-09-19",
            remittance="COMPRA FIRST PASS1",
        ),
        "status": "PDNG",
    }
    hold1_row = _eb_row(
        test_user.id, test_workspace.id, account,
        settled1.external_id, hold1_raw, str(settled1.amount),
        description=settled1.description, original_description=settled1.description,
        date=date(2026, 9, 19), currency=settled1.currency, status="pending",
    )

    # Hold 2: referenceless pending hold, will settle via Pass 3 twin match.
    hold2_raw = {
        **_santander_payload(
            None,
            booking_date="2026-09-19",
            value_date="2026-09-19",
            remittance="COMPRA FIRST PASS3",
            amount="19.50",
        ),
        "status": "PDNG",
    }
    hold2_txn = _eb_txn(hold2_raw, status="pending")
    hold2_row = _eb_row(
        test_user.id, test_workspace.id, account,
        hold2_txn.external_id, hold2_txn.raw_data, str(hold2_txn.amount),
        description=hold2_txn.description, original_description=hold2_txn.description,
        date=date(2026, 9, 19), currency=hold2_txn.currency, status="pending",
    )
    session.add_all([hold1_row, hold2_row])
    await session.commit()
    hold1_id, hold2_id = hold1_row.id, hold2_row.id

    settled2 = _eb_txn(_santander_payload(
        "202609221430250995020001",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="COMPRA FIRST PASS3",
        amount="19.50",
    ))
    assert settled2.external_id != hold2_txn.external_id

    acc_data = AccountData(
        external_id="eb-account", name="Giro", type="checking",
        balance=Decimal("0"), currency="EUR",
    )
    mock_provider = AsyncMock()
    mock_provider.incomplete_account_ids = set()
    mock_provider.truncated_account_ids = set()
    mock_provider.under_covered_account_ids = set()
    mock_provider.cancelled_transaction_ids = {}
    mock_provider.get_transactions = AsyncMock(return_value=[settled1, settled2])

    with patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await _run_first_import(
            session,
            connection=conn,
            accounts=[(account, acc_data)],
            provider=mock_provider,
            credentials={"token": "ok"},
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            user_currency="EUR",
            use_provider_cats=False,
            holdings=None,
        )
        await session.commit()

    rows = await _account_rows(session, account_id)
    by_id = {r.id: r for r in rows}
    assert set(by_id) == {hold1_id, hold2_id}
    for hid in (hold1_id, hold2_id):
        assert by_id[hid].status == "posted"
        assert by_id[hid].date == date(2026, 9, 19)
        assert (by_id[hid].raw_data or {}).get(SETTLED_HOLD_DATE_KEY) is True


@pytest.mark.asyncio
async def test_eb_reconciliation_merges_duplicate_with_category_fallback_apply_and_keeps_user_edit(
    session: AsyncSession, test_user, test_workspace,
):
    """Automatic category fallback (`_apply`) records `SYNC_CATEGORY_KEY` on
    posted synced rows without setting `USER_EDITED_KEY`, so deferred
    reconciliation can still merge revised duplicates assigned the same
    automatic category while protecting genuine user category edits."""
    from app.models.transaction import SYNC_CATEGORY_KEY, USER_EDITED_KEY
    from app.services.category_fallback_service import _apply
    from app.services.connection_service import _reconcile_eb_deferred_value_date_revisions

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Coffee", icon="tag", color="#000000", is_system=False,
    )
    session.add(cat)

    old_txn = _eb_txn(_santander_payload(
        "202609211430250994010001",
        booking_date="2026-09-21",
        value_date="2026-09-19",
        remittance="COMPRA FALLBACK MERGE",
    ))
    new_txn = _eb_txn(_santander_payload(
        "202609211430250994010002",
        booking_date="2026-09-22",
        value_date="2026-09-19",
        remittance="COMPRA FALLBACK MERGE",
    ))
    old_row = _bankinter_row(test_user.id, test_workspace.id, account, old_txn)
    new_row = _bankinter_row(test_user.id, test_workspace.id, account, new_txn)
    session.add_all([old_row, new_row])
    await session.commit()
    old_id, new_id, cat_id = old_row.id, new_row.id, cat.id

    with patch("app.services.category_fallback_service._held", AsyncMock(return_value=True)):
        applied_count = await _apply(
            session,
            test_workspace.id,
            [(old_id, 95), (new_id, 95)],
            cat_id,
            agent_id=None,
        )
    assert applied_count == 2

    session.expire_all()
    refreshed_old = await session.get(Transaction, old_id)
    refreshed_new = await session.get(Transaction, new_id)
    assert refreshed_old is not None and refreshed_new is not None
    assert (refreshed_old.raw_data or {}).get(SYNC_CATEGORY_KEY) == str(cat_id)
    assert (refreshed_new.raw_data or {}).get(SYNC_CATEGORY_KEY) == str(cat_id)
    assert not (refreshed_old.raw_data or {}).get(USER_EDITED_KEY)
    assert not (refreshed_new.raw_data or {}).get(USER_EDITED_KEY)

    acct_reloaded = await session.get(Account, account_id)
    assert acct_reloaded is not None
    await _reconcile_eb_deferred_value_date_revisions(
        session,
        acct_reloaded,
        live_external_ids={new_txn.external_id},
        new_tx_ids=[],
        live_booked_external_ids={new_txn.external_id},
        fetch_since=date(2026, 9, 1),
        user_currency="EUR",
    )
    await session.commit()

    rows = await _account_rows(session, account_id)
    assert [r.id for r in rows] == [old_id]
    assert rows[0].external_id == new_txn.external_id
    assert rows[0].category_id == cat_id


@pytest.mark.asyncio
async def test_eb_reconciliation_ignores_live_id_now_listed_only_as_cancelled(
    session: AsyncSession, test_user, test_workspace,
):
    """If a complete fetch lists a previously-booked external_id ONLY in
    `cancelled_transaction_ids` (not as a booked entry), deferred reconciliation
    must not treat that stored row as live booked evidence to merge away another
    booked row or transfer its identity to the cancelled-only ID."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    old_txn = _eb_txn(_santander_payload(
        "202609211430250993010001",
        booking_date="2026-09-21",
        value_date="2026-09-19",
        remittance="COMPRA CANCELLED LIVE",
    ))
    cancelled_now_txn = _eb_txn(_santander_payload(
        "202609211430250993010002",
        booking_date="2026-09-22",
        value_date="2026-09-19",
        remittance="COMPRA CANCELLED LIVE",
    ))
    old_row = _bankinter_row(test_user.id, test_workspace.id, account, old_txn)
    old_row.notes = "keep me"
    # Stored earlier as BOOK before the bank moved it to cancelled-only.
    cancelled_row = _bankinter_row(test_user.id, test_workspace.id, account, cancelled_now_txn)
    session.add_all([old_row, cancelled_row])
    await session.commit()
    old_id, cancelled_id = old_row.id, cancelled_row.id

    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [],
        cancelled={cancelled_now_txn.external_id},
        fetched_since=date(2026, 9, 1),
    )

    rows = await _account_rows(session, account_id)
    by_id = {r.id: r for r in rows}
    assert set(by_id) == {old_id, cancelled_id}
    assert by_id[old_id].external_id == old_txn.external_id
    assert by_id[old_id].notes == "keep me"
    assert by_id[cancelled_id].external_id == cancelled_now_txn.external_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_channel_only_remittance_submerchants_path4_and_reconciliation(
    session: AsyncSession, test_user, test_workspace,
):
    """When an Enable Banking entry carries a channel-only remittance such as
    `ONLINE CARD PURCHASE` or `CARD NOT PRESENT`, both live Path 4 and deferred
    value-date reconciliation must:
    1. Keep distinct sub-merchants in `additional_information` (`SPOTIFY AB` vs
       `NETFLIX INTL`) separate,
    2. Match equal sub-merchants (`SPOTIFY AB` vs `SPOTIFY AB`), and
    3. Allow a missing sub-merchant on one side to match a present sub-merchant
       on the other side."""

    def _channel_payload(
        ref: str,
        *,
        booking_date: str,
        value_date: str,
        remittance: str = "ONLINE CARD PURCHASE",
        additional: str | None = None,
        amount: str = "14.99",
    ) -> dict:
        raw = {
            **_santander_payload(
                ref,
                booking_date=booking_date,
                value_date=value_date,
                remittance=remittance,
                amount=amount,
            ),
            "creditor": {"name": "PAYPAL"},
        }
        if additional is not None:
            raw["additional_information"] = additional
        return raw

    # --- A. Live Path 4 (exact entry_reference and same-stem revision) ---
    # A1: Distinct sub-merchants sharing an entry_reference stay apart.
    conn_a1, acct_a1 = await _eb_account(session, test_user.id, test_workspace.id)
    sp_a1 = _eb_txn(_channel_payload(
        "202609211430250992010001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    nf_a1 = _eb_txn(_channel_payload(
        "202609211430250992010001",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        additional="NETFLIX INTL",
    ))
    row_a1 = _bankinter_row(test_user.id, test_workspace.id, acct_a1, sp_a1)
    row_a1.notes = "spotify a1"
    session.add(row_a1)
    await session.commit()
    await _sync_eb(session, conn_a1, test_workspace.id, test_user.id, [nf_a1])
    rows_a1 = await _account_rows(session, acct_a1.id)
    assert len(rows_a1) == 2
    assert next(r for r in rows_a1 if r.id == row_a1.id).external_id == sp_a1.external_id

    # A2: Equal sub-merchants re-key in place.
    conn_a2, acct_a2 = await _eb_account(session, test_user.id, test_workspace.id)
    sp_a2_old = _eb_txn(_channel_payload(
        "202609211430250992020001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    sp_a2_new = _eb_txn(_channel_payload(
        "202609211430250992020002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    row_a2 = _bankinter_row(test_user.id, test_workspace.id, acct_a2, sp_a2_old)
    row_a2.notes = "spotify a2"
    session.add(row_a2)
    await session.commit()
    a2_id = row_a2.id
    await _sync_eb(session, conn_a2, test_workspace.id, test_user.id, [sp_a2_new])
    rows_a2 = await _account_rows(session, acct_a2.id)
    assert [r.id for r in rows_a2] == [a2_id]
    assert rows_a2[0].external_id == sp_a2_new.external_id
    assert rows_a2[0].notes == "spotify a2"

    # A3: Missing sub-merchant on one side does not conflict with present one.
    conn_a3, acct_a3 = await _eb_account(session, test_user.id, test_workspace.id)
    blank_a3 = _eb_txn(_channel_payload(
        "202609211430250992030001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        additional=None,
    ))
    sp_a3 = _eb_txn(_channel_payload(
        "202609211430250992030002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    row_a3 = _bankinter_row(test_user.id, test_workspace.id, acct_a3, blank_a3)
    row_a3.notes = "spotify a3"
    session.add(row_a3)
    await session.commit()
    a3_id = row_a3.id
    await _sync_eb(session, conn_a3, test_workspace.id, test_user.id, [sp_a3])
    rows_a3 = await _account_rows(session, acct_a3.id)
    assert [r.id for r in rows_a3] == [a3_id]
    assert rows_a3[0].external_id == sp_a3.external_id
    assert rows_a3[0].notes == "spotify a3"

    # --- B. Deferred value-date reconciliation (truncated insert -> complete fetch) ---
    # B1: Distinct sub-merchants stay apart after complete fetch.
    conn_b1, acct_b1 = await _eb_account(session, test_user.id, test_workspace.id)
    sp_b1 = _eb_txn(_channel_payload(
        "202609211430250992040001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    nf_b1 = _eb_txn(_channel_payload(
        "202609211430250992040002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        additional="NETFLIX INTL",
    ))
    row_b1_old = _bankinter_row(test_user.id, test_workspace.id, acct_b1, sp_b1)
    row_b1_new = _bankinter_row(test_user.id, test_workspace.id, acct_b1, nf_b1)
    session.add_all([row_b1_old, row_b1_new])
    await session.commit()
    await _sync_eb(session, conn_b1, test_workspace.id, test_user.id, [nf_b1])
    rows_b1 = await _account_rows(session, acct_b1.id)
    assert len(rows_b1) == 2

    # B2: Equal sub-merchants merge during deferred reconciliation.
    conn_b2, acct_b2 = await _eb_account(session, test_user.id, test_workspace.id)
    sp_b2_old = _eb_txn(_channel_payload(
        "202609211430250992050001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    sp_b2_new = _eb_txn(_channel_payload(
        "202609211430250992050002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    row_b2_old = _bankinter_row(test_user.id, test_workspace.id, acct_b2, sp_b2_old)
    row_b2_old.notes = "keep b2"
    row_b2_new = _bankinter_row(test_user.id, test_workspace.id, acct_b2, sp_b2_new)
    session.add_all([row_b2_old, row_b2_new])
    await session.commit()
    b2_old_id = row_b2_old.id
    await _sync_eb(session, conn_b2, test_workspace.id, test_user.id, [sp_b2_new])
    rows_b2 = await _account_rows(session, acct_b2.id)
    assert [r.id for r in rows_b2] == [b2_old_id]
    assert rows_b2[0].external_id == sp_b2_new.external_id
    assert rows_b2[0].notes == "keep b2"

    # B3: Missing sub-merchant on one side merges during deferred reconciliation.
    conn_b3, acct_b3 = await _eb_account(session, test_user.id, test_workspace.id)
    blank_b3 = _eb_txn(_channel_payload(
        "202609211430250992060001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        additional=None,
    ))
    sp_b3 = _eb_txn(_channel_payload(
        "202609211430250992060002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        additional="SPOTIFY AB",
    ))
    row_b3_old = _bankinter_row(test_user.id, test_workspace.id, acct_b3, blank_b3)
    row_b3_old.notes = "keep b3"
    row_b3_new = _bankinter_row(test_user.id, test_workspace.id, acct_b3, sp_b3)
    session.add_all([row_b3_old, row_b3_new])
    await session.commit()
    b3_old_id = row_b3_old.id
    await _sync_eb(session, conn_b3, test_workspace.id, test_user.id, [sp_b3])
    rows_b3 = await _account_rows(session, acct_b3.id)
    assert [r.id for r in rows_b3] == [b3_old_id]
    assert rows_b3[0].external_id == sp_b3.external_id
    assert rows_b3[0].notes == "keep b3"


@pytest.mark.asyncio
async def test_eb_reconciliation_skips_other_connection_rows_without_handoff(
    session: AsyncSession, test_user, test_workspace,
):
    """Without an active handoff on the account, deferred reconciliation must
    not delete or re-key a booked row still attributed to another connection."""
    conn_other, account = await _eb_account(session, test_user.id, test_workspace.id)
    conn_current = await _make_connection(session, test_user.id, "Enable Banking Current")
    conn_current.provider = "enable_banking"
    conn_current.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    account.connection_id = conn_current.id
    account_id = account.id

    other_txn = _eb_txn(_santander_payload(
        "202609211430250991010001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        remittance="COMPRA OTHER FEED",
    ))
    current_txn = _eb_txn(_santander_payload(
        "202609211430250991010002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        remittance="COMPRA OTHER FEED",
    ))
    other_row = _bankinter_row(test_user.id, test_workspace.id, account, other_txn)
    other_row.source_connection_id = conn_other.id
    current_row = _bankinter_row(test_user.id, test_workspace.id, account, current_txn)
    current_row.source_connection_id = conn_current.id
    session.add_all([other_row, current_row])
    await session.commit()
    other_id, current_id = other_row.id, current_row.id

    await _sync_eb(session, conn_current, test_workspace.id, test_user.id, [current_txn])

    rows = await _account_rows(session, account_id)
    assert {r.id for r in rows} == {other_id, current_id}


@pytest.mark.asyncio
async def test_first_import_enable_banking_refreshes_provider_owned_date_on_booked_rekey(
    session: AsyncSession, test_user, test_workspace,
):
    """When `_run_first_import` re-keys a posted Enable Banking row whose
    booking_date shifted (with no `transaction_date`), it updates the stored
    provider-owned date to match regular sync."""
    from app.services.connection_service import _run_first_import

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    old_txn = _eb_txn(_santander_payload(
        "202609301430250990010001",
        booking_date="2026-09-30",
        value_date="2026-10-02",
        remittance="COMPRA MONTH END",
    ))
    old_row = _bankinter_row(test_user.id, test_workspace.id, account, old_txn)
    old_row.notes = "month end"
    session.add(old_row)
    await session.commit()
    old_id = old_row.id
    assert old_row.date == date(2026, 9, 30)

    revised_txn = _eb_txn(_santander_payload(
        "202609301430250990010002",
        booking_date="2026-10-01",
        value_date="2026-10-02",
        remittance="COMPRA MONTH END",
    ))
    assert revised_txn.date == date(2026, 10, 1)

    acc_data = AccountData(
        external_id="eb-account", name="Giro", type="checking",
        balance=Decimal("0"), currency="EUR",
    )
    mock_provider = AsyncMock()
    mock_provider.incomplete_account_ids = set()
    mock_provider.truncated_account_ids = set()
    mock_provider.under_covered_account_ids = set()
    mock_provider.cancelled_transaction_ids = {}
    mock_provider.fetched_since_by_account = {"eb-account": date(2026, 9, 1)}
    mock_provider.get_transactions = AsyncMock(return_value=[revised_txn])

    with patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await _run_first_import(
            session,
            connection=conn,
            accounts=[(account, acc_data)],
            provider=mock_provider,
            credentials={"token": "ok"},
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            user_currency="EUR",
            use_provider_cats=False,
            holdings=None,
        )
        await session.commit()

    rows = await _account_rows(session, account_id)
    assert [r.id for r in rows] == [old_id]
    assert rows[0].external_id == revised_txn.external_id
    assert rows[0].date == date(2026, 10, 1)
    assert rows[0].notes == "month end"


@pytest.mark.asyncio
async def test_first_import_enable_banking_longest_fetch_preserves_older_debit(
    session: AsyncSession, test_user, test_workspace,
):
    """End-to-end with `EnableBankingProvider._fetch_transactions` under
    `strategy="longest"`: when the bank only serves from Sep 22 onward, a
    stored Sep 21 debit sharing amount, merchant, value date, and reference
    stem stays its own row instead of being overwritten by the Sep 22 debit."""
    from app.providers.enable_banking import EnableBankingProvider
    from app.providers.psu import PsuContext, psu_present
    from app.services.connection_service import _run_first_import

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    sep21_raw = _santander_payload(
        "202609211430250989010001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        remittance="COMPRA LONGEST FIRST",
    )
    sep21_txn = _eb_txn(sep21_raw)
    sep21_row = _bankinter_row(test_user.id, test_workspace.id, account, sep21_txn)
    sep21_row.notes = "sep 21 original"
    session.add(sep21_row)
    await session.commit()
    sep21_id = sep21_row.id

    sep22_raw = _santander_payload(
        "202609211430250989010002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        remittance="COMPRA LONGEST FIRST",
    )
    sep22_txn = _eb_txn(sep22_raw)

    provider = EnableBankingProvider()
    seen_params: list[dict] = []

    async def fake_request(method: str, path: str, *, params=None, **kwargs):
        seen_params.append(dict(params or {}))
        return {"transactions": [sep22_raw]}

    acc_data = AccountData(
        external_id="eb-account", name="Giro", type="checking",
        balance=Decimal("0"), currency="EUR",
    )
    creds = {
        "session_id": "sess-1",
        "aspsp": {"name": "Santander", "country": "ES", "required_psu_headers": []},
    }
    with patch.object(provider, "_request", side_effect=fake_request), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock), \
         psu_present(PsuContext(headers={
             "Psu-Ip-Address": "198.51.100.1",
             "Psu-User-Agent": "Mozilla/5.0 (Securo test)",
         })):
        await _run_first_import(
            session,
            connection=conn,
            accounts=[(account, acc_data)],
            provider=provider,
            credentials=creds,
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            user_currency="EUR",
            use_provider_cats=False,
            holdings=None,
        )
        await session.commit()

    assert len(seen_params) == 1
    assert seen_params[0]["strategy"] == "longest"
    assert provider.fetched_since_by_account["eb-account"] == date(2026, 9, 22)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_id = {r.id: r for r in rows}
    assert by_id[sep21_id].external_id == sep21_txn.external_id
    assert by_id[sep21_id].notes == "sep 21 original"
    assert {r.external_id for r in rows} == {sep21_txn.external_id, sep22_txn.external_id}


@pytest.mark.asyncio
async def test_eb_simulated_path2_ignores_currency_mismatched_hold(
    session: AsyncSession, test_user, test_workspace,
):
    """Simulated Path 2 in `_eb_earlier_resolved_claimants` applies the live
    resolved-currency filter: a EUR booking does not appear to settle a same-day
    USD hold with the same numeric amount and description, so the exact-ref EUR
    claimant keeps its original row and note; a matching EUR hold still excludes
    the claimant."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    held_eur_raw = _santander_payload(
        "202609211430250988010001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA MULTI CCY",
        amount="11.99",
    )
    held_eur_txn = _eb_txn(held_eur_raw)
    held_eur_row = _bankinter_row(test_user.id, test_workspace.id, account, held_eur_txn)
    held_eur_row.notes = "original eur note"

    usd_hold_raw = {
        **_santander_payload(
            None,
            booking_date="2026-09-22",
            value_date="2026-09-22",
            remittance="COMPRA MULTI CCY",
            amount="11.99",
        ),
        "status": "PDNG",
        "transaction_amount": {"amount": "11.99", "currency": "USD"},
    }
    usd_hold_txn = _eb_txn(usd_hold_raw, status="pending")
    usd_hold_row = _eb_row(
        test_user.id, test_workspace.id, account,
        usd_hold_txn.external_id, usd_hold_txn.raw_data, str(usd_hold_txn.amount),
        description=usd_hold_txn.description, original_description=usd_hold_txn.description,
        date=date(2026, 9, 22), currency="USD", status="pending",
    )
    session.add_all([held_eur_row, usd_hold_row])
    await session.commit()
    held_eur_id, usd_hold_id = held_eur_row.id, usd_hold_row.id

    # Batch lists a weaker Sep 21 EUR stem match FIRST (cannot settle a Sep 22
    # hold), then the exact-ref Sep 22 EUR revision whose entry day (Sep 22)
    # matches the Sep 22 hold so only currency decides simulated Path 2.
    weaker_eur_txn = _eb_txn(_santander_payload(
        "202609211430250988010009",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA MULTI CCY",
        amount="11.99",
    ))
    exact_ref_eur_txn = _eb_txn(_santander_payload(
        "202609211430250988010001",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="COMPRA MULTI CCY",
        amount="11.99",
    ))

    await _sync_eb(
        session,
        conn,
        test_workspace.id,
        test_user.id,
        [weaker_eur_txn, exact_ref_eur_txn],
    )

    rows = await _account_rows(session, account_id)
    by_id = {r.id: r for r in rows}
    assert by_id[held_eur_id].external_id == exact_ref_eur_txn.external_id
    assert by_id[held_eur_id].notes == "original eur note"
    assert usd_hold_id in by_id and by_id[usd_hold_id].status == "pending"

    # Control: changing only the same-day hold's currency to EUR makes simulated
    # Path 2 treat `exact_ref_eur_txn` as settling that EUR hold, so the earlier
    # weaker EUR stem claims `held_eur_row` instead.
    conn2, account2 = await _eb_account(session, test_user.id, test_workspace.id)
    account2_id = account2.id
    held_eur_row2 = _bankinter_row(test_user.id, test_workspace.id, account2, held_eur_txn)
    held_eur_row2.notes = "control eur note"
    eur_hold_raw = {
        **_santander_payload(
            None,
            booking_date="2026-09-22",
            value_date="2026-09-22",
            remittance="COMPRA MULTI CCY",
            amount="11.99",
        ),
        "status": "PDNG",
        "transaction_amount": {"amount": "11.99", "currency": "EUR"},
    }
    eur_hold_txn = _eb_txn(eur_hold_raw, status="pending")
    eur_hold_row = _eb_row(
        test_user.id, test_workspace.id, account2,
        eur_hold_txn.external_id, eur_hold_txn.raw_data, str(eur_hold_txn.amount),
        description=eur_hold_txn.description, original_description=eur_hold_txn.description,
        date=date(2026, 9, 22), currency="EUR", status="pending",
    )
    session.add_all([held_eur_row2, eur_hold_row])
    await session.commit()
    held_eur2_id, eur_hold_id = held_eur_row2.id, eur_hold_row.id

    await _sync_eb(
        session,
        conn2,
        test_workspace.id,
        test_user.id,
        [weaker_eur_txn, exact_ref_eur_txn],
    )

    rows2 = await _account_rows(session, account2_id)
    by_id2 = {r.id: r for r in rows2}
    assert by_id2[held_eur2_id].external_id == weaker_eur_txn.external_id
    assert by_id2[eur_hold_id].external_id == exact_ref_eur_txn.external_id
    assert by_id2[eur_hold_id].status == "posted"


@pytest.mark.asyncio
async def test_eb_reconciliation_merges_rule_categorized_posted_copies_and_keeps_differing_or_edited(
    session: AsyncSession, test_user, test_workspace,
):
    """Deferred reconciliation merges posted duplicates that carry the same
    untracked rule-assigned category (no `SYNC_CATEGORY_KEY`, no `USER_EDITED_KEY`),
    while continuing to protect differing categories and explicit user edits."""
    from app.models.transaction import USER_EDITED_KEY

    cat_groceries = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Groceries", icon="tag", color="#000000", is_system=False,
    )
    cat_dining = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Dining", icon="tag", color="#111111", is_system=False,
    )
    session.add_all([cat_groceries, cat_dining])
    await session.commit()
    groceries_id, dining_id = cat_groceries.id, cat_dining.id

    # Case 1: Both posted copies have the same rule-assigned category -> merge.
    conn1, acct1 = await _eb_account(session, test_user.id, test_workspace.id)
    old1 = _eb_txn(_santander_payload(
        "202609211430250987010001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA RULE CAT",
    ))
    new1 = _eb_txn(_santander_payload(
        "202609211430250987010002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA RULE CAT",
    ))
    r1_old = _bankinter_row(test_user.id, test_workspace.id, acct1, old1)
    r1_new = _bankinter_row(test_user.id, test_workspace.id, acct1, new1)
    r1_old.category_id = groceries_id
    r1_new.category_id = groceries_id
    session.add_all([r1_old, r1_new])
    await session.commit()
    r1_old_id = r1_old.id
    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [new1])
    rows1 = await _account_rows(session, acct1.id)
    assert [r.id for r in rows1] == [r1_old_id]
    assert rows1[0].external_id == new1.external_id
    assert rows1[0].category_id == groceries_id

    # Case 2: Differing categories -> keep both intact.
    conn2, acct2 = await _eb_account(session, test_user.id, test_workspace.id)
    old2 = _eb_txn(_santander_payload(
        "202609211430250987020001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA DIFF CAT",
    ))
    new2 = _eb_txn(_santander_payload(
        "202609211430250987020002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA DIFF CAT",
    ))
    r2_old = _bankinter_row(test_user.id, test_workspace.id, acct2, old2)
    r2_new = _bankinter_row(test_user.id, test_workspace.id, acct2, new2)
    r2_old.category_id = groceries_id
    r2_new.category_id = dining_id
    session.add_all([r2_old, r2_new])
    await session.commit()
    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [new2])
    assert len(await _account_rows(session, acct2.id)) == 2

    # Case 3: Both carry the same category, but both were explicitly user-edited -> keep both.
    conn3, acct3 = await _eb_account(session, test_user.id, test_workspace.id)
    old3 = _eb_txn(_santander_payload(
        "202609211430250987030001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA USER CAT",
    ))
    new3 = _eb_txn(_santander_payload(
        "202609211430250987030002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA USER CAT",
    ))
    r3_old = _bankinter_row(test_user.id, test_workspace.id, acct3, old3)
    r3_new = _bankinter_row(test_user.id, test_workspace.id, acct3, new3)
    r3_old.category_id = groceries_id
    r3_new.category_id = groceries_id
    r3_old.raw_data = {**(r3_old.raw_data or {}), USER_EDITED_KEY: True}
    r3_new.raw_data = {**(r3_new.raw_data or {}), USER_EDITED_KEY: True}
    session.add_all([r3_old, r3_new])
    await session.commit()
    await _sync_eb(session, conn3, test_workspace.id, test_user.id, [new3])
    assert len(await _account_rows(session, acct3.id)) == 2


@pytest.mark.asyncio
async def test_category_fallback_apply_skips_provenance_for_already_categorized_row(
    session: AsyncSession, test_user, test_workspace,
):
    """`category_fallback_service._apply` uses the IDs actually updated by
    `bulk_update_category(..., only_uncategorized=True)`: a row that already
    received the same category beforehand is skipped for `SYNC_CATEGORY_KEY`,
    `CategorySuggestion(status="applied")`, and the returned count."""
    from app.models.category_suggestion import CategorySuggestion
    from app.models.transaction import SYNC_CATEGORY_KEY
    from app.services.category_fallback_service import _apply

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transit", icon="tag", color="#222222", is_system=False,
    )
    session.add(cat)
    await session.flush()
    cat_id = cat.id

    already_tx = _bankinter_row(
        test_user.id, test_workspace.id, account,
        _eb_txn(_santander_payload("202609211430250986010001", booking_date="2026-09-21", value_date="2026-09-21")),
    )
    already_tx.category_id = cat_id
    open_tx = _bankinter_row(
        test_user.id, test_workspace.id, account,
        _eb_txn(_santander_payload("202609211430250986020001", booking_date="2026-09-21", value_date="2026-09-21")),
    )
    session.add_all([already_tx, open_tx])
    await session.commit()
    already_id, open_id = already_tx.id, open_tx.id

    with patch("app.services.category_fallback_service._held", AsyncMock(return_value=True)):
        count = await _apply(
            session,
            test_workspace.id,
            [(already_id, 90), (open_id, 92)],
            cat_id,
            agent_id=None,
        )

    assert count == 1
    session.expire_all()
    refreshed_already = await session.get(Transaction, already_id)
    refreshed_open = await session.get(Transaction, open_id)
    assert refreshed_already is not None and refreshed_open is not None
    assert SYNC_CATEGORY_KEY not in (refreshed_already.raw_data or {})
    assert (refreshed_open.raw_data or {}).get(SYNC_CATEGORY_KEY) == str(cat_id)

    suggestions = list(
        (
            await session.execute(
                select(CategorySuggestion).where(
                    CategorySuggestion.transaction_id.in_([already_id, open_id])
                )
            )
        ).scalars()
    )
    assert [s.transaction_id for s in suggestions] == [open_id]
    assert suggestions[0].status == "applied"


@pytest.mark.asyncio
async def test_eb_fetch_coverage_uses_booking_date_for_value_dated_rows(
    session: AsyncSession, test_user, test_workspace,
):
    """`_eb_within_fetch_window` and deferred reconciliation use `booking_date`
    as the coverage basis when present: a purchase booked Sep 22 with earlier
    value date Sep 20 (`tx.date = Sep 20`) matches a Sep 23 revision when
    coverage starts Sep 22, while a purchase booked Sep 21 with value date
    Sep 20 stays protected."""
    # Case 1: Path 4 live re-key with fetched_since = Sep 22.
    conn1, acct1 = await _eb_account(session, test_user.id, test_workspace.id)
    in_window_old = _eb_txn(_santander_payload(
        "202609221430250985010001",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        remittance="COMPRA BOOKING COVERAGE",
        amount="14.50",
    ))
    in_window_rev = _eb_txn(_santander_payload(
        "202609221430250985010002",
        booking_date="2026-09-23",
        value_date="2026-09-20",
        remittance="COMPRA BOOKING COVERAGE",
        amount="14.50",
    ))
    before_window_old = _eb_txn(_santander_payload(
        "202609211430250985020001",
        booking_date="2026-09-21",
        value_date="2026-09-20",
        remittance="COMPRA BEFORE FLOOR",
        amount="25.00",
    ))
    before_window_new = _eb_txn(_santander_payload(
        "202609211430250985020002",
        booking_date="2026-09-22",
        value_date="2026-09-20",
        remittance="COMPRA BEFORE FLOOR",
        amount="25.00",
    ))
    r_in = _bankinter_row(test_user.id, test_workspace.id, acct1, in_window_old)
    r_in.notes = "keep me"
    r_before = _bankinter_row(test_user.id, test_workspace.id, acct1, before_window_old)
    r_before.notes = "older than floor"
    session.add_all([r_in, r_before])
    await session.commit()
    r_in_id, r_before_id = r_in.id, r_before.id

    await _sync_eb(
        session,
        conn1,
        test_workspace.id,
        test_user.id,
        [in_window_rev, before_window_new],
        fetched_since=date(2026, 9, 22),
    )

    rows1 = await _account_rows(session, acct1.id)
    by_id1 = {r.id: r for r in rows1}
    assert len(rows1) == 3
    assert by_id1[r_in_id].external_id == in_window_rev.external_id
    assert by_id1[r_in_id].notes == "keep me"
    assert by_id1[r_before_id].external_id == before_window_old.external_id
    assert by_id1[r_before_id].notes == "older than floor"

    # Case 2: Deferred reconciliation with fetched_since = Sep 22 (both rows
    # already in DB from an earlier truncated fetch).
    conn2, acct2 = await _eb_account(session, test_user.id, test_workspace.id)
    d_in_old = _bankinter_row(test_user.id, test_workspace.id, acct2, in_window_old)
    d_in_old.notes = "deferred keep"
    d_in_new = _bankinter_row(test_user.id, test_workspace.id, acct2, in_window_rev)
    d_before_old = _bankinter_row(test_user.id, test_workspace.id, acct2, before_window_old)
    d_before_new = _bankinter_row(test_user.id, test_workspace.id, acct2, before_window_new)
    session.add_all([d_in_old, d_in_new, d_before_old, d_before_new])
    await session.commit()
    d_in_old_id = d_in_old.id
    d_before_old_id, d_before_new_id = d_before_old.id, d_before_new.id

    await _sync_eb(
        session,
        conn2,
        test_workspace.id,
        test_user.id,
        [in_window_rev, before_window_new],
        fetched_since=date(2026, 9, 22),
    )

    rows2 = await _account_rows(session, acct2.id)
    by_id2 = {r.id: r for r in rows2}
    assert len(rows2) == 3
    assert d_in_old_id in by_id2
    assert by_id2[d_in_old_id].external_id == in_window_rev.external_id
    assert by_id2[d_in_old_id].notes == "deferred keep"
    assert d_before_old_id in by_id2 and d_before_new_id in by_id2


@pytest.mark.asyncio
async def test_eb_merchant_comparison_preserves_japanese_voicing_marks_and_folds_latin(
    session: AsyncSession, test_user, test_workspace,
):
    """Non-Latin combining marks such as Japanese dakuten (`ブック` vs `フック`)
    must stay distinct in both Path 4 and deferred reconciliation while Latin
    accent folding (`CAFÉ` vs `CAFE`) continues to match."""
    def _paypal_payload(ref: str, bdate: str, additional: str) -> dict:
        return {
            **_santander_payload(
                ref,
                amount="11.99",
                booking_date=bdate,
                value_date="2026-09-24",
                remittance="PAYPAL",
            ),
            "additional_information": additional,
        }

    # Path 4: Japanese ブック vs フック must stay 2 rows; CAFÉ vs CAFE merges to 1.
    conn1, acct1 = await _eb_account(session, test_user.id, test_workspace.id)
    jp_a = _eb_txn(_paypal_payload("202609211430250984010001", "2026-09-21", "ブック"))
    jp_b = _eb_txn(_paypal_payload("202609211430250984010002", "2026-09-22", "フック"))
    cafe_a = _eb_txn(_paypal_payload("202609211430250984020001", "2026-09-21", "CAFÉ"))
    cafe_b = _eb_txn(_paypal_payload("202609211430250984020002", "2026-09-22", "CAFE"))
    r_jp = _bankinter_row(test_user.id, test_workspace.id, acct1, jp_a)
    r_cafe = _bankinter_row(test_user.id, test_workspace.id, acct1, cafe_a)
    r_cafe.notes = "cafe note"
    session.add_all([r_jp, r_cafe])
    await session.commit()
    r_jp_id, r_cafe_id = r_jp.id, r_cafe.id

    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [jp_b, cafe_b])
    rows1 = await _account_rows(session, acct1.id)
    by_id1 = {r.id: r for r in rows1}
    assert len(rows1) == 3
    assert by_id1[r_jp_id].external_id == jp_a.external_id
    assert jp_b.external_id in {r.external_id for r in rows1}
    assert by_id1[r_cafe_id].external_id == cafe_b.external_id
    assert by_id1[r_cafe_id].notes == "cafe note"

    # Deferred reconciliation: same pair behavior.
    conn2, acct2 = await _eb_account(session, test_user.id, test_workspace.id)
    d_jp_a = _bankinter_row(test_user.id, test_workspace.id, acct2, jp_a)
    d_jp_b = _bankinter_row(test_user.id, test_workspace.id, acct2, jp_b)
    d_cafe_a = _bankinter_row(test_user.id, test_workspace.id, acct2, cafe_a)
    d_cafe_a.notes = "deferred cafe note"
    d_cafe_b = _bankinter_row(test_user.id, test_workspace.id, acct2, cafe_b)
    session.add_all([d_jp_a, d_jp_b, d_cafe_a, d_cafe_b])
    await session.commit()
    d_jp_a_id, d_jp_b_id, d_cafe_a_id = d_jp_a.id, d_jp_b.id, d_cafe_a.id

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [jp_b, cafe_b])
    rows2 = await _account_rows(session, acct2.id)
    by_id2 = {r.id: r for r in rows2}
    assert len(rows2) == 3
    assert d_jp_a_id in by_id2 and d_jp_b_id in by_id2
    assert d_cafe_a_id in by_id2
    assert by_id2[d_cafe_a_id].external_id == cafe_b.external_id
    assert by_id2[d_cafe_a_id].notes == "deferred cafe note"


@pytest.mark.asyncio
async def test_eb_reconciliation_transfers_pending_grouped_reconciliation_suggestions(
    session: AsyncSession, test_user, test_workspace,
):
    """When deferred reconciliation retires a duplicate booked UUID, pending
    `ReconciliationSuggestion` rows (including a grouped multi-invoice proposal)
    move atomically to the surviving transaction instead of cascading away, while
    a group that partially collides with an existing suggestion on the survivor
    is never split."""
    from app.models.reconciliation import ReconciliationSuggestion

    # Case 1: old_tx survives (user note), new_tx is retired carrying a grouped
    # 2-invoice pending proposal + an ungrouped pending proposal -> all move.
    conn1, acct1 = await _eb_account(session, test_user.id, test_workspace.id)
    old1 = _eb_txn(_santander_payload(
        "202609211430250983010001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA GROUP MATCH",
    ))
    new1 = _eb_txn(_santander_payload(
        "202609211430250983010002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA GROUP MATCH",
    ))
    r1_old = _bankinter_row(test_user.id, test_workspace.id, acct1, old1)
    r1_old.notes = "keep original"
    r1_new = _bankinter_row(test_user.id, test_workspace.id, acct1, new1)
    session.add_all([r1_old, r1_new])
    await session.flush()
    r1_old_id, r1_new_id = r1_old.id, r1_new.id

    grp_id = uuid.uuid4()
    inv_a, inv_b, inv_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session.add_all([
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r1_new_id,
            expectation_kind="invoice", expectation_id=inv_a, group_id=grp_id,
            strategy_id="exact", node="invoices", amount=Decimal("30.00"), status="pending",
        ),
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r1_new_id,
            expectation_kind="invoice", expectation_id=inv_b, group_id=grp_id,
            strategy_id="exact", node="invoices", amount=Decimal("41.40"), status="pending",
        ),
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r1_new_id,
            expectation_kind="invoice", expectation_id=inv_c, group_id=None,
            strategy_id="fuzzy", node="invoices", amount=Decimal("71.40"), status="pending",
        ),
    ])
    await session.commit()

    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [new1])
    rows1 = await _account_rows(session, acct1.id)
    assert [r.id for r in rows1] == [r1_old_id]

    moved = list(
        (
            await session.execute(
                select(ReconciliationSuggestion).where(
                    ReconciliationSuggestion.transaction_id == r1_old_id
                )
            )
        ).scalars()
    )
    assert {s.expectation_id for s in moved} == {inv_a, inv_b, inv_c}
    grouped_moved = [s for s in moved if s.expectation_id in (inv_a, inv_b)]
    assert {s.group_id for s in grouped_moved} == {grp_id}

    # Case 2: old_tx is retired carrying a grouped proposal where one invoice
    # already exists on surviving new_tx -> colliding group is not half-moved.
    conn2, acct2 = await _eb_account(session, test_user.id, test_workspace.id)
    old2 = _eb_txn(_santander_payload(
        "202609211430250983020001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA COLLIDING GROUP",
    ))
    new2 = _eb_txn(_santander_payload(
        "202609211430250983020002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA COLLIDING GROUP",
    ))
    r2_old = _bankinter_row(test_user.id, test_workspace.id, acct2, old2)
    r2_new = _bankinter_row(test_user.id, test_workspace.id, acct2, new2)
    r2_new.notes = "keep newer"
    session.add_all([r2_old, r2_new])
    await session.flush()
    r2_old_id, r2_new_id = r2_old.id, r2_new.id

    grp2_id = uuid.uuid4()
    inv_d, inv_e = uuid.uuid4(), uuid.uuid4()
    session.add_all([
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r2_new_id,
            expectation_kind="invoice", expectation_id=inv_d, group_id=None,
            strategy_id="exact", node="invoices", amount=Decimal("71.40"), status="pending",
        ),
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r2_old_id,
            expectation_kind="invoice", expectation_id=inv_d, group_id=grp2_id,
            strategy_id="exact", node="invoices", amount=Decimal("30.00"), status="pending",
        ),
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r2_old_id,
            expectation_kind="invoice", expectation_id=inv_e, group_id=grp2_id,
            strategy_id="exact", node="invoices", amount=Decimal("41.40"), status="pending",
        ),
    ])
    await session.commit()

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [new2])
    rows2 = await _account_rows(session, acct2.id)
    assert [r.id for r in rows2] == [r2_new_id]

    remaining = list(
        (
            await session.execute(
                select(ReconciliationSuggestion).where(
                    ReconciliationSuggestion.transaction_id == r2_new_id
                )
            )
        ).scalars()
    )
    assert [s.expectation_id for s in remaining] == [inv_d]


@pytest.mark.asyncio
async def test_bulk_update_category_preserves_concurrent_raw_data_when_row_cached(
    session: AsyncSession, test_user, test_workspace,
):
    """When a caller (such as MCP `propose_categorize_transactions`) already
    loaded a `Transaction` ORM row into the session before a concurrent sync
    re-key updated `raw_data`, `bulk_update_category` refreshes the locked row
    via `populate_existing=True` so marking `USER_EDITED_KEY` never overwrites
    the bank's fresh metadata with stale cached `raw_data`."""
    from sqlalchemy import update as sa_update
    from app.models.transaction import USER_EDITED_KEY
    from app.services.transaction_service import bulk_update_category

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    cat = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Shopping", icon="tag", color="#333333", is_system=False,
    )
    old_raw = _santander_payload("202609211430250982010001", booking_date="2026-09-21")
    tx = _bankinter_row(test_user.id, test_workspace.id, account, _eb_txn(old_raw))
    session.add_all([cat, tx])
    await session.commit()
    cat_id, tx_id = cat.id, tx.id

    # Preview query loads `tx` into `session.identity_map` with `old_raw`.
    preview_tx = (
        await session.execute(select(Transaction).where(Transaction.id == tx_id))
    ).scalar_one()
    assert preview_tx.raw_data is not None
    assert preview_tx.raw_data["entry_reference"] == "202609211430250982010001"

    # Simulate a concurrent bank sync re-keying the row in the database before
    # `bulk_update_category` acquires its row lock.
    fresh_raw = _santander_payload("202609211430250982010002", booking_date="2026-09-22")
    await session.execute(
        sa_update(Transaction)
        .where(Transaction.id == tx_id)
        .values(raw_data=fresh_raw)
        .execution_options(synchronize_session=False)
    )

    updated = await bulk_update_category(
        session, test_workspace.id, [tx_id], cat_id, mark_user_edit=True,
    )
    assert updated == 1

    session.expire_all()
    refreshed = await session.get(Transaction, tx_id)
    assert refreshed is not None
    assert refreshed.category_id == cat_id
    assert refreshed.raw_data is not None
    assert refreshed.raw_data["entry_reference"] == "202609211430250982010002"
    assert refreshed.raw_data["booking_date"] == "2026-09-22"
    assert refreshed.raw_data[USER_EDITED_KEY] is True


@pytest.mark.asyncio
async def test_eb_reconciliation_skips_pending_recurring_suggestion_when_survivor_linked(
    session: AsyncSession, test_user, test_workspace,
):
    """When deferred reconciliation keeps a surviving transaction that is
    already linked to recurring bill A, a pending `recurring` suggestion for
    bill B on the retired duplicate is NOT transferred onto the survivor,
    while an unlinked survivor still receives pending recurring suggestions."""
    from app.models.reconciliation import ReconciliationSuggestion
    from app.models.recurring_transaction import RecurringTransaction

    conn, acct = await _eb_account(session, test_user.id, test_workspace.id)
    bill_a = RecurringTransaction(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        account_id=acct.id,
        description="Bill A",
        amount=Decimal("71.40"),
        type="debit",
        currency="EUR",
        frequency="monthly",
        start_date=date(2026, 1, 1),
        next_occurrence=date(2026, 10, 1),
    )
    bill_b = RecurringTransaction(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        account_id=acct.id,
        description="Bill B",
        amount=Decimal("71.40"),
        type="debit",
        currency="EUR",
        frequency="monthly",
        start_date=date(2026, 1, 1),
        next_occurrence=date(2026, 10, 1),
    )
    session.add_all([bill_a, bill_b])
    await session.flush()
    bill_a_id, bill_b_id = bill_a.id, bill_b.id

    old1 = _eb_txn(_santander_payload(
        "202609211430250981010001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA RECURRING LINKED",
    ))
    new1 = _eb_txn(_santander_payload(
        "202609211430250981010002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA RECURRING LINKED",
    ))
    r1_old = _bankinter_row(test_user.id, test_workspace.id, acct, old1)
    r1_old.recurring_transaction_id = bill_a_id
    r1_new = _bankinter_row(test_user.id, test_workspace.id, acct, new1)
    session.add_all([r1_old, r1_new])
    await session.flush()
    r1_old_id, r1_new_id = r1_old.id, r1_new.id

    inv_id = uuid.uuid4()
    session.add_all([
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r1_new_id,
            expectation_kind="recurring", expectation_id=bill_b_id, group_id=None,
            strategy_id="exact", node="recurring", amount=Decimal("71.40"), status="pending",
        ),
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r1_new_id,
            expectation_kind="invoice", expectation_id=inv_id, group_id=None,
            strategy_id="exact", node="invoices", amount=Decimal("71.40"), status="pending",
        ),
    ])
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [new1])
    rows1 = await _account_rows(session, acct.id)
    assert [r.id for r in rows1] == [r1_old_id]
    assert rows1[0].recurring_transaction_id == bill_a_id

    moved = list(
        (
            await session.execute(
                select(ReconciliationSuggestion).where(
                    ReconciliationSuggestion.transaction_id == r1_old_id
                )
            )
        ).scalars()
    )
    assert [(s.expectation_kind, s.expectation_id) for s in moved] == [("invoice", inv_id)]

    # Control: when the survivor has no `recurring_transaction_id`, the pending
    # `recurring` suggestion moves over as normal.
    conn2, acct2 = await _eb_account(session, test_user.id, test_workspace.id)
    old2 = _eb_txn(_santander_payload(
        "202609211430250981020001", booking_date="2026-09-21", value_date="2026-09-19",
        remittance="COMPRA RECURRING UNLINKED",
    ))
    new2 = _eb_txn(_santander_payload(
        "202609211430250981020002", booking_date="2026-09-22", value_date="2026-09-19",
        remittance="COMPRA RECURRING UNLINKED",
    ))
    r2_old = _bankinter_row(test_user.id, test_workspace.id, acct2, old2)
    r2_old.notes = "keep unlinked"
    r2_new = _bankinter_row(test_user.id, test_workspace.id, acct2, new2)
    session.add_all([r2_old, r2_new])
    await session.flush()
    r2_old_id, r2_new_id = r2_old.id, r2_new.id
    session.add(
        ReconciliationSuggestion(
            workspace_id=test_workspace.id, transaction_id=r2_new_id,
            expectation_kind="recurring", expectation_id=bill_b_id, group_id=None,
            strategy_id="exact", node="recurring", amount=Decimal("71.40"), status="pending",
        )
    )
    await session.commit()

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [new2])
    rows2 = await _account_rows(session, acct2.id)
    assert [r.id for r in rows2] == [r2_old_id]
    moved2 = list(
        (
            await session.execute(
                select(ReconciliationSuggestion).where(
                    ReconciliationSuggestion.transaction_id == r2_old_id
                )
            )
        ).scalars()
    )
    assert [(s.expectation_kind, s.expectation_id) for s in moved2] == [("recurring", bill_b_id)]


@pytest.mark.asyncio
async def test_eb_merchant_comparison_keeps_arabic_vowel_marks_attached_to_tokens(
    session: AsyncSession, test_user, test_workspace,
):
    """Non-precomposed combining marks (such as Arabic vowel marks in
    Muhammad `\u0645\u064f\u062d\u064e\u0645\u064e\u0651\u062f` vs Ahmad
    `\u0623\u064e\u062d\u0652\u0645\u064e\u062f`) must stay attached to their
    word tokens rather than splitting names into overlapping single letters in
    both Path 4 and deferred reconciliation."""
    muhammad = "\u0645\u064f\u062d\u064e\u0645\u064e\u0651\u062f"
    ahmad = "\u0623\u064e\u062d\u0652\u0645\u064e\u062f"

    def _paypal_payload(ref: str, bdate: str, additional: str) -> dict:
        return {
            **_santander_payload(
                ref,
                amount="11.99",
                booking_date=bdate,
                value_date="2026-09-24",
                remittance="PAYPAL",
            ),
            "additional_information": additional,
        }

    # Path 4: distinct Arabic names with vowel marks stay 2 rows.
    conn1, acct1 = await _eb_account(session, test_user.id, test_workspace.id)
    ar_a = _eb_txn(_paypal_payload("202609211430250980010001", "2026-09-21", muhammad))
    ar_b = _eb_txn(_paypal_payload("202609211430250980010002", "2026-09-22", ahmad))
    r_ar = _bankinter_row(test_user.id, test_workspace.id, acct1, ar_a)
    session.add(r_ar)
    await session.commit()
    r_ar_id = r_ar.id

    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [ar_b])
    rows1 = await _account_rows(session, acct1.id)
    by_id1 = {r.id: r for r in rows1}
    assert len(rows1) == 2
    assert by_id1[r_ar_id].external_id == ar_a.external_id
    assert ar_b.external_id in {r.external_id for r in rows1}

    # Deferred reconciliation: distinct Arabic names with vowel marks stay 2 rows.
    conn2, acct2 = await _eb_account(session, test_user.id, test_workspace.id)
    d_ar_a = _bankinter_row(test_user.id, test_workspace.id, acct2, ar_a)
    d_ar_b = _bankinter_row(test_user.id, test_workspace.id, acct2, ar_b)
    session.add_all([d_ar_a, d_ar_b])
    await session.commit()
    d_ar_a_id, d_ar_b_id = d_ar_a.id, d_ar_b.id

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [ar_b])
    rows2 = await _account_rows(session, acct2.id)
    by_id2 = {r.id: r for r in rows2}
    assert len(rows2) == 2
    assert d_ar_a_id in by_id2 and d_ar_b_id in by_id2


@pytest.mark.asyncio
async def test_eb_restamp_rekeyed_fx_ignores_typed_primary_from_previous_display_currency(
    session: AsyncSession, test_user, test_workspace,
):
    """`_restamp_rekeyed_fx` only skips rate restamping when
    `amount_primary_typed` matches the user's current display currency
    (`amount_primary_typed_currency`). A typed amount left over from a previous
    display currency does not block restamping to the new booking date's rate."""
    from app.services.connection_service import _restamp_rekeyed_fx

    conn, acct = await _eb_account(session, test_user.id, test_workspace.id)
    tx = _bankinter_row(
        test_user.id,
        test_workspace.id,
        acct,
        _eb_txn(_santander_payload("202609211430250979010001", amount="100.00", booking_date="2026-09-22")),
    )
    tx.currency = "EUR"
    tx.amount = Decimal("100.00")
    tx.date = date(2026, 9, 22)
    tx.amount_primary = Decimal("108.00")
    tx.amount_primary_typed = Decimal("550.00")
    tx.amount_primary_typed_currency = "BRL"
    session.add(tx)
    await session.commit()

    # Current display currency is USD, while typed primary was recorded in BRL:
    # restamp MUST run.
    with patch(
        "app.services.connection_service.stamp_primary_amount",
        new_callable=AsyncMock,
    ) as mock_stamp:
        await _restamp_rekeyed_fx(
            session,
            test_user.id,
            tx,
            account_currency="EUR",
            user_currency="USD",
        )
        mock_stamp.assert_awaited_once()

    # Control: when display currency matches `amount_primary_typed_currency`
    # (BRL), the typed amount is respected and restamp is skipped.
    with patch(
        "app.services.connection_service.stamp_primary_amount",
        new_callable=AsyncMock,
    ) as mock_stamp_brl:
        await _restamp_rekeyed_fx(
            session,
            test_user.id,
            tx,
            account_currency="EUR",
            user_currency="BRL",
        )
        mock_stamp_brl.assert_not_awaited()


@pytest.mark.asyncio
async def test_eb_reconciliation_preserves_mortgage_breakdown_posted_category_and_adopted_description(
    session: AsyncSession, test_user, test_workspace,
):
    """Complete-fetch reconciliation must:
    1. Keep both rows when the revised posted row has a MortgagePaymentAllocation.
    2. Keep both rows when the original row has a note and the user categorized
       the revised posted row via `update_transaction`.
    3. Preserve an adopted manual row's description (`ADOPTED_MANUAL_KEY`) even
       when its description equals `original_description`."""
    from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
    from app.models.transaction import USER_EDITED_KEY
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service
    from app.services.connection_service import ADOPTED_MANUAL_KEY

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    loan_account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Home Mortgage",
        type="loan",
        currency="EUR",
        balance=Decimal("-100000.00"),
    )
    cat_groceries = Category(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Groceries",
        icon="shopping-cart",
        color="#22C55E",
    )
    session.add_all([loan_account, cat_groceries])
    await session.flush()

    # Pair 1: Original has a note; user later categorizes the revised posted row via update_transaction.
    p1_orig_txn = _eb_txn(_santander_payload(
        "202609211430250111110001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA MERCADO",
        amount="55.00",
    ))
    p1_orig = _bankinter_row(test_user.id, test_workspace.id, account, p1_orig_txn)
    p1_orig.notes = "held note"

    # Pair 2: Revised posted row will receive a MortgagePaymentAllocation.
    p2_orig_txn = _eb_txn(_santander_payload(
        "202609211430250222220001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="PRESTACAO HABITACAO",
        amount="71.40",
    ))
    p2_orig = _bankinter_row(test_user.id, test_workspace.id, account, p2_orig_txn)
    p2_orig.notes = "mortgage note"

    # Pair 3: Adopted manual row whose description equals original_description.
    p3_orig_txn = _eb_txn(_santander_payload(
        "202609211430250333330001",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="ALPHA SHOP",
        amount="19.99",
    ))
    p3_orig = _bankinter_row(test_user.id, test_workspace.id, account, p3_orig_txn)
    p3_orig.description = "ALPHA SHOP"
    p3_orig.original_description = "ALPHA SHOP"
    p3_orig.raw_data = {**(p3_orig.raw_data or {}), ADOPTED_MANUAL_KEY: True}

    session.add_all([p1_orig, p2_orig, p3_orig])
    await session.commit()
    p1_orig_id, p2_orig_id, p3_orig_id = p1_orig.id, p2_orig.id, p3_orig.id

    p1_rev = _eb_txn(_santander_payload(
        "202609211430250111110002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="COMPRA MERCADO",
        amount="55.00",
    ))
    p2_rev = _eb_txn(_santander_payload(
        "202609211430250222220002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="PRESTACAO HABITACAO",
        amount="71.40",
    ))
    p3_rev = _eb_txn(_santander_payload(
        "202609211430250333330002",
        booking_date="2026-09-22",
        value_date="2026-09-21",
        remittance="SHOP ALPHA",
        amount="19.99",
    ))

    # Truncated sync inserts the three revised rows alongside the three original rows.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_rev, p2_rev, p3_rev], truncated=True
    )
    after_trunc = {r.external_id: r for r in await _account_rows(session, account_id)}
    p1_new = after_trunc[p1_rev.external_id]
    p2_new = after_trunc[p2_rev.external_id]
    p1_new_id, p2_new_id = p1_new.id, p2_new.id

    # User picks a category on posted p1_new via update_transaction (records USER_EDITED_KEY).
    await transaction_service.update_transaction(
        session,
        p1_new_id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(category_id=cat_groceries.id),
    )
    await session.refresh(p1_new)
    assert (p1_new.raw_data or {}).get(USER_EDITED_KEY) is True

    # User splits mortgage payment p2_new without editing the transaction itself.
    loan_tx = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=loan_account.id,
        description="Principal",
        amount=Decimal("60.00"),
        currency="EUR",
        date=date(2026, 9, 21),
        effective_date=date(2026, 9, 21),
        type="credit",
        source="manual",
        status="posted",
    )
    session.add(loan_tx)
    await session.flush()
    breakdown = MortgagePaymentAllocation(
        workspace_id=test_workspace.id,
        payment_transaction_id=p2_new_id,
        loan_account_id=loan_account.id,
        loan_transaction_id=loan_tx.id,
        principal_amount=Decimal("60.00"),
        interest_amount=Decimal("11.40"),
    )
    session.add(breakdown)
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    breakdown_id = breakdown.id

    # Complete sync must preserve:
    # - Both p1 rows (p1_orig note + p1_new user category)
    # - Both p2 rows and the MortgagePaymentAllocation breakdown
    # - Single p3 row keeping adopted manual description "ALPHA SHOP"
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_rev, p2_rev, p3_rev], truncated=False
    )
    final_rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(final_rows) == {p1_orig_id, p1_new_id, p2_orig_id, p2_new_id, p3_orig_id}
    assert final_rows[p1_orig_id].notes == "held note"
    assert final_rows[p1_new_id].category_id == cat_groceries.id
    assert await session.get(MortgagePaymentAllocation, breakdown_id) is not None
    assert final_rows[p3_orig_id].external_id == p3_rev.external_id
    assert final_rows[p3_orig_id].description == "ALPHA SHOP"


@pytest.mark.asyncio
async def test_eb_ambiguous_exact_ref_does_not_reserve_or_misrekey(
    session: AsyncSession, test_user, test_workspace,
):
    """Exact-reference reservation must apply Path 4's uniqueness check:
    1. When two stored rows share `BATCH-1` and ALPHA's reissue arrives before
       BETA's updated `BATCH-1`, BETA must not reserve ALPHA's row — ALPHA
       re-keys onto ALPHA's row, leaving BETA's row as the unique `BATCH-1`
       match so both re-key cleanly with zero duplicates.
    2. When two stored rows share `BATCH-1` and only one updated `BATCH-1`
       arrives, neither row is re-keyed onto the wrong one (worst case: a
       duplicate row is inserted).
    3. When only one stored row holds `BATCH-1`, exact-reference priority still
       reserves that row against an earlier rewritten-ref entry."""
    # Case 1: two rows share BATCH-1; ALPHA reissues before BETA's updated BATCH-1.
    conn1, acc1 = await _eb_account(session, test_user.id, test_workspace.id)
    acc1_id = acc1.id
    alpha_old_txn = _eb_txn(_santander_payload(
        "BATCH-1", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET", amount="71.40",
    ))
    beta_old_txn = _eb_txn(_santander_payload(
        "BATCH-1", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="BETA COFFEE", amount="71.40",
    ))
    alpha_row = _bankinter_row(test_user.id, test_workspace.id, acc1, alpha_old_txn)
    alpha_row.notes = "alpha-note"
    beta_row = _bankinter_row(test_user.id, test_workspace.id, acc1, beta_old_txn)
    beta_row.notes = "beta-note"
    session.add_all([alpha_row, beta_row])
    await session.commit()
    alpha_id, beta_id = alpha_row.id, beta_row.id

    alpha_reissue = _eb_txn(_santander_payload(
        "BATCH-1-NEW", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET", amount="71.40",
    ))
    beta_updated = _eb_txn(_santander_payload(
        "BATCH-1", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="BETA COFFEE LISBOA", amount="71.40",
    ))
    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [alpha_reissue, beta_updated])
    rows1 = {r.id: r for r in await _account_rows(session, acc1_id)}
    assert set(rows1) == {alpha_id, beta_id}
    assert rows1[alpha_id].external_id == alpha_reissue.external_id
    assert rows1[alpha_id].notes == "alpha-note"
    assert rows1[beta_id].external_id == beta_updated.external_id
    assert rows1[beta_id].notes == "beta-note"

    # Case 2a: two different-merchant rows share BATCH-1 and only BETA's
    # updated BATCH-1 arrives -> merchant filtering disambiguates cleanly onto
    # BETA without touching ALPHA.
    conn2, acc2 = await _eb_account(session, test_user.id, test_workspace.id)
    acc2_id = acc2.id
    r2_a = _bankinter_row(test_user.id, test_workspace.id, acc2, alpha_old_txn)
    r2_a.notes = "alpha-only"
    r2_b = _bankinter_row(test_user.id, test_workspace.id, acc2, beta_old_txn)
    r2_b.notes = "beta-only"
    session.add_all([r2_a, r2_b])
    await session.commit()
    r2_a_id, r2_b_id = r2_a.id, r2_b.id

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [beta_updated])
    rows2 = {r.id: r for r in await _account_rows(session, acc2_id)}
    assert set(rows2) == {r2_a_id, r2_b_id}
    assert rows2[r2_a_id].external_id == alpha_old_txn.external_id
    assert rows2[r2_a_id].notes == "alpha-only"
    assert rows2[r2_b_id].external_id == beta_updated.external_id
    assert rows2[r2_b_id].notes == "beta-only"

    # Case 2b: two same-merchant rows share BATCH-1 -> still ambiguous, neither
    # is re-keyed and the incoming entry inserts as a new row.
    conn2b, acc2b = await _eb_account(session, test_user.id, test_workspace.id)
    acc2b_id = acc2b.id
    beta_old_2 = _eb_txn(_santander_payload(
        "BATCH-1", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="BETA COFFEE", amount="71.40",
    ))
    r2b_1 = _bankinter_row(test_user.id, test_workspace.id, acc2b, beta_old_txn)
    r2b_1.external_id = "eb-beta-1"
    r2b_2 = _bankinter_row(test_user.id, test_workspace.id, acc2b, beta_old_2)
    r2b_2.external_id = "eb-beta-2"
    session.add_all([r2b_1, r2b_2])
    await session.commit()
    r2b_1_id, r2b_2_id = r2b_1.id, r2b_2.id

    await _sync_eb(session, conn2b, test_workspace.id, test_user.id, [beta_updated])
    rows2b = {r.id: r for r in await _account_rows(session, acc2b_id)}
    assert len(rows2b) == 3
    assert rows2b[r2b_1_id].external_id == "eb-beta-1"
    assert rows2b[r2b_2_id].external_id == "eb-beta-2"

    # Case 3: single stored row holds BATCH-1 -> exact-ref entry still reserves it.
    conn3, acc3 = await _eb_account(session, test_user.id, test_workspace.id)
    acc3_id = acc3.id
    r3 = _bankinter_row(test_user.id, test_workspace.id, acc3, alpha_old_txn)
    r3.notes = "keep-on-exact"
    session.add(r3)
    await session.commit()
    r3_id = r3.id

    alpha_exact_updated = _eb_txn(_santander_payload(
        "BATCH-1", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET LISBOA", amount="71.40",
    ))
    await _sync_eb(
        session, conn3, test_workspace.id, test_user.id, [alpha_reissue, alpha_exact_updated]
    )
    rows3 = {r.id: r for r in await _account_rows(session, acc3_id)}
    assert len(rows3) == 2
    assert rows3[r3_id].external_id == alpha_exact_updated.external_id
    assert rows3[r3_id].notes == "keep-on-exact"


@pytest.mark.asyncio
async def test_eb_reconciliation_preserves_declined_reconciliation_suggestion(
    session: AsyncSession, test_user, test_workspace,
):
    """Complete-fetch reconciliation must never cascade-delete a declined
    `ReconciliationSuggestion`: keep both rows when the original also carries
    user work, or keep the revised row (deleting the pristine original)."""
    from app.models.reconciliation import ReconciliationSuggestion

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    p1_orig_txn = _eb_txn(_santander_payload(
        "202609211500000111110001", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="DECLINED BOTH", amount="42.00",
    ))
    p1_orig = _bankinter_row(test_user.id, test_workspace.id, account, p1_orig_txn)
    p1_orig.notes = "orig note"

    p2_orig_txn = _eb_txn(_santander_payload(
        "202609211500000222220001", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="DECLINED NEW ONLY", amount="43.00",
    ))
    p2_orig = _bankinter_row(test_user.id, test_workspace.id, account, p2_orig_txn)

    session.add_all([p1_orig, p2_orig])
    await session.commit()
    p1_orig_id, p2_orig_id = p1_orig.id, p2_orig.id

    p1_rev = _eb_txn(_santander_payload(
        "202609211500000111110002", booking_date="2026-09-22", value_date="2026-09-21",
        remittance="DECLINED BOTH", amount="42.00",
    ))
    p2_rev = _eb_txn(_santander_payload(
        "202609211500000222220002", booking_date="2026-09-22", value_date="2026-09-21",
        remittance="DECLINED NEW ONLY", amount="43.00",
    ))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_rev, p2_rev],
        truncated=True, rules=True,
    )
    after_trunc = {r.external_id: r for r in await _account_rows(session, account_id)}
    p1_new = after_trunc[p1_rev.external_id]
    p2_new = after_trunc[p2_rev.external_id]
    p1_new_id, p2_new_id = p1_new.id, p2_new.id

    s1 = ReconciliationSuggestion(
        workspace_id=test_workspace.id,
        transaction_id=p1_new_id,
        expectation_kind="invoice",
        expectation_id=uuid.uuid4(),
        strategy_id="exact_amount",
        node="invoice",
        amount=Decimal("42.00"),
        status="declined",
    )
    s2 = ReconciliationSuggestion(
        workspace_id=test_workspace.id,
        transaction_id=p2_new_id,
        expectation_kind="invoice",
        expectation_id=uuid.uuid4(),
        strategy_id="exact_amount",
        node="invoice",
        amount=Decimal("43.00"),
        status="declined",
    )
    session.add_all([s1, s2])
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    s1_id, s2_id = s1.id, s2.id

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_rev, p2_rev], truncated=False
    )
    final_rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(final_rows) == {p1_orig_id, p1_new_id, p2_new_id}
    assert p2_orig_id not in final_rows
    assert await session.get(ReconciliationSuggestion, s1_id) is not None
    assert await session.get(ReconciliationSuggestion, s2_id) is not None


@pytest.mark.asyncio
async def test_eb_reconciliation_merges_identical_payee_and_protects_distinct_payees(
    session: AsyncSession, test_user, test_workspace,
):
    """When both posted copies share the same creditor payee with no other user
    work, complete-fetch reconciliation must merge them (keeping the payee and
    any original notes). When payees differ, both rows stay intact."""
    from app.models.payee import Payee
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    other_payee = Payee(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Other Vendor",
    )
    session.add(other_payee)
    await session.commit()
    other_payee_id = other_payee.id

    def _creditor_payload(ref: str, bdate: str, rem: str, amount: str, creditor: str) -> dict:
        p = _santander_payload(
            ref, booking_date=bdate, value_date="2026-09-21", remittance=rem, amount=amount
        )
        p["creditor"] = {"name": creditor}
        return p

    # Sync 1: land 3 posted rows that all have Enable Banking creditor payees.
    p1_orig_txn = _eb_txn(_creditor_payload(
        "202609211600000111110001", "2026-09-21", "PRISTINE CAFE", "12.00", "Cafe Lisboa"
    ))
    p2_orig_txn = _eb_txn(_creditor_payload(
        "202609211600000222220001", "2026-09-21", "NOTED CAFE", "13.00", "Cafe Lisboa"
    ))
    p3_orig_txn = _eb_txn(_creditor_payload(
        "202609211600000333330001", "2026-09-21", "CHANGED PAYEE", "14.00", "Cafe Lisboa"
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [p1_orig_txn, p2_orig_txn, p3_orig_txn], truncated=False,
    )
    after_s1 = {r.external_id: r for r in await _account_rows(session, account_id)}
    p1_orig = after_s1[p1_orig_txn.external_id]
    p2_orig = after_s1[p2_orig_txn.external_id]
    p3_orig = after_s1[p3_orig_txn.external_id]
    p2_orig.notes = "keep my note"
    cafe_payee_id = p1_orig.payee_id
    assert cafe_payee_id is not None
    assert p2_orig.payee_id == cafe_payee_id
    assert p3_orig.payee_id == cafe_payee_id
    p1_orig_id, p2_orig_id, p3_orig_id = p1_orig.id, p2_orig.id, p3_orig.id
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()

    # Sync 2 (truncated): revised booking_date duplicates land with the same creditor payee.
    p1_rev = _eb_txn(_creditor_payload(
        "202609211600000111110002", "2026-09-22", "PRISTINE CAFE", "12.00", "Cafe Lisboa"
    ))
    p2_rev = _eb_txn(_creditor_payload(
        "202609211600000222220002", "2026-09-22", "NOTED CAFE", "13.00", "Cafe Lisboa"
    ))
    p3_rev = _eb_txn(_creditor_payload(
        "202609211600000333330002", "2026-09-22", "CHANGED PAYEE", "14.00", "Cafe Lisboa"
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [p1_rev, p2_rev, p3_rev], truncated=True,
    )
    after_s2 = {r.external_id: r for r in await _account_rows(session, account_id)}
    p3_new_id = after_s2[p3_rev.external_id].id
    assert after_s2[p1_rev.external_id].payee_id == cafe_payee_id
    assert after_s2[p2_rev.external_id].payee_id == cafe_payee_id

    # User reassigns payee on p3_new to a different payee.
    await transaction_service.update_transaction(
        session, p3_new_id, test_workspace.id, test_user.id,
        TransactionUpdate(payee_id=other_payee_id),
    )
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()

    # Sync 3 (complete): p1 & p2 merge cleanly keeping Cafe Lisboa (and p2's note);
    # p3 keeps both rows because payees differ.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [p1_rev, p2_rev, p3_rev], truncated=False,
    )
    final_rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(final_rows) == {p1_orig_id, p2_orig_id, p3_orig_id, p3_new_id}
    assert final_rows[p1_orig_id].external_id == p1_rev.external_id
    assert final_rows[p1_orig_id].payee_id == cafe_payee_id
    assert final_rows[p2_orig_id].external_id == p2_rev.external_id
    assert final_rows[p2_orig_id].payee_id == cafe_payee_id
    assert final_rows[p2_orig_id].notes == "keep my note"
    assert final_rows[p3_orig_id].payee_id == cafe_payee_id
    assert final_rows[p3_new_id].payee_id == other_payee_id


@pytest.mark.asyncio
async def test_eb_reconciliation_preserves_explicitly_cleared_posted_category(
    session: AsyncSession, test_user, test_workspace,
):
    """Clearing the category on a revised posted row via `update_transaction` or
    `bulk_update_category` must record edit provenance so complete-fetch
    reconciliation does not delete the revised row and restore the old row's
    category — both with and without a shared creditor payee."""
    from app.models.rule import Rule
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    cat_food = Category(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Dining",
        icon="utensils",
        color="#F97316",
    )
    session.add(cat_food)
    await session.flush()
    rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Auto Dining",
        conditions=[{"field": "description", "op": "contains", "value": "CLEARCAT"}],
        actions=[{"op": "set_category", "value": str(cat_food.id)}],
    )
    session.add(rule)
    await session.commit()
    cat_food_id = cat_food.id

    def _p(ref: str, bdate: str, rem: str, amount: str, creditor: str | None = None) -> dict:
        payload = _santander_payload(
            ref, booking_date=bdate, value_date="2026-09-21", remittance=rem, amount=amount
        )
        if creditor is not None:
            payload["creditor"] = {"name": creditor}
        return payload

    # Sync 1: land 2 posted rows auto-categorized by rule (one without payee, one with creditor payee).
    p1_orig_txn = _eb_txn(_p("202609211700000111110001", "2026-09-21", "CLEARCAT NOPAYEE", "21.00"))
    p2_orig_txn = _eb_txn(_p(
        "202609211700000222220001", "2026-09-21", "CLEARCAT WITHPAYEE", "22.00", "Bistro PT"
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_orig_txn, p2_orig_txn],
        truncated=False, rules=True,
    )
    after_s1 = {r.external_id: r for r in await _account_rows(session, account_id)}
    p1_orig = after_s1[p1_orig_txn.external_id]
    p2_orig = after_s1[p2_orig_txn.external_id]
    p1_orig.notes = "old note 1"
    p2_orig.notes = "old note 2"
    assert p1_orig.category_id == cat_food_id
    assert p2_orig.category_id == cat_food_id
    p1_orig_id, p2_orig_id = p1_orig.id, p2_orig.id
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()

    # Sync 2 (truncated): revised copies land, also auto-categorized by rule.
    p1_rev = _eb_txn(_p("202609211700000111110002", "2026-09-22", "CLEARCAT NOPAYEE", "21.00"))
    p2_rev = _eb_txn(_p(
        "202609211700000222220002", "2026-09-22", "CLEARCAT WITHPAYEE", "22.00", "Bistro PT"
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_rev, p2_rev],
        truncated=True, rules=True,
    )
    after_s2 = {r.external_id: r for r in await _account_rows(session, account_id)}
    p1_new = after_s2[p1_rev.external_id]
    p2_new = after_s2[p2_rev.external_id]
    assert p1_new.category_id == cat_food_id
    assert p2_new.category_id == cat_food_id
    p1_new_id, p2_new_id = p1_new.id, p2_new.id

    # User clears category on p1_new via update_transaction and on p2_new via bulk_update_category.
    await transaction_service.update_transaction(
        session, p1_new_id, test_workspace.id, test_user.id,
        TransactionUpdate(category_id=None),
    )
    await transaction_service.bulk_update_category(
        session, test_workspace.id, [p2_new_id], None
    )
    conn.last_sync_at = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
    await session.commit()

    # Sync 3 (complete): both pairs must keep their revised rows uncategorized.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [p1_rev, p2_rev], truncated=False
    )
    final_rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(final_rows) == {p1_orig_id, p1_new_id, p2_orig_id, p2_new_id}
    assert final_rows[p1_orig_id].category_id == cat_food_id
    assert final_rows[p1_new_id].category_id is None
    assert final_rows[p2_orig_id].category_id == cat_food_id
    assert final_rows[p2_new_id].category_id is None


@pytest.mark.asyncio
async def test_eb_exact_ref_merchant_check_and_reservation_against_weaker_stem(
    session: AsyncSession, test_user, test_workspace,
):
    """When ALPHA and BETA share exact `entry_reference` R with different
    merchants:
    1. In `[X (ALPHA next day rotated R'), O (ALPHA ref R), BETA_reissue]`,
       O's compatible exact-ref holder is uniquely ALPHA, so O reserves ALPHA
       against weaker stem match X, O re-keys ALPHA, BETA_reissue re-keys BETA,
       and X lands as its own row.
    2. Even when only BETA holds R, an incoming ALPHA entry with ref R never
       binds BETA or attaches BETA's notes/category to ALPHA."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    ref_r = "202609211430250992990001"
    ref_r_prime = "202609211430250992990002"
    ref_beta_reissue = "202609211430250992990099"

    alpha_held_txn = _eb_txn(_santander_payload(
        ref_r, booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET", amount="71.40",
    ))
    beta_held_txn = _eb_txn(_santander_payload(
        ref_r, booking_date="2026-09-21", value_date="2026-09-21",
        remittance="BETA COFFEE", amount="71.40",
    ))
    alpha_row = _bankinter_row(test_user.id, test_workspace.id, account, alpha_held_txn)
    alpha_row.notes = "alpha-note"
    beta_row = _bankinter_row(test_user.id, test_workspace.id, account, beta_held_txn)
    beta_row.notes = "beta-note"
    session.add_all([alpha_row, beta_row])
    await session.commit()
    alpha_id, beta_id = alpha_row.id, beta_row.id

    x_next_day = _eb_txn(_santander_payload(
        ref_r_prime, booking_date="2026-09-22", value_date="2026-09-21",
        remittance="ALPHA MARKET", amount="71.40",
    ))
    o_original = _eb_txn(_santander_payload(
        ref_r, booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET LISBOA", amount="71.40",
    ))
    beta_reissue = _eb_txn(_santander_payload(
        ref_beta_reissue, booking_date="2026-09-21", value_date="2026-09-21",
        remittance="BETA COFFEE", amount="71.40",
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        [x_next_day, o_original, beta_reissue],
    )
    rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert len(rows) == 3
    assert rows[alpha_id].external_id == o_original.external_id
    assert rows[alpha_id].notes == "alpha-note"
    assert rows[beta_id].external_id == beta_reissue.external_id
    assert rows[beta_id].notes == "beta-note"
    extra = [r for r in rows.values() if r.id not in {alpha_id, beta_id}]
    assert len(extra) == 1
    assert extra[0].external_id == x_next_day.external_id

    # Case 2: Only BETA holds R; incoming ALPHA with exact ref R must NOT bind BETA.
    conn2, acc2 = await _eb_account(session, test_user.id, test_workspace.id)
    acc2_id = acc2.id
    only_beta = _bankinter_row(test_user.id, test_workspace.id, acc2, beta_held_txn)
    only_beta.notes = "keep-on-beta"
    session.add(only_beta)
    await session.commit()
    only_beta_id = only_beta.id

    await _sync_eb(session, conn2, test_workspace.id, test_user.id, [o_original])
    rows2 = {r.id: r for r in await _account_rows(session, acc2_id)}
    assert len(rows2) == 2
    assert rows2[only_beta_id].external_id == beta_held_txn.external_id
    assert rows2[only_beta_id].notes == "keep-on-beta"


@pytest.mark.asyncio
async def test_eb_exact_ref_reservation_sees_later_claimant_forward_legacy_row(
    session: AsyncSession, test_user, test_workspace,
):
    """Exact-reference reservation must load the holder set visible to a later
    claimant's own Path 4 query (reaching `+3 + MAX_VALUE_DATE_LEAD` forward
    from the later entry's date). When held row A (Sept 21) and legacy row B
    (booked Oct 2, payload Sept 25) both hold ref R for the same merchant, a
    Sept 24 exact-ref claimant will see both A and B, so it must not reserve A
    against Sept 21's rewritten-ref entry."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    row_a_txn = _eb_txn(_santander_payload(
        "REF-SHARED-1", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET", amount="50.00",
    ))
    row_a = _bankinter_row(test_user.id, test_workspace.id, account, row_a_txn)
    row_a.notes = "row-a-note"

    # Legacy row B stored under booking_date Oct 2 with payload value_date Sept 25
    # (11 days after Sept 21, so outside Sept 21's +10-day window, but inside
    # Sept 24's +10-day window up to Oct 4 and within 3 days of Sept 24 by value_date).
    row_b_txn = _eb_txn(_santander_payload(
        "REF-SHARED-1", booking_date="2026-10-02", value_date="2026-09-25",
        remittance="ALPHA MARKET", amount="50.00",
    ))
    row_b = _bankinter_row(test_user.id, test_workspace.id, account, row_b_txn)
    row_b.date = date(2026, 10, 2)
    row_b.effective_date = date(2026, 10, 2)
    row_b.notes = "row-b-note"
    session.add_all([row_a, row_b])
    await session.commit()
    id_a, id_b = row_a.id, row_b.id

    current_sep21 = _eb_txn(_santander_payload(
        "REF-SHARED-1-NEW", booking_date="2026-09-21", value_date="2026-09-21",
        remittance="ALPHA MARKET", amount="50.00",
    ))
    later_sep24 = _eb_txn(_santander_payload(
        "REF-SHARED-1", booking_date="2026-09-24", value_date="2026-09-24",
        remittance="ALPHA MARKET LISBOA", amount="50.00",
    ))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [current_sep21, later_sep24],
    )
    rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(rows) == {id_a, id_b}
    assert rows[id_a].external_id == current_sep21.external_id
    assert rows[id_a].notes == "row-a-note"
    assert rows[id_b].external_id == later_sep24.external_id
    assert rows[id_b].notes == "row-b-note"


@pytest.mark.asyncio
async def test_eb_live_path4_respects_fetch_since_for_value_date_rekeys(
    session: AsyncSession, test_user, test_workspace,
):
    """Live Path 4 value-date re-keying must enforce the same `fetch_since`
    lower bound as deferred reconciliation: when only the Sept 21 payment is
    stored and a Sept 22 fetch returns a distinct Sept 22 payment sharing the
    same value_date and reference stem, Path 4 must insert the Sept 22 payment
    instead of overwriting the Sept 21 row (under both `since` and
    `provider.fetched_since_by_account`)."""
    pay1_txn = _eb_txn(_santander_payload(
        "CARD-PURCHASE-REFERENCE-1",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="COMPRA SUPERMERCADO",
        amount="71.40",
    ))
    pay2_txn = _eb_txn(_santander_payload(
        "CARD-PURCHASE-REFERENCE-2",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="COMPRA SUPERMERCADO",
        amount="71.40",
    ))

    # Case 1: `since` derived from `last_sync_at` (Oct 6 - 14d = Sept 22).
    conn1, acc1 = await _eb_account(session, test_user.id, test_workspace.id)
    acc1_id = acc1.id
    pay1_a = _bankinter_row(test_user.id, test_workspace.id, acc1, pay1_txn)
    pay1_a.notes = "sept-21-payment"
    conn1.last_sync_at = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)
    session.add(pay1_a)
    await session.commit()
    pay1_a_id = pay1_a.id

    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [pay2_txn])
    rows1 = {r.id: r for r in await _account_rows(session, acc1_id)}
    assert len(rows1) == 2
    assert rows1[pay1_a_id].external_id == pay1_txn.external_id
    assert rows1[pay1_a_id].notes == "sept-21-payment"
    assert {r.external_id for r in rows1.values()} == {pay1_txn.external_id, pay2_txn.external_id}

    # Case 2: Provider `fetched_since_by_account` narrows the fetch window to Sept 22.
    conn2, acc2 = await _eb_account(session, test_user.id, test_workspace.id)
    acc2_id = acc2.id
    pay1_b = _bankinter_row(test_user.id, test_workspace.id, acc2, pay1_txn)
    pay1_b.notes = "sept-21-90d-fallback"
    conn2.last_sync_at = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    session.add(pay1_b)
    await session.commit()
    pay1_b_id = pay1_b.id

    await _sync_eb(
        session,
        conn2,
        test_workspace.id,
        test_user.id,
        [pay2_txn],
        fetched_since=date(2026, 9, 22),
    )
    rows2 = {r.id: r for r in await _account_rows(session, acc2_id)}
    assert len(rows2) == 2
    assert rows2[pay1_b_id].external_id == pay1_txn.external_id
    assert rows2[pay1_b_id].notes == "sept-21-90d-fallback"
    assert {r.external_id for r in rows2.values()} == {pay1_txn.external_id, pay2_txn.external_id}


@pytest.mark.asyncio
async def test_eb_reconciliation_refreshes_effective_date_while_preserving_reporting_override(
    session: AsyncSession, test_user, test_workspace,
):
    """When deferred reconciliation keeps a checking-account debit with a
    `reporting_date_override` (Oct 15) and its bank date moves from Sept 30 to
    Oct 1, `effective_date` updates to Oct 1 (cash movement date) while
    `reporting_date_override` stays Oct 15. A manual `effective_bill_date`
    override continues to lock `effective_date`."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    orig_1 = _eb_txn(_santander_payload(
        "202609301200000111110001",
        booking_date="2026-09-30",
        value_date="2026-10-02",
        remittance="RENT PAYMENT",
        amount="900.00",
    ))
    assert orig_1.date == date(2026, 9, 30)
    row_1 = _bankinter_row(test_user.id, test_workspace.id, account, orig_1)
    row_1.effective_date = date(2026, 9, 30)
    row_1.reporting_date_override = date(2026, 10, 15)

    orig_2 = _eb_txn(_santander_payload(
        "202609301200000222220001",
        booking_date="2026-09-30",
        value_date="2026-10-02",
        remittance="UTILITY BILL",
        amount="85.00",
    ))
    assert orig_2.date == date(2026, 9, 30)
    row_2 = _bankinter_row(test_user.id, test_workspace.id, account, orig_2)
    row_2.effective_date = date(2026, 10, 10)
    row_2.effective_bill_date = date(2026, 10, 10)

    session.add_all([row_1, row_2])
    await session.commit()
    id_1, id_2 = row_1.id, row_2.id

    rev_1 = _eb_txn(_santander_payload(
        "202609301200000111110002",
        booking_date="2026-10-01",
        value_date="2026-10-02",
        remittance="RENT PAYMENT",
        amount="900.00",
    ))
    assert rev_1.date == date(2026, 10, 1)
    rev_2 = _eb_txn(_santander_payload(
        "202609301200000222220002",
        booking_date="2026-10-01",
        value_date="2026-10-02",
        remittance="UTILITY BILL",
        amount="85.00",
    ))
    assert rev_2.date == date(2026, 10, 1)

    # Truncated sync inserts the revised copies; complete sync reconciles them.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [rev_1, rev_2], truncated=True
    )
    assert len(await _account_rows(session, account_id)) == 4
    conn.last_sync_at = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
    await session.commit()

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [rev_1, rev_2], truncated=False
    )
    rows = {r.id: r for r in await _account_rows(session, account_id)}
    assert set(rows) == {id_1, id_2}
    assert rows[id_1].external_id == rev_1.external_id
    assert rows[id_1].date == date(2026, 10, 1)
    assert rows[id_1].effective_date == date(2026, 10, 1)
    assert rows[id_1].reporting_date_override == date(2026, 10, 15)
    assert rows[id_2].external_id == rev_2.external_id
    assert rows[id_2].date == date(2026, 10, 1)
    assert rows[id_2].effective_date == date(2026, 10, 10)
    assert rows[id_2].effective_bill_date == date(2026, 10, 10)


@pytest.mark.asyncio
async def test_eb_exact_ref_agreeing_counterparty_promotes_generic_pending_label(
    session: AsyncSession, test_user, test_workspace,
):
    """When structured counterparty identity (IBAN or name) is present on both
    payloads and agrees, a pending generic authorization label like
    'CARD AUTHORIZATION' settling to 'ALPHA MARKET' under the same
    entry_reference must promote the pending row and keep user notes, while
    disagreeing counterparties or merchant-only conflicts still veto."""
    from app.services.connection_service import _eb_exact_ref_contradicts

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    pending_raw = _santander_payload(
        "AUTH-7744",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="CARD AUTHORIZATION",
        amount="28.40",
    )
    pending_raw.pop("booking_date", None)
    pending_raw["status"] = "PDNG"
    pending_raw["creditor"] = {"name": "ALPHA MARKET"}
    pending_raw["creditor_account"] = {"iban": "ES1200490001500000123456"}
    pending_txn = _eb_txn(pending_raw, status="pending")

    held_pending = _bankinter_row(test_user.id, test_workspace.id, account, pending_txn)
    held_pending.status = "pending"
    held_pending.notes = "groceries for dinner"
    session.add(held_pending)
    await session.commit()
    pending_id = held_pending.id

    booked_raw = _santander_payload(
        "AUTH-7744",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="ALPHA MARKET",
        amount="28.40",
    )
    booked_raw["creditor"] = {"name": "ALPHA MARKET"}
    booked_raw["creditor_account"] = {"iban": "ES1200490001500000123456"}
    booked_txn = _eb_txn(booked_raw, status="posted")
    assert pending_txn.external_id != booked_txn.external_id

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked_txn])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 1
    assert rows[0].id == pending_id
    assert rows[0].status == "posted"
    assert rows[0].external_id == booked_txn.external_id
    assert rows[0].notes == "groceries for dinner"

    # Negative controls: disagreeing creditor name (even with shared IBAN) and
    # merchant-only remittance conflict (no structured counterparty) still veto.
    wrong_party = dict(booked_raw)
    wrong_party["creditor"] = {"name": "BETA BAKERY"}
    assert _eb_exact_ref_contradicts(pending_raw, wrong_party) is True

    no_party_a = _santander_payload(
        "AUTH-7744",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COMPRA ALPHA MARKET",
        amount="28.40",
    )
    no_party_b = _santander_payload(
        "AUTH-7744",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="COMPRA BETA BAKERY",
        amount="28.40",
    )
    assert _eb_exact_ref_contradicts(no_party_a, no_party_b) is True

    # Held row with no creditor name (shared IBAN only) and generic label in
    # `additional_information` (no remittance) still settles to the named merchant.
    iban_hold_raw = dict(pending_raw)
    iban_hold_raw.pop("creditor", None)
    iban_hold_raw.pop("remittance_information", None)
    iban_hold_raw["additional_information"] = "CARD AUTHORIZATION"
    assert _eb_exact_ref_contradicts(iban_hold_raw, booked_raw) is False

    # Blank entry with no text still matches a named entry under the same reference.
    blank_raw = dict(iban_hold_raw)
    blank_raw.pop("additional_information", None)
    assert _eb_exact_ref_contradicts(blank_raw, booked_raw) is False

    # Generic pending `CARD AUTHORIZATION` settling the next day with a location
    # (`ALPHA MARKET LONDON`, same reference/amount/creditor/IBAN) must still
    # promote the pending row to posted and preserve the user's note.
    conn_loc, account_loc = await _eb_account(session, test_user.id, test_workspace.id)
    account_loc_id = account_loc.id
    loc_pending_raw = dict(pending_raw)
    loc_pending_raw["entry_reference"] = "AUTH-7745"
    loc_pending_txn = _eb_txn(loc_pending_raw, status="pending")
    loc_held = _bankinter_row(test_user.id, test_workspace.id, account_loc, loc_pending_txn)
    loc_held.status = "pending"
    loc_held.notes = "london market groceries"
    session.add(loc_held)
    await session.commit()
    loc_pending_id = loc_held.id

    loc_booked_raw = dict(booked_raw)
    loc_booked_raw["entry_reference"] = "AUTH-7745"
    loc_booked_raw["remittance_information"] = ["ALPHA MARKET LONDON"]
    loc_booked_txn = _eb_txn(loc_booked_raw, status="posted")
    assert loc_pending_txn.external_id != loc_booked_txn.external_id
    assert _eb_exact_ref_contradicts(loc_pending_raw, loc_booked_raw) is False

    await _sync_eb(session, conn_loc, test_workspace.id, test_user.id, [loc_booked_txn])

    loc_rows = await _account_rows(session, account_loc_id)
    assert len(loc_rows) == 1
    assert loc_rows[0].id == loc_pending_id
    assert loc_rows[0].status == "posted"
    assert loc_rows[0].external_id == loc_booked_txn.external_id
    assert loc_rows[0].notes == "london market groceries"

    # Normalized transaction status decides the pending exemption (nested
    # Enable Banking payloads often omit raw `status`):
    # (a) A posted entry without raw `status` saying `CARD PAYMENT` must NOT be
    #     exempted into merging with a distinct next-day `ALPHA MARKET LONDON`.
    conn_booked_nostatus, account_booked_nostatus = await _eb_account(
        session, test_user.id, test_workspace.id
    )
    account_booked_nostatus_id = account_booked_nostatus.id
    nested_booked_raw = _santander_payload(
        "AUTH-7746",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="CARD PAYMENT",
        amount="28.40",
    )
    nested_booked_raw.pop("status", None)
    nested_booked_raw["creditor"] = {"name": "ALPHA MARKET"}
    nested_booked_raw["creditor_account"] = {"iban": "ES1200490001500000123456"}
    nested_booked_txn = _eb_txn(nested_booked_raw, status="posted")
    nested_booked_row = _bankinter_row(
        test_user.id, test_workspace.id, account_booked_nostatus, nested_booked_txn
    )
    nested_booked_row.status = "posted"
    nested_booked_row.notes = "first posted payment"
    session.add(nested_booked_row)
    await session.commit()
    nested_booked_id = nested_booked_row.id

    next_day_london_raw = dict(loc_booked_raw)
    next_day_london_raw["entry_reference"] = "AUTH-7746"
    next_day_london_raw.pop("status", None)
    assert (
        _eb_exact_ref_contradicts(
            nested_booked_raw,
            next_day_london_raw,
            held_status="posted",
            incoming_status="posted",
        )
        is True
    )
    await _sync_eb(
        session,
        conn_booked_nostatus,
        test_workspace.id,
        test_user.id,
        [_eb_txn(next_day_london_raw, status="posted")],
    )
    booked_nostatus_rows = await _account_rows(session, account_booked_nostatus_id)
    assert len(booked_nostatus_rows) == 2
    assert {r.id for r in booked_nostatus_rows} >= {nested_booked_id}
    assert next(r for r in booked_nostatus_rows if r.id == nested_booked_id).notes == "first posted payment"

    # (b) A pending entry without raw `status` saying `CARD AUTHORIZATION` MUST
    #     still settle into `ALPHA MARKET LONDON` using its normalized `pending` status.
    conn_pend_nostatus, account_pend_nostatus = await _eb_account(
        session, test_user.id, test_workspace.id
    )
    account_pend_nostatus_id = account_pend_nostatus.id
    nested_pending_raw = dict(loc_pending_raw)
    nested_pending_raw["entry_reference"] = "AUTH-7747"
    nested_pending_raw.pop("status", None)
    nested_pending_txn = _eb_txn(nested_pending_raw, status="pending")
    nested_pending_row = _bankinter_row(
        test_user.id, test_workspace.id, account_pend_nostatus, nested_pending_txn
    )
    nested_pending_row.status = "pending"
    nested_pending_row.notes = "nested pending note"
    session.add(nested_pending_row)
    await session.commit()
    nested_pending_id = nested_pending_row.id

    settle_nostatus_raw = dict(next_day_london_raw)
    settle_nostatus_raw["entry_reference"] = "AUTH-7747"
    assert (
        _eb_exact_ref_contradicts(
            nested_pending_raw,
            settle_nostatus_raw,
            held_status="pending",
            incoming_status="posted",
        )
        is False
    )
    await _sync_eb(
        session,
        conn_pend_nostatus,
        test_workspace.id,
        test_user.id,
        [_eb_txn(settle_nostatus_raw, status="posted")],
    )
    pend_nostatus_rows = await _account_rows(session, account_pend_nostatus_id)
    assert len(pend_nostatus_rows) == 1
    assert pend_nostatus_rows[0].id == nested_pending_id
    assert pend_nostatus_rows[0].status == "posted"
    assert pend_nostatus_rows[0].notes == "nested pending note"

    # (c) Booked-to-booked update where the held row has creditor `ALPHA MARKET`,
    #     no remittance, and transaction-type-only `additional_information`
    #     (`VISA DEBIT PURCHASE`), then returns the next day as `ALPHA MARKET LONDON`
    #     under the same reference: must merge into one posted row and keep the note.
    conn_type_label, account_type_label = await _eb_account(
        session, test_user.id, test_workspace.id
    )
    account_type_label_id = account_type_label.id
    type_held_raw = _santander_payload(
        "AUTH-7748",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="placeholder",
        amount="28.40",
    )
    type_held_raw.pop("remittance_information", None)
    type_held_raw["creditor"] = {"name": "ALPHA MARKET"}
    type_held_raw["additional_information"] = "VISA DEBIT PURCHASE"
    type_held_txn = _eb_txn(type_held_raw, status="posted")
    type_held_row = _bankinter_row(
        test_user.id, test_workspace.id, account_type_label, type_held_txn
    )
    type_held_row.notes = "alpha visa debit"
    session.add(type_held_row)
    await session.commit()
    type_held_id = type_held_row.id

    type_updated_raw = _santander_payload(
        "AUTH-7748",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="ALPHA MARKET LONDON",
        amount="28.40",
    )
    type_updated_raw["creditor"] = {"name": "ALPHA MARKET"}
    assert (
        _eb_exact_ref_contradicts(
            type_held_raw,
            type_updated_raw,
            held_status="posted",
            incoming_status="posted",
        )
        is False
    )
    await _sync_eb(
        session,
        conn_type_label,
        test_workspace.id,
        test_user.id,
        [_eb_txn(type_updated_raw, status="posted")],
    )
    type_rows = await _account_rows(session, account_type_label_id)
    assert len(type_rows) == 1
    assert type_rows[0].id == type_held_id
    assert type_rows[0].status == "posted"
    assert type_rows[0].notes == "alpha visa debit"

    # (d) Rail-only `additional_information` (`VISA DEBIT PURCHASE`) with NO
    #     structured counterparty must still settle into `ALPHA MARKET LONDON`
    #     under the same reference instead of rereading raw `additional_information`.
    conn_rail_noparty, account_rail_noparty = await _eb_account(
        session, test_user.id, test_workspace.id
    )
    account_rail_noparty_id = account_rail_noparty.id
    rail_held_raw = _santander_payload(
        "AUTH-7749",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="placeholder",
        amount="28.40",
    )
    rail_held_raw.pop("remittance_information", None)
    rail_held_raw["additional_information"] = "VISA DEBIT PURCHASE"
    rail_held_txn = _eb_txn(rail_held_raw, status="posted")
    rail_held_row = _bankinter_row(
        test_user.id, test_workspace.id, account_rail_noparty, rail_held_txn
    )
    rail_held_row.notes = "rail only no party"
    session.add(rail_held_row)
    await session.commit()
    rail_held_id = rail_held_row.id

    rail_updated_raw = _santander_payload(
        "AUTH-7749",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="ALPHA MARKET LONDON",
        amount="28.40",
    )
    assert (
        _eb_exact_ref_contradicts(
            rail_held_raw,
            rail_updated_raw,
            held_status="posted",
            incoming_status="posted",
        )
        is False
    )
    await _sync_eb(
        session,
        conn_rail_noparty,
        test_workspace.id,
        test_user.id,
        [_eb_txn(rail_updated_raw, status="posted")],
    )
    rail_rows = await _account_rows(session, account_rail_noparty_id)
    assert len(rail_rows) == 1
    assert rail_rows[0].id == rail_held_id
    assert rail_rows[0].status == "posted"
    assert rail_rows[0].notes == "rail only no party"


@pytest.mark.asyncio
async def test_eb_exact_ref_shared_processor_keeps_distinct_merchants_apart(
    session: AsyncSession, test_user, test_workspace,
):
    """When two payloads share an `entry_reference` and an agreeing payment
    processor counterparty (e.g. `PAYPAL EUROPE`, a 1-word processor like
    `PAYPAL`, or a shared processor IBAN) while naming different merchants in
    remittance (`SPOTIFY AB` vs `NETFLIX INTL`), they must stay separate rows
    rather than merging one purchase into the other."""
    from app.services.connection_service import _eb_exact_ref_contradicts

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    pending_raw = _santander_payload(
        "AUTH-9911",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="SPOTIFY AB",
        amount="11.99",
    )
    pending_raw.pop("booking_date", None)
    pending_raw["status"] = "PDNG"
    pending_raw["creditor"] = {"name": "PAYPAL EUROPE"}
    pending_raw["creditor_account"] = {"iban": "LU12000000000000000001"}
    pending_txn = _eb_txn(pending_raw, status="pending")

    held_spotify = _bankinter_row(test_user.id, test_workspace.id, account, pending_txn)
    held_spotify.status = "pending"
    held_spotify.notes = "music subscription"
    session.add(held_spotify)
    await session.commit()
    spotify_id = held_spotify.id

    booked_raw = _santander_payload(
        "AUTH-9911",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="NETFLIX INTL",
        amount="11.99",
    )
    booked_raw["creditor"] = {"name": "PAYPAL EUROPE"}
    booked_raw["creditor_account"] = {"iban": "LU12000000000000000001"}
    booked_txn = _eb_txn(booked_raw, status="posted")

    assert _eb_exact_ref_contradicts(pending_raw, booked_raw) is True

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked_txn])

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    by_id = {row.id: row for row in rows}
    assert spotify_id in by_id
    assert by_id[spotify_id].notes == "music subscription"
    assert by_id[spotify_id].description == "SPOTIFY AB"
    other = next(row for row in rows if row.id != spotify_id)
    assert other.description == "NETFLIX INTL"
    assert other.notes != "music subscription"

    # Shared processor IBAN alone (no creditor name) also keeps distinct merchants apart.
    iban_only_a = dict(pending_raw)
    iban_only_a.pop("creditor", None)
    iban_only_b = dict(booked_raw)
    iban_only_b.pop("creditor", None)
    assert _eb_exact_ref_contradicts(iban_only_a, iban_only_b) is True

    # Single-word shared processor (`PAYPAL` with `PAYPAL *SPOTIFY` vs `PAYPAL *NETFLIX`)
    # also contradicts, while richer text for the same merchant still agrees.
    pp_a = dict(pending_raw)
    pp_a["creditor"] = {"name": "PAYPAL"}
    pp_a["remittance_information"] = ["PAYPAL *SPOTIFY"]
    pp_b = dict(booked_raw)
    pp_b["creditor"] = {"name": "PAYPAL"}
    pp_b["remittance_information"] = ["PAYPAL *NETFLIX"]
    assert _eb_exact_ref_contradicts(pp_a, pp_b) is True

    pp_same = dict(pp_b)
    pp_same["remittance_information"] = ["PAYPAL *SPOTIFY AB LONDON"]
    assert _eb_exact_ref_contradicts(pp_a, pp_same) is False

    # Asymmetric shared-processor cases: when only one side names `PAYPAL`, its
    # sub-merchant (`SPOTIFY` or `NETFLIX`) must still appear in the other side.
    pp_asym_spotify = dict(pending_raw)
    pp_asym_spotify["entry_reference"] = "AUTH-9912"
    pp_asym_spotify["creditor"] = {"name": "PAYPAL"}
    pp_asym_spotify["remittance_information"] = ["PAYPAL *SPOTIFY"]
    pp_asym_netflix = dict(booked_raw)
    pp_asym_netflix["entry_reference"] = "AUTH-9912"
    pp_asym_netflix["creditor"] = {"name": "PAYPAL"}
    pp_asym_netflix["remittance_information"] = ["NETFLIX INTL"]
    assert _eb_exact_ref_contradicts(pp_asym_spotify, pp_asym_netflix) is True

    pp_asym_rev_a = dict(pending_raw)
    pp_asym_rev_a["entry_reference"] = "AUTH-9913"
    pp_asym_rev_a["creditor"] = {"name": "PAYPAL"}
    pp_asym_rev_a["remittance_information"] = ["SPOTIFY AB"]
    pp_asym_rev_b = dict(booked_raw)
    pp_asym_rev_b["entry_reference"] = "AUTH-9913"
    pp_asym_rev_b["creditor"] = {"name": "PAYPAL"}
    pp_asym_rev_b["remittance_information"] = ["PAYPAL *NETFLIX"]
    assert _eb_exact_ref_contradicts(pp_asym_rev_a, pp_asym_rev_b) is True

    # End-to-end sync check for asymmetric PAYPAL *SPOTIFY -> NETFLIX INTL:
    # must keep two separate rows and preserve Spotify's note on Spotify.
    conn2, account2 = await _eb_account(session, test_user.id, test_workspace.id)
    account2_id = account2.id
    asym_hold_txn = _eb_txn(pp_asym_spotify, status="pending")
    asym_hold_row = _bankinter_row(test_user.id, test_workspace.id, account2, asym_hold_txn)
    asym_hold_row.status = "pending"
    asym_hold_row.notes = "spotify note"
    session.add(asym_hold_row)
    await session.commit()
    asym_hold_id = asym_hold_row.id

    await _sync_eb(
        session, conn2, test_workspace.id, test_user.id, [_eb_txn(pp_asym_netflix, status="posted")]
    )
    rows2 = await _account_rows(session, account2_id)
    assert len(rows2) == 2
    by_id2 = {row.id: row for row in rows2}
    assert by_id2[asym_hold_id].notes == "spotify note"
    assert by_id2[asym_hold_id].description == "PAYPAL *SPOTIFY"
    other2 = next(row for row in rows2 if row.id != asym_hold_id)
    assert other2.description == "NETFLIX INTL"
    assert other2.notes != "spotify note"

    # Two posted debits on consecutive booking dates sharing entry_reference and
    # creditor IBAN, with no creditor name and no remittance, naming distinct
    # merchants in `additional_information` (`SPOTIFY AB` vs `NETFLIX INTL`),
    # must stay two rows rather than merging via Path 4.
    conn3, account3 = await _eb_account(session, test_user.id, test_workspace.id)
    account3_id = account3.id
    addinfo_a = _santander_payload(
        "AUTH-9914",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="placeholder",
        amount="11.99",
    )
    addinfo_a.pop("remittance_information", None)
    addinfo_a["creditor_account"] = {"iban": "LU12000000000000000001"}
    addinfo_a["additional_information"] = "SPOTIFY AB"
    addinfo_b = _santander_payload(
        "AUTH-9914",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="placeholder",
        amount="11.99",
    )
    addinfo_b.pop("remittance_information", None)
    addinfo_b["creditor_account"] = {"iban": "LU12000000000000000001"}
    addinfo_b["additional_information"] = "NETFLIX INTL"
    assert _eb_exact_ref_contradicts(addinfo_a, addinfo_b) is True

    tx_add_a = _eb_txn(addinfo_a, status="posted")
    row_add_a = _bankinter_row(test_user.id, test_workspace.id, account3, tx_add_a)
    row_add_a.notes = "spotify addinfo note"
    session.add(row_add_a)
    await session.commit()
    add_a_id = row_add_a.id

    await _sync_eb(
        session, conn3, test_workspace.id, test_user.id, [_eb_txn(addinfo_b, status="posted")]
    )
    rows3 = await _account_rows(session, account3_id)
    assert len(rows3) == 2
    by_id3 = {row.id: row for row in rows3}
    assert by_id3[add_a_id].notes == "spotify addinfo note"
    other3 = next(row for row in rows3 if row.id != add_a_id)
    assert other3.notes != "spotify addinfo note"

    # Same shared processor creditor name (`PAYPAL`) on both sides, no remittance,
    # and distinct merchants in `additional_information` (`SPOTIFY AB` vs
    # `NETFLIX INTL`) under the same entry_reference must stay two rows in sync.
    conn4, account4 = await _eb_account(session, test_user.id, test_workspace.id)
    account4_id = account4.id
    pp_addinfo_a = dict(addinfo_a)
    pp_addinfo_a["entry_reference"] = "AUTH-9915"
    pp_addinfo_a["creditor"] = {"name": "PAYPAL"}
    pp_addinfo_b = dict(addinfo_b)
    pp_addinfo_b["entry_reference"] = "AUTH-9915"
    pp_addinfo_b["creditor"] = {"name": "PAYPAL"}
    assert _eb_exact_ref_contradicts(pp_addinfo_a, pp_addinfo_b) is True

    # Mixed `additional_information` vs `remittance_information` under `PAYPAL` also contradicts.
    pp_mixed_b = dict(pp_addinfo_b)
    pp_mixed_b.pop("additional_information", None)
    pp_mixed_b["remittance_information"] = ["NETFLIX INTL"]
    assert _eb_exact_ref_contradicts(pp_addinfo_a, pp_mixed_b) is True

    tx_pp_add_a = _eb_txn(pp_addinfo_a, status="posted")
    row_pp_add_a = _bankinter_row(test_user.id, test_workspace.id, account4, tx_pp_add_a)
    row_pp_add_a.notes = "paypal spotify note"
    session.add(row_pp_add_a)
    await session.commit()
    pp_add_a_id = row_pp_add_a.id

    await _sync_eb(
        session, conn4, test_workspace.id, test_user.id, [_eb_txn(pp_addinfo_b, status="posted")]
    )
    rows4 = await _account_rows(session, account4_id)
    assert len(rows4) == 2
    by_id4 = {row.id: row for row in rows4}
    assert by_id4[pp_add_a_id].notes == "paypal spotify note"
    other4 = next(row for row in rows4 if row.id != pp_add_a_id)
    assert other4.notes != "paypal spotify note"

    # Two-field pending hold: `remittance_information=["CARD AUTHORIZATION"]`
    # plus `additional_information="SPOTIFY AB"` under `PAYPAL` must NOT be
    # exempted as a generic-only hold into merging with next-day `PAYPAL *NETFLIX`.
    conn5, account5 = await _eb_account(session, test_user.id, test_workspace.id)
    account5_id = account5.id
    two_field_hold_raw = dict(pending_raw)
    two_field_hold_raw["entry_reference"] = "AUTH-9916"
    two_field_hold_raw["creditor"] = {"name": "PAYPAL"}
    two_field_hold_raw["remittance_information"] = ["CARD AUTHORIZATION"]
    two_field_hold_raw["additional_information"] = "SPOTIFY AB"
    two_field_netflix_raw = dict(booked_raw)
    two_field_netflix_raw["entry_reference"] = "AUTH-9916"
    two_field_netflix_raw["creditor"] = {"name": "PAYPAL"}
    two_field_netflix_raw["remittance_information"] = ["PAYPAL *NETFLIX"]
    assert (
        _eb_exact_ref_contradicts(
            two_field_hold_raw,
            two_field_netflix_raw,
            held_status="pending",
            incoming_status="posted",
        )
        is True
    )
    two_field_hold_txn = _eb_txn(two_field_hold_raw, status="pending")
    two_field_hold_row = _bankinter_row(
        test_user.id, test_workspace.id, account5, two_field_hold_txn
    )
    two_field_hold_row.status = "pending"
    two_field_hold_row.notes = "spotify two-field hold"
    session.add(two_field_hold_row)
    await session.commit()
    two_field_hold_id = two_field_hold_row.id

    await _sync_eb(
        session,
        conn5,
        test_workspace.id,
        test_user.id,
        [_eb_txn(two_field_netflix_raw, status="posted")],
    )
    rows5 = await _account_rows(session, account5_id)
    assert len(rows5) == 2
    by_id5 = {row.id: row for row in rows5}
    assert by_id5[two_field_hold_id].status == "pending"
    assert by_id5[two_field_hold_id].notes == "spotify two-field hold"
    other5 = next(row for row in rows5 if row.id != two_field_hold_id)
    assert other5.status == "posted"
    assert other5.description == "PAYPAL *NETFLIX"
    assert other5.notes != "spotify two-field hold"

    # Non-Latin merchant text must not disappear into a rail-only label or empty
    # token set: `VISA DEBIT PURCHASE 東京商店` under `PAYPAL EUROPE` must
    # contradict `NETFLIX INTL`, and pure non-Latin `東京商店` vs `大阪商店` must
    # also contradict.
    nonlatin_rail_raw = _santander_payload(
        "AUTH-9917",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="placeholder",
        amount="11.99",
    )
    nonlatin_rail_raw.pop("remittance_information", None)
    nonlatin_rail_raw["creditor"] = {"name": "PAYPAL EUROPE"}
    nonlatin_rail_raw["additional_information"] = "VISA DEBIT PURCHASE 東京商店"
    nonlatin_netflix_raw = dict(booked_raw)
    nonlatin_netflix_raw["entry_reference"] = "AUTH-9917"
    nonlatin_netflix_raw["creditor"] = {"name": "PAYPAL EUROPE"}
    nonlatin_netflix_raw["remittance_information"] = ["NETFLIX INTL"]
    assert (
        _eb_exact_ref_contradicts(
            nonlatin_rail_raw,
            nonlatin_netflix_raw,
            held_status="posted",
            incoming_status="posted",
        )
        is True
    )
    pure_jp_a = _santander_payload(
        "AUTH-9918",
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="東京商店",
        amount="11.99",
    )
    pure_jp_b = _santander_payload(
        "AUTH-9918",
        booking_date="2026-09-22",
        value_date="2026-09-22",
        remittance="大阪商店",
        amount="11.99",
    )
    assert _eb_exact_ref_contradicts(pure_jp_a, pure_jp_b) is True

    # Reference revisions (`...-1` / `...-2`, same value_date, same generic
    # description `CARD PAYMENT`) with conflicting merchants in
    # `additional_information` (`PAYPAL *SPOTIFY` vs `PAYPAL *NETFLIX`) must
    # stay separate on BOTH the live Path 4 value-date branch and complete-fetch
    # reconciliation.
    rev_spotify_raw = _santander_payload(
        "202609211200000888880001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    rev_spotify_raw["additional_information"] = "PAYPAL *SPOTIFY"
    rev_netflix_raw = _santander_payload(
        "202609211200000888880002",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    rev_netflix_raw["additional_information"] = "PAYPAL *NETFLIX"
    rev_spotify_txn = _eb_txn(rev_spotify_raw, status="posted")
    rev_netflix_txn = _eb_txn(rev_netflix_raw, status="posted")

    # (1) Live Path 4 value-date revision branch
    conn6, account6 = await _eb_account(session, test_user.id, test_workspace.id)
    account6_id = account6.id
    row_rev_sp = _bankinter_row(test_user.id, test_workspace.id, account6, rev_spotify_txn)
    row_rev_sp.notes = "rev spotify live"
    session.add(row_rev_sp)
    await session.commit()
    rev_sp_id = row_rev_sp.id

    await _sync_eb(
        session, conn6, test_workspace.id, test_user.id, [rev_netflix_txn]
    )
    rows6 = await _account_rows(session, account6_id)
    assert len(rows6) == 2
    by_id6 = {r.id: r for r in rows6}
    assert by_id6[rev_sp_id].notes == "rev spotify live"
    other6 = next(r for r in rows6 if r.id != rev_sp_id)
    assert other6.notes != "rev spotify live"

    # (2) Complete-fetch deferred reconciliation (`_reconcile_eb_value_date_revisions`)
    # Leave `row_rec_nf.notes` unset so removing the merchant veto causes the
    # deferred reconciliation to delete the Netflix row and fail this assertion.
    conn7, account7 = await _eb_account(session, test_user.id, test_workspace.id)
    account7_id = account7.id
    row_rec_sp = _bankinter_row(test_user.id, test_workspace.id, account7, rev_spotify_txn)
    row_rec_sp.notes = "rev spotify deferred"
    row_rec_nf = _bankinter_row(test_user.id, test_workspace.id, account7, rev_netflix_txn)
    session.add_all([row_rec_sp, row_rec_nf])
    await session.commit()
    rec_sp_id = row_rec_sp.id
    rec_nf_id = row_rec_nf.id

    await _sync_eb(
        session, conn7, test_workspace.id, test_user.id, [rev_netflix_txn]
    )
    rows7 = await _account_rows(session, account7_id)
    assert len(rows7) == 2
    by_id7 = {r.id: r for r in rows7}
    assert by_id7[rec_sp_id].notes == "rev spotify deferred"
    assert by_id7[rec_nf_id].notes is None


@pytest.mark.asyncio
async def test_eb_shared_processor_additional_info_rival_lookahead_and_cjk_branch(
    session: AsyncSession, test_user, test_workspace,
):
    """Regression suite for:
    1. Shared processor (`PAYPAL` as both creditor & remittance) with distinct
       merchants in `additional_information` (`SPOTIFY AB` vs `NETFLIX INTL`)
       must contradict across live Path 4 and deferred reconciliation while
       rail-only labels (`VISA DEBIT PURCHASE`) and matching merchants remain
       eligible.
    2. Earlier-rival and simulated value-date reservation checks must apply the
       `_eb_exact_ref_contradicts` merchant veto so a conflicting merchant
       (Netflix) cannot block a Spotify revision or hijack a lookahead slot.
    3. Unspaced CJK branch-name enrichment (`東京商店` -> `東京商店渋谷店`)
       under the same reference stays an update while `東京商店` vs `大阪商店`
       stays separate.
    """
    from app.services.connection_service import _eb_exact_ref_contradicts

    # 1. Shared processor (`PAYPAL` creditor + `PAYPAL` remittance) + distinct `additional_information`.
    pp_sp_raw = _santander_payload(
        "202609211200000555550001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="PAYPAL",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    pp_sp_raw["additional_information"] = "SPOTIFY AB"
    pp_nf_raw = _santander_payload(
        "202609211200000555550002",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="PAYPAL",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    pp_nf_raw["additional_information"] = "NETFLIX INTL"
    pp_sp_same_raw = dict(pp_nf_raw, additional_information="SPOTIFY AB")
    pp_rail_raw = dict(pp_nf_raw, additional_information="VISA DEBIT PURCHASE")

    assert _eb_exact_ref_contradicts(pp_sp_raw, pp_nf_raw, held_status="posted", incoming_status="posted") is True
    assert _eb_exact_ref_contradicts(pp_sp_raw, pp_sp_same_raw, held_status="posted", incoming_status="posted") is False
    assert _eb_exact_ref_contradicts(pp_sp_raw, pp_rail_raw, held_status="posted", incoming_status="posted") is False

    # End-to-end live Path 4 + deferred reconciliation with shared PAYPAL creditor & remittance.
    pp_sp_txn = _eb_txn(pp_sp_raw, status="posted")
    pp_nf_txn = _eb_txn(pp_nf_raw, status="posted")
    conn1, account1 = await _eb_account(session, test_user.id, test_workspace.id)
    account1_id = account1.id
    row_pp_sp = _bankinter_row(test_user.id, test_workspace.id, account1, pp_sp_txn)
    row_pp_sp.notes = "paypal spotify live"
    session.add(row_pp_sp)
    await session.commit()
    pp_sp_id = row_pp_sp.id

    await _sync_eb(session, conn1, test_workspace.id, test_user.id, [pp_nf_txn])
    rows1 = await _account_rows(session, account1_id)
    assert len(rows1) == 2
    assert {r.id: r.notes for r in rows1}[pp_sp_id] == "paypal spotify live"

    # Deferred reconciliation (leave Netflix row pristine so missing veto deletes it).
    conn1b, account1b = await _eb_account(session, test_user.id, test_workspace.id)
    account1b_id = account1b.id
    row_pp_sp_def = _bankinter_row(test_user.id, test_workspace.id, account1b, pp_sp_txn)
    row_pp_sp_def.notes = "paypal spotify def"
    row_pp_nf_def = _bankinter_row(test_user.id, test_workspace.id, account1b, pp_nf_txn)
    session.add_all([row_pp_sp_def, row_pp_nf_def])
    await session.commit()
    pp_sp_def_id = row_pp_sp_def.id
    pp_nf_def_id = row_pp_nf_def.id

    await _sync_eb(session, conn1b, test_workspace.id, test_user.id, [pp_nf_txn])
    rows1b = await _account_rows(session, account1b_id)
    assert len(rows1b) == 2
    assert {r.id for r in rows1b} == {pp_sp_def_id, pp_nf_def_id}

    # 2a. Earlier-rival check must ignore a conflicting-merchant value-date rival.
    # Held rows:
    # - Sept 21 reissue target (ref ...100001, generic CARD PAYMENT)
    # - Sept 22 Spotify row (ref ...200001, CARD PAYMENT + PAYPAL *SPOTIFY)
    # Incoming batch:
    # - Sept 21 reissue (ref ...100002, shares same-date with Sept 21 held row)
    # - Sept 23 Netflix debit (ref ...200009, shares value_date & prefix with Sept 22 Spotify row,
    #   but carries PAYPAL *NETFLIX so live Path 4 vetoes it)
    # - Sept 21 Spotify revision (ref ...200008, shares value_date & prefix with Sept 22 Spotify row
    #   and same date with Sept 21 held row, carries PAYPAL *SPOTIFY)
    # Without the rival merchant veto, Netflix looks like an earlier rival for the Sept 22 Spotify
    # row, so the Sept 21 Spotify revision appears to have no uncontested alternative and blocks
    # the Sept 21 reissue from matching its held Sept 21 row (causing a duplicate).
    conn2, account2 = await _eb_account(session, test_user.id, test_workspace.id)
    account2_id = account2.id
    held_reissue_raw = _santander_payload(
        "202609211200000290000001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    held_sp_raw = _santander_payload(
        "202609211200000200000001",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    held_sp_raw["additional_information"] = "PAYPAL *SPOTIFY"
    row_held_reissue = _bankinter_row(
        test_user.id, test_workspace.id, account2, _eb_txn(held_reissue_raw)
    )
    row_held_reissue.notes = "sep21 reissue"
    row_held_sp = _bankinter_row(
        test_user.id, test_workspace.id, account2, _eb_txn(held_sp_raw)
    )
    row_held_sp.notes = "sep22 spotify"
    session.add_all([row_held_reissue, row_held_sp])
    await session.commit()
    held_reissue_id = row_held_reissue.id
    held_sp_id = row_held_sp.id

    inc_reissue_raw = _santander_payload(
        "202609211200000900000001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    inc_nf_raw = _santander_payload(
        "202609211200000200000009",
        booking_date="2026-09-23",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    inc_nf_raw["additional_information"] = "PAYPAL *NETFLIX"
    inc_sp_rev_raw = _santander_payload(
        "202609211200000200000008",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    inc_sp_rev_raw["additional_information"] = "PAYPAL *SPOTIFY"
    inc_reissue_txn = _eb_txn(inc_reissue_raw)
    inc_nf_txn = _eb_txn(inc_nf_raw)
    inc_sp_rev_txn = _eb_txn(inc_sp_rev_raw)

    await _sync_eb(
        session,
        conn2,
        test_workspace.id,
        test_user.id,
        [inc_reissue_txn, inc_nf_txn, inc_sp_rev_txn],
    )
    rows2 = await _account_rows(session, account2_id)
    assert len(rows2) == 3
    by_id2 = {r.id: r for r in rows2}
    assert by_id2[held_reissue_id].external_id == inc_reissue_txn.external_id
    assert by_id2[held_reissue_id].notes == "sep21 reissue"
    assert by_id2[held_sp_id].external_id == inc_sp_rev_txn.external_id
    assert by_id2[held_sp_id].notes == "sep22 spotify"

    # 2b. Simulated lookahead (`_sim_better_claimants`) must ignore a conflicting-merchant
    # longer-prefix entry so it cannot reserve the held Spotify row and divert Spotify onto
    # a pending hold during lookahead.
    conn3, account3 = await _eb_account(session, test_user.id, test_workspace.id)
    account3_id = account3.id
    held_coffee_posted_raw = _santander_payload(
        "202609211200000300000001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="COFFEE SHOP",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    held_coffee_pending_raw = _santander_payload(
        None,
        booking_date="2026-09-21",
        value_date="2026-09-21",
        remittance="COFFEE SHOP LISBOA PORTUGAL CENTRO LOJA",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    held_coffee_pending_raw["status"] = "PDNG"
    held_sp3_raw = _santander_payload(
        "202609211200000400001111",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    held_sp3_raw["additional_information"] = "SPOTIFY AB"
    row_c_posted = _bankinter_row(
        test_user.id, test_workspace.id, account3, _eb_txn(held_coffee_posted_raw)
    )
    row_c_posted.notes = "coffee posted"
    row_c_pending = _bankinter_row(
        test_user.id, test_workspace.id, account3, _eb_txn(held_coffee_pending_raw, status="pending")
    )
    row_c_pending.status = "pending"
    row_c_pending.notes = "coffee pending"
    row_sp3 = _bankinter_row(
        test_user.id, test_workspace.id, account3, _eb_txn(held_sp3_raw)
    )
    row_sp3.notes = "spotify held"
    session.add_all([row_c_posted, row_c_pending, row_sp3])
    await session.commit()
    c_posted_id = row_c_posted.id
    c_pending_id = row_c_pending.id
    sp3_id = row_sp3.id

    coffee_reissue_raw = _santander_payload(
        "202609211200000300000099",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="COFFEE SHOP",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    sp3_rev_raw = _santander_payload(
        "202609211200000400002222",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    sp3_rev_raw["additional_information"] = "SPOTIFY AB"
    coffee_settle_raw = _santander_payload(
        "202609211200000300000002",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="COFFEE SHOP LISBOA PORTUGAL CENTRO LOJA",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    nf3_raw = _santander_payload(
        "202609211200000400001119",
        booking_date="2026-09-23",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        creditor={"name": "PAYPAL"},
        amount="11.99",
    )
    nf3_raw["additional_information"] = "NETFLIX INTL"

    coffee_reissue_txn = _eb_txn(coffee_reissue_raw)
    sp3_rev_txn = _eb_txn(sp3_rev_raw)
    coffee_settle_txn = _eb_txn(coffee_settle_raw)
    nf3_txn = _eb_txn(nf3_raw)

    # Directly verify `_sim_rekey_path4` returns the held Spotify row while the
    # stronger-prefix conflicting Netflix entry is still in `later_batch`
    # (fails immediately if the lookahead veto in `_sim_better_claimants` is removed).
    from app.services.connection_service import _sim_rekey_path4, _sim_row_from_tx

    sim_sp = _sim_row_from_tx(row_sp3)
    sim_pick = _sim_rekey_path4(
        [sim_sp],
        sp3_rev_txn,
        [sp3_rev_txn, nf3_txn],
        incoming_external_ids={sp3_rev_txn.external_id, nf3_txn.external_id},
        live_external_ids={sp3_rev_txn.external_id, nf3_txn.external_id},
    )
    assert sim_pick is sim_sp

    await _sync_eb(
        session,
        conn3,
        test_workspace.id,
        test_user.id,
        [coffee_reissue_txn, sp3_rev_txn, coffee_settle_txn, nf3_txn],
    )
    rows3 = await _account_rows(session, account3_id)
    assert len(rows3) == 4
    by_id3 = {r.id: r for r in rows3}
    assert by_id3[c_posted_id].external_id == coffee_reissue_txn.external_id
    assert by_id3[c_posted_id].notes == "coffee posted"
    assert by_id3[c_pending_id].external_id == coffee_settle_txn.external_id
    assert by_id3[c_pending_id].notes == "coffee pending"
    assert by_id3[sp3_id].external_id == sp3_rev_txn.external_id
    assert by_id3[sp3_id].notes == "spotify held"

    # 3. CJK branch-name enrichment without spaces stays an update under same ref,
    # while distinct CJK merchants (`東京商店` vs `大阪商店`) still contradict.
    cjk_base = _santander_payload(
        "202609211200000600000001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="東京商店",
        amount="15.00",
    )
    cjk_base["transaction_date"] = "2026-09-21"
    cjk_branch = _santander_payload(
        "202609211200000600000001",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="東京商店渋谷店",
        amount="15.00",
    )
    cjk_branch["transaction_date"] = "2026-09-21"
    cjk_other = _santander_payload(
        "202609211200000600000001",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="大阪商店",
        amount="15.00",
    )
    cjk_other["transaction_date"] = "2026-09-21"

    assert _eb_exact_ref_contradicts(cjk_base, cjk_branch, held_status="posted", incoming_status="posted") is False
    assert _eb_exact_ref_contradicts(cjk_branch, cjk_base, held_status="posted", incoming_status="posted") is False
    assert _eb_exact_ref_contradicts(cjk_base, cjk_other, held_status="posted", incoming_status="posted") is True

    conn4, account4 = await _eb_account(session, test_user.id, test_workspace.id)
    account4_id = account4.id
    row_cjk = _bankinter_row(test_user.id, test_workspace.id, account4, _eb_txn(cjk_base))
    row_cjk.notes = "tokyo store"
    session.add(row_cjk)
    await session.commit()
    cjk_id = row_cjk.id

    cjk_branch_txn = _eb_txn(cjk_branch)
    await _sync_eb(session, conn4, test_workspace.id, test_user.id, [cjk_branch_txn])
    rows4 = await _account_rows(session, account4_id)
    assert len(rows4) == 1
    assert rows4[0].id == cjk_id
    assert rows4[0].notes == "tokyo store"

    # 3a2. Hangul branch-name enrichment (`서울상점` -> `서울상점강남점`) must
    # stay eligible even though `_eb_merchant_words` NFKD-decomposes Hangul.
    kr_base = _santander_payload(
        "202609211200000600000051",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="서울상점",
        amount="15.00",
    )
    kr_base["transaction_date"] = "2026-09-21"
    kr_branch = _santander_payload(
        "202609211200000600000051",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="서울상점강남점",
        amount="15.00",
    )
    kr_branch["transaction_date"] = "2026-09-21"
    assert _eb_exact_ref_contradicts(kr_base, kr_branch, held_status="posted", incoming_status="posted") is False

    conn4kr, account4kr = await _eb_account(session, test_user.id, test_workspace.id)
    account4kr_id = account4kr.id
    row_kr = _bankinter_row(test_user.id, test_workspace.id, account4kr, _eb_txn(kr_base))
    row_kr.notes = "seoul store"
    session.add(row_kr)
    await session.commit()
    kr_id = row_kr.id

    await _sync_eb(session, conn4kr, test_workspace.id, test_user.id, [_eb_txn(kr_branch)])
    rows4kr = await _account_rows(session, account4kr_id)
    assert len(rows4kr) == 1
    assert rows4kr[0].id == kr_id
    assert rows4kr[0].notes == "seoul store"

    # 1b. Punctuated and full legal-name processor variants still compare
    # sub-merchants in `additional_information`.
    for idx, processor_label in enumerate([
        "PAYPAL EUROPE S.A.R.L.",
        "PayPal (Europe) S.à r.l. et Cie, S.C.A.",
        "Klarna Bank AB (publ)",
        "SumUp Payments Limited",
        "Stripe Technology Europe Ltd",
    ]):
        stem = f"202609211200000555{idx:02d}"
        proc_sp = _santander_payload(
            f"{stem}0001",
            booking_date="2026-09-21",
            value_date="2026-09-24",
            remittance=processor_label,
            creditor={"name": processor_label},
            amount="11.99",
        )
        proc_sp["additional_information"] = "SPOTIFY AB"
        proc_nf = _santander_payload(
            f"{stem}0002",
            booking_date="2026-09-22",
            value_date="2026-09-24",
            remittance=processor_label,
            creditor={"name": processor_label},
            amount="11.99",
        )
        proc_nf["additional_information"] = "NETFLIX INTL"
        assert _eb_exact_ref_contradicts(
            proc_sp, proc_nf, held_status="posted", incoming_status="posted"
        ) is True, processor_label

        conn_proc, account_proc = await _eb_account(session, test_user.id, test_workspace.id)
        account_proc_id = account_proc.id
        row_proc_sp = _bankinter_row(
            test_user.id, test_workspace.id, account_proc, _eb_txn(proc_sp)
        )
        row_proc_sp.notes = f"spotify-{idx}"
        session.add(row_proc_sp)
        await session.commit()
        proc_sp_id = row_proc_sp.id

        await _sync_eb(
            session, conn_proc, test_workspace.id, test_user.id, [_eb_txn(proc_nf)]
        )
        rows_proc = await _account_rows(session, account_proc_id)
        assert len(rows_proc) == 2, processor_label
        assert {r.id: r.notes for r in rows_proc}[proc_sp_id] == f"spotify-{idx}"

    # 3b. Prefixed CJK names (`東京商店` vs `新東京商店`) and non-CJK substring
    # merchants (`МИР` vs `МИРАТОРГ`) must NOT be treated as branch enrichment.
    cjk_card_a = _santander_payload(
        "202609211200000700000001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    cjk_card_a["additional_information"] = "東京商店"
    cjk_card_b = _santander_payload(
        "202609211200000700000002",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="CARD PAYMENT",
        amount="11.99",
    )
    cjk_card_b["additional_information"] = "新東京商店"
    assert _eb_exact_ref_contradicts(cjk_card_a, cjk_card_b, held_status="posted", incoming_status="posted") is True

    conn4b, account4b = await _eb_account(session, test_user.id, test_workspace.id)
    account4b_id = account4b.id
    row_cjk_a = _bankinter_row(test_user.id, test_workspace.id, account4b, _eb_txn(cjk_card_a))
    row_cjk_a.notes = "tokyo base"
    session.add(row_cjk_a)
    await session.commit()
    await _sync_eb(session, conn4b, test_workspace.id, test_user.id, [_eb_txn(cjk_card_b)])
    assert len(await _account_rows(session, account4b_id)) == 2

    cyr_a = _santander_payload(
        "202609211200000700000010",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="МИР",
        amount="15.00",
    )
    cyr_b = _santander_payload(
        "202609211200000700000010",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="МИРАТОРГ",
        amount="15.00",
    )
    assert _eb_exact_ref_contradicts(cyr_a, cyr_b, held_status="posted", incoming_status="posted") is True

    # 4. Payment-channel `additional_information` change (`CARD NOT PRESENT` ->
    # `ONLINE CARD PURCHASE`) on an unchanged named merchant (`ALPHA MARKET`) must
    # NOT veto same-reference booking-date revision or insert a duplicate.
    alpha_cnp_raw = _santander_payload(
        "202609211200000800000001",
        booking_date="2026-09-21",
        value_date="2026-09-24",
        remittance="ALPHA MARKET",
        amount="25.00",
    )
    alpha_cnp_raw["additional_information"] = "CARD NOT PRESENT"
    alpha_online_raw = _santander_payload(
        "202609211200000800000001",
        booking_date="2026-09-22",
        value_date="2026-09-24",
        remittance="ALPHA MARKET",
        amount="25.00",
    )
    alpha_online_raw["additional_information"] = "ONLINE CARD PURCHASE"
    assert _eb_exact_ref_contradicts(alpha_cnp_raw, alpha_online_raw, held_status="posted", incoming_status="posted") is False

    conn5, account5 = await _eb_account(session, test_user.id, test_workspace.id)
    account5_id = account5.id
    row_alpha = _bankinter_row(test_user.id, test_workspace.id, account5, _eb_txn(alpha_cnp_raw))
    row_alpha.notes = "alpha market note"
    session.add(row_alpha)
    await session.commit()
    alpha_id = row_alpha.id

    alpha_online_txn = _eb_txn(alpha_online_raw)
    await _sync_eb(session, conn5, test_workspace.id, test_user.id, [alpha_online_txn])
    rows5 = await _account_rows(session, account5_id)
    assert len(rows5) == 1
    assert rows5[0].id == alpha_id
    assert rows5[0].external_id == alpha_online_txn.external_id
    assert rows5[0].notes == "alpha market note"


@pytest.mark.asyncio
async def test_eb_deferred_reconciliation_uses_8_day_lookback_for_settled_hold_revision(
    session: AsyncSession, test_user, test_workspace,
):
    """A Sept 19 hold that settled on Sept 24 keeps its Sept 19 stored date.
    When a truncated fetch inserts its Sept 25 booking revision, the next
    complete fetch must find and reconcile the Sept 19 row using Path 4's
    8-day lookback (3 + _EB_HOLD_SETTLE_DAYS), while still respecting
    fetch_since."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    settled_raw = _santander_payload(
        "202609241200000777770001",
        booking_date="2026-09-24",
        value_date="2026-09-26",
        remittance="COMPRA ALPHA MARKET",
        amount="42.00",
    )
    settled_txn = _eb_txn(settled_raw)
    settled_row = _bankinter_row(test_user.id, test_workspace.id, account, settled_txn)
    # Keep original Sept 19 hold date (5 days before Sept 24 settlement,
    # 7 days before Sept 26 revised booking date — outside a 5-day lookback).
    settled_row.date = date(2026, 9, 19)
    settled_row.effective_date = date(2026, 9, 19)
    settled_row.notes = "sep 19 hold note"
    session.add(settled_row)
    await session.commit()
    settled_id = settled_row.id

    revised_txn = _eb_txn(_santander_payload(
        "202609241200000777770002",
        booking_date="2026-09-26",
        value_date="2026-09-26",
        remittance="COMPRA ALPHA MARKET",
        amount="42.00",
    ))
    assert revised_txn.date == date(2026, 9, 26)

    # Truncated fetch inserts the Sept 26 revised copy beside the Sept 19 row.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [revised_txn], truncated=True
    )
    assert len(await _account_rows(session, account_id)) == 2

    # Complete fetch with fetch_since well before Sept 19 reconciles the two rows.
    conn.last_sync_at = datetime(2026, 9, 27, 12, 0, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [revised_txn], truncated=False
    )
    rows = await _account_rows(session, account_id)
    assert len(rows) == 1
    assert rows[0].id == settled_id
    assert rows[0].external_id == revised_txn.external_id
    assert rows[0].notes == "sep 19 hold note"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_keeps_returned_sibling_apart(
    session: AsyncSession, test_user, test_workspace,
):
    """Two equal follow-on charges on one card authorization share the
    reference. The first is still returned, so the second is its own row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_eb_payload("auth-1", "9.99", remittance="WISE CHARGE 1"))
    second = _eb_txn(_eb_payload(
        "auth-1", "9.99", booking_date="2026-09-01", remittance="WISE CHARGE 2",
    ))
    held = _eb_row(
        test_user.id, test_workspace.id, account,
        first.external_id, first.raw_data, "9.99",
    )
    session.add(held)
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [first, second])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {first.external_id, second.external_id}


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reclaims_row_with_merged_payload(
    session: AsyncSession, test_user, test_workspace,
):
    """Before the fix, a charge sharing the fee's reference merged its payload
    into the fee row, and migration 102 leaves that row on its legacy id.
    The next sync re-claims it for the fee and lands the charge."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    fee = _eb_txn(_eb_payload("ref-1", "0.55"))
    main_charge = _eb_txn(_eb_payload("ref-1", "1006.45"))
    held = _eb_row(
        test_user.id, test_workspace.id, account,
        "ref-1", main_charge.raw_data, "0.55",
    )
    session.add(held)
    await session.commit()
    held_id = held.id

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [fee, main_charge])

    rows = await _account_rows(session, account_id)
    assert [(row.amount, row.external_id) for row in rows] == [
        (Decimal("0.55"), fee.external_id),
        (Decimal("1006.45"), main_charge.external_id),
    ]
    assert rows[0].id == held_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_pending_settled_at_other_amount_is_new_row(
    session: AsyncSession, test_user, test_workspace,
):
    """Known gap: a pending row that books at a different amount (a tip, a
    fuel pre-authorization) is not re-keyed. A shared reference with a
    different amount is also what two distinct charges look like (#753), so
    the booked row lands next to the pending one."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    pending = _eb_txn(_eb_payload("auth-2", "50.00"), status="pending")
    held = _eb_row(
        test_user.id, test_workspace.id, account,
        pending.external_id, pending.raw_data, "50.00", status="pending",
    )
    session.add(held)
    await session.commit()

    booked = _eb_txn(_eb_payload("auth-2", "48.90", booking_date="2026-09-02"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    rows = await _account_rows(session, account_id)
    assert [(row.amount, row.status) for row in rows] == [
        (Decimal("48.90"), "posted"),
        (Decimal("50.00"), "pending"),
    ]


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_pending_booked_past_date_window_is_new_row(
    session: AsyncSession, test_user, test_workspace,
):
    """Known gap: a pending row that books more than 5 days later is not
    re-keyed either. Path 4 stops at 3 days, and the hold claim at 5. The
    same reference and amount days apart is also what two equal follow-on
    charges look like (#753)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    pending = _eb_txn(_eb_payload("auth-3", "50.00"), status="pending")
    held = _eb_row(
        test_user.id, test_workspace.id, account,
        pending.external_id, pending.raw_data, "50.00", status="pending",
    )
    session.add(held)
    await session.commit()

    booked = _eb_txn(_eb_payload("auth-3", "50.00", booking_date="2026-09-06"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 8, 31), "pending"),
        (date(2026, 9, 6), "posted"),
    ]


def _eb_settling_payload(entry_ref: str, amount: str, *, booking_date: str | None) -> dict:
    """One operation, spelled as EB spells it before and after it books."""
    return {
        "entry_reference": entry_ref,
        "transaction_amount": {"currency": "EUR", "amount": amount},
        "credit_debit_indicator": "DBIT",
        "booking_date": booking_date,
        "value_date": "2026-08-31",
        "remittance_information": ["SUPERMARKT 12 AT"],
    }


async def _eb_fetch(booked: list[dict], pending: list[dict]) -> list[TransactionData]:
    """One page through the real provider, so its own filtering applies."""
    page = {"transactions": {"booked": booked, "pending": pending}}
    with patch.object(
        EnableBankingProvider, "_request", new=AsyncMock(return_value=page)
    ):
        return await EnableBankingProvider()._fetch_transactions(
            "eb-account", date(2026, 8, 1), date(2026, 9, 30), "auto"
        )


async def _settle_held_pending(
    session, conn, account, user_id, workspace_id, path: str,
    notes_saved_meanwhile: str | None = None,
    category_saved_meanwhile: uuid.UUID | None = None,
    split_saved_meanwhile: bool = False,
    description_saved_meanwhile: str | None = None,
    **held_fields,
) -> uuid.UUID:
    """Hold a pending row, then sync the posted entry that settles it.

    `same-id`: the posted entry keeps the pending entry's id and brings the
    merchant text. `rekeyed`: it books under a new id, next to its pending
    spelling, and the sync re-keys the row it holds.

    The `*_saved_meanwhile` values are written to the database behind the
    session's back after the row is loaded, as a user saving an edit while a
    sync runs.
    """
    if path == "same-id":
        pending = _eb_txn(_eb_payload("auth-5", "4.50", remittance="Transaction"), "pending")
        posted = replace(pending, status="posted", description="SUPERMARKT 12 AT")
        incoming = [posted]
        held_raw = pending.raw_data
        held_id_value = pending.external_id
        description = "Transaction"
    else:
        held_raw = _eb_settling_payload("auth-5", "4.50", booking_date=None)
        booked_raw = _eb_settling_payload("auth-5", "4.50", booking_date="2026-09-01")
        held_id_value = (await _eb_fetch([], [held_raw]))[0].external_id
        incoming = await _eb_fetch([booked_raw], [held_raw])
        description = "SUPERMARKT 12 AT"
    fields = dict(status="pending", description=description, original_description=description)
    fields.update(held_fields)
    held = _eb_row(user_id, workspace_id, account, held_id_value, held_raw, "4.50", **fields)
    session.add(held)
    await session.commit()
    held_id = held.id
    saved_meanwhile = {}
    if notes_saved_meanwhile is not None:
        saved_meanwhile["notes"] = notes_saved_meanwhile
    if category_saved_meanwhile is not None:
        saved_meanwhile["category_id"] = category_saved_meanwhile
    if split_saved_meanwhile:
        saved_meanwhile["has_category_lines"] = True
    if description_saved_meanwhile is not None:
        saved_meanwhile["description"] = description_saved_meanwhile
    if saved_meanwhile:
        await session.refresh(held)
        await session.execute(
            update(Transaction)
            .where(Transaction.id == held_id)
            .values(**saved_meanwhile)
            .execution_options(synchronize_session=False)
        )
    await _sync_eb(session, conn, workspace_id, user_id, incoming)
    return held_id


def _supermarket_rule(user_id, workspace_id, actions: list[dict]):
    from app.models.rule import Rule

    return Rule(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Supermarket",
        conditions=[{"field": "description", "op": "contains", "value": "SUPERMARKT"}],
        actions=actions,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_runs_rules_when_a_pending_row_posts(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A pending entry carries placeholder text, so its rules matched nothing.
    When it posts with the merchant, the rules run on the row (#1232)."""
    from app.models.payee import Payee

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Groceries", icon="tag", color="#000000", is_system=False,
    )
    payee = Payee(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Supermarkt",
    )
    session.add_all([category, payee])
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_category", "value": str(category.id)},
        {"op": "set_payee", "value": str(payee.id)},
        {"op": "append_notes", "value": "#groceries"},
    ]))

    held_id = await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path, notes="mine",
    )

    rows = await _account_rows(session, account_id)
    assert [
        (row.id, row.status, row.category_id, row.payee_id, row.notes) for row in rows
    ] == [(held_id, "posted", category.id, payee.id, "mine #groceries")]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["new", "same-id"])
async def test_sync_connection_rule_adds_a_posted_expense_to_a_group(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A rule shares a synced expense that arrives posted, or once its pending
    entry posts (#2009)."""
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    group = Group(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="F")
    session.add(group)
    session.add_all([
        GroupMember(group_id=group.id, workspace_id=test_workspace.id, name=name)
        for name in ("Me", "Ana")
    ])
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "add_to_group", "value": {"group_id": str(group.id)}},
    ]))

    if path == "new":
        posted = _eb_txn(_eb_payload("ref-9", "4.50", remittance="SUPERMARKT 12 AT"))
        await _sync_eb(session, conn, test_workspace.id, test_user.id, [posted], rules=True)
    else:
        await _settle_held_pending(session, conn, account, test_user.id, test_workspace.id, path)

    [row] = await _account_rows(session, account_id)
    shares = await session.scalars(
        select(TransactionSplit.share_amount).where(TransactionSplit.transaction_id == row.id)
    )
    assert shares.all() == [Decimal("2.25")] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_hide_rule_applies_when_a_pending_row_posts(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A rule that hides the merchant from the dashboard reaches the row once
    it posts with the merchant's name (#2056), and leaves it counted."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "hide_from_dashboard", "value": ""},
    ]))

    held_id = await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
    )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.status, row.hide_from_dashboard, row.is_ignored) for row in rows] == [
        (held_id, "posted", True, False)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_rules_on_a_posted_row_keep_user_edits(
    session: AsyncSession, test_user, test_workspace, path,
):
    """What the user set on the pending row stays: the rules do not replace
    its category or the description the user wrote."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    mine, rules = (
        Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name=name, icon="tag", color="#000000", is_system=False,
        )
        for name in ("Mine", "Rule")
    )
    session.add_all([mine, rules])
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_category", "value": str(rules.id)},
        {"op": "set_description", "value": "Supermarket"},
        {"op": "append_notes", "value": "#groceries"},
    ]))

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
        category_id=mine.id, description="SUPERMARKT 12 AT lunch with Ana",
    )

    rows = await _account_rows(session, account_id)
    assert [(row.status, row.category_id, row.description, row.notes) for row in rows] == [
        ("posted", mine.id, "SUPERMARKT 12 AT lunch with Ana", "#groceries"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_rules_on_a_posted_row_see_only_kept_values(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A rule that would swap the user's payee or description does not, and a
    later rule keyed on the swapped value does not fire on a row that keeps
    the user's values. A renamed placeholder stays the user's text even when
    the bank posts that same text."""
    from app.models.payee import Payee
    from app.models.rule import Rule

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    mine, other = (
        Payee(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name=name)
        for name in ("Mine", "Other")
    )
    session.add_all([mine, other])
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_payee", "value": str(other.id)},
        {"op": "set_description", "value": "Supermarket"},
    ]))
    for field, value in (("payee_id", str(other.id)), ("description", "Supermarket")):
        session.add(Rule(
            user_id=test_user.id, workspace_id=test_workspace.id, name=f"Ignore {value}",
            priority=99, conditions=[{"field": field, "op": "equals", "value": value}],
            actions=[{"op": "ignore", "value": ""}],
        ))

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
        payee_id=mine.id, description="SUPERMARKT 12 AT",
        original_description="Transaction",
    )

    rows = await _account_rows(session, account_id)
    assert [(row.payee_id, row.description, row.is_ignored) for row in rows] == [
        (mine.id, "SUPERMARKT 12 AT", False),
    ]


@pytest.mark.asyncio
async def test_sync_connection_rules_skip_an_ignored_twin(
    session: AsyncSession, test_user, test_workspace,
):
    """A hold the user ignored keeps what it has when its booking claims it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Groceries", icon="tag", color="#000000", is_system=False,
    )
    session.add(category)
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_category", "value": str(category.id)},
        {"op": "append_notes", "value": "#groceries"},
    ]))

    held_id = await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, "rekeyed",
        is_ignored=True,
    )

    rows = await _account_rows(session, account_id)
    assert [
        (row.id, row.status, row.is_ignored, row.category_id, row.notes) for row in rows
    ] == [(held_id, "posted", True, None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_rules_on_a_posted_row_keep_a_category_saved_meanwhile(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A category the user saved after the sync loaded the row is read under
    the row lock, so the rules do not see the row as uncategorized."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    mine, rules = (
        Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name=name, icon="tag", color="#000000", is_system=False,
        )
        for name in ("Mine", "Rule")
    )
    session.add_all([mine, rules])
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_category", "value": str(rules.id)},
    ]))

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
        category_saved_meanwhile=mine.id,
    )

    rows = await _account_rows(session, account_id)
    assert [(row.status, row.category_id) for row in rows] == [("posted", mine.id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_settling_keeps_a_description_saved_meanwhile(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A rename the user saved after the sync loaded the row is read under the
    row lock before the merge: neither the bank's text nor a rename rule
    replaces it."""
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_description", "value": "Supermarket"},
    ]))
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
        description_saved_meanwhile="Lunch with Ana",
    )

    rows = await _account_rows(session, account_id)
    assert [(row.status, row.description) for row in rows] == [
        ("posted", "Lunch with Ana"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_rules_keep_a_split_saved_meanwhile(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A row the user split after the sync loaded it keeps its category empty:
    the rules read the split under the row lock, not the uncategorized row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    rule_category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Rule", icon="tag", color="#000000", is_system=False,
    )
    session.add(rule_category)
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "set_category", "value": str(rule_category.id)},
    ]))

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
        split_saved_meanwhile=True,
    )

    rows = await _account_rows(session, account_id)
    assert [(row.status, row.has_category_lines, row.category_id) for row in rows] == [
        ("posted", True, None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["same-id", "rekeyed"])
async def test_sync_connection_rules_on_a_posted_row_append_to_the_saved_note(
    session: AsyncSession, test_user, test_workspace, path,
):
    """A note the user saved after the sync loaded the row is the one kept,
    and a tag that would overflow the note column is skipped."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "append_notes", "value": "#groceries"},
    ]))
    long_note = "x" * 995

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, path,
        notes_saved_meanwhile=long_note, notes="old",
    )

    rows = await _account_rows(session, account_id)
    assert [(row.status, row.notes) for row in rows] == [("posted", long_note)]


@pytest.mark.asyncio
async def test_sync_connection_rules_append_to_a_note_saved_meanwhile(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    session.add(_supermarket_rule(test_user.id, test_workspace.id, [
        {"op": "append_notes", "value": "#groceries"},
    ]))

    await _settle_held_pending(
        session, conn, account, test_user.id, test_workspace.id, "same-id",
        notes_saved_meanwhile="theirs", notes="old",
    )

    rows = await _account_rows(session, account_id)
    assert [row.notes for row in rows] == ["theirs #groceries"]


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_keeps_identical_pending_purchases(
    session: AsyncSession, test_user, test_workspace,
):
    """Two pending purchases of the same amount on one day, listed with only
    the amount, the direction and the date, land as two rows and stay two on
    the next sync (#1232)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    coffee = {
        "transaction_amount": {"amount": "3.20", "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "transaction_date": "2026-08-30",
    }

    for _ in range(2):
        await _sync_eb(
            session, conn, test_workspace.id, test_user.id,
            await _eb_fetch([], [dict(coffee), dict(coffee)]),
        )
        rows = await _account_rows(session, account_id)
        assert [(row.amount, row.status) for row in rows] == [
            (Decimal("3.20"), "pending"),
            (Decimal("3.20"), "pending"),
        ]


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_booking_skips_a_cancelled_hold(
    session: AsyncSession, test_user, test_workspace,
):
    """A hold the bank now lists as cancelled is still listed, so a booking at
    the same merchant and amount is a purchase of its own, not its settlement."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    hold_raw = _eb_payload("hold-1", "4.50", remittance="SUPERMARKT 12 AT")
    session.add(_eb_row(
        test_user.id, test_workspace.id, account, "hold-1", hold_raw, "4.50",
        status="pending", date=date(2026, 8, 30), description="SUPERMARKT 12 AT",
    ))
    await session.commit()
    booking = _eb_txn(_eb_payload("charge-1", "4.50", remittance="SUPERMARKT 12 AT"))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [booking], cancelled={"hold-1"},
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.external_id, row.status) for row in rows) == [
        (booking.external_id, "posted"),
        ("hold-1", "pending"),
    ]


@pytest.mark.asyncio
async def test_sync_connection_keeps_the_booked_id_with_a_pending_twin_listed(
    session: AsyncSession, test_user, test_workspace,
):
    """A bank that lists the same blank charge as pending and as booked in one
    fetch can't tell the two apart. The booked row must hold the id it gets
    when only the booked spelling is listed, or the next sync stores the
    purchase a second time (#1232)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    raw = {
        "transaction_amount": {"amount": "12.40", "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "transaction_date": "2026-08-31",
    }
    pending = _eb_txn(raw, "pending")
    booked = _eb_txn(raw, "posted")
    assert pending.external_id == booked.external_id

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [pending, booked])
    # The pending twin left the feed: the booking now comes alone.
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [_eb_txn(raw, "posted")])

    rows = await _account_rows(session, account_id)
    assert [(row.external_id, row.status) for row in rows] == [
        (booked.external_id, "posted"),
    ]


def _cancelled_entry(amount: str = "3.20") -> dict:
    """A pending card entry the bank lists as cancelled: no money moved."""
    return {
        "status": "CNCL",
        "transaction_amount": {"amount": amount, "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "transaction_date": "2026-08-30",
    }


@pytest.mark.asyncio
async def test_sync_connection_removes_a_posted_row_stored_from_a_cancelled_entry(
    session: AsyncSession, test_user, test_workspace,
):
    """A cancelled entry stored as a posted row by an earlier version stays,
    and counts, for good. The row's own payload still carries the cancelled
    status, so the next Enable Banking sync drops it (#1232)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    raw = _cancelled_entry()
    session.add(_eb_row(
        test_user.id, test_workspace.id, account, "legacy-cancelled", raw, "3.20",
        date=date(2026, 8, 30), description="Transaction",
        original_description="Transaction",
    ))
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [])

    assert await _account_rows(session, account_id) == []


@pytest.mark.asyncio
async def test_sync_connection_keeps_a_cancelled_row_the_user_worked_on(
    session: AsyncSession, test_user, test_workspace,
):
    """The row is the old parser's mistake, but notes, a category or an
    attached file make it the user's, so the sync leaves it alone (#1232)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    session.add(_eb_row(
        test_user.id, test_workspace.id, account, "annotated", _cancelled_entry(), "3.20",
        date=date(2026, 8, 30), description="Transaction",
        original_description="Transaction", notes="ask the shop about this",
    ))
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [])

    rows = await _account_rows(session, account_id)
    assert [(row.external_id, row.notes) for row in rows] == [
        ("annotated", "ask the shop about this"),
    ]


@pytest.mark.asyncio
async def test_sync_connection_keeps_a_flagged_cancelled_row(
    session: AsyncSession, test_user, test_workspace,
):
    """A flag and its reminder note are the user's, so the cleanup leaves
    that row alone while it still drops an unflagged one next to it (#1232)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    session.add(_eb_row(
        test_user.id, test_workspace.id, account, "flagged", _cancelled_entry(), "3.20",
        date=date(2026, 8, 30), description="Transaction",
        original_description="Transaction", is_flagged=True,
        flag_note="check with the shop",
    ))
    session.add(_eb_row(
        test_user.id, test_workspace.id, account, "plain", _cancelled_entry(), "3.20",
        date=date(2026, 8, 30), description="Transaction",
        original_description="Transaction",
    ))
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [])

    rows = await _account_rows(session, account_id)
    assert [(row.external_id, row.flag_note) for row in rows] == [
        ("flagged", "check with the shop"),
    ]


#: The day the hold tests sync on. The window a feed covers is read from
#: `last_sync_at`, so both it and `app_today` are pinned to this day.
_HOLD_TODAY = date(2026, 11, 5)


@pytest.fixture
def _hold_clock(monkeypatch):
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: _HOLD_TODAY,
    )


async def _hold_account(session, user_id, workspace_id, *, last_sync_days_ago: int = 0):
    conn, account = await _eb_account(session, user_id, workspace_id)
    conn.last_sync_at = datetime(
        _HOLD_TODAY.year, _HOLD_TODAY.month, _HOLD_TODAY.day, tzinfo=timezone.utc,
    ) - timedelta(days=last_sync_days_ago)
    return conn, account


def _blank_hold(days_ago: int, amount: str = "12.50") -> dict:
    """A pending card purchase as some banks list it: amount, direction, date."""
    return {
        "status": "PDNG",
        "transaction_amount": {"amount": amount, "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "transaction_date": (_HOLD_TODAY - timedelta(days=days_ago)).isoformat(),
    }


async def _hold_blank_holds(
    session, user_id, workspace_id, account, holds, *, account_uid="eb-account", **fields,
):
    """Store each hold as the pending row a sync would have made of it."""
    rows = []
    for raw in holds:
        parsed = EnableBankingProvider()._build_transaction(account_uid, raw, "pending", "auto")
        assert parsed is not None
        fields.setdefault("original_description", "Transaction")
        row = _eb_row(
            user_id, workspace_id, account, parsed.external_id, raw, str(parsed.amount),
            status="pending", date=parsed.date,
            **{"description": "Transaction", **fields},
        )
        session.add(row)
        rows.append(row)
    await session.commit()
    return [(row.id, row.raw_data) for row in rows]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_enable_banking_expires_cancelled_hold(
    session: AsyncSession, test_user, test_workspace,
):
    """A hold the bank dropped from a complete feed, past the days a booked
    entry could still claim it, was cancelled: its row goes (#1232). A hold
    still in the feed, or one that left it too recently, stays."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    _cancelled, live, recent = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account,
        [_blank_hold(10, "1.00"), _blank_hold(10, "2.00"), _blank_hold(3, "3.00")],
    )

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([], [live[1]]),
    )

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [live[0], recent[0]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
@pytest.mark.parametrize(
    "case",
    [
        "incomplete", "truncated", "before-window", "other-uid",
        "ignored", "paired", "attached", "noted", "adopted-manual",
        "bill-cycle", "category", "category-a-rule-also-gives", "group-share",
        "invoice-allocated", "payout-linked",
    ],
)
async def test_sync_connection_enable_banking_keeps_hold_without_evidence(
    session: AsyncSession, test_user, test_workspace, case,
):
    """A fetch cut short, a hold dated before the window the feed covered, or
    one keyed under the uid of an earlier session (a reauthorisation changes
    it) says nothing about it. A row the user hid, paired, attached a file
    to, wrote a note on or typed themselves (a manual entry the sync
    adopted) is the user's, and stays too."""
    from app.models.transaction_attachment import TransactionAttachment

    # The sync reads from 14 days before the last one.
    conn, account = await _hold_account(
        session, test_user.id, test_workspace.id,
        last_sync_days_ago=10 if case == "before-window" else 0,
    )
    account_id = account.id
    fields: dict = {}
    if case == "ignored":
        fields["is_ignored"] = True
    if case == "paired":
        fields["transfer_pair_id"] = uuid.uuid4()
    if case == "other-uid":
        fields["account_uid"] = "eb-account-before-reauth"
    if case == "noted":
        fields["notes"] = "Hotel deposit, refund due"
    if case == "adopted-manual":
        # A manual entry the fuzzy match adopted: the text the user typed,
        # the bank's text kept as provenance.
        fields["description"] = "Dinner with Ana"
    if case == "bill-cycle":
        # Moved to another bill by hand: only the cycle date is written.
        fields["effective_bill_date"] = _HOLD_TODAY + timedelta(days=20)
    if case == "payout-linked":
        # Only a credit backs a payout.
        fields["type"] = "credit"
    if case in ("category", "category-a-rule-also-gives"):
        # A category picked by hand (one row or in bulk), without parts: the
        # sync recorded none when it stored the row.
        travel = await _make_category(session, test_user.id, "Travel")
        fields["category_id"] = travel.id
        if case == "category-a-rule-also-gives":
            # A rule made afterwards that gives the same category does not
            # make the user's pick the rule's.
            from app.models.rule import Rule
            session.add(Rule(
                user_id=test_user.id, workspace_id=test_workspace.id, name="Travel",
                conditions=[{"field": "description", "op": "contains", "value": "Transaction"}],
                actions=[{"op": "set_category", "value": str(travel.id)}],
            ))
    [(held_id, _raw)] = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account,
        [_blank_hold(30 if case == "before-window" else 10)], **fields,
    )
    if case == "attached":
        session.add(TransactionAttachment(
            id=uuid.uuid4(), transaction_id=held_id, user_id=test_user.id,
            workspace_id=test_workspace.id, filename="receipt.pdf",
            content_type="application/pdf", size=1, storage_key="k",
        ))
        await session.commit()
    if case == "group-share":
        # Split with a group: the shares go with the row, and the group's
        # balance with them.
        from app.models.group import Group, GroupMember
        from app.models.transaction_split import TransactionSplit
        group = Group(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Trip", kind="shared", default_currency="EUR",
        )
        session.add(group)
        await session.flush()
        friend = GroupMember(
            id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id,
            name="Friend", is_self=False,
        )
        session.add(friend)
        await session.flush()
        session.add(TransactionSplit(
            id=uuid.uuid4(), transaction_id=held_id, workspace_id=test_workspace.id,
            group_member_id=friend.id, share_amount=Decimal("6.25"), share_type="exact",
        ))
        await session.commit()
    if case == "invoice-allocated":
        # Recorded as a payment on an invoice: deleting the row would
        # cascade to the allocation and reopen the invoice.
        from app.models.invoice import Invoice, InvoiceAllocation
        invoice = Invoice(
            id=uuid.uuid4(), workspace_id=test_workspace.id, status="open",
            number="INV-1232", issue_date=_HOLD_TODAY - timedelta(days=20),
            due_date=_HOLD_TODAY + timedelta(days=10),
            currency="EUR", total=Decimal("12.50"),
        )
        session.add(invoice)
        await session.flush()
        session.add(InvoiceAllocation(
            invoice_id=invoice.id, workspace_id=test_workspace.id,
            transaction_id=held_id, amount=Decimal("12.50"),
        ))
        await session.commit()
    if case == "payout-linked":
        # Backs a holding's payout (#2457): deleting the row would take the
        # payout off the holding.
        from app.models.asset import Asset
        from app.schemas.asset_income import AssetIncomeLinkInput
        from app.services import asset_income_service
        holding = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Acme", type="stock", currency="EUR", valuation_method="market_price",
        )
        session.add(holding)
        await session.flush()
        held = await session.get(Transaction, held_id)
        assert held is not None
        await asset_income_service.replace_links(
            session, test_workspace.id, held,
            [AssetIncomeLinkInput(asset_id=holding.id, income_type="dividend")],
        )
        await session.commit()

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [],
        incomplete=case == "incomplete", truncated=case == "truncated",
    )

    assert [row.id for row in await _account_rows(session, account_id)] == [held_id]
    if case == "payout-linked":
        from app.models.asset_income import AssetIncome
        payout = await session.scalar(select(AssetIncome).where(AssetIncome.cash_transaction_id == held_id))
        assert payout is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
@pytest.mark.parametrize(
    "edit",
    [
        "payee-set", "category-cleared", "category-changed-back",
        "category-cleared-in-bulk", "category-changed-back-in-bulk",
    ],
)
async def test_sync_connection_enable_banking_keeps_hold_the_user_edited(
    session: AsyncSession, test_user, test_workspace, edit,
):
    """A rule gave the hold its category when the sync stored it. A payee
    the user picked, a category they cleared, or one they changed and then
    changed back is their work all the same, and the hold stays (#1232)."""
    from app.schemas.transaction import TransactionUpdate
    from app.services.payee_service import get_or_create_payee
    from app.services.transaction_service import bulk_update_category, update_transaction

    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    workspace_id, user_id = test_workspace.id, test_user.id
    travel = await _make_category(session, user_id, "Travel")
    shopping = await _make_category(session, user_id, "Shopping")
    await create_rule(
        session, workspace_id, user_id,
        RuleCreate(
            name="Holds",
            conditions=[RuleCondition(field="description", op="contains", value="Transaction")],
            actions=[RuleAction(op="set_category", value=str(travel.id))],
            apply_to_existing=False,
        ),
    )
    await session.commit()
    await _sync_eb(
        session, conn, workspace_id, user_id,
        await _eb_fetch([], [_blank_hold(10)]), rules=True,
    )
    [held] = await _account_rows(session, account_id)
    assert (held.status, held.category_id) == ("pending", travel.id)
    held_id = held.id

    async def edit_with(**fields):
        await update_transaction(
            session, held_id, workspace_id, user_id, TransactionUpdate(**fields),
        )

    if edit == "payee-set":
        payee = await get_or_create_payee(session, user_id, "Hotel Alpenhof", workspace_id=workspace_id)
        await edit_with(payee_id=payee.id)
    elif edit == "category-cleared":
        await edit_with(category_id=None)
    elif edit == "category-changed-back":
        await edit_with(category_id=shopping.id)
        await edit_with(category_id=travel.id)
    elif edit == "category-cleared-in-bulk":
        await bulk_update_category(session, workspace_id, [held_id], None)
        await session.commit()
    else:
        await bulk_update_category(session, workspace_id, [held_id], shopping.id)
        await bulk_update_category(session, workspace_id, [held_id], travel.id)
        await session.commit()

    conn.last_sync_at = datetime(2026, 11, 5, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(session, conn, workspace_id, user_id, [], rules=True)

    assert [row.id for row in await _account_rows(session, account_id)] == [held_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
@pytest.mark.parametrize("rule_after", ["unchanged", "deleted", "gives-another"])
async def test_sync_connection_enable_banking_expires_hold_categorised_by_rule(
    session: AsyncSession, test_user, test_workspace, rule_after,
):
    """The category a rule gave the hold when the sync stored it is recorded
    then, so it is not the user's own work and the cancelled hold still goes,
    whatever became of the rule since."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    category = await _make_category(session, test_user.id, "Card holds")
    other = await _make_category(session, test_user.id, "Shopping")
    rule = await create_rule(
        session, test_workspace.id, test_user.id,
        RuleCreate(
            name="Holds",
            conditions=[RuleCondition(field="description", op="contains", value="Transaction")],
            actions=[RuleAction(op="set_category", value=str(category.id))],
            apply_to_existing=False,
        ),
    )
    await session.commit()

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([], [_blank_hold(10)]), rules=True,
    )
    [held] = await _account_rows(session, account_id)
    assert (held.status, held.category_id) == ("pending", category.id)

    if rule_after == "deleted":
        await session.delete(rule)
    elif rule_after == "gives-another":
        rule.actions = [{"op": "set_category", "value": str(other.id)}]
    conn.last_sync_at = datetime(2026, 11, 5, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [], rules=True)

    assert await _account_rows(session, account_id) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_enable_banking_keeps_adopted_manual_hold_with_bank_text(
    session: AsyncSession, test_user, test_workspace,
):
    """A pending entry the user typed with the very text the bank sends is
    adopted by the sync like any other; it stays the user's, so it is not
    expired when the hold leaves the feed."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    hold = _blank_hold(10)
    manual_id = uuid.uuid4()
    session.add(Transaction(
        id=manual_id, user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account_id, description="Transaction", amount=Decimal("12.50"),
        currency="EUR", date=_HOLD_TODAY - timedelta(days=10), type="debit",
        source="manual", status="pending",
    ))
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    [adopted] = await _account_rows(session, account_id)
    assert (adopted.id, adopted.source, adopted.description, adopted.original_description) == (
        manual_id, "sync", "Transaction", "Transaction",
    )

    # The next sync starts from the pinned day again, so the hold's date is
    # inside the window the empty feed covers.
    conn.last_sync_at = datetime(2026, 11, 5, tzinfo=timezone.utc)
    await session.commit()
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [])

    assert [row.id for row in await _account_rows(session, account_id)] == [manual_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_enable_banking_undated_hold_keeps_held_rows(
    session: AsyncSession, test_user, test_workspace,
):
    """A pending entry without any date can't be imported, but it is still
    in the feed, maybe as the hold a stored row stands for. The feed is then
    not complete, and nothing expires."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    [(held_id, _raw)] = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account, [_blank_hold(10)],
    )
    undated = {k: v for k, v in _blank_hold(10).items() if k != "transaction_date"}

    provider = EnableBankingProvider()
    page = {"transactions": {"booked": [], "pending": [undated]}}
    with patch.object(EnableBankingProvider, "_request", new=AsyncMock(return_value=page)):
        fetched = await provider._fetch_transactions(
            "eb-account", date(2026, 8, 1), _HOLD_TODAY, "auto"
        )
    assert fetched == []
    assert provider.truncated_account_ids == {"eb-account"}

    await _sync_eb(session, conn, test_workspace.id, test_user.id, fetched, truncated=True)

    assert [row.id for row in await _account_rows(session, account_id)] == [held_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_other_provider_keeps_hold_gone_from_feed(
    session: AsyncSession, test_user, test_workspace,
):
    """Other providers stop listing a pending row they still hold (Pluggy
    re-reads them by date), so only Enable Banking rows expire."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    conn.provider = "test"
    account_id = account.id
    [(held_id, _raw)] = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account, [_blank_hold(10)],
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [])

    assert [row.id for row in await _account_rows(session, account_id)] == [held_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_complete_feed_provider_expires_hold_gone_from_feed(
    session: AsyncSession, test_user, test_workspace,
):
    """A provider plugin that vouches for a complete feed (`complete_feed`)
    gets the same evidence as Enable Banking: a pending row it no longer
    returns, past the settle window, was cancelled and goes. Its ids carry
    no Enable Banking account uid, so that check doesn't apply."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    conn.provider = "test"
    account_id = account.id
    [(gone_id, _raw), (live_id, live_raw)] = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account,
        [_blank_hold(10, "1.00"), _blank_hold(10, "2.00")], account_uid="another-uid",
    )
    live_row = await session.get(Transaction, live_id)
    assert live_row is not None and live_row.external_id is not None
    still_listed = TransactionData(
        external_id=live_row.external_id, description="E-COMM", amount=Decimal("2.00"),
        date=live_row.date, type="debit", status="pending",
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [still_listed], complete_feed=True)

    assert [row.id for row in await _account_rows(session, account_id)] == [live_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_complete_feed_provider_expires_recent_hold_at_once(
    session: AsyncSession, test_user, test_workspace,
):
    """Enable Banking keeps a hold that left its feed for the settle window,
    so a booking can still claim it. A plugin's bookings never claim one, so
    its hold goes on the first sync that no longer returns it, however recent:
    otherwise the booked entry and its pending form both show for a week."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    conn.provider = "test"
    account_id = account.id
    [(_booked_id, _raw), (live_id, _live_raw)] = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account,
        [_blank_hold(1, "1.00"), _blank_hold(0, "2.00")], account_uid="another-uid",
    )
    live_row = await session.get(Transaction, live_id)
    assert live_row is not None and live_row.external_id is not None
    still_listed = TransactionData(
        external_id=live_row.external_id, description="E-COMM", amount=Decimal("2.00"),
        date=live_row.date, type="debit", status="pending",
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [still_listed], complete_feed=True)

    assert [row.id for row in await _account_rows(session, account_id)] == [live_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
@pytest.mark.parametrize("case", ["incomplete", "truncated", "not-vouched"])
async def test_sync_connection_complete_feed_provider_keeps_hold_without_evidence(
    session: AsyncSession, test_user, test_workspace, case,
):
    """Without the vouch, or with a fetch cut short, a plugin's pending row
    that left the feed stays, as for every provider but Enable Banking."""
    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    conn.provider = "test"
    account_id = account.id
    [(held_id, _raw)] = await _hold_blank_holds(
        session, test_user.id, test_workspace.id, account, [_blank_hold(10)],
    )

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [],
        complete_feed=case != "not-vouched",
        incomplete=case == "incomplete", truncated=case == "truncated",
    )

    assert [row.id for row in await _account_rows(session, account_id)] == [held_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_hold_clock")
async def test_sync_connection_complete_feed_provider_claims_no_eb_hold(
    session: AsyncSession, test_user, test_workspace,
):
    """The vouch expires holds; it doesn't turn on Path 6, which compares
    Enable Banking's own merchant fields."""
    import app.services.connection_service as connection_module

    conn, account = await _hold_account(session, test_user.id, test_workspace.id)
    conn.provider = "test"
    await session.commit()
    with patch.object(connection_module, "_find_settled_eb_hold", new_callable=AsyncMock) as claim:
        booked = TransactionData(
            external_id="booked-1", description="E-COMM", amount=Decimal("5.00"),
            date=_HOLD_TODAY, type="debit", status="posted",
        )
        await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked], complete_feed=True)
    claim.assert_not_called()


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_pending_and_booked_in_one_fetch(
    session: AsyncSession, test_user, test_workspace,
):
    """An institution can list an operation as booked while still listing it
    as pending. The booked entry carries a booking date, so it hashes to a
    different id; the pending row the sync holds must be re-keyed onto it
    rather than left behind next to a second row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    pending_raw = _eb_settling_payload("auth-9", "25.00", booking_date=None)
    booked_raw = _eb_settling_payload("auth-9", "25.00", booking_date="2026-09-01")

    first = await _eb_fetch([], [pending_raw])
    held = _eb_row(
        test_user.id, test_workspace.id, account,
        first[0].external_id, pending_raw, "25.00",
        status="pending", date=date(2026, 8, 31),
    )
    session.add(held)
    await session.commit()
    held_id = held.id

    settling = await _eb_fetch([booked_raw], [pending_raw])
    await _sync_eb(session, conn, test_workspace.id, test_user.id, settling)

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.amount, row.status) for row in rows] == [
        (held_id, Decimal("25.00"), "posted"),
    ]
    assert rows[0].external_id == _eb_txn(booked_raw).external_id


def _eb_late_ref_payload(
    entry_ref: str | None,
    *,
    remittance: str = "COMPRA TARJ. 5540XXXXXXXX1234 TIENDA CENTRO",
    currency: str = "EUR",
    transaction_date: str | None = None,
) -> dict:
    """A booked card purchase, as returned before and after the bank fills in
    its reference."""
    raw = {
        "entry_reference": entry_ref,
        "transaction_amount": {"currency": currency, "amount": "149.90"},
        "credit_debit_indicator": "DBIT",
        "status": "BOOK",
        "booking_date": "2026-09-03",
        "value_date": "2026-09-03",
        "remittance_information": [remittance],
    }
    if transaction_date is not None:
        raw["transaction_date"] = transaction_date
    return raw


def _eb_late_ref_row(
    user_id, workspace_id, account, txn: TransactionData, external_id: str | None = None,
):
    return _eb_row(
        user_id, workspace_id, account, external_id or txn.external_id, txn.raw_data,
        "149.90", description=txn.description, original_description=txn.description,
        date=txn.date, currency=txn.currency,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_ref", [None, "", "0"])
async def test_sync_connection_enable_banking_rekeys_row_whose_reference_arrived_late(
    session: AsyncSession, test_user, test_workspace, missing_ref,
):
    """Some institutions return a booked row with no entry_reference on the
    day it books and fill one in on a later fetch, which moves its id from
    the payload fingerprint to the reference. The held row takes the new id
    instead of gaining a twin."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_eb_late_ref_payload(missing_ref))
    held = _eb_late_ref_row(test_user.id, test_workspace.id, account, first)
    session.add(held)
    await session.commit()
    held_id = held.id

    refetched = _eb_txn(_eb_late_ref_payload("2026-09-03.1"))
    assert refetched.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == refetched.external_id
    raw_data = rows[0].raw_data
    assert raw_data is not None
    assert raw_data["entry_reference"] == "2026-09-03.1"


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_adopts_a_row_stored_with_the_booking_date(
    session: AsyncSession, test_user, test_workspace,
):
    """#790: a row stored before the date order changed carries the booking
    date, while its payload names an earlier transaction date. The reference
    arrives on a later fetch, and the held row takes the new id instead of
    gaining a twin, because the payload still gives that entry's date."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    stored_raw = _eb_late_ref_payload(None, transaction_date="2026-09-01")
    first = _eb_txn(stored_raw)
    held = _eb_late_ref_row(test_user.id, test_workspace.id, account, first)
    # The row was dated the way the provider read the payload before #790.
    held.date = date(2026, 9, 3)
    session.add(held)
    await session.commit()
    held_id = held.id

    refetched = _eb_txn(
        _eb_late_ref_payload("2026-09-02.1", transaction_date="2026-09-01")
    )
    assert refetched.date == date(2026, 9, 1)
    assert refetched.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == refetched.external_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_adopts_a_row_booked_days_after_its_value_date(
    session: AsyncSession, test_user, test_workspace,
):
    """#664: a row stored while the booking date came first keeps that date,
    while the entry is now dated by its value date, more than three days
    earlier across a long weekend. The reference arrives on a later fetch, and
    the held row is still found and takes the new id instead of a twin."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    dates = {"booking_date": "2026-09-08", "value_date": "2026-09-03"}
    first = _eb_txn({**_eb_late_ref_payload(None), **dates})
    held = _eb_late_ref_row(test_user.id, test_workspace.id, account, first)
    # The row was dated the way the provider read the payload before #664.
    held.date = date(2026, 9, 8)
    session.add(held)
    await session.commit()
    held_id = held.id

    refetched = _eb_txn({**_eb_late_ref_payload("2026-09-08.1"), **dates})
    assert refetched.date == date(2026, 9, 3)
    assert refetched.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == refetched.external_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_rekeys_a_row_booked_a_week_after_its_value_date(
    session: AsyncSession, test_user, test_workspace,
):
    """Review on #1868: a row stored while the booking date came first sits
    up to `MAX_VALUE_DATE_LEAD` after the date its payload gives, and a
    refetch that moves the dates shifts the entry up to three days further.
    Here the stored row is nine days after the refetched entry, so the query
    has to reach that far for the payload check to see it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    entry_ref = "2026-09-10.1"
    first = _eb_txn({
        **_eb_late_ref_payload(entry_ref),
        "booking_date": "2026-09-10", "value_date": "2026-09-03",
    })
    held = _eb_late_ref_row(test_user.id, test_workspace.id, account, first)
    # The row was dated the way the provider read the payload before #664.
    held.date = date(2026, 9, 10)
    session.add(held)
    await session.commit()
    held_id = held.id

    refetched = _eb_txn({
        **_eb_late_ref_payload(entry_ref),
        "booking_date": "2026-09-08", "value_date": "2026-09-01",
    })
    assert refetched.date == date(2026, 9, 1)
    assert refetched.external_id != first.external_id
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == refetched.external_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held_fields",
    [{"remittance": "COMPRA TARJ. FARMACIA SOL"}, {"currency": "USD"}],
    ids=["other-merchant", "other-currency"],
)
async def test_sync_connection_enable_banking_late_reference_leaves_other_purchase_alone(
    session: AsyncSession, test_user, test_workspace, held_fields,
):
    """A held row without a reference that agrees on the day and amount but
    names another merchant, or is in another currency, is a different
    purchase, so it keeps its id."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    other = _eb_txn(_eb_late_ref_payload(None, **held_fields))
    held = _eb_late_ref_row(test_user.id, test_workspace.id, account, other)
    session.add(held)
    await session.commit()

    refetched = _eb_txn(_eb_late_ref_payload("2026-09-03.1"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {other.external_id, refetched.external_id}


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_late_reference_ambiguous_is_new_row(
    session: AsyncSession, test_user, test_workspace,
):
    """Known gap: two identical purchases on one day, both held without a
    reference, are both candidates for each referenced row the next fetch
    returns. Neither is the single match, so neither is re-keyed; guessing
    could hang one purchase's category and notes on the other."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    unreferenced = _eb_txn(_eb_late_ref_payload(None))
    held_a = _eb_late_ref_row(
        test_user.id, test_workspace.id, account, unreferenced, external_id="fp-a",
    )
    held_b = _eb_late_ref_row(
        test_user.id, test_workspace.id, account, unreferenced, external_id="fp-b",
    )
    session.add_all([held_a, held_b])
    await session.commit()
    held_ids = {held_a.id, held_b.id}

    first = _eb_txn(_eb_late_ref_payload("2026-09-03.1"))
    second = _eb_txn(_eb_late_ref_payload("2026-09-03.2"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [first, second])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows if row.id in held_ids} == {"fp-a", "fp-b"}
    assert {row.external_id for row in rows if row.id not in held_ids} == {
        first.external_id, second.external_id,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True], ids=["in_order", "reversed"])
async def test_sync_connection_enable_banking_late_reference_one_held_two_incoming(
    session: AsyncSession, test_user, test_workspace, reverse,
):
    """One purchase was held without a reference, and the next fetch returns
    it beside an identical purchase that booked later, each with its own
    reference. One of the two is the held row, so it takes whichever comes
    first and the other lands as a new row. Leaving the held row alone would
    keep it next to both referenced copies, the duplicate this match removes."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held = _eb_late_ref_row(
        test_user.id, test_workspace.id, account, _eb_txn(_eb_late_ref_payload(None)),
    )
    session.add(held)
    await session.commit()
    held_id = held.id

    first = _eb_txn(_eb_late_ref_payload("2026-09-03.1"))
    second = _eb_txn(_eb_late_ref_payload("2026-09-03.2"))
    fetched = [second, first] if reverse else [first, second]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, fetched)

    rows = await _account_rows(session, account_id)
    assert len(rows) == 2
    assert {row.external_id for row in rows} == {first.external_id, second.external_id}
    assert next(row for row in rows if row.id == held_id).external_id == (
        fetched[0].external_id
    )


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_late_reference_yields_to_held_reference(
    session: AsyncSession, test_user, test_workspace,
):
    """Held rows that carry the incoming reference itself are Path 4's own
    candidates. When two of them make that match ambiguous, a held row
    without a reference is not taken in their place."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    unreferenced = _eb_txn(_eb_late_ref_payload(None))
    referenced = _eb_txn(_eb_late_ref_payload("2026-09-03.1"))
    session.add_all([
        _eb_late_ref_row(
            test_user.id, test_workspace.id, account, unreferenced, external_id="fp-late",
        ),
        _eb_late_ref_row(
            test_user.id, test_workspace.id, account, referenced, external_id="fp-a",
        ),
        _eb_late_ref_row(
            test_user.id, test_workspace.id, account, referenced, external_id="fp-b",
        ),
    ])
    await session.commit()

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [referenced])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {
        "fp-late", "fp-a", "fp-b", referenced.external_id,
    }


_TRANSFER_FIRST_REMITTANCE = (
    "TRANSFERENCIA A FAVOR DE Cuenta Ahorro CONCEPTO cuota comunidad 2026 portal 3"
)
_TRANSFER_REWORDED_REMITTANCE = "TRASPASO: cuota comunidad 2026 portal 3"


def _eb_reworded_payload(
    entry_ref: str | None, remittance: str, *, value_date: str = "2026-11-11",
) -> dict:
    """A booked transfer as a Spanish bank returns it through Enable Banking:
    first without a reference, then with one and its remittance text
    reworded."""
    return {
        "entry_reference": entry_ref,
        "transaction_amount": {"currency": "EUR", "amount": "120.00"},
        "credit_debit_indicator": "DBIT",
        "status": "BOOK",
        "booking_date": "2026-11-11",
        "value_date": value_date,
        "transaction_date": "2026-11-11",
        "remittance_information": [remittance],
    }


async def _hold_reworded_entry(session, user_id, workspace_id, account, raw: dict):
    txn = _eb_txn(raw)
    held = _eb_row(
        user_id, workspace_id, account, txn.external_id, txn.raw_data, "120.00",
        description=txn.description, original_description=txn.description,
        date=txn.date, currency=txn.currency,
    )
    session.add(held)
    await session.commit()
    return txn, held.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "securo_key", [None, "securo_adopted_manual", "securo_sync_category"],
)
async def test_sync_connection_enable_banking_late_reference_with_reworded_remittance(
    session: AsyncSession, test_user, test_workspace, securo_key,
):
    """The bank filled in the reference on a later fetch and reworded the
    remittance text, so the descriptions share too few words to match. The
    rest of the payload is the same, so the held row takes the new id. A key
    Securo wrote into the held payload itself is not the bank's, and does
    not count as a difference."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_raw = _eb_reworded_payload(None, _TRANSFER_FIRST_REMITTANCE)
    if securo_key is not None:
        held_raw[securo_key] = True if securo_key == "securo_adopted_manual" else str(uuid.uuid4())
    _, held_id = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account, held_raw,
    )

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.5", _TRANSFER_REWORDED_REMITTANCE))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [row.id for row in rows] == [held_id]
    assert rows[0].external_id == refetched.external_id


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reworded_remittance_through_sync(
    session: AsyncSession, test_user, test_workspace,
):
    """The held row is stored by the sync itself, twice over, so the payload
    the reworded match compares is the one the sync keeps."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    first = _eb_txn(_eb_reworded_payload(None, _TRANSFER_FIRST_REMITTANCE))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [first])
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [first])
    [held] = await _account_rows(session, account_id)
    held_id = held.id

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.5", _TRANSFER_REWORDED_REMITTANCE))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.external_id) for row in rows] == [(held_id, refetched.external_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("concept", ["ahorro", "pago alquiler", "regalo cumple ana"])
async def test_sync_connection_enable_banking_reworded_remittance_short_concept(
    session: AsyncSession, test_user, test_workspace, concept,
):
    """#1744: the reworded text is the bank's label and a short concept, so
    the shared ending covers every word of it but the label. The held row
    takes the new id instead of a second row landing next to it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    _, held_id = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account,
        _eb_reworded_payload(
            None, f"TRANSFERENCIA A FAVOR DE Cuenta Ahorro CONCEPTO: {concept}",
        ),
    )

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.0", f"TRASPASO: {concept}"))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.external_id) for row in rows] == [(held_id, refetched.external_id)]


_TRANSFER_SHORT_CONCEPT_REMITTANCE = "TRANSFERENCIA A FAVOR DE Cuenta Ahorro CONCEPTO: ahorro"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "reworded"),
    [
        # Another concept: the endings share nothing.
        (_TRANSFER_SHORT_CONCEPT_REMITTANCE, "TRASPASO: viaje"),
        # A one-word text that shares nothing: no word in front is a label then.
        (_TRANSFER_SHORT_CONCEPT_REMITTANCE, "viaje"),
        # The shared ending leaves two words of the shorter text, more than a label.
        (_TRANSFER_SHORT_CONCEPT_REMITTANCE, "PAGO RECIBO: ahorro"),
        # Texts of the same length: the word that differs may be the merchant.
        ("ALPHA SHOP", "BETA SHOP"),
        # One word longer is not a long label swapped for a short one either.
        ("COMPRA TARJ 1234", "PAGO 1234"),
        # Two words longer, but no colon marks the word in front as a label:
        # it is the merchant, whichever of the two entries was held.
        ("COMPRA EN ALPHA SHOP", "BETA SHOP"),
        ("BETA SHOP", "COMPRA EN ALPHA SHOP"),
        # A colon further in does not make the word in front a label.
        ("COMPRA EN ALPHA SHOP REF: 77", "BETA REF: 77"),
        # A marked label still needs the long text on the other side.
        ("ENVIO: ahorro", "TRASPASO: ahorro"),
        ("ENVIO SEPA: ahorro", "TRASPASO: ahorro"),
    ],
)
async def test_sync_connection_enable_banking_reworded_short_text_needs_the_concept(
    session: AsyncSession, test_user, test_workspace, held, reworded,
):
    """A short text still has to end in the other text's concept with no more
    than one word in front of it, and that word only passes for a label when
    the bank marked it with a colon and the other text is at least two words
    longer. Another entry of the same amount on the same day lands as its own
    row, also when the held one has left the feed."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held_txn, held_id = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account,
        _eb_reworded_payload(None, held),
    )

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.0", reworded))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {held_txn.external_id, refetched.external_id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held_remittance", "booked_remittance", "held_value_date"),
    [
        (_TRANSFER_FIRST_REMITTANCE, _TRANSFER_REWORDED_REMITTANCE, "2026-11-10"),
        (
            "TRANSFERENCIA A FAVOR DE Cuenta Ahorro CONCEPTO alquiler noviembre",
            _TRANSFER_REWORDED_REMITTANCE,
            "2026-11-11",
        ),
        ("CARD PAYMENT AT SHOP ALPHA", "CARD PAYMENT AT SHOP BETA", "2026-11-11"),
    ],
    ids=["other-value-date", "other-concept", "other-merchant"],
)
async def test_sync_connection_enable_banking_reworded_remittance_needs_same_entry(
    session: AsyncSession, test_user, test_workspace,
    held_remittance, booked_remittance, held_value_date,
):
    """A held row whose payload differs in another field, or whose text names
    another concept or merchant, is a different entry of the same amount, so
    it keeps its id. The payloads carry no creditor, so only the text tells
    the two card purchases apart."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held, _ = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account,
        _eb_reworded_payload(None, held_remittance, value_date=held_value_date),
    )

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.5", booked_remittance))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {held.external_id, refetched.external_id}


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reworded_remittance_ambiguous_is_new_row(
    session: AsyncSession, test_user, test_workspace,
):
    """Two identical transfers held without a reference are both candidates,
    so a reworded copy re-keys neither."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    first = _eb_txn(_eb_reworded_payload(None, _TRANSFER_FIRST_REMITTANCE))
    session.add_all([
        _eb_row(
            test_user.id, test_workspace.id, account, external_id, first.raw_data, "120.00",
            description=first.description, original_description=first.description,
            date=first.date,
        )
        for external_id in ("fp-a", "fp-b")
    ])
    await session.commit()

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.5", _TRANSFER_REWORDED_REMITTANCE))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [refetched])

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {"fp-a", "fp-b", refetched.external_id}


_ALPHA = "ALPHA COFFEE SHOP NEW YORK"
_BETA = "BETA COFFEE SHOP NEW YORK"


@pytest.mark.asyncio
@pytest.mark.parametrize("beta_first", [False, True], ids=["alpha_first", "beta_first"])
async def test_sync_connection_enable_banking_reworded_remittance_yields_to_exact_twin(
    session: AsyncSession, test_user, test_workspace, beta_first,
):
    """The fetch returns the held ALPHA purchase with its reference beside a
    BETA purchase that agrees on every other field and ends in the same words.
    ALPHA's description match wins in either order, so the held row never
    takes BETA's identity."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    _, held_id = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account,
        _eb_reworded_payload(None, _ALPHA),
    )

    alpha = _eb_txn(_eb_reworded_payload("2026-11-11.1", _ALPHA))
    beta = _eb_txn(_eb_reworded_payload("2026-11-11.2", _BETA))
    fetched = [beta, alpha] if beta_first else [alpha, beta]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, fetched)

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {alpha.external_id, beta.external_id}
    assert next(row for row in rows if row.id == held_id).external_id == alpha.external_id


@pytest.mark.asyncio
@pytest.mark.parametrize("beta_first", [False, True], ids=["alpha_first", "beta_first"])
async def test_sync_connection_enable_banking_reworded_remittance_yields_to_twin_of_a_legacy_row(
    session: AsyncSession, test_user, test_workspace, beta_first,
):
    """#664: the held ALPHA row keeps the booking date it was stored with,
    while the fetch dates ALPHA and BETA by their earlier value date. ALPHA is
    still recognised as the held row's exact twin, so BETA never takes it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    dates = {"transaction_date": None, "value_date": "2026-11-09"}
    held_txn = _eb_txn({**_eb_reworded_payload(None, _ALPHA), **dates})
    held = _eb_row(
        test_user.id, test_workspace.id, account, held_txn.external_id,
        held_txn.raw_data, "120.00", description=held_txn.description,
        original_description=held_txn.description,
        # The row was dated the way the provider read the payload before #664.
        date=date(2026, 11, 11), currency=held_txn.currency,
    )
    session.add(held)
    await session.commit()
    held_id = held.id

    alpha = _eb_txn({**_eb_reworded_payload("2026-11-11.1", _ALPHA), **dates})
    beta = _eb_txn({**_eb_reworded_payload("2026-11-11.2", _BETA), **dates})
    assert alpha.date == date(2026, 11, 9)
    fetched = [beta, alpha] if beta_first else [alpha, beta]
    await _sync_eb(session, conn, test_workspace.id, test_user.id, fetched)

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {alpha.external_id, beta.external_id}
    assert next(row for row in rows if row.id == held_id).external_id == alpha.external_id


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_short", ["incomplete", "truncated"])
async def test_sync_connection_enable_banking_reworded_remittance_needs_complete_fetch(
    session: AsyncSession, test_user, test_workspace, cut_short,
):
    """A fetch cut short may have dropped the held row's own referenced copy,
    so it matches no reworded remittance text."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    held, _ = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account,
        _eb_reworded_payload(None, _TRANSFER_FIRST_REMITTANCE),
    )

    refetched = _eb_txn(_eb_reworded_payload("2026-11-11.5", _TRANSFER_REWORDED_REMITTANCE))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, [refetched],
        incomplete=cut_short == "incomplete", truncated=cut_short == "truncated",
    )

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == {held.external_id, refetched.external_id}


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_reworded_remittance_deleted_entry_gap(
    session: AsyncSession, test_user, test_workspace,
):
    """Known gap: when the bank deletes the held ALPHA purchase and returns a
    BETA purchase that agrees on every other field and ends in the same
    words, nothing tells it from a reworded ALPHA, so the held row takes it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    _, held_id = await _hold_reworded_entry(
        session, test_user.id, test_workspace.id, account,
        _eb_reworded_payload(None, _ALPHA),
    )

    beta = _eb_txn(_eb_reworded_payload("2026-11-11.2", _BETA))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [beta])

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.external_id) for row in rows] == [(held_id, beta.external_id)]


def _paypal_payload(
    entry_ref: str,
    transaction_date: str,
    *,
    booked: bool,
    creditor: str | None = "MERCADO CENTRAL",
    amount: str = "4.83",
    currency: str = "EUR",
    debtor: str | None = None,
    remittance: list[str] | None = None,
    additional_information: str | None = None,
) -> dict:
    """A PayPal card purchase as Enable Banking returns it (LU): the hold is a
    pending entry, and the charge a booked entry with its own reference,
    dated a day later. Neither carries a booking date or remittance text, and
    PayPal pads the merchant name to 22 characters. Other institutions also
    name the account holder as the debtor of a card purchase, or put the
    kind of entry in `additional_information`."""
    extra: dict[str, object] = {}
    if debtor:
        extra["debtor"] = {"name": debtor}
    if additional_information:
        extra["additional_information"] = additional_information
    return {
        **extra,
        "entry_reference": entry_ref,
        "status": "BOOK" if booked else "PDNG",
        "bank_transaction_code": {
            "description": None,
            "code": "PAYMENT",
            "sub_code": "PAYMENT" if booked else "HOLD",
        },
        "transaction_amount": {"currency": currency, "amount": amount},
        "credit_debit_indicator": "DBIT",
        "creditor": {"name": creditor.ljust(22)} if creditor else None,
        "booking_date": None,
        "value_date": None,
        "transaction_date": transaction_date,
        "remittance_information": remittance or [],
    }


_PAYPAL_PURCHASES = [
    # (merchant, amount, hold reference, hold date, charge reference, charge date)
    ("MERCADO CENTRAL", "4.83", "1HD00000AA0000001", "2026-11-04",
     "7PY00000AA0000001", "2026-11-05"),
    ("PARCEL LOGISTICS", "7.05", "1HD00000AA0000002", "2026-11-06",
     "7PY00000AA0000002", "2026-11-07"),
    ("WWW.AMAZON", "18.99", "1HD00000AA0000003", "2026-11-06",
     "7PY00000AA0000003", "2026-11-07"),
]


@pytest.fixture
def _paypal_week(monkeypatch):
    """Sync on the day after the last PayPal charge, so a hold these tests
    leave alone is not yet old enough to count as cancelled."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 8),
    )


async def _sync_paypal_holds(session, conn, workspace_id, user_id, holds: list[dict]):
    """First sync: the provider returns only the holds, which land as pending rows."""
    await _sync_eb(session, conn, workspace_id, user_id, await _eb_fetch([], holds))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_booked_charge_claims_paypal_hold(
    session: AsyncSession, test_user, test_workspace,
):
    """PayPal books each card hold as a new entry with another reference, a
    day later. Once the hold leaves the feed, the booked charge takes over
    its row instead of landing next to it, and the row keeps the purchase
    date of the hold (#1232)."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    holds = [
        _paypal_payload(ref, day, booked=False, creditor=merchant, amount=amount)
        for merchant, amount, ref, day, _, _ in _PAYPAL_PURCHASES
    ]
    charges = [
        _paypal_payload(ref, day, booked=True, creditor=merchant, amount=amount)
        for merchant, amount, _, _, ref, day in _PAYPAL_PURCHASES
    ]
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, holds)
    held = {
        row.amount: (row.id, row.date)
        for row in await _account_rows(session, account_id)
    }
    assert len(held) == 3

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch(charges, []),
    )

    rows = await _account_rows(session, account_id)
    assert [
        (row.id, row.date, row.status, row.external_id, row.payee) for row in rows
    ] == [
        (*held[Decimal(amount)], "posted", _eb_txn(charge).external_id, merchant.strip())
        for (merchant, amount, *_), charge in zip(_PAYPAL_PURCHASES, charges)
    ]
    for row, charge in zip(rows, charges):
        assert row.raw_data is not None
        assert row.raw_data["status"] == "BOOK"
        assert row.raw_data["entry_reference"] == charge["entry_reference"]

    # The next sync finds the claimed rows by their new ids.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch(charges, []),
    )
    assert [row.id for row in await _account_rows(session, account_id)] == [
        held[Decimal(amount)][0] for _, amount, *_ in _PAYPAL_PURCHASES
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
@pytest.mark.parametrize("import_pending", [True, False], ids=["import", "skip-pending"])
async def test_sync_connection_enable_banking_hold_still_returned_is_not_claimed(
    session: AsyncSession, test_user, test_workspace, import_pending,
):
    """A hold the provider still returns next to the charge is not claimed:
    it can be a second purchase at the same merchant that has not booked yet.
    That holds even when the connection skips pending entries, since the hold
    is still in the feed, only not imported."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", "2026-11-04", booked=False)
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])
    conn.settings = {"import_pending": import_pending}
    await session.commit()

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], [hold]),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 11, 4), "pending"),
        (date(2026, 11, 5), "posted"),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
@pytest.mark.parametrize("partial", ["incomplete", "truncated"])
async def test_sync_connection_enable_banking_hold_not_claimed_after_partial_fetch(
    session: AsyncSession, test_user, test_workspace, partial,
):
    """A fetch cut short, or one whose pages stopped before the last, says
    nothing about the holds it never reached, so the charge lands as its own
    row and the hold stays until a complete fetch."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", "2026-11-04", booked=False)
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([charge], []),
        incomplete=partial == "incomplete", truncated=partial == "truncated",
    )

    rows = await _account_rows(session, account_id)
    assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_two_matching_holds_claims_none(
    session: AsyncSession, test_user, test_workspace,
):
    """Known gap: two holds at the same merchant for the same amount, both
    gone from the feed, are both candidates for one charge. Either could be
    the one it settles, so neither is claimed and the charge lands as a new
    row; picking one could hang the other purchase's category and notes on
    it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    holds = [
        _paypal_payload(
            "1HD00000AA0000003", "2026-11-05", booked=False,
            creditor="WWW.AMAZON", amount="18.99",
        ),
        _paypal_payload(
            "1HD00000AA0000004", "2026-11-06", booked=False,
            creditor="WWW.AMAZON", amount="18.99",
        ),
    ]
    charge = _paypal_payload(
        "7PY00000AA0000003", "2026-11-07", booked=True,
        creditor="WWW.AMAZON", amount="18.99",
    )
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, holds)

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 11, 5), "pending"),
        (date(2026, 11, 6), "pending"),
        (date(2026, 11, 7), "posted"),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_hold_claimed_once_per_sync(
    session: AsyncSession, test_user, test_workspace,
):
    """Two equal charges at one merchant book together, but only one hold
    was imported. The first charge claims it and the second lands as its
    own row: the claimed row is no longer pending, so the second charge
    cannot take it as well and drop a purchase."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", "2026-11-04", booked=False)
    charges = [
        _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True),
        _paypal_payload("7PY00000AA0000002", "2026-11-05", booked=True),
    ]
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])
    (held,) = await _account_rows(session, account_id)
    held_id = held.id

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch(charges, []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 11, 4), "posted"),
        (date(2026, 11, 5), "posted"),
    ]
    assert {row.external_id for row in rows} == {
        _eb_txn(charge).external_id for charge in charges
    }
    assert next(row for row in rows if row.id == held_id).external_id == (
        _eb_txn(charges[0]).external_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hold_date", "claimed"),
    [
        ("2026-11-05", True),
        ("2026-10-31", True),
        ("2026-10-30", False),
        ("2026-11-06", False),
    ],
    ids=["same-day", "five-days-before", "six-days-before", "day-after"],
)
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_hold_claim_date_window(
    session: AsyncSession, test_user, test_workspace, hold_date, claimed,
):
    """A charge claims a hold dated up to five days before it, never one
    dated after it."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", hold_date, booked=False)
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    if claimed:
        assert [(row.date, row.status) for row in rows] == [
            (date.fromisoformat(hold_date), "posted"),
        ]
    else:
        assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value_date", ["2026-11-03", "2026-10-29"], ids=["2-days", "7-days"])
async def test_sync_connection_enable_banking_settles_legacy_hold_on_its_value_date(
    session: AsyncSession, test_user, test_workspace, monkeypatch, value_date,
):
    """Review probe on #1868: a pending charge stored under the booking-first
    rule keeps 5 November, while its payload holds value date 3 November.
    The posted entry dated 3 November settles that hold instead of landing
    as a second row."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 6),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    dates = {"transaction_date": None, "booking_date": "2026-11-05", "value_date": value_date}
    hold = {**_paypal_payload("1HD00000AA0000001", "2026-11-03", booked=False), **dates}
    charge = {**_paypal_payload("7PY00000AA0000001", "2026-11-03", booked=True), **dates}
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])
    (held,) = await _account_rows(session, account_id)
    held.date = date(2026, 11, 5)
    await session.commit()
    held_id = held.id

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.status) for row in rows] == [(held_id, "posted")]


@pytest.mark.asyncio
@pytest.mark.parametrize("held_ref", ["1HD00000AA0000001", None], ids=["reference", "no-reference"])
@pytest.mark.parametrize("complete_fetch", [True, False], ids=["complete", "incomplete"])
@pytest.mark.parametrize(
    "value_date", ["2026-11-07", "2026-11-03", "2026-11-02"], ids=["2-days", "6-days", "7-days"],
)
async def test_sync_connection_enable_banking_posted_entry_updates_legacy_pending_row(
    session: AsyncSession, test_user, test_workspace, monkeypatch, held_ref, complete_fetch,
    value_date,
):
    """Review on #1868: a pending charge stored under the booking-first rule
    keeps 9 November, while its payload holds a value date up to seven days
    earlier. The posted entry comes back dated by that value date under a new
    reference, and the pending row becomes it (Path 2) instead of a second
    row landing beside it, also when the fetch was cut short and no hold can
    be claimed."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 10),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    dates = {"transaction_date": None, "booking_date": "2026-11-09", "value_date": value_date}
    pending = {**_paypal_payload("p1", "2026-11-07", booked=False), **dates, "entry_reference": held_ref}
    posted = {**_paypal_payload("b1", "2026-11-07", booked=True), **dates}
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [pending])
    (held,) = await _account_rows(session, account_id)
    held.date = date(2026, 11, 9)
    await session.commit()
    held_id = held.id

    fetch = await _eb_fetch([posted], [])
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, fetch, incomplete=not complete_fetch,
    )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.status) for row in rows] == [(held_id, "posted")]
    assert rows[0].external_id == _eb_txn(posted).external_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pending_value_date", "posted_value_date"),
    [(None, "2026-11-18"), ("2026-11-18", None)],
    ids=["pending-booking-only", "posted-booking-only"],
)
@pytest.mark.parametrize("complete_fetch", [True, False], ids=["complete", "incomplete"])
async def test_sync_connection_enable_banking_posted_entry_matches_pending_by_booking_date(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
    pending_value_date, posted_value_date, complete_fetch,
):
    """Review on #1868: one payload of the entry carries only its booking
    date (20 November), the other also its value date (18 November), so the
    two are dated apart. They name the same booking date, so the posted entry
    takes over the pending row (Path 2), in either order."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 21),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    pending = {
        **_paypal_payload("p1", "2026-11-18", booked=False),
        "transaction_date": None,
        "booking_date": "2026-11-20",
        "value_date": pending_value_date,
    }
    posted = {
        **_paypal_payload("b1", "2026-11-18", booked=True),
        "transaction_date": None,
        "booking_date": "2026-11-20",
        "value_date": posted_value_date,
    }
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [pending])
    (held,) = await _account_rows(session, account_id)
    held_id = held.id

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([posted], []),
        incomplete=not complete_fetch,
    )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.status) for row in rows] == [(held_id, "posted")]
    assert rows[0].external_id == _eb_txn(posted).external_id


@pytest.mark.asyncio
@pytest.mark.parametrize("posted_listed", [False, True], ids=["posted-left", "posted-listed"])
async def test_sync_connection_enable_banking_late_pending_copy_matches_posted_by_booking_date(
    session: AsyncSession, test_user, test_workspace, monkeypatch, posted_listed,
):
    """Review on #1868: the posted entry lands first, dated by its value
    date (18 November), and a pending copy that carries only the booking
    date (20 November) arrives later. It names the same booking date, so it
    folds into the posted row, which keeps its status and id."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 21),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    posted = {
        **_paypal_payload("b1", "2026-11-18", booked=True),
        "transaction_date": None,
        "booking_date": "2026-11-20",
        "value_date": "2026-11-18",
    }
    pending = {
        **_paypal_payload("p1", "2026-11-18", booked=False),
        "transaction_date": None,
        "booking_date": "2026-11-20",
        "value_date": None,
    }
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([posted], []),
    )
    (stored,) = await _account_rows(session, account_id)
    stored_id = stored.id

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([posted] if posted_listed else [], [pending]),
    )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.status, row.date) for row in rows] == [
        (stored_id, "posted", date(2026, 11, 18)),
    ]
    assert rows[0].external_id == _eb_txn(posted).external_id


def _same_merchant_purchase(entry_ref: str, transaction_date: str, *, booked: bool) -> dict:
    """One of two purchases from the same merchant for the same amount, made
    on different days and booked on the same day, 20 November."""
    return {
        **_paypal_payload(entry_ref, transaction_date, booked=booked),
        "booking_date": "2026-11-20",
    }


async def _hold_two_same_merchant_purchases(
    session, conn, account_id, workspace_id, user_id, *, later_first: bool,
):
    """Sync the holds of the purchases made on 18 and 19 November, and note
    each one, so a later sync that swaps them shows. The order they are
    stored in decides which one a lookup meets first."""
    holds = [
        _same_merchant_purchase("p18", "2026-11-18", booked=False),
        _same_merchant_purchase("p19", "2026-11-19", booked=False),
    ]
    if later_first:
        holds.reverse()
    await _sync_paypal_holds(session, conn, workspace_id, user_id, holds)
    for row in await _account_rows(session, account_id):
        row.notes = f"held {row.date.day}"
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("later_first", [False, True], ids=["18th-stored-first", "19th-stored-first"])
@pytest.mark.parametrize("complete_fetch", [True, False], ids=["left-feed", "incomplete"])
async def test_sync_connection_enable_banking_booking_date_does_not_merge_dated_purchases(
    session: AsyncSession, test_user, test_workspace, monkeypatch, complete_fetch, later_first,
):
    """Review on #1868: two purchases that each carry their own transaction
    date share a booking date, which says nothing about them being one
    entry. The purchase of the 19th books first and takes the row of its own
    hold, not that of the 18th, whether the hold of the 18th has left the
    feed or the fetch was cut short."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 21),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    await _hold_two_same_merchant_purchases(
        session, conn, account_id, test_workspace.id, test_user.id,
        later_first=later_first,
    )

    booked = _same_merchant_purchase("b19", "2026-11-19", booked=True)
    held_18 = _same_merchant_purchase("p18", "2026-11-18", booked=False)
    pending = [] if complete_fetch else [held_18]
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], pending),
        incomplete=not complete_fetch,
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.notes, row.status, row.external_id) for row in rows) == [
        ("held 18", "pending", _eb_txn(held_18, "pending").external_id),
        ("held 19", "posted", _eb_txn(booked).external_id),
    ]


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_booking_date_keeps_an_earlier_purchase_apart(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """Review on #1868: the pending purchase of the 19th leaves the feed and
    a posted one of the 18th arrives, both booked on the 20th. The posted one
    is another purchase and lands as a row of its own."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 21),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    held = _same_merchant_purchase("p19", "2026-11-19", booked=False)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [held])

    booked = _same_merchant_purchase("b18", "2026-11-18", booked=True)
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status, row.external_id) for row in rows) == [
        (date(2026, 11, 18), "posted", _eb_txn(booked).external_id),
        (date(2026, 11, 19), "pending", _eb_txn(held, "pending").external_id),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("later_first", [False, True], ids=["18th-stored-first", "19th-stored-first"])
async def test_sync_connection_enable_banking_dated_purchases_keep_their_notes(
    session: AsyncSession, test_user, test_workspace, monkeypatch, later_first,
):
    """Review on #1868: when both purchases book in one fetch, the 18th
    first, each takes the row of its own hold and keeps its notes."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 21),
    )
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    await _hold_two_same_merchant_purchases(
        session, conn, account_id, test_workspace.id, test_user.id,
        later_first=later_first,
    )

    booked = [
        _same_merchant_purchase("b18", "2026-11-18", booked=True),
        _same_merchant_purchase("b19", "2026-11-19", booked=True),
    ]
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch(booked, []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.notes, row.external_id) for row in rows) == [
        ("held 18", _eb_txn(booked[0]).external_id),
        ("held 19", _eb_txn(booked[1]).external_id),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("value_date", ["0001-01-01", "1970-01-01"])
async def test_sync_connection_enable_banking_ignores_a_placeholder_value_date(
    session: AsyncSession, test_user, test_workspace, value_date,
):
    """Review on #1868: an impossible value date neither wins over the booking
    date nor stops the sync; the entry lands on its booking date."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    raw = {
        **_paypal_payload("7PY00000AA0000001", "2026-11-09", booked=True),
        "transaction_date": None,
        "booking_date": "2026-11-09",
        "value_date": value_date,
    }
    await _sync_eb(session, conn, test_workspace.id, test_user.id, [_eb_txn(raw)])

    rows = await _account_rows(session, account_id)
    assert [row.date for row in rows] == [date(2026, 11, 9)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hold_value_date", "claimed"),
    [("2026-11-04", True), ("2026-11-06", False)],
    ids=["held-before-charge", "held-after-charge"],
)
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_charge_claims_hold_stored_with_booking_date(
    session: AsyncSession, test_user, test_workspace, hold_value_date, claimed,
):
    """#664: a hold stored while the booking date came first keeps that date,
    which can be later than the charge now dated by its value date. Its
    payload date decides instead: a hold held on or before the charge is
    claimed, one held after it is not."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = {
        **_paypal_payload("1HD00000AA0000001", "2026-11-04", booked=False),
        "transaction_date": None,
        "booking_date": "2026-11-06",
        "value_date": hold_value_date,
    }
    charge = {
        **_paypal_payload("7PY00000AA0000001", "2026-11-04", booked=True),
        "transaction_date": None,
        "booking_date": "2026-11-07",
        "value_date": "2026-11-05",
    }
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])
    (held,) = await _account_rows(session, account_id)
    # The row was dated the way the provider read the payload before #664.
    held.date = date(2026, 11, 6)
    await session.commit()
    held_id = held.id

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    if claimed:
        assert [(row.id, row.status) for row in rows] == [(held_id, "posted")]
    else:
        assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hold_fields",
    [
        {"creditor": "PARCEL LOGISTICS", "debtor": "EXAMPLE TRADING SL"},
        {"amount": "4.38"},
        {"currency": "USD"},
        {"ignored": True},
    ],
    ids=["other-merchant", "other-amount", "other-currency", "ignored"],
)
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_charge_leaves_other_hold_alone(
    session: AsyncSession, test_user, test_workspace, hold_fields,
):
    """A hold that names another merchant, or is for another amount or
    currency, is another purchase. The account holder named as the debtor of
    both is not a merchant they share. A hold the user ignored stays ignored,
    so the charge never inherits the flag and drops out of the totals."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    fields = dict(hold_fields)
    ignored = fields.pop("ignored", False)
    debtor = fields.pop("debtor", None)
    hold = _paypal_payload(
        "1HD00000AA0000001", "2026-11-04", booked=False, debtor=debtor, **fields,
    )
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True, debtor=debtor)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])
    if ignored:
        (held,) = await _account_rows(session, account_id)
        held.is_ignored = True
        await session.commit()

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status, row.is_ignored) for row in rows) == [
        (date(2026, 11, 4), "pending", ignored),
        (date(2026, 11, 5), "posted", False),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hold_fields", "charge_fields", "claimed"),
    [
        (
            {"creditor": "PARCEL LOGISTICS", "additional_information": "VISA DEBIT PURCHASE"},
            {"additional_information": "VISA DEBIT PURCHASE"},
            False,
        ),
        (
            {"creditor": "PARCEL LOGISTICS", "remittance": ["CARD PURCHASE"]},
            {"remittance": ["CARD PURCHASE"]},
            False,
        ),
        ({"remittance": ["ORDER 5531"]}, {"remittance": ["ORDER 7720"]}, False),
        ({"creditor": None, "remittance": ["MERCADO CENTRAL"]}, {}, False),
        (
            {"creditor": None, "remittance": ["MERCADO CENTRAL MADRID"]},
            {"creditor": None, "remittance": ["MERCADO CENTRAL MADRID"]},
            True,
        ),
        ({}, {"remittance": ["PAYPAL *MERCADO CENTRAL"]}, True),
    ],
    ids=[
        "same-additional-information",
        "same-remittance-other-counterparty",
        "same-counterparty-other-remittance",
        "merchant-in-other-fields",
        "remittance-only",
        "remittance-on-charge-only",
    ],
)
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_hold_claim_compares_like_fields(
    session: AsyncSession, test_user, test_workspace, hold_fields, charge_fields, claimed,
):
    """The merchant check compares each field only with the same field on
    the other entry. A counterparty both entries name has to match, and so
    does remittance text both carry. Text both carry in
    `additional_information`, often the kind of entry, never pairs two
    purchases, and neither does a name that appears in different fields on
    the two entries. A field only one entry carries is not compared."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", "2026-11-04", booked=False, **hold_fields)
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True, **charge_fields)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    if claimed:
        assert [(row.date, row.status) for row in rows] == [(date(2026, 11, 4), "posted")]
    else:
        assert sorted((row.date, row.status) for row in rows) == [
            (date(2026, 11, 4), "pending"),
            (date(2026, 11, 5), "posted"),
        ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_hold_claim_is_enable_banking_only(
    session: AsyncSession, test_user, test_workspace,
):
    """Only an Enable Banking connection claims holds. The same entries
    synced through another provider leave the hold next to the charge, as
    before."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    conn.provider = "pluggy"
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", "2026-11-04", booked=False)
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 11, 4), "pending"),
        (date(2026, 11, 5), "posted"),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_paypal_week")
async def test_sync_connection_enable_banking_claimed_hold_rekeys_by_booked_date(
    session: AsyncSession, test_user, test_workspace,
):
    """A hold claimed by a charge booked five days later keeps the hold's
    date. When a later fetch changes the charge's payload, and so its id, the
    row is re-keyed by the booked date it stores, instead of the charge
    landing a second time."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _paypal_payload("1HD00000AA0000001", "2026-10-31", booked=False)
    charge = _paypal_payload("7PY00000AA0000001", "2026-11-05", booked=True)
    await _sync_paypal_holds(session, conn, test_workspace.id, test_user.id, [hold])
    (held,) = await _account_rows(session, account_id)
    held_id = held.id
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    enriched = _paypal_payload(
        "7PY00000AA0000001", "2026-11-05", booked=True,
        remittance=["PAYPAL *MERCADO CENTRAL"],
    )
    assert _eb_txn(enriched).external_id != _eb_txn(charge).external_id
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([enriched], []),
    )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.date, row.external_id) for row in rows] == [
        (held_id, date(2026, 10, 31), _eb_txn(enriched).external_id),
    ]


def _blank_hold_payload(transaction_date: str, amount: str = "12.50") -> dict:
    """A pending card purchase as a Finnish bank lists it through Enable
    Banking: the amount, the direction and the purchase date, and nothing
    else, so it names no merchant (#1232)."""
    return {
        "status": "PDNG",
        "transaction_amount": {"amount": amount, "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "transaction_date": transaction_date,
        "bank_transaction_code": {"description": None, "code": None, "sub_code": None},
    }


def _dated_charge_payload(
    booked_on: str,
    reference: str | None,
    *,
    amount: str = "12.50",
    entry_ref: str = "261023000000XX0000",
    merchant: str = "Example Restaurant",
) -> dict:
    """The booked entry for a blank hold: its own reference, booked a day or
    more later, with the merchant, and a reference number that starts with
    the purchase date as YYMMDD."""
    remittance = [reference, "HELSINKI"] if reference else ["HELSINKI"]
    payload = {
        "status": "BOOK",
        "transaction_amount": {"amount": amount, "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "entry_reference": entry_ref,
        "transaction_date": booked_on,
        "booking_date": booked_on,
        "value_date": booked_on,
        "remittance_information": remittance,
        "creditor": {"name": merchant},
        "bank_transaction_code": {"description": "<Cardpurchase>"},
    }
    if reference:
        payload["reference_number"] = reference
    return payload


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_charge_claims_blank_hold(
    session: AsyncSession, test_user, test_workspace,
):
    """The reporter's purchase: a pending entry with only the amount and the
    date lands as "Transaction" with no payee. Once it leaves the feed, the
    booked entry takes over that row instead of landing next to it: the row
    keeps the purchase date, turns posted, and gets the merchant as its
    description and payee, linked like a row inserted with it (#1232)."""
    from app.models.payee import Payee

    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _blank_hold_payload("2026-10-22")
    charge = _dated_charge_payload("2026-10-23", "261022000000")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    (held,) = await _account_rows(session, account_id)
    held_id = held.id
    assert (held.description, held.payee or None, held.status) == (
        "Transaction", None, "pending",
    )

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    (row,) = await _account_rows(session, account_id)
    assert (row.id, row.date, row.status, row.external_id) == (
        held_id, date(2026, 10, 22), "posted", _eb_txn(charge).external_id,
    )
    assert row.description == _eb_txn(charge).description
    assert row.payee == "Example Restaurant"
    payee = (
        await session.execute(select(Payee).where(Payee.id == row.payee_id))
    ).scalar_one()
    assert payee.name == "Example Restaurant"

    # The next sync finds the claimed row by its new id.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )
    assert [r.id for r in await _account_rows(session, account_id)] == [held_id]


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_blank_hold_keeps_user_edits(
    session: AsyncSession, test_user, test_workspace,
):
    """A blank hold the user already described, categorized and annotated
    keeps all of it when the booked entry takes it over."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Dining", icon="utensils", color="#000000",
    )
    session.add(category)
    await session.commit()
    category_id = category.id
    hold = _blank_hold_payload("2026-10-22")
    charge = _dated_charge_payload("2026-10-23", "261022000000")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    (held,) = await _account_rows(session, account_id)
    held.description = "Lunch with Ana"
    held.category_id = category_id
    held.notes = "split later"
    await session.commit()

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    (row,) = await _account_rows(session, account_id)
    assert (row.status, row.description, row.category_id, row.notes) == (
        "posted", "Lunch with Ana", category_id, "split later",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hold_dates", "reference", "claimed_date"),
    [
        (["2026-10-24", "2026-10-25"], "261024000000", date(2026, 10, 24)),
        (["2026-10-24", "2026-10-25"], "261025000000", date(2026, 10, 25)),
        (["2026-10-24", "2026-10-25"], None, None),
        (["2026-10-24"], None, date(2026, 10, 24)),
        (["2026-10-24"], "261023000000", None),
        (["2026-10-24"], "261099000000", date(2026, 10, 24)),
    ],
    ids=[
        "prefix-picks-saturday",
        "prefix-picks-sunday",
        "two-blank-holds-no-prefix",
        "one-blank-hold-no-prefix",
        "prefix-of-another-day",
        "prefix-not-a-date",
    ],
)
async def test_sync_connection_enable_banking_blank_hold_by_purchase_date(
    session: AsyncSession, test_user, test_workspace, hold_dates, reference, claimed_date,
):
    """Two blank holds of the same amount, on Saturday and on Sunday, both
    gone from the feed: the purchase date at the start of the charge's
    reference picks the hold it settles. Without that date the two are
    ambiguous and neither is claimed; a single blank hold is. A reference
    dated another day leaves the hold alone, and six digits that are no date
    are not read as one."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    holds = [_blank_hold_payload(day) for day in hold_dates]
    charge = _dated_charge_payload("2026-10-26", reference)
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], holds))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    pending = sorted(row.date for row in rows if row.status == "pending")
    posted = sorted(row.date for row in rows if row.status == "posted")
    if claimed_date is None:
        assert pending == [date.fromisoformat(day) for day in hold_dates]
        assert posted == [date(2026, 10, 26)]
    else:
        assert posted == [claimed_date]
        assert pending == [
            date.fromisoformat(day) for day in hold_dates
            if date.fromisoformat(day) != claimed_date
        ]


@pytest.mark.asyncio
async def test_sync_connection_enable_banking_blank_hold_waits_for_the_dated_charge(
    session: AsyncSession, test_user, test_workspace,
):
    """Two charges of one fetch can settle the same blank hold. The one whose
    reference names the hold's date settles it, whichever the feed lists
    first: an undated charge listed before the dated one must not take the
    hold and leave the dated charge beside it with the user's edits on the
    wrong row."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _blank_hold_payload("2026-10-22")
    undated = _dated_charge_payload(
        "2026-10-23", None, entry_ref="261023000000YY0000", merchant="Unknown Cafe",
    )
    dated = _dated_charge_payload("2026-10-23", "261022000000")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([undated, dated], []),
    )

    rows = await _account_rows(session, account_id)
    claimed = [row for row in rows if row.date == date(2026, 10, 22)]
    assert len(claimed) == 1
    assert (claimed[0].status, claimed[0].payee) == ("posted", "Example Restaurant")
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 10, 22), "posted"),
        (date(2026, 10, 23), "posted"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hold",
    [
        _paypal_payload("1HD00000AA0000001", "2026-10-22", booked=False, amount="12.50"),
        _blank_hold_payload("2026-10-22", amount="12.40"),
    ],
    ids=["hold-names-another-merchant", "other-amount"],
)
async def test_sync_connection_enable_banking_charge_leaves_non_blank_hold_alone(
    session: AsyncSession, test_user, test_workspace, hold,
):
    """Only a hold that names no merchant falls back to the blank-hold
    match: one that names another merchant is another purchase, and so is
    a blank hold for another amount."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    charge = _dated_charge_payload("2026-10-23", "261022000000")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], []),
    )

    rows = await _account_rows(session, account_id)
    assert sorted((row.date, row.status) for row in rows) == [
        (date(2026, 10, 22), "pending"),
        (date(2026, 10, 23), "posted"),
    ]


def _stamped_hold_payload(stamped: str, short: str, amount: str) -> dict:
    """A pending card purchase as Bank Norwegian (NO) returns it through
    Enable Banking: no reference ("0"), an empty creditor, and a remittance
    text that opens with the authorisation's month-day and time, then
    repeats the merchant, often cut at 15 characters."""
    return {
        "entry_reference": "0",
        "status": "PDNG",
        "bank_transaction_code": {"code": "Reservert", "sub_code": None, "description": None},
        "transaction_amount": {"currency": "NOK", "amount": amount},
        "credit_debit_indicator": "DBIT",
        "creditor": {"name": ""},
        "booking_date": None,
        "value_date": None,
        "transaction_date": "2026-09-14",
        "remittance_information": [stamped, short],
    }


def _stamped_charge_payload(ref: str, creditor: str, text: str, amount: str) -> dict:
    """The booked entry that settles `_stamped_hold_payload`: its own
    reference, the merchant as creditor, no stamp, booked the next day on
    the same transaction date."""
    return {
        "entry_reference": ref,
        "status": "BOOK",
        "bank_transaction_code": {"code": "Kjøp", "sub_code": None, "description": None},
        "transaction_amount": {"currency": "NOK", "amount": amount},
        "credit_debit_indicator": "DBIT",
        "creditor": {"name": creditor},
        "booking_date": "2026-09-15",
        "value_date": None,
        "transaction_date": "2026-09-14",
        "remittance_information": [text],
    }


@pytest.fixture
def _stamped_hold_week(monkeypatch):
    """Sync two days after the purchase, so no hold is old enough to count
    as cancelled."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 9, 16),
    )


_STAMPED_HOLDS = {
    "stamp": (
        ["09-14 12:30:34 Vipps*Alpha nettbutikk Oslo NO", "Vipps*Alpha nettbutikk"],
        ("Vipps*Alpha nettbutikk", "Vipps*Alpha nettbutikk Oslo NO"),
    ),
    "cut-name": (
        ["09-14 18:02:57 BRYGGEN PARKE BERGEN NO", "BRYGGEN PARKE"],
        ("BRYGGEN PARKERINGSSELSK", "BRYGGEN PARKERINGSSELSK BERGEN NO"),
    ),
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stamped_hold_week")
@pytest.mark.parametrize("hold_listed", [True, False], ids=["hold-listed", "hold-gone"])
@pytest.mark.parametrize("case", list(_STAMPED_HOLDS))
async def test_sync_connection_enable_banking_charge_settles_a_stamped_hold(
    session: AsyncSession, test_user, test_workspace, case, hold_listed,
):
    """#2388: a card hold whose text opens with its authorisation stamp, and
    may cut the merchant's name short, stayed pending next to the booked
    charge, as both rows counted. Its charge comes on the same transaction
    date, so it takes over the hold's row, whether or not the bank still
    lists the hold, and a hold still listed folds into it on later syncs."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    remittance, (creditor, text) = _STAMPED_HOLDS[case]
    hold = _stamped_hold_payload(*remittance, amount="73.60")
    charge = _stamped_charge_payload("3791827276", creditor, text, amount="73.60")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    [held] = await _account_rows(session, account_id)
    held_id = held.id

    for _ in range(2):
        await _sync_eb(
            session, conn, test_workspace.id, test_user.id,
            await _eb_fetch([charge], [hold] if hold_listed else []),
        )

    rows = await _account_rows(session, account_id)
    assert [(row.id, row.status, row.external_id) for row in rows] == [
        (held_id, "posted", _eb_txn(charge).external_id),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stamped_hold_week")
@pytest.mark.parametrize(
    ("remittance", "creditor", "text"),
    [
        (
            ["09-14 12:30:34 ALPHA KAFE OSLO NO", "ALPHA KAFE"],
            "BETA BAKERI", "BETA BAKERI OSLO NO",
        ),
        # A word shorter than five letters is not taken for a cut name.
        (
            ["09-14 12:30:34 SHOP OSLO NO", "SHOP"],
            "SHOPPING", "SHOPPING OSLO NO",
        ),
    ],
    ids=["other-merchant", "short-word"],
)
async def test_sync_connection_enable_banking_stamped_hold_keeps_other_merchant_apart(
    session: AsyncSession, test_user, test_workspace, remittance, creditor, text,
):
    """Leaving out the stamp and reading a cut name does not loosen the
    match: a charge from another merchant for the same amount on the same
    day stays its own row next to the hold."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _stamped_hold_payload(*remittance, amount="73.60")
    charge = _stamped_charge_payload("3791827276", creditor, text, amount="73.60")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], [hold]),
    )

    rows = await _account_rows(session, account_id)
    assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stamped_hold_week")
@pytest.mark.parametrize(
    ("held", "booked"),
    [
        (("ALPHA SHOP", "ALPHA SHOP", "ALPHA SHOP"), ("ALPHABET SHOP", "ALPHABET SHOP")),
        (
            ("ALPHA SHOP", "09-14 12:30:34 CARD PAYMENT", "CARD PAYMENT"),
            ("BETA SHOP", "CARD PAYMENT"),
        ),
    ],
    ids=["cut-name", "same-text"],
)
async def test_sync_connection_enable_banking_named_parties_are_not_read_as_cut(
    session: AsyncSession, test_user, test_workspace, held, booked,
):
    """A bank that names the creditor on both entries and names two parties
    has two purchases: a hold from ALPHA SHOP is not settled by a charge
    from ALPHABET SHOP (though ALPHA could be a cut ALPHABET), nor by one
    from BETA SHOP whose text reads the same once the stamp is left out."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    (held_party, held_text, held_short), (booked_party, booked_text) = held, booked
    hold = {
        **_stamped_hold_payload(held_text, held_short, "73.60"),
        "creditor": {"name": held_party},
    }
    charge = _stamped_charge_payload("3791827276", booked_party, booked_text, "73.60")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))

    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([charge], [hold]),
    )

    rows = await _account_rows(session, account_id)
    assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
async def test_simplefin_rekey_respects_institution_and_closed_account(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN")
    conn.provider = "simplefin"
    bank_a = Institution(
        connection_id=conn.id, external_id="bank-a", name="Bank A"
    )
    bank_b = Institution(
        connection_id=conn.id, external_id="bank-b", name="Bank B"
    )
    session.add_all([bank_a, bank_b])
    await session.flush()
    closed_bank_a = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        institution_id=bank_a.id,
        external_id="old-bank-a",
        name="Checking",
        type="checking",
        balance=Decimal("10"),
        currency="USD",
        is_closed=True,
    )
    customized_bank_b = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        institution_id=bank_b.id,
        external_id="old-bank-b",
        name="Checking",
        display_name="My Bank B",
        type="checking",
        balance=Decimal("20"),
        currency="USD",
    )
    session.add_all([closed_bank_a, customized_bank_b])
    await session.flush()

    matched = await _find_existing_connected_account(
        session,
        conn,
        AccountData(
            external_id="new-bank-a",
            name="Checking",
            type="checking",
            balance=Decimal("10"),
            currency="USD",
            institution_external_id="bank-a",
            institution_name="Bank A",
        ),
        bank_a,
        {"new-bank-a"},
    )

    assert matched is closed_bank_a
    assert closed_bank_a.external_id == "new-bank-a"
    assert customized_bank_b.external_id == "old-bank-b"


@pytest.mark.asyncio
async def test_find_existing_connected_account_refuses_ambiguous_masked_number(
    session: AsyncSession, test_user, test_workspace,
):
    """A shared last-4 must never merge two different accounts.

    Four digits collide (two accounts at one bank can both end 5531). When more
    than one legacy row matches we refuse to guess: a duplicate is recoverable,
    but transactions attached to the wrong account are not.
    """
    conn = await _make_connection(session, test_user.id, "AmbiguousBank")
    for suffix in ("a", "b"):
        session.add(Account(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn.id,
            external_id=f"old-{suffix}",
            masked_number="5531",
            name=f"Cuenta {suffix}",
            type="checking",
            balance=Decimal("0"),
            currency="EUR",
        ))
    await session.flush()

    matched = await _find_existing_connected_account(
        session,
        conn,
        AccountData(
            external_id="new-uid",
            name="Cuenta a",
            type="checking",
            balance=Decimal("0"),
            currency="EUR",
            masked_number="5531",
        ),
        None,
        {"new-uid"},
    )

    assert matched is None


@pytest.mark.asyncio
async def test_find_existing_connected_account_does_not_rebind_a_claimed_stable_external_id(
    session: AsyncSession, test_user, test_workspace,
):
    """A stable id already claimed in this run must not be adopted twice.

    Enable Banking does not guarantee `identification_hash` is unique. If two
    incoming accounts carry the same hash, the first can claim a row by
    external_id and the second would then rebind that same row, storing both
    transaction feeds against one account.id.
    """
    conn = await _make_connection(session, test_user.id, "SharedHashBank")
    claimed = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="uid-b1",
        stable_external_id="hash-shared",
        name="A",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(claimed)
    await session.flush()

    matched = await _find_existing_connected_account(
        session,
        conn,
        AccountData(
            external_id="uid-b2",
            name="B",
            type="checking",
            balance=Decimal("0"),
            currency="EUR",
            stable_external_id="hash-shared",
        ),
        None,
        {"uid-b1", "uid-b2"},
    )

    assert matched is None


@pytest.mark.asyncio
async def test_find_existing_connected_account_masked_fallback_skips_rows_with_a_stable_external_id(
    session: AsyncSession, test_user, test_workspace,
):
    """The masked fallback is for legacy rows only, never for identified ones.

    When a persisted account's details request is skipped (partial provider
    failure) and a *different* account surfaces with the same masked number and
    currency, the fallback would rebind the skipped row and overwrite its stable
    id, mixing two account histories. Rows that already carry a stable id are
    identified, so they must be out of scope for the fallback.
    """
    conn = await _make_connection(session, test_user.id, "MaskedBank")
    identified = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="old-uid",
        stable_external_id="hash-old",
        masked_number="5531",
        name="Cuenta vieja",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(identified)
    await session.flush()

    matched = await _find_existing_connected_account(
        session,
        conn,
        AccountData(
            external_id="new-uid",
            name="Cuenta nueva",
            type="checking",
            balance=Decimal("0"),
            currency="EUR",
            masked_number="5531",
            stable_external_id="hash-new",
        ),
        None,
        {"new-uid"},
    )

    assert matched is None


@pytest.mark.asyncio
async def test_simplefin_rekey_reserves_ids_from_later_accounts(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN")
    conn.provider = "simplefin"
    later_account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="later-account-id",
        name="Checking",
        type="checking",
        balance=Decimal("10"),
        currency="USD",
    )
    session.add(later_account)
    await session.flush()

    matched = await _find_existing_connected_account(
        session,
        conn,
        AccountData(
            external_id="new-account-id",
            name="Checking",
            type="checking",
            balance=Decimal("10"),
            currency="USD",
        ),
        None,
        {"new-account-id", "later-account-id"},
    )

    assert matched is None
    assert later_account.external_id == "later-account-id"


@pytest.mark.asyncio
async def test_sync_connection_simplefin_keeps_account_ids_reserved_across_accounts(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN")
    conn.provider = "simplefin"
    savings = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="sav",
        name="Savings",
        type="savings",
        balance=Decimal("100"),
        currency="USD",
    )
    later_checking = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="later",
        name="Checking",
        type="checking",
        balance=Decimal("50"),
        currency="USD",
    )
    session.add_all([savings, later_checking])
    await session.commit()

    def _account(external_id: str, name: str, type_: str) -> AccountData:
        return AccountData(
            external_id=external_id, name=name, type=type_,
            balance=Decimal("10"), currency="USD",
        )

    txns_by_account = {
        "sav": [TransactionData(
            external_id="sav-tx", description="INTEREST",
            amount=Decimal("1"), date=date(2026, 6, 1), type="credit",
            currency="USD",
        )],
        "new-b": [TransactionData(
            external_id="b-tx", description="BAKERY",
            amount=Decimal("7"), date=date(2026, 6, 2), type="debit",
            currency="USD",
        )],
        "later": [TransactionData(
            external_id="later-tx", description="BOOKSHOP",
            amount=Decimal("12"), date=date(2026, 6, 3), type="debit",
            currency="USD",
        )],
    }

    async def _get_transactions(_credentials, account_external_id, *_args, **_kwargs):
        return txns_by_account[account_external_id]

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        _account("sav", "Savings", "savings"),
        _account("new-b", "Checking", "checking"),
        _account("later", "Checking", "checking"),
    ])
    mock_provider.get_transactions = AsyncMock(side_effect=_get_transactions)

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    accounts = (await session.execute(
        select(Account).where(Account.connection_id == conn.id)
    )).scalars().all()
    assert len(accounts) == 3
    assert {account.external_id for account in accounts} == {"sav", "new-b", "later"}
    new_b = next(account for account in accounts if account.external_id == "new-b")
    assert new_b.id not in {savings.id, later_checking.id}

    await session.refresh(later_checking)
    assert later_checking.external_id == "later"
    later_txs = (await session.execute(
        select(Transaction.external_id).where(
            Transaction.account_id == later_checking.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert later_txs == ["later-tx"]
    b_tx_account_id = (await session.execute(
        select(Transaction.account_id).where(Transaction.external_id == "b-tx")
    )).scalar_one()
    assert b_tx_account_id == new_b.id


@pytest.mark.asyncio
async def test_simplefin_rekey_refuses_same_institution_ambiguity(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN")
    conn.provider = "simplefin"
    institution = Institution(
        connection_id=conn.id, external_id="bank-a", name="Bank A"
    )
    session.add(institution)
    await session.flush()
    accounts = [
        Account(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn.id,
            institution_id=institution.id,
            external_id=f"old-{index}",
            name="Checking",
            type="checking",
            balance=Decimal("10"),
            currency="USD",
        )
        for index in range(2)
    ]
    session.add_all(accounts)
    await session.flush()

    matched = await _find_existing_connected_account(
        session,
        conn,
        AccountData(
            external_id="rotated-id",
            name="Checking",
            type="checking",
            balance=Decimal("10"),
            currency="USD",
            institution_external_id="bank-a",
            institution_name="Bank A",
        ),
        institution,
        {"rotated-id"},
    )

    assert matched is None
    assert {account.external_id for account in accounts} == {"old-0", "old-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "feed", "expected", "expected_count"),
    [
        pytest.param(
            [("c1", "Example Bank", "acct-old")],
            [("c2", "Example Bank", "acct-new")],
            [("acct-new", "c2")],
            1,
            id="relinked-bank-rekeys-account",
        ),
        pytest.param(
            [("c1", "Example Bank", "acct-old")],
            [("c2", "Other Bank", "acct-new")],
            [("acct-old", "c1")],
            2,
            id="different-bank-does-not-rekey",
        ),
        pytest.param(
            [("c1", "Example Bank", "acct-1"), ("c2", "Example Bank", "acct-2")],
            [("c3", "Example Bank", "acct-new"), ("c2", "Example Bank", "acct-2")],
            [("acct-new", "c3"), ("acct-2", "c2")],
            2,
            id="same-named-banks-do-not-cross-merge",
        ),
    ],
)
async def test_sync_simplefin_rekeys_account_of_relinked_bank(
    session: AsyncSession, test_user, test_workspace,
    existing, feed, expected, expected_count,
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN")
    conn.provider = "simplefin"
    accounts = []
    for index, (conn_id, bank_name, external_id) in enumerate(existing):
        institution = Institution(
            connection_id=conn.id, external_id=conn_id, name=bank_name
        )
        session.add(institution)
        await session.flush()
        accounts.append(Account(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn.id,
            institution_id=institution.id,
            external_id=external_id,
            name="Savings (1234)",
            display_name=f"My savings {index}",
            type="savings",
            balance=Decimal("100.00"),
            currency="USD",
        ))
    session.add_all(accounts)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id=external_id,
            name="Savings (1234)",
            type="checking",
            balance=Decimal("100.00"),
            currency="USD",
            institution_external_id=conn_id,
            institution_name=bank_name,
        )
        for conn_id, bank_name, external_id in feed
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    synced = (await session.execute(
        select(Account).where(Account.connection_id == conn.id)
    )).scalars().all()
    assert len(synced) == expected_count
    for index, (account, (external_id, conn_id)) in enumerate(
        zip(accounts, expected, strict=True)
    ):
        await session.refresh(account)
        institution = await session.get(Institution, account.institution_id)
        assert institution is not None
        assert (account.external_id, institution.external_id) == (external_id, conn_id)
        assert account.display_name == f"My savings {index}"
        assert account.type == "savings"


@pytest.mark.asyncio
async def test_sync_simplefin_second_login_does_not_adopt_an_absent_account(
    session: AsyncSession, test_user, test_workspace,
):
    """A same-named bank that arrives while the old one is still in the pull is
    a second login, not a re-link.

    SimpleFIN gives no account number, and two logins at one bank carry the
    same institution name, so the only thing separating the two situations is
    whether the old conn_id is still being served. Here it is: c1 still sends
    its checking account. The savings row is missing only because that one
    sub-connection is erroring, which is routine. Adopting it for c2 would
    point the user's row, the name they gave it and its whole history at a
    different login's feed.
    """
    conn = await _make_connection(session, test_user.id, "SimpleFIN")
    conn.provider = "simplefin"
    institution = Institution(
        connection_id=conn.id, external_id="c1", name="Example Bank"
    )
    session.add(institution)
    await session.flush()
    savings = Account(
        user_id=test_user.id, workspace_id=test_workspace.id, connection_id=conn.id,
        institution_id=institution.id, external_id="acct-old", name="Savings (1234)",
        display_name="My personal savings", type="savings",
        balance=Decimal("100.00"), currency="USD",
    )
    checking = Account(
        user_id=test_user.id, workspace_id=test_workspace.id, connection_id=conn.id,
        institution_id=institution.id, external_id="acct-c1-checking",
        name="Checking (9999)", type="checking",
        balance=Decimal("50.00"), currency="USD",
    )
    session.add_all([savings, checking])
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="acct-c1-checking", name="Checking (9999)", type="checking",
            balance=Decimal("50.00"), currency="USD",
            institution_external_id="c1", institution_name="Example Bank",
        ),
        AccountData(
            external_id="acct-new", name="Savings (1234)", type="checking",
            balance=Decimal("7777.00"), currency="USD",
            institution_external_id="c2", institution_name="Example Bank",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(savings)
    assert savings.external_id == "acct-old"
    assert savings.display_name == "My personal savings"
    assert savings.balance == Decimal("100.00")
    accounts = (await session.execute(
        select(Account).where(Account.connection_id == conn.id)
    )).scalars().all()
    assert len(accounts) == 3
    adopted = next(a for a in accounts if a.external_id == "acct-new")
    adopted_institution = await session.get(Institution, adopted.institution_id)
    assert adopted_institution is not None
    assert adopted_institution.external_id == "c2"


@pytest.mark.asyncio
async def test_sync_upserts_matching_csv_import_without_overwriting_user_fields(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "Imported History Bank")
    account_id = uuid.uuid4()
    category_id = uuid.uuid4()
    import_log_id = uuid.uuid4()
    imported_id = uuid.uuid4()
    second_imported_id = uuid.uuid4()
    category = Category(
        id=category_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Already Categorized",
        icon="tag",
        color="#000000",
        is_system=False,
    )
    account = Account(
        id=account_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="import-acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("-42.00"),
        currency="BRL",
    )
    import_log = ImportLog(
        id=import_log_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        filename="history.csv",
        format="csv",
        transaction_count=2,
        total_debit=Decimal("42.00"),
    )
    imported = Transaction(
        id=imported_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        external_id="csv-row-1",
        description="Spotify",
        amount=Decimal("42.00"),
        date=date(2026, 6, 21),
        type="debit",
        currency="BRL",
        source="import",
        import_id=import_log_id,
        category_id=category_id,
    )
    second_imported = Transaction(
        id=second_imported_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        external_id="csv-row-2",
        description="Spotify",
        amount=Decimal("42.00"),
        date=date(2026, 6, 21),
        type="debit",
        currency="BRL",
        source="import",
        import_id=import_log_id,
        category_id=category_id,
    )
    session.add_all([category, account, import_log, imported, second_imported])
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="import-acc-1",
            name="Checking",
            type="checking",
            balance=Decimal("-42.00"),
            currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="provider-tx-1",
            description="SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            amount=Decimal("42.00"),
            date=date(2026, 6, 20),
            type="debit",
            currency="BRL",
            payee="Spotify",
            raw_data={
                "posted": 1781913600,
                "description": "SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            },
        ),
        TransactionData(
            external_id="provider-tx-2",
            description="SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            amount=Decimal("42.00"),
            date=date(2026, 6, 20),
            type="debit",
            currency="BRL",
            payee="Spotify",
            raw_data={
                "posted": 1781913600,
                "description": "SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            },
        ),
        TransactionData(
            external_id="provider-tx-3",
            description="SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            amount=Decimal("42.00"),
            date=date(2026, 6, 20),
            type="debit",
            currency="BRL",
            payee="Spotify",
            raw_data={
                "posted": 1781913600,
                "description": "SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            },
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock) as apply_rules:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source != "opening_balance",
        )
    )).scalars().all()
    assert len(rows) == 3
    claimed_rows = [
        row for row in rows if row.id in {imported_id, second_imported_id}
    ]
    assert len(claimed_rows) == 2
    assert {row.external_id for row in claimed_rows} == {
        "provider-tx-1", "provider-tx-2",
    }
    assert all(row.source == "import" for row in claimed_rows)
    assert all(row.import_id is None for row in claimed_rows)
    assert all(row.category_id == category_id for row in claimed_rows)
    assert all(row.description == "Spotify" for row in claimed_rows)
    assert all(row.date == date(2026, 6, 21) for row in claimed_rows)
    assert all(row.payee == "Spotify" for row in claimed_rows)
    assert {row.external_id for row in rows} == {
        "provider-tx-1", "provider-tx-2", "provider-tx-3",
    }
    assert apply_rules.await_count == 1

    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="provider-tx-4",
            description="SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            amount=Decimal("42.00"),
            date=date(2026, 6, 20),
            type="debit",
            currency="BRL",
            payee="Spotify",
            raw_data={
                "posted": 1781913600,
                "description": "SPOTIFY USA 45 W. 18TH STREET NEW YORK",
            },
        ),
        *mock_provider.get_transactions.return_value[1:],
    ])
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rekeyed_rows = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source != "opening_balance",
        )
    )).scalars().all()
    assert len(rekeyed_rows) == 3
    assert {row.external_id for row in rekeyed_rows} == {
        "provider-tx-4", "provider-tx-2", "provider-tx-3",
    }


@pytest.mark.asyncio
async def test_sync_connection_opening_balance_ignores_removed_phantom(
    session: AsyncSession, test_user, test_workspace
):
    """A re-keyed twin of a transfer-paired row is inserted and then removed as a
    phantom in the same sync. The opening balance must not keep its amount.
    """
    conn = await _make_connection(session, test_user.id, "Rekey Bank")

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="rekey-acc-1", name="Checking",
        type="checking", balance=Decimal("1000"), currency="NOK",
    )
    session.add(account)
    await session.flush()
    account_id = account.id

    payment_day = date.today()
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account_id, external_id="card-payment-old-key",
        description="Card payment", amount=Decimal("700.00"),
        date=payment_day, type="debit", status="posted", source="sync",
        currency="NOK", transfer_pair_id=uuid.uuid4(),
        created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="rekey-acc-1", name="Checking", type="checking",
            balance=Decimal("1000"), currency="NOK",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="card-payment-new-key", description="Card payment",
            amount=Decimal("700.00"), date=payment_day, type="debit",
            currency="NOK", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider),          patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),          patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),          patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(Transaction.account_id == account_id)
    )).scalars().all()
    synced = [row for row in rows if row.source != "opening_balance"]
    assert [row.external_id for row in synced] == ["card-payment-old-key"]

    signed_total = sum(
        row.amount if row.type == "credit" else -row.amount for row in rows
    )
    assert signed_total == Decimal("1000")


@pytest.mark.asyncio
async def test_phantom_cleanup_leaves_a_closed_accounts_opening_balance_alone(
    session: AsyncSession, test_user, test_workspace
):
    """The sync skips balance reconciliation for a closed account, so removing a
    phantom from one must not write an opening balance to it either.
    """
    conn = await _make_connection(session, test_user.id, "Closed Bank")

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="closed-acc-1", name="Old checking",
        type="checking", balance=Decimal("1000"), currency="NOK", is_closed=True,
    )
    session.add(account)
    await session.flush()
    account_id = account.id

    payment_day = date.today()
    for external_id, pair in (("paired", uuid.uuid4()), ("phantom", None)):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account_id, external_id=external_id,
            description="Card payment", amount=Decimal("700.00"),
            date=payment_day, type="debit", status="posted", source="sync",
            currency="NOK", transfer_pair_id=pair,
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="closed-acc-1", name="Old checking", type="checking",
            balance=Decimal("1000"), currency="NOK",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider),          patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),          patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),          patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(Transaction.account_id == account_id)
    )).scalars().all()
    assert [row.external_id for row in rows] == ["paired"]


@pytest.mark.asyncio
async def test_phantom_cleanup_keeps_a_same_day_repeat_the_provider_still_returns(
    session: AsyncSession, test_user, test_workspace
):
    """Two real same-day transfers of the same amount, only one of them paired.
    The provider still returns both ids, so the unpaired one is not a phantom
    and the cleanup must keep it (#1038). A later sync whose fetch window no
    longer reaches them must keep it too.
    """
    conn = await _make_connection(session, test_user.id, "Repeat Bank")

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="repeat-acc-1", name="Checking",
        type="checking", balance=Decimal("50000"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    account_id = account.id

    payment_day = date.today()
    for external_id, pair in (
        ("pix-to-nubank", uuid.uuid4()),
        ("pix-to-mercado-pago", None),
    ):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account_id, external_id=external_id,
            description="Pix enviado Own Name", amount=Decimal("10000.00"),
            date=payment_day, type="debit", status="posted", source="sync",
            currency="BRL", transfer_pair_id=pair,
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="repeat-acc-1", name="Checking", type="checking",
            balance=Decimal("50000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id=external_id, description="Pix enviado Own Name",
            amount=Decimal("10000.00"), date=payment_day, type="debit",
            currency="BRL", status="posted",
        )
        for external_id in ("pix-to-nubank", "pix-to-mercado-pago")
    ])

    async def synced_ids() -> set[str | None]:
        rows = (await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.source == "sync",
            )
        )).scalars().all()
        return {row.external_id for row in rows}

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
        assert await synced_ids() == {"pix-to-nubank", "pix-to-mercado-pago"}

        # Two weeks on, the incremental fetch no longer returns either id.
        mock_provider.get_transactions = AsyncMock(return_value=[])
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
        assert await synced_ids() == {"pix-to-nubank", "pix-to-mercado-pago"}


@pytest.mark.asyncio
async def test_phantom_cleanup_skips_an_account_whose_fetch_was_cut_short(
    session: AsyncSession, test_user, test_workspace
):
    """An authorization failure on a later window chunk leaves a partial
    live set: the paired sibling came back, the unpaired row from the
    failed chunk did not. That is not evidence of a re-keyed twin, so the
    cleanup must leave the account alone for this sync (#1077)."""
    conn = await _make_connection(session, test_user.id, "Partial Bank")

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="partial-acc-1", name="Checking",
        type="checking", balance=Decimal("50000"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    account_id = account.id

    payment_day = date.today()
    for external_id, pair in (("returned-paired", uuid.uuid4()), ("in-failed-chunk", None)):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account_id, external_id=external_id,
            description="Pix enviado Own Name", amount=Decimal("10000.00"),
            date=payment_day, type="debit", status="posted", source="sync",
            currency="BRL", transfer_pair_id=pair,
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.action_required_warnings = [{"code": "credentials_invalid"}]
    mock_provider.incomplete_account_ids = {"partial-acc-1"}
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="partial-acc-1", name="Checking", type="checking",
            balance=Decimal("50000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="returned-paired", description="Pix enviado Own Name",
            amount=Decimal("10000.00"), date=payment_day, type="debit",
            currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction.external_id).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert set(rows) == {"returned-paired", "in-failed-chunk"}


@pytest.mark.asyncio
async def test_phantom_cleanup_counts_a_returned_pending_id_with_import_pending_off(
    session: AsyncSession, test_user, test_workspace
):
    """With import_pending off the sync skips pending rows, but the provider
    still returned them. A pending row stored before the setting changed, whose
    id the provider still returns next to a paired same-day sibling, is a real
    repeat and the cleanup must keep it.
    """
    conn = await _make_connection(
        session, test_user.id, "Pending Bank", settings={"import_pending": False}
    )

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="pending-acc-1", name="Checking",
        type="checking", balance=Decimal("50000"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    account_id = account.id

    payment_day = date.today()
    for external_id, status, pair in (
        ("pix-to-nubank", "posted", uuid.uuid4()),
        ("pix-to-mercado-pago", "pending", None),
    ):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account_id, external_id=external_id,
            description="Pix enviado Own Name", amount=Decimal("10000.00"),
            date=payment_day, type="debit", status=status, source="sync",
            currency="BRL", transfer_pair_id=pair,
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="pending-acc-1", name="Checking", type="checking",
            balance=Decimal("50000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id=external_id, description="Pix enviado Own Name",
            amount=Decimal("10000.00"), date=payment_day, type="debit",
            currency="BRL", status=status,
        )
        for external_id, status in (
            ("pix-to-nubank", "posted"),
            ("pix-to-mercado-pago", "pending"),
        )
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert {row.external_id for row in rows} == {"pix-to-nubank", "pix-to-mercado-pago"}


@pytest.mark.asyncio
async def test_sync_connection_tolerates_duplicate_transaction_rows(
    session: AsyncSession, test_user, test_workspace
):
    """A pre-existing (account_id, external_id) duplicate — the state an earlier
    concurrent-sync race leaves behind — must not abort the sync. Regression for
    the MultipleResultsFound crash at the transaction dedup lookup.
    """
    conn = await _make_connection(session, test_user.id, "Dup Bank")

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id,
        external_id="dup-acc-1", name="Checking", type="checking",
        balance=Decimal("500"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    account_id = account.id  # capture before sync commits/expires the ORM object

    # Two rows sharing (account_id, external_id): exactly what a sync race
    # leaves behind, and what scalar_one_or_none() used to choke on.
    for _ in range(2):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=account_id,
            external_id="dup-tx-1", description="SPOTIFY", amount=Decimal("23.90"),
            date=date.today(), type="debit", status="pending", source="sync",
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="dup-acc-1", name="Checking",
            type="checking", balance=Decimal("500"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="dup-tx-1", description="SPOTIFY",
            amount=Decimal("23.90"), date=date.today(), type="debit",
            currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service._cleanup_phantom_duplicates", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    # Sync reconciled onto an existing row instead of inserting a third, and did
    # not raise. The incoming "posted" status is applied to one of the twins.
    rows = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.external_id == "dup-tx-1",
        )
    )).scalars().all()
    assert len(rows) == 2
    assert any(r.status == "posted" for r in rows)



@pytest.mark.asyncio
async def test_sync_connection_not_found(session: AsyncSession, test_user, test_workspace):
    connection_id = uuid.uuid4()
    with patch(
        "app.services.connection_service.get_connection", wraps=get_connection
    ) as locked_get_connection:
        with pytest.raises(ValueError, match="not found"):
            await sync_connection(session, connection_id, test_workspace.id, test_user.id)
    locked_get_connection.assert_awaited_once_with(
        session, connection_id, test_workspace.id, for_update=True
    )


@pytest.mark.asyncio
async def test_get_connection_can_lock_row_for_update():
    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result

    await get_connection(
        session, uuid.uuid4(), uuid.uuid4(), for_update=True
    )

    statement = session.execute.await_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert sql.rstrip().endswith("FOR UPDATE")


@pytest.mark.asyncio
async def test_sync_connection_with_category_mapping(session: AsyncSession, test_user, test_workspace):
    conn = await _make_connection(session, test_user.id, "Cat Bank")
    await _make_category(session, test_user.id, "Alimentação")

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="cat-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="cat-tx-1", description="RESTAURANT",
            amount=Decimal("50"), date=date.today(), type="debit",
            currency="BRL", pluggy_category="Eating out",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"


@pytest.mark.asyncio
async def test_sync_saves_pluggy_category_in_raw_data(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _make_connection(session, test_user.id, "Raw Category Bank")
    category = await _make_category(session, test_user.id, "Alimentação")
    raw_payload = {
        "id": "raw-cat-tx-1",
        "description": "RESTAURANT",
        "amount": -50.0,
        "category": "Eating out",
    }

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="raw-cat-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="raw-cat-tx-1", description="RESTAURANT",
            amount=Decimal("50"), date=date.today(), type="debit",
            currency="BRL", pluggy_category="Eating out", raw_data=raw_payload,
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    transaction = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "raw-cat-tx-1")
        )
    ).scalar_one()
    assert transaction.raw_data == raw_payload
    assert transaction.raw_data["category"] == "Eating out"
    assert transaction.provider_category == "Eating out"
    assert transaction.category_id == category.id


@pytest.mark.asyncio
async def test_resync_updates_pluggy_category_in_raw_data(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _make_connection(session, test_user.id, "Raw Category Resync Bank")

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="raw-cat-resync-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])

    def _pluggy_transaction(category: str) -> TransactionData:
        return TransactionData(
            external_id="raw-cat-resync-tx-1", description="RESTAURANT",
            amount=Decimal("50"), date=date.today(), type="debit",
            currency="BRL", pluggy_category=category,
            raw_data={
                "id": "raw-cat-resync-tx-1",
                "description": "RESTAURANT",
                "amount": -50.0,
                "category": category,
            },
        )

    provider_patch = patch(
        "app.services.connection_service.get_provider", return_value=mock_provider
    )

    async def _sync():
        with provider_patch, \
             patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
             patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
             patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    mock_provider.get_transactions = AsyncMock(
        return_value=[_pluggy_transaction("Eating out")]
    )
    await _sync()

    mock_provider.get_transactions = AsyncMock(
        return_value=[_pluggy_transaction("Groceries")]
    )
    await _sync()

    transaction = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "raw-cat-resync-tx-1")
        )
    ).scalar_one()
    assert transaction.raw_data is not None
    assert transaction.raw_data["category"] == "Groceries"
    assert transaction.provider_category == "Groceries"


@pytest.mark.asyncio
async def test_sync_keeps_provider_category_while_normalizing_description(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _make_connection(session, test_user.id, "Normalized Cat Bank")
    category = await _make_category(session, test_user.id, "Alimentação")
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Normalize iFood sync",
            conditions=[
                RuleCondition(field="payee", op="contains", value="IFOOD.COM")
            ],
            actions=[
                RuleAction(op="set_description", value="iFood"),
                RuleAction(op="append_notes", value="#delivery"),
            ],
            apply_to_existing=False,
        ),
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="norm-acc-1",
                name="Checking",
                type="checking",
                balance=Decimal("100"),
                currency="BRL",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="norm-tx-1",
                description="|fd*f|ood Club",
                payee="IFOOD.COM AGÊNCIA DE RESTAURANTES ONLINE S.A.",
                amount=Decimal("50"),
                date=date.today(),
                type="debit",
                currency="BRL",
                pluggy_category="Eating out",
                raw_data={"merchant": {"name": "IFOOD.COM"}},
            )
        ]
    )

    with patch(
        "app.services.connection_service.get_provider",
        return_value=mock_provider,
    ), patch(
        "app.services.connection_service.detect_transfer_pairs",
        new_callable=AsyncMock,
    ), patch(
        "app.services.connection_service.stamp_primary_amount",
        new_callable=AsyncMock,
    ):
        await sync_connection(
            session, conn.id, test_workspace.id, test_user.id
        )

    transaction = (
        await session.execute(
            select(Transaction).where(
                Transaction.external_id == "norm-tx-1"
            )
        )
    ).scalar_one()
    assert transaction.category_id == category.id
    assert transaction.description == "iFood"
    assert transaction.original_description == "|fd*f|ood Club"
    assert transaction.description_is_rule_managed is True
    assert transaction.payee == "IFOOD.COM AGÊNCIA DE RESTAURANTES ONLINE S.A."
    assert transaction.payee_id is not None
    assert transaction.raw_data == {"merchant": {"name": "IFOOD.COM"}}
    assert transaction.notes == "#delivery"


@pytest.mark.asyncio
async def test_sync_rule_category_wins_over_provider_category(
    session: AsyncSession, test_user, test_workspace
):
    """A rule matching the description is more specific than the provider's
    generic category, so it should categorize the transaction instead of the
    provider guess — not merely fill in what the provider left blank."""
    conn = await _make_connection(session, test_user.id, "Rule Precedence Bank")
    await _make_category(session, test_user.id, "Alimentação")
    consorcio_category = await _make_category(session, test_user.id, "Patrimônio / Consórcios")
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Consórcio imóvel",
            conditions=[
                RuleCondition(field="description", op="contains", value="PORTO CONSORCIO")
            ],
            actions=[RuleAction(op="set_category", value=str(consorcio_category.id))],
            apply_to_existing=False,
        ),
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="rule-precedence-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="rule-precedence-tx-1", description="PORTO CONSORCIO",
            amount=Decimal("2880"), date=date.today(), type="debit",
            currency="BRL", pluggy_category="Eating out",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    transaction = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "rule-precedence-tx-1")
        )
    ).scalar_one()
    assert transaction.category_id == consorcio_category.id


@pytest.mark.asyncio
async def test_incremental_sync_rule_category_wins_over_provider_category(
    session: AsyncSession, test_user, test_workspace
):
    """Same precedence guarantee as
    `test_sync_rule_category_wins_over_provider_category`, but for the
    incremental-sync branch (account already exists from a prior sync),
    which builds and persists the `Transaction` through a separate code
    path than the initial-import branch."""
    conn = await _make_connection(session, test_user.id, "Rule Precedence Bank Incremental")
    await _make_category(session, test_user.id, "Alimentação")
    consorcio_category = await _make_category(session, test_user.id, "Patrimônio / Consórcios")
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Consórcio imóvel (incremental)",
            conditions=[
                RuleCondition(field="description", op="contains", value="PORTO CONSORCIO")
            ],
            actions=[RuleAction(op="set_category", value=str(consorcio_category.id))],
            apply_to_existing=False,
        ),
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="rule-precedence-inc-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # Second sync: the account already exists, so this transaction is
    # ingested through the incremental branch, not the initial-import one.
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="rule-precedence-inc-tx-1", description="PORTO CONSORCIO",
            amount=Decimal("2880"), date=date.today(), type="debit",
            currency="BRL", pluggy_category="Eating out",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    transaction = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "rule-precedence-inc-tx-1")
        )
    ).scalar_one()
    assert transaction.category_id == consorcio_category.id


@pytest.mark.asyncio
async def test_incremental_sync_reuses_latest_installment_category_when_provider_categories_disabled(
    session: AsyncSession, test_user, test_workspace
):
    """A category corrected on a prior parcel follows the purchase series.

    This inheritance is independent of the provider-category setting. A
    regular charge in the same sync remains uncategorized when that setting is
    disabled, while the next installment takes the most recently selected
    category from its own series.
    """
    conn = await _make_connection(session, test_user.id, "Installment Category Bank")
    older_category = await _make_category(session, test_user.id, "Compras antigas")
    latest_category = await _make_category(session, test_user.id, "Casa")
    await _make_category(session, test_user.id, "Alimentação")

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="installment-category-acc-1",
            name="Credit Card",
            type="credit_card",
            balance=Decimal("0"),
            currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (await session.execute(
        select(Account).where(Account.external_id == "installment-category-acc-1")
    )).scalar_one()
    purchase_date = date(2026, 1, 15)
    for number, tx_date, category in (
        (1, date(2026, 1, 15), older_category),
        (2, date(2026, 2, 15), latest_category),
    ):
        session.add(Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id=f"existing-installment-{number}",
            description=f"LOJA EXEMPLO {number}/06",
            original_description=f"LOJA EXEMPLO {number}/06",
            amount=Decimal("100.00"),
            currency="BRL",
            date=tx_date,
            effective_date=tx_date,
            type="debit",
            source="sync",
            status="posted",
            category_id=category.id,
            installment_number=number,
            total_installments=6,
            installment_total_amount=Decimal("600.00"),
            installment_purchase_date=purchase_date,
        ))
    await session.commit()

    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="new-installment-3",
            description="LOJA EXEMPLO 3/06",
            amount=Decimal("100.00"),
            date=date(2026, 3, 15),
            type="debit",
            currency="BRL",
            pluggy_category="Eating out",
            installment_number=3,
            total_installments=6,
            installment_total_amount=Decimal("600.00"),
            installment_purchase_date=purchase_date,
        ),
        TransactionData(
            external_id="new-regular-charge",
            description="RESTAURANTE AVULSO",
            amount=Decimal("25.00"),
            date=date(2026, 3, 16),
            type="debit",
            currency="BRL",
            pluggy_category="Eating out",
        ),
        TransactionData(
            external_id="new-other-installment",
            description="OUTRA LOJA 3/06",
            amount=Decimal("100.00"),
            date=date(2026, 3, 17),
            type="debit",
            currency="BRL",
            pluggy_category="Eating out",
            installment_number=3,
            total_installments=6,
            installment_total_amount=Decimal("600.00"),
            installment_purchase_date=date(2026, 1, 16),
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.admin_service.use_provider_categories", new_callable=AsyncMock, return_value=False), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    imported = (await session.execute(
        select(Transaction).where(
            Transaction.external_id.in_([
                "new-installment-3",
                "new-regular-charge",
                "new-other-installment",
            ])
        )
    )).scalars().all()
    by_external_id = {tx.external_id: tx for tx in imported}
    assert by_external_id["new-installment-3"].category_id == latest_category.id
    assert by_external_id["new-regular-charge"].category_id is None
    assert by_external_id["new-other-installment"].category_id is None


@pytest.mark.asyncio
async def test_oauth_callback_rule_category_wins_over_provider_category(
    session: AsyncSession, test_user, test_workspace
):
    """Same precedence guarantee as
    `test_sync_rule_category_wins_over_provider_category`, but for the
    initial-import branch exercised by `handle_oauth_callback` (new
    connection setup), which builds and persists the `Transaction` through a
    separate code path than `sync_connection`."""
    await _make_category(session, test_user.id, "Alimentação")
    consorcio_category = await _make_category(session, test_user.id, "Patrimônio / Consórcios")
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Consórcio imóvel (oauth callback)",
            conditions=[
                RuleCondition(field="description", op="contains", value="PORTO CONSORCIO")
            ],
            actions=[RuleAction(op="set_category", value=str(consorcio_category.id))],
            apply_to_existing=False,
        ),
    )

    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-oauth-rule-precedence",
        institution_name="Rule Precedence OAuth Bank",
        credentials={"token": "abc"},
        accounts=[
            AccountData(
                external_id="rule-precedence-oauth-acc-1", name="Checking",
                type="checking", balance=Decimal("100"), currency="BRL",
            ),
        ],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="rule-precedence-oauth-tx-1", description="PORTO CONSORCIO",
            amount=Decimal("2880"), date=date.today(), type="debit",
            currency="BRL", pluggy_category="Eating out",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "auth-code", "pluggy"
        )

    transaction = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "rule-precedence-oauth-tx-1")
        )
    ).scalar_one()
    assert transaction.category_id == consorcio_category.id


@pytest.mark.asyncio
async def test_sync_connection_error_raises(session: AsyncSession, test_user, test_workspace):
    conn = await _make_connection(session, test_user.id, "Error Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(side_effect=RuntimeError("API down"))

    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        with pytest.raises(RuntimeError, match="API down"):
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)


@pytest.mark.asyncio
async def test_sync_connection_user_action_marks_error(
    session: AsyncSession, test_user, test_workspace
):
    conn = await _make_connection(session, test_user.id, "SimpleFIN Auth Error")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"access_url_enc": "stale"})
    mock_provider.get_accounts = AsyncMock(
        side_effect=ProviderUserActionRequired(
            "SimpleFIN refused the request (403)",
            code="credentials_invalid",
            help_url="https://bridge.simplefin.org/",
        )
    )

    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        with pytest.raises(ProviderUserActionRequired):
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    refreshed = await session.get(BankConnection, conn.id)
    assert refreshed is not None
    assert refreshed.status == "error"


@pytest.mark.asyncio
async def test_sync_connection_skips_pending(session: AsyncSession, test_user, test_workspace):
    conn = await _make_connection(
        session, test_user.id, "Pending Bank",
        settings={"import_pending": False},
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="pend-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="pend-tx-1", description="PENDING TXN",
            amount=Decimal("10"), date=date.today(), type="debit",
            currency="BRL", status="pending",
        ),
        TransactionData(
            external_id="pend-tx-2", description="POSTED TXN",
            amount=Decimal("20"), date=date.today(), type="debit",
            currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"


@pytest.mark.asyncio
async def test_sync_connection_skips_holdings_when_asset_sync_disabled(
    session: AsyncSession, test_user, test_workspace
):
    """sync_assets=False keeps account/transaction sync active but never fetches holdings."""
    conn = await _make_connection(
        session, test_user.id, "No Assets Bank",
        settings={"sync_assets": False},
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="no-assets-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_holdings = AsyncMock(return_value=[
        HoldingData(
            external_id="holding-1", name="Provider Fund",
            currency="BRL", current_value=Decimal("1234.56"),
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    mock_provider.get_holdings.assert_not_awaited()
    assets = (await session.execute(select(Asset))).scalars().all()
    assert assets == []


@pytest.mark.asyncio
async def test_sync_connection_imports_holdings_by_default(
    session: AsyncSession, test_user, test_workspace
):
    """Missing sync_assets setting preserves legacy asset-sync behavior."""
    conn = await _make_connection(session, test_user.id, "Assets Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="assets-acc-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_holdings = AsyncMock(return_value=[
        HoldingData(
            external_id="holding-1", name="Provider Fund",
            currency="BRL", current_value=Decimal("1234.56"),
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    mock_provider.get_holdings.assert_awaited_once()
    asset = (await session.execute(select(Asset).where(Asset.external_id == "holding-1"))).scalar_one()
    assert asset.name == "Provider Fund"
    assert asset.connection_id == conn.id


_AUTO_INVEST_HOLDING = HoldingData(
    external_id="auto-inv-holding-1", name="Auto Invest Fund",
    currency="BRL", current_value=Decimal("400"),
)


def _auto_invested_account_data() -> AccountData:
    return AccountData(
        external_id="auto-inv-acc-1", name="Checking",
        type="checking", balance=Decimal("1000"), currency="BRL",
        auto_invested_balance=Decimal("400"),
    )


def _holdings_mock(holdings) -> AsyncMock:
    if isinstance(holdings, Exception):
        return AsyncMock(side_effect=holdings)
    return AsyncMock(return_value=holdings)


async def _sync_auto_invested_account(
    session, test_user, test_workspace, settings, holdings=None, conn=None,
):
    """Sync one checking account whose balance of 1000 includes 400 that the
    bank auto-applied to an investment, reported as ``holdings`` (defaults to
    one matching holding; an exception makes the holdings fetch fail)."""
    from app.models.account import Account

    if conn is None:
        conn = await _make_connection(
            session, test_user.id, "Auto Invest Bank", settings=settings,
        )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[_auto_invested_account_data()])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_holdings = _holdings_mock(
        [_AUTO_INVEST_HOLDING] if holdings is None else holdings
    )

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    account = (
        await session.execute(
            select(Account).where(Account.external_id == "auto-inv-acc-1")
        )
    ).scalar_one()
    return account, mock_provider


@pytest.mark.asyncio
async def test_sync_connection_excludes_auto_invested_balance_when_assets_sync(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: with holdings imported, the auto-invested part is counted
    once, as the asset, and leaves the account balance."""
    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
    )

    provider.get_holdings.assert_awaited_once()
    assert account.balance == Decimal("600")
    asset = (
        await session.execute(
            select(Asset).where(Asset.external_id == "auto-inv-holding-1")
        )
    ).scalar_one()
    assert asset.connection_id == account.connection_id


@pytest.mark.asyncio
async def test_sync_connection_keeps_gross_balance_when_asset_sync_disabled(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: with asset sync off the holding is never imported, so the
    account keeps the full reported balance instead of losing that money."""
    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings={"sync_assets": False},
    )

    provider.get_holdings.assert_not_awaited()
    assert account.balance == Decimal("1000")
    assert (await session.execute(select(Asset))).scalars().all() == []


@pytest.mark.asyncio
async def test_sync_connection_keeps_gross_balance_when_holdings_empty(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: an empty investments payload creates no asset, so the
    account keeps the full balance, and a prior holding is still archived."""
    first, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
    )
    assert first.balance == Decimal("600")
    conn = await session.get(BankConnection, first.connection_id)

    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None, holdings=[], conn=conn,
    )

    provider.get_holdings.assert_awaited_once()
    await session.refresh(account)
    assert account.balance == Decimal("1000")
    asset = (
        await session.execute(
            select(Asset).where(Asset.external_id == "auto-inv-holding-1")
        )
    ).scalar_one()
    assert asset.is_archived is True


@pytest.mark.asyncio
async def test_sync_connection_keeps_gross_balance_when_only_withdrawn_holdings(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: a payload with only closed positions counts no asset, so
    nothing is deducted from the account."""
    withdrawn = HoldingData(
        external_id="auto-inv-holding-1", name="Auto Invest Fund",
        currency="BRL", current_value=Decimal("0"), is_withdrawn=True,
    )
    account, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None, holdings=[withdrawn],
    )

    assert account.balance == Decimal("1000")
    assert (await session.execute(select(Asset))).scalars().all() == []


@pytest.mark.asyncio
async def test_sync_connection_keeps_gross_balance_when_holdings_fetch_fails(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: a failed investments fetch must not drop the auto-invested
    money; the account keeps the full balance and the sync still succeeds."""
    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
        holdings=RuntimeError("investments unavailable"),
    )

    provider.get_holdings.assert_awaited_once()
    assert account.balance == Decimal("1000")
    assert (await session.execute(select(Asset))).scalars().all() == []


@pytest.mark.asyncio
async def test_sync_connection_deducts_when_fetch_fails_with_live_synced_asset(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: when the investments fetch fails, the asset an earlier sync
    stored stays counted, so the account still drops the auto-invested part
    (the provider's current figure) instead of counting that money twice. The
    stored asset is left as it was."""
    from app.models.asset_value import AssetValue

    first, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
    )
    assert first.balance == Decimal("600")
    conn = await session.get(BankConnection, first.connection_id)
    asset = (
        await session.execute(
            select(Asset).where(Asset.external_id == "auto-inv-holding-1")
        )
    ).scalar_one()
    values_before = (
        await session.execute(
            select(AssetValue.date, AssetValue.amount).where(
                AssetValue.asset_id == asset.id
            )
        )
    ).all()

    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
        holdings=RuntimeError("investments unavailable"), conn=conn,
    )

    provider.get_holdings.assert_awaited_once()
    await session.refresh(account)
    assert account.balance == Decimal("600")
    await session.refresh(asset)
    assert asset.is_archived is False
    assert asset.sell_date is None
    values_after = (
        await session.execute(
            select(AssetValue.date, AssetValue.amount).where(
                AssetValue.asset_id == asset.id
            )
        )
    ).all()
    assert values_after == values_before


@pytest.mark.asyncio
async def test_sync_connection_keeps_gross_when_fetch_fails_after_asset_archived(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: a failed fetch only deducts while a synced asset is live;
    once the earlier holding was archived, the full balance is kept."""
    first, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
    )
    conn = await session.get(BankConnection, first.connection_id)
    await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None, holdings=[], conn=conn,
    )

    account, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
        holdings=RuntimeError("investments unavailable"), conn=conn,
    )

    await session.refresh(account)
    assert account.balance == Decimal("1000")


async def _oauth_auto_invested_account(session, test_workspace, test_user, holdings):
    from app.models.account import Account

    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-auto-invest",
        institution_name="Auto Invest Bank",
        credentials={"token": "x"},
        accounts=[_auto_invested_account_data()],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_holdings = _holdings_mock(holdings)

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock):
        await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy",
        )

    return (
        await session.execute(
            select(Account).where(Account.external_id == "auto-inv-acc-1")
        )
    ).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("holdings", "expected"),
    [
        ([_AUTO_INVEST_HOLDING], Decimal("600")),
        ([], Decimal("1000")),
        (RuntimeError("investments unavailable"), Decimal("1000")),
    ],
    ids=["holdings", "empty", "fetch-fails"],
)
async def test_oauth_callback_deducts_auto_invested_only_when_holding_counted(
    session: AsyncSession, test_user, test_workspace, holdings, expected
):
    """Issue #843: the first import applies the same rule as a later sync."""
    account = await _oauth_auto_invested_account(
        session, test_workspace, test_user, holdings,
    )

    assert account.balance == expected


def _auto_invest_account(external_id, balance, auto_invested, type="checking"):
    return AccountData(
        external_id=external_id, name=f"Account {external_id}",
        type=type, balance=Decimal(balance), currency="BRL",
        auto_invested_balance=Decimal(auto_invested),
    )


async def _sync_accounts(session, test_user, test_workspace, conn, accounts, holdings):
    """Sync ``accounts`` on ``conn`` with ``holdings`` as the investments
    payload (an exception makes the fetch fail) and return the stored
    balances by external id, plus the provider mock."""
    from app.models.account import Account

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=accounts)
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_holdings = _holdings_mock(holdings)

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result_conn.status == "active"
    rows = (
        await session.execute(
            select(Account.external_id, Account.balance).where(
                Account.connection_id == conn.id
            )
        )
    ).all()
    return {ext: balance for ext, balance in rows}, mock_provider


def _holding(external_id, value, account_external_id=None):
    return HoldingData(
        external_id=external_id, name=f"Fund {external_id}", currency="BRL",
        current_value=Decimal(value), account_external_id=account_external_id,
    )


def test_auto_invested_deduction_is_the_counted_value_of_attributed_holdings():
    """The amount taken off an account is what its counted holdings are
    worth, capped at the reported portion: a holding the user archived is
    not counted, so its share stays in the balance; and the cash residual
    plus the counted holdings add up to the reported balance."""
    from app.services.connection_service import (
        _CountedHolding,
        _auto_invested_deductions,
    )

    accounts = [_auto_invest_account("acc-a", "1000", "400")]
    counted = [_CountedHolding("acc-a", Decimal("150"), "BRL")]
    assert _auto_invested_deductions(accounts, counted) == {"acc-a": Decimal("150")}

    # Never more than the provider said was invested.
    counted = [_CountedHolding("acc-a", Decimal("450"), "BRL")]
    assert _auto_invested_deductions(accounts, counted) == {"acc-a": Decimal("400")}

    # A holding in another currency cannot say how much of this balance it
    # is, so the account keeps the full balance rather than losing money.
    counted = [_CountedHolding("acc-a", Decimal("150"), "USD")]
    assert _auto_invested_deductions(accounts, counted) == {}

    # Only positive, finite values are deducted: a negative position stays
    # in the cash residual, and a non-finite value is never compared.
    counted = [
        _CountedHolding("acc-a", Decimal("150"), "BRL"),
        _CountedHolding("acc-a", Decimal("-40"), "BRL"),
        _CountedHolding("acc-a", Decimal("NaN"), "BRL"),
        _CountedHolding("acc-a", Decimal("Infinity"), "BRL"),
    ]
    assert _auto_invested_deductions(accounts, counted) == {"acc-a": Decimal("150")}


@pytest.mark.asyncio
async def test_sync_deducts_auto_invested_only_from_the_holding_account(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: a holding owned by one account must not shrink another
    account of the same connection that also reports an auto-invested part."""
    conn = await _make_connection(session, test_user.id, "Two Accounts Bank")
    accounts = [
        _auto_invest_account("acc-a", "1000", "400"),
        _auto_invest_account("acc-b", "500", "300"),
    ]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-b", "300", account_external_id="acc-b")],
    )

    assert balances == {"acc-a": Decimal("1000"), "acc-b": Decimal("200")}


@pytest.mark.asyncio
async def test_sync_attributes_stored_holding_when_fetch_fails(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: with the fetch failing, the stored asset's per-account
    wallet still says which account it mirrors, so only that one is
    deducted."""
    conn = await _make_connection(session, test_user.id, "Two Accounts Bank")
    accounts = [
        _auto_invest_account("acc-a", "1000", "400"),
        _auto_invest_account("acc-b", "500", "300"),
    ]
    await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-b", "300", account_external_id="acc-b")],
    )

    balances, provider = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        RuntimeError("investments unavailable"),
    )

    provider.get_holdings.assert_awaited_once()
    assert balances == {"acc-a": Decimal("1000"), "acc-b": Decimal("200")}


@pytest.mark.asyncio
async def test_sync_unattributed_holding_does_not_deduct_from_every_account(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: a holding with no owning account cannot say which of two
    auto-investing accounts it mirrors, so both keep the full balance."""
    conn = await _make_connection(session, test_user.id, "Two Accounts Bank")
    accounts = [
        _auto_invest_account("acc-a", "1000", "400"),
        _auto_invest_account("acc-b", "500", "300"),
    ]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-x", "400")],
    )

    assert balances == {"acc-a": Decimal("1000"), "acc-b": Decimal("500")}


@pytest.mark.asyncio
async def test_sync_unattributed_holding_deducts_the_only_auto_investing_account(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843 as reported: a checking account whose idle cash goes to a
    fixed-income fund, next to accounts without that feature. The holding
    carries no account, but only one account can be its source, so that
    account is deducted and the others keep their balance."""
    conn = await _make_connection(session, test_user.id, "Single Auto Bank")
    accounts = [
        _auto_invest_account("acc-checking", "1000", "400"),
        _auto_invest_account("acc-savings", "250", "0", type="savings"),
        _auto_invest_account("acc-card", "80", "0", type="credit_card"),
    ]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-x", "400")],
    )

    assert balances["acc-checking"] == Decimal("600")
    assert balances["acc-savings"] == Decimal("250")
    assert balances["acc-card"] == Decimal("80")


@pytest.mark.asyncio
async def test_sync_keeps_deducting_when_asset_sync_disabled_later(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: turning asset sync off leaves the imported holding live in
    net worth, so the account must keep the auto-invested part out instead
    of going back to the gross balance. The holding is not touched."""
    from app.services.connection_service import update_connection_settings

    first, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
    )
    assert first.balance == Decimal("600")
    conn = await session.get(BankConnection, first.connection_id)
    assert conn is not None
    await update_connection_settings(
        session, conn.id, test_workspace.id, {"sync_assets": False},
    )

    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None, conn=conn,
    )

    provider.get_holdings.assert_not_awaited()
    await session.refresh(account)
    assert account.balance == Decimal("600")
    asset = (
        await session.execute(
            select(Asset).where(Asset.external_id == "auto-inv-holding-1")
        )
    ).scalar_one()
    assert asset.is_archived is False
    assert asset.sell_date is None


@pytest.mark.asyncio
@pytest.mark.parametrize("user_action", ["sold", "archived"])
async def test_sync_does_not_deduct_for_holding_the_user_sold_or_archived(
    session: AsyncSession, test_user, test_workspace, user_action
):
    """Issue #843: the assets sync keeps a sell date or archive the user set,
    so the asset no longer counts even while the provider still lists the
    holding; the account must then keep the full balance."""
    first, _ = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None,
    )
    assert first.balance == Decimal("600")
    conn = await session.get(BankConnection, first.connection_id)
    asset = (
        await session.execute(
            select(Asset).where(Asset.external_id == "auto-inv-holding-1")
        )
    ).scalar_one()
    if user_action == "sold":
        asset.sell_date = date.today()
    else:
        asset.is_archived = True
    await session.commit()

    account, provider = await _sync_auto_invested_account(
        session, test_user, test_workspace, settings=None, conn=conn,
    )

    provider.get_holdings.assert_awaited_once()
    await session.refresh(account)
    assert account.balance == Decimal("1000")
    await session.refresh(asset)
    if user_action == "sold":
        assert asset.sell_date is not None
    else:
        assert asset.is_archived is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auto_invested", "holding_value", "expected"),
    [
        ("400", "25", "20000"),
        ("400", "400", "19600"),
        ("4000", "4004", "16000"),
        ("4000", "3996", "16000"),
        ("4000", "4004.01", "20000"),
        ("4000", "3995.99", "20000"),
        ("50", "50.90", "19950"),
        ("50", "51.01", "20000"),
        ("10000.00", "9948.62", "20000"),
    ],
    ids=[
        "unrelated", "equal", "within-0.1pct-above", "within-0.1pct-below",
        "beyond-0.1pct-above", "beyond-0.1pct-below", "within-1-unit",
        "beyond-1-unit", "issue-1459-lca-0.51pct-below",
    ],
)
async def test_sync_unattributed_holding_must_match_auto_invested_value(
    session: AsyncSession, test_user, test_workspace,
    auto_invested, holding_value, expected,
):
    """Issues #843 and #1459: a holding with no owning account only stands
    for the auto-invested money when its value matches it (0.1% or 1.00,
    whichever is larger); an unrelated investment of the same connection,
    even one within 1% like the LCA of #1459, deducts nothing."""
    conn = await _make_connection(session, test_user.id, "Match Bank")
    accounts = [_auto_invest_account("acc-checking", "20000", auto_invested)]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-x", holding_value)],
    )

    assert balances["acc-checking"] == Decimal(expected)


@pytest.mark.asyncio
async def test_sync_unrelated_lca_near_auto_invested_value_keeps_balance(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #1459 as reported: the whole checking balance is auto-invested,
    the investments payload does not list that money, and an unrelated LCA
    sits 0.51% below it. The account keeps its reported balance instead of
    dropping to 0.00."""
    conn = await _make_connection(session, test_user.id, "Lca Bank")
    accounts = [
        _auto_invest_account("acc-checking", "10000.00", "10000.00"),
        _auto_invest_account("acc-other", "300.00", "0"),
        _auto_invest_account("acc-card", "80.00", "0", type="credit_card"),
    ]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [
            _holding("lca-1", "9948.62"),
            _holding("treasury-1", "4210.35"),
            _holding("stock-1", "1532.10"),
        ],
    )

    assert balances["acc-checking"] == Decimal("10000.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("holding_values", "expected"),
    [
        (["1800"], "0"),
        (["1000", "800"], "0"),
        (["1000", "500", "300"], "0"),
        (["1000", "500", "300.90"], "0"),
        (["1000", "500"], "1800"),
        (["1000", "500", "302"], "1800"),
        (["1000", "500", "300", "5000"], "1800"),
        (["1000", "800", "250"], "1800"),
    ],
    ids=[
        "one-holding", "two-holdings", "three-holdings",
        "three-holdings-within-1-unit", "poupanca-without-holding",
        "three-holdings-beyond-1-unit", "three-holdings-next-to-an-unrelated-one",
        "only-a-part-matches",
    ],
)
async def test_sync_auto_invested_spread_over_several_holdings(
    session: AsyncSession, test_user, test_workspace, holding_values, expected,
):
    """Issue #2392: Banco do Brasil reports the whole checking balance as
    auto-invested and spreads that money over several CDBs, none of which
    matches it alone. The unattributed holdings stand for it when all of
    them add up to it, within a single holding's tolerance. A pool only
    partly listed as holdings (a poupança the investments payload leaves
    out), or holdings that cover it only next to other investments, keep
    the balance: a part of the holdings adding up to it can be unrelated
    money that happens to sum to the same figure (issue #1459)."""
    conn = await _make_connection(session, test_user.id, "Bb Bank")
    accounts = [
        _auto_invest_account("acc-checking", "1800", "1800"),
        _auto_invest_account("acc-other", "300", "0"),
    ]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding(f"cdb-{i}", value) for i, value in enumerate(holding_values)],
    )

    assert balances["acc-checking"] == Decimal(expected)
    assert balances["acc-other"] == Decimal("300")


def test_holdings_together_match_only_in_the_account_currency():
    """The sum that stands for an auto-invested balance spread over several
    holdings leaves out holdings in another currency and non-positive or
    non-finite values, the same ones the single-holding match skips; a
    holding matching alone keeps deducting as before."""
    from app.services.connection_service import (
        _CountedHolding,
        _auto_invested_deductions,
    )

    accounts = [_auto_invest_account("acc-checking", "1000", "400")]
    counted = [
        _CountedHolding(None, Decimal("150"), "BRL"),
        _CountedHolding(None, Decimal("250"), "BRL"),
        _CountedHolding(None, Decimal("500"), "USD"),
        _CountedHolding(None, Decimal("-40"), "BRL"),
        _CountedHolding(None, Decimal("NaN"), "BRL"),
    ]
    assert _auto_invested_deductions(accounts, counted) == {
        "acc-checking": Decimal("400")
    }

    # Two holdings in another currency never stand for a BRL balance.
    counted = [
        _CountedHolding(None, Decimal("150"), "USD"),
        _CountedHolding(None, Decimal("250"), "USD"),
    ]
    assert _auto_invested_deductions(accounts, counted) == {}

    counted = [
        _CountedHolding(None, Decimal(v), "BRL") for v in ("400", "150", "250")
    ]
    assert _auto_invested_deductions(accounts, counted) == {
        "acc-checking": Decimal("400")
    }


@pytest.mark.asyncio
async def test_sync_two_unattributed_holdings_in_window_do_not_deduct(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #1459: when two unattributed holdings both match the
    auto-invested value, the value cannot tell which is that money, or
    whether either is, so the account keeps its full balance."""
    conn = await _make_connection(session, test_user.id, "Twin Bank")
    accounts = [_auto_invest_account("acc-checking", "1000", "400")]

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-x", "400"), _holding("fund-y", "400.30")],
    )

    assert balances["acc-checking"] == Decimal("1000")


def test_unattributed_non_finite_holding_is_never_a_mirror():
    """A NaN or infinite holding value is skipped before the value match
    (an ordering comparison on NaN raises), so it neither breaks the sync
    nor counts as a second match next to the real one."""
    from app.services.connection_service import (
        _CountedHolding,
        _auto_invested_deductions,
    )

    accounts = [_auto_invest_account("acc-checking", "1000", "400")]
    counted = [
        _CountedHolding(None, Decimal("NaN"), "BRL"),
        _CountedHolding(None, Decimal("Infinity"), "BRL"),
        _CountedHolding(None, Decimal("400"), "BRL"),
    ]
    assert _auto_invested_deductions(accounts, counted) == {
        "acc-checking": Decimal("400")
    }


@pytest.mark.asyncio
async def test_sync_unattributed_holding_in_another_currency_does_not_deduct(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: the same figure in another currency is not evidence."""
    conn = await _make_connection(session, test_user.id, "Currency Bank")
    holding = HoldingData(
        external_id="fund-usd", name="Fund", currency="USD",
        current_value=Decimal("400"),
    )

    balances, _ = await _sync_accounts(
        session, test_user, test_workspace, conn,
        [_auto_invest_account("acc-checking", "1000", "400")], [holding],
    )

    assert balances["acc-checking"] == Decimal("1000")


@pytest.mark.asyncio
async def test_sync_fetch_fails_with_unrelated_stored_holding_keeps_gross(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #843: the database fallback applies the same value match, so a
    stored unrelated investment does not justify the deduction either."""
    conn = await _make_connection(session, test_user.id, "Fallback Bank")
    accounts = [_auto_invest_account("acc-checking", "1000", "400")]
    await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        [_holding("fund-x", "25")],
    )

    balances, provider = await _sync_accounts(
        session, test_user, test_workspace, conn, accounts,
        RuntimeError("investments unavailable"),
    )

    provider.get_holdings.assert_awaited_once()
    assert balances["acc-checking"] == Decimal("1000")


@pytest.mark.asyncio
async def test_sync_connection_does_not_revive_ignored_transaction(
    session: AsyncSession, test_user, test_workspace,
):
    """Issue #200: a transaction the user flagged is_ignored=True must not be
    mutated by a subsequent sync, even when Pluggy returns the same external_id
    with different fields (e.g. pending → posted)."""
    from app.models.account import Account

    conn = await _make_connection(session, test_user.id, "Ignore Bank")
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id,
        name="Checking", type="checking",
        external_id="ign-acc-1",
        balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.flush()

    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        external_id="ign-tx-1", description="DUPLICATE PAYMENT",
        amount=Decimal("100"), date=date.today(), type="debit",
        currency="BRL", source="sync", status="pending",
        is_ignored=True,
        created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="ign-acc-1", name="Checking",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="ign-tx-1", description="DUPLICATE PAYMENT",
            amount=Decimal("100"), date=date.today(), type="debit",
            currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    refreshed = (await session.execute(
        select(Transaction).where(Transaction.external_id == "ign-tx-1")
    )).scalar_one()
    assert refreshed.is_ignored is True
    assert refreshed.status == "pending"  # not flipped to posted


# ---------------------------------------------------------------------------
# Installment metadata persistence (issue #14 v1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_callback_persists_installment_metadata(
    session: AsyncSession, test_user, test_workspace,
):
    """handle_oauth_callback must store all 4 installment fields on the
    Transaction row exactly as the provider returned them."""
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-inst-1",
        institution_name="Inst Bank",
        credentials={"token": "x"},
        accounts=[
            AccountData(
                external_id="inst-acc-1", name="Nubank Gold",
                type="credit_card", balance=Decimal("0"), currency="BRL",
                credit_limit=Decimal("5000"),
            ),
        ],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="inst-tx-1", description="AMAZON PARCELADO",
            amount=Decimal("120.50"), date=date(2026, 4, 10),
            type="debit", currency="BRL",
            installment_number=3,
            total_installments=12,
            installment_total_amount=Decimal("1446.00"),
            installment_purchase_date=date(2026, 2, 10),
        ),
        TransactionData(
            external_id="inst-tx-2", description="SINGLE CHARGE",
            amount=Decimal("40.00"), date=date(2026, 4, 11),
            type="debit", currency="BRL",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await handle_oauth_callback(session, test_workspace.id, test_user.id, "code", "pluggy")

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
        .order_by(Transaction.external_id)
    )).scalars().all()
    assert len(rows) == 2

    parcel = next(t for t in rows if t.external_id == "inst-tx-1")
    assert parcel.installment_number == 3
    assert parcel.total_installments == 12
    assert parcel.installment_total_amount == Decimal("1446.00")
    assert parcel.installment_purchase_date == date(2026, 2, 10)

    single = next(t for t in rows if t.external_id == "inst-tx-2")
    assert single.installment_number is None
    assert single.total_installments is None
    assert single.installment_total_amount is None
    assert single.installment_purchase_date is None


@pytest.mark.asyncio
async def test_sync_connection_persists_installment_metadata(
    session: AsyncSession, test_user, test_workspace,
):
    """Incremental sync path must also persist installment fields."""
    conn = await _make_connection(session, test_user.id, "Sync Inst Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="sync-inst-acc-1", name="Credit Card",
            type="credit_card", balance=Decimal("0"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="sync-inst-tx-1", description="PARCELA MAGALU",
            amount=Decimal("50.00"), date=date(2026, 4, 1),
            type="debit", currency="BRL",
            installment_number=1,
            total_installments=6,
            installment_total_amount=Decimal("300.00"),
            installment_purchase_date=date(2026, 3, 25),
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "sync-inst-tx-1")
    )).scalar_one()
    assert row.installment_number == 1
    assert row.total_installments == 6
    assert row.installment_total_amount == Decimal("300.00")
    assert row.installment_purchase_date == date(2026, 3, 25)


@pytest.mark.asyncio
async def test_sync_connection_preserves_display_name(session: AsyncSession, test_user, test_workspace):
    """Resyncing a connection must update the provider name but never overwrite display_name."""
    from app.models.account import Account

    conn = await _make_connection(session, test_user.id, "Preserve Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="preserve-acc-1", name="BANCO ORIGINAL",
            type="checking", balance=Decimal("500"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # Set a display_name after the first sync
    account = (await session.execute(
        select(Account).where(Account.connection_id == conn.id)
    )).scalar_one()
    account.display_name = "Meu Apelido"
    await session.commit()

    # Resync — provider now returns a different name
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="preserve-acc-1", name="BANCO ATUALIZADO",
            type="checking", balance=Decimal("600"), currency="BRL",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.name == "BANCO ATUALIZADO"
    assert account.display_name == "Meu Apelido"


@pytest.mark.asyncio
async def test_sync_connection_does_not_recreate_closed_accounts(
    session: AsyncSession, test_user, test_workspace,
):
    """Closing a connected account then resyncing must NOT create a duplicate
    active row for the same provider account, and the original closed row must
    keep its connection link so we can find it on subsequent syncs (issue #90).
    """
    from app.models.account import Account
    from app.services.account_service import close_account

    conn = await _make_connection(session, test_user.id, "Closed Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="closed-acc-1", name="Checking",
            type="checking", balance=Decimal("500"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (await session.execute(
        select(Account).where(Account.external_id == "closed-acc-1")
    )).scalar_one()
    assert account.connection_id == conn.id

    await close_account(session, account.id, test_workspace.id)
    await session.refresh(account)
    assert account.is_closed is True
    assert account.connection_id == conn.id  # link preserved

    # Provider still returns the same account on the next sync
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="closed-acc-1", name="Checking",
            type="checking", balance=Decimal("999"), currency="BRL",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Account).where(Account.external_id == "closed-acc-1")
    )).scalars().all()
    assert len(rows) == 1, "sync must not create a duplicate active row"
    assert rows[0].is_closed is True
    assert rows[0].balance == Decimal("500"), "closed accounts must not be touched by sync"


@pytest.mark.asyncio
async def test_reopening_connected_card_recovers_missed_history(
    session: AsyncSession, test_user, test_workspace,
):
    """A migrated closed feed can carry the connection's newer checkpoint."""
    from app.core.app_clock import app_today
    from app.services.account_service import close_account, reopen_account
    from app.models.plugin_connection import PluginConnection
    from app.plugins.connections import _since

    conn = await _make_connection(session, test_user.id, "Cards Bank")
    conn.last_sync_at = None
    await session.commit()
    conn_id, workspace_id, user_id = conn.id, test_workspace.id, test_user.id
    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id=external_id, name="Card", type="credit_card",
            balance=Decimal("0"), currency="BRL", masked_number="1234",
        )
        for external_id in ("card-a", "card-b")
    ] + [
        AccountData(
            external_id="checking", name="Checking", type="checking",
            balance=Decimal("0"), currency="BRL",
        ),
    ])
    provider.get_bills = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(return_value=[])
    old_purchase = TransactionData(
        external_id="old-purchase", description="Purchase",
        amount=Decimal("50"), date=app_today() - timedelta(days=125),
        type="debit", currency="BRL",
    )
    missed_payment = TransactionData(
        external_id="missed-payment", description="Bill payment",
        amount=Decimal("50"), date=app_today() - timedelta(days=100),
        type="credit", currency="BRL", card_credit_kind="payment",
    )
    bank_payment = TransactionData(
        external_id="bank-payment", description="Bill payment",
        amount=missed_payment.amount, date=missed_payment.date,
        type="debit", currency="BRL",
    )
    history = [old_purchase]

    async def get_transactions(credentials, external_id, since=None, payee_source="auto"):
        if external_id == "card-a":
            # Model the initial import before closure. When the missed payment
            # appears, a default history pull only covers the latest 90 days.
            if since is None and len(history) == 1:
                return list(history)
            start = since if since is not None else app_today() - timedelta(days=90)
            return [txn for txn in history if txn.date >= start]
        if external_id == "checking" and since is None:
            return [bank_payment]
        return []

    provider.get_transactions = AsyncMock(side_effect=get_transactions)

    async def checkpoints():
        links = (await session.scalars(
            select(AccountConnectionLink)
            .where(AccountConnectionLink.connection_id == conn_id)
            .execution_options(populate_existing=True)
        )).all()
        return {link.external_id: link.last_synced_at for link in links}

    # Use real transfer detection; only the unrelated external FX write is mocked.
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        await sync_connection(session, conn_id, workspace_id, user_id)
        assert all(call.args[2] is None for call in provider.get_transactions.await_args_list)
        card = await session.scalar(select(Account).where(
            Account.connection_id == conn_id, Account.external_id == "card-a"
        ))
        assert card is not None
        card_id = card.id
        await close_account(session, card_id, workspace_id)
        closure = datetime.now(timezone.utc) - timedelta(days=120)
        await session.execute(
            update(Account).where(Account.id == card_id).values(closed_at=closure)
        )
        await session.commit()
        expected_since = closure.date() - timedelta(days=14)
        history.append(missed_payment)
        provider.get_transactions.reset_mock()
        await sync_connection(session, conn_id, workspace_id, user_id)
        assert all(call.args[1] != "card-a" for call in provider.get_transactions.await_args_list)

        # Migration 168 seeded closed links with the connection's timestamp,
        # which can be newer than every missed transaction.
        await session.execute(
            update(AccountConnectionLink)
            .where(AccountConnectionLink.account_id == card_id)
            .values(last_synced_at=datetime.now(timezone.utc))
        )
        await session.commit()
        before_reopen = await checkpoints()
        assert before_reopen["card-a"] is not None
        plugin = PluginConnection(bank_connection_id=conn_id, workspace_id=workspace_id)
        assert await _since(session, plugin) is not None

        reopened = await reopen_account(session, card_id, workspace_id)
        assert reopened is not None
        assert not reopened.is_closed
        after_reopen = await checkpoints()
        assert after_reopen["card-a"] is not None
        assert after_reopen["card-a"].replace(tzinfo=timezone.utc) == closure
        assert after_reopen["card-b"] == before_reopen["card-b"]
        assert after_reopen["checking"] == before_reopen["checking"]
        # Plugin history is fetched before the core pipeline, so its next call
        # must request the wider window, too.
        assert await _since(session, plugin) == expected_since.isoformat()

        # A feed truncated by the provider must not advance its checkpoint.
        provider.truncated_account_ids = {"card-a"}
        provider.get_transactions.reset_mock()
        await sync_connection(session, conn_id, workspace_id, user_id)
        calls = {
            call.args[1]: call.args[2]
            for call in provider.get_transactions.await_args_list
        }
        assert calls["card-a"] == expected_since
        assert calls["card-b"] is not None
        assert (await checkpoints())["card-a"] == after_reopen["card-a"]

        provider.truncated_account_ids = set()
        provider.get_transactions.reset_mock()
        await sync_connection(session, conn_id, workspace_id, user_id)
        calls = {
            call.args[1]: call.args[2]
            for call in provider.get_transactions.await_args_list
        }
        assert calls["card-a"] == expected_since
        completed_checkpoint = (await checkpoints())["card-a"]
        assert completed_checkpoint is not None
        assert completed_checkpoint.replace(tzinfo=timezone.utc) > closure
        assert await _since(session, plugin) != expected_since.isoformat()

        provider.get_transactions.reset_mock()
        await sync_connection(session, conn_id, workspace_id, user_id)
        assert all(call.args[2] is not None for call in provider.get_transactions.await_args_list)

    imported = (await session.scalars(
        select(Transaction.external_id).where(
            Transaction.account_id == card_id, Transaction.source == "sync"
        )
    )).all()
    assert len(imported) == 2
    assert set(imported) == {"missed-payment", "old-purchase"}
    cards = (await session.scalars(select(Account).where(
        Account.connection_id == conn_id, Account.type == "credit_card"
    ))).all()
    assert len(cards) == 2 and all(not account.is_closed for account in cards)
    payments = (await session.scalars(select(Transaction).where(
        Transaction.external_id.in_(["missed-payment", "bank-payment"])
    ))).all()
    assert len(payments) == 2
    assert payments[0].transfer_pair_id is not None
    assert payments[0].transfer_pair_id == payments[1].transfer_pair_id


# ---------------------------------------------------------------------------
# Credit-card bills wiring (issue #92)
# ---------------------------------------------------------------------------


def _cc_account(external_id: str = "cc-acc-1", name: str = "Credit Card") -> AccountData:
    return AccountData(
        external_id=external_id,
        name=name,
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
    )


def _cc_provider_mock(
    *,
    bills: list[BillData],
    transactions: list[TransactionData],
    bills_side_effect=None,
) -> AsyncMock:
    """Build a provider mock for a single CC account that returns the given
    bills and transactions. `bills_side_effect` overrides the return value
    (e.g. to raise) when set."""
    mock = AsyncMock()
    mock.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock.get_accounts = AsyncMock(return_value=[_cc_account()])
    mock.get_transactions = AsyncMock(return_value=transactions)
    if bills_side_effect is not None:
        mock.get_bills = AsyncMock(side_effect=bills_side_effect)
    else:
        mock.get_bills = AsyncMock(return_value=bills)
    return mock


def _patch_sync_helpers():
    """Common context managers for sync tests — silences out-of-scope helpers."""
    return (
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    )


@pytest.mark.asyncio
async def test_sync_persists_bills_for_credit_card_account(
    session: AsyncSession, test_user, test_workspace,
):
    """First sync of a CC account upserts bills returned by /bills."""
    from app.models.credit_card_bill import CreditCardBill

    conn = await _make_connection(session, test_user.id, "Bills Bank")
    bills = [
        BillData(
            external_id="bill-1",
            due_date=date(2026, 4, 15),
            total_amount=Decimal("1500.00"),
            currency="BRL",
            minimum_payment=Decimal("150.00"),
            raw_data={"id": "bill-1"},
        ),
    ]
    mock_provider = _cc_provider_mock(bills=bills, transactions=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.user_id == test_user.id)
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].external_id == "bill-1"
    assert rows[0].due_date == date(2026, 4, 15)
    assert rows[0].total_amount == Decimal("1500.00")
    assert rows[0].minimum_payment == Decimal("150.00")
    assert rows[0].raw_data == {"id": "bill-1"}


@pytest.mark.asyncio
async def test_sync_links_transaction_to_matching_bill(
    session: AsyncSession, test_user, test_workspace,
):
    """Transactions whose bill_external_id matches a synced bill get bill_id
    set and effective_date = bill.due_date (the bank-truth path, issue #92)."""
    from app.models.credit_card_bill import CreditCardBill

    conn = await _make_connection(session, test_user.id, "Linked Bank")
    bill = BillData(
        external_id="bill-99",
        due_date=date(2026, 5, 10),
        total_amount=Decimal("500.00"),
        currency="BRL",
    )
    txn = TransactionData(
        external_id="tx-linked",
        description="AMAZON",
        amount=Decimal("100"),
        date=date(2026, 4, 20),
        type="debit",
        currency="BRL",
        bill_external_id="bill-99",
    )
    mock_provider = _cc_provider_mock(bills=[bill], transactions=[txn])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    bill_row = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.external_id == "bill-99")
    )).scalar_one()
    tx_row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-linked")
    )).scalar_one()
    assert tx_row.bill_id == bill_row.id
    # Bank-truth date wins over local cycle math.
    assert tx_row.effective_date == date(2026, 5, 10)


@pytest.mark.asyncio
async def test_sync_falls_back_to_cycle_math_when_bill_missing(
    session: AsyncSession, test_user, test_workspace,
):
    """A tx with bill_external_id that isn't in the bills feed (older bill,
    bills 4xx, etc.) leaves bill_id null and uses local cycle math —
    nothing about the legacy path may regress."""
    conn = await _make_connection(session, test_user.id, "Cycle Bank")

    # CC account with explicit close/due so cycle math has something to compute
    cc_acc = AccountData(
        external_id="cc-acc-cyc", name="CC", type="credit_card",
        balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28,
    )
    txn = TransactionData(
        external_id="tx-orphan",
        description="ORPHAN",
        amount=Decimal("30"),
        date=date(2026, 4, 5),
        type="debit",
        currency="BRL",
        bill_external_id="bill-not-in-feed",
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[cc_acc])
    mock_provider.get_transactions = AsyncMock(return_value=[txn])
    mock_provider.get_bills = AsyncMock(return_value=[])  # empty feed

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    tx_row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-orphan")
    )).scalar_one()
    assert tx_row.bill_id is None
    # close=20 (>tx_date=5) → cycle ends 2026-04-20, due=28 → effective=2026-04-28
    assert tx_row.effective_date == date(2026, 4, 28)


@pytest.mark.asyncio
async def test_sync_refiles_unlinked_rows_when_the_close_day_changes(
    session: AsyncSession, test_user, test_workspace,
):
    """When the provider reports a new close day, the rows no bill is linked
    to move to the bill the new cycle puts them on, as when the user edits
    the close day. A stale effective_date would keep a purchase on its old
    bill while the bill view also counts it on the new cycle's bill
    (internal QA task 801). A row linked to a bank bill keeps its bill."""
    from app.models.credit_card_bill import CreditCardBill
    from app.services.credit_card_service import apply_effective_date

    conn = await _make_connection(session, test_user.id, "Close Day Bank")

    def provider(close_day):
        mock = AsyncMock()
        mock.refresh_credentials = AsyncMock(return_value={"token": "t"})
        mock.get_accounts = AsyncMock(return_value=[AccountData(
            external_id="cc-close-day", name="CC", type="credit_card",
            balance=Decimal("0"), currency="BRL",
            statement_close_day=close_day, payment_due_day=28,
        )])
        mock.get_transactions = AsyncMock(return_value=[])
        mock.get_bills = AsyncMock(return_value=[])
        return mock

    async def sync(close_day):
        p1, p2, p3 = _patch_sync_helpers()
        with patch(
            "app.services.connection_service.get_provider",
            return_value=provider(close_day),
        ), p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await sync(20)
    account = (await session.execute(
        select(Account).where(Account.external_id == "cc-close-day")
    )).scalar_one()
    bill = CreditCardBill(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        external_id="bill-close-day", due_date=date(2026, 5, 10),
        total_amount=Decimal("10"), currency="BRL",
    )
    session.add(bill)
    await session.flush()
    manual = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description="MANUAL", amount=Decimal("15"), currency="BRL",
        date=date(2026, 4, 22), type="debit", source="manual", status="posted",
    )
    linked = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description="LINKED", amount=Decimal("10"), currency="BRL",
        date=date(2026, 4, 22), type="debit", source="manual", status="posted",
        bill_id=bill.id,
    )
    # A synced row still on the legacy 1970 date: the sync repairs its date
    # and effective_date together only while both are on the sentinel.
    legacy = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description="LEGACY", amount=Decimal("5"), currency="BRL",
        date=date(1970, 12, 31), effective_date=date(1970, 12, 31),
        type="debit", source="sync", status="posted",
    )
    apply_effective_date(manual, account)
    apply_effective_date(linked, account, bill_due_date=bill.due_date)
    session.add_all([manual, linked, legacy])
    await session.commit()
    # Close 20: the cycle of 22/04 closes on 20/05, due 28/05.
    assert manual.effective_date == date(2026, 5, 28)

    await sync(25)

    for tx in (manual, linked, legacy):
        await session.refresh(tx)
    # Close 25: the cycle of 22/04 closes on 25/04, due 28/04.
    assert manual.effective_date == date(2026, 4, 28)
    assert linked.effective_date == date(2026, 5, 10)
    assert legacy.effective_date == date(1970, 12, 31)


@pytest.mark.asyncio
async def test_sync_swallows_get_bills_error(
    session: AsyncSession, test_user, test_workspace,
):
    """Non-regulado Pluggy connections 4xx on /bills. Sync must keep going
    and persist transactions via the cycle-math fallback."""
    conn = await _make_connection(session, test_user.id, "Err Bank")
    txn = TransactionData(
        external_id="tx-after-bills-fail",
        description="X",
        amount=Decimal("10"),
        date=date(2026, 4, 5),
        type="debit",
        currency="BRL",
    )
    mock_provider = _cc_provider_mock(
        bills=[], transactions=[txn],
        bills_side_effect=RuntimeError("403 Forbidden"),
    )

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        result, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    assert result.status == "active"
    tx_row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-after-bills-fail")
    )).scalar_one()
    assert tx_row.bill_id is None


@pytest.mark.asyncio
async def test_sync_skips_get_bills_for_non_credit_card_account(
    session: AsyncSession, test_user, test_workspace,
):
    """Checking accounts must not hit /bills — saves an HTTP roundtrip and
    avoids 4xx noise on providers that scope bills to credit accounts."""
    conn = await _make_connection(session, test_user.id, "Checking Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="chk-1", name="Checking",
            type="checking", balance=Decimal("100"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    mock_provider.get_bills.assert_not_called()


@pytest.mark.asyncio
async def test_sync_backfills_bill_link_on_existing_transaction(
    session: AsyncSession, test_user, test_workspace,
):
    """A transaction synced before the /bills feature must self-heal: on the
    next sync, when the matching bill is in the feed, bill_id and
    effective_date pick up the bank-truth values without re-inserting."""
    from app.models.credit_card_bill import CreditCardBill

    conn = await _make_connection(session, test_user.id, "Backfill Bank")
    txn_v0 = TransactionData(
        external_id="tx-preexisting",
        description="OLD CHARGE",
        amount=Decimal("75"),
        date=date(2026, 4, 6),
        type="debit",
        currency="BRL",
        bill_external_id="bill-future-1",
    )

    # First sync — no bills returned yet (simulates pre-feature state)
    mock_provider = _cc_provider_mock(bills=[], transactions=[txn_v0])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    pre = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-preexisting")
    )).scalar_one()
    assert pre.bill_id is None  # not linked yet

    # Second sync — same tx, but now /bills returns a matching bill
    bill = BillData(
        external_id="bill-future-1",
        due_date=date(2026, 5, 10),
        total_amount=Decimal("75"),
        currency="BRL",
    )
    mock_provider.get_bills = AsyncMock(return_value=[bill])
    mock_provider.get_transactions = AsyncMock(return_value=[txn_v0])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    bill_row = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.external_id == "bill-future-1")
    )).scalar_one()
    post = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-preexisting")
    )).scalar_one()
    # Same tx row, now linked + effective_date follows the bill due date.
    assert post.id == pre.id
    assert post.bill_id == bill_row.id
    assert post.effective_date == date(2026, 5, 10)


@pytest.mark.asyncio
async def test_sync_relinks_transaction_when_bank_moves_it_to_another_bill(
    session: AsyncSession, test_user, test_workspace,
):
    """If the bank later re-buckets a tx (chargeback, billing dispute), the
    next sync must update bill_id and effective_date — same row, new link."""
    from app.models.credit_card_bill import CreditCardBill

    conn = await _make_connection(session, test_user.id, "Relink Bank")

    bill_a = BillData(
        external_id="bill-a", due_date=date(2026, 4, 10),
        total_amount=Decimal("40"), currency="BRL",
    )
    bill_b = BillData(
        external_id="bill-b", due_date=date(2026, 5, 10),
        total_amount=Decimal("40"), currency="BRL",
    )

    txn_to_a = TransactionData(
        external_id="tx-relink", description="X",
        amount=Decimal("40"), date=date(2026, 3, 15), type="debit",
        currency="BRL", bill_external_id="bill-a",
    )
    mock_provider = _cc_provider_mock(bills=[bill_a, bill_b], transactions=[txn_to_a])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # Bank moves the tx to bill_b on the next sync
    txn_to_b = TransactionData(
        external_id="tx-relink", description="X",
        amount=Decimal("40"), date=date(2026, 3, 15), type="debit",
        currency="BRL", bill_external_id="bill-b",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[txn_to_b])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    bill_b_row = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.external_id == "bill-b")
    )).scalar_one()
    tx = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-relink")
    )).scalar_one()
    assert tx.bill_id == bill_b_row.id
    assert tx.effective_date == date(2026, 5, 10)


@pytest.mark.asyncio
async def test_sync_creates_synthetic_transactions_for_finance_charges(
    session: AsyncSession, test_user, test_workspace,
):
    """A bill carrying IOF / multa / juros lines that don't exist as standalone
    transactions must yield synthetic txs so the cycle sum reconciles to
    bill.total_amount (issue #92)."""
    conn = await _make_connection(session, test_user.id, "Charges Bank")
    bill = BillData(
        external_id="bill-fc-1",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("232.76"),
        currency="BRL",
        raw_data={
            "id": "bill-fc-1",
            "financeCharges": [
                {"id": "fc-iof", "type": "IOF", "amount": 0.91, "additionalInfo": "IOF de atraso"},
                {"id": "fc-fee", "type": "LATE_PAYMENT_FEE", "amount": 4.5, "additionalInfo": "Multa de atraso"},
                {"id": "fc-int", "type": "LATE_PAYMENT_REMUNERATIVE_INTEREST", "amount": 3.46, "additionalInfo": "Juros de atraso"},
            ],
        },
    )
    mock_provider = _cc_provider_mock(bills=[bill], transactions=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction)
        .where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
        .order_by(Transaction.amount)
    )).scalars().all()
    assert len(rows) == 3
    amounts = sorted(float(r.amount) for r in rows)
    assert amounts == [0.91, 3.46, 4.5]
    descriptions = {r.description for r in rows}
    assert descriptions == {"IOF de atraso", "Multa de atraso", "Juros de atraso"}
    # All linked to the bill, dated to its due_date, marked as debits.
    for r in rows:
        assert r.bill_id is not None
        assert r.date == date(2026, 4, 15)
        assert r.effective_date == date(2026, 4, 15)
        assert r.type == "debit"
        assert r.external_id is not None
        assert r.external_id.startswith("bill_charge:bill-fc-1:")


@pytest.mark.asyncio
async def test_sync_dates_charges_at_cycle_close_when_close_day_known(
    session: AsyncSession, test_user, test_workspace,
):
    """Synthetic finance charges should be dated at the cycle close (the
    bank's snapshot moment) rather than the bill's due date — otherwise
    they'd appear chronologically AFTER the user's payment in the tx list,
    which doesn't match real bank semantics. effective_date stays at
    due_date for accrual aggregation."""
    conn = await _make_connection(session, test_user.id, "CloseDateBank")
    # CC account with explicit close=12, due=18 (Goldinho-style)
    cc = AccountData(
        external_id="cd-acc", name="CC", type="credit_card",
        balance=Decimal("0"), currency="BRL",
        statement_close_day=12, payment_due_day=18,
    )
    bill = BillData(
        external_id="bill-cd",
        due_date=date(2026, 2, 18),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-cd",
            "financeCharges": [
                {"id": "fc-1", "type": "IOF", "amount": 0.91, "additionalInfo": "IOF"},
            ],
        },
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[cc])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[bill])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    tx = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
    )).scalar_one()
    # Close = the most recent close_day on or before due — same month here.
    assert tx.date == date(2026, 2, 12)
    # Accrual bucketing still anchors on bill.due_date.
    assert tx.effective_date == date(2026, 2, 18)


@pytest.mark.asyncio
async def test_sync_skips_carry_over_balance_finance_charge(
    session: AsyncSession, test_user, test_workspace,
):
    """`Saldo em atraso` is the prior bill's unpaid balance carried into this
    bill — informational only, NOT part of bill.total_amount, so we must not
    materialize it as a tx (would double-count the user's debt)."""
    conn = await _make_connection(session, test_user.id, "SaldoBank")
    bill = BillData(
        external_id="bill-saldo",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("229.26"),
        currency="BRL",
        raw_data={
            "id": "bill-saldo",
            "financeCharges": [
                {"id": "x1", "type": "OTHER", "amount": 223.9, "additionalInfo": "Saldo em atraso"},
                {"id": "x2", "type": "IOF", "amount": 0.87, "additionalInfo": "IOF de atraso"},
            ],
        },
    )
    mock_provider = _cc_provider_mock(bills=[bill], transactions=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].description == "IOF de atraso"
    assert float(rows[0].amount) == 0.87


@pytest.mark.asyncio
async def test_sync_skips_juros_aggregate_finance_charge(
    session: AsyncSession, test_user, test_workspace,
):
    """`Juros de dívida encerrada` is an aggregate that equals the sum of the
    detailed late-charge lines Pluggy ALSO emits — including it would
    double-count by ~one charge worth."""
    conn = await _make_connection(session, test_user.id, "AggBank")
    bill = BillData(
        external_id="bill-agg",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100.00"),
        currency="BRL",
        raw_data={
            "id": "bill-agg",
            "financeCharges": [
                {"id": "a1", "type": "OTHER", "amount": 5.37, "additionalInfo": "Juros de dívida encerrada"},
                {"id": "a2", "type": "IOF", "amount": 0.87, "additionalInfo": "IOF de atraso"},
                {"id": "a3", "type": "LATE_PAYMENT_FEE", "amount": 4.5, "additionalInfo": "Multa de atraso"},
            ],
        },
    )
    mock_provider = _cc_provider_mock(bills=[bill], transactions=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
    )).scalars().all()
    descriptions = {r.description for r in rows}
    # Aggregate is dropped; the two detailed lines remain.
    assert descriptions == {"IOF de atraso", "Multa de atraso"}


@pytest.mark.asyncio
async def test_sync_finance_charges_are_idempotent(
    session: AsyncSession, test_user, test_workspace,
):
    """Re-syncing the same bill must not duplicate synthetic charges."""
    conn = await _make_connection(session, test_user.id, "IdemFC")
    bill = BillData(
        external_id="bill-idem-fc",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-idem-fc",
            "financeCharges": [
                {"id": "fc-1", "type": "IOF", "amount": 1.23, "additionalInfo": "IOF de atraso"},
            ],
        },
    )
    mock_provider = _cc_provider_mock(bills=[bill], transactions=[])
    p1, p2, p3 = _patch_sync_helpers()

    for _ in range(2):
        with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
             p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
    )).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_sync_removes_orphaned_finance_charges_on_resync(
    session: AsyncSession, test_user, test_workspace,
):
    """If a charge disappears from the bill on the next sync (e.g. bank
    reversed it), the synthetic tx must be removed."""
    conn = await _make_connection(session, test_user.id, "OrphFC")
    bill_v1 = BillData(
        external_id="bill-orph",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-orph",
            "financeCharges": [
                {"id": "fc-keep", "type": "IOF", "amount": 1.0, "additionalInfo": "IOF"},
                {"id": "fc-drop", "type": "LATE_PAYMENT_FEE", "amount": 4.5, "additionalInfo": "Multa"},
            ],
        },
    )
    mock_provider = _cc_provider_mock(bills=[bill_v1], transactions=[])
    p1, p2, p3 = _patch_sync_helpers()

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # Second sync — the LATE_PAYMENT_FEE charge is gone (bank reversed it)
    bill_v2 = BillData(
        external_id="bill-orph",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-orph",
            "financeCharges": [
                {"id": "fc-keep", "type": "IOF", "amount": 1.0, "additionalInfo": "IOF"},
            ],
        },
    )
    mock_provider.get_bills = AsyncMock(return_value=[bill_v2])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source != "opening_balance",
        )
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].external_id is not None
    assert "fc-keep" in rows[0].external_id


def _charges_bill() -> BillData:
    """A bill whose finance charges the card also lists as transactions, as
    in #1258: the synthetic descriptions are Pluggy's `additionalInfo`."""
    return BillData(
        external_id="bill-twins",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("200"),
        currency="BRL",
        raw_data={
            "id": "bill-twins",
            "financeCharges": [
                {"id": "fc-iof", "type": "IOF", "amount": 1.37,
                 "additionalInfo": "financial_interest_iof"},
                {"id": "fc-int", "type": "OTHER", "amount": 18.42,
                 "additionalInfo": "financial_interest"},
                {"id": "fc-late", "type": "LATE_PAYMENT_INTEREST", "amount": 2.10,
                 "additionalInfo": "late_fee"},
                {"id": "fc-pen", "type": "LATE_PAYMENT_FEE", "amount": 4.50,
                 "additionalInfo": "late_penalty"},
            ],
        },
    )


def _charge_txns() -> list[TransactionData]:
    """The same four charges as regular card transactions on that bill."""
    return [
        TransactionData(
            external_id=f"tx-{key}", description=description, amount=Decimal(amount),
            date=date(2026, 4, 8), type="debit", currency="BRL",
            bill_external_id="bill-twins",
        )
        for key, description, amount in [
            ("iof", "IOF do rotativo", "1.37"),
            ("int", "Juros do rotativo", "18.42"),
            ("late", "Juros por atraso", "2.10"),
            ("pen", "Multa por atraso", "4.50"),
        ]
    ]


async def _cc_rows(session, user_id) -> list[Transaction]:
    return list((await session.execute(
        select(Transaction)
        .where(
            Transaction.user_id == user_id,
            Transaction.source != "opening_balance",
        )
        .order_by(Transaction.amount, Transaction.external_id)
    )).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("first_sync_has_txns", [True, False], ids=["together", "txns-later"])
async def test_sync_skips_finance_charges_the_card_lists_as_transactions(
    session: AsyncSession, test_user, test_workspace, first_sync_has_txns,
):
    """A finance charge the card already lists as a transaction on the bill
    is not materialized again, whether the transaction arrives in the same
    sync as the bill or in a later one, and repeated syncs keep it that way
    (#1258)."""
    conn = await _make_connection(session, test_user.id, "Twins Bank")
    mock_provider = _cc_provider_mock(
        bills=[_charges_bill()],
        transactions=_charge_txns() if first_sync_has_txns else [],
    )
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
    mock_provider.get_transactions = AsyncMock(return_value=_charge_txns())
    for _ in range(2):
        with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
             p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = await _cc_rows(session, test_user.id)
    assert [(row.external_id, row.amount) for row in rows] == [
        ("tx-iof", Decimal("1.37")),
        ("tx-late", Decimal("2.10")),
        ("tx-pen", Decimal("4.50")),
        ("tx-int", Decimal("18.42")),
    ]


@pytest.mark.asyncio
async def test_sync_keeps_finance_charges_the_card_does_not_list(
    session: AsyncSession, test_user, test_workspace,
):
    """Only the charges with a transaction lose their synthetic row. A
    charge with none, a purchase of the same amount that is no finance
    charge, and a charge transaction the user ignored all leave the
    synthetic row in place."""
    conn = await _make_connection(session, test_user.id, "Partial Bank")
    txns = [
        _charge_txns()[0],  # IOF do rotativo, 1.37
        TransactionData(
            external_id="tx-shop", description="Padaria Central", amount=Decimal("18.42"),
            date=date(2026, 4, 8), type="debit", currency="BRL",
            bill_external_id="bill-twins",
        ),
        _charge_txns()[3],  # Multa por atraso, 4.50
    ]
    mock_provider = _cc_provider_mock(bills=[_charges_bill()], transactions=txns)
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
    penalty = next(
        row for row in await _cc_rows(session, test_user.id) if row.external_id == "tx-pen"
    )
    penalty.is_ignored = True
    await session.commit()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = await _cc_rows(session, test_user.id)
    assert [row.external_id for row in rows] == [
        "tx-iof",
        "bill_charge:bill-twins:fc-late",
        "bill_charge:bill-twins:fc-pen",
        "tx-pen",
        "bill_charge:bill-twins:fc-int",
        "tx-shop",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_sync_has_txns", [True, False], ids=["together", "txns-later"])
async def test_sync_skips_finance_charges_split_across_transactions(
    session: AsyncSession, test_user, test_workspace, first_sync_has_txns,
):
    """A finance charge the card lists as several transactions that add up
    to it is not materialized again, and an exact twin is not taken apart
    to cover another charge (#1719)."""
    conn = await _make_connection(session, test_user.id, "Split Bank")
    bill = BillData(
        external_id="bill-split",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("174.11"),
        currency="BRL",
        raw_data={
            "id": "bill-split",
            "financeCharges": [
                {"id": "fc-pen", "type": "LATE_PAYMENT_FEE", "amount": 2.39},
                {"id": "fc-con", "type": "OTHER", "amount": 0.45,
                 "additionalInfo": "Encargos contratuais"},
                {"id": "fc-int", "type": "LATE_PAYMENT_INTEREST", "amount": 0.04},
                {"id": "fc-iof", "type": "IOF", "amount": 0.01},
            ],
        },
    )
    txns = [
        TransactionData(
            external_id=f"tx-{key}", description=description, amount=Decimal(amount),
            date=date(2026, 4, 8), type="debit", currency="BRL",
            bill_external_id="bill-split",
        )
        for key, description, amount in [
            ("pen", "Multa por atraso", "2.39"),
            ("con1", "Encargos contratuais", "0.11"),
            ("con2", "Encargos contratuais", "0.34"),
            ("int1", "Juros de mora", "0.03"),
            ("int2", "Juros de mora", "0.01"),
            ("iof", "IOF diario", "0.01"),
        ]
    ]
    mock_provider = _cc_provider_mock(
        bills=[bill], transactions=txns if first_sync_has_txns else [],
    )
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider),          p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
    mock_provider.get_transactions = AsyncMock(return_value=txns)
    for _ in range(2):
        with patch("app.services.connection_service.get_provider", return_value=mock_provider),              p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = await _cc_rows(session, test_user.id)
    assert sorted((row.external_id or "") for row in rows) == sorted(
        f"tx-{key}" for key in ["pen", "con1", "con2", "int1", "int2", "iof"]
    )
    assert sum(row.amount for row in rows) == Decimal("2.89")


@pytest.mark.asyncio
async def test_sync_keeps_finance_charge_whose_parts_do_not_add_up(
    session: AsyncSession, test_user, test_workspace,
):
    """Charge transactions that don't add up to a charge leave its
    synthetic row in place."""
    conn = await _make_connection(session, test_user.id, "Short Bank")
    bill = BillData(
        external_id="bill-short",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-short",
            "financeCharges": [
                {"id": "fc-con", "type": "OTHER", "amount": 0.45,
                 "additionalInfo": "Encargos contratuais"},
            ],
        },
    )
    txns = [
        TransactionData(
            external_id=f"tx-{key}", description="Encargos contratuais",
            amount=Decimal(amount), date=date(2026, 4, 8), type="debit",
            currency="BRL", bill_external_id="bill-short",
        )
        for key, amount in [("con1", "0.11"), ("con2", "0.30")]
    ]
    mock_provider = _cc_provider_mock(bills=[bill], transactions=txns)
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider),          p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = await _cc_rows(session, test_user.id)
    assert sorted((row.external_id or "") for row in rows) == [
        "bill_charge:bill-short:fc-con", "tx-con1", "tx-con2",
    ]


@pytest.mark.asyncio
async def test_sync_cleanup_does_not_reuse_a_row_an_exact_twin_took(
    session: AsyncSession, test_user, test_workspace,
):
    """The transaction an exact twin carries is not combined again in the
    after-sync cleanup to cover another charge whose parts don't add up."""
    conn = await _make_connection(session, test_user.id, "Reuse Bank")
    bill = BillData(
        external_id="bill-reuse",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-reuse",
            "financeCharges": [
                {"id": "fc-iof", "type": "IOF", "amount": 0.30},
                {"id": "fc-int", "type": "LATE_PAYMENT_INTEREST", "amount": 0.50},
            ],
        },
    )
    txns = [
        TransactionData(
            external_id=f"tx-{key}", description=description, amount=Decimal(amount),
            date=date(2026, 4, 8), type="debit", currency="BRL",
            bill_external_id="bill-reuse",
        )
        for key, description, amount in [
            ("iof", "IOF diario", "0.30"),
            ("int", "Juros de mora", "0.20"),
        ]
    ]
    mock_provider = _cc_provider_mock(bills=[bill], transactions=txns)
    p1, p2, p3 = _patch_sync_helpers()
    for _ in range(2):
        with patch("app.services.connection_service.get_provider", return_value=mock_provider),              p1, p2, p3:
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = await _cc_rows(session, test_user.id)
    assert sorted((row.external_id or "") for row in rows) == [
        "bill_charge:bill-reuse:fc-int", "tx-int", "tx-iof",
    ]


@pytest.mark.asyncio
async def test_sync_finds_finance_charge_parts_past_larger_rows(
    session: AsyncSession, test_user, test_workspace,
):
    """Rows larger than a charge don't use up the candidate cap, so split
    rows that come after many of them are still matched."""
    conn = await _make_connection(session, test_user.id, "Many IOF Bank")
    bill = BillData(
        external_id="bill-many",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100"),
        currency="BRL",
        raw_data={
            "id": "bill-many",
            "financeCharges": [
                {"id": "fc-con", "type": "OTHER", "amount": 0.45,
                 "additionalInfo": "Encargos contratuais"},
            ],
        },
    )
    rows_in = [(f"iof{i:02d}", "IOF compra exterior", "1.00") for i in range(16)]
    rows_in += [("con1", "Encargos contratuais", "0.11"),
                ("con2", "Encargos contratuais", "0.34")]
    txns = [
        TransactionData(
            external_id=f"tx-{key}", description=description, amount=Decimal(amount),
            date=date(2026, 4, 8), type="debit", currency="BRL",
            bill_external_id="bill-many",
        )
        for key, description, amount in rows_in
    ]
    mock_provider = _cc_provider_mock(bills=[bill], transactions=txns)
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider),          p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = await _cc_rows(session, test_user.id)
    assert sorted((row.external_id or "") for row in rows) == sorted(
        f"tx-{key}" for key, _, _ in rows_in
    )


@pytest.mark.asyncio
async def test_sync_does_not_overwrite_manual_effective_bill_date(
    session: AsyncSession, test_user, test_workspace,
):
    """When the user has manually set effective_bill_date on a tx, the next
    sync must NOT relink bill_id or recompute effective_date — the user is
    explicitly overriding the auto bucketing (issue #92, LucasFidelis idea)."""
    from datetime import date as _date_

    conn = await _make_connection(session, test_user.id, "OverrideBank")

    bill_a = BillData(
        external_id="bill-A", due_date=_date_(2026, 4, 5),
        total_amount=Decimal("100"), currency="BRL",
    )
    txn = TransactionData(
        external_id="tx-overridden",
        description="X",
        amount=Decimal("50"),
        date=_date_(2026, 3, 20),
        type="debit",
        currency="BRL",
        bill_external_id="bill-A",  # Pluggy says: belongs to bill A
    )
    mock_provider = _cc_provider_mock(bills=[bill_a], transactions=[txn])
    p1, p2, p3 = _patch_sync_helpers()

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # User overrides: this tx belongs to a different bill (May 5, manually).
    tx_row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-overridden")
    )).scalar_one()
    bill_a_row_id = tx_row.bill_id  # link from sync
    tx_row.effective_bill_date = _date_(2026, 5, 5)
    tx_row.reporting_date_override = _date_(2026, 2, 28)
    tx_row.bill_id = None  # user manually unlinked
    tx_row.effective_date = _date_(2026, 5, 5)
    await session.commit()

    # Re-sync — provider still says bill A. Override must be preserved.
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    tx_row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "tx-overridden")
    )).scalar_one()
    assert tx_row.effective_bill_date == _date_(2026, 5, 5)
    assert tx_row.reporting_date_override == _date_(2026, 2, 28)
    assert tx_row.bill_id is None  # not re-linked to A
    assert tx_row.effective_date == _date_(2026, 5, 5)
    assert bill_a_row_id is not None  # sanity: A had been linked initially


@pytest.mark.asyncio
async def test_sync_updates_existing_bill_idempotently(
    session: AsyncSession, test_user, test_workspace,
):
    """A second sync that returns the same bill id with updated totals must
    update in place, not insert a duplicate (the unique(account_id,
    external_id) constraint would fail otherwise)."""
    from app.models.credit_card_bill import CreditCardBill

    conn = await _make_connection(session, test_user.id, "Idem Bank")
    bill_v1 = BillData(
        external_id="bill-idem",
        due_date=date(2026, 4, 15),
        total_amount=Decimal("100.00"),
        currency="BRL",
    )
    mock_provider = _cc_provider_mock(bills=[bill_v1], transactions=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    # Second sync: same id, new totals (e.g. mid-cycle adjustment)
    bill_v2 = BillData(
        external_id="bill-idem",
        due_date=date(2026, 4, 16),
        total_amount=Decimal("125.50"),
        currency="BRL",
    )
    mock_provider.get_bills = AsyncMock(return_value=[bill_v2])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.user_id == test_user.id)
    )).scalars().all()
    assert len(rows) == 1, "second sync must not duplicate the row"
    assert rows[0].due_date == date(2026, 4, 16)
    assert rows[0].total_amount == Decimal("125.50")


# ---------------------------------------------------------------------------
# Synced-transaction duplicate prevention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_dedupes_pending_posted_twin_in_same_fetch(
    session: AsyncSession, test_user, test_workspace,
):
    """A provider emits the same operation twice in a single fetch — once
    pending (the scheduled row) and once posted (the executed row) — under
    two different external_ids. Only the posted row must land."""
    conn = await _make_connection(session, test_user.id, "Twin Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="twin-acc-1", name="Conta Corrente",
            type="checking", balance=Decimal("1000"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="provider-id-pending",
            description="INVESTIMENTO/OPERACAOB3* - DOCTO: 8162",
            amount=Decimal("943.23"), date=date(2026, 4, 20),
            type="debit", currency="BRL", status="pending",
        ),
        TransactionData(
            external_id="provider-id-posted",
            description="INVESTIMENTO/OPERACAOB3* - DOCTO: 1270397",
            amount=Decimal("943.23"), date=date(2026, 4, 20),
            type="debit", currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 1, "pending+posted twin must collapse to a single row"
    assert rows[0].status == "posted"
    assert rows[0].external_id == "provider-id-posted"


@pytest.mark.asyncio
async def test_sync_dedupes_pending_posted_twin_with_identical_descriptions(
    session: AsyncSession, test_user, test_workspace,
):
    """Same case as above but the descriptions are byte-identical — the
    status differential alone is enough to collapse them."""
    conn = await _make_connection(session, test_user.id, "Identical Desc Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="id-acc-1", name="Conta",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="provider-pending",
            description="PIX AGENDADO BENEFICIARIO XYZ",
            amount=Decimal("250.00"), date=date(2026, 4, 22),
            type="debit", currency="BRL", status="pending",
        ),
        TransactionData(
            external_id="provider-posted",
            description="PIX AGENDADO BENEFICIARIO XYZ",
            amount=Decimal("250.00"), date=date(2026, 4, 22),
            type="debit", currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "posted"


@pytest.mark.asyncio
async def test_sync_keeps_unrelated_pending_and_posted_with_different_descriptions(
    session: AsyncSession, test_user, test_workspace,
):
    """Two unrelated transactions that happen to share a date and amount —
    one pending, one posted, completely different merchants — must NOT be
    collapsed. The description-similarity guard protects against this
    false positive."""
    conn = await _make_connection(session, test_user.id, "Unrelated Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="unr-acc-1", name="Conta",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="unrelated-pending",
            description="STARBUCKS COFFEE",
            amount=Decimal("25.00"), date=date(2026, 4, 22),
            type="debit", currency="BRL", status="pending",
        ),
        TransactionData(
            external_id="unrelated-posted",
            description="UBER TRIP",
            amount=Decimal("25.00"), date=date(2026, 4, 22),
            type="debit", currency="BRL", status="posted",
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 2, "unrelated transactions must not be collapsed"


@pytest.mark.asyncio
async def test_sync_upgrades_pending_to_posted_when_twin_arrives(
    session: AsyncSession, test_user, test_workspace,
):
    """When the pending row was synced first and the posted twin arrives on
    the next sync with a different external_id, the existing row must be
    upgraded in place — not duplicated."""
    conn = await _make_connection(session, test_user.id, "Twin Upgrade Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="up-acc-1", name="Conta",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    pending = TransactionData(
        external_id="provider-pending",
        description="PIX AGENDADO - DOCTO: 11111",
        amount=Decimal("100.00"), date=date(2026, 4, 20),
        type="debit", currency="BRL", status="pending", card_masked_number="8172",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[pending])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    pending_row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "provider-pending")
    )).scalar_one()
    pending_row.reporting_date_override = date(2026, 3, 31)
    await session.commit()

    # Second sync: posted twin arrives with a new id and identifier; the
    # pending row is also still in the feed (providers don't always drop the
    # scheduled row immediately).
    posted = TransactionData(
        external_id="provider-posted",
        description="PIX AGENDADO - DOCTO: 22222",
        amount=Decimal("100.00"), date=date(2026, 4, 20),
        type="debit", currency="BRL", status="posted", card_masked_number="2338",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[pending, posted])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 1, "pending+posted twins must collapse to one row"
    # Posted truth wins: status flipped and external_id swapped to the new one
    # so subsequent syncs match by id.
    assert rows[0].status == "posted"
    assert rows[0].external_id == "provider-posted"
    assert rows[0].card_masked_number == "2338"
    assert rows[0].reporting_date_override == date(2026, 3, 31)


def _sync_patches(mock_provider):
    return (
        patch("app.services.connection_service.get_provider", return_value=mock_provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    )


def _eur_checking_provider(account_id: str) -> AsyncMock:
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id=account_id, name="Girokonto",
            type="checking", balance=Decimal("0"), currency="EUR",
        ),
    ])
    return mock_provider


@pytest.mark.parametrize(
    "stored, booked",
    [
        ("mandatereference:,creditorid:,remittanceinformation:REWE", "REWE"),
        ("mandatereference:,creditorid:,remittanceinformation:REWE SAGT", "REWE SAGT"),
        (
            "mandatereference:4M5J,creditorid:DE98ZZZ09999999999,"
            "remittanceinformation:REWE SAGT DANKE",
            "REWE SAGT DANKE",
        ),
    ],
)
@pytest.mark.asyncio
async def test_sync_settles_a_pending_row_stored_with_the_ing_sepa_prefix(
    session: AsyncSession, test_user, test_workspace, stored, booked,
):
    """A pending row stored before #1910 still carries ING's SEPA key prefix.
    When its booked entry arrives with the clean text, the prefix must not
    keep the two apart: short texts fell under the overlap threshold."""
    conn = await _make_connection(session, test_user.id, "ING Prefix Bank")
    mock_provider = _eur_checking_provider("ing-acc-1")
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="ing-pending", description=stored,
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="pending",
        ),
    ])
    p1, p2, p3, p4 = _sync_patches(mock_provider)
    with p1, p2, p3, p4:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="ing-booked", description=booked,
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="posted",
        ),
    ])
    p1, p2, p3, p4 = _sync_patches(mock_provider)
    with p1, p2, p3, p4:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "posted"
    assert rows[0].external_id == "ing-booked"


@pytest.mark.asyncio
async def test_sync_keeps_a_prefixed_pending_row_apart_from_another_merchant(
    session: AsyncSession, test_user, test_workspace,
):
    """Dropping the prefix for the comparison does not loosen it: a booked
    entry from another merchant on the same day and amount stays its own row."""
    conn = await _make_connection(session, test_user.id, "ING Other Merchant Bank")
    mock_provider = _eur_checking_provider("ing-acc-2")
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="ing-pending-2",
            description="mandatereference:,creditorid:,remittanceinformation:REWE",
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="pending",
        ),
        TransactionData(
            external_id="ing-booked-2", description="LIDL",
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="posted",
        ),
    ])
    p1, p2, p3, p4 = _sync_patches(mock_provider)
    with p1, p2, p3, p4:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_sync_keeps_a_pending_row_apart_from_a_longer_name_off_enable_banking(
    session: AsyncSession, test_user, test_workspace,
):
    """Reading a cut merchant name is for Enable Banking holds only: on
    another provider a pending "ALPHA KAFE" and a posted "ALPHAS KAFE" of the
    same day and amount are two purchases."""
    conn = await _make_connection(session, test_user.id, "Other Provider Bank")
    mock_provider = _eur_checking_provider("other-acc-1")
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="other-pending", description="ALPHA KAFE",
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="pending",
        ),
    ])
    p1, p2, p3, p4 = _sync_patches(mock_provider)
    with p1, p2, p3, p4:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="other-pending", description="ALPHA KAFE",
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="pending",
        ),
        TransactionData(
            external_id="other-booked", description="ALPHAS KAFE",
            amount=Decimal("12.40"), date=date(2026, 11, 23),
            type="debit", currency="EUR", status="posted",
        ),
    ])
    p1, p2, p3, p4 = _sync_patches(mock_provider)
    with p1, p2, p3, p4:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
async def test_stale_pending_twin_keeps_the_posted_card_ending(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "Twin Card Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="card-acc-1", name="Conta",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    posted = TransactionData(
        external_id="provider-posted-card",
        description="LOJA TESTE",
        amount=Decimal("50.00"), date=date(2026, 4, 20),
        type="debit", currency="BRL", status="posted", card_masked_number="2338",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[posted])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    stale_pending = TransactionData(
        external_id="provider-stale-pending-card",
        description="LOJA TESTE",
        amount=Decimal("50.00"), date=date(2026, 4, 20),
        type="debit", currency="BRL", status="pending", card_masked_number="8172",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[posted, stale_pending])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    row = (await session.execute(
        select(Transaction).where(Transaction.source == "sync")
    )).scalars().one()
    assert row.status == "posted"
    assert row.card_masked_number == "2338"


@pytest.mark.asyncio
async def test_pending_twin_fills_a_missing_posted_card_ending(
    session: AsyncSession, test_user, test_workspace,
):
    conn = await _make_connection(session, test_user.id, "Twin Fill Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="fill-acc-1", name="Conta",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    posted = TransactionData(
        external_id="provider-posted-nocard",
        description="LOJA TESTE",
        amount=Decimal("50.00"), date=date(2026, 4, 20),
        type="debit", currency="BRL", status="posted",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[posted])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    pending_with_card = TransactionData(
        external_id="provider-pending-withcard",
        description="LOJA TESTE",
        amount=Decimal("50.00"), date=date(2026, 4, 20),
        type="debit", currency="BRL", status="pending", card_masked_number="8172",
    )
    mock_provider.get_transactions = AsyncMock(return_value=[posted, pending_with_card])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    row = (await session.execute(
        select(Transaction).where(Transaction.source == "sync")
    )).scalars().one()
    assert row.status == "posted"
    assert row.card_masked_number == "8172"


@pytest.mark.asyncio
async def test_sync_dedupes_advanced_installment_payment(
    session: AsyncSession, test_user, test_workspace,
):
    """A credit-card installment paid in advance shows up as posted on the
    current bill *and* pending on the next bill. Two different external
    ids, two different bill ids, but same installment fingerprint
    (purchase_date / number / total). Only the posted row must land,
    linked to the current bill."""
    from app.models.credit_card_bill import CreditCardBill

    conn = await _make_connection(session, test_user.id, "Inst Bank")

    bill_current = BillData(
        external_id="bill-current",
        due_date=date(2026, 5, 10),
        total_amount=Decimal("241.50"),
        currency="BRL",
    )
    bill_next = BillData(
        external_id="bill-next",
        due_date=date(2026, 6, 10),
        total_amount=Decimal("241.50"),
        currency="BRL",
    )

    posted_current = TransactionData(
        external_id="provider-inst-posted",
        description="HTM*INAA CONSULTOR 06/12",
        amount=Decimal("241.50"), date=date(2026, 4, 28),
        type="debit", currency="BRL", status="posted",
        installment_number=6, total_installments=12,
        installment_total_amount=Decimal("2898.00"),
        installment_purchase_date=date(2025, 11, 28),
        bill_external_id="bill-current",
    )
    pending_next = TransactionData(
        external_id="provider-inst-pending",
        description="HTM*INAA CONSULTOR 06/12",
        amount=Decimal("241.50"), date=date(2026, 5, 9),
        type="debit", currency="BRL", status="pending",
        installment_number=6, total_installments=12,
        installment_total_amount=Decimal("2898.00"),
        installment_purchase_date=date(2025, 11, 28),
        bill_external_id="bill-next",
    )

    mock_provider = _cc_provider_mock(
        bills=[bill_current, bill_next],
        transactions=[posted_current, pending_next],
    )

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 1, (
        "advanced installment must not double-count: POSTED on current bill "
        "and PENDING on next bill are the same logical charge"
    )
    survivor = rows[0]
    assert survivor.status == "posted"
    assert survivor.installment_number == 6
    assert survivor.total_installments == 12

    bill_current_row = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.external_id == "bill-current")
    )).scalar_one()
    assert survivor.bill_id == bill_current_row.id, (
        "survivor must stay linked to the bill that actually paid the installment"
    )


@pytest.mark.asyncio
async def test_sync_dedupes_advanced_installment_when_pending_lands_first(
    session: AsyncSession, test_user, test_workspace,
):
    """Same as the previous test but the pending next-bill row arrives
    before the posted current-bill row in the fetch list. Order must not
    matter — posted still wins."""
    conn = await _make_connection(session, test_user.id, "Inst Order Bank")

    bill_current = BillData(
        external_id="bill-current-2",
        due_date=date(2026, 5, 10),
        total_amount=Decimal("100"), currency="BRL",
    )
    bill_next = BillData(
        external_id="bill-next-2",
        due_date=date(2026, 6, 10),
        total_amount=Decimal("100"), currency="BRL",
    )

    pending = TransactionData(
        external_id="provider-pend-first",
        description="LIVRARIA SARAIVA 03/06",
        amount=Decimal("50.00"), date=date(2026, 5, 5),
        type="debit", currency="BRL", status="pending",
        installment_number=3, total_installments=6,
        installment_total_amount=Decimal("300.00"),
        installment_purchase_date=date(2026, 3, 5),
        bill_external_id="bill-next-2",
    )
    posted = TransactionData(
        external_id="provider-post-second",
        description="LIVRARIA SARAIVA 03/06",
        amount=Decimal("50.00"), date=date(2026, 4, 28),
        type="debit", currency="BRL", status="posted",
        installment_number=3, total_installments=6,
        installment_total_amount=Decimal("300.00"),
        installment_purchase_date=date(2026, 3, 5),
        bill_external_id="bill-current-2",
    )

    mock_provider = _cc_provider_mock(
        bills=[bill_current, bill_next],
        transactions=[pending, posted],  # pending first
    )

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "posted"
    assert rows[0].external_id == "provider-post-second"


@pytest.mark.asyncio
async def test_sync_keeps_genuine_same_day_repeats(
    session: AsyncSession, test_user, test_workspace,
):
    """Two genuine same-day same-amount transactions with byte-identical
    descriptions and identical statuses must NOT be collapsed — those are
    real repeats (e.g. two identical fares charged on the same day), not
    provider-side duplicates. Guards against false positives in the new
    dedup."""
    conn = await _make_connection(session, test_user.id, "Repeat Bank")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="rep-acc-1", name="Conta",
            type="checking", balance=Decimal("0"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id="uber-1",
            description="UBER TRIP",
            amount=Decimal("25.00"), date=date(2026, 4, 20),
            type="debit", currency="BRL", status="posted",
            raw_data={"posted": 1776643200, "transacted_at": 1776643200},
        ),
        TransactionData(
            external_id="uber-2",
            description="UBER TRIP",
            amount=Decimal("25.00"), date=date(2026, 4, 20),
            type="debit", currency="BRL", status="posted",
            raw_data={"posted": 1776643200, "transacted_at": 1776643200},
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.user_id == test_user.id,
            Transaction.source == "sync",
        )
    )).scalars().all()
    assert {row.external_id for row in rows} == {"uber-1", "uber-2"}


# ---------------------------------------------------------------------------
# SimpleFIN credit-card balance-sign normalization on sync (UPDATE branch)
# ---------------------------------------------------------------------------


async def _make_simplefin_connection(
    session: AsyncSession, user_id: uuid.UUID, name: str = "SimpleFIN Bank",
) -> BankConnection:
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user_id, provider="simplefin",
        external_id=f"ext-sf-{uuid.uuid4().hex[:8]}",
        institution_name=name, credentials={"token": "fake"},
        status="active", last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn


@pytest.mark.asyncio
async def test_sync_normalizes_simplefin_card_balance_to_positive_for_debt(
    session: AsyncSession, test_user, test_workspace,
):
    """SimpleFIN reports a card's debt as a NEGATIVE balance under a "checking"
    label. Once the user has overridden the account type to credit_card, a
    re-sync must store the balance positive-for-debt (Pluggy/Enable convention)
    so the downstream negation yields the right sign instead of double-counting.
    The UPDATE branch keys the normalization off the account's CURRENT type,
    which carries the user override (sync never rewrites `type`)."""
    from app.models.account import Account

    conn = await _make_simplefin_connection(session, test_user.id)
    # Pre-existing account the user already flipped to credit_card. Stored
    # balance is already positive-for-debt from the prior edit.
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id,
        external_id="sf-cc-1", name="SimpleFIN Card", type="credit_card",
        balance=Decimal("500.00"), currency="USD",
    )
    session.add(account)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    # SimpleFIN provider parses every account as type="checking" and reports
    # the raw negative debt balance.
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="sf-cc-1", name="SimpleFIN Card",
            type="checking", balance=Decimal("-650.00"), currency="USD",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    # Incoming -650 (raw SimpleFIN) → stored +650 (positive-for-debt). The user
    # override (type=credit_card) is preserved.
    assert account.type == "credit_card"
    assert account.balance == Decimal("650.00")


@pytest.mark.asyncio
async def test_sync_states_an_enable_banking_card_debt_from_the_stored_limit(
    session: AsyncSession, test_user, test_workspace,
):
    """Enable Banking reports a card's free credit, and the bank may not send
    the limit at all. The limit already stored on the account is what turns
    that into the debt Securo keeps (issue #624)."""
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="enable_banking",
        external_id=f"ext-eb-{uuid.uuid4().hex[:8]}",
        institution_name="mBank", credentials={"session_id": "sess"},
        status="active", last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="card-1", name="mBank Card",
        type="credit_card", balance=Decimal("0.00"), currency="PLN",
        credit_limit=Decimal("5000.00"),
    )
    session.add(account)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id": "sess"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="card-1", name="mBank Card", type="credit_card",
            balance=Decimal("0"), currency="PLN",
            available_credit=Decimal("4900.00"),
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    # 5000 of limit less 4900 still free: the card owes 100, which is what the
    # account balance stores for a liability.
    assert account.balance == Decimal("100.00")
    assert account.credit_limit == Decimal("5000.00")

    # And what the screens read: the same three numbers the bank's app shows.
    from app.services.account_service import get_account_with_balances

    payload = await get_account_with_balances(session, account.id, test_workspace.id)
    assert payload is not None
    assert payload["current_balance"] == pytest.approx(-100.0)
    assert payload["credit_limit"] == pytest.approx(5000.0)
    assert payload["available_credit"] == pytest.approx(4900.0)


@pytest.mark.asyncio
async def test_sync_reads_an_enable_banking_card_on_a_checking_row_as_checking(
    session: AsyncSession, test_user, test_workspace,
):
    """bunq labels its current accounts CARD and reports only their available
    balance. The row is kept as checking, so it stores the balance a checking
    account reads, not the zero debt the card reading gives without a limit."""
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="enable_banking",
        external_id=f"ext-eb-{uuid.uuid4().hex[:8]}",
        institution_name="bunq", credentials={"session_id": "sess"},
        status="active", last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="bunq-1", name="bunq",
        type="checking", balance=Decimal("0.00"), currency="EUR",
    )
    session.add(account)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id": "sess"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="bunq-1", name="bunq", type="credit_card",
            balance=Decimal("0"), currency="EUR",
            available_credit=Decimal("812.50"),
            non_card_balance=Decimal("812.50"),
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.type == "checking"
    assert account.balance == Decimal("812.50")


@pytest.mark.asyncio
async def test_sync_keeps_the_card_reading_on_a_card_row_without_a_limit(
    session: AsyncSession, test_user, test_workspace,
):
    """The non-card reading travels with every Enable Banking card, but a row
    kept as a credit card still stores the debt the card reading states."""
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="enable_banking",
        external_id=f"ext-eb-{uuid.uuid4().hex[:8]}",
        institution_name="mBank", credentials={"session_id": "sess"},
        status="active", last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="card-1", name="mBank Card",
        type="credit_card", balance=Decimal("0.00"), currency="PLN",
    )
    session.add(account)
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id": "sess"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="card-1", name="mBank Card", type="credit_card",
            balance=Decimal("100.00"), currency="PLN",
            available_credit=Decimal("4900.00"),
            non_card_balance=Decimal("-100.00"),
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("100.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["simplefin", "pluggy", "enable_banking"])
@pytest.mark.parametrize("account_type,provider_type,reported,stored", [
    # No override: a checking account keeps the provider's balance verbatim.
    ("checking", "checking", "1234.56", "1234.56"),
    # A loan the bank labels "checking" is debt whichever sign it reports.
    ("loan", "checking", "-650.00", "650.00"),
    ("loan", "checking", "650.00", "650.00"),
    # A loan the bank labels a card, signed either way by the provider.
    ("loan", "credit_card", "-650.00", "650.00"),
    ("loan", "credit_card", "25.00", "25.00"),
])
async def test_sync_preserves_overridden_type_and_normalizes_debt(
    session: AsyncSession, test_user, test_workspace, provider, account_type, provider_type, reported, stored,
):
    """An override survives sync, and a loan always stores its debt positive."""
    from app.models.account import Account
    from app.schemas.account import AccountUpdate
    from app.services.account_service import get_account_with_balances, update_account

    conn = await _make_simplefin_connection(session, test_user.id, "SF Checking")
    conn.provider = provider
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id,
        external_id="sf-chk-1", name="SimpleFIN Checking", type="checking",
        balance=Decimal("0.00"), currency="USD",
    )
    session.add(account)
    await session.commit()
    await update_account(session, account.id, test_workspace.id, AccountUpdate(type=account_type))

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="sf-chk-1", name="SimpleFIN Checking",
            type=provider_type,
            balance=Decimal(reported),
            currency="USD",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.type == account_type
    assert account.balance == Decimal(stored)
    payload = await get_account_with_balances(session, account.id, test_workspace.id)
    assert payload is not None
    # A liability reads as negative money, so the stored debt is positive.
    expected = -float(stored) if account_type == "loan" else float(stored)
    assert payload["current_balance"] == expected


# ---------------------------------------------------------------------------
# _sync_holdings — per-account wallets (issue #345)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_holdings_splits_wallets_per_account(
    session: AsyncSession, test_user, test_workspace,
):
    """Holdings split into one wallet per owning account, backed by the
    account's institution. The legacy connection-keyed wallet is ADOPTED by
    the first account — re-keyed, its untouched auto-name refreshed — so an
    existing user's wallet row survives the upgrade; a wallet the user made
    themselves is never touched."""
    from app.models.asset_group import AssetGroup
    from app.models.institution import Institution
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "First Bank")

    inst = Institution(connection_id=conn.id, name="Second Brokerage")
    session.add(inst)
    await session.flush()
    account = Account(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="acc-1", name="Employer 401(k)",
        type="investment", balance=Decimal("0"), currency="USD",
        institution_id=inst.id,
    )
    session.add(account)

    # Legacy wallet from the one-wallet-per-connection era, holding h-1.
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="First Bank", source="test",
        connection_id=conn.id, external_id=conn.external_id,
    )
    # A wallet the user made themselves — sync must never touch it.
    custom = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="US Stocks", source="manual",
    )
    session.add_all([legacy, custom])
    await session.flush()

    asset_legacy = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, source="test", external_id="h-1",
        name="Apple", type="investment", currency="USD",
        valuation_method="manual", group_id=legacy.id,
    )
    asset_custom = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, source="test", external_id="h-2",
        name="Bonds", type="investment", currency="USD",
        valuation_method="manual", group_id=custom.id,
    )
    session.add_all([asset_legacy, asset_custom])
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="Employer 401(k)",
        ),
        HoldingData(
            external_id="h-2", name="Bonds", currency="USD",
            current_value=Decimal("5"),
            account_external_id="acc-1", account_name="Employer 401(k)",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    groups = (
        await session.execute(select(AssetGroup).where(AssetGroup.user_id == test_user.id))
    ).scalars().all()
    by_name = {g.name: g for g in groups}

    # The legacy wallet was adopted as the per-account wallet: same row,
    # re-keyed, auto-name ("First Bank" == institution label, so untouched
    # by the user) refreshed to the account's, institution backfilled.
    wallet = by_name["Employer 401(k)"]
    assert wallet.id == legacy.id
    assert wallet.external_id == f"{conn.external_id}::acc-1"
    assert wallet.institution_id == inst.id
    assert "First Bank" not in by_name

    await session.refresh(asset_legacy)
    assert asset_legacy.group_id == wallet.id

    # The user's own wallet keeps its asset, even though h-2 was synced.
    await session.refresh(asset_custom)
    assert asset_custom.group_id == custom.id
    assert "US Stocks" in by_name


# ---------------------------------------------------------------------------
# sync_connection — institution wiring (issue #345)
# ---------------------------------------------------------------------------


def _institution_provider(institution_name: str) -> AsyncMock:
    mock = AsyncMock()
    mock.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="acc-1", name="Checking", type="checking",
            balance=Decimal("0"), currency="USD",
            institution_external_id="CON-1", institution_name=institution_name,
        ),
    ])
    mock.get_transactions = AsyncMock(return_value=[])
    mock.get_holdings = AsyncMock(return_value=[])
    mock.get_bills = AsyncMock(return_value=[])
    return mock


@pytest.mark.asyncio
async def test_sync_wires_account_institutions_and_reaps_orphans(
    session: AsyncSession, test_user, test_workspace,
):
    """The account loop backfills institution_id on pre-existing accounts, a
    provider-side rename updates the row in place, rows nothing references
    are reaped, wallet-referenced rows survive, and the connections API
    exposes the link's institutions (review on #654)."""
    from app.models.asset_group import AssetGroup
    from app.models.institution import Institution
    from app.schemas.bank_connection import BankConnectionRead

    conn = await _make_connection(session, test_user.id, "Sync Bank")
    conn_id = conn.id

    # Pre-existing account with no institution yet — must get backfilled.
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="Checking",
        type="checking", balance=Decimal("0"), currency="USD",
    )
    session.add(account)
    account_id = account.id
    # An abandoned identity-drift row: no account or wallet points at it.
    stray = Institution(connection_id=conn_id, name="Old Name Bank")
    # A row only a wallet references — the reap must never touch it.
    kept = Institution(connection_id=conn_id, name="Departed Brokerage")
    session.add_all([stray, kept])
    await session.flush()
    stray_id, kept_id = stray.id, kept.id
    session.add(AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Old 401(k)", source="test", connection_id=conn_id,
        external_id="ext::gone", institution_id=kept_id,
    ))
    await session.commit()

    def _patched(mock):
        return (
            patch("app.services.connection_service.get_provider", return_value=mock),
            patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
            patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
            patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
        )

    p1, p2, p3, p4 = _patched(_institution_provider("Chase"))
    with p1, p2, p3, p4:
        await sync_connection(session, conn_id, test_workspace.id, test_user.id)

    from app.models.institution import Institution as Inst
    inst = (
        await session.execute(select(Inst).where(Inst.external_id == "CON-1"))
    ).scalar_one()
    assert inst.name == "Chase"
    refreshed = await session.get(Account, account_id)
    assert refreshed is not None and refreshed.institution_id == inst.id
    assert refreshed.display_name == "Chase"  # backfilled: had no display_name yet
    assert await session.get(Inst, stray_id) is None  # reaped: nothing references it
    assert await session.get(Inst, kept_id) is not None  # wallet keeps its label

    # Provider-side rename: same row, new name, no new rows.
    p1, p2, p3, p4 = _patched(_institution_provider("Chase Bank"))
    with p1, p2, p3, p4:
        await sync_connection(session, conn_id, test_workspace.id, test_user.id)
    renamed = await session.get(Inst, inst.id)
    assert renamed is not None and renamed.name == "Chase Bank"

    conn_row = (
        await session.execute(select(BankConnection).where(BankConnection.id == conn_id))
    ).scalar_one()
    read = BankConnectionRead.model_validate(conn_row)
    assert {i.name for i in read.institutions} == {"Chase Bank", "Departed Brokerage"}


@pytest.mark.asyncio
async def test_sync_keeps_user_defined_account_display_name(
    session: AsyncSession, test_user, test_workspace,
):
    """A user-chosen display_name is never clobbered by an institution hint,
    even when the account is newly resolved as ambiguous (issue #724)."""
    conn = await _make_connection(session, test_user.id, "Sync Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="Checking",
        display_name="My Checking", type="checking",
        balance=Decimal("0"), currency="USD",
    ))
    await session.commit()

    with patch("app.services.connection_service.get_provider", return_value=_institution_provider("Chase")), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn_id, test_workspace.id, test_user.id)

    refreshed = (
        await session.execute(select(Account).where(Account.external_id == "acc-1"))
    ).scalar_one()
    assert refreshed.display_name == "My Checking"


@pytest.mark.asyncio
async def test_sync_holdings_readopts_orphaned_wallet_after_reconnect(
    session: AsyncSession, test_user, test_workspace,
):
    """Disconnect leaves the legacy wallet with connection_id NULL (SET NULL)
    and reconnects can mint a NEW connection external_id. The lone stale
    plain-keyed wallet is adopted anyway — customization kept, assets in
    place — instead of being emptied and deleted (review round 4 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Recon Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    # The pre-disconnect wallet: connection link severed, external_id intact.
    orphan_wallet = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Recon Bank", source="test",
        connection_id=None, external_id="old-ext",
    )
    session.add(orphan_wallet)
    await session.flush()
    orphan_wallet_id = orphan_wallet.id
    stranded = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=None, source="test", external_id="h-1",
        name="Apple", type="investment", currency="USD",
        valuation_method="manual", group_id=orphan_wallet_id,
    )
    session.add(stranded)
    await session.commit()
    stranded_id = stranded.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "t"})
    await session.commit()

    moved = await session.get(Asset, stranded_id)
    assert moved is not None
    # The stale wallet was adopted as the per-account wallet: same row,
    # re-keyed and re-linked; "Recon Bank" was the untouched auto-name, so
    # it's refreshed to the account's.
    assert moved.group_id == orphan_wallet_id
    wallet = await session.get(AssetGroup, orphan_wallet_id)
    assert wallet is not None
    assert wallet.external_id == f"{conn.external_id}::acc-1"
    assert wallet.connection_id == conn_id
    assert wallet.name == "IRA"


@pytest.mark.asyncio
async def test_sync_holdings_keeps_emptied_wallet_a_goal_tracks(
    session: AsyncSession, test_user, test_workspace,
):
    """Deleting an emptied sync-owned wallet would SET NULL a goal's target
    and CASCADE away collection membership — so referenced wallets survive
    (self-review on #654)."""
    from app.models.asset_group import AssetGroup
    from app.models.goal import Goal
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Goal Bank")

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="acc-1", name="401(k)",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    # Keyed like a per-account wallet of a since-removed account, so the
    # legacy-adoption path (which only considers plain-keyed wallets) doesn't
    # claim it — this test exercises the goal guard on the emptied-wallet
    # delete, not adoption.
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Goal Bank", source="test",
        connection_id=conn.id, external_id="gone::acc-9",
    )
    session.add(legacy)
    await session.flush()
    legacy_id = legacy.id
    asset = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, source="test", external_id="h-1",
        name="Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=legacy_id,
    )
    goal = Goal(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Retire", target_amount=Decimal("1000000"),
        asset_group_id=legacy_id,
    )
    session.add_all([asset, goal])
    await session.commit()
    goal_id = goal.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Fund", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="401(k)",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "t"})
    await session.commit()

    # Asset moved to the per-account wallet, but the goal's wallet survives
    # empty rather than vanishing out from under the goal.
    assert (await session.get(AssetGroup, legacy_id)) is not None
    refreshed_goal = await session.get(Goal, goal_id)
    assert refreshed_goal is not None
    assert refreshed_goal.asset_group_id == legacy_id


@pytest.mark.asyncio
async def test_sync_holdings_adoption_preserves_wallet_customization(
    session: AsyncSession, test_user, test_workspace,
):
    """The maintainer's repro on #654: an existing user's wallet — renamed,
    custom icon/color/position — must survive the first per-account sync as
    the same row with all customization intact, not come back as a default
    wallet. A custom name is never overwritten by adoption."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Fidelity")

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="acc-1", name="Rollover IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    customized = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My Retirement", icon="piggy-bank", color="#FF00AA", position=7,
        source="test", connection_id=conn.id, external_id=conn.external_id,
    )
    session.add(customized)
    await session.flush()
    wallet_id = customized.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, source="test", external_id="h-1",
        name="Index Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=wallet_id,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Index Fund", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="Rollover IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    wallet = await session.get(AssetGroup, wallet_id)
    assert wallet is not None  # same row, not a replacement
    assert wallet.external_id == f"{conn.external_id}::acc-1"  # re-keyed
    assert wallet.name == "My Retirement"  # custom name untouched
    assert wallet.icon == "piggy-bank"
    assert wallet.color == "#FF00AA"
    assert wallet.position == 7
    # No second wallet minted for the account.
    all_synced = (
        await session.execute(select(AssetGroup).where(
            AssetGroup.user_id == test_user.id, AssetGroup.source == "test"))
    ).scalars().all()
    assert [g.id for g in all_synced] == [wallet_id]


def test_wallet_external_id_fits_the_column_deterministically():
    """Over-long composites keep a deterministic digest suffix instead of a
    collision-prone truncation (review round 4 on #654)."""
    from app.services.connection_service import _wallet_external_id

    assert _wallet_external_id("EXT", "acc-1") == "EXT::acc-1"
    assert _wallet_external_id("EXT", None) == "EXT"
    long_a = _wallet_external_id("E" * 250, "a" * 250)
    long_b = _wallet_external_id("E" * 250, "b" * 250)
    assert len(long_a) <= 255 and len(long_b) <= 255
    assert long_a != long_b  # truncation alone would collide these
    assert long_a == _wallet_external_id("E" * 250, "a" * 250)  # deterministic


@pytest.mark.asyncio
async def test_sync_holdings_mixed_hints_stay_stable_across_syncs(
    session: AsyncSession, test_user, test_workspace,
):
    """A payload mixing account-attributed and unattributed holdings must
    reach a steady state: the per-account wallet and the connection-default
    wallet coexist, and a second sync neither re-keys, duplicates, nor
    crashes on the unique (user, source, external_id) index
    (review round 4 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Mixed Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Mixed Bank", source="test",
        connection_id=conn_id, external_id=conn.external_id,
    )
    session.add(legacy)
    await session.commit()
    legacy_id = legacy.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
        # Spec-nonconforming account without an id → no account hint.
        HoldingData(
            external_id="h-2", name="Mystery Fund", currency="USD",
            current_value=Decimal("5"),
        ),
    ]

    for _ in range(2):  # the second pass is the regression
        with patch(
            "app.services.connection_service.get_provider", return_value=mock_provider
        ):
            await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
        await session.commit()

    wallets = (
        await session.execute(select(AssetGroup).where(
            AssetGroup.user_id == test_user.id, AssetGroup.source == "test"))
    ).scalars().all()
    by_key = {w.external_id: w for w in wallets}
    # Steady state: the adopted per-account wallet plus one connection-default
    # wallet for the unattributed holding — no churn, no duplicates.
    assert len(wallets) == 2
    assert set(by_key) == {f"{conn.external_id}::acc-1", conn.external_id}
    assert by_key[f"{conn.external_id}::acc-1"].id == legacy_id  # adopted once


@pytest.mark.asyncio
async def test_sync_holdings_adoption_refreshes_suffixed_auto_names(
    session: AsyncSession, test_user, test_workspace,
):
    """A wallet auto-named "Mixed Bank 2" by _unique_default_name is still an
    untouched auto-name — adoption refreshes it to the account's name, and
    the refresh itself dedupes against existing wallet names
    (review round 4 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Suffix Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="Employer 401(k)",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    # The name a second same-institution connection's wallet gets at creation.
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Suffix Bank 2", source="test",
        connection_id=conn_id, external_id=conn.external_id,
    )
    # A manual wallet already using the account's name — the refresh must
    # dedupe, not duplicate.
    session.add_all([legacy, AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Employer 401(k)", source="manual",
    )])
    await session.commit()
    legacy_id = legacy.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="Employer 401(k)",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    wallet = await session.get(AssetGroup, legacy_id)
    assert wallet is not None
    assert wallet.name == "Employer 401(k) 2"  # refreshed AND deduped


@pytest.mark.asyncio
async def test_sync_holdings_unattributed_first_keeps_default_wallet_key(
    session: AsyncSession, test_user, test_workspace,
):
    """When the unattributed holding claims the connection-default wallet
    first, a later per-account bucket must not adopt (and re-key) that
    just-claimed wallet — provider-controlled payload order must not cause
    churn (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Order Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Order Bank", source="test",
        connection_id=conn_id, external_id=conn.external_id,
    )
    session.add(legacy)
    await session.commit()
    legacy_id = legacy.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        # Unattributed FIRST: the connection-default bucket claims the
        # legacy wallet before the per-account bucket goes looking.
        HoldingData(
            external_id="h-2", name="Mystery Fund", currency="USD",
            current_value=Decimal("5"),
        ),
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]

    for _ in range(2):
        with patch(
            "app.services.connection_service.get_provider", return_value=mock_provider
        ):
            await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
        await session.commit()

    wallets = (
        await session.execute(select(AssetGroup).where(
            AssetGroup.user_id == test_user.id, AssetGroup.source == "test"))
    ).scalars().all()
    by_key = {w.external_id: w for w in wallets}
    assert len(wallets) == 2
    assert set(by_key) == {conn.external_id, f"{conn.external_id}::acc-1"}
    # The claimed default wallet kept its plain key; the per-account wallet
    # is a separate row.
    assert by_key[conn.external_id].id == legacy_id
    assert by_key[f"{conn.external_id}::acc-1"].id != legacy_id


@pytest.mark.asyncio
async def test_sync_holdings_never_adopts_another_connections_orphan(
    session: AsyncSession, test_user, test_workspace,
):
    """A deleted sibling connection's orphaned wallet (connection_id NULL via
    SET NULL, same provider) is not this bank's: it holds none of the assets
    this payload syncs, so a new connection mints its own wallet instead of
    hijacking the orphan and mingling two banks' assets
    (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "New Bank")

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="acc-1", name="Brokerage",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    orphan = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Old Bank", source="test",
        connection_id=None, external_id="old-bank-ext",
    )
    session.add(orphan)
    await session.flush()
    orphan_id = orphan.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=None, source="test", external_id="old-h-1",
        name="Old Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=orphan_id, is_archived=True,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="Brokerage",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    untouched = await session.get(AssetGroup, orphan_id)
    assert untouched is not None
    assert untouched.external_id == "old-bank-ext"
    assert untouched.connection_id is None
    assert untouched.name == "Old Bank"
    minted = await session.scalar(
        select(AssetGroup).where(
            AssetGroup.external_id == f"{conn.external_id}::acc-1")
    )
    assert minted is not None
    assert minted.id != orphan_id


@pytest.mark.asyncio
async def test_sync_holdings_adopts_own_stale_wallet_over_foreign_orphan(
    session: AsyncSession, test_user, test_workspace,
):
    """A reconnect-in-place leaves the bank's wallet linked to the connection
    but on a stale key. It is adopted even when an unrelated orphan coexists —
    the old ambiguity rule would have minted a wallet and reaped the
    customized one (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Recon Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    stale = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My Retirement", source="test",
        connection_id=conn_id, external_id="pre-reconnect-ext",
    )
    foreign = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Old Bank", source="test",
        connection_id=None, external_id="old-bank-ext",
    )
    session.add_all([stale, foreign])
    await session.flush()
    stale_id, foreign_id = stale.id, foreign.id
    # The orphan still holds its old bank's archived asset.
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=None, source="test", external_id="old-h-1",
        name="Old Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=foreign_id, is_archived=True,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    adopted = await session.get(AssetGroup, stale_id)
    assert adopted is not None
    assert adopted.external_id == f"{conn.external_id}::acc-1"
    assert adopted.name == "My Retirement"  # customization kept
    untouched = await session.get(AssetGroup, foreign_id)
    assert untouched is not None
    assert untouched.external_id == "old-bank-ext"


@pytest.mark.asyncio
async def test_sync_holdings_prefers_exact_key_match_over_stale_candidate(
    session: AsyncSession, test_user, test_workspace,
):
    """With the current-keyed legacy wallet AND a stale-keyed wallet both on
    the connection, the exact match wins — without the preference, two
    same-connection candidates would read as ambiguous and mint
    (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Exact Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Exact Bank", source="test",
        connection_id=conn_id, external_id=conn.external_id,
    )
    stale = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Leftover", source="test",
        connection_id=conn_id, external_id="stale-ext",
    )
    session.add_all([legacy, stale])
    await session.flush()
    legacy_id, stale_id = legacy.id, stale.id
    # An asset outside this payload keeps the stale wallet from the reap —
    # the point here is which candidate adoption picks, not the reap.
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="other-h",
        name="Other Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=stale_id,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    adopted = await session.get(AssetGroup, legacy_id)
    assert adopted is not None
    assert adopted.external_id == f"{conn.external_id}::acc-1"
    untouched = await session.get(AssetGroup, stale_id)
    assert untouched is not None
    assert untouched.external_id == "stale-ext"


@pytest.mark.asyncio
async def test_sync_holdings_keyless_reconnect_adopts_stale_wallet(
    session: AsyncSession, test_user, test_workspace,
):
    """Providers whose holdings carry no account hint (Pluggy) get the same
    adoption on reconnect: the customized wallet left on the old item id is
    re-keyed in place instead of being emptied into a fresh default wallet
    and reaped (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Keyless Bank")
    conn_id = conn.id

    wallet = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My Crypto", icon="bitcoin", source="test",
        connection_id=conn_id, external_id="old-item-id",
    )
    session.add(wallet)
    await session.flush()
    wallet_id = wallet.id
    asset = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="h-1",
        name="Bitcoin", type="investment", currency="USD",
        valuation_method="manual", group_id=wallet_id,
    )
    session.add(asset)
    await session.commit()
    asset_id = asset.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Bitcoin", currency="USD",
            current_value=Decimal("10"),
        ),
    ]
    for _ in range(2):
        with patch(
            "app.services.connection_service.get_provider", return_value=mock_provider
        ):
            await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
        await session.commit()

    adopted = await session.get(AssetGroup, wallet_id)
    assert adopted is not None
    assert adopted.external_id == conn.external_id  # re-keyed to the new id
    assert adopted.connection_id == conn_id
    assert adopted.name == "My Crypto"
    assert adopted.icon == "bitcoin"
    kept = await session.get(Asset, asset_id)
    assert kept is not None
    assert kept.group_id == wallet_id


@pytest.mark.asyncio
async def test_sync_holdings_adoption_keeps_name_matching_account(
    session: AsyncSession, test_user, test_workspace,
):
    """When the account is named after the institution, the refreshed
    auto-name equals the wallet's current one — it must not count itself as
    taken and become "Vanguard 2" (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Vanguard")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="Vanguard",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    legacy = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Vanguard", source="test",
        connection_id=conn_id, external_id=conn.external_id,
    )
    session.add(legacy)
    await session.commit()
    legacy_id = legacy.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="Vanguard",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    wallet = await session.get(AssetGroup, legacy_id)
    assert wallet is not None
    assert wallet.name == "Vanguard"


@pytest.mark.asyncio
async def test_sync_holdings_reaps_emptied_unreferenced_wallet(
    session: AsyncSession, test_user, test_workspace,
):
    """The positive half of the reap: a sync-owned wallet emptied by
    re-attribution, tracked by no goal and in no collection, is deleted
    (review round 5 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Reap Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    # A per-account wallet of a since-removed account ("::"-keyed, so the
    # adoption path never claims it).
    old_wallet = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Closed Account", source="test",
        connection_id=conn_id, external_id=f"{conn.external_id}::acc-gone",
    )
    session.add(old_wallet)
    await session.flush()
    old_wallet_id = old_wallet.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="h-1",
        name="Apple", type="investment", currency="USD",
        valuation_method="manual", group_id=old_wallet_id,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        # The holding moved to a different account, emptying the old wallet.
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    assert await session.get(AssetGroup, old_wallet_id) is None


@pytest.mark.asyncio
async def test_sync_holdings_readopts_split_wallet_after_reconnect(
    session: AsyncSession, test_user, test_workspace,
):
    """The keys this PR itself writes must survive a delete/re-add cycle: an
    orphaned per-account wallet on an old connection prefix is matched by its
    "::{account}" suffix and re-keyed in place — not excluded, re-minted, and
    reaped (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Rotate Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    orphan = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My IRA", source="test",
        connection_id=None, external_id="old-conn-ext::acc-1",
    )
    session.add(orphan)
    await session.flush()
    orphan_id = orphan.id
    stranded = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=None, source="test", external_id="h-1",
        name="Apple", type="investment", currency="USD",
        valuation_method="manual", group_id=orphan_id, is_archived=True,
    )
    session.add(stranded)
    await session.commit()
    stranded_id = stranded.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    wallet = await session.get(AssetGroup, orphan_id)
    assert wallet is not None
    assert wallet.external_id == f"{conn.external_id}::acc-1"
    assert wallet.connection_id == conn_id
    assert wallet.name == "My IRA"  # customization kept
    moved = await session.get(Asset, stranded_id)
    assert moved is not None
    assert moved.group_id == orphan_id
    assert moved.is_archived is False


@pytest.mark.asyncio
async def test_sync_holdings_rekeys_split_wallet_after_inplace_reconnect(
    session: AsyncSession, test_user, test_workspace,
):
    """A reconnect-in-place rotates connection.external_id but keeps the
    wallet linked; the suffix match re-keys it under the new prefix
    (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Inplace Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="401(k)",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    stale = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My 401k", icon="target", source="test",
        connection_id=conn_id, external_id="pre-rotation-ext::acc-1",
    )
    session.add(stale)
    await session.commit()
    stale_id = stale.id

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="401(k)",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    wallet = await session.get(AssetGroup, stale_id)
    assert wallet is not None
    assert wallet.external_id == f"{conn.external_id}::acc-1"
    assert wallet.name == "My 401k"
    assert wallet.icon == "target"


@pytest.mark.asyncio
async def test_sync_holdings_hint_loss_does_not_drain_split_wallets(
    session: AsyncSession, test_user, test_workspace,
):
    """One payload with the account ids missing must not empty the
    per-account wallets into the default bucket (the reap would then delete
    them); when the hints return, everything is back to steady state
    (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Hint Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    wallet = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My IRA", source="test",
        connection_id=conn_id, external_id=f"{conn.external_id}::acc-1",
    )
    session.add(wallet)
    await session.flush()
    wallet_id = wallet.id
    asset = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="h-1",
        name="Apple", type="investment", currency="USD",
        valuation_method="manual", group_id=wallet_id,
    )
    session.add(asset)
    await session.commit()
    asset_id = asset.id

    degraded = AsyncMock()
    degraded.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=degraded):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    survivor = await session.get(AssetGroup, wallet_id)
    assert survivor is not None
    assert survivor.external_id == f"{conn.external_id}::acc-1"
    assert survivor.name == "My IRA"
    held = await session.get(Asset, asset_id)
    assert held is not None
    assert held.group_id == wallet_id  # not drained into the default bucket

    healthy = AsyncMock()
    healthy.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("11"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=healthy):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    # Steady state restored: the per-account wallet still owns the asset and
    # the transient default wallet was reaped once emptied of purpose.
    held = await session.get(Asset, asset_id)
    assert held is not None
    assert held.group_id == wallet_id
    wallets = (
        await session.execute(select(AssetGroup).where(
            AssetGroup.user_id == test_user.id, AssetGroup.source == "test"))
    ).scalars().all()
    assert {w.external_id for w in wallets} == {f"{conn.external_id}::acc-1"}


@pytest.mark.asyncio
async def test_sync_holdings_new_account_first_keeps_default_wallet(
    session: AsyncSession, test_user, test_workspace,
):
    """Once per-account wallets exist, the plain-keyed wallet is the live
    connection-default — a new account's bucket running first must mint its
    own wallet, not adopt and re-key the default (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Grow Bank")
    conn_id = conn.id

    for ext, name in (("acc-1", "IRA"), ("acc-2", "Brokerage")):
        session.add(Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            connection_id=conn_id, external_id=ext, name=name,
            type="investment", balance=Decimal("0"), currency="USD",
        ))
    split = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="IRA", source="test",
        connection_id=conn_id, external_id=f"{conn.external_id}::acc-1",
    )
    default = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Misc investments", source="test",
        connection_id=conn_id, external_id=conn.external_id,
    )
    session.add_all([split, default])
    await session.flush()
    split_id, default_id = split.id, default.id
    session.add_all([
        Asset(
            user_id=test_user.id, workspace_id=test_workspace.id,
            connection_id=conn_id, source="test", external_id="h-1",
            name="Apple", type="investment", currency="USD",
            valuation_method="manual", group_id=split_id,
        ),
        Asset(
            user_id=test_user.id, workspace_id=test_workspace.id,
            connection_id=conn_id, source="test", external_id="h-2",
            name="Mystery Fund", type="investment", currency="USD",
            valuation_method="manual", group_id=default_id,
        ),
    ])
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        # The NEW account's holding arrives first.
        HoldingData(
            external_id="h-3", name="Tesla", currency="USD",
            current_value=Decimal("20"),
            account_external_id="acc-2", account_name="Brokerage",
        ),
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
        HoldingData(
            external_id="h-2", name="Mystery Fund", currency="USD",
            current_value=Decimal("5"),
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    kept = await session.get(AssetGroup, default_id)
    assert kept is not None
    assert kept.external_id == conn.external_id  # not hijacked by acc-2
    assert kept.name == "Misc investments"
    minted = await session.scalar(
        select(AssetGroup).where(
            AssetGroup.external_id == f"{conn.external_id}::acc-2")
    )
    assert minted is not None
    assert minted.id not in {split_id, default_id}


@pytest.mark.asyncio
async def test_sync_holdings_never_touches_another_workspaces_wallets(
    session: AsyncSession, test_user, test_workspace,
):
    """A sync stays inside its connection's workspace: another workspace's
    orphan wallet is not adopted, drained, or reaped even when its assets
    overlap the payload (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.models.workspace import Workspace, WorkspaceMember
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Scoped Bank")

    other_ws = Workspace(
        id=uuid.uuid4(), name="Elsewhere", kind="personal",
        created_by_user_id=test_user.id, default_currency="USD", locale="en-US",
    )
    session.add(other_ws)
    await session.flush()
    session.add(WorkspaceMember(
        id=uuid.uuid4(), workspace_id=other_ws.id,
        user_id=test_user.id, role="owner",
    ))
    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    foreign = AssetGroup(
        user_id=test_user.id, workspace_id=other_ws.id,
        name="Other Workspace Wallet", source="test",
        connection_id=None, external_id="old-ext",
    )
    session.add(foreign)
    await session.flush()
    foreign_id = foreign.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=other_ws.id,
        connection_id=None, source="test", external_id="h-1",
        name="Apple", type="investment", currency="USD",
        valuation_method="manual", group_id=foreign_id, is_archived=True,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    untouched = await session.get(AssetGroup, foreign_id)
    assert untouched is not None
    assert untouched.external_id == "old-ext"
    assert untouched.connection_id is None
    assert untouched.workspace_id == other_ws.id
    minted = await session.scalar(
        select(AssetGroup).where(
            AssetGroup.external_id == f"{conn.external_id}::acc-1")
    )
    assert minted is not None
    assert minted.workspace_id == test_workspace.id
    # Asset identity is per workspace, so "h-1" now names one asset in each
    # of them. Look the pair up separately: an unscoped query matches both
    # rows and returns whichever the database hands back first.
    moved = await session.scalar(
        select(Asset).where(
            Asset.external_id == "h-1",
            Asset.workspace_id == test_workspace.id,
        )
    )
    assert moved is not None
    assert moved.group_id == minted.id
    assert moved.is_archived is False
    # The other workspace's asset is left exactly as it was found.
    foreign_asset = await session.scalar(
        select(Asset).where(
            Asset.external_id == "h-1",
            Asset.workspace_id == other_ws.id,
        )
    )
    assert foreign_asset is not None
    assert foreign_asset.group_id == foreign_id
    assert foreign_asset.is_archived is True
    assert foreign_asset.connection_id is None


@pytest.mark.asyncio
async def test_wallet_key_uniqueness_is_enforced_in_the_test_schema(
    session: AsyncSession, test_user, test_workspace,
):
    """The model mirrors migration 034's partial unique index so adoption
    guards are testable: duplicate keys raise, NULL keys don't
    (review round 6 on #654)."""
    from sqlalchemy.exc import IntegrityError

    from app.models.asset_group import AssetGroup

    user_id, ws_id = test_user.id, test_workspace.id
    session.add(AssetGroup(
        user_id=user_id, workspace_id=ws_id,
        name="First", source="test", external_id="dup-key",
    ))
    await session.commit()

    session.add(AssetGroup(
        user_id=user_id, workspace_id=ws_id,
        name="Second", source="test", external_id="dup-key",
    ))
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()

    # The index is partial: NULL keys never collide.
    session.add_all([
        AssetGroup(
            user_id=user_id, workspace_id=ws_id,
            name="Manual A", source="test",
        ),
        AssetGroup(
            user_id=user_id, workspace_id=ws_id,
            name="Manual B", source="test",
        ),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_ensure_group_recovers_when_losing_the_mint_race(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """When a concurrent sync mints the same wallet key between the lookup
    and the flush, the loser's IntegrityError is contained and the winner's
    row is returned (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.asset_group_service import ensure_group_for_connection

    conn = await _make_connection(session, test_user.id, "Race Bank")
    winner = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Winner", source="test",
        connection_id=conn.id, external_id="race-key",
    )
    session.add(winner)
    await session.commit()
    winner_id = winner.id

    real_execute = session.execute
    state = {"missed": False}

    class _Miss:
        def scalar_one_or_none(self):
            return None

    async def racing_execute(stmt, *args, **kwargs):
        # The first lookup misses — the winner's row lands "between" the
        # select and the flush, as a concurrent sync's commit would.
        if not state["missed"]:
            state["missed"] = True
            return _Miss()
        return await real_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(session, "execute", racing_execute)
    group = await ensure_group_for_connection(
        session,
        user_id=test_user.id,
        connection_id=conn.id,
        source="test",
        external_id="race-key",
        default_name="Race Bank",
    )

    assert group.id == winner_id


@pytest.mark.asyncio
async def test_sync_holdings_survives_losing_the_adoption_rekey_race(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """If a concurrent sync claims the wallet key while this one is
    adopting, the re-key's IntegrityError is contained: the candidate is
    left as it was and the winner's wallet is used
    (review round 6 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Adopt Race Bank")
    conn_id = conn.id
    other = await _make_connection(session, test_user.id, "Other Bank")

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    wallet_key = f"{conn.external_id}::acc-1"
    # The concurrent sync's wallet already owns the target key, but hangs
    # off a different connection so it is not an adoption candidate.
    twin = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Twin", source="test",
        connection_id=other.id, external_id=wallet_key,
    )
    # This sync's own stale candidate, picked via the suffix tier.
    stale = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My Stale", source="test",
        connection_id=conn_id, external_id="old-conn-ext::acc-1",
    )
    session.add_all([twin, stale])
    await session.flush()
    twin_id, stale_id = twin.id, stale.id
    # An asset outside the payload keeps the loser's wallet from the reap —
    # the point here is the contained IntegrityError, not the reap.
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="other-h",
        name="Other Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=stale_id,
    ))
    await session.commit()

    real_scalar = session.scalar
    state = {"missed": False}

    async def racing_scalar(stmt, *args, **kwargs):
        # Blind only the existence guard (its statement carries the exact
        # wallet key), simulating the winner committing after the check.
        params = stmt.compile().params if hasattr(stmt, "compile") else {}
        if not state["missed"] and wallet_key in params.values():
            state["missed"] = True
            return None
        return await real_scalar(stmt, *args, **kwargs)

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    monkeypatch.setattr(session, "scalar", racing_scalar)
    with patch(
        "app.services.connection_service.get_provider", return_value=mock_provider
    ):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    # The loser backed off: its candidate is untouched, the winner's wallet
    # owns the key (re-linked to this connection by the mint path).
    kept = await session.get(AssetGroup, stale_id)
    assert kept is not None
    assert kept.external_id == "old-conn-ext::acc-1"
    assert kept.name == "My Stale"
    winner = await session.get(AssetGroup, twin_id)
    assert winner is not None
    assert winner.external_id == wallet_key
    moved = await session.scalar(select(Asset).where(Asset.external_id == "h-1"))
    assert moved is not None
    assert moved.group_id == twin_id


@pytest.mark.asyncio
async def test_sync_holdings_keyless_bucket_adopts_default_after_rotation(
    session: AsyncSession, test_user, test_workspace,
):
    """After a reconnect rotates the connection key, the keyless bucket must
    still adopt the customized stale default wallet — pinned against
    recomputing the split snapshot per bucket, which would see the split
    wallet re-keyed earlier in the same run and mint instead
    (review round 7 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Rotated Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    split = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My IRA", source="test",
        connection_id=conn_id, external_id="old-ext::acc-1",
    )
    default = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My Misc", source="test",
        connection_id=conn_id, external_id="old-ext",
    )
    session.add_all([split, default])
    await session.flush()
    split_id, default_id = split.id, default.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="h-2",
        name="Mystery Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=default_id,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        # The keyed bucket runs first and re-keys the split wallet under
        # the new prefix — the pre-run snapshot must not see that.
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
        HoldingData(
            external_id="h-2", name="Mystery Fund", currency="USD",
            current_value=Decimal("5"),
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    rekeyed = await session.get(AssetGroup, split_id)
    assert rekeyed is not None
    assert rekeyed.external_id == f"{conn.external_id}::acc-1"
    adopted = await session.get(AssetGroup, default_id)
    assert adopted is not None
    assert adopted.external_id == conn.external_id
    assert adopted.name == "My Misc"
    held = await session.scalar(select(Asset).where(Asset.external_id == "h-2"))
    assert held is not None
    assert held.group_id == default_id


@pytest.mark.asyncio
async def test_sync_holdings_new_account_after_rotation_mints_its_own_wallet(
    session: AsyncSession, test_user, test_workspace,
):
    """A genuinely new account appearing in the first post-rotation sync
    must mint — old-prefix split wallets prove the legacy era is over, so
    the stale default belongs to the keyless bucket, not the new account
    (review round 7 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Grown Bank")
    conn_id = conn.id

    for ext, name in (("acc-1", "IRA"), ("acc-2", "Brokerage")):
        session.add(Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            connection_id=conn_id, external_id=ext, name=name,
            type="investment", balance=Decimal("0"), currency="USD",
        ))
    split = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="My IRA", source="test",
        connection_id=conn_id, external_id="old-ext::acc-1",
    )
    default = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Misc investments", source="test",
        connection_id=conn_id, external_id="old-ext",
    )
    session.add_all([split, default])
    await session.flush()
    split_id, default_id = split.id, default.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="h-2",
        name="Mystery Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=default_id,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        # The brand-new account's holding arrives first.
        HoldingData(
            external_id="h-3", name="Tesla", currency="USD",
            current_value=Decimal("20"),
            account_external_id="acc-2", account_name="Brokerage",
        ),
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
        HoldingData(
            external_id="h-2", name="Mystery Fund", currency="USD",
            current_value=Decimal("5"),
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    kept = await session.get(AssetGroup, default_id)
    assert kept is not None
    assert kept.external_id == conn.external_id  # adopted by the keyless bucket
    assert kept.name == "Misc investments"
    minted = await session.scalar(
        select(AssetGroup).where(
            AssetGroup.external_id == f"{conn.external_id}::acc-2")
    )
    assert minted is not None
    assert minted.id not in {split_id, default_id}


@pytest.mark.asyncio
async def test_sync_holdings_two_stale_generations_mean_minting(
    session: AsyncSession, test_user, test_workspace,
):
    """Two stale per-account wallets for the same account (two rotations)
    are ambiguous — mint rather than guess; neither is re-keyed
    (review round 7 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Twice Bank")
    conn_id = conn.id

    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, external_id="acc-1", name="IRA",
        type="investment", balance=Decimal("0"), currency="USD",
    ))
    gen1 = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Gen One", source="test",
        connection_id=conn_id, external_id="gen1-ext::acc-1",
    )
    gen2 = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Gen Two", source="test",
        connection_id=conn_id, external_id="gen2-ext::acc-1",
    )
    session.add_all([gen1, gen2])
    await session.flush()
    gen1_id, gen2_id = gen1.id, gen2.id
    for i, gid in enumerate((gen1_id, gen2_id)):
        session.add(Asset(
            user_id=test_user.id, workspace_id=test_workspace.id,
            connection_id=conn_id, source="test", external_id=f"keep-{i}",
            name="Keeper", type="investment", currency="USD",
            valuation_method="manual", group_id=gid,
        ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        HoldingData(
            external_id="h-1", name="Apple", currency="USD",
            current_value=Decimal("10"),
            account_external_id="acc-1", account_name="IRA",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    for gid, ext in ((gen1_id, "gen1-ext::acc-1"), (gen2_id, "gen2-ext::acc-1")):
        wallet = await session.get(AssetGroup, gid)
        assert wallet is not None
        assert wallet.external_id == ext
    minted = await session.scalar(
        select(AssetGroup).where(
            AssetGroup.external_id == f"{conn.external_id}::acc-1")
    )
    assert minted is not None
    assert minted.id not in {gen1_id, gen2_id}


@pytest.mark.asyncio
async def test_sync_holdings_separator_in_account_id_cannot_steal_sibling_wallet(
    session: AsyncSession, test_user, test_workspace,
):
    """An account id ending in another account's id (ids may contain "::")
    must not suffix-match the sibling's live wallet — live-prefix wallets
    are never candidates, and a stale key must parse as exactly one
    "{prefix}::{key}" (review round 7 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.services.connection_service import _sync_holdings

    conn = await _make_connection(session, test_user.id, "Colon Bank")
    conn_id = conn.id

    for ext, name in (("a::b", "Joint"), ("b", "Solo")):
        session.add(Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            connection_id=conn_id, external_id=ext, name=name,
            type="investment", balance=Decimal("0"), currency="USD",
        ))
    joint = AssetGroup(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Our Joint Account", source="test",
        connection_id=conn_id, external_id=f"{conn.external_id}::a::b",
    )
    session.add(joint)
    await session.flush()
    joint_id = joint.id
    session.add(Asset(
        user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn_id, source="test", external_id="h-joint",
        name="Joint Fund", type="investment", currency="USD",
        valuation_method="manual", group_id=joint_id,
    ))
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.get_holdings.return_value = [
        # The new account whose id is the "::"-tail of its sibling's runs
        # first — the hostile ordering.
        HoldingData(
            external_id="h-solo", name="Solo Fund", currency="USD",
            current_value=Decimal("10"),
            account_external_id="b", account_name="Solo",
        ),
        HoldingData(
            external_id="h-joint", name="Joint Fund", currency="USD",
            current_value=Decimal("20"),
            account_external_id="a::b", account_name="Joint",
        ),
    ]
    with patch("app.services.connection_service.get_provider", return_value=mock_provider):
        await _sync_holdings(session, test_user.id, conn, {"token": "fake"})
    await session.commit()

    untouched = await session.get(AssetGroup, joint_id)
    assert untouched is not None
    assert untouched.external_id == f"{conn.external_id}::a::b"
    assert untouched.name == "Our Joint Account"
    solo = await session.scalar(
        select(AssetGroup).where(AssetGroup.external_id == f"{conn.external_id}::b")
    )
    assert solo is not None
    assert solo.id != joint_id
    held = await session.scalar(select(Asset).where(Asset.external_id == "h-joint"))
    assert held is not None
    assert held.group_id == joint_id


@pytest.mark.asyncio
async def test_ensure_group_relocates_wallet_when_connection_moves_workspaces(
    session: AsyncSession, test_user, test_workspace,
):
    """The wallet key is unique per (user, source) across workspaces, so a
    key match from another workspace means the bank moved — the wallet
    follows its connection instead of feeding data into a workspace the
    connection doesn't live in (review round 7 on #654)."""
    from app.models.asset_group import AssetGroup
    from app.models.workspace import Workspace, WorkspaceMember
    from app.services.asset_group_service import ensure_group_for_connection

    conn = await _make_connection(session, test_user.id, "Mover Bank")
    other_ws = Workspace(
        id=uuid.uuid4(), name="Old Home", kind="personal",
        created_by_user_id=test_user.id, default_currency="USD", locale="en-US",
    )
    session.add(other_ws)
    await session.flush()
    session.add(WorkspaceMember(
        id=uuid.uuid4(), workspace_id=other_ws.id,
        user_id=test_user.id, role="owner",
    ))
    stranded = AssetGroup(
        user_id=test_user.id, workspace_id=other_ws.id,
        name="Moved Wallet", source="test",
        connection_id=None, external_id="shared-key",
    )
    session.add(stranded)
    await session.commit()
    stranded_id = stranded.id

    group = await ensure_group_for_connection(
        session,
        user_id=test_user.id,
        connection_id=conn.id,
        source="test",
        external_id="shared-key",
        default_name="Mover Bank",
        workspace_id=test_workspace.id,
    )

    assert group.id == stranded_id
    assert group.connection_id == conn.id
    assert group.workspace_id == test_workspace.id
    assert group.name == "Moved Wallet"


def _simplefin_brokerage_payload(balance="1057.20"):
    return {
        "accounts": [
            {
                "id": "brk-1", "name": "Brokerage", "currency": "USD", "balance": balance,
                "holdings": [
                    {"id": "h-mpc", "symbol": "MPC", "description": "Marathon Petroleum",
                     "currency": "USD", "shares": "1.011168", "market_value": "425.96"},
                    {"id": "h-bp", "symbol": "BP", "description": "BP PLC",
                     "currency": "USD", "shares": "3.106678", "market_value": "147.64"},
                ],
            },
            {"id": "chk-1", "name": "Checking", "currency": "USD", "balance": "889.92"},
        ],
    }


async def _sync_simplefin_payload(session, test_user, test_workspace, conn, payload):
    """Run ``payload`` through the real SimpleFIN parser and the real sync."""
    from app.models.account import Account
    from app.providers.simplefin import SimpleFinProvider

    real = SimpleFinProvider()
    with patch.object(SimpleFinProvider, "_fetch_accounts", AsyncMock(return_value=payload)):
        accounts_data = await real.get_accounts({"access_url": "https://u:p@bridge.example/x"})
        holdings_data = await real.get_holdings({"access_url": "https://u:p@bridge.example/x"})

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=accounts_data)
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_holdings = AsyncMock(return_value=holdings_data)

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        result_conn, _, _ = await sync_connection(session, conn.id, test_workspace.id, test_user.id)
    assert result_conn.status == "active"
    rows = (
        await session.execute(
            select(Account.external_id, Account.balance).where(Account.connection_id == conn.id)
        )
    ).all()
    return {ext: balance for ext, balance in rows}


@pytest.mark.asyncio
async def test_sync_simplefin_brokerage_counts_portfolio_once(
    session: AsyncSession, test_user, test_workspace
):
    """Issue #343: a SimpleFIN brokerage arrives as an account whose balance
    is the whole portfolio plus the positions as holdings. After the sync the
    account keeps only the cash residual, the positions are assets, and net
    worth equals the balances the provider reported."""
    from datetime import date

    from app.services.report_service import _net_worth_at

    conn = await _make_connection(session, test_user.id, "SimpleFIN Brokerage")
    balances = await _sync_simplefin_payload(
        session, test_user, test_workspace, conn, _simplefin_brokerage_payload()
    )

    # Cash residual: 1057.20 - (425.96 + 147.64). The checking account is untouched.
    assert balances == {"brk-1": Decimal("483.60"), "chk-1": Decimal("889.92")}
    assets = (await session.execute(select(Asset).where(Asset.connection_id == conn.id))).scalars().all()
    assert {a.external_id for a in assets} == {"h-bp", "h-mpc"}

    dp = await _net_worth_at(session, test_workspace.id, date.today(), "USD")
    assert dp.breakdowns["accounts"] == pytest.approx(483.60 + 889.92)
    assert dp.breakdowns["assets"] == pytest.approx(573.60)
    assert dp.value == pytest.approx(1057.20 + 889.92)


@pytest.mark.asyncio
async def test_sync_simplefin_archived_position_stays_in_the_balance(
    session: AsyncSession, test_user, test_workspace
):
    """A position the user archived is no longer counted as an asset, so
    its value must stay in the account balance on the next sync instead of
    being deducted along with the positions that are still counted."""
    from datetime import date

    from app.services.report_service import _net_worth_at

    conn = await _make_connection(session, test_user.id, "SimpleFIN Brokerage")
    payload = _simplefin_brokerage_payload()
    await _sync_simplefin_payload(session, test_user, test_workspace, conn, payload)

    bp = (await session.execute(select(Asset).where(Asset.external_id == "h-bp"))).scalar_one()
    bp.is_archived = True
    await session.commit()

    balances = await _sync_simplefin_payload(session, test_user, test_workspace, conn, payload)

    # Only MPC is counted now: 1057.20 - 425.96. BP's 147.64 stays as cash.
    assert balances["brk-1"] == Decimal("631.24")
    await session.refresh(bp)
    assert bp.is_archived is True

    dp = await _net_worth_at(session, test_workspace.id, date.today(), "USD")
    assert dp.breakdowns["assets"] == pytest.approx(425.96)
    assert dp.value == pytest.approx(1057.20 + 889.92)


@pytest.mark.asyncio
async def test_sync_simplefin_margin_debit_is_a_negative_cash_residual(
    session: AsyncSession, test_user, test_workspace
):
    """Positions worth more than the reported balance mean the broker lent
    the difference. The account stores that as a negative balance, which
    the reports count as a liability, so net worth is still what the broker
    reported rather than the gross positions."""
    from datetime import date

    from app.services.dashboard_service import get_summary
    from app.services.report_service import _net_worth_at

    conn = await _make_connection(session, test_user.id, "SimpleFIN Margin")
    balances = await _sync_simplefin_payload(
        session, test_user, test_workspace, conn, _simplefin_brokerage_payload(balance="400")
    )

    assert balances["brk-1"] == Decimal("-173.60")

    dp = await _net_worth_at(session, test_workspace.id, date.today(), "USD")
    assert dp.breakdowns["liabilities"] == pytest.approx(173.60)
    assert dp.breakdowns["assets"] == pytest.approx(573.60)
    assert dp.value == pytest.approx(400 + 889.92)

    summary = await get_summary(session, test_workspace.id, test_user.id)
    assert summary.total_balance["USD"] == pytest.approx(400 + 889.92)


@pytest.mark.asyncio
async def test_sync_simplefin_negative_position_stays_in_the_cash_residual(
    session: AsyncSession, test_user, test_workspace
):
    """A short position arrives with a negative market value. It stays in
    the cash residual, where the net worth report counts it, so the report
    still equals the balance the broker reported."""
    from datetime import date

    from app.services.report_service import _net_worth_at

    payload = _simplefin_brokerage_payload(balance="957.20")
    payload["accounts"][0]["holdings"].append(
        {"id": "h-short", "symbol": "XYZ", "description": "Short XYZ",
         "currency": "USD", "shares": "-2", "market_value": "-100.00"}
    )
    conn = await _make_connection(session, test_user.id, "SimpleFIN Short")
    balances = await _sync_simplefin_payload(session, test_user, test_workspace, conn, payload)

    # 957.20 - (425.96 + 147.64): the -100 short is not deducted.
    assert balances["brk-1"] == Decimal("383.60")
    dp = await _net_worth_at(session, test_workspace.id, date.today(), "USD")
    assert dp.value == pytest.approx(957.20 + 889.92)


@pytest.mark.asyncio
async def test_sync_simplefin_lowercase_account_currency_counts_portfolio_once(
    session: AsyncSession, test_user, test_workspace
):
    """A broker that sends its account currency as ``"usd"`` and leaves the
    positions without one: the positions take the stored account currency,
    so they are still deducted and the portfolio is counted once."""
    from datetime import date

    from app.services.report_service import _net_worth_at

    payload = _simplefin_brokerage_payload()
    brokerage = payload["accounts"][0]
    brokerage["currency"] = "usd"
    for holding in brokerage["holdings"]:
        del holding["currency"]
    conn = await _make_connection(session, test_user.id, "SimpleFIN Loose Currency")
    balances = await _sync_simplefin_payload(session, test_user, test_workspace, conn, payload)

    assert balances["brk-1"] == Decimal("483.60")
    assets = (await session.execute(select(Asset).where(Asset.connection_id == conn.id))).scalars().all()
    assert {a.currency for a in assets} == {"USD"}
    dp = await _net_worth_at(session, test_workspace.id, date.today(), "USD")
    assert dp.value == pytest.approx(1057.20 + 889.92)


# ---------------------------------------------------------------------------
# reserved balances (Pluggy bankData.reservedBalances / Mercado Pago cofrinhos)
# ---------------------------------------------------------------------------


def _reserved(external_id, name, currency, amount):
    return ReservedBalanceData(
        external_id=external_id, name=name, currency=currency, amount=Decimal(amount)
    )


def _mp_account(reserved):
    """A provider balance with reservations reported separately alongside it."""
    return AccountData(
        external_id="mp-acc-1",
        name="Mercado Pago",
        type="checking",
        balance=Decimal("1000.00"),
        currency="BRL",
        auto_invested_balance=Decimal("1000.00"),
        reserved_balances=reserved,
    )


MP_POCKETS = [
    _reserved("emergency-fund", "Emergency fund", "BRL", "0"),
    _reserved("round-up", "Round-up savings", "BRL", "2000"),
    _reserved("marketplace", "Marketplace savings", "BRL", "2000"),
]


async def _import_mp(session, test_user, test_workspace, acc_data):
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        institution_name="Mercado Pago",
        credentials={"token": "abc"},
        accounts=[acc_data],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[])
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        return await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy"
        )


async def _sync_mp_account(session, conn, test_user, test_workspace, acc_data):
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    mock_provider.get_accounts = AsyncMock(return_value=[acc_data])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        return await sync_connection(session, conn.id, test_workspace.id, test_user.id)


async def _reserved_rows(session, account_id):
    return (
        await session.execute(
            select(AccountReservedBalance)
            .where(AccountReservedBalance.account_id == account_id)
            .order_by(AccountReservedBalance.external_id)
        )
    ).scalars().all()


async def _mp_account_row(session, conn):
    return (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()


@pytest.mark.asyncio
async def test_reserved_balances_stored_on_initial_import(
    session: AsyncSession, test_user, test_workspace
):
    """Reservations are stored under their account without changing its balance."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    account = await _mp_account_row(session, conn)

    assert account.balance == Decimal("1000.00")
    rows = await _reserved_rows(session, account.id)
    # Ordered by the provider identification.
    assert [(r.external_id, r.name, r.currency, r.amount) for r in rows] == [
        ("emergency-fund", "Emergency fund", "BRL", Decimal("0")),
        ("marketplace", "Marketplace savings", "BRL", Decimal("2000")),
        ("round-up", "Round-up savings", "BRL", Decimal("2000")),
    ]
    assert {r.workspace_id for r in rows} == {test_workspace.id}


@pytest.mark.asyncio
async def test_reserved_balances_repeated_key_is_upserted_once(
    session: AsyncSession, test_user, test_workspace
):
    pockets = [
        *MP_POCKETS,
        _reserved("round-up", "Latest name", "BRL", "2500"),
    ]
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(pockets))
    account_id = (await _mp_account_row(session, conn)).id
    rows = await _reserved_rows(session, account_id)
    first_ids = {row.external_id: row.id for row in rows}

    assert len(rows) == 3
    round_up = next(row for row in rows if row.external_id == "round-up")
    assert round_up.name == "Latest name"
    assert round_up.amount == Decimal("2500")

    await _sync_mp_account(session, conn, test_user, test_workspace, _mp_account(pockets))
    assert {row.external_id: row.id for row in await _reserved_rows(session, account_id)} == first_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_entry", [
    {"name": "Missing identity", "availableAmounts": [{"amount": 2000, "currencyCode": "BRL"}]},
    {"identification": "round-up", "availableAmounts": 2000},
    {"identification": "round-up", "availableAmounts": [
        {"amount": 2000, "currencyCode": "BRL"},
        {"amount": "invalid", "currencyCode": "BRL"},
    ]},
])
async def test_reserved_balances_incomplete_payload_keeps_stored_money(
    session: AsyncSession, test_user, test_workspace, bad_entry
):
    from app.providers.pluggy import PluggyProvider, _build_account_data

    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    account_id = (await _mp_account_row(session, conn)).id
    first = {
        row.external_id: (row.id, row.name, row.amount)
        for row in await _reserved_rows(session, account_id)
    }
    parsed = _build_account_data({
        "id": "mp-acc-1", "name": "Mercado Pago", "type": "BANK",
        "subtype": "CHECKING_ACCOUNT", "balance": 1000, "currencyCode": "BRL",
        "bankData": {"reservedBalances": [
            {"identification": "emergency-fund", "availableAmounts": [
                {"amount": 10, "currencyCode": "BRL"},
            ]},
            bad_entry,
        ]},
    }, PluggyProvider._map_account_type)

    await _sync_mp_account(session, conn, test_user, test_workspace, parsed)

    assert {
        row.external_id: (row.id, row.name, row.amount)
        for row in await _reserved_rows(session, account_id)
    } == first


@pytest.mark.asyncio
async def test_reserved_balances_upsert_rename_and_delete_on_resync(
    session: AsyncSession, test_user, test_workspace
):
    """Identity is (external_id, currency): a repeat sync changes nothing, a
    rename updates the row in place, and a pocket the provider stops
    reporting is deleted."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    account_id = (await _mp_account_row(session, conn)).id
    first = await _reserved_rows(session, account_id)
    ids = {r.external_id: r.id for r in first}

    await _sync_mp_account(session, conn, test_user, test_workspace, _mp_account(MP_POCKETS))
    assert len(await _reserved_rows(session, account_id)) == 3

    renamed = [
        _reserved("emergency-fund", "Emergency fund", "BRL", "0"),
        _reserved("round-up", "Travel savings", "BRL", "4000"),
        _reserved("marketplace", "Marketplace savings", "BRL", "2000"),
    ]
    await _sync_mp_account(session, conn, test_user, test_workspace, _mp_account(renamed))
    rows = {r.external_id: r for r in await _reserved_rows(session, account_id)}
    assert set(rows) == set(ids)
    assert rows["round-up"].id == ids["round-up"]
    assert rows["round-up"].name == "Travel savings"
    assert rows["round-up"].amount == Decimal("4000")

    await _sync_mp_account(session, conn, test_user, test_workspace, _mp_account([]))
    assert await _reserved_rows(session, account_id) == []


@pytest.mark.asyncio
async def test_reserved_balances_kept_when_provider_is_silent(
    session: AsyncSession, test_user, test_workspace
):
    """`None` means the provider did not report the collection — an
    unsupported connector or an all-malformed payload — so the stored rows
    survive; only a reported list is authoritative."""
    conn = await _import_mp(session, test_user, test_workspace, _mp_account(MP_POCKETS))
    account_id = (await _mp_account_row(session, conn)).id

    await _sync_mp_account(session, conn, test_user, test_workspace, _mp_account(None))

    assert len(await _reserved_rows(session, account_id)) == 3


@pytest.mark.asyncio
async def test_reserved_balance_in_another_currency_is_stored_but_not_summed(
    session: AsyncSession, test_user, test_workspace
):
    """A USD pocket on a BRL account is kept and shown, but contributes
    nothing to the account's own-currency total."""
    from app.services.account_service import serialize_account

    conn = await _import_mp(
        session,
        test_user,
        test_workspace,
        _mp_account([_reserved("usd-pocket", "USD Pocket", "USD", "75")]),
    )
    account = await _mp_account_row(session, conn)

    rows = await _reserved_rows(session, account.id)
    assert [(r.external_id, r.currency) for r in rows] == [("usd-pocket", "USD")]

    payload = serialize_account(account, None, None)
    assert [r["currency"] for r in payload["reserved_balances"]] == ["USD"]
    assert payload["reserved_total"] == 0.0


async def _simplefin_resync(session, conn, workspace_id, user_id, raw_txn: dict) -> None:
    """Run one sync of a SimpleFIN card account whose feed holds `raw_txn`."""
    import httpx

    from app.providers.simplefin import SimpleFinProvider
    from tests.test_providers_simplefin import _patched_client

    bridge = {"conn_id": "C-CITI", "name": "Citi", "org_id": "CITI"}

    def handler(request: httpx.Request) -> httpx.Response:
        account = {
            "id": "acc-card", "name": "Citi Card", "currency": "USD",
            "balance": "-25.00", "balance-date": raw_txn["posted"],
        }
        if request.url.params.get("account") == "acc-card":
            account = {**account, "transactions": [raw_txn]}
        return httpx.Response(
            200, json={"errlist": [], "connections": [bridge], "accounts": [account]}
        )

    with patch("app.services.connection_service.get_provider", return_value=SimpleFinProvider()), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock), \
         _patched_client(handler):
        await sync_connection(session, conn.id, workspace_id, user_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_names_a_payee", [True, False])
async def test_simplefin_hold_without_payee_takes_the_rule_payee_when_it_posts(
    session: AsyncSession, test_user, test_workspace, rule_names_a_payee,
):
    """A hold with no payee posts under the same id and names the merchant.
    The payee the sync links from that name does not stop a rule's
    `set_payee`, as it would not on a charge that arrived posted; with no
    such rule, the merchant's payee stays."""
    from app.models.payee import Payee
    from app.models.rule import Rule

    conn = await _make_connection(session, test_user.id, "Citi")
    conn.provider = "simplefin"
    conn.credentials = {"access_url": "https://u:p@bridge.example/simplefin"}
    chosen = Payee(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Groceries Co",
    )
    session.add(chosen)
    actions = [{"op": "append_notes", "value": "#groceries"}]
    if rule_names_a_payee:
        actions.append({"op": "set_payee", "value": str(chosen.id)})
    session.add(Rule(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Corner",
        conditions=[{"field": "description", "op": "contains", "value": "CORNER"}],
        actions=actions,
    ))
    await session.commit()
    chosen_id = chosen.id

    posted = int(datetime.now(timezone.utc).timestamp()) - 86400
    hold = {
        "id": "TRN-HOLD", "posted": posted, "amount": "-12.00",
        "description": "PENDING", "pending": True,
    }
    await _simplefin_resync(session, conn, test_workspace.id, test_user.id, hold)
    booked = {
        **hold, "description": "CORNER MARKET 42", "payee": "Corner Market",
        "pending": False,
    }
    await _simplefin_resync(session, conn, test_workspace.id, test_user.id, booked)

    tx = (await session.execute(
        select(Transaction).where(Transaction.external_id == "TRN-HOLD")
    )).scalar_one()
    await session.refresh(tx)
    merchant = (await session.execute(
        select(Payee).where(
            Payee.workspace_id == test_workspace.id, Payee.name == "Corner Market"
        )
    )).scalar_one()
    expected = chosen_id if rule_names_a_payee else merchant.id
    assert (tx.status, tx.payee_id, tx.notes) == ("posted", expected, "#groceries")


@pytest.mark.asyncio
@pytest.mark.parametrize("user_renamed_payee", [False, True])
async def test_simplefin_resync_takes_the_corrected_charge_under_the_same_id(
    session: AsyncSession, test_user, test_workspace, user_renamed_payee,
):
    """A provisional card charge corrected under the same id (#1398).

    Citi first sends a purchase as a positive amount under a category label,
    then corrects it to a negative charge with the merchant name. The stored
    row must follow the correction where the user never changed it, so the
    purchase stops counting as income, and keep what the user did change.
    """
    conn = await _make_connection(session, test_user.id, "Citi")
    conn.provider = "simplefin"
    conn.credentials = {"access_url": "https://u:p@bridge.example/simplefin"}
    await session.commit()

    posted = int(datetime.now(timezone.utc).timestamp()) - 86400
    provisional = {
        "id": "TRN-1398", "posted": posted, "amount": "25.00",
        "description": "FAST FOOD RESTAURANTS", "payee": "Fast Food Restaurants",
        "pending": True,
    }
    await _simplefin_resync(session, conn, test_workspace.id, test_user.id, provisional)
    tx = (await session.execute(
        select(Transaction).where(Transaction.external_id == "TRN-1398")
    )).scalar_one()
    assert (tx.type, tx.amount, tx.payee) == ("credit", Decimal("25.00"), "Fast Food Restaurants")
    if user_renamed_payee:
        tx.payee = "My Burger Place"
        await session.commit()

    corrected = {
        **provisional, "amount": "-25.00",
        "description": "MERCHANT 1234 CITYNAME ST", "payee": "Merchant",
    }
    await _simplefin_resync(session, conn, test_workspace.id, test_user.id, corrected)
    await session.refresh(tx)

    rows = (await session.execute(
        select(Transaction).where(Transaction.external_id == "TRN-1398")
    )).scalars().all()
    assert len(rows) == 1
    assert tx.type == "debit"
    assert tx.amount == Decimal("25.00")
    assert tx.description == "MERCHANT 1234 CITYNAME ST"
    if user_renamed_payee:
        assert tx.payee == "My Burger Place"
    else:
        assert tx.payee == "Merchant"
        assert tx.payee_id is not None


@pytest.mark.asyncio
async def test_first_import_keeps_the_posted_id_when_a_stale_pending_twin_follows(
    session: AsyncSession, test_user, test_workspace
):
    """The first import collapses a pending entry listed after its posted
    twin into the posted row, which keeps the posted entry's id: otherwise
    the next sync would find no row for that id and insert it again."""
    posted = TransactionData(
        external_id="p2", description="Example Shop", amount=Decimal("12.34"),
        date=date(2026, 11, 14), type="debit", status="posted",
    )
    pending = TransactionData(
        external_id="p1", description="Example Shop", amount=Decimal("12.34"),
        date=date(2026, 11, 14), type="debit", status="pending",
    )
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="ext-stale-twin",
        institution_name="Twin Bank",
        credentials={"token": "x"},
        accounts=[AccountData(
            external_id="acc-1", name="Checking", type="checking",
            balance=Decimal("100.00"), currency="EUR",
        )],
    ))
    mock_provider.get_transactions = AsyncMock(return_value=[posted, pending])
    mock_provider.get_holdings = AsyncMock(return_value=[])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock):
        connection = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "pluggy",
        )

    assert connection is not None
    rows = (
        await session.execute(select(Transaction).where(Transaction.external_id.is_not(None)))
    ).scalars().all()
    assert [(row.external_id, row.status) for row in rows] == [("p2", "posted")]


@pytest.mark.asyncio
async def test_match_pluggy_same_person_transfer(
    session: AsyncSession, test_user, test_workspace
):
    """Pluggy's "Same person transfer", and its sub-categories, are a move
    between own accounts."""
    transfers = await _make_category(session, test_user.id, "Transferências")
    for name in ("Same person transfer", "Same person transfer - PIX"):
        assert await _match_pluggy_category(session, test_workspace.id, name) == transfers.id


@pytest.mark.asyncio
async def test_match_pluggy_third_party_transfer_is_not_a_transfer(
    session: AsyncSession, test_user, test_workspace
):
    """A Pix to or from someone else (salary included) is income or an expense,
    so it is not filed under the transfer category."""
    await _make_category(session, test_user.id, "Transferências")
    for name in ("Third party transfers", "Third party transfer - PIX"):
        assert await _match_pluggy_category(session, test_workspace.id, name) is None


@pytest.mark.asyncio
async def test_sync_files_only_same_person_pluggy_transfers_as_transfers(
    session: AsyncSession, test_user, test_workspace
):
    """A Pluggy "Transfers" row between two different documents (a salary, a
    Pix from someone else) is stored without the transfer category, so it
    counts as income; one between the same document is filed as a transfer."""
    from app.providers.pluggy import PluggyProvider

    transfers = await _make_category(session, test_user.id, "Transferências")
    conn = await _make_connection(session, test_user.id, "Pluggy Bank")

    def raw(id_: str, payer: str, receiver: str) -> dict:
        return {
            "id": id_,
            "description": "Transferência Recebida|ALGUEM",
            "amount": 100,
            "date": date.today().isoformat(),
            "type": "CREDIT",
            "category": "Transfers",
            "paymentData": {
                "payer": {"documentNumber": {"type": "CPF", "value": payer}},
                "receiver": {"documentNumber": {"type": "CPF", "value": receiver}},
            },
        }

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="pluggy-acc", name="Checking",
            type="checking", balance=Decimal("200"), currency="BRL",
        ),
    ])
    mock_provider.get_transactions = AsyncMock(return_value=[
        PluggyProvider._parse_transaction(
            raw("third-party", "11.222.333/0001-81", "111.444.777-35"), "auto"
        ),
        PluggyProvider._parse_transaction(
            raw("same-person", "111.444.777-35", "111.444.777-35"), "auto"
        ),
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    rows = {
        t.external_id: t
        for t in (
            await session.execute(
                select(Transaction).where(
                    Transaction.external_id.in_(["third-party", "same-person"])
                )
            )
        ).scalars()
    }
    assert rows["third-party"].category_id is None
    assert rows["same-person"].category_id == transfers.id


async def _sync_over_statement_rows(
    session, test_user, test_workspace, account_type: str, statement: list, feed: list
) -> list[str]:
    """Sync an account whose statement file was imported first; return the
    external ids the account ends with."""
    conn = await _make_connection(session, test_user.id, "Card Bank")
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="acct-1",
        name="Account",
        type=account_type,
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(account)
    account_id = account.id
    for i, (description, kind, day) in enumerate(statement):
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=account_id,
                external_id=f"fit-{i}",
                description=description,
                amount=Decimal("42.17"),
                date=date(2026, 3, day),
                type=kind,
                currency="BRL",
                source="ofx",
            )
        )
    await session.commit()
    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "x"})
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acct-1",
                name="Account",
                type=account_type,
                balance=Decimal("0"),
                currency="BRL",
            )
        ]
    )
    provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id=f"feed-{i}",
                description=description,
                amount=Decimal("42.17"),
                date=date(2026, 3, day),
                type=kind,
                currency="BRL",
                raw_data={"id": f"feed-{i}"},
            )
            for i, (description, kind, day) in enumerate(feed)
        ]
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch(
            "app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock
        ),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)
    session.expire_all()
    return sorted(
        (
            await session.execute(
                select(Transaction.external_id).where(
                    Transaction.account_id == account_id,
                    Transaction.source != "opening_balance",
                )
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_sync_adopts_card_statement_rows_in_nubank_spellings(
    session, test_user, test_workspace
):
    ids = await _sync_over_statement_rows(
        session,
        test_user,
        test_workspace,
        "credit_card",
        statement=[
            ("Padaria Exemplo - NuPay", "debit", 5),
            ("Loja Exemplo - Parcela 1/3", "debit", 7),
            ('IOF de "Loja Exterior"', "debit", 7),
            ("Padaria Exemplo - NuPay", "credit", 8),
        ],
        feed=[
            ("Padaria Exemplo", "debit", 5),
            ("Loja Exemplo 1/3", "debit", 6),
            ("IOF de compra internacional", "debit", 7),
            ("Estorno de Padaria Exemplo - NuPay", "credit", 8),
        ],
    )
    assert ids == [f"feed-{i}" for i in range(4)]


@pytest.mark.asyncio
async def test_sync_keeps_a_checking_reversal_apart_from_the_credit_it_reverses(
    session, test_user, test_workspace
):
    ids = await _sync_over_statement_rows(
        session,
        test_user,
        test_workspace,
        "checking",
        statement=[("Estorno de Pix", "credit", 11)],
        feed=[("Pix", "credit", 10)],
    )
    assert ids == ["feed-0", "fit-0"]


# --- #2388: entries a bank rewords or settles under another text ---------

def _nordea_entry(
    status: str, remittance: list[str], *, amount: str = "276.00",
    transaction_date: str = "2026-11-24", booking_date: str | None = None,
    reference: str | None = None, code: str | None = None, credit: bool = False,
) -> dict:
    """An entry as a Norwegian bank lists it through Enable Banking."""
    return {
        "status": status,
        "entry_reference": reference,
        "transaction_amount": {"amount": amount, "currency": "EUR"},
        "credit_debit_indicator": "CRDT" if credit else "DBIT",
        "transaction_date": transaction_date,
        "booking_date": booking_date,
        "value_date": booking_date,
        "bank_transaction_code": {"description": code} if code else None,
        "remittance_information": remittance,
    }


_FLYTOGET_HOLD = ["FLYTOGET 1021104 VI      OSLO         NO"]
_FLYTOGET_BOOKED = [
    "KJØPSDATO : 24.11 FLYTOGET 1021104 VI Kortnr : 4xxxxx******1234",
    "FLYTOGET 1021104 VI",
]


def _flytoget(status: str, transaction_date: str = "2026-11-24") -> dict:
    if status == "PDNG":
        return _nordea_entry(
            "PDNG", _FLYTOGET_HOLD, code="Visa varekjøp i norge",
            transaction_date=transaction_date,
        )
    return _nordea_entry(
        "BOOK", _FLYTOGET_BOOKED, reference="123456789012",
        code="Visa varekjøp/uttak", booking_date="2026-11-25",
        transaction_date=transaction_date,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hold_still_listed", [False, True], ids=["hold-gone", "hold-listed"])
async def test_sync_enable_banking_hold_settles_under_another_text(
    session: AsyncSession, test_user, test_workspace, hold_still_listed,
):
    """#2388: Nordea books a card hold under a text that shares little with
    the hold's, and may keep listing the hold beside it. The booked entry
    takes the hold's row, and the hold listed again finds it by the id the
    row kept, so one row stays through any number of syncs."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold, booked = _flytoget("PDNG"), _flytoget("BOOK")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    (held,) = await _account_rows(session, account_id)
    held_id = held.id

    listed = await _eb_fetch([booked], [hold] if hold_still_listed else [])
    for _ in range(2):
        await _sync_eb(session, conn, test_workspace.id, test_user.id, listed)
        (row,) = await _account_rows(session, account_id)
        assert (row.id, row.status, row.external_id) == (
            held_id, "posted", _eb_txn(booked).external_id,
        )
    assert row.date == date(2026, 11, 24)


@pytest.mark.asyncio
async def test_sync_enable_banking_hold_settles_under_a_card_number_text(
    session: AsyncSession, test_user, test_workspace,
):
    """#2388: the booked grocery purchase wraps the hold's text in the card
    number and a terminal id."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _nordea_entry("PDNG", ["GROCERY STORE    CITY    NO"])
    booked = _nordea_entry(
        "BOOK", ["4xxxxx******1234 0911 GROCERY STORE CITY 4xxxxx******1234 0911"],
        reference="1", booking_date="2026-11-25",
    )
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], []))

    (row,) = await _account_rows(session, account_id)
    assert (row.status, row.external_id) == ("posted", _eb_txn(booked).external_id)


@pytest.mark.asyncio
async def test_sync_enable_banking_hold_that_names_nobody_settles_when_alone(
    session: AsyncSession, test_user, test_workspace,
):
    """#2388: Nordea holds a salary as "Lønn", its code's label, and books it
    under the employer. The hold names nobody, so it is taken only as the one
    row the dates allow."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = _nordea_entry("PDNG", ["Lønn"], code="Lønn", amount="30000.00", credit=True)
    booked = _nordea_entry(
        "BOOK", ["EMPLOYER AS"], reference="2", booking_date="2026-11-25",
        amount="30000.00", credit=True,
    )
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], []))

    (row,) = await _account_rows(session, account_id)
    assert (row.status, row.external_id) == ("posted", _eb_txn(booked).external_id)


@pytest.mark.asyncio
async def test_sync_enable_banking_holds_that_name_nobody_are_ambiguous(
    session: AsyncSession, test_user, test_workspace,
):
    """Two label-only holds of the same amount: the booked entry cannot tell
    which it settles, so it takes neither."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    # Both on the booking's transaction date; the spelling only gives each
    # its own fingerprint id.
    holds = [
        _nordea_entry("PDNG", [text], code="Lønn", transaction_date="2026-11-25", credit=True)
        for text in ("Lønn", "LØNN")
    ]
    hold_ids = {_eb_txn(hold, "pending").external_id for hold in holds}
    assert len(hold_ids) == 2
    booked = _nordea_entry(
        "BOOK", ["EMPLOYER AS"], reference="2", booking_date="2026-11-25",
        transaction_date="2026-11-25", credit=True,
    )
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], holds))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], []))

    rows = await _account_rows(session, account_id)
    assert {row.external_id for row in rows} == hold_ids | {_eb_txn(booked).external_id}


@pytest.mark.asyncio
async def test_sync_enable_banking_listed_hold_of_another_day_stays(
    session: AsyncSession, test_user, test_workspace,
):
    """Two train tickets of the same price on different days: the booked
    first one does not take the second one's hold, which the bank still
    lists."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    later_hold = _flytoget("PDNG", transaction_date="2026-11-25")
    booked = _flytoget("BOOK")
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [later_hold]),
    )
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([booked], [later_hold]),
    )

    rows = await _account_rows(session, account_id)
    assert sorted(row.status for row in rows) == ["pending", "posted"]


_DNB_TRANSFER = "Overføring  1234567890, Person A, <payment message>"
_DNB_TRANSFER_REWORDED = "Overføring, Person A, <payment message>, Tpp: Vipps Mobilepay As"


def _dnb_booked(remittance: str, amount: str = "400.00") -> dict:
    return _nordea_entry(
        "BOOK", [remittance], amount=amount,
        transaction_date="2026-11-26", booking_date="2026-11-26",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "reworded", "amount"),
    [
        (_DNB_TRANSFER, _DNB_TRANSFER_REWORDED, "400.00"),
        ("Visa  100022, Nok 1457,00 Temu.Com", "Visa, Nok 1457,00 Temu.Com", "1457.00"),
    ],
    ids=["transfer", "card"],
)
async def test_sync_enable_banking_reworded_booked_entry_keeps_its_row(
    session: AsyncSession, test_user, test_workspace, first, reworded, amount,
):
    """#2388: DNB lists a booked entry again under a reworded text, and so a
    new id. The row it held takes the new id instead of gaining a twin."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    original, again = _dnb_booked(first, amount), _dnb_booked(reworded, amount)
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([original], []))
    (held,) = await _account_rows(session, account_id)
    held_id = held.id

    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([again], []))

    (row,) = await _account_rows(session, account_id)
    assert (row.id, row.external_id) == (held_id, _eb_txn(again).external_id)


@pytest.mark.asyncio
async def test_sync_enable_banking_two_listed_booked_entries_stay_two(
    session: AsyncSession, test_user, test_workspace,
):
    """Two transfers the bank lists side by side are two, however alike."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    listed = await _eb_fetch([_dnb_booked(_DNB_TRANSFER), _dnb_booked(_DNB_TRANSFER_REWORDED)], [])
    for _ in range(2):
        await _sync_eb(session, conn, test_workspace.id, test_user.id, listed)
    assert len(await _account_rows(session, account_id)) == 2


@pytest.mark.asyncio
async def test_sync_enable_banking_reworded_entry_of_another_merchant_is_new(
    session: AsyncSession, test_user, test_workspace,
):
    """A booked entry gone from the feed and a new one of the same amount and
    day that names another merchant are two purchases."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([_dnb_booked("Visa 100022, ALPHA COFFEE SHOP")], []),
    )
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id,
        await _eb_fetch([_dnb_booked("Visa 100023, BETA COFFEE SHOP")], []),
    )
    assert len(await _account_rows(session, account_id)) == 2


def _pin_fold_day(monkeypatch) -> None:
    """The fold reads back from today: keep the fixtures inside its window."""
    monkeypatch.setattr(
        "app.services.connection_service.app_today", lambda: date(2026, 11, 26),
    )


async def _store_twins(session, user_id, workspace_id, account, **hold_fields):
    """A pending row and its booked row, as syncs before #2388 stored them."""
    hold, booked = _eb_txn(_flytoget("PDNG"), "pending"), _eb_txn(_flytoget("BOOK"))
    rows = [
        _eb_row(
            user_id, workspace_id, account, txn.external_id, txn.raw_data, "276.00",
            status=txn.status, date=txn.date, description=txn.description,
            original_description=txn.description, **(hold_fields if txn is hold else {}),
        )
        for txn in (hold, booked)
    ]
    session.add_all(rows)
    await session.commit()
    return rows[0].id, rows[1].id, booked


@pytest.mark.asyncio
async def test_sync_enable_banking_folds_stored_hold_twin(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """A hold an earlier sync left beside its booked row goes."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
    _, booked_id, booked = await _store_twins(session, test_user.id, test_workspace.id, account)

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    (row,) = await _account_rows(session, account_id)
    assert (row.id, row.status) == (booked_id, "posted")


@pytest.mark.asyncio
async def test_sync_enable_banking_folds_stored_twin_into_the_hold_the_user_edited(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """A hold the user annotated stays, and takes the booked row's id."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
    hold_id, _, booked = await _store_twins(
        session, test_user.id, test_workspace.id, account,
        notes="airport train", raw_data={**_flytoget("PDNG"), USER_EDITED_KEY: True},
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    (row,) = await _account_rows(session, account_id)
    assert (row.id, row.status, row.external_id, row.notes) == (
        hold_id, "posted", booked.external_id, "airport train",
    )
    assert (row.raw_data or {})[USER_EDITED_KEY] is True


def test_eb_scored_pair_keeps_booked_entries_with_own_references_apart():
    """Two bus tickets of one price on one day, each with its own reference,
    are two purchases even once the first has left the feed."""
    first, second = (
        _nordea_entry(
            "BOOK", ["Vipps*Kolumbus AS Oslo NO"], amount="49.00", reference=ref,
            transaction_date="2026-11-21", booking_date="2026-11-22",
        )
        for ref in ("3748001389", "3747888808")
    )
    stored = _eb_txn(first)
    row = Transaction(
        external_id=stored.external_id, status="posted", date=stored.date,
        raw_data=stored.raw_data, description=stored.description,
        original_description=stored.description,
    )
    incoming = _eb_txn(second)
    pair = _eb_scored_pair(
        row, first, second, "posted", incoming.date, incoming.description,
        {incoming.external_id},
    )
    assert pair is None
    no_reference = {**first, "entry_reference": None}
    assert _eb_scored_pair(
        row, no_reference, second, "posted", incoming.date, incoming.description,
        {incoming.external_id},
    ) == "text"


@pytest.mark.asyncio
async def test_sync_enable_banking_flagged_hold_survives_the_fold(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """A hold the user flagged keeps its flag: it takes the booked row's id
    instead of going."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
    hold_id, _, booked = await _store_twins(
        session, test_user.id, test_workspace.id, account, is_flagged=True,
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    (row,) = await _account_rows(session, account_id)
    assert (row.id, row.external_id, row.is_flagged) == (hold_id, booked.external_id, True)


@pytest.mark.asyncio
async def test_sync_enable_banking_reworded_entry_with_a_zero_reference_keeps_its_row(
    session: AsyncSession, test_user, test_workspace,
):
    """A bank that sends "0" for a missing reference rewords like one that
    sends none."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    original = {**_dnb_booked(_DNB_TRANSFER), "entry_reference": "0"}
    again = {**_dnb_booked(_DNB_TRANSFER_REWORDED), "entry_reference": "0"}
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([original], []))
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([again], []))

    (row,) = await _account_rows(session, account_id)
    assert row.external_id == _eb_txn(again).external_id


@pytest.mark.asyncio
async def test_sync_enable_banking_hold_of_another_named_party_stays(
    session: AsyncSession, test_user, test_workspace,
):
    """The bank names a creditor on both sides, and two different ones: a
    remittance that reads alike (the same number, a cut name) does not make
    them one purchase."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold = {
        **_nordea_entry("PDNG", ["ALPHA SHOP 111111"]),
        "creditor": {"name": "ALPHA SHOP"},
    }
    booked = {
        **_nordea_entry("BOOK", ["ALPHABET SHOP 111111"], booking_date="2026-11-25"),
        "creditor": {"name": "ALPHABET SHOP"},
    }
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], [hold]),
    )

    rows = await _account_rows(session, account_id)
    assert sorted(row.status for row in rows) == ["pending", "posted"]


@pytest.mark.asyncio
async def test_sync_enable_banking_relisted_hold_leaves_the_booked_text(
    session: AsyncSession, test_user, test_workspace,
):
    """The hold Nordea lists again after booking finds the booked row, and
    leaves its payload and text as the booked entry sent them."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    hold, booked = _flytoget("PDNG"), _flytoget("BOOK")
    await _sync_eb(session, conn, test_workspace.id, test_user.id, await _eb_fetch([], [hold]))
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], [hold]),
    )
    # The hold first this time: it is read before its booked entry.
    await _sync_eb(
        session, conn, test_workspace.id, test_user.id, await _eb_fetch([booked], [hold]),
    )

    (row,) = await _account_rows(session, account_id)
    parsed = _eb_txn(booked)
    assert (row.raw_data or {}).get("remittance_information") == _FLYTOGET_BOOKED
    assert (row.original_description, row.description) == (
        parsed.description, parsed.description,
    )


@pytest.mark.asyncio
async def test_sync_enable_banking_row_rekeyed_twice_keeps_matching_its_entry(
    session: AsyncSession, test_user, test_workspace,
):
    """The earlier ids a row keeps are Securo's, not the bank's: a row the
    sync re-keyed once still takes the entry's next rewording."""
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    await session.commit()
    texts = [
        (None, "CONCEPTO TRANSFERENCIA A FAVOR DE AHORRO"),
        (None, "TRANSFERENCIA A FAVOR DE CONCEPTO AHORRO"),
        ("2026-11-11.5", "TRASPASO: AHORRO"),
    ]
    for reference, text in texts:
        await _sync_eb(
            session, conn, test_workspace.id, test_user.id,
            [_eb_txn(_eb_reworded_payload(reference, text))],
        )
    (row,) = await _account_rows(session, account_id)
    assert row.external_id == _eb_txn(_eb_reworded_payload(*texts[-1])).external_id


@pytest.mark.asyncio
async def test_sync_enable_banking_typed_conversion_survives_the_fold(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """A hold whose conversion the user typed keeps it: it takes the booked
    row's id instead of going."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
    hold_id, _, booked = await _store_twins(
        session, test_user.id, test_workspace.id, account,
        amount_primary_typed=Decimal("3000.00"), amount_primary_typed_currency="NOK",
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    (row,) = await _account_rows(session, account_id)
    assert (row.id, row.external_id, row.amount_primary_typed) == (
        hold_id, booked.external_id, Decimal("3000.00"),
    )


@pytest.mark.asyncio
async def test_sync_enable_banking_folded_hold_still_listed_is_not_inserted_again(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """Nordea keeps listing a hold beside its booked entry: once the fold
    removed the stored hold, the booked row answers for the hold's id, and
    the next syncs insert nothing."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    _, booked_id, booked = await _store_twins(session, test_user.id, test_workspace.id, account)
    hold = _eb_txn(_flytoget("PDNG"), "pending")

    inserted: list[str] = []
    real_add = AsyncSession.add

    def spy_add(self, instance, *args, **kwargs):
        if isinstance(instance, Transaction):
            inserted.append(instance.external_id)
        return real_add(self, instance, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "add", spy_add)
    for _ in range(3):
        conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
        await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked, hold])
        (row,) = await _account_rows(session, account_id)
        assert (row.id, row.status) == (booked_id, "posted")
    assert hold.external_id not in inserted


@pytest.mark.asyncio
async def test_sync_enable_banking_hold_left_out_of_pnl_survives_the_fold(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """A hold the user left out of P&L folds into its booked row, which
    keeps that choice."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
    _, _, booked = await _store_twins(
        session, test_user.id, test_workspace.id, account, exclude_from_pnl=True,
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    (row,) = await _account_rows(session, account_id)
    assert (row.external_id, row.exclude_from_pnl) == (booked.external_id, True)


@pytest.mark.asyncio
async def test_sync_enable_banking_hold_hidden_from_dashboard_survives_the_fold(
    session: AsyncSession, test_user, test_workspace, monkeypatch,
):
    """A hold the user hid from the dashboard folds into its booked row, which
    stays hidden (#2056)."""
    _pin_fold_day(monkeypatch)
    conn, account = await _eb_account(session, test_user.id, test_workspace.id)
    account_id = account.id
    conn.last_sync_at = datetime(2026, 11, 26, tzinfo=timezone.utc)
    _, _, booked = await _store_twins(
        session, test_user.id, test_workspace.id, account, hide_from_dashboard=True,
    )

    await _sync_eb(session, conn, test_workspace.id, test_user.id, [booked])

    (row,) = await _account_rows(session, account_id)
    assert (row.external_id, row.hide_from_dashboard) == (booked.external_id, True)


# ---------------------------------------------------------------------------
# Payouts linked to a credit follow what the sync does to it (#2457)
# ---------------------------------------------------------------------------


async def _payout_holding(session, user_id, workspace_id, currency: str) -> Asset:
    asset = Asset(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id, name="Acme",
        type="stock", currency=currency, valuation_method="market_price",
        ticker="ACME3.SA", last_price=Decimal("30.00"), position=0,
    )
    session.add(asset)
    await session.commit()
    return asset


async def _link_payout(session, workspace_id, tx: Transaction, asset_id, part: str, tax: str):
    """Link `tx` to the holding as the route does, the part being the net."""
    from app.schemas.asset_income import AssetIncomeLinkInput
    from app.services import asset_income_service

    await asset_income_service.replace_links(session, workspace_id, tx, [
        AssetIncomeLinkInput(
            asset_id=asset_id, income_type="dividend",
            cash_amount=Decimal(part), tax_withheld=Decimal(tax), cash_basis="net",
        ),
    ])
    await session.commit()


async def _payout_of(session, asset_id):
    from app.models.asset_income import AssetIncome

    return (await session.execute(
        select(AssetIncome)
        .where(AssetIncome.asset_id == asset_id)
        .execution_options(populate_existing=True)
    )).scalar_one()


async def _sync_over_a_linked_placeholder(
    session, user, workspace, *, placeholder_currency: str, charge: TransactionData,
    asset_currency: str,
):
    """A credit bill's placeholder on a BRL checking account, linked to a
    holding for 100 net with 15 withheld, then a sync bringing `charge`.
    Returns the placeholder's id and the holding's."""
    from app.schemas.recurring_transaction import RecurringTransactionCreate
    from app.services import reconciliation_policy, reconciliation_rule_service
    from app.services.recurring_transaction_service import create_recurring_transaction

    conn = await _make_connection(session, user.id)
    account = Account(
        id=uuid.uuid4(), user_id=user.id, connection_id=conn.id,
        workspace_id=workspace.id, name="Checking", type="checking",
        external_id="acc-payout", balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.commit()
    conn_id, account_id = conn.id, account.id
    await reconciliation_rule_service.upsert_override(
        session, workspace.id, user.id,
        reconciliation_policy.MATCH_RECURRING["node"], "same_account_exact",
        {"when": {"amount": {"match": "tolerance", "percent": "10"},
                  "unique_candidate": True}},
    )
    bill = await create_recurring_transaction(
        session, workspace.id, user.id,
        RecurringTransactionCreate(
            description="FII Rendimento", amount=Decimal("100"),
            currency=placeholder_currency, type="credit", frequency="monthly",
            start_date=date(2025, 1, 10), account_id=account_id,
        ),
    )
    bill.next_occurrence = date(2025, 2, 10)
    placeholder = Transaction(
        user_id=user.id, workspace_id=workspace.id, account_id=account_id,
        description="FII Rendimento", amount=Decimal("100"),
        currency=placeholder_currency, date=date(2025, 1, 10), type="credit",
        source="recurring", status="posted", recurring_transaction_id=bill.id,
        amount_primary=Decimal("100") if placeholder_currency == "BRL" else Decimal("490"),
        fx_rate_used=Decimal("1") if placeholder_currency == "BRL" else Decimal("4.9"),
    )
    session.add(placeholder)
    await session.commit()
    asset = await _payout_holding(session, user.id, workspace.id, asset_currency)
    placeholder_id, asset_id = placeholder.id, asset.id
    await _link_payout(session, workspace.id, placeholder, asset_id, "100", "15")

    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    provider.get_accounts = AsyncMock(return_value=[
        AccountData(external_id="acc-payout", name="Checking", type="checking",
                    balance=Decimal("0"), currency="BRL"),
    ])
    provider.get_transactions = AsyncMock(return_value=[charge])
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn_id, workspace.id, user.id)
    return placeholder_id, asset_id


@pytest.mark.asyncio
async def test_sync_charge_smaller_than_a_linked_placeholder_shares_out_its_payout(
    session: AsyncSession, test_user, test_workspace,
):
    """A charge under the tolerance takes over a placeholder linked for more
    than it: the payout's part shrinks to the charge, and its tax and gross
    with it (net basis: gross = part + tax)."""
    charge = TransactionData(
        external_id="s-div", description="FII RENDIMENTO", amount=Decimal("95.00"),
        date=date(2025, 1, 11), type="credit", status="posted", currency="BRL",
    )
    placeholder_id, asset_id = await _sync_over_a_linked_placeholder(
        session, test_user, test_workspace,
        placeholder_currency="BRL", charge=charge, asset_currency="BRL",
    )

    row = await session.get(Transaction, placeholder_id, populate_existing=True)
    assert row is not None
    assert (row.external_id, row.amount) == ("s-div", Decimal("95.00"))
    payout = await _payout_of(session, asset_id)
    assert payout.cash_transaction_id == placeholder_id
    assert (payout.cash_amount, payout.tax_withheld, payout.amount) == (
        Decimal("95.00"), Decimal("14.25"), Decimal("109.25"),
    )


@pytest.mark.asyncio
async def test_sync_charge_in_another_currency_lets_a_placeholders_payout_go(
    session: AsyncSession, test_user, test_workspace,
):
    """A USD credit bill answered by a BRL charge (#1073): the payout cannot
    be read through a credit in another currency, so it stays on its holding
    as entered, paid on the credit's date (the placeholder keeps its own)."""
    charge = TransactionData(
        external_id="s-div", description="FII RENDIMENTO", amount=Decimal("490.00"),
        date=date(2025, 1, 11), type="credit", status="posted", currency="BRL",
    )
    placeholder_id, asset_id = await _sync_over_a_linked_placeholder(
        session, test_user, test_workspace,
        placeholder_currency="USD", charge=charge, asset_currency="USD",
    )

    row = await session.get(Transaction, placeholder_id, populate_existing=True)
    assert row is not None
    assert (row.external_id, row.currency, row.date) == ("s-div", "BRL", date(2025, 1, 10))
    payout = await _payout_of(session, asset_id)
    assert (payout.cash_transaction_id, payout.cash_amount, payout.date) == (
        None, None, row.date,
    )
    assert (payout.tax_withheld, payout.amount) == (Decimal("15.00"), Decimal("115.00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected_amount", ["20.00", "-25.00"])
async def test_simplefin_correction_carries_a_linked_credits_payout(
    session: AsyncSession, test_user, test_workspace, corrected_amount,
):
    """The provider corrects a synced credit linked to a holding under the
    same id (#1398): a smaller credit shares its payout out over the new
    amount, and one that turns into a debit lets it go."""
    conn = await _make_connection(session, test_user.id, "Citi")
    conn.provider = "simplefin"
    conn.credentials = {"access_url": "https://u:p@bridge.example/simplefin"}
    await session.commit()

    posted = int(datetime.now(timezone.utc).timestamp()) - 86400
    provisional = {
        "id": "TRN-DIV", "posted": posted, "amount": "25.00",
        "description": "DIVIDEND ACME", "payee": "Acme", "pending": True,
    }
    await _simplefin_resync(session, conn, test_workspace.id, test_user.id, provisional)
    tx = (await session.execute(
        select(Transaction).where(Transaction.external_id == "TRN-DIV")
    )).scalar_one()
    assert (tx.type, tx.amount, tx.currency) == ("credit", Decimal("25.00"), "USD")
    tx_id, tx_date = tx.id, tx.date
    asset = await _payout_holding(session, test_user.id, test_workspace.id, "USD")
    asset_id = asset.id
    await _link_payout(session, test_workspace.id, tx, asset_id, "25", "5")

    corrected = {**provisional, "amount": corrected_amount}
    await _simplefin_resync(session, conn, test_workspace.id, test_user.id, corrected)

    row = await session.get(Transaction, tx_id, populate_existing=True)
    assert row is not None
    payout = await _payout_of(session, asset_id)
    if corrected_amount == "20.00":
        assert (row.type, row.amount) == ("credit", Decimal("20.00"))
        assert payout.cash_transaction_id == tx_id
        assert (payout.cash_amount, payout.tax_withheld, payout.amount) == (
            Decimal("20.00"), Decimal("4.00"), Decimal("24.00"),
        )
    else:
        assert row.type == "debit"
        assert (payout.cash_transaction_id, payout.cash_amount, payout.date) == (
            None, None, tx_date,
        )
        assert (payout.tax_withheld, payout.amount) == (Decimal("5.00"), Decimal("30.00"))


@pytest.mark.asyncio
async def test_phantom_cleanup_keeps_a_credit_that_backs_a_payout(
    session: AsyncSession, test_user, test_workspace
):
    """A re-keyed twin looks like a phantom, but when it backs a holding's
    payout, deleting it would take the payout with it (#2457): the cleanup
    keeps it, and still removes a twin nothing hangs off."""
    from app.models.asset import Asset
    from app.models.asset_income import AssetIncome
    from app.schemas.asset_income import AssetIncomeLinkInput
    from app.services import asset_income_service

    conn = await _make_connection(session, test_user.id, "Payout twin bank")
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=conn.id, external_id="twin-broker-1", name="Corretora",
        type="checking", balance=Decimal("1000"), currency="BRL",
    )
    holding = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Acme",
        type="stock", currency="BRL", valuation_method="manual", position=0,
    )
    session.add_all([account, holding])
    await session.flush()
    account_id = account.id

    payment_day = date.today()
    rows = {}
    for external_id, pair, description in (
        ("div-paired", uuid.uuid4(), "DIVIDENDOS ACME"),
        ("div-linked-twin", None, "DIVIDENDOS ACME"),
        ("fee-paired", uuid.uuid4(), "TAXA CUSTODIA"),
        ("fee-plain-twin", None, "TAXA CUSTODIA"),
    ):
        rows[external_id] = Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account_id, external_id=external_id, description=description,
            amount=Decimal("50.00"), date=payment_day, type="credit", status="posted",
            source="sync", currency="BRL", transfer_pair_id=pair,
            created_at=datetime.now(timezone.utc),
        )
        session.add(rows[external_id])
    await session.flush()
    await asset_income_service.replace_links(
        session, test_workspace.id, rows["div-linked-twin"],
        [AssetIncomeLinkInput(asset_id=holding.id, income_type="dividend")],
    )
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    mock_provider.get_accounts = AsyncMock(return_value=[
        AccountData(
            external_id="twin-broker-1", name="Corretora", type="checking",
            balance=Decimal("1000"), currency="BRL",
        ),
    ])
    # Only the paired rows are still returned: each unpaired one is a
    # re-keyed twin of its sibling.
    mock_provider.get_transactions = AsyncMock(return_value=[
        TransactionData(
            external_id=external_id, description=description,
            amount=Decimal("50.00"), date=payment_day, type="credit",
            currency="BRL", status="posted",
        )
        for external_id, description in (
            ("div-paired", "DIVIDENDOS ACME"), ("fee-paired", "TAXA CUSTODIA"),
        )
    ])

    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    left = set((await session.execute(
        select(Transaction.external_id).where(Transaction.account_id == account_id)
    )).scalars())
    assert "div-linked-twin" in left
    assert "fee-plain-twin" not in left
    payout = await session.scalar(select(AssetIncome).where(AssetIncome.asset_id == holding.id))
    assert payout is not None
    assert payout.cash_transaction_id == rows["div-linked-twin"].id
