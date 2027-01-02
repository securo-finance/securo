import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TypedDict
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.credit_card_bill import CreditCardBill
from app.models.fx_rate import FxRate
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionCreate, TransactionUpdate, TransferCreate
from app.services.transaction_service import (
    _apply_fx_override,
    bulk_add_tags,
    bulk_remove_tags,
    bulk_update_category,
    create_transaction,
    create_transfer,
    delete_transaction,
    toggle_ignore_transaction,
    get_transaction,
    get_transactions,
    notes_with_tags_added,
    notes_with_tags_removed,
    update_transaction,
)


class _TxFilter(TypedDict, total=False):
    from_date: date
    to_date: date


@pytest_asyncio.fixture
async def txn_account(session: AsyncSession, test_user) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="TxnAcc",
        type="checking",
        balance=Decimal("10000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


# ---------------------------------------------------------------------------
# create_transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_transaction_manual(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    data = TransactionCreate(
        description="Lunch",
        amount=Decimal("35.00"),
        date=date(2025, 3, 10),
        type="debit",
        account_id=txn_account.id,
        category_id=test_categories[0].id,
        external_id="client-tx-service-001",
    )
    txn = await create_transaction(session, test_workspace.id, test_user.id, data)

    assert txn.id is not None
    assert txn.description == "Lunch"
    assert txn.source == "manual"
    assert txn.status == "posted"
    assert txn.category_id == test_categories[0].id
    assert txn.external_id == "client-tx-service-001"


@pytest.mark.asyncio
async def test_create_transaction_manual_status_override(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    """Creating a manual transaction can set status explicitly (posted/pending)."""
    data = TransactionCreate(
        description="Rent",
        amount=Decimal("1200.00"),
        date=date(2025, 3, 1),
        type="debit",
        account_id=txn_account.id,
        category_id=test_categories[0].id,
        status="posted",
    )
    txn = await create_transaction(session, test_workspace.id, test_user.id, data)

    assert txn.source == "manual"
    assert txn.status == "posted"

    pending = TransactionCreate(
        description="Groceries",
        amount=Decimal("80.00"),
        date=date(2025, 3, 2),
        type="debit",
        account_id=txn_account.id,
        category_id=test_categories[0].id,
        status="pending",
    )
    pending_txn = await create_transaction(session, test_workspace.id, test_user.id, pending)

    assert pending_txn.source == "manual"
    assert pending_txn.status == "pending"


@pytest.mark.asyncio
async def test_create_transaction_honors_effective_bill_date(
    session: AsyncSession, test_user, test_workspace
):
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Card",
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
        statement_close_day=10,
        payment_due_day=20,
    )
    bill = CreditCardBill(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="bill-1",
        due_date=date(2025, 5, 20),
        total_amount=Decimal("100"),
        currency="BRL",
    )
    session.add_all([account, bill])
    await session.commit()

    txn = await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            description="Manual charge",
            amount=Decimal("50.00"),
            date=date(2025, 3, 5),
            type="debit",
            account_id=account.id,
            effective_bill_date=date(2025, 5, 20),
        ),
    )

    assert txn.effective_bill_date == date(2025, 5, 20)
    assert txn.effective_date == date(2025, 5, 20)
    assert txn.bill_id == bill.id


@pytest.mark.asyncio
async def test_create_transaction_applies_rules(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    # Create a rule
    rule = Rule(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="UBER auto",
        conditions_op="or",
        conditions=[{"field": "description", "op": "starts_with", "value": "UBER"}],
        actions=[{"op": "set_category", "value": str(test_categories[1].id)}],
        priority=10,
        is_active=True,
    )
    session.add(rule)
    await session.commit()

    # Create transaction without category — rule should apply
    data = TransactionCreate(
        description="UBER TRIP",
        amount=Decimal("25"),
        date=date(2025, 3, 10),
        type="debit",
        account_id=txn_account.id,
    )
    txn = await create_transaction(session, test_workspace.id, test_user.id, data)

    assert txn.category_id == test_categories[1].id


@pytest.mark.asyncio
async def test_create_transaction_with_category_skips_rules(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    rule = Rule(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="UBER skip",
        conditions_op="or",
        conditions=[{"field": "description", "op": "starts_with", "value": "UBER"}],
        actions=[{"op": "set_category", "value": str(test_categories[1].id)}],
        priority=10,
        is_active=True,
    )
    session.add(rule)
    await session.commit()

    # Explicitly provide a different category — rule should NOT override
    data = TransactionCreate(
        description="UBER TRIP",
        amount=Decimal("25"),
        date=date(2025, 3, 10),
        type="debit",
        account_id=txn_account.id,
        category_id=test_categories[0].id,
    )
    txn = await create_transaction(session, test_workspace.id, test_user.id, data)
    assert txn.category_id == test_categories[0].id


@pytest.mark.asyncio
async def test_create_transaction_invalid_account(session: AsyncSession, test_user, test_workspace):
    data = TransactionCreate(
        description="Orphan",
        amount=Decimal("10"),
        date=date(2025, 3, 10),
        type="debit",
        account_id=uuid.uuid4(),
    )
    with pytest.raises(ValueError, match="Account not found"):
        await create_transaction(session, test_workspace.id, test_user.id, data)


# ---------------------------------------------------------------------------
# get_transactions — pagination & filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_transactions_pagination(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    # Create 5 transactions
    for i in range(5):
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=txn_account.id,
            description=f"Txn {i}",
            amount=Decimal("10"),
            date=date(2025, 3, i + 1),
            type="debit",
            source="manual",
            created_at=datetime.now(timezone.utc),
        )
        session.add(txn)
    await session.commit()

    page1, total, _ = await get_transactions(
        session, test_workspace.id, test_user.id, limit=2, page=1
    )
    assert total >= 5
    assert len(page1) == 2

    page2, _, _ = await get_transactions(session, test_workspace.id, test_user.id, limit=2, page=2)
    assert len(page2) == 2

    # No overlap
    p1_ids = {t.id for t in page1}
    p2_ids = {t.id for t in page2}
    assert p1_ids.isdisjoint(p2_ids)


@pytest.mark.asyncio
async def test_get_transactions_filter_by_account(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    other_account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Other",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(other_account)
    await session.commit()

    txn1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="In main",
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    txn2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=other_account.id,
        description="In other",
        amount=Decimal("20"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn1, txn2])
    await session.commit()

    results, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, account_id=txn_account.id
    )
    descs = {t.description for t in results}
    assert "In main" in descs
    assert "In other" not in descs


