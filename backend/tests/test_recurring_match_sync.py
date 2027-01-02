"""Deep integration tests for recurring-bill matching through the real
bank-sync ingestion path (issue #116).

These drive `sync_connection` end-to-end with a mocked provider, so they
exercise the actual incremental-loop wiring (placeholder merge, bill
stamp+advance, no-match passthrough, and the greedy one-per-occurrence
behaviour within a single sync batch), not just the matcher helpers.

Note: `sync_connection` commits (expire_on_commit), so ORM objects created
before the sync are expired afterwards. We capture primitive ids up front and
re-fetch rows after the sync rather than touching expired attributes (which
would trigger a synchronous lazy-load).
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.payee import Payee
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.schemas.recurring_transaction import RecurringTransactionCreate
from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
from app.services import reconciliation_policy, reconciliation_rule_service
from app.services.connection_service import sync_connection
from app.services.fx_rate_service import stamp_primary_amount
from app.services.text_similarity import token_overlap
from app.services.recurring_transaction_service import (
    create_recurring_transaction,
    generate_pending,
)
from app.services.rule_service import create_rule


@pytest_asyncio.fixture
async def conn_account(session: AsyncSession, test_user, test_workspace):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, provider="test",
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        institution_name="Sync Bank", credentials={"token": "fake"},
        status="active", last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, connection_id=conn.id,
        workspace_id=test_workspace.id, name="Checking", type="checking",
        external_id="acc-ext-1", balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.commit()
    await session.refresh(conn)
    await session.refresh(account)
    return conn, account


def _provider(transactions, account_ext="acc-ext-1"):
    from app.providers.base import AccountData
    p = AsyncMock()
    p.refresh_credentials = AsyncMock(return_value={"token": "t"})
    p.get_accounts = AsyncMock(return_value=[
        AccountData(external_id=account_ext, name="Checking",
                    type="checking", balance=Decimal("0"), currency="BRL"),
    ])
    p.get_transactions = AsyncMock(return_value=transactions)
    return p


def _tx(**kw):
    from app.providers.base import TransactionData
    kw.setdefault("currency", "BRL")
    kw.setdefault("type", "debit")
    kw.setdefault("status", "posted")
    return TransactionData(**kw)


async def _run_sync(
    session,
    conn_id,
    test_workspace,
    test_user,
    provider,
    *,
    mock_rules=True,
    stamp=None,
):
    patches = [
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch(
            "app.services.connection_service.detect_transfer_pairs",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.connection_service.stamp_primary_amount",
            new=stamp if stamp is not None else AsyncMock(),
        ),
    ]
    if mock_rules:
        patches.append(
            patch(
                "app.services.connection_service.apply_rules_to_transaction",
                new_callable=AsyncMock,
            )
        )
    with patches[0], patches[1], patches[2]:
        if mock_rules:
            with patches[3]:
                return await sync_connection(
                    session, conn_id, test_workspace.id, test_user.id
                )
        return await sync_connection(
            session, conn_id, test_workspace.id, test_user.id
        )


async def _make_bill(session, test_workspace, test_user, account, **ov):
    data = RecurringTransactionCreate(
        description=ov.pop("description", "Netflix Subscription"),
        amount=ov.pop("amount", Decimal("39.90")),
        currency=ov.pop("currency", "BRL"),
        type=ov.pop("type", "debit"),
        frequency=ov.pop("frequency", "monthly"),
        start_date=ov.pop("start_date", date(2025, 1, 10)),
        account_id=account.id, **ov,
    )
    return await create_recurring_transaction(session, test_workspace.id, test_user.id, data)


async def _all_txs(session, account_id):
    # Exclude the synthetic opening-balance row the sync writes to reconcile
    # the provider-reported balance; we only care about real/recurring rows.
    r = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source != "opening_balance",
        )
    )
    return list(r.scalars().all())


async def _usd_placeholder(session, test_workspace, test_user, account, bill_id):
    placeholder = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="Netflix Subscription",
        amount=Decimal("18.43"), currency="USD", date=date(2025, 1, 10),
        amount_primary=Decimal("90.00"), fx_rate_used=Decimal("4.8833"),
        type="debit", source="recurring", status="posted",
        recurring_transaction_id=bill_id,
    )
    session.add(placeholder)
    await session.commit()
    return placeholder.id


# ---------------------------------------------------------------------------
# Sync-first: incoming charge stamps the bill and advances it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_links_and_advances_bill(session, test_user, test_workspace, conn_account):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("39.90"), date=date(2025, 1, 12))])

    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id == bill_id
    assert txs[0].source == "sync"
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)  # advanced past fulfilled occ


@pytest.mark.asyncio
async def test_sync_marks_a_filled_placeholder_unread(
    session, test_user, test_workspace, conn_account
):
    """The person knows the generated placeholder, not the bank charge that
    replaced it, so the row rejoins the review queue (issue #636)."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(
        session, test_workspace, test_user, account, start_date=date(2025, 1, 10)
    )
    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        description="Netflix Subscription",
        amount=Decimal("39.90"),
        currency="BRL",
        date=date(2025, 1, 10),
        type="debit",
        source="recurring",
        status="posted",
        recurring_transaction_id=bill.id,
        is_read=True,
    )
    session.add(placeholder)
    await session.commit()
    placeholder_id = placeholder.id
    provider = _provider([_tx(
        external_id="read-state-1",
        description="NETFLIX SUBSCRIPTION",
        amount=Decimal("39.90"),
        date=date(2025, 1, 12),
    )])

    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1  # merged into the placeholder, no duplicate
    assert txs[0].id == placeholder_id
    assert txs[0].is_read is False


