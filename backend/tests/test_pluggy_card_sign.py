"""Pluggy card entries take their direction from the sign (#2330).

Pluggy documents that on a credit card account a positive ``amount`` is a
charge and a negative one a payment or credit. ``type`` only says DEBIT or
CREDIT, and the sandbox card sends purchases as CREDIT, which the parser used
to import as income. On card accounts the sign decides now; ``type`` breaks a
zero amount only. Bank accounts keep reading ``type`` first.
"""

import logging
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.providers.base import ACCOUNT_READ_KEY, AccountData, TransactionData
from app.providers.pluggy import PluggyProvider
from app.services import dashboard_service
from app.services.connection_service import (
    SYNC_PAYEE_KEY,
    _for_account,
    _refresh_provider_values,
    _reread_stored_rows,
    sync_connection,
)
from app.services.payee_service import get_or_create_payee

CARD_EXT_ID = "card-1"


def _raw(ext_id: str, amount: float, pluggy_type: str | None, **extra) -> dict:
    raw = {
        "id": ext_id,
        "description": "NETFLIX.COM",
        "amount": amount,
        "date": "2026-11-10T00:00:00.000Z",
        "status": "POSTED",
        "currencyCode": "BRL",
    }
    if pluggy_type is not None:
        raw["type"] = pluggy_type
    raw.update(extra)
    return raw


def _read(raw: dict, account_type: str) -> TransactionData:
    provider = PluggyProvider()
    return provider.for_account(provider._parse_transaction(raw, "auto"), account_type)


# --- parse -----------------------------------------------------------------


def test_card_purchase_sent_as_credit_is_a_debit():
    txn = _read(_raw("p1", 55.90, "CREDIT"), "credit_card")
    assert txn.type == "debit"
    assert txn.amount == Decimal("55.9")
    assert txn.previous_type == "credit"


@pytest.mark.parametrize("pluggy_type", ["CREDIT", "DEBIT"])
def test_card_bill_payment_is_a_credit(pluggy_type):
    txn = _read(
        _raw("pay1", -1500, pluggy_type, description="Pagamento de fatura"),
        "credit_card",
    )
    assert txn.type == "credit"
    assert txn.amount == Decimal("1500")


def test_card_purchase_sent_as_debit_stays_a_debit():
    txn = _read(_raw("p2", 55.90, "DEBIT"), "credit_card")
    assert txn.type == "debit"
    assert txn.previous_type is None


def test_card_refund_with_a_negative_amount_stays_a_credit():
    txn = _read(_raw("r1", -55.90, "CREDIT", operationType="ESTORNO"), "credit_card")
    assert txn.type == "credit"


def test_sandbox_card_purchase_with_negative_amount_reads_as_a_credit():
    """The Pluggy Bank sandbox card sends purchases as CREDIT with a negative
    amount (homolog, #2330: SMART FIT, -89.9, operationType null). Under both
    of Pluggy's documented rules that is an inflow, so no type/sign rule can
    read it as a charge; this pins the behavior so it stays explicit."""
    txn = _read(
        _raw("sf", -89.9, "CREDIT", description="SMART FIT ACADEMIA", operationType=None),
        "credit_card",
    )
    assert txn.type == "credit"
    assert txn.previous_type is None


@pytest.mark.parametrize(
    ("pluggy_type", "amount"), [("LATE_PAYMENT_FEE", 500), ("IOF", 100)]
)
def test_card_fee_with_an_unknown_type_reads_by_the_card_sign(pluggy_type, amount):
    """A type other than DEBIT/CREDIT used to fall back to the bank sign
    (positive -> credit); on a card a positive amount is a charge."""
    txn = _read(_raw("fee", amount, pluggy_type), "credit_card")
    assert txn.type == "debit"


@pytest.mark.parametrize(("amount", "expected"), [(-30, "credit"), (0, "credit")])
def test_card_without_type_reads_by_the_card_sign(amount, expected):
    assert _read(_raw("nt", amount, None), "credit_card").type == expected


@pytest.mark.parametrize(
    ("pluggy_type", "expected"), [("DEBIT", "debit"), ("CREDIT", "credit")]
)
def test_card_zero_amount_falls_back_to_type(pluggy_type, expected):
    assert _read(_raw("z1", 0, pluggy_type), "credit_card").type == expected


@pytest.mark.parametrize(
    ("amount", "pluggy_type", "expected"),
    [
        (55.90, "CREDIT", "credit"),
        (-55.90, "CREDIT", "credit"),
        (55.90, "DEBIT", "debit"),
        (-55.90, "DEBIT", "debit"),
        (55.90, None, "credit"),
        (-55.90, None, "debit"),
    ],
)
@pytest.mark.parametrize("account_type", ["checking", "savings"])
def test_bank_accounts_keep_type_first_then_sign(account_type, amount, pluggy_type, expected):
    txn = _read(_raw("b1", amount, pluggy_type), account_type)
    assert txn.type == expected
    assert txn.previous_type is None