@pytest.mark.asyncio
async def test_get_transactions_filter_by_category(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    txn1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        category_id=test_categories[0].id,
        description="Cat A",
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    txn2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        category_id=test_categories[1].id,
        description="Cat B",
        amount=Decimal("20"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn1, txn2])
    await session.commit()

    results, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, category_id=test_categories[0].id
    )
    descs = {t.description for t in results}
    assert "Cat A" in descs
    assert "Cat B" not in descs


@pytest.mark.asyncio
async def test_get_transactions_filter_by_date_range(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn_jan = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Jan",
        amount=Decimal("10"),
        date=date(2025, 1, 15),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    txn_mar = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Mar",
        amount=Decimal("10"),
        date=date(2025, 3, 15),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn_jan, txn_mar])
    await session.commit()

    results, _, _ = await get_transactions(
        session,
        test_workspace.id,
        test_user.id,
        from_date=date(2025, 3, 1),
        to_date=date(2025, 3, 31),
    )
    descs = {t.description for t in results}
    assert "Mar" in descs
    assert "Jan" not in descs


@pytest.mark.asyncio
async def test_get_transactions_date_filter_respects_accounting_mode(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    # CC purchase on Mar 25 that bills on Apr 15 (effective_date shifted).
    cc_purchase = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="CC purchase",
        amount=Decimal("50"),
        date=date(2025, 3, 25),
        effective_date=date(2025, 4, 15),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    # Regular tx that sits on its own date in both modes.
    regular = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Regular",
        amount=Decimal("20"),
        date=date(2025, 4, 5),
        effective_date=date(2025, 4, 5),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([cc_purchase, regular])
    await session.commit()

    april_window: _TxFilter = dict(from_date=date(2025, 4, 1), to_date=date(2025, 4, 30))
    march_window: _TxFilter = dict(from_date=date(2025, 3, 1), to_date=date(2025, 3, 31))

    # Cash mode (default): the CC purchase lives in March, regular in April.
    cash_april, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, **april_window
    )
    assert {t.description for t in cash_april} == {"Regular"}

    cash_march, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, **march_window
    )
    assert {t.description for t in cash_march} == {"CC purchase"}

    # Accrual mode: both buckets shift to the bill-due month.
    accrual_april, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, accounting_mode="accrual", **april_window
    )
    assert {t.description for t in accrual_april} == {"CC purchase", "Regular"}

    accrual_march, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, accounting_mode="accrual", **march_window
    )
    assert {t.description for t in accrual_march} == set()


