"""Tests for Pluggy credit cards reporting unpublished ``balance: 0`` (issue #1254).

Santander Open Finance (and similar Pluggy connectors) send ``balance: 0`` with
null credit limit fields while still delivering closed bills (with
``billClosingDate``/``totalAmount``) and open-cycle debits. Without open-cycle
derivation, Securo shows R$ 0,00 owed and ``sync_opening_balance_for_connected_account``
plants a synthetic opening credit absorbing the real debt.

Covers:
- Santander Open Finance initial import and re-sync (including self-healing a
  previously inflated opening-balance credit).
- Window between closing date and due date (unpaid closed bill + open-cycle
  charges, unpaid closed bill with no new spend, partial/full payment of the
  closed bill before due date, self-healing a previously planted credit, and
  delayed post-due clearing vs. dormant lookback bills).
- Maintainer edge case 1: bill paid in full before the closing date (early
  payment via description, transfer category, paired checking transfer, or
  confirmed zero via ``availableCreditLimit >= creditLimit``).
- Maintainer edge case 2: full and partial refunds within the cycle (both
  before and after the previous bill is paid).
- Fallback when ``/bills`` is absent or lacks ``billClosingDate``.
- Exclusions (closed-bill charges, future installments, ignored rows,
  recurring placeholders, unconverted foreign currency).
- A bill in another currency beside the account-currency bill.
- Non-regression for normal Pluggy credit cards, checking accounts, and other
  providers.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import Transaction
from app.providers.base import (
    AccountData,
    BillData,
    ConnectionData,
    ProviderRateLimited,
    TransactionData,
)
from app.services.account_service import get_account_with_balances
from app.services.card_credits import bill_closing_date, is_card_payment_credit
from app.services.connection_service import (
    _derive_unpublished_credit_card_balance,
    handle_oauth_callback,
    sync_connection,
)


def _santander_card(
    external_id: str = "santander-cc-1",
    *,
    balance: Decimal = Decimal("0"),
    balance_published: bool | None = False,
    credit_limit: Decimal | None = None,
    statement_close_day: int | None = None,
    payment_due_day: int | None = 12,
    minimum_payment: Decimal | None = Decimal("160.00"),
) -> AccountData:
    return AccountData(
        external_id=external_id,
        name="Santander Visa Gold",
        type="credit_card",
        balance=balance,
        currency="BRL",
        credit_limit=credit_limit,
        statement_close_day=statement_close_day,
        payment_due_day=payment_due_day,
        minimum_payment=minimum_payment,
        card_brand="VISA",
        card_level="GOLD",
        balance_published=balance_published,
    )


def _closed_bill(
    *,
    external_id: str = "bill-oct",
    closing_date,
    due_date,
    total_amount: Decimal = Decimal("1600.00"),
    include_closing_date: bool = True,
    currency: str = "BRL",
) -> BillData:
    raw: dict = {
        "id": external_id,
        "dueDate": due_date.isoformat(),
        "totalAmount": float(total_amount),
    }
    if include_closing_date:
        raw["billClosingDate"] = f"{closing_date.isoformat()}T03:00:00.000Z"
    return BillData(
        external_id=external_id,
        due_date=due_date,
        total_amount=total_amount,
        currency=currency,
        minimum_payment=Decimal("160.00"),
        raw_data=raw,
    )


def _tx(
    external_id: str,
    amount: str,
    tx_date,
    *,
    tx_type: str = "debit",
    description: str = "COMPRA LOJA",
    status: str = "pending",
    currency: str = "BRL",
    amount_in_account_currency: Decimal | None = None,
    bill_external_id: str | None = None,
    raw_data: dict | None = None,
    card_credit_kind: str | None = None,
) -> TransactionData:
    return TransactionData(
        external_id=external_id,
        description=description,
        amount=Decimal(amount),
        date=tx_date,
        type=tx_type,
        currency=currency,
        amount_in_account_currency=amount_in_account_currency,
        status=status,
        bill_external_id=bill_external_id,
        raw_data=raw_data,
        card_credit_kind=card_credit_kind,
    )


async def _make_pluggy_connection(
    session: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    provider: str = "pluggy",
    institution_name: str = "Santander",
    last_sync_at: datetime | None = None,
) -> BankConnection:
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        provider=provider,
        external_id=f"item-{uuid.uuid4().hex[:8]}",
        institution_name=institution_name,
        credentials={"item_id": f"item-{uuid.uuid4().hex[:8]}"},
        status="active",
        last_sync_at=last_sync_at,
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    return conn


def _mock_provider(
    accounts: list[AccountData],
    *,
    bills_by_account: dict[str, list[BillData]] | None = None,
    txns_by_account: dict[str, list[TransactionData]] | None = None,
    txns_side_effect=None,
) -> AsyncMock:
    bills_map = bills_by_account or {}
    txns_map = txns_by_account or {}

    provider = AsyncMock()
    provider.name = "pluggy"
    provider.rereads_by_date = False
    provider.refresh_credentials = AsyncMock(return_value={"item_id": "item-1"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_accounts = AsyncMock(return_value=accounts)
    provider.get_bills = AsyncMock(
        side_effect=lambda _creds, acc_id: list(bills_map.get(acc_id, []))
    )
    if txns_side_effect is not None:
        provider.get_transactions = AsyncMock(side_effect=txns_side_effect)
    else:
        provider.get_transactions = AsyncMock(
            side_effect=lambda _creds, acc_id, _since=None, **_kw: list(
                txns_map.get(acc_id, [])
            )
        )
    provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="item-1",
            institution_name="Santander",
            credentials={"item_id": "item-1"},
            accounts=accounts,
        )
    )
    return provider


async def _opening_txs(session: AsyncSession, account_id: uuid.UUID) -> list[Transaction]:
    return list(
        (
            await session.execute(
                select(Transaction).where(
                    Transaction.account_id == account_id,
                    Transaction.source == "opening_balance",
                )
            )
        )
        .scalars()
        .all()
    )


async def _signed_ledger_sum(session: AsyncSession, account_id: uuid.UUID) -> Decimal:
    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.is_ignored.is_(False),
            )
        )
    ).scalars().all()
    total = Decimal("0")
    for row in rows:
        amt = Decimal(str(row.amount))
        total += amt if row.type == "credit" else -amt
    return total


# ---------------------------------------------------------------------------
# Santander Open Finance core reproduction (initial import + re-sync healing)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_santander_initial_import_derives_open_cycle_debt_and_reconciles_opening(
    session: AsyncSession, test_user, test_workspace
):
    """Reproduces issue #1254 on initial import: Pluggy reports balance=0 with
    null creditLimit/availableCreditLimit, closed bill of 1600 paid in the open
    window, 1200 in open-cycle pending debits, and a 250 lookback gap.

    The card must store balance=1200.00 (displayed as -1200.00 owed) and plant
    only the real 250.00 opening credit instead of a bogus 1450.00 credit.
    """
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1600.00"),
    )
    txns = [
        # Prior history totaling -1850 (-1600 Oct bill charges + -250 pre-lookback).
        _tx(
            "prev-bill-charges",
            "1600.00",
            close_date - timedelta(days=10),
            status="posted",
            bill_external_id="bill-oct",
            description="COMPRA ANTERIOR",
        ),
        _tx(
            "older-unpaired",
            "250.00",
            close_date - timedelta(days=40),
            status="posted",
            description="COMPRA ANTIGA",
        ),
        # Payment of the previous closed bill inside the open-cycle window.
        _tx(
            "prev-bill-payment",
            "1600.00",
            due_date,
            tx_type="credit",
            status="posted",
            description="PAGAMENTO DE FATURA",
        ),
        # Open-cycle pending debits totaling 1200.00.
        _tx("open-1", "500.00", close_date, status="pending", description="SUPERMERCADO"),
        _tx("open-2", "700.00", today - timedelta(days=3), status="pending", description="FARMACIA"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        conn = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "item-1", provider_name="pluggy"
        )

    account = (
        await session.execute(
            select(Account).where(Account.connection_id == conn.id)
        )
    ).scalar_one()

    assert account.balance == Decimal("1200.00")

    payload = await get_account_with_balances(session, account.id, test_workspace.id)
    assert payload is not None
    assert payload["current_balance"] == pytest.approx(-1200.0)

    openings = await _opening_txs(session, account.id)
    assert len(openings) == 1
    assert openings[0].type == "credit"
    assert openings[0].amount == Decimal("250.00")
    assert await _signed_ledger_sum(session, account.id) == Decimal("-1200.00")


@pytest.mark.asyncio
async def test_santander_resync_heals_previously_inflated_opening_balance(
    session: AsyncSession, test_user, test_workspace
):
    """An account already synced before this fix carries balance=0 and a bogus
    opening_balance credit of 1450. The next sync derives 1200.00 and shrinks
    the opening credit back to the true 250.00."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(
        session, test_user.id, test_workspace.id, last_sync_at=datetime.now(timezone.utc)
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="santander-cc-1",
        name="Santander Visa Gold",
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()

    bill_row = CreditCardBill(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="bill-oct",
        due_date=due_date,
        total_amount=Decimal("1600.00"),
        currency="BRL",
        raw_data={"id": "bill-oct", "billClosingDate": close_date.isoformat()},
    )
    session.add(bill_row)
    await session.flush()

    session.add_all([
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            description="Saldo inicial",
            amount=Decimal("1450.00"),
            currency="BRL",
            date=close_date - timedelta(days=41),
            type="credit",
            source="opening_balance",
            status="posted",
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="old-1",
            description="COMPRA ANTIGA",
            amount=Decimal("1850.00"),
            currency="BRL",
            date=close_date - timedelta(days=10),
            type="debit",
            source="sync",
            status="posted",
            bill_id=bill_row.id,
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="pay-oct",
            description="PAGAMENTO DE FATURA",
            amount=Decimal("1600.00"),
            currency="BRL",
            date=due_date,
            type="credit",
            source="sync",
            status="posted",
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="open-1",
            description="MERCADO",
            amount=Decimal("1200.00"),
            currency="BRL",
            date=today - timedelta(days=4),
            type="debit",
            source="sync",
            status="pending",
        ),
    ])
    await session.commit()

    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    provider = _mock_provider([card], bills_by_account={card.external_id: [bill]})

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("1200.00")

    openings = await _opening_txs(session, account.id)
    assert len(openings) == 1
    assert openings[0].type == "credit"
    assert openings[0].amount == Decimal("250.00")