def test_listing_without_account_keeps_the_old_reading():
    """The parse alone does not know the account: `for_account` decides."""
    txn = PluggyProvider()._parse_transaction(_raw("p1", 55.90, "CREDIT"), "auto")
    assert txn.type == "credit"


def test_disagreements_are_logged_once_per_account_as_a_count(caplog):
    provider = PluggyProvider()
    # A fixed id: a random one may hold "55" and fail the check below.
    account = Account(id=uuid.UUID("00000000-0000-4000-8000-000000000001"), type="credit_card")
    listed = [
        provider._parse_transaction(_raw("p1", 55.90, "CREDIT"), "auto"),
        provider._parse_transaction(_raw("p2", 21.90, "CREDIT"), "auto"),
        provider._parse_transaction(_raw("p3", 89.90, "DEBIT"), "auto"),
    ]
    with caplog.at_level(logging.INFO, logger="app.services.connection_service"):
        read = _for_account(provider, account, listed)

    assert [t.type for t in read] == ["debit", "debit", "debit"]
    messages = [r.getMessage() for r in caplog.records if "sign" in r.getMessage()]
    assert len(messages) == 1
    assert " 2 entries" in messages[0]
    assert "NETFLIX" not in messages[0] and "55" not in messages[0]


# --- re-sync of stored rows -------------------------------------------------


async def _stored(session, user, account, raw, *, txn_type: str) -> Transaction:
    row = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        external_id=raw["id"],
        description=raw["description"],
        amount=Decimal(str(abs(raw["amount"]))),
        currency="BRL",
        date=date(2026, 11, 10),
        type=txn_type,
        source="sync",
        raw_data=raw,
    )
    session.add(row)
    await session.flush()
    return row


async def _resync(session, row: Transaction, raw: dict, account_type: str) -> None:
    provider = PluggyProvider()
    incoming = provider.for_account(provider._parse_transaction(raw, "auto"), account_type)
    await _refresh_provider_values(
        session,
        provider,
        row,
        incoming,
        payee_source="auto",
        account_currency="BRL",
        user_currency="BRL",
        account_type=account_type,
    )


@pytest.mark.asyncio
async def test_card_row_stored_as_credit_is_corrected_on_resync(
    session: AsyncSession, test_user, test_account
):
    raw = _raw("p1", 55.90, "CREDIT")
    row = await _stored(session, test_user, test_account, raw, txn_type="credit")

    await _resync(session, row, raw, "credit_card")

    assert row.type == "debit"
    assert row.amount == Decimal("55.90")


@pytest.mark.asyncio
async def test_card_row_the_user_retyped_is_left_alone(
    session: AsyncSession, test_user, test_account
):
    """Pluggy and the sign agree on debit; the user made it a credit."""
    raw = _raw("p2", 55.90, "DEBIT")
    row = await _stored(session, test_user, test_account, raw, txn_type="credit")

    await _resync(session, row, raw, "credit_card")

    assert row.type == "credit"


@pytest.mark.asyncio
async def test_bank_row_is_not_retyped_on_resync(
    session: AsyncSession, test_user, test_account
):
    raw = _raw("b1", 55.90, "CREDIT")
    row = await _stored(session, test_user, test_account, raw, txn_type="credit")

    await _resync(session, row, raw, "checking")

    assert row.type == "credit"


@pytest.mark.asyncio
async def test_card_row_stored_by_the_sign_keeps_a_type_the_user_set(
    session: AsyncSession, test_user, test_account
):
    """The user made a sign-read purchase a credit: the older reading is no excuse."""
    raw = {**_raw("p3", 55.90, "CREDIT"), ACCOUNT_READ_KEY: True}
    row = await _stored(session, test_user, test_account, raw, txn_type="credit")

    await _resync(session, row, raw, "credit_card")

    assert row.type == "credit"


@pytest.mark.asyncio
async def test_card_row_stored_as_credit_takes_the_receiver_as_payee(
    session: AsyncSession, test_user, test_account
):
    """Read as a credit, the payload named the payer; as a charge, the receiver."""
    raw = _raw(
        "p4", 55.90, "CREDIT", description="PIX ENVIADO",
        paymentData={"payer": {"name": "Owner"}, "receiver": {"name": "Shop"}},
    )
    row = await _stored(session, test_user, test_account, raw, txn_type="credit")
    row.payee = "Owner"

    await _resync(session, row, raw, "credit_card")

    assert row.type == "debit"
    assert row.payee == "Shop"