@pytest.mark.asyncio
async def test_get_transactions_filter_by_search(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="NETFLIX SUBSCRIPTION",
        amount=Decimal("39.90"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    results, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, search="netflix"
    )
    descs = {t.description for t in results}
    assert "NETFLIX SUBSCRIPTION" in descs


@pytest.mark.asyncio
async def test_get_transactions_filter_by_type(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn_debit = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Expense",
        amount=Decimal("50"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    txn_credit = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Income",
        amount=Decimal("1000"),
        date=date(2025, 3, 1),
        type="credit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn_debit, txn_credit])
    await session.commit()

    results, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, txn_type="credit"
    )
    types = {t.type for t in results}
    assert "credit" in types
    assert all(t.type == "credit" for t in results)


@pytest.mark.asyncio
async def test_get_transactions_filter_by_status(session: AsyncSession, test_user, test_workspace, txn_account):
    txn_pending = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Pending",
        amount=Decimal("50"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        status="pending",
        created_at=datetime.now(timezone.utc),
    )
    txn_posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Posted",
        amount=Decimal("1000"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn_pending, txn_posted])
    await session.commit()

    results, _, _ = await get_transactions(session, test_workspace.id, test_user.id, status="pending")
    assert results
    assert all(t.status == "pending" for t in results)

    results, _, _ = await get_transactions(session, test_workspace.id, test_user.id, status="posted")
    assert results
    assert all(t.status == "posted" for t in results)


# ---------------------------------------------------------------------------
# get_transaction / update_transaction / delete_transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_transaction_by_id(session: AsyncSession, test_user, test_workspace, txn_account):
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Lookup",
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    fetched = await get_transaction(session, txn.id, test_workspace.id)
    assert fetched is not None
    assert fetched.id == txn.id


@pytest.mark.asyncio
async def test_get_transaction_not_found(session: AsyncSession, test_user, test_workspace):
    result = await get_transaction(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_update_transaction(session: AsyncSession, test_user, test_workspace, txn_account):
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Old",
        original_description="Bank Raw",
        description_is_rule_managed=True,
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="sync",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    unchanged = await update_transaction(
        session,
        txn.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Old", notes="#reviewed"),
    )
    assert unchanged is not None
    assert unchanged.description_is_rule_managed is True

    updated = await update_transaction(
        session,
        txn.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="New"),
    )
    assert updated is not None
    assert updated.description == "New"
    assert updated.amount == Decimal("10")
    assert updated.original_description == "Bank Raw"
    assert updated.description_is_rule_managed is False


@pytest.mark.asyncio
async def test_update_transaction_backfills_original_description_on_legacy_rows(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    synced = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="PAG*LOJA 123",
        original_description=None,
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="sync",
        created_at=datetime.now(timezone.utc),
    )
    manual = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Lunch",
        original_description=None,
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([synced, manual])
    await session.commit()

    updated = await update_transaction(
        session, synced.id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Birthday gift"),
    )
    assert updated is not None
    assert updated.description == "Birthday gift"
    assert updated.original_description == "PAG*LOJA 123"

    updated = await update_transaction(
        session, manual.id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Team lunch"),
    )
    assert updated is not None
    assert updated.description == "Team lunch"
    assert updated.original_description is None


@pytest.mark.asyncio
async def test_update_transaction_not_found(session: AsyncSession, test_user, test_workspace):
    result = await update_transaction(
        session,
        uuid.uuid4(),
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Ghost"),
    )
    assert result is None


@pytest.mark.asyncio
async def test_update_transaction_status(session: AsyncSession, test_user, test_workspace, txn_account):
    """Manual transactions can be flipped between pending and posted via TransactionUpdate.status."""
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="Lunch",
        amount=Decimal("35.00"),
        date=date(2025, 3, 10),
        type="debit",
        source="manual",
        status="pending",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    updated = await update_transaction(
        session,
        txn.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(status="posted"),
    )
    assert updated is not None
    assert updated.status == "posted"

    flipped = await update_transaction(
        session,
        txn.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(status="pending"),
    )
    assert flipped is not None
    assert flipped.status == "pending"


@pytest.mark.asyncio
async def test_delete_transaction(session: AsyncSession, test_user, test_workspace, txn_account):
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="ToDelete",
        amount=Decimal("5"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    assert await delete_transaction(session, txn.id, test_workspace.id) is True
    assert await get_transaction(session, txn.id, test_workspace.id) is None


@pytest.mark.asyncio
async def test_delete_transaction_not_found(session: AsyncSession, test_user, test_workspace):
    assert await delete_transaction(session, uuid.uuid4(), test_workspace.id) is False


@pytest.mark.asyncio
async def test_toggle_ignore_transaction(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="ToIgnore",
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    # First toggle: false → true
    result = await toggle_ignore_transaction(session, txn.id, test_workspace.id)
    assert result is not None
    assert result.is_ignored is True

    # Second toggle: true → false
    result = await toggle_ignore_transaction(session, txn.id, test_workspace.id)
    assert result is not None
    assert result.is_ignored is False


@pytest.mark.asyncio
async def test_toggle_ignore_transaction_not_found(
    session: AsyncSession, test_user, test_workspace
):
    assert await toggle_ignore_transaction(session, uuid.uuid4(), test_workspace.id) is None


# ---------------------------------------------------------------------------
# bulk_update_category
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_update_category(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    txns = []
    for i in range(3):
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=txn_account.id,
            description=f"Bulk {i}",
            amount=Decimal("10"),
            date=date(2025, 3, i + 1),
            type="debit",
            source="manual",
            created_at=datetime.now(timezone.utc),
        )
        session.add(txn)
        txns.append(txn)
    await session.commit()

    ids = [t.id for t in txns]
    count = await bulk_update_category(session, test_workspace.id, ids, test_categories[0].id)
    assert count == 3

    for txn in txns:
        await session.refresh(txn)
        assert txn.category_id == test_categories[0].id


@pytest.mark.asyncio
async def test_bulk_update_category_clear(
    session: AsyncSession, test_user, test_workspace, test_categories, txn_account
):
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="ClearCat",
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        category_id=test_categories[0].id,
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    count = await bulk_update_category(session, test_workspace.id, [txn.id], category_id=None)
    assert count == 1

    await session.refresh(txn)
    assert txn.category_id is None


# ---------------------------------------------------------------------------
# _apply_fx_override
# ---------------------------------------------------------------------------


def test_apply_fx_override_both():
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        description="T",
        amount=Decimal("100"),
        date=date.today(),
        type="debit",
        source="manual",
    )
    _apply_fx_override(txn, 100, amount_primary=500.0, fx_rate_used=5.0)
    assert txn.amount_primary == Decimal("500.0")
    assert txn.fx_rate_used == Decimal("5.0")


def test_apply_fx_override_only_amount_primary():
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        description="T",
        amount=Decimal("100"),
        date=date.today(),
        type="debit",
        source="manual",
    )
    _apply_fx_override(txn, 100, amount_primary=250.0)
    assert txn.amount_primary == Decimal("250.0")
    assert txn.fx_rate_used == Decimal("2.5")


def test_apply_fx_override_only_fx_rate():
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        description="T",
        amount=Decimal("100"),
        date=date.today(),
        type="debit",
        source="manual",
    )
    _apply_fx_override(txn, 100, fx_rate_used=3.0)
    assert txn.fx_rate_used == Decimal("3.0")
    assert txn.amount_primary == Decimal("300.00")


def test_apply_fx_override_zero_amount():
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        description="T",
        amount=Decimal("0"),
        date=date.today(),
        type="debit",
        source="manual",
    )
    _apply_fx_override(txn, 0, amount_primary=0.0)
    assert txn.amount_primary == Decimal("0.0")
    assert txn.fx_rate_used == Decimal("1")