# ---------------------------------------------------------------------------
# Window between closing date and due date (unpaid / partially paid closed bill)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closing_to_due_window_includes_unpaid_closed_bill_and_open_cycle_without_opening_credit(
    session: AsyncSession, test_user, test_workspace
):
    """Between closing date and due date, a closed bill of 1000 (charges linked
    to the bill, unpaid) plus 300 of open-cycle charges must derive 1300 owed
    with NO synthetic opening credit; once the 1000 payment lands on a later
    sync, the derived balance drops to 300 with still no opening row."""
    today = app_today()
    close_date = today - timedelta(days=3)
    due_date = today + timedelta(days=4)

    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    initial_txns = [
        _tx(
            "bill-charge-1",
            "600.00",
            close_date - timedelta(days=12),
            status="posted",
            bill_external_id="bill-oct",
            description="COMPRA 1",
        ),
        _tx(
            "bill-charge-2",
            "400.00",
            close_date - timedelta(days=4),
            status="posted",
            bill_external_id="bill-oct",
            description="COMPRA 2",
        ),
        _tx(
            "open-1",
            "300.00",
            today - timedelta(days=1),
            status="pending",
            description="SUPERMERCADO",
        ),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: initial_txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        conn = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "item-1", provider_name="pluggy"
        )

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()

    assert account.balance == Decimal("1300.00")
    payload = await get_account_with_balances(session, account.id, test_workspace.id)
    assert payload is not None
    assert payload["current_balance"] == pytest.approx(-1300.0)
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-1300.00")

    # Once the closed bill is paid, a subsequent sync drops the balance cleanly
    # to the 300 open-cycle debt without introducing an opening-balance row.
    paid_provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={
            card.external_id: [
                *initial_txns,
                _tx(
                    "bill-payment",
                    "1000.00",
                    today,
                    tx_type="credit",
                    status="posted",
                    description="PAGAMENTO DE FATURA",
                ),
            ]
        },
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=paid_provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("300.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-300.00")