@pytest.mark.asyncio
async def test_sync_normalizes_before_active_recurring_match(
    session,
    test_user,
    test_workspace,
    conn_account,
    test_categories,
):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(
        session,
        test_workspace,
        test_user,
        account,
        description="Amazon Prime",
        amount=Decimal("19.90"),
        start_date=date(2025, 1, 10),
        category_id=test_categories[1].id,
    )
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Normalize synced Amazon",
            conditions=[
                RuleCondition(
                    field="description", op="contains", value="AMZNPrime DE"
                )
            ],
            actions=[
                RuleAction(op="set_description", value="Amazon Prime"),
                RuleAction(op="append_notes", value="#subscription"),
            ],
            apply_to_existing=False,
        ),
    )
    raw_description = "D01-1234567 AMZNPrime DE changing-token"
    assert token_overlap(raw_description, "Amazon Prime") < 0.6
    provider = _provider(
        [
            _tx(
                external_id="amazon-sync-1",
                description=raw_description,
                amount=Decimal("19.90"),
                date=date(2025, 1, 11),
                pluggy_category="Eating out",
            )
        ]
    )

    await _run_sync(
        session,
        conn_id,
        test_workspace,
        test_user,
        provider,
        mock_rules=False,
    )
    await _run_sync(
        session,
        conn_id,
        test_workspace,
        test_user,
        provider,
        mock_rules=False,
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id == bill.id
    assert txs[0].description == "Amazon Prime"
    assert txs[0].original_description == raw_description
    assert txs[0].description_is_rule_managed is True
    assert txs[0].category_id == test_categories[0].id
    assert txs[0].notes == "#subscription"
    refreshed = await session.get(RecurringTransaction, bill.id)
    assert refreshed.next_occurrence == date(2025, 2, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder_has_category", [False, True])
async def test_sync_placeholder_provider_category_precedence(
    session,
    test_user,
    test_workspace,
    conn_account,
    test_categories,
    placeholder_has_category,
):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    rule_payee = Payee(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name=f"iFood Rule Target {placeholder_has_category}",
    )
    session.add(rule_payee)
    await session.flush()
    rule_payee_id = rule_payee.id

    bill = await _make_bill(
        session,
        test_workspace,
        test_user,
        account,
        description="iFood",
        amount=Decimal("49.90"),
        start_date=date(2025, 1, 10),
        category_id=test_categories[1].id,
    )
    bill.next_occurrence = date(2025, 2, 10)
    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        description="iFood",
        amount=Decimal("49.90"),
        currency="BRL",
        date=date(2025, 1, 10),
        type="debit",
        source="recurring",
        status="pending",
        recurring_transaction_id=bill.id,
        category_id=(
            test_categories[1].id if placeholder_has_category else None
        ),
        notes="#planned",
    )
    session.add(placeholder)
    await session.commit()
    placeholder_id = placeholder.id

    raw_description = "|fd*f|ood Club"
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name=f"Normalize sync placeholder {placeholder_has_category}",
            conditions=[
                RuleCondition(
                    field="description", op="contains", value="f|ood Club"
                )
            ],
            actions=[
                RuleAction(op="set_description", value="iFood"),
                RuleAction(op="set_payee", value=str(rule_payee_id)),
                RuleAction(op="append_notes", value="#delivery"),
                RuleAction(op="ignore", value=True),
            ],
            apply_to_existing=False,
        ),
    )
    provider = _provider(
        [
            _tx(
                external_id=f"ifood-sync-{placeholder_has_category}",
                description=raw_description,
                payee="IFOOD.COM AGÊNCIA DE RESTAURANTES ONLINE S.A.",
                amount=Decimal("49.90"),
                date=date(2025, 1, 11),
                pluggy_category="Eating out",
                raw_data={"merchant": {"name": "IFOOD.COM"}},
            )
        ]
    )

    await _run_sync(
        session,
        conn_id,
        test_workspace,
        test_user,
        provider,
        mock_rules=False,
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].recurring_transaction_id == bill.id
    assert txs[0].category_id == (
        test_categories[1].id
        if placeholder_has_category
        else test_categories[0].id
    )
    # The placeholder keeps the recurring definition's own wording, so the
    # description was never rule-managed even though the rule matched and
    # applied its other actions.
    assert txs[0].description == "iFood"
    assert txs[0].original_description == raw_description
    assert txs[0].description_is_rule_managed is False
    assert txs[0].source == "sync"
    assert txs[0].status == "posted"
    assert txs[0].external_id == f"ifood-sync-{placeholder_has_category}"
    # Keep the provider's raw counterparty as provenance, while preserving the
    # canonical Payee chosen by the rule.
    assert txs[0].payee == "IFOOD.COM AGÊNCIA DE RESTAURANTES ONLINE S.A."
    assert txs[0].payee_id == rule_payee_id
    assert txs[0].is_ignored is True
    assert txs[0].raw_data == {"merchant": {"name": "IFOOD.COM"}}
    assert txs[0].notes == "#planned #delivery"