# ---------------------------------------------------------------------------
# create_transaction — FX and category
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_transaction_with_fx_override(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    data = TransactionCreate(
        account_id=txn_account.id,
        description="USD Purchase",
        amount=Decimal("100"),
        date=date.today(),
        type="debit",
        amount_primary=Decimal("500"),
        fx_rate_used=Decimal("5"),
    )
    txn = await create_transaction(session, test_workspace.id, test_user.id, data)
    assert txn.amount_primary == Decimal("500")
    assert txn.fx_rate_used == Decimal("5")


# ---------------------------------------------------------------------------
# create_transfer
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def txn_account_usd(session: AsyncSession, test_user) -> Account:
    acct = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="USD Acct",
        type="checking",
        balance=Decimal("5000"),
        currency="USD",
    )
    session.add(acct)
    await session.commit()
    await session.refresh(acct)
    return acct


@pytest.mark.asyncio
async def test_create_transfer_same_currency(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    acct2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Savings",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(acct2)
    await session.commit()

    data = TransferCreate(
        from_account_id=txn_account.id,
        to_account_id=acct2.id,
        description="Transfer",
        amount=Decimal("1000"),
        date=date.today(),
    )
    debit_tx, credit_tx = await create_transfer(session, test_workspace.id, test_user.id, data)
    assert debit_tx.type == "debit"
    assert credit_tx.type == "credit"
    assert debit_tx.transfer_pair_id == credit_tx.transfer_pair_id
    assert debit_tx.amount == credit_tx.amount


@pytest.mark.asyncio
async def test_create_transfer_same_account(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    data = TransferCreate(
        from_account_id=txn_account.id,
        to_account_id=txn_account.id,
        description="Self",
        amount=Decimal("100"),
        date=date.today(),
    )
    with pytest.raises(ValueError, match="same account"):
        await create_transfer(session, test_workspace.id, test_user.id, data)


@pytest.mark.asyncio
async def test_create_transfer_cross_currency(
    session: AsyncSession, test_user, test_workspace, txn_account, txn_account_usd
):
    data = TransferCreate(
        from_account_id=txn_account.id,
        to_account_id=txn_account_usd.id,
        description="Cross-currency",
        amount=Decimal("500"),
        date=date.today(),
        destination_amount=Decimal("100.00"),
    )
    debit_tx, credit_tx = await create_transfer(session, test_workspace.id, test_user.id, data)
    assert debit_tx.currency == "BRL"
    assert credit_tx.currency == "USD"
    assert credit_tx.amount == Decimal("100.00")


@pytest.mark.asyncio
async def test_create_transfer_cross_currency_auto_fx(
    session: AsyncSession, test_user, test_workspace, txn_account, txn_account_usd
):
    data = TransferCreate(
        from_account_id=txn_account.id,
        to_account_id=txn_account_usd.id,
        description="Auto FX",
        amount=Decimal("500"),
        date=date.today(),
    )
    debit_tx, credit_tx = await create_transfer(session, test_workspace.id, test_user.id, data)
    assert debit_tx.type == "debit"
    assert credit_tx.type == "credit"


@pytest.mark.asyncio
async def test_create_transfer_invalid_from_account(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    data = TransferCreate(
        from_account_id=uuid.uuid4(),
        to_account_id=txn_account.id,
        description="Bad from",
        amount=Decimal("100"),
        date=date.today(),
    )
    with pytest.raises(ValueError, match="Source account not found"):
        await create_transfer(session, test_workspace.id, test_user.id, data)


@pytest.mark.asyncio
async def test_create_transfer_invalid_to_account(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    data = TransferCreate(
        from_account_id=txn_account.id,
        to_account_id=uuid.uuid4(),
        description="Bad to",
        amount=Decimal("100"),
        date=date.today(),
    )
    with pytest.raises(ValueError, match="Destination account not found"):
        await create_transfer(session, test_workspace.id, test_user.id, data)


# ---------------------------------------------------------------------------
# get_transactions — additional filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_transactions_uncategorized(
    session: AsyncSession, test_user, test_workspace, txn_account, test_categories
):
    await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Uncategorized",
            amount=Decimal("50"),
            date=date.today(),
            type="debit",
        ),
    )
    await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Categorized",
            amount=Decimal("50"),
            date=date.today(),
            type="debit",
            category_id=test_categories[0].id,
        ),
    )
    txns, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, uncategorized=True
    )
    descs = [t.description for t in txns]
    assert "Uncategorized" in descs
    assert "Categorized" not in descs


@pytest.mark.asyncio
async def test_get_transactions_date_filter(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    from datetime import timedelta

    today = date.today()
    yesterday = today - timedelta(days=1)
    await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Today",
            amount=Decimal("10"),
            date=today,
            type="debit",
        ),
    )
    await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Yesterday",
            amount=Decimal("10"),
            date=yesterday,
            type="debit",
        ),
    )
    txns, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, from_date=today, to_date=today
    )
    descs = [t.description for t in txns]
    assert "Today" in descs
    assert "Yesterday" not in descs


@pytest.mark.asyncio
async def test_get_transactions_exclude_transfers(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    acct2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Sav",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(acct2)
    await session.commit()

    await create_transfer(
        session,
        test_workspace.id,
        test_user.id,
        TransferCreate(
            from_account_id=txn_account.id,
            to_account_id=acct2.id,
            description="Xfer",
            amount=Decimal("100"),
            date=date.today(),
        ),
    )
    await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Regular",
            amount=Decimal("50"),
            date=date.today(),
            type="debit",
        ),
    )
    txns, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, exclude_transfers=True
    )
    descs = [t.description for t in txns]
    assert "Regular" in descs