@pytest.mark.asyncio
async def test_card_row_stored_as_credit_keeps_a_payee_the_user_named(
    session: AsyncSession, test_user, test_account
):
    raw = _raw(
        "p5", 55.90, "CREDIT", description="PIX ENVIADO",
        paymentData={"payer": {"name": "Owner"}, "receiver": {"name": "Shop"}},
    )
    row = await _stored(session, test_user, test_account, raw, txn_type="credit")
    row.payee = "Gym"

    await _resync(session, row, raw, "credit_card")

    assert row.type == "debit"
    assert row.payee == "Gym"


# --- full sync --------------------------------------------------------------


class _SandboxPluggy(PluggyProvider):
    """The real parser over a canned listing, as the sandbox card sends it."""

    rereads_by_date = False

    def __init__(self, listed: list[dict]):
        super().__init__()
        self._listed = listed
        self._by_date: list[dict] = []

    async def refresh_credentials(self, credentials: dict) -> dict:
        return credentials

    async def get_institution_logo(self, credentials):
        return None

    async def get_holding_trades(self, *args, **kwargs):
        return []

    async def get_accounts(self, credentials: dict):
        return [
            AccountData(
                external_id=CARD_EXT_ID, name="Mastercard Black", type="credit_card",
                balance=Decimal("0"), currency="BRL",
            )
        ]

    async def get_bills(self, credentials: dict, account_external_id: str):
        return []

    async def get_holdings(self, credentials: dict):
        return []

    async def get_transactions(self, credentials, account_external_id, since=None, payee_source="auto"):
        return [self._parse_transaction(raw, payee_source) for raw in self._listed]

    async def get_transactions_by_date(self, credentials, account_external_id, date_from, payee_source="auto"):
        return [self._parse_transaction(raw, payee_source) for raw in self._by_date]


class _RereadingPluggy(_SandboxPluggy):
    """Lists nothing new; the re-read by date returns the given entries."""

    rereads_by_date = True

    def __init__(self, listed: list[dict], by_date: list[dict]):
        super().__init__(listed)
        self._by_date = by_date


async def _card_connection(session, user, workspace):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
        external_id=f"item-{uuid.uuid4().hex[:8]}", institution_name="Pluggy Bank",
        credentials={"item_id": "x"}, status="active", settings={},
        last_sync_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, connection_id=conn.id,
        external_id=CARD_EXT_ID, name="Mastercard Black", type="credit_card",
        balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    return conn, account


async def _sync(session, conn, workspace, user, provider):
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, workspace.id, user.id)


@pytest.mark.asyncio
async def test_sync_imports_sandbox_card_purchases_as_expenses_not_income(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _card_connection(session, test_user, test_workspace)
    account_id = account.id
    await session.commit()
    listed = [
        _raw("nf", 55.90, "CREDIT", date="2026-11-10T00:00:00.000Z"),
        _raw("sp", 21.90, "CREDIT", description="SPOTIFY AB", date="2026-11-12T00:00:00.000Z"),
        _raw("pay", -1500, "CREDIT", description="Pagamento de fatura", date="2026-11-05T00:00:00.000Z"),
    ]

    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy(listed))

    rows = {
        t.external_id: t
        for t in (await session.execute(
            select(Transaction).where(Transaction.account_id == account_id)
        )).scalars()
    }
    assert rows["nf"].type == "debit"
    assert rows["sp"].type == "debit"
    assert rows["pay"].type == "credit"


@pytest.mark.asyncio
async def test_sync_corrects_a_card_row_imported_as_income(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _card_connection(session, test_user, test_workspace)
    raw = _raw("nf", 55.90, "CREDIT")
    await _stored(session, test_user, account, raw, txn_type="credit")
    await session.commit()

    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy([raw]))

    row = (await session.execute(
        select(Transaction).where(Transaction.external_id == "nf")
    )).scalar_one()
    assert row.type == "debit"


@pytest.mark.asyncio
async def test_dashboard_income_leaves_out_a_synced_card_purchase(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _card_connection(session, test_user, test_workspace)
    await session.commit()
    listed = [_raw("nf", 55.90, "CREDIT", date="2026-11-10T00:00:00.000Z")]

    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy(listed))
    summary = await dashboard_service.get_summary(
        session, test_workspace.id, test_user.id, month=date(2026, 11, 1)
    )

    assert summary.monthly_income == pytest.approx(0)


async def _row(session, external_id: str) -> Transaction:
    return (await session.execute(
        select(Transaction).where(Transaction.external_id == external_id)
    )).scalar_one()