@pytest.mark.asyncio
async def test_sync_placeholder_rule_payee_without_raw_payee(
    session, test_user, test_workspace, conn_account
):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    rule_payee = Payee(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="PR586 Sync Rule Target",
    )
    session.add(rule_payee)
    await session.flush()
    rule_payee_id = rule_payee.id

    bill = await _make_bill(
        session,
        test_workspace,
        test_user,
        account,
        description="PR586 NoPayee",
        amount=Decimal("29.90"),
        start_date=date(2025, 1, 10),
    )
    bill.next_occurrence = date(2025, 2, 10)
    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        description="PR586 NoPayee",
        amount=Decimal("29.90"),
        currency="BRL",
        date=date(2025, 1, 10),
        type="debit",
        source="recurring",
        status="pending",
        recurring_transaction_id=bill.id,
    )
    session.add(placeholder)
    await session.commit()
    placeholder_id = placeholder.id

    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Set sync placeholder payee without raw provider payee",
            conditions=[
                RuleCondition(
                    field="description",
                    op="contains",
                    value="PR586 NoPayee bank",
                )
            ],
            actions=[
                RuleAction(op="set_description", value="PR586 NoPayee"),
                RuleAction(op="set_payee", value=str(rule_payee_id)),
            ],
            apply_to_existing=False,
        ),
    )
    provider = _provider(
        [
            _tx(
                external_id="pr586-no-payee-sync",
                description="PR586 NoPayee bank",
                amount=Decimal("29.90"),
                date=date(2025, 1, 11),
            )
        ]
    )

    await _run_sync(
        session,
        conn_id,
        test_workspace,
        test_user,
        provider,
        mock_rules=False,
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].recurring_transaction_id == bill.id
    assert txs[0].payee is None
    assert txs[0].payee_id == rule_payee_id


@pytest.mark.asyncio
async def test_sync_placeholder_keeps_the_payee_the_user_already_chose(
    session, test_user, test_workspace, conn_account, test_categories
):
    """A merge fills the placeholder's gaps, it does not restate it.

    The recurring definition's payee is the user's own choice; the bank's raw
    counterparty string must not replace it. Only what is still empty is
    filled, and the raw text is kept as provenance.
    """
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    chosen_payee = Payee(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="iFood Brasil",
    )
    session.add(chosen_payee)
    await session.flush()
    chosen_payee_id = chosen_payee.id

    bill = await _make_bill(
        session,
        test_workspace,
        test_user,
        account,
        description="iFood",
        amount=Decimal("49.90"),
        start_date=date(2025, 1, 10),
    )
    bill.next_occurrence = date(2025, 2, 10)
    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account_id,
        description="iFood",
        amount=Decimal("49.90"),
        currency="BRL",
        date=date(2025, 1, 10),
        type="debit",
        source="recurring",
        status="pending",
        recurring_transaction_id=bill.id,
        payee="iFood Brasil",
        payee_id=chosen_payee_id,
        notes="#planned",
    )
    session.add(placeholder)
    await session.commit()
    placeholder_id = placeholder.id

    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Normalize iFood from the raw counterparty",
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
    raw_description = "|fd*f|ood Club"
    provider = _provider(
        [
            _tx(
                external_id="ifood-keeps-payee",
                description=raw_description,
                payee="IFOOD.COM AGÊNCIA DE RESTAURANTES ONLINE S.A.",
                amount=Decimal("49.90"),
                date=date(2025, 1, 11),
            )
        ]
    )

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, mock_rules=False
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].payee == "iFood Brasil"
    assert txs[0].payee_id == chosen_payee_id
    assert txs[0].description == "iFood"
    assert txs[0].original_description == raw_description
    # The gaps still get filled and the rule's own action still lands.
    assert txs[0].notes == "#planned #delivery"
    assert txs[0].external_id == "ifood-keeps-payee"