@pytest.mark.asyncio
async def test_get_transactions_skip_pagination(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    for i in range(5):
        await create_transaction(
            session,
            test_workspace.id,
            test_user.id,
            TransactionCreate(
                account_id=txn_account.id,
                description=f"Txn{i}",
                amount=Decimal("10"),
                date=date.today(),
                type="debit",
            ),
        )
    txns, total, _ = await get_transactions(
        session, test_workspace.id, test_user.id, skip_pagination=True, limit=2
    )
    assert len(txns) == total


# ---------------------------------------------------------------------------
# update_transaction — FX and cascade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["manual", "sync"])
async def test_update_transaction_fx_override(
    session: AsyncSession, test_user, test_workspace, txn_account, source
):
    txn = await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="FX Test",
            amount=Decimal("100"),
            date=date.today(),
            type="debit",
        ),
    )
    txn.source = source
    await session.commit()
    data = TransactionUpdate(
        currency=txn.currency,
        amount_primary=Decimal("500"),
        fx_rate_used=Decimal("5"),
    )
    updated = await update_transaction(session, txn.id, test_workspace.id, test_user.id, data)

    assert updated is not None
    assert updated.amount_primary == Decimal("500")
    assert updated.fx_rate_used == Decimal("5")


@pytest.mark.asyncio
async def test_update_transaction_restamp_on_amount_change(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn = await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Restamp",
            amount=Decimal("100"),
            date=date.today(),
            type="debit",
        ),
    )
    data = TransactionUpdate(amount=Decimal("200"))
    updated = await update_transaction(session, txn.id, test_workspace.id, test_user.id, data)

    assert updated is not None
    assert updated.amount == Decimal("200")


@pytest.mark.asyncio
async def test_pending_to_posted_restamps_only_when_fx_is_missing(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=txn_account.id,
        description="Pending USD",
        amount=Decimal("10"),
        currency="USD",
        date=date.today(),
        type="credit",
        source="manual",
        status="pending",
        amount_primary=None,
        fx_rate_used=None,
    )
    session.add(txn)
    await session.commit()

    with patch(
        "app.services.transaction_service.stamp_primary_amount",
        new=AsyncMock(),
    ) as restamp:
        await update_transaction(
            session,
            txn.id,
            test_workspace.id,
            test_user.id,
            TransactionUpdate(status="posted"),
        )

    restamp.assert_awaited_once()


@pytest.mark.asyncio
async def test_pending_to_posted_preserves_valid_fx_stamp(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    txn = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=txn_account.id,
        description="Pending USD stamped",
        amount=Decimal("10"),
        currency="USD",
        date=date.today(),
        type="credit",
        source="manual",
        status="pending",
        amount_primary=Decimal("51.75"),
        fx_rate_used=Decimal("5.175"),
    )
    session.add(txn)
    await session.commit()

    with patch(
        "app.services.transaction_service.stamp_primary_amount",
        new=AsyncMock(),
    ) as restamp:
        await update_transaction(
            session,
            txn.id,
            test_workspace.id,
            test_user.id,
            TransactionUpdate(status="posted"),
        )

    restamp.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_transfer_cascades(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    acct2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="CascSav",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(acct2)
    await session.commit()

    debit_tx, credit_tx = await create_transfer(
        session,
        test_workspace.id,
        test_user.id,
        TransferCreate(
            from_account_id=txn_account.id,
            to_account_id=acct2.id,
            description="Cascade Xfer",
            amount=Decimal("200"),
            date=date.today(),
        ),
    )
    credit_tx.description = "Custom paired description"
    credit_tx.original_description = "Paired bank description"
    credit_tx.description_is_rule_managed = True
    await session.commit()

    unchanged = await update_transaction(
        session,
        debit_tx.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Cascade Xfer", notes="#reviewed"),
    )
    assert unchanged is not None
    paired = await get_transaction(session, credit_tx.id, test_workspace.id)
    assert paired is not None
    assert paired.description == "Custom paired description"
    assert paired.description_is_rule_managed is True

    data = TransactionUpdate(description="Updated Xfer")
    updated = await update_transaction(session, debit_tx.id, test_workspace.id, test_user.id, data)

    assert updated is not None
    assert updated.description == "Updated Xfer"

    paired = await get_transaction(session, credit_tx.id, test_workspace.id)

    assert paired is not None
    assert paired.description == "Updated Xfer"
    assert paired.description_is_rule_managed is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_amount", "new_date", "paired_currency"),
    [
        (Decimal("999.99"), None, "BRL"),
        (None, date(2025, 3, 10), "BRL"),
        (Decimal("999.99"), date(2025, 3, 10), "BRL"),
        (Decimal("999.99"), date(2025, 3, 10), "USD"),
    ],
)
async def test_update_transfer_preserves_synced_counterpart_amount_and_date(
    session: AsyncSession,
    test_user,
    test_workspace,
    txn_account,
    new_amount,
    new_date,
    paired_currency,
):
    manual, synced = await _create_mixed_source_pair(
        session, test_user, test_workspace, txn_account,
        synced_currency=paired_currency,
    )

    protected = (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
    )
    payload = {}
    if new_amount is not None:
        payload["amount"] = new_amount
    if new_date is not None:
        payload["date"] = new_date

    await update_transaction(
        session,
        manual.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(**payload),
    )
    await session.refresh(manual)
    await session.refresh(synced)

    if new_amount is not None:
        assert manual.amount == new_amount
    if new_date is not None:
        assert manual.date == new_date
    assert (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
    ) == protected


