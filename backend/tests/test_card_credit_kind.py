"""A card refund and a bill payment are told apart by what the bank says (#848).

Both reach a card as a credit. The bill used to guess which one it was from
the category and the transfer pair, so a refund filed in a transfer-like
category, or paired with an unrelated debit of the same amount, stopped
reducing the bill. The bank's own classification decides now; a row without
one keeps the older reading.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.transaction import Transaction
from app.providers.base import AccountData
from app.providers.pluggy import PluggyProvider
from app.services.account_service import get_account_summary
from app.services.connection_service import sync_connection
from app.services.transfer_detection_service import detect_transfer_pairs

CARD = "card-1"


def _day(days_ago: int) -> date:
    return app_today() - timedelta(days=days_ago)


def _raw(ext_id: str, amount: float, days_ago: int, operation: str | None = None) -> dict:
    """A card entry as Pluggy lists it: positive is a charge, negative a credit."""
    return {
        "id": ext_id,
        "description": f"ENTRY {ext_id}",
        "amount": amount,
        "type": "DEBIT" if amount > 0 else "CREDIT",
        "date": f"{_day(days_ago).isoformat()}T12:00:00.000Z",
        "status": "POSTED",
        "currencyCode": "BRL",
        "operationType": operation,
    }


def _purchases() -> list[dict]:
    return [_raw("buy-1", 60, 10), _raw("buy-2", 40, 8)]


class _Pluggy(PluggyProvider):
    """The real parser over a canned listing."""

    rereads_by_date = True

    def __init__(self, listed: list[dict], reread: list[dict] | None = None):
        super().__init__()
        self._listed = listed
        self._reread = reread or []

    async def refresh_credentials(self, credentials):
        return credentials

    async def get_institution_logo(self, credentials):
        return None

    async def get_holding_trades(self, *args, **kwargs):
        return []

    async def get_accounts(self, credentials):
        owed = sum((Decimal(str(raw["amount"])) for raw in self._listed), Decimal("0"))
        return [AccountData(
            external_id=CARD, name="Card", type="credit_card", balance=owed, currency="BRL",
        )]

    async def get_bills(self, credentials, account_external_id):
        return []

    async def get_holdings(self, credentials):
        return []

    async def get_transactions(self, credentials, account_external_id, since=None, payee_source="auto"):
        return [self._parse_transaction(raw, payee_source) for raw in self._listed]

    async def get_transactions_by_date(self, credentials, account_external_id, date_from, payee_source="auto"):
        return [self._parse_transaction(raw, payee_source) for raw in self._reread]


class _Card:
    """A synced card beside a checking account, read as the account page does."""

    def __init__(self, session, user_id, workspace_id, connection_id, card_id, checking_id, transfers_id):
        self.session = session
        self.user_id, self.workspace_id = user_id, workspace_id
        self.connection_id, self.id = connection_id, card_id
        self.checking_id, self.transfers_id = checking_id, transfers_id

    async def sync(self, *listed: dict, reread: list[dict] | None = None) -> None:
        provider = _Pluggy(list(listed), reread)
        with patch("app.services.connection_service.get_provider", return_value=provider), \
             patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
            await sync_connection(self.session, self.connection_id, self.workspace_id, self.user_id)

    async def row(self, ext_id: str) -> Transaction:
        return (await self.session.execute(
            select(Transaction)
            .where(Transaction.account_id == self.id, Transaction.external_id == ext_id)
            .execution_options(populate_existing=True)
        )).scalar_one()

    async def file_as_transfer(self, ext_id: str) -> None:
        (await self.row(ext_id)).category_id = self.transfers_id
        await self.session.commit()

    async def checking_debit(self, amount: str, days_ago: int) -> Transaction:
        tx = Transaction(
            id=uuid.uuid4(), user_id=self.user_id, workspace_id=self.workspace_id,
            account_id=self.checking_id, description="checking debit", amount=Decimal(amount),
            currency="BRL", date=_day(days_ago), type="debit", source="sync", status="posted",
            created_at=datetime.now(timezone.utc),
        )
        self.session.add(tx)
        await self.session.commit()
        return tx

    async def bill_total(self) -> Decimal:
        summary = await get_account_summary(
            self.session, self.id, self.workspace_id, date_from=_day(20), date_to=_day(0),
        )
        assert summary is not None
        assert summary["monthly_expenses"] == summary["projected_expenses"]
        return Decimal(str(summary["monthly_expenses"])).quantize(Decimal("0.01"))


@pytest_asyncio.fixture
async def card(session, test_user, test_workspace) -> _Card:
    connection = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, provider="pluggy",
        external_id="item-848", institution_name="Bank", credentials={"item_id": "x"},
        status="active", settings={}, last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.flush()
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        connection_id=connection.id, external_id=CARD, name="Card", type="credit_card",
        balance=Decimal("0"), currency="BRL",
    )
    checking = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Checking", type="checking", balance=Decimal("0"), currency="BRL",
    )
    transfers = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Own transfers", treat_as_transfer=True,
    )
    session.add_all([account, checking, transfers])
    await session.commit()
    return _Card(
        session, test_user.id, test_workspace.id, connection.id, account.id, checking.id, transfers.id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["ESTORNO", "CASHBACK"])
async def test_refund_in_a_transfer_category_reduces_the_bill(card, operation):
    await card.sync(*_purchases(), _raw("refund", -10, 5, operation))
    assert await card.bill_total() == Decimal("90.00")

    await card.file_as_transfer("refund")

    assert await card.bill_total() == Decimal("90.00")


@pytest.mark.asyncio
async def test_refund_is_not_paired_with_a_debit_of_the_same_amount(card):
    debit = await card.checking_debit("10.00", 5)

    await card.sync(*_purchases(), _raw("refund", -10, 5, "ESTORNO"))
    await detect_transfer_pairs(card.session, card.workspace_id)
    await card.session.commit()

    await card.session.refresh(debit)
    assert (await card.row("refund")).transfer_pair_id is None
    assert debit.transfer_pair_id is None
    assert await card.bill_total() == Decimal("90.00")


@pytest.mark.asyncio
async def test_refund_already_paired_counts_once_and_not_against_older_debt(card):
    """A pair made by hand, or before the bank's word was read, is kept. The
    refund still comes off this bill, not off last cycle's unpaid 300."""
    await card.sync(_raw("old", 300, 40), *_purchases(), _raw("refund", -10, 5, "ESTORNO"))
    (await card.row("refund")).transfer_pair_id = uuid.uuid4()
    await card.session.commit()

    assert await card.bill_total() == Decimal("90.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("paired", [False, True])
async def test_payment_of_the_previous_bill_leaves_new_purchases_alone(card, paired):
    """Nobody filed the payment in a category: the bank's word is enough, and
    a payment still finds its debit in the checking account."""
    if paired:
        await card.checking_debit("300.00", 15)

    await card.sync(
        _raw("old", 300, 40), *_purchases(), _raw("pay", -300, 15, "PAGAMENTO_FATURA"),
    )

    assert ((await card.row("pay")).transfer_pair_id is not None) is paired
    assert await card.bill_total() == Decimal("100.00")


@pytest.mark.asyncio
async def test_rows_without_the_signal_keep_the_older_reading(card):
    await card.checking_debit("25.00", 5)

    await card.sync(
        *_purchases(),
        _raw("plain", -10, 5),
        _raw("filed", -15, 5, "OUTROS"),
        _raw("paired", -25, 5, "PAGAMENTO"),
    )
    await card.file_as_transfer("filed")

    assert (await card.row("paired")).transfer_pair_id is not None
    # `plain` comes off as a refund and `filed` stays off the bill as a
    # payment. `paired` is a payment with no older debt to settle first.
    assert await card.bill_total() == Decimal("65.00")


@pytest.mark.parametrize(
    ("operation", "amount", "account_type", "expected"),
    [
        ("ESTORNO", -10, "credit_card", "refund"),
        ("CASHBACK", -10, "credit_card", "refund"),
        (" estorno ", -10, "credit_card", "refund"),
        ("PAGAMENTO_FATURA", -10, "credit_card", "payment"),
        ("PAGAMENTO", -10, "credit_card", None),
        ("OUTROS", -10, "credit_card", None),
        (None, -10, "credit_card", None),
        ("ESTORNO", 10, "credit_card", None),
        ("ESTORNO", -10, "checking", None),
    ],
)
def test_pluggy_classifies_only_what_the_bank_names(operation, amount, account_type, expected):
    provider = PluggyProvider()
    listed = provider._parse_transaction(_raw("entry", amount, 1, operation), "auto")
    assert provider.for_account(listed, account_type).card_credit_kind == expected


@pytest.mark.asyncio
async def test_a_stored_row_takes_the_mark_when_listed_again(card):
    await card.sync(*_purchases(), _raw("refund", -10, 5))
    await card.file_as_transfer("refund")
    assert await card.bill_total() == Decimal("100.00")

    await card.sync(*_purchases(), _raw("refund", -10, 5, "ESTORNO"))
    assert await card.bill_total() == Decimal("90.00")

    # A pending copy of the posted entry knows less, so it changes nothing.
    await card.sync(*_purchases(), {**_raw("refund", -10, 5), "status": "PENDING"})
    assert (await card.row("refund")).card_credit_kind == "refund"


@pytest.mark.asyncio
@pytest.mark.parametrize("reread", [False, True])
async def test_a_stored_mark_stays_when_the_bank_leaves_it_out(card, reread):
    hold = {**_raw("hold", 20, 6), "status": "PENDING"}
    await card.sync(*_purchases(), hold, _raw("refund", -10, 5, "ESTORNO"))
    await card.file_as_transfer("refund")

    if reread:
        await card.sync(*_purchases(), reread=[hold, _raw("refund", -10, 5)])
    else:
        await card.sync(*_purchases(), hold, _raw("refund", -10, 5))

    assert (await card.row("refund")).card_credit_kind == "refund"


@pytest.mark.asyncio
@pytest.mark.parametrize("ignored", [False, True])
async def test_a_stored_row_takes_the_mark_from_the_date_reread(card, ignored):
    """The listing no longer returns the refund, but the reread a pending hold
    asks for does. A row the person hid stays as it was."""
    hold = {**_raw("hold", 20, 6), "status": "PENDING"}
    await card.sync(*_purchases(), hold, _raw("refund", -10, 5))
    await card.file_as_transfer("refund")
    (await card.row("refund")).is_ignored = ignored
    await card.session.commit()

    unknown = _raw("never-stored", -7, 5, "ESTORNO")
    await card.sync(*_purchases(), reread=[hold, _raw("refund", -10, 5, "ESTORNO"), unknown])

    assert (await card.row("refund")).card_credit_kind == (None if ignored else "refund")
    assert (await card.row("hold")).status == "pending"
    stored = await card.session.scalars(
        select(Transaction.external_id).where(Transaction.account_id == card.id)
    )
    assert "never-stored" not in set(stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("ignored", [False, True])
async def test_a_hidden_row_keeps_its_mark_when_it_posts_under_a_new_id(card, ignored):
    pending = {**_raw("pending", -10, 5, "PAGAMENTO_FATURA"), "status": "PENDING"}
    await card.sync(*_purchases(), pending)
    row = await card.row("pending")
    row_id, row.is_ignored = row.id, ignored
    await card.session.commit()

    posted = {**_raw("posted", -10, 5, "ESTORNO"), "description": pending["description"]}
    await card.sync(*_purchases(), posted)

    credits = (await card.session.execute(
        select(Transaction.id, Transaction.card_credit_kind).where(
            Transaction.account_id == card.id,
            Transaction.type == "credit",
            Transaction.source == "sync",
        )
    )).all()
    assert [tuple(credit) for credit in credits] == [(row_id, "payment" if ignored else "refund")]