# ---------------------------------------------------------------------------
# Placeholder-first: incoming charge merges into the generated row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_promotes_pending_placeholder_to_posted(
    session, test_user, test_workspace, conn_account
):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    assert await generate_pending(session, test_user.id, up_to=date(2025, 1, 10)) == 1
    placeholder = (await session.execute(
        select(Transaction).where(Transaction.source == "recurring")
    )).scalar_one()
    placeholder_id = placeholder.id
    # Synced account: the placeholder is held pending until a real
    # charge confirms it, so a missed match never inflates the balance.
    assert placeholder.status == "pending"

    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("39.90"), date=date(2025, 1, 11))])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1  # merged, not duplicated
    merged = txs[0]
    assert merged.id == placeholder_id
    assert merged.external_id == "s1"
    assert merged.source == "sync"
    assert merged.status == "posted"
    assert merged.recurring_transaction_id == bill_id
    assert merged.original_description == "NETFLIX SUBSCRIPTION"
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)  # NOT advanced again


@pytest.mark.asyncio
async def test_sync_bank_descriptor_merges_into_short_named_placeholder(
    session, test_user, test_workspace, conn_account
):
    """The shape that produced duplicates in production: the bill is named
    *Netflix*, the generated row carries that name, and the bank prints
    `NETFLIX.COM 866-579-7172 CA`. The charge must upgrade the pending
    placeholder, not land beside it."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            description="Netflix", start_date=date(2025, 1, 10))
    bill_id = bill.id
    assert await generate_pending(session, test_user.id, up_to=date(2025, 1, 10)) == 1
    placeholder_id = (await session.execute(
        select(Transaction.id).where(Transaction.source == "recurring")
    )).scalar_one()

    provider = _provider([_tx(external_id="s1", description="NETFLIX.COM 866-579-7172 CA",
                              amount=Decimal("39.90"), date=date(2025, 1, 10))])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1, [t.description for t in txs]
    merged = txs[0]
    assert merged.id == placeholder_id
    assert merged.external_id == "s1"
    assert merged.status == "posted"
    assert merged.recurring_transaction_id == bill_id
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)


@pytest.mark.asyncio
async def test_sync_bank_descriptor_links_bill_before_placeholder_exists(
    session, test_user, test_workspace, conn_account
):
    """Charge-first with the same descriptor shape: the bill is found and
    advanced, so the hourly generation afterwards has nothing to write."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            description="Spotify", start_date=date(2025, 1, 10))
    bill_id = bill.id
    provider = _provider([_tx(external_id="s1", description="PAYPAL *SPOTIFY*P47A2033189708 NY",
                              amount=Decimal("39.90"), date=date(2025, 1, 10))])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)
    await generate_pending(session, test_user.id, up_to=date(2025, 1, 20))
    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id == bill_id


# ---------------------------------------------------------------------------
# Non-matching charge is left independent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_early_charge_advances_and_no_duplicate(
    session, test_user, test_workspace, conn_account
):
    """A charge that posts before the expected occurrence links, advances the
    bill, and does NOT leave an opening for generate_pending to duplicate it."""
    from app.services.recurring_transaction_service import generate_pending

    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    # Posts 2 days early, inside the before-window of the Jan 10 occurrence.
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("39.90"), date=date(2025, 1, 8))])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)  # advanced despite early posting

    # generate_pending past the Jan 10 occurrence must not re-create it.
    await generate_pending(session, test_user.id, up_to=date(2025, 1, 20))
    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id == bill_id


@pytest.mark.asyncio
async def test_sync_amount_mismatch_not_linked(session, test_user, test_workspace, conn_account):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("39.90"), start_date=date(2025, 1, 10))
    bill_id = bill.id
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("50.00"), date=date(2025, 1, 10))])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id is None
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 1, 10)  # untouched


# ---------------------------------------------------------------------------
# Greedy one-per-occurrence: two matching charges in one batch link only once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_two_charges_same_occurrence_links_one(
    session, test_user, test_workspace, conn_account
):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("39.90"), start_date=date(2025, 1, 10))
    bill_id = bill.id
    provider = _provider([
        _tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
            amount=Decimal("39.90"), date=date(2025, 1, 10)),
        _tx(external_id="s2", description="NETFLIX SUBSCRIPTION",
            amount=Decimal("39.90"), date=date(2025, 1, 11)),
    ])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert len(txs) == 2  # both land, no collapse
    linked = [t for t in txs if t.recurring_transaction_id == bill_id]
    assert len(linked) == 1  # exactly one occurrence fulfilled
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)  # advanced exactly once


# ---------------------------------------------------------------------------
# Re-sync of an already-linked charge is idempotent (external_id pass 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resync_is_idempotent(session, test_user, test_workspace, conn_account):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("39.90"), start_date=date(2025, 1, 10))
    bill_id = bill.id

    def txns():
        return [_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                    amount=Decimal("39.90"), date=date(2025, 1, 10))]

    await _run_sync(session, conn_id, test_workspace, test_user, _provider(txns()))
    await _run_sync(session, conn_id, test_workspace, test_user, _provider(txns()))

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id == bill_id
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed.next_occurrence == date(2025, 2, 10)  # advanced once, not twice