async def _create_mixed_source_pair(
    session: AsyncSession,
    test_user,
    test_workspace,
    account: Account,
    *,
    synced_currency: str = "BRL",
) -> tuple[Transaction, Transaction]:
    paired_account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name=f"Mixed pair {uuid.uuid4()}",
        type="checking",
        balance=Decimal("0"),
        currency=synced_currency,
    )
    pair_id = uuid.uuid4()
    manual = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Manual transfer",
        amount=Decimal("200"),
        currency="BRL",
        date=date(2025, 1, 15),
        effective_date=date(2025, 1, 15),
        type="debit",
        source="manual",
        transfer_pair_id=pair_id,
    )
    synced = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=paired_account.id,
        description="Provider transfer",
        original_description="Provider original",
        amount=Decimal("123.45"),
        currency=synced_currency,
        date=date(2025, 1, 15),
        effective_date=date(2025, 2, 20),
        type="credit",
        source="sync",
        transfer_pair_id=pair_id,
        amount_primary=Decimal("678.90"),
        fx_rate_used=Decimal("5.5"),
    )
    session.add_all([paired_account, manual, synced])
    await session.commit()
    return manual, synced


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("apply_category", "clear_category"),
    [(False, False), (True, False), (True, True)],
)
async def test_update_transfer_propagates_metadata_without_changing_synced_values(
    session: AsyncSession,
    test_user,
    test_workspace,
    txn_account,
    test_categories,
    apply_category,
    clear_category,
):
    manual, synced = await _create_mixed_source_pair(
        session, test_user, test_workspace, txn_account
    )
    manual.category_id = test_categories[1].id
    synced.category_id = test_categories[0].id
    await session.commit()
    protected = (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
    )
    category_id = None if clear_category else test_categories[2].id

    await update_transaction(
        session,
        manual.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(
            description="Renamed transfer",
            notes="Shared note",
            category_id=category_id,
            apply_to_transfer_pair=apply_category,
        ),
    )
    await session.refresh(synced)

    assert synced.description == "Renamed transfer"
    assert synced.original_description == "Provider original"
    assert synced.notes == "Shared note"
    assert synced.category_id == (
        category_id if apply_category else test_categories[0].id
    )
    assert (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
    ) == protected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"amount": Decimal("999.99")},
        {"date": date(2025, 3, 10)},
        {"amount": Decimal("999.99"), "date": date(2025, 3, 10)},
        # A null amount or date is refused by the schema itself now.
    ],
)
async def test_update_synced_transaction_rejects_provider_fields_before_metadata(
    session: AsyncSession,
    test_user,
    test_workspace,
    txn_account,
    payload,
):
    manual, synced = await _create_mixed_source_pair(
        session, test_user, test_workspace, txn_account
    )
    original = (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
        synced.description,
    )

    with pytest.raises(
        ValueError, match="Cannot change amount or date on a synchronized transaction"
    ):
        await update_transaction(
            session,
            synced.id,
            test_workspace.id,
            test_user.id,
            TransactionUpdate(description="Must not land", **payload),
        )

    assert (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
        synced.description,
    ) == original
    await session.refresh(synced)
    await session.refresh(manual)
    assert synced.description == "Provider transfer"
    assert manual.amount == Decimal("200")
    assert manual.date == date(2025, 1, 15)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"amount": Decimal("123.45"), "date": date(2025, 1, 15)},
        {"currency": "USD"},
        {
            "amount": Decimal("123.45"),
            "currency": "USD",
            "date": date(2025, 1, 15),
        },
    ],
    ids=["amount-date", "currency-only", "full-form"],
)
async def test_equal_synced_provider_fields_are_idempotent(
    session: AsyncSession,
    test_user,
    test_workspace,
    txn_account,
    payload,
):
    manual, synced = await _create_mixed_source_pair(
        session, test_user, test_workspace, txn_account, synced_currency="USD"
    )
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="BRL",
            date=synced.date,
            rate=Decimal("6"),
            source="test",
        )
    )
    await session.commit()
    protected = (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
    )

    await update_transaction(
        session,
        synced.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(notes="Reviewed", **payload),
    )
    await session.refresh(synced)
    await session.refresh(manual)

    assert synced.notes == "Reviewed"
    assert manual.notes == "Reviewed"
    assert synced.currency == "USD"
    assert (
        synced.amount,
        synced.date,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
    ) == protected
    assert manual.amount == Decimal("200")
    assert manual.date == date(2025, 1, 15)


@pytest.mark.asyncio
async def test_update_synced_transaction_changed_currency_restamps_fx(
    session: AsyncSession,
    test_user,
    test_workspace,
    txn_account,
):
    _, synced = await _create_mixed_source_pair(
        session, test_user, test_workspace, txn_account, synced_currency="USD"
    )
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    await session.commit()

    await update_transaction(
        session,
        synced.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(currency="BRL"),
    )
    await session.refresh(synced)

    assert synced.currency == "BRL"
    assert synced.amount == Decimal("123.45")
    assert synced.amount_primary == Decimal("123.45")
    assert synced.fx_rate_used == Decimal("1")