@pytest.mark.asyncio
async def test_closing_to_due_window_unpaid_bill_with_no_open_spend_keeps_bill_owed(
    session: AsyncSession, test_user, test_workspace
):
    """Right after closing, with 0 new open-cycle purchases, the unpaid closed
    bill (1000) is still owed and must not collapse to 0 or plant a credit."""
    today = app_today()
    close_date = today - timedelta(days=2)
    due_date = today + timedelta(days=5)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    txns = [
        _tx(
            "bill-charge",
            "1000.00",
            close_date - timedelta(days=8),
            status="posted",
            bill_external_id="bill-oct",
        ),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("1000.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-1000.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("link_payment_to_bill", [False, True], ids=["unlinked", "linked"])
async def test_closing_to_due_window_partially_paid_closed_bill_plus_open_cycle(
    session: AsyncSession, test_user, test_workspace, link_payment_to_bill
):
    """A partial payment (400 of 1000) before the due date leaves 600 unpaid on
    the closed bill plus 300 in the open cycle = 900 owed, with no opening row."""
    today = app_today()
    close_date = today - timedelta(days=3)
    due_date = today + timedelta(days=4)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    txns = [
        _tx(
            "bill-charge",
            "1000.00",
            close_date - timedelta(days=7),
            status="posted",
            bill_external_id="bill-oct",
        ),
        _tx(
            "partial-pay",
            "400.00",
            today - timedelta(days=1),
            tx_type="credit",
            status="posted",
            bill_external_id="bill-oct" if link_payment_to_bill else None,
            description="PAGAMENTO DE FATURA",
        ),
        _tx("open-1", "300.00", today - timedelta(days=1), status="pending"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("900.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-900.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("link_payment_to_bill", [False, True], ids=["unlinked", "linked"])
async def test_closing_to_due_window_fully_paid_early_plus_open_cycle(
    session: AsyncSession, test_user, test_workspace, link_payment_to_bill
):
    """Paying the 1000 closed bill in full before the due date leaves only the
    300 open-cycle charges owed, with no synthetic opening credit."""
    today = app_today()
    close_date = today - timedelta(days=3)
    due_date = today + timedelta(days=4)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    txns = [
        _tx(
            "bill-charge",
            "1000.00",
            close_date - timedelta(days=7),
            status="posted",
            bill_external_id="bill-oct",
        ),
        _tx(
            "early-bill-pay",
            "1000.00",
            today - timedelta(days=1),
            tx_type="credit",
            status="posted",
            bill_external_id="bill-oct" if link_payment_to_bill else None,
            description="PAGAMENTO DE FATURA",
        ),
        _tx("open-1", "300.00", today - timedelta(days=1), status="pending"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("300.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-300.00")


@pytest.mark.asyncio
async def test_closing_to_due_window_closed_bill_and_open_cycle_both_paid_early_stays_zero(
    session: AsyncSession, test_user, test_workspace
):
    """Paying both the 1000 closed bill and the 300 open-cycle charges before
    the due date brings the derived balance cleanly to 0.00 with no opening row."""
    today = app_today()
    close_date = today - timedelta(days=3)
    due_date = today + timedelta(days=4)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    txns = [
        _tx(
            "bill-charge",
            "1000.00",
            close_date - timedelta(days=7),
            status="posted",
            bill_external_id="bill-oct",
        ),
        _tx("open-1", "300.00", today - timedelta(days=2), status="pending"),
        _tx(
            "pay-bill",
            "1000.00",
            today - timedelta(days=1),
            tx_type="credit",
            status="posted",
            description="PAGAMENTO DE FATURA",
        ),
        _tx(
            "pay-open",
            "300.00",
            today,
            tx_type="credit",
            status="posted",
            description="PAGAMENTO ANTECIPADO",
        ),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("0.00")


@pytest.mark.asyncio
async def test_closing_to_due_window_refund_exceeding_open_cycle_reduces_unpaid_bill(
    session: AsyncSession, test_user, test_workspace
):
    """A 500 merchant refund arriving while the 1000 closed bill is still unpaid
    and open-cycle purchases total 200 leaves 700 owed with no synthetic debit."""
    today = app_today()
    close_date = today - timedelta(days=3)
    due_date = today + timedelta(days=4)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    txns = [
        _tx(
            "bill-charge",
            "1000.00",
            close_date - timedelta(days=7),
            status="posted",
            bill_external_id="bill-oct",
        ),
        _tx("open-1", "200.00", today - timedelta(days=2), status="pending"),
        _tx(
            "ref-1",
            "500.00",
            today - timedelta(days=1),
            tx_type="credit",
            status="posted",
            description="ESTORNO COMPRA ANTERIOR",
        ),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("700.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-700.00")


@pytest.mark.asyncio
async def test_closing_to_due_window_resync_heals_previously_planted_opening_credit(
    session: AsyncSession, test_user, test_workspace
):
    """A card previously synced with balance=300 and a bogus 1000 opening credit
    while its 1000 closed bill was unpaid heals to 1300 owed and deletes the
    synthetic opening row on the next sync."""
    today = app_today()
    close_date = today - timedelta(days=3)
    due_date = today + timedelta(days=4)

    conn = await _make_pluggy_connection(
        session, test_user.id, test_workspace.id, last_sync_at=datetime.now(timezone.utc)
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="santander-cc-1",
        name="Santander Visa Gold",
        type="credit_card",
        balance=Decimal("300.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()

    bill_row = CreditCardBill(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="bill-oct",
        due_date=due_date,
        total_amount=Decimal("1000.00"),
        currency="BRL",
        raw_data={"id": "bill-oct", "billClosingDate": close_date.isoformat()},
    )
    session.add(bill_row)
    await session.flush()

    session.add_all([
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            description="Saldo inicial",
            amount=Decimal("1000.00"),
            currency="BRL",
            date=close_date - timedelta(days=11),
            type="credit",
            source="opening_balance",
            status="posted",
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="bill-charge",
            description="COMPRA ANTERIOR",
            amount=Decimal("1000.00"),
            currency="BRL",
            date=close_date - timedelta(days=10),
            type="debit",
            source="sync",
            status="posted",
            bill_id=bill_row.id,
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="open-1",
            description="MERCADO",
            amount=Decimal("300.00"),
            currency="BRL",
            date=today - timedelta(days=1),
            type="debit",
            source="sync",
            status="pending",
        ),
    ])
    await session.commit()

    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1000.00"))
    provider = _mock_provider([card], bills_by_account={card.external_id: [bill]})

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("1300.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-1300.00")


@pytest.mark.asyncio
async def test_past_due_unpaid_bill_with_charges_in_history_keeps_unpaid_debt_until_paid(
    session: AsyncSession, test_user, test_workspace
):
    """When the due date passes while a boleto/payment is still clearing, the
    unpaid closed bill (whose charges are in synced history) remains counted so
    balance and opening rows do not flicker until the payment lands."""
    today = app_today()
    close_date = today - timedelta(days=10)
    due_date = today - timedelta(days=2)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(
        external_id="bill-oct",
        closing_date=close_date,
        due_date=due_date,
        total_amount=Decimal("1000.00"),
    )
    txns = [
        _tx(
            "bill-charge",
            "1000.00",
            close_date - timedelta(days=5),
            status="posted",
            bill_external_id="bill-oct",
        ),
        _tx("open-1", "300.00", today - timedelta(days=1), status="pending"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("1300.00")
    assert await _opening_txs(session, account.id) == []


@pytest.mark.asyncio
async def test_dormant_card_with_old_bill_outside_transaction_history_stays_zero(
    session: AsyncSession, test_user, test_workspace
):
    """If the latest closed bill predates the synced transaction lookback window
    (no transactions on or before its due date), its old balance is not
    resurrected on a dormant card or added onto a fresh purchase."""
    today = app_today()
    old_close = today - timedelta(days=450)
    old_due = today - timedelta(days=443)

    # 1. Dormant card with no transactions -> stays 0.00 (no synthetic opening debit).
    conn1 = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card1 = _santander_card(external_id="dormant-cc-1")
    bill1 = _closed_bill(
        external_id="bill-old-1",
        closing_date=old_close,
        due_date=old_due,
        total_amount=Decimal("1600.00"),
    )
    provider1 = _mock_provider(
        [card1],
        bills_by_account={card1.external_id: [bill1]},
        txns_by_account={card1.external_id: []},
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider1),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn1.id, test_workspace.id, test_user.id)
    acc1 = (await session.execute(select(Account).where(Account.connection_id == conn1.id))).scalar_one()
    assert acc1.balance == Decimal("0.00")
    assert await _opening_txs(session, acc1.id) == []

    # 2. Same old bill + a brand-new 100 purchase today -> derives 100.00, not 1700.00.
    conn2 = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card2 = _santander_card(external_id="dormant-cc-2")
    bill2 = _closed_bill(
        external_id="bill-old-2",
        closing_date=old_close,
        due_date=old_due,
        total_amount=Decimal("1600.00"),
    )
    provider2 = _mock_provider(
        [card2],
        bills_by_account={card2.external_id: [bill2]},
        txns_by_account={
            card2.external_id: [
                _tx("fresh-buy", "100.00", today, status="pending", description="CAFE"),
            ]
        },
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider2),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn2.id, test_workspace.id, test_user.id)
    acc2 = (await session.execute(select(Account).where(Account.connection_id == conn2.id))).scalar_one()
    assert acc2.balance == Decimal("100.00")
    assert await _opening_txs(session, acc2.id) == []


# ---------------------------------------------------------------------------
# Maintainer Edge Case 1: Bill paid in full before the closing date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bill_paid_in_full_before_closing_date_stays_zero(
    session: AsyncSession, test_user, test_workspace
):
    """When the user pays both the previous closed bill AND the current open
    cycle in full before the closing date, balance=0 is genuine and debt must
    NOT be brought back."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx("prev-pay", "1600.00", due_date, tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
        _tx("open-1", "500.00", today - timedelta(days=10), description="MERCADO"),
        _tx("open-2", "700.00", today - timedelta(days=6), description="RESTAURANTE"),
        _tx("early-pay", "1200.00", today - timedelta(days=2), tx_type="credit", status="posted", description="PAGAMENTO ANTECIPADO"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_bill_paid_in_full_before_closing_date_when_prior_bill_was_zero(
    session: AsyncSession, test_user, test_workspace
):
    """Previous cycle closed at 0 (already prepaid before its closing date);
    current cycle has 1200 debits and a 1200 early payment -> stays 0."""
    today = app_today()
    close_date = today - timedelta(days=18)
    due_date = today - timedelta(days=11)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("0.00"))
    txns = [
        _tx("open-1", "1200.00", today - timedelta(days=8), description="LOJA"),
        _tx("early-pay", "1200.00", today - timedelta(days=2), tx_type="credit", status="posted", description="PAGAMENTO RECEBIDO"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_bill_paid_in_full_when_prior_payment_is_linked_to_closed_bill(
    session: AsyncSession, test_user, test_workspace
):
    """When the previous bill's 1600 payment carries billId=bill-oct, it settles
    prior_bill_owed down to 0 so an early payment of 1200 in the open cycle
    cancels the 1200 open-cycle debits cleanly."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx(
            "prev-pay",
            "1600.00",
            due_date,
            tx_type="credit",
            status="posted",
            bill_external_id="bill-oct",
            description="PAGAMENTO DE FATURA",
        ),
        _tx("open-1", "1200.00", today - timedelta(days=8), description="MERCADO"),
        _tx("early-pay", "1200.00", today - timedelta(days=2), tx_type="credit", status="posted", description="PAGAMENTO ANTECIPADO"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_partial_early_payment_reduces_derived_open_cycle_debt(
    session: AsyncSession, test_user, test_workspace
):
    """An intermediate early payment of 400 after settling the prior 1600 bill
    leaves only the remaining 800 owed on 1200 of open-cycle charges."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx("prev-pay", "1600.00", due_date, tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
        _tx("open-1", "1200.00", today - timedelta(days=8), description="MERCADO"),
        _tx("early-partial", "400.00", today - timedelta(days=2), tx_type="credit", status="posted", description="PAGAMENTO ANTECIPADO"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("800.00")


@pytest.mark.asyncio
async def test_confirmed_zero_card_with_full_available_limit_never_overrides_zero(
    session: AsyncSession, test_user, test_workspace
):
    """When Pluggy confirms availableCreditLimit >= creditLimit (balance_published=True),
    balance=0 is trusted even if an early payment row has not appeared in
    /transactions yet."""
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card(
        balance=Decimal("0"),
        balance_published=True,
        credit_limit=Decimal("5000.00"),
    )
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("0.00"))
    txns = [
        _tx("open-1", "500.00", today - timedelta(days=2), description="MERCADO"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_paired_transfer_for_opaque_partial_prior_bill_payment_reconciles_after_pairing(
    session: AsyncSession, test_user, test_workspace
):
    """A partial payment (1000 of 1600) linked to the closed bill with an opaque
    bank description ('TED RECEBIDA') is paired with the checking account by
    detect_transfer_pairs; the post-transfer pass sees transfer_pair_id, deducts
    the 1000 from the closed bill, and derives 600 remaining + 1200 open = 1800
    owed with no synthetic opening-balance row."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    checking = AccountData(
        external_id="santander-chk-1",
        name="Santander Conta",
        type="checking",
        balance=Decimal("3000.00"),
        currency="BRL",
        balance_published=True,
    )
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))

    provider = _mock_provider(
        [checking, card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={
            checking.external_id: [
                _tx(
                    "chk-pay",
                    "1000.00",
                    due_date,
                    tx_type="debit",
                    status="posted",
                    description="TED SANTANDER",
                ),
            ],
            card.external_id: [
                _tx(
                    "bill-charges",
                    "1600.00",
                    close_date - timedelta(days=10),
                    status="posted",
                    bill_external_id="bill-oct",
                    description="COMPRA ANTERIOR",
                ),
                _tx(
                    "cc-pay",
                    "1000.00",
                    due_date,
                    tx_type="credit",
                    status="posted",
                    bill_external_id="bill-oct",
                    description="TED RECEBIDA",
                ),
                _tx("open-1", "1200.00", today - timedelta(days=5), description="MERCADO"),
            ],
        },
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        conn = await handle_oauth_callback(
            session, test_workspace.id, test_user.id, "item-1", provider_name="pluggy"
        )

    cc_account = (
        await session.execute(
            select(Account).where(
                Account.connection_id == conn.id,
                Account.type == "credit_card",
            )
        )
    ).scalar_one()
    cc_pay = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "cc-pay")
        )
    ).scalar_one()

    assert cc_pay.transfer_pair_id is not None
    assert cc_account.balance == Decimal("1800.00")
    assert await _opening_txs(session, cc_account.id) == []
    assert await _signed_ledger_sum(session, cc_account.id) == Decimal("-1800.00")


# ---------------------------------------------------------------------------
# Maintainer Edge Case 2: Refunds / credits within the cycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_in_cycle_refund_after_prior_bill_payment_stays_zero(
    session: AsyncSession, test_user, test_workspace
):
    """Purchase of 500 followed by a 500 refund within the cycle leaves 0 owed
    even while the prior closed bill's 1600 payment sits in the same window."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx("prev-pay", "1600.00", due_date, tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
        _tx("buy-1", "500.00", today - timedelta(days=8), description="LOJA ONLINE"),
        _tx("ref-1", "500.00", today - timedelta(days=5), tx_type="credit", status="pending", description="ESTORNO LOJA ONLINE"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_full_in_cycle_refund_before_prior_bill_paid_leaves_only_unpaid_bill(
    session: AsyncSession, test_user, test_workspace
):
    """Before the previous closed bill (1600, between closing and due date) is
    paid, a merchant refund (500, no special keywords) offsets its open-cycle
    purchase (500), leaving only the 1600 unpaid closed bill owed and no
    synthetic opening-balance row."""
    today = app_today()
    close_date = today - timedelta(days=5)
    due_date = today + timedelta(days=2)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx(
            "bill-charges",
            "1600.00",
            close_date - timedelta(days=7),
            status="posted",
            bill_external_id="bill-oct",
            description="COMPRA ANTERIOR",
        ),
        _tx("buy-1", "500.00", today - timedelta(days=3), description="AMAZON.COM.BR"),
        _tx("ref-1", "500.00", today - timedelta(days=1), tx_type="credit", status="posted", description="AMAZON.COM.BR"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("1600.00")
    assert await _opening_txs(session, account.id) == []
    assert await _signed_ledger_sum(session, account.id) == Decimal("-1600.00")


@pytest.mark.asyncio
async def test_partial_in_cycle_refund_nets_against_open_cycle_debits(
    session: AsyncSession, test_user, test_workspace
):
    """Open-cycle purchases of 800 + 400 with a 400 refund derive 800.00."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx("prev-pay", "1600.00", due_date, tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
        _tx("buy-1", "800.00", today - timedelta(days=10), description="LOJA A"),
        _tx("buy-2", "400.00", today - timedelta(days=8), description="LOJA B"),
        _tx("ref-2", "400.00", today - timedelta(days=4), tx_type="credit", status="posted", description="ESTORNO PAGAMENTO LOJA B"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("800.00")


@pytest.mark.asyncio
async def test_refund_exceeding_open_cycle_debits_clamps_to_zero(
    session: AsyncSession, test_user, test_workspace
):
    """After the previous closed bill is paid, a refund larger than open-cycle
    purchases leaves balance at 0.00 (never negative)."""
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx("prev-charges", "1600.00", close_date - timedelta(days=10), status="posted", bill_external_id="bill-oct"),
        _tx("prev-pay", "1600.00", due_date, tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
        _tx("buy-1", "200.00", today - timedelta(days=5), description="LOJA A"),
        _tx("ref-1", "500.00", today - timedelta(days=2), tx_type="credit", status="posted", description="ESTORNO COMPRA ANTERIOR"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_opaque_exact_prior_bill_payment_does_not_cancel_open_cycle(
    session: AsyncSession, test_user, test_workspace
):
    """Even when the previous bill's payment carries an opaque description
    without payment keywords, transfer category, or connected checking account,
    an exact posted match to the unpaid prior bill still avoids cancelling the
    open cycle."""
    today = app_today()
    close_date = today - timedelta(days=20)
    due_date = today - timedelta(days=13)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1600.00"))
    txns = [
        _tx("prev-pay", "1600.00", due_date, tx_type="credit", status="posted", description="LIQUIDACAO"),
        _tx("open-1", "500.00", today - timedelta(days=10), description="MERCADO"),
        _tx("open-2", "700.00", today - timedelta(days=4), description="POSTO"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("1200.00")


# ---------------------------------------------------------------------------
# Fallback without closed bills / billClosingDate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_without_bills_uses_pending_debits_and_respects_refund_and_early_pay(
    session: AsyncSession, test_user, test_workspace
):
    """When /bills returns empty, fall back to pending debits (never historical
    posted debits) while still honoring in-cycle refunds and early payments."""
    today = app_today()

    # 1. Pending debits without credits -> sum of pending debits.
    conn1 = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card1 = _santander_card(external_id="cc-no-bills-1")
    provider1 = _mock_provider(
        [card1],
        txns_by_account={
            card1.external_id: [
                _tx("old-posted", "900.00", today - timedelta(days=45), status="posted"),
                _tx("pend-1", "350.00", today - timedelta(days=4), status="pending"),
                _tx("pend-2", "250.00", today - timedelta(days=1), status="pending"),
            ]
        },
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider1),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn1.id, test_workspace.id, test_user.id)
    acc1 = (await session.execute(select(Account).where(Account.connection_id == conn1.id))).scalar_one()
    assert acc1.balance == Decimal("600.00")

    # 2. Only historical posted debits and no pending debits -> stays 0.
    conn2 = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card2 = _santander_card(external_id="cc-no-bills-2")
    provider2 = _mock_provider(
        [card2],
        txns_by_account={
            card2.external_id: [
                _tx("old-posted-2", "900.00", today - timedelta(days=20), status="posted"),
            ]
        },
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider2),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn2.id, test_workspace.id, test_user.id)
    acc2 = (await session.execute(select(Account).where(Account.connection_id == conn2.id))).scalar_one()
    assert acc2.balance == Decimal("0.00")

    # 3. New card with pending debit + full early payment -> stays 0.
    conn3 = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card3 = _santander_card(external_id="cc-no-bills-3")
    provider3 = _mock_provider(
        [card3],
        txns_by_account={
            card3.external_id: [
                _tx("pend-3", "500.00", today - timedelta(days=4), status="pending"),
                _tx("pay-3", "500.00", today - timedelta(days=1), tx_type="credit", status="posted", description="PAGAMENTO ANTECIPADO"),
            ]
        },
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider3),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn3.id, test_workspace.id, test_user.id)
    acc3 = (await session.execute(select(Account).where(Account.connection_id == conn3.id))).scalar_one()
    assert acc3.balance == Decimal("0.00")

    # 4. Pending debit + full refund -> stays 0.
    conn4 = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card4 = _santander_card(external_id="cc-no-bills-4")
    provider4 = _mock_provider(
        [card4],
        txns_by_account={
            card4.external_id: [
                _tx("pend-4", "500.00", today - timedelta(days=4), status="pending"),
                _tx("ref-4", "500.00", today - timedelta(days=1), tx_type="credit", status="posted", description="ESTORNO LOJA"),
            ]
        },
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider4),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn4.id, test_workspace.id, test_user.id)
    acc4 = (await session.execute(select(Account).where(Account.connection_id == conn4.id))).scalar_one()
    assert acc4.balance == Decimal("0.00")


# ---------------------------------------------------------------------------
# Boundaries, exclusions, currencies, rate limit, and cycle rollover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_open_cycle_excludes_closed_bill_rows_future_installments_ignored_recurring_and_unconverted_fx(
    session: AsyncSession, test_user, test_workspace
):
    """Verifies every boundary exclusion:
    - Charge on billClosingDate already linked to the closed bill is excluded.
    - Future-dated installment (> app_today) is excluded.
    - Ignored transaction and ignored-category transaction are excluded.
    - Recurring placeholder is excluded.
    - Converted foreign charge uses amount_account; unconverted foreign charge
      contributes 0 (ADR 0027).
    """
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    ignored_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ignored",
        icon="eye-off",
        color="#999999",
        is_ignored=True,
    )
    session.add(ignored_cat)
    await session.flush()

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="santander-cc-1",
        name="Santander Visa Gold",
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()

    # Pre-existing ignored row, ignored-category row, and recurring placeholder.
    session.add_all([
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="ignored-row",
            description="IGNORED",
            amount=Decimal("111.00"),
            currency="BRL",
            date=today - timedelta(days=3),
            type="debit",
            source="sync",
            status="pending",
            is_ignored=True,
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="ignored-cat-row",
            description="IGNORED CAT",
            amount=Decimal("222.00"),
            currency="BRL",
            date=today - timedelta(days=3),
            type="debit",
            source="sync",
            status="pending",
            category_id=ignored_cat.id,
        ),
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            description="NETFLIX PLACEHOLDER",
            amount=Decimal("55.00"),
            currency="BRL",
            date=today,
            type="debit",
            source="recurring",
            status="pending",
        ),
    ])
    await session.commit()

    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("100.00"))
    txns = [
        # Linked to closed bill on closing date -> excluded from open-cycle debits.
        _tx("billed-on-close", "100.00", close_date, status="posted", bill_external_id="bill-oct"),
        # Closed bill paid on due date -> no unpaid carryover from bill-oct.
        _tx("prev-pay", "100.00", due_date, tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
        # Real open-cycle BRL debit -> counted (300.00).
        _tx("open-brl", "300.00", today - timedelta(days=5), status="pending"),
        # Converted foreign charge -> counted via amount_account (250.00, not 50).
        _tx(
            "open-usd-converted",
            "50.00",
            today - timedelta(days=4),
            status="pending",
            currency="USD",
            amount_in_account_currency=Decimal("250.00"),
        ),
        # Unconverted foreign charge -> contributes 0 (never read 1:1).
        _tx(
            "open-clp-unconverted",
            "700000.00",
            today - timedelta(days=4),
            status="pending",
            currency="CLP",
        ),
        # Future-dated installment -> excluded.
        _tx("future-inst", "400.00", today + timedelta(days=20), status="pending"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("550.00")


@pytest.mark.asyncio
async def test_negative_closed_bill_credit_carryover_reduces_open_cycle_debt(
    session: AsyncSession, test_user, test_workspace
):
    """A closed bill with negative totalAmount (-200 credit carryover) reduces
    the new open cycle's debt from 500 to 300."""
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("-200.00"))
    txns = [_tx("open-1", "500.00", today - timedelta(days=4), description="LOJA")]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("300.00")


@pytest.mark.asyncio
async def test_rate_limited_sync_keeps_derived_balance_instead_of_resetting_to_zero(
    session: AsyncSession, test_user, test_workspace
):
    """If Pluggy rate-limits get_transactions on a Santander card, sync keeps
    the open-cycle balance derived from stored rows instead of overwriting it
    back to 0 and planting a bogus opening credit."""
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    conn = await _make_pluggy_connection(
        session, test_user.id, test_workspace.id, last_sync_at=datetime.now(timezone.utc)
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="santander-cc-1",
        name="Santander Visa Gold",
        type="credit_card",
        balance=Decimal("900.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    session.add(
        CreditCardBill(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="bill-oct",
            due_date=due_date,
            total_amount=Decimal("1600.00"),
            currency="BRL",
            raw_data={"id": "bill-oct", "billClosingDate": close_date.isoformat()},
        )
    )
    session.add(
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            external_id="open-1",
            description="MERCADO",
            amount=Decimal("900.00"),
            currency="BRL",
            date=today - timedelta(days=3),
            type="debit",
            source="sync",
            status="pending",
        )
    )
    await session.commit()

    card = _santander_card()
    provider = _mock_provider(
        [card],
        txns_side_effect=ProviderRateLimited("throttled"),
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("900.00")
    assert await _opening_txs(session, account.id) == []


@pytest.mark.asyncio
async def test_cycle_rollover_returns_balance_to_zero_when_new_cycle_has_no_spend(
    session: AsyncSession, test_user, test_workspace
):
    """After the open cycle closes into a new bill and no purchases occur in
    the new cycle, derived balance returns cleanly to 0.00."""
    today = app_today()
    old_close = today - timedelta(days=35)
    old_due = today - timedelta(days=28)
    new_close = today - timedelta(days=5)
    new_due = today + timedelta(days=2)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    bills = [
        _closed_bill(external_id="bill-sep", closing_date=old_close, due_date=old_due, total_amount=Decimal("1600.00")),
        _closed_bill(external_id="bill-oct", closing_date=new_close, due_date=new_due, total_amount=Decimal("1200.00")),
    ]
    txns = [
        _tx("oct-charge", "1200.00", today - timedelta(days=15), status="posted", bill_external_id="bill-oct"),
        _tx("oct-pay", "1200.00", today - timedelta(days=2), tx_type="credit", status="posted", description="PAGAMENTO DE FATURA"),
    ]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: bills},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


# ---------------------------------------------------------------------------
# Bills in another currency than the account
# ---------------------------------------------------------------------------


_LOW_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
_HIGH_ID = uuid.UUID("ffffffff-ffff-4fff-bfff-ffffffffffff")


async def _synced_balance_with_bills(
    session: AsyncSession,
    test_user,
    test_workspace,
    bills: list[tuple[uuid.UUID, BillData]],
    txns: list[TransactionData],
) -> Decimal:
    """Sync a BRL card twice over bills stored under the given ids."""
    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card()
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id=card.external_id,
        name=card.name,
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    for bill_id, bill in bills:
        session.add(
            CreditCardBill(
                id=bill_id,
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=account.id,
                external_id=bill.external_id,
                due_date=bill.due_date,
                total_amount=bill.total_amount,
                currency=bill.currency,
                raw_data=bill.raw_data,
            )
        )
    await session.commit()

    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill for _id, bill in bills]},
        txns_by_account={card.external_id: txns},
    )
    balances = []
    for _ in range(2):
        with (
            patch("app.services.connection_service.get_provider", return_value=provider),
            patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
            patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
        ):
            await sync_connection(session, conn.id, test_workspace.id, test_user.id)
        await session.refresh(account)
        balances.append(account.balance)

    stored_ids = set(
        (
            await session.execute(
                select(CreditCardBill.id).where(CreditCardBill.account_id == account.id)
            )
        ).scalars()
    )
    assert stored_ids == {bill_id for bill_id, _bill in bills}
    assert balances[0] == balances[1]
    payload = await get_account_with_balances(session, account.id, test_workspace.id)
    assert payload is not None
    assert payload["current_balance"] == pytest.approx(-float(balances[0]))
    return balances[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_usd_bill", [False, True], ids=["brl-only", "brl-and-usd"])
@pytest.mark.parametrize("brl_id, usd_id", [(_LOW_ID, _HIGH_ID), (_HIGH_ID, _LOW_ID)])
@pytest.mark.parametrize(
    "usd_close_shift, usd_due_shift",
    [(0, 0), (0, 2), (2, 0), (2, 2)],
    ids=["same-dates", "usd-due-later", "usd-closes-later", "usd-both-later"],
)
@pytest.mark.parametrize("paid, owed", [(False, "1300.00"), (True, "300.00")])
async def test_bill_in_another_currency_never_hides_the_account_currency_bill(
    session: AsyncSession,
    test_user,
    test_workspace,
    with_usd_bill,
    brl_id,
    usd_id,
    usd_close_shift,
    usd_due_shift,
    paid,
    owed,
):
    """A BRL card with a 1000 BRL bill and 300 of new spend owes the same with
    or without a USD bill beside it, whichever bill has the higher id."""
    today = app_today()
    close_date = today - timedelta(days=7)
    due_date = today + timedelta(days=2)
    bills = [
        (
            brl_id,
            _closed_bill(
                external_id="bill-brl",
                closing_date=close_date,
                due_date=due_date,
                total_amount=Decimal("1000.00"),
            ),
        )
    ]
    if with_usd_bill:
        bills.append(
            (
                usd_id,
                _closed_bill(
                    external_id="bill-usd",
                    closing_date=close_date + timedelta(days=usd_close_shift),
                    due_date=due_date + timedelta(days=usd_due_shift),
                    total_amount=Decimal("80.00"),
                    currency="USD",
                ),
            )
        )
    txns = [
        _tx(
            "brl-charge",
            "1000.00",
            close_date - timedelta(days=10),
            status="posted",
            bill_external_id="bill-brl",
        ),
        # Between the BRL close and the later USD close: already the open cycle.
        _tx("open-1", "300.00", close_date + timedelta(days=1), status="posted"),
    ]
    if paid:
        txns.append(
            _tx(
                "brl-payment",
                "1000.00",
                close_date + timedelta(days=1),
                tx_type="credit",
                status="posted",
                description="PAGAMENTO DE FATURA",
            )
        )

    balance = await _synced_balance_with_bills(
        session, test_user, test_workspace, bills, txns
    )
    assert balance == Decimal(owed)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_usd_bill", [False, True], ids=["brl-only", "brl-and-usd"])
@pytest.mark.parametrize("brl_id, usd_id", [(_LOW_ID, _HIGH_ID), (_HIGH_ID, _LOW_ID)])
@pytest.mark.parametrize("usd_has_close", [False, True])
async def test_bill_in_another_currency_changes_nothing_when_the_closing_day_is_unknown(
    session: AsyncSession,
    test_user,
    test_workspace,
    with_usd_bill,
    brl_id,
    usd_id,
    usd_has_close,
):
    """Without a closing day the balance is the pending spend, net of what a
    payment leaves after settling the BRL bill: 300 - (1100 - 1000) = 200."""
    today = app_today()
    due_date = today - timedelta(days=5)
    bills = [
        (
            brl_id,
            _closed_bill(
                external_id="bill-brl",
                closing_date=None,
                due_date=due_date,
                total_amount=Decimal("1000.00"),
                include_closing_date=False,
            ),
        )
    ]
    if with_usd_bill:
        bills.append(
            (
                usd_id,
                _closed_bill(
                    external_id="bill-usd",
                    closing_date=due_date - timedelta(days=7),
                    due_date=due_date,
                    total_amount=Decimal("80.00"),
                    include_closing_date=usd_has_close,
                    currency="USD",
                ),
            )
        )
    txns = [
        # Only part of the bill's charges is in the synced history.
        _tx(
            "brl-charge",
            "600.00",
            due_date - timedelta(days=20),
            status="posted",
            bill_external_id="bill-brl",
        ),
        _tx("open-1", "300.00", today - timedelta(days=4), status="pending"),
        _tx(
            "payment",
            "1100.00",
            today - timedelta(days=3),
            tx_type="credit",
            status="posted",
            description="PAGAMENTO DE FATURA",
        ),
    ]

    balance = await _synced_balance_with_bills(
        session, test_user, test_workspace, bills, txns
    )
    assert balance == Decimal("200.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credit, owed",
    [
        ({"description": "PAGAMENTO DE FATURA"}, "50.00"),
        ({"description": "CREDITO 0001"}, "50.00"),
        # A refund on the USD bill is part of that bill, not a payment.
        ({"description": "ESTORNO COMPRA"}, "1050.00"),
        # The bank's word comes before the description.
        ({"description": "CREDITO 0001", "card_credit_kind": "refund"}, "1050.00"),
        ({"description": "ESTORNO COMPRA", "card_credit_kind": "payment"}, "50.00"),
        # A payment in USD settles the USD bill.
        (
            {
                "description": "PAGAMENTO DE FATURA",
                "currency": "USD",
                "amount_in_account_currency": Decimal("1000.00"),
            },
            "1050.00",
        ),
    ],
    ids=[
        "payment",
        "exact-amount",
        "refund",
        "refund-by-the-bank",
        "payment-by-the-bank",
        "usd-payment",
    ],
)
async def test_account_currency_payment_on_a_foreign_bill_settles_the_account_currency_bill(
    session: AsyncSession, test_user, test_workspace, credit, owed
):
    """A BRL payment placed on the USD bill still settles the BRL one, as it
    does when it is on no bill."""
    today = app_today()
    close_date = today - timedelta(days=7)
    due_date = today + timedelta(days=2)
    bills = [
        (
            _LOW_ID,
            _closed_bill(
                external_id="bill-brl",
                closing_date=close_date,
                due_date=due_date,
                total_amount=Decimal("1000.00"),
            ),
        ),
        (
            _HIGH_ID,
            _closed_bill(
                external_id="bill-usd",
                closing_date=close_date + timedelta(days=2),
                due_date=due_date + timedelta(days=2),
                total_amount=Decimal("80.00"),
                currency="USD",
            ),
        ),
    ]
    txns = [
        _tx(
            "brl-charge",
            "1000.00",
            close_date - timedelta(days=10),
            status="posted",
            bill_external_id="bill-brl",
        ),
        _tx(
            "credit-on-usd-bill",
            "1000.00",
            close_date + timedelta(days=3),
            tx_type="credit",
            status="posted",
            bill_external_id="bill-usd",
            **credit,
        ),
        _tx("open-1", "50.00", today - timedelta(days=1), status="pending"),
    ]

    balance = await _synced_balance_with_bills(
        session, test_user, test_workspace, bills, txns
    )
    assert balance == Decimal(owed)


@pytest.mark.asyncio
@pytest.mark.parametrize("known_bill", ["bill-brl", None])
@pytest.mark.parametrize("known_first", [True, False])
@pytest.mark.parametrize("unlabelled, owed", [("600.00", "50.00"), ("1000.00", "0.00")])
async def test_exact_payment_on_a_foreign_bill_settles_whatever_the_transaction_ids(
    session: AsyncSession, test_user, test_workspace, known_first, known_bill, unlabelled, owed
):
    """With 400 paid on the BRL bill or on none, an unlabelled credit on the USD
    one, for the rest or for the whole 1000, settles it in either read order."""
    today = app_today()
    close_date = today - timedelta(days=7)
    due_date = today + timedelta(days=2)
    bills = [
        (
            _LOW_ID,
            _closed_bill(
                external_id="bill-brl",
                closing_date=close_date,
                due_date=due_date,
                total_amount=Decimal("1000.00"),
            ),
        ),
        (
            _HIGH_ID,
            _closed_bill(
                external_id="bill-usd",
                closing_date=close_date + timedelta(days=2),
                due_date=due_date + timedelta(days=2),
                total_amount=Decimal("80.00"),
                currency="USD",
            ),
        ),
    ]
    paid_on = close_date + timedelta(days=3)
    txns = [
        _tx(
            "known",
            "400.00",
            paid_on,
            tx_type="credit",
            description="PAGAMENTO DE FATURA",
            status="posted",
            bill_external_id=known_bill,
        ),
        _tx(
            "unlabelled",
            unlabelled,
            paid_on,
            tx_type="credit",
            description="CREDITO 0001",
            status="posted",
            bill_external_id="bill-usd",
        ),
        _tx("open-1", "50.00", today - timedelta(days=1), status="pending"),
    ]
    await _synced_balance_with_bills(session, test_user, test_workspace, bills, txns)

    ids = {"known": _LOW_ID, "unlabelled": _HIGH_ID}
    if not known_first:
        ids = {"known": _HIGH_ID, "unlabelled": _LOW_ID}
    for external_id, tx_id in ids.items():
        await session.execute(
            update(Transaction)
            .where(Transaction.external_id == external_id)
            .values(id=tx_id)
            .execution_options(synchronize_session=False)
        )
    await session.commit()
    session.expunge_all()
    account = (
        await session.execute(
            select(Account)
            .join(CreditCardBill, CreditCardBill.account_id == Account.id)
            .where(CreditCardBill.id == _LOW_ID)
        )
    ).scalar_one()

    assert await _derive_unpublished_credit_card_balance(session, account) == Decimal(owed)


@pytest.mark.asyncio
@pytest.mark.parametrize("usd_shift", [-2, 0, 2])
@pytest.mark.parametrize(
    "payments, description, open_spend, owed",
    [
        ([("400.00", "bill-usd")], "PAGAMENTO DE FATURA", "300.00", "1300.00"),
        ([("400.00", "bill-usd"), ("1000.00", None)], "PAGAMENTO DE FATURA", "300.00", "300.00"),
        ([("400.00", "bill-usd"), ("1000.00", "bill-brl")], "PAGAMENTO DE FATURA", "300.00", "300.00"),
        ([("400.00", "bill-usd"), ("1000.00", "bill-usd")], "PAGAMENTO DE FATURA", "300.00", "300.00"),
        # Two equal payments: nothing says which one paid the BRL bill.
        ([("1000.00", "bill-usd"), ("1000.00", "bill-usd")], "PAGAMENTO DE FATURA", "300.00", "1300.00"),
        # A purchase for the same amount doesn't make a known payment a refund.
        ([("1000.00", "bill-usd")], "PAGAMENTO DE FATURA", "1000.00", "1000.00"),
        # Without a label it may be that purchase's refund.
        ([("1000.00", "bill-usd")], "CREDITO 0001", "1000.00", "2000.00"),
    ],
    ids=[
        "only-usd-paid",
        "both-paid",
        "both-paid-on-their-bills",
        "both-paid-on-the-usd-bill",
        "two-equal-payments",
        "purchase-for-the-same-amount",
        "unlabelled-with-a-purchase-for-the-same-amount",
    ],
)
async def test_foreign_bill_paid_in_the_account_currency_leaves_the_other_bill_owed(
    session: AsyncSession,
    test_user,
    test_workspace,
    usd_shift,
    payments,
    description,
    open_spend,
    owed,
):
    """The 80 USD bill is paid with 400 BRL. That doesn't lower the 1000 BRL
    bill, which only a payment for its own amount settles."""
    today = app_today()
    close_date = today - timedelta(days=7)
    due_date = today + timedelta(days=2)
    shift = timedelta(days=usd_shift)
    bills = [
        (
            _LOW_ID,
            _closed_bill(
                external_id="bill-brl",
                closing_date=close_date,
                due_date=due_date,
                total_amount=Decimal("1000.00"),
            ),
        ),
        (
            _HIGH_ID,
            _closed_bill(
                external_id="bill-usd",
                closing_date=close_date + shift,
                due_date=due_date + shift,
                total_amount=Decimal("80.00"),
                currency="USD",
            ),
        ),
    ]
    txns = [
        _tx(
            f"payment-{index}",
            amount,
            close_date + timedelta(days=3),
            tx_type="credit",
            status="posted",
            description=description,
            bill_external_id=bill,
        )
        for index, (amount, bill) in enumerate(payments)
    ]
    txns.append(_tx("open-1", open_spend, today - timedelta(days=1), status="pending"))

    balance = await _synced_balance_with_bills(
        session, test_user, test_workspace, bills, txns
    )
    assert balance == Decimal(owed)


@pytest.mark.asyncio
async def test_settled_account_currency_bill_stays_settled_under_newer_foreign_bills(
    session: AsyncSession, test_user, test_workspace
):
    """A paid BRL bill is not owed again because only USD bills followed it."""
    today = app_today()
    brl_close = today - timedelta(days=70)
    usd_close = today - timedelta(days=10)
    bills = [
        (
            _LOW_ID,
            _closed_bill(
                external_id="bill-brl",
                closing_date=brl_close,
                due_date=brl_close + timedelta(days=7),
                total_amount=Decimal("1000.00"),
            ),
        ),
        (
            _HIGH_ID,
            _closed_bill(
                external_id="bill-usd",
                closing_date=usd_close,
                due_date=usd_close + timedelta(days=7),
                total_amount=Decimal("80.00"),
                currency="USD",
            ),
        ),
    ]
    txns = [
        _tx(
            "brl-charge",
            "1000.00",
            brl_close - timedelta(days=10),
            status="posted",
            bill_external_id="bill-brl",
        ),
        _tx(
            "brl-payment",
            "1000.00",
            brl_close + timedelta(days=5),
            tx_type="credit",
            status="posted",
            description="PAGAMENTO DE FATURA",
        ),
        _tx(
            "usd-charge",
            "80.00",
            usd_close - timedelta(days=5),
            status="posted",
            currency="USD",
            amount_in_account_currency=Decimal("400.00"),
            bill_external_id="bill-usd",
        ),
        _tx("open-1", "50.00", today - timedelta(days=1), status="pending"),
    ]

    balance = await _synced_balance_with_bills(
        session, test_user, test_workspace, bills, txns
    )
    assert balance == Decimal("50.00")


# ---------------------------------------------------------------------------
# Normal credit cards, checking accounts, and non-Pluggy providers unaffected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normal_pluggy_credit_card_with_nonzero_balance_is_untouched(
    session: AsyncSession, test_user, test_workspace
):
    """A normal Pluggy credit card publishing a real non-zero balance keeps
    the exact provider balance verbatim."""
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id, institution_name="Nubank")
    card = _santander_card(
        external_id="nubank-cc",
        balance=Decimal("950.00"),
        balance_published=True,
        credit_limit=Decimal("5000.00"),
    )
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("1000.00"))
    txns = [_tx("open-1", "1200.00", today - timedelta(days=3), status="pending")]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("950.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["enable_banking", "simplefin"])
async def test_non_pluggy_credit_cards_with_zero_balance_are_untouched(
    session: AsyncSession, test_user, test_workspace, provider_name
):
    """Non-Pluggy providers keep their reported 0 balance untouched."""
    today = app_today()
    close_date = today - timedelta(days=15)
    due_date = today - timedelta(days=8)

    conn = await _make_pluggy_connection(
        session,
        test_user.id,
        test_workspace.id,
        provider=provider_name,
        institution_name="Other Bank",
    )
    card = _santander_card(external_id=f"{provider_name}-cc", balance=Decimal("0"), balance_published=None)
    bill = _closed_bill(closing_date=close_date, due_date=due_date, total_amount=Decimal("500.00"))
    txns = [_tx("open-1", "400.00", today - timedelta(days=3), status="pending")]
    provider = _mock_provider(
        [card],
        bills_by_account={card.external_id: [bill]},
        txns_by_account={card.external_id: txns},
    )

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_pluggy_checking_account_with_zero_balance_is_untouched(
    session: AsyncSession, test_user, test_workspace
):
    """Checking accounts reporting balance=0 with pending debits stay at 0."""
    today = app_today()
    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    checking = AccountData(
        external_id="pluggy-chk-0",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
        balance_published=True,
    )
    txns = [_tx("chk-pend", "300.00", today - timedelta(days=2), status="pending")]
    provider = _mock_provider([checking], txns_by_account={checking.external_id: txns})

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    account = (
        await session.execute(select(Account).where(Account.connection_id == conn.id))
    ).scalar_one()
    assert account.balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_pluggy_card_stored_as_another_type_takes_the_reported_zero(
    session: AsyncSession, test_user, test_workspace
):
    """A card the user changed to a checking account follows Pluggy's balance, an unconfirmed zero included."""
    conn = await _make_pluggy_connection(session, test_user.id, test_workspace.id)
    card = _santander_card(balance=Decimal("0"), balance_published=False)
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id=card.external_id,
        name=card.name,
        type="checking",
        balance=Decimal("250.00"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    with (
        patch("app.services.connection_service.get_provider", return_value=_mock_provider([card])),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        await sync_connection(session, conn.id, test_workspace.id, test_user.id)

    await session.refresh(account)
    assert account.balance == Decimal("0.00")


# ---------------------------------------------------------------------------
# Unit tests for bill closing date & credit classification helpers
# ---------------------------------------------------------------------------


def test_bill_closing_date_prefers_raw_data_and_falls_back_to_close_day():
    bill_with_iso = CreditCardBill(
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="b1",
        due_date=date(2026, 10, 12),
        total_amount=Decimal("100"),
        raw_data={"billClosingDate": "2026-10-05T03:00:00.000Z"},
    )
    assert bill_closing_date(bill_with_iso, statement_close_day=8) == date(2026, 10, 5)

    bill_with_fallback_key = CreditCardBill(
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="b2",
        due_date=date(2026, 10, 12),
        total_amount=Decimal("100"),
        raw_data={"closingDate": "2026-10-04"},
    )
    assert bill_closing_date(bill_with_fallback_key, statement_close_day=None) == date(2026, 10, 4)

    bill_with_malformed_uses_close_day = CreditCardBill(
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        external_id="b3",
        due_date=date(2026, 10, 12),
        total_amount=Decimal("100"),
        raw_data={"billClosingDate": "not-a-date"},
    )
    assert bill_closing_date(bill_with_malformed_uses_close_day, statement_close_day=5) == date(2026, 10, 5)
    assert bill_closing_date(bill_with_malformed_uses_close_day, statement_close_day=None) is None


@pytest.mark.parametrize(
    ("description", "raw_data", "transfer_pair", "treat_as_transfer", "expected"),
    [
        ("PAGAMENTO DE FATURA", None, False, False, True),
        ("Pagamento recebido", None, False, False, True),
        ("PGTO FATURA", None, False, False, True),
        ("DEBITO AUTOMATICO", None, False, False, True),
        ("BILL PAYMENT", None, False, False, True),
        ("CREDITO", {"category": "Credit card payment"}, False, False, True),
        ("CREDITO", {"category": "Transfer - Credit card payment"}, False, False, True),
        ("TED", None, True, False, True),
        ("CREDITO", None, False, True, True),
        ("ESTORNO PAGAMENTO LOJA", {"category": "Transfer"}, False, False, False),
        ("REFUND ORDER 123", None, False, False, False),
        ("CASHBACK", None, False, False, False),
        ("MERCADOPAGO *LOJA", None, False, False, False),
        ("AMAZON.COM.BR", None, False, False, False),
    ],
)
def test_is_card_payment_credit_distinguishes_payments_from_refunds(
    description, raw_data, transfer_pair, treat_as_transfer, expected
):
    tx = Transaction(
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        description=description,
        original_description=description,
        amount=Decimal("100.00"),
        currency="BRL",
        date=app_today(),
        type="credit",
        source="sync",
        status="posted",
        transfer_pair_id=uuid.uuid4() if transfer_pair else None,
        raw_data=raw_data,
    )
    cat = (
        Category(
            id=uuid.uuid4(),
            user_id=tx.user_id,
            name="Transfers",
            icon="repeat",
            color="#000",
            treat_as_transfer=treat_as_transfer,
        )
        if treat_as_transfer
        else None
    )
    assert is_card_payment_credit(tx, cat) is expected


@pytest.mark.parametrize(
    ("kind", "description", "expected"),
    [("refund", "PAGAMENTO DE FATURA", False), ("payment", "ESTORNO LOJA", True)],
)
def test_the_banks_word_comes_before_the_pair_and_the_wording(kind, description, expected):
    tx = Transaction(
        description=description, original_description=description, type="credit",
        transfer_pair_id=uuid.uuid4() if kind == "refund" else None, card_credit_kind=kind,
    )
    assert is_card_payment_credit(tx, None) is expected