@pytest.mark.asyncio
async def test_sync_merges_a_tolerated_amount_into_placeholder(
    session, test_user, test_workspace, conn_account
):
    """Issue #1073: a charge a few cents off the bill still replaces the
    placeholder when the workspace allows a tolerance; the amount and the
    primary-currency amount become the charge's."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    await reconciliation_rule_service.upsert_override(
        session, test_workspace.id, test_user.id,
        reconciliation_policy.MATCH_RECURRING["node"], "same_account_exact",
        {"when": {"amount": {"match": "tolerance", "percent": "5"},
                  "unique_candidate": True}},
    )
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account_id, description="Netflix Subscription",
        amount=Decimal("18.43"), currency="BRL", date=date(2025, 1, 10),
        type="debit", source="recurring", status="posted",
        recurring_transaction_id=bill_id,
        amount_primary=Decimal("18.43"), fx_rate_used=Decimal("1"),
    )
    session.add(placeholder)
    await session.commit()
    placeholder_id = placeholder.id
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("18.71"), date=date(2025, 1, 11))])

    stamp = AsyncMock(wraps=stamp_primary_amount)

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].amount == Decimal("18.71")
    assert txs[0].amount_primary == Decimal("18.71")
    assert txs[0].fx_rate_used == Decimal("1")
    assert txs[0].source == "sync"
    assert txs[0].external_id == "s1"
    assert txs[0].recurring_transaction_id == bill_id
    stamp.assert_awaited_once()


@pytest.mark.asyncio
async def test_sync_placeholder_keeps_the_banks_conversion(
    session, test_user, test_workspace, conn_account
):
    """A USD bill on a BRL account: the placeholder takes the bank's own BRL
    figure for the charge, not the estimate made when it was generated."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("18.43"), currency="USD",
                              amount_in_account_currency=Decimal("97.30"),
                              date=date(2025, 1, 11))])

    stamp = AsyncMock()

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].amount == Decimal("18.43")
    assert txs[0].amount_primary == Decimal("97.30")
    assert txs[0].fx_rate_used == pytest.approx(Decimal("97.30") / Decimal("18.43"))
    stamp.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_placeholder_takes_the_bank_charge_outside_the_primary_currency(
    session, test_user, test_workspace, conn_account
):
    """Same USD bill on a BRL account, with a USD display currency: the bank's
    BRL figure is not the primary amount, but it is what the account was
    charged, so the placeholder keeps it as its account amount (ADR 0027)."""
    from app.services.fx_rate_service import stamp_primary_amount

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("18.43"), currency="USD",
                              amount_in_account_currency=Decimal("97.30"),
                              date=date(2025, 1, 11))])

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp_primary_amount
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].amount_primary == Decimal("18.43")
    assert txs[0].amount_account == Decimal("97.30")


@pytest.mark.asyncio
async def test_sync_tolerated_placeholder_keeps_the_banks_conversion(
    session, test_user, test_workspace, conn_account
):
    """A USD charge a few cents off the bill, merged under the tolerance,
    keeps its own amount and the bank's BRL conversion of it."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    await reconciliation_rule_service.upsert_override(
        session, test_workspace.id, test_user.id,
        reconciliation_policy.MATCH_RECURRING["node"], "same_account_exact",
        {"when": {"amount": {"match": "tolerance", "percent": "5"},
                  "unique_candidate": True}},
    )
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("18.71"), currency="USD",
                              amount_in_account_currency=Decimal("97.30"),
                              date=date(2025, 1, 11))])

    stamp = AsyncMock()

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].amount == Decimal("18.71")
    assert txs[0].amount_primary == Decimal("97.30")
    assert txs[0].fx_rate_used == pytest.approx(Decimal("97.30") / Decimal("18.71"))
    stamp.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_placeholder_without_a_conversion_is_not_restamped(
    session, test_user, test_workspace, conn_account
):
    """Without a bank conversion and with the same amount, the placeholder's
    stamped primary amount is left alone."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("18.43"), currency="USD",
                              date=date(2025, 1, 11))])

    stamp = AsyncMock()

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].amount_primary == Decimal("90.00")
    assert txs[0].fx_rate_used == Decimal("4.8833")
    stamp.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_a_local_charge_takes_over_a_foreign_placeholder(
    session, test_user, test_workspace, conn_account
):
    """A USD bill on a BRL account charged in BRL (#1073): the BRL charge
    replaces the USD placeholder instead of being written next to it."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("97.30"), date=date(2025, 1, 11))])

    stamp = AsyncMock()

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].id == placeholder_id
    assert txs[0].recurring_transaction_id == bill_id
    assert (txs[0].amount, txs[0].currency) == (Decimal("97.30"), "BRL")
    stamp.assert_awaited()


@pytest.mark.asyncio
async def test_sync_posting_a_foreign_placeholder_follows_at_the_payment_date(
    session, test_user, test_workspace, conn_account
):
    """A pending BRL charge that fills a USD placeholder keeps the placeholder's
    date; when it posts, the followed amount is converted at the day it was paid."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10), follow_last_amount=True)
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    pending = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                             amount=Decimal("97.30"), date=date(2025, 1, 12), status="pending")])
    await _run_sync(session, conn_id, test_workspace, test_user, pending)
    txs = await _all_txs(session, account_id)
    assert [(tx.id, tx.date) for tx in txs] == [(placeholder_id, date(2025, 1, 10))]

    rate = AsyncMock(return_value=(Decimal("16.22"), Decimal("6")))
    posted = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                            amount=Decimal("97.30"), date=date(2025, 1, 12))])
    with patch("app.services.fx_rate_service.convert_or_none", new=rate):
        await _run_sync(session, conn_id, test_workspace, test_user, posted)

    assert [call.args[4] for call in rate.await_args_list] == [date(2025, 1, 12)]
    refreshed = await session.get(RecurringTransaction, bill_id)
    await session.refresh(refreshed)
    assert refreshed.amount == Decimal("16.22")