@pytest.mark.asyncio
async def test_sync_corrects_a_card_row_the_listing_no_longer_returns(
    session: AsyncSession, test_user, test_workspace
):
    """The incremental listing skips old entries; the stored payload is re-read once."""
    conn, account = await _card_connection(session, test_user, test_workspace)
    old = _raw("old", 55.90, "CREDIT", date="2026-10-01T00:00:00.000Z")
    hidden = _raw("hidden", 21.90, "CREDIT", date="2026-10-02T00:00:00.000Z")
    await _stored(session, test_user, account, old, txn_type="credit")
    (await _stored(session, test_user, account, hidden, txn_type="credit")).is_ignored = True
    await session.commit()

    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy([]))

    row = await _row(session, "old")
    assert row.type == "debit"
    assert (row.raw_data or {}).get(ACCOUNT_READ_KEY) is True
    assert (await _row(session, "hidden")).type == "credit"

    # Read once: a type the user sets afterwards survives the next sync.
    row.type = "credit"
    await session.commit()
    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy([]))

    assert (await _row(session, "old")).type == "credit"


@pytest.mark.asyncio
async def test_sync_corrects_a_pending_card_row_promoted_by_the_reread(
    session: AsyncSession, test_user, test_workspace
):
    """A pending row stored as a credit settles through the re-read by date."""
    conn, account = await _card_connection(session, test_user, test_workspace)
    today = datetime.now(timezone.utc).date()
    stamp = f"{today.isoformat()}T00:00:00.000Z"
    pending = _raw("pend", 55.90, "CREDIT", date=stamp, status="PENDING")
    row = await _stored(session, test_user, account, pending, txn_type="credit")
    row.status = "pending"
    row.date = today
    await session.commit()
    posted = _raw("pend", 55.90, "CREDIT", date=stamp, status="POSTED")

    await _sync(session, conn, test_workspace, test_user, _RereadingPluggy([], [posted]))

    row = await _row(session, "pend")
    assert row.status == "posted"
    assert row.type == "debit"


@pytest.mark.asyncio
async def test_sync_leaves_bank_rows_unstamped(
    session: AsyncSession, test_user, test_workspace
):
    conn, account = await _card_connection(session, test_user, test_workspace)
    account.type = "checking"
    raw = _raw("bank", 55.90, "CREDIT", date="2026-10-01T00:00:00.000Z")
    await _stored(session, test_user, account, raw, txn_type="credit")
    await session.commit()

    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy([]))

    row = await _row(session, "bank")
    assert row.type == "credit"
    assert ACCOUNT_READ_KEY not in (row.raw_data or {})


@pytest.mark.asyncio
async def test_sync_matches_a_pending_card_row_posted_under_a_new_id(
    session: AsyncSession, test_user, test_workspace
):
    """The stored row is re-read before the listing, so its posted twin finds it."""
    conn, account = await _card_connection(session, test_user, test_workspace)
    account_id = account.id
    today = datetime.now(timezone.utc).date()
    stamp = f"{today.isoformat()}T00:00:00.000Z"
    pending = _raw("hold", 55.90, "CREDIT", date=stamp, status="PENDING")
    row = await _stored(session, test_user, account, pending, txn_type="credit")
    row.status = "pending"
    row.date = today
    await session.commit()
    posted = _raw("booked", 55.90, "CREDIT", date=stamp, status="POSTED")

    await _sync(session, conn, test_workspace, test_user, _SandboxPluggy([posted]))

    rows = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id, Transaction.external_id.is_not(None)
        )
    )).scalars().all()
    assert [(t.external_id, t.status, t.type) for t in rows] == [("booked", "posted", "debit")]


@pytest.mark.asyncio
async def test_reread_keeps_the_synced_payee_record_it_moves(
    session: AsyncSession, test_user, test_workspace
):
    """The stamp goes on the row as the correction left it, payee record included."""
    _, account = await _card_connection(session, test_user, test_workspace)
    owner = await get_or_create_payee(
        session, test_user.id, "Owner", workspace_id=test_workspace.id
    )
    raw = {
        **_raw(
            "p6", 55.90, "CREDIT", description="PIX ENVIADO",
            paymentData={"payer": {"name": "Owner"}, "receiver": {"name": "Shop"}},
        ),
        SYNC_PAYEE_KEY: str(owner.id),
    }
    row = await _stored(session, test_user, account, raw, txn_type="credit")
    row.payee = "Owner"
    row.payee_id = owner.id

    await _reread_stored_rows(
        session, PluggyProvider(), account,
        payee_source="auto", account_currency="BRL", user_currency="BRL",
    )

    assert row.type == "debit"
    assert row.payee == "Shop"
    assert row.payee_id is not None and row.payee_id != owner.id
    stored = row.raw_data or {}
    assert stored[SYNC_PAYEE_KEY] == str(row.payee_id)
    assert stored[ACCOUNT_READ_KEY] is True