@pytest.mark.asyncio
async def test_update_transfer_date_restamps_manual_counterpart_fx(
    session: AsyncSession,
    test_user,
    test_workspace,
    txn_account,
):
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    paired_account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="USD checking",
        type="checking",
        balance=Decimal("0"),
        currency="USD",
    )
    pair_id = uuid.uuid4()
    anchor = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=txn_account.id,
        description="BRL transfer",
        amount=Decimal("50"),
        currency="BRL",
        date=date(2025, 1, 15),
        effective_date=date(2025, 1, 15),
        type="debit",
        source="manual",
        transfer_pair_id=pair_id,
    )
    counterpart = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=paired_account.id,
        description="USD transfer",
        amount=Decimal("10"),
        currency="USD",
        date=date(2025, 1, 15),
        effective_date=date(2025, 1, 15),
        type="credit",
        source="manual",
        transfer_pair_id=pair_id,
        amount_primary=Decimal("50"),
        fx_rate_used=Decimal("5"),
    )
    session.add_all(
        [
            paired_account,
            anchor,
            counterpart,
            FxRate(
                base_currency="USD",
                quote_currency="BRL",
                date=date(2025, 1, 15),
                rate=Decimal("5"),
                source="test",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="BRL",
                date=date(2025, 3, 10),
                rate=Decimal("6"),
                source="test",
            ),
        ]
    )
    await session.commit()

    await update_transaction(
        session,
        anchor.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(date=date(2025, 3, 10)),
    )
    await session.refresh(counterpart)

    assert counterpart.amount == Decimal("10")
    assert counterpart.amount_primary == Decimal("60")
    assert counterpart.fx_rate_used == Decimal("6")
    assert counterpart.date == date(2025, 3, 10)
    assert counterpart.effective_date == date(2025, 3, 10)


# ---------------------------------------------------------------------------
# delete_transaction — transfer cascade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_transfer_cascades(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    acct2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="DelSav",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(acct2)
    await session.commit()

    debit_tx, credit_tx = await create_transfer(
        session,
        test_workspace.id,
        test_user.id,
        TransferCreate(
            from_account_id=txn_account.id,
            to_account_id=acct2.id,
            description="Del Xfer",
            amount=Decimal("300"),
            date=date.today(),
        ),
    )
    assert await delete_transaction(session, debit_tx.id, test_workspace.id) is True
    assert await get_transaction(session, credit_tx.id, test_workspace.id) is None


# ---------------------------------------------------------------------------
# update_transaction — changing account_id (regression for #63)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_transaction_changes_account(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    other_account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="OtherAcc",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(other_account)
    await session.commit()

    txn = await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Move me",
            amount=Decimal("42"),
            date=date.today(),
            type="debit",
        ),
    )

    updated = await update_transaction(
        session,
        txn.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(account_id=other_account.id),
    )
    assert updated is not None
    assert updated.account_id == other_account.id

    # Re-fetch to make sure the change was committed, not just set in memory.
    reloaded = await get_transaction(session, txn.id, test_workspace.id)

    assert reloaded is not None
    assert reloaded.account_id == other_account.id


@pytest.mark.asyncio
async def test_update_transaction_rejects_foreign_account(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    from app.models.user import User
    import bcrypt as _bcrypt

    from app.services.workspace_service import create_personal_workspace_for_user

    other_user = User(
        id=uuid.uuid4(),
        email="other@example.com",
        hashed_password=_bcrypt.hashpw(b"x", _bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(other_user)
    await session.commit()
    other_ws = await create_personal_workspace_for_user(session, other_user)
    await session.commit()
    foreign_account = Account(
        id=uuid.uuid4(),
        user_id=other_user.id,
        workspace_id=other_ws.id,
        name="ForeignAcc",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(foreign_account)
    await session.commit()

    txn = await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            account_id=txn_account.id,
            description="Stay put",
            amount=Decimal("10"),
            date=date.today(),
            type="debit",
        ),
    )

    with pytest.raises(ValueError, match="Account not found"):
        await update_transaction(
            session,
            txn.id,
            test_workspace.id,
            test_user.id,
            TransactionUpdate(account_id=foreign_account.id),
        )


@pytest.mark.asyncio
async def test_update_transfer_rejects_collapsing_accounts(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    acct2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="XferSav",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(acct2)
    await session.commit()

    debit_tx, credit_tx = await create_transfer(
        session,
        test_workspace.id,
        test_user.id,
        TransferCreate(
            from_account_id=txn_account.id,
            to_account_id=acct2.id,
            description="Xfer",
            amount=Decimal("100"),
            date=date.today(),
        ),
    )

    # Moving the debit side to acct2 would put both legs of the transfer
    # in the same account, which is invalid.
    with pytest.raises(ValueError, match="same account"):
        await update_transaction(
            session,
            debit_tx.id,
            test_workspace.id,
            test_user.id,
            TransactionUpdate(account_id=acct2.id),
        )


# ---------------------------------------------------------------------------
# Tag filtering and bulk tag operations (issue #88)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_transactions_filters_tags_with_exact_match(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    """Filtering by `#test` must NOT match `#test2` — exact tag boundaries."""
    txns = [
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=txn_account.id,
            description=desc,
            amount=Decimal("10"),
            date=date(2026, 1, day),
            type="debit",
            source="manual",
            notes=notes,
            created_at=datetime.now(timezone.utc),
        )
        for day, desc, notes in [
            (1, "A", "spent on lunch #test"),
            (2, "B", "#test2 work meal"),
            (3, "C", "#TEST uppercase variant"),
            (4, "D", "no tag here"),
            (5, "E", "#test #hey both"),
        ]
    ]
    session.add_all(txns)
    await session.commit()

    matches, total, _ = await get_transactions(
        session, test_workspace.id, test_user.id, tags=["#test"]
    )
    descriptions = {tx.description for tx in matches}
    assert descriptions == {"A", "C", "E"}
    assert total == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "notes", ["lunch\n#test", "#test\nmore", "a\t#test", "x #test\r\ny"]
)
async def test_get_transactions_finds_a_tag_across_lines(
    session: AsyncSession, test_user, test_workspace, txn_account, notes
):
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=txn_account.id,
        description="A", amount=Decimal("10"), date=date(2026, 1, 1), type="debit",
        source="manual", notes=notes, created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    _, total, _ = await get_transactions(
        session, test_workspace.id, test_user.id, tags=["#test"]
    )
    assert total == 1


@pytest.mark.asyncio
async def test_get_transactions_filters_multiple_tags_with_or(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    """Multiple `tags` are OR-combined: a row matches if it carries ANY
    of the requested tags — issue #88."""
    txns = [
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=txn_account.id,
            description=desc,
            amount=Decimal("10"),
            date=date(2026, 1, day),
            type="debit",
            source="manual",
            notes=notes,
            created_at=datetime.now(timezone.utc),
        )
        for day, desc, notes in [
            (1, "A", "#test only"),
            (2, "B", "#hey only"),
            (3, "C", "#test and #hey together"),
            (4, "D", "#unrelated"),
        ]
    ]
    session.add_all(txns)
    await session.commit()

    matches, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, tags=["#test", "#hey"]
    )
    assert {tx.description for tx in matches} == {"A", "B", "C"}