@pytest.mark.asyncio
@pytest.mark.parametrize(("charged", "rate", "linked"), [
    (Decimal("97.30"), Decimal("97.00"), True),
    (Decimal("9730.00"), Decimal("97.00"), False),
    (Decimal("97.30"), None, False),
])
async def test_sync_expected_payee_foreign_placeholder_is_checked_at_the_rate(
    session, test_user, test_workspace, conn_account, charged, rate, linked
):
    """A charge from a bill's expected payee replaces a foreign placeholder only
    when a stored rate puts it within the bill's tolerance; without a rate the
    amount cannot be checked, so it is left for a person."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Example streaming")
    session.add(payee)
    await session.flush()
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD", payee_id=payee.id,
                            amount_tolerance_percent=Decimal("5"), start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    placeholder_id = await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="Generic transfer",
                              payee=payee.name, amount=charged, date=date(2025, 1, 11))])

    convert = AsyncMock(return_value=(rate, Decimal("5.26") if rate else None))
    with patch("app.services.fx_rate_service.convert_or_none", new=convert):
        await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    if linked:
        assert [(tx.id, tx.amount) for tx in txs] == [(placeholder_id, Decimal("97.30"))]
    else:
        placeholder = next(tx for tx in txs if tx.id == placeholder_id)
        assert (placeholder.amount, placeholder.currency) == (Decimal("18.43"), "USD")
        assert len(txs) == 2


@pytest.mark.asyncio
async def test_sync_drops_a_stamp_made_in_the_bills_currency(
    session, test_user, test_workspace, conn_account
):
    """The row takes the charge's currency, so a stamp made from the bill's
    cannot survive it — even when no rate replaces it (#1073)."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            amount=Decimal("18.43"), currency="USD",
                            start_date=date(2025, 1, 10))
    bill_id = bill.id
    bill.next_occurrence = date(2025, 2, 10)
    await _usd_placeholder(
        session, test_workspace, test_user, account, bill_id
    )
    provider = _provider([_tx(external_id="s1", description="NETFLIX SUBSCRIPTION",
                              amount=Decimal("97.30"), date=date(2025, 1, 11))])

    stamp = AsyncMock()

    await _run_sync(
        session, conn_id, test_workspace, test_user, provider, stamp=stamp
    )

    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].amount_primary is None
    assert txs[0].fx_rate_used is None
    stamp.assert_awaited()


@pytest.mark.asyncio
async def test_sync_expected_payee_follows_real_amount(session, test_user, test_workspace, conn_account):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Example utility")
    session.add(payee)
    await session.flush()
    bill = await _make_bill(session, test_workspace, test_user, account,
                            description="Monthly utility", amount=Decimal("100"),
                            payee_id=payee.id, follow_last_amount=True,
                            amount_tolerance_percent=Decimal("20"))
    bill_id = bill.id
    provider = _provider([_tx(external_id="follow-1", description="Generic transfer",
                              payee=payee.name, amount=Decimal("115.25"), date=date(2025, 1, 10))])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)
    txs = await _all_txs(session, account_id)
    assert len(txs) == 1
    assert txs[0].recurring_transaction_id == bill_id
    refreshed = await session.get(RecurringTransaction, bill_id)
    assert refreshed is not None
    assert refreshed.amount == Decimal("115.25")
    assert refreshed.next_occurrence == date(2025, 2, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("posted_key", ["follow-pending", "follow-posted"])
async def test_sync_follows_amount_only_when_linked_pending_charge_posts(session, test_user, test_workspace, conn_account, posted_key):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
        follow_last_amount=True, amount_tolerance_percent=Decimal("20"))
    bill_id = bill.id
    pending = _provider([_tx(external_id="follow-pending", description="NETFLIX SUBSCRIPTION",
        amount=Decimal("44.00"), date=date(2025, 1, 10), status="pending")])
    await _run_sync(session, conn_id, test_workspace, test_user, pending)
    bill = await session.get(RecurringTransaction, bill_id)
    assert bill is not None
    assert bill.amount == Decimal("39.90")
    txs = await _all_txs(session, account_id)
    assert txs[0].recurring_transaction_id == bill_id
    posted = _provider([_tx(external_id=posted_key, description="NETFLIX SUBSCRIPTION",
        amount=Decimal("44.00"), date=date(2025, 1, 10), status="posted")])
    await _run_sync(session, conn_id, test_workspace, test_user, posted)
    bill = await session.get(RecurringTransaction, bill_id)
    assert bill is not None
    assert bill.amount == Decimal("44.00")


@pytest.mark.asyncio
async def test_sync_follows_a_posted_amount_the_provider_corrects(session, test_user, test_workspace, conn_account):
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account,
        follow_last_amount=True, amount_tolerance_percent=Decimal("20"))
    bill_id = bill.id
    first = _provider([_tx(external_id="corrected", description="NETFLIX SUBSCRIPTION",
        amount=Decimal("44.00"), date=date(2025, 1, 10))])
    await _run_sync(session, conn_id, test_workspace, test_user, first)
    assert (await session.get(RecurringTransaction, bill_id)).amount == Decimal("44.00")

    async def corrected(session, provider, transaction, txn_data, **kwargs):
        transaction.amount = txn_data.amount

    again = _provider([_tx(external_id="corrected", description="NETFLIX SUBSCRIPTION",
        amount=Decimal("47.00"), date=date(2025, 1, 10))])
    with patch("app.services.connection_service._refresh_provider_values", new=corrected):
        await _run_sync(session, conn_id, test_workspace, test_user, again)
    txs = await _all_txs(session, account_id)
    assert [tx.amount for tx in txs] == [Decimal("47.00")]
    refreshed = await session.get(RecurringTransaction, bill_id)
    await session.refresh(refreshed)
    assert refreshed.amount == Decimal("47.00")


@pytest.mark.asyncio
async def test_sync_placeholder_follows_amount_under_the_bills_current_payee(
    session, test_user, test_workspace, conn_account
):
    """A placeholder generated under the bill's old payee keeps that payee, but
    a charge from the bill's current payee that fills it still moves the
    projection: following judges the payee the charge came from (#2342)."""
    from app.models.payee import Payee

    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    old_payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Old landlord")
    new_payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="New landlord")
    session.add_all([old_payee, new_payee])
    await session.flush()
    bill = await _make_bill(
        session, test_workspace, test_user, account,
        description="Generic transfer", amount=Decimal("100.00"),
        start_date=date(2025, 1, 10), payee_id=old_payee.id,
        follow_last_amount=True, amount_tolerance_percent=Decimal("20"),
    )
    bill_id, old_payee_id = bill.id, old_payee.id
    await generate_pending(session, test_user.id, up_to=date(2025, 1, 10))
    bill.payee_id = new_payee.id
    await session.commit()

    provider = _provider([_tx(
        external_id="s-payee", description="Generic transfer",
        amount=Decimal("112.34"), date=date(2025, 1, 10), payee="New landlord",
    )])
    await _run_sync(session, conn_id, test_workspace, test_user, provider, mock_rules=False)

    rows = await _all_txs(session, account_id)
    assert len(rows) == 1
    assert rows[0].source == "sync"
    assert rows[0].payee_id == old_payee_id
    refreshed = await session.get(RecurringTransaction, bill_id)
    await session.refresh(refreshed)
    assert refreshed.amount == Decimal("112.34")


@pytest.mark.asyncio
async def test_sync_posting_a_placeholder_follows_under_the_bills_current_payee(
    session, test_user, test_workspace, conn_account
):
    """As above, with the charge arriving pending first: posting it later
    still judges the payee the charge came from, not the placeholder's."""
    from app.models.payee import Payee

    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    old_payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Old landlord")
    new_payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="New landlord")
    session.add_all([old_payee, new_payee])
    await session.flush()
    bill = await _make_bill(
        session, test_workspace, test_user, account,
        description="Generic transfer", amount=Decimal("100.00"),
        start_date=date(2025, 1, 10), payee_id=old_payee.id,
        follow_last_amount=True, amount_tolerance_percent=Decimal("20"),
    )
    bill_id, old_payee_id = bill.id, old_payee.id
    await generate_pending(session, test_user.id, up_to=date(2025, 1, 10))
    bill.payee_id = new_payee.id
    await session.commit()

    pending = _provider([_tx(
        external_id="s-payee", description="Generic transfer", status="pending",
        amount=Decimal("112.34"), date=date(2025, 1, 10), payee="New landlord",
    )])
    await _run_sync(session, conn_id, test_workspace, test_user, pending, mock_rules=False)
    provider = _provider([_tx(
        external_id="s-payee", description="Generic transfer",
        amount=Decimal("112.34"), date=date(2025, 1, 10), payee="New landlord",
    )])
    await _run_sync(session, conn_id, test_workspace, test_user, provider, mock_rules=False)

    rows = await _all_txs(session, account_id)
    assert len(rows) == 1
    assert rows[0].source == "sync"
    assert rows[0].payee_id == old_payee_id
    refreshed = await session.get(RecurringTransaction, bill_id)
    await session.refresh(refreshed)
    assert refreshed.amount == Decimal("112.34")