@pytest.mark.asyncio
async def test_bulk_add_tags_appends_to_each_transaction(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    """bulk_add_tags must add the given tags to each tx, skipping duplicates."""
    t1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="A",
        amount=Decimal("10"),
        date=date.today(),
        type="debit",
        source="manual",
        notes=None,
        created_at=datetime.now(timezone.utc),
    )
    t2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="B",
        amount=Decimal("10"),
        date=date.today(),
        type="debit",
        source="manual",
        notes="existing #work note",
        created_at=datetime.now(timezone.utc),
    )
    t3 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="C",
        amount=Decimal("10"),
        date=date.today(),
        type="debit",
        source="manual",
        notes="#groceries already here",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([t1, t2, t3])
    await session.commit()

    touched = await bulk_add_tags(session, test_workspace.id, [t1.id, t2.id, t3.id], ["#groceries"])
    assert touched == 2  # t3 already has it

    await session.refresh(t1)
    await session.refresh(t2)
    await session.refresh(t3)
    assert t1.notes == "#groceries"
    assert t2.notes == "existing #work note #groceries"
    assert t3.notes == "#groceries already here"


@pytest.mark.asyncio
async def test_bulk_remove_tags_clears_only_exact_matches(
    session: AsyncSession, test_user, test_workspace, txn_account
):
    """Removing `#test` must NOT touch `#test2` — exact match boundary."""
    t1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="A",
        amount=Decimal("10"),
        date=date.today(),
        type="debit",
        source="manual",
        notes="#test #keep",
        created_at=datetime.now(timezone.utc),
    )
    t2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=txn_account.id,
        description="B",
        amount=Decimal("10"),
        date=date.today(),
        type="debit",
        source="manual",
        notes="#test2 untouched",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([t1, t2])
    await session.commit()

    touched = await bulk_remove_tags(session, test_workspace.id, [t1.id, t2.id], ["#test"])
    assert touched == 1

    await session.refresh(t1)
    await session.refresh(t2)
    assert t1.notes == "#keep"
    assert t2.notes == "#test2 untouched"


def test_notes_with_tags_added_normalises_and_skips_present_tags():
    assert notes_with_tags_added(None, ["trip"]) == "#trip"
    assert notes_with_tags_added("lunch #trip", ["#trip", "work", "work"]) == "lunch #trip #work"
    assert notes_with_tags_added("lunch #trip", ["trip", " "]) == "lunch #trip"


def test_notes_with_tags_removed_leaves_none_when_nothing_is_left():
    assert notes_with_tags_removed("#test #test2 keep", ["test"]) == "#test2 keep"
    assert notes_with_tags_removed("#work", ["work"]) is None
    assert notes_with_tags_removed(None, ["work"]) is None


def test_notes_with_tags_removed_leaves_notes_without_the_tag_untouched():
    assert notes_with_tags_removed("First\n\nSecond", ["work"]) == "First\n\nSecond"
    assert notes_with_tags_removed("a  b", ["work"]) == "a  b"


def test_notes_with_tags_removed_keeps_unrelated_line_breaks():
    assert notes_with_tags_removed("Lunch #work\n\nSecond", ["work"]) == "Lunch\n\nSecond"
    assert notes_with_tags_removed("#work Lunch\nSecond", ["work"]) == "Lunch\nSecond"
    assert notes_with_tags_removed("Lunch #work #trip", ["work"]) == "Lunch #trip"
    assert notes_with_tags_removed("Lunch #workshop", ["work"]) == "Lunch #workshop"


def test_notes_with_tags_removed_separates_tags_glued_together():
    assert notes_with_tags_removed("Lunch #work#trip", ["work"]) == "Lunch #trip"
    assert notes_with_tags_removed("Lunch #work#trip", ["trip"]) == "Lunch #work"
    assert notes_with_tags_removed("Lunch #work#trip", ["work", "trip"]) == "Lunch"
    assert notes_with_tags_removed("Lunch #work#trip today", ["trip"]) == "Lunch #work today"
    assert notes_with_tags_removed("Lunch #work#trip today", ["work"]) == "Lunch #trip today"


def test_notes_with_tags_removed_reads_a_long_run_of_spaces_once():
    notes = "a" + " " * 100_000 + "b"
    started = time.perf_counter()
    assert notes_with_tags_removed(notes, ["work"]) == notes
    assert time.perf_counter() - started < 1