@pytest.mark.asyncio
async def test_sync_matches_a_later_charge_against_the_amount_followed_in_the_same_run(
    session, test_user, test_workspace, conn_account
):
    """Two monthly charges in one run, each within tolerance of the one before:
    the second is linked against the amount the first moved the bill to."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Example utility")
    session.add(payee)
    await session.flush()
    bill = await _make_bill(session, test_workspace, test_user, account,
                            description="Monthly utility", amount=Decimal("100"),
                            payee_id=payee.id, follow_last_amount=True,
                            amount_tolerance_percent=Decimal("10"))
    bill_id = bill.id
    provider = _provider([
        _tx(external_id="m-1", description="Generic transfer", payee=payee.name,
            amount=Decimal("110.00"), date=date(2025, 1, 10)),
        _tx(external_id="m-2", description="Generic transfer", payee=payee.name,
            amount=Decimal("121.00"), date=date(2025, 2, 10)),
    ])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    txs = await _all_txs(session, account_id)
    assert sorted((tx.amount, tx.recurring_transaction_id) for tx in txs) == [
        (Decimal("110.00"), bill_id), (Decimal("121.00"), bill_id),
    ]
    refreshed = await session.get(RecurringTransaction, bill_id)
    await session.refresh(refreshed)
    assert refreshed.amount == Decimal("121.00")


@pytest.mark.asyncio
async def test_sync_follows_the_latest_payment_when_it_arrives_first(
    session, test_user, test_workspace, conn_account
):
    """Weekly placeholders for Jan 1 (100) and Jan 8 (110) are paid on Jan 7 and
    Jan 6. The run lists the Jan 7 payment first; the bill follows it, 100,
    and the earlier Jan 6 payment does not take its place."""
    conn, account = conn_account
    conn_id = conn.id
    bill = await _make_bill(session, test_workspace, test_user, account,
                            description="Weekly service", amount=Decimal("100"),
                            frequency="weekly", start_date=date(2025, 1, 1),
                            follow_last_amount=True, grace_days=6)
    bill_id = bill.id
    await generate_pending(session, test_user.id, up_to=date(2025, 1, 1))
    bill.amount = Decimal("110")
    await session.commit()
    await generate_pending(session, test_user.id, up_to=date(2025, 1, 8))

    provider = _provider([
        _tx(external_id="w-7", description="WEEKLY SERVICE", amount=Decimal("100.00"), date=date(2025, 1, 7)),
        _tx(external_id="w-6", description="WEEKLY SERVICE", amount=Decimal("110.00"), date=date(2025, 1, 6)),
    ])
    await _run_sync(session, conn_id, test_workspace, test_user, provider)

    linked = (await session.execute(
        select(Transaction.date, Transaction.amount).where(
            Transaction.recurring_transaction_id == bill_id, Transaction.source == "sync",
        ).order_by(Transaction.date)
    )).all()
    assert linked == [(date(2025, 1, 1), Decimal("100.00")), (date(2025, 1, 8), Decimal("110.00"))]
    refreshed = await session.get(RecurringTransaction, bill_id)
    await session.refresh(refreshed)
    assert refreshed.amount == Decimal("100.00")
    assert refreshed.last_followed_on == date(2025, 1, 7)


@pytest.mark.asyncio
async def test_sync_placeholder_takes_a_hide_from_dashboard_rule(
    session, test_user, test_workspace, conn_account
):
    """The rule matches the bank's wording only, so the placeholder is hidden
    by the sync that fills it, and is not ignored (#2056)."""
    conn, account = conn_account
    conn_id, account_id = conn.id, account.id
    bill = await _make_bill(session, test_workspace, test_user, account)
    bill.next_occurrence = date(2025, 2, 10)
    placeholder = Transaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account_id,
        description="Netflix Subscription", amount=Decimal("39.90"), currency="BRL",
        date=date(2025, 1, 10), type="debit", source="recurring", status="pending",
        recurring_transaction_id=bill.id,
    )
    session.add(placeholder)
    await session.commit()
    placeholder_id = placeholder.id
    await create_rule(
        session, test_workspace.id, test_user.id,
        RuleCreate(
            name="Hide the subscription",
            conditions=[RuleCondition(
                field="description", op="contains", value="Netflix Subscription bank",
            )],
            actions=[RuleAction(op="hide_from_dashboard", value="")],
            apply_to_existing=False,
        ),
    )
    provider = _provider([_tx(
        external_id="hide-1", description="Netflix Subscription bank",
        amount=Decimal("39.90"), date=date(2025, 1, 11),
    )])

    await _run_sync(session, conn_id, test_workspace, test_user, provider, mock_rules=False)

    (row,) = await _all_txs(session, account_id)
    assert (row.id, row.external_id) == (placeholder_id, "hide-1")
    assert (row.hide_from_dashboard, row.is_ignored) == (True, False)
