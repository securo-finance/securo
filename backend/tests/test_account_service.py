"""Service-level tests for account_service.

Directly exercises the service functions to ensure full coverage of:
- create_account (with balance, zero balance, credit_card type)
- update_account (rename, balance change, sync opening_balance, bank-connected rejection)
- delete_account (manual, bank-connected rejection, not found)
- close_account / reopen_account
- get_account_summary (manual, bank-connected, credit_card, date range)
- get_account_balance_history
- _account_balance_at / _account_daily_balance_series
"""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.category import Category
from app.models.fx_rate import FxRate
from app.models.goal import Goal
from app.models.import_log import ImportLog
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.schemas.account import AccountCreate, AccountUpdate
import app.services.account_service as account_service
from app.services.account_service import (
    _account_balance_at,
    _provider_to_internal_balance,
    create_account,
    close_account,
    delete_account,
    get_account,
    get_account_balance_history,
    get_account_summary,
    get_accounts,
    get_period_opening_balance,
    keep_balance_as_manual,
    reopen_account,
    serialize_account,
    sync_opening_balance_for_connected_account,
    update_account,
)


FROZEN_TODAY = date(2026, 9, 20)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_account(
    session: AsyncSession, user_id: uuid.UUID,
    name: str = "Test Account", acc_type: str = "checking",
    balance: str = "0.00", currency: str = "BRL",
    connection_id: uuid.UUID | None = None,
    external_id: str | None = None,
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        name=name,
        type=acc_type,
        balance=Decimal(balance),
        currency=currency,
        connection_id=connection_id,
        external_id=external_id,
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


async def _add_txn(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID,
    amount: float, txn_type: str, txn_date: date,
    source: str = "manual", transfer_pair_id: uuid.UUID | None = None,
    status: str = "posted", category_id: uuid.UUID | None = None,
    currency: str = "BRL",
) -> Transaction:
    from datetime import datetime, timezone
    txn = Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        account_id=account_id,
        description=f"Test {txn_type} {amount}",
        amount=Decimal(str(amount)),
        date=txn_date,
        type=txn_type,
        source=source,
        status=status,
        currency=currency,
        transfer_pair_id=transfer_pair_id,
        category_id=category_id,
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()
    await session.refresh(txn)
    return txn


async def _make_category(
    session: AsyncSession, user_id: uuid.UUID,
    treat_as_transfer: bool = False, is_ignored: bool = False,
) -> Category:
    category = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        name="Test Category",
        treat_as_transfer=treat_as_transfer,
        is_ignored=is_ignored,
    )
    session.add(category)
    await session.commit()
    await session.refresh(category)
    return category


# ---------------------------------------------------------------------------
# create_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_account_with_balance(session: AsyncSession, test_user, test_workspace):
    """Creating an account with balance > 0 creates an opening_balance transaction."""
    data = AccountCreate(name="Checking", type="checking", balance=Decimal("1000.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    assert account.name == "Checking"
    assert account.balance == Decimal("1000.00")

    # Verify opening_balance transaction was created
    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one_or_none()
    assert opening is not None
    assert opening.amount == Decimal("1000.00")
    assert opening.type == "credit"


@pytest.mark.asyncio
async def test_create_account_with_negative_balance(session: AsyncSession, test_user, test_workspace):
    """Negative manual opening balance is recorded as a debit."""
    data = AccountCreate(name="Overdrawn", type="checking", balance=Decimal("-250.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.amount == Decimal("250.00")
    assert opening.type == "debit"

    [serialized] = await get_accounts(session, test_workspace.id)
    assert serialized["current_balance"] == -250.0


@pytest.mark.asyncio
async def test_create_credit_card_account_opening_is_debit(session: AsyncSession, test_user, test_workspace):
    """Credit card opening balance is recorded as debit (represents debt)."""
    data = AccountCreate(name="Nubank", type="credit_card", balance=Decimal("500.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.type == "debit"
    assert opening.amount == Decimal("500.00")


@pytest.mark.asyncio
async def test_create_account_zero_balance_no_opening(session: AsyncSession, test_user, test_workspace):
    """Creating an account with zero balance creates no opening transaction."""
    data = AccountCreate(name="Empty", type="checking", balance=Decimal("0.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_create_account_with_balance_date(session: AsyncSession, test_user, test_workspace):
    """Opening transaction uses the provided balance_date."""
    custom_date = date(2025, 1, 15)
    data = AccountCreate(
        name="Dated", type="checking", balance=Decimal("2000.00"),
        currency="BRL", balance_date=custom_date,
    )
    account = await create_account(session, test_workspace.id, test_user.id, data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.date == custom_date


# ---------------------------------------------------------------------------
# update_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_account_name(session: AsyncSession, test_user, test_workspace):
    """Updating account name works for manual accounts."""
    account = await _make_account(session, test_user.id, "Old Name")
    data = AccountUpdate(name="New Name")
    updated = await update_account(session, account.id, test_workspace.id, data)

    assert updated is not None
    assert updated.name == "New Name"


@pytest.mark.asyncio
async def test_update_account_balance_creates_opening(session: AsyncSession, test_user, test_workspace):
    """Updating balance on an account with no opening_balance creates one."""
    account = await _make_account(session, test_user.id, "No Balance", balance="0.00")
    data = AccountUpdate(balance=Decimal("500.00"))
    updated = await update_account(session, account.id, test_workspace.id, data)

    assert updated is not None
    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.amount == Decimal("500.00")
    assert opening.type == "credit"


@pytest.mark.asyncio
async def test_update_account_balance_creates_negative_opening(session: AsyncSession, test_user, test_workspace):
    """Updating a manual account to a negative balance creates a debit opening."""
    account = await _make_account(session, test_user.id, "No Balance", balance="0.00")
    data = AccountUpdate(balance=Decimal("-500.00"))
    updated = await update_account(session, account.id, test_workspace.id, data)

    assert updated is not None
    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.amount == Decimal("500.00")
    assert opening.type == "debit"


@pytest.mark.asyncio
async def test_update_account_balance_updates_existing_opening(session: AsyncSession, test_user, test_workspace):
    """Updating balance when opening_balance exists updates it."""
    data = AccountCreate(name="Update Test", type="checking", balance=Decimal("1000.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    update_data = AccountUpdate(balance=Decimal("2000.00"))
    await update_account(session, account.id, test_workspace.id, update_data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.amount == Decimal("2000.00")


@pytest.mark.asyncio
async def test_update_account_balance_ignores_opening_in_other_currency(
    session: AsyncSession, test_user, test_workspace
):
    """A foreign-currency opening_balance row must not break editing the account.

    A card with a limit shared between a local- and a foreign-currency
    statement carries one opening_balance transaction per currency. Before
    the lookup was scoped by currency, this read with scalar_one_or_none(),
    and a second currency's row made it raise MultipleResultsFound, 500ing
    the request.
    """
    data = AccountCreate(
        name="Shared Limit Card", type="credit_card", balance=Decimal("1000.00"), currency="BRL"
    )
    account = await create_account(session, test_workspace.id, test_user.id, data)

    # The same account's foreign-currency opening, as a shared-limit card
    # carries on its USD-denominated statement.
    foreign_opening = await _add_txn(
        session, test_user.id, account.id, 50, "debit", date.today(),
        source="opening_balance", currency="USD",
    )

    update_data = AccountUpdate(balance=Decimal("2000.00"))
    updated = await update_account(session, account.id, test_workspace.id, update_data)
    assert updated is not None
    assert updated.balance == Decimal("2000.00")

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
            Transaction.currency == "BRL",
        )
    )
    local_opening = result.scalar_one()
    assert local_opening.amount == Decimal("2000.00")

    await session.refresh(foreign_opening)
    assert foreign_opening.amount == Decimal("50.00")


@pytest.mark.asyncio
async def test_update_account_balance_to_zero_removes_opening(session: AsyncSession, test_user, test_workspace):
    """Setting balance to 0 removes the opening_balance transaction."""
    data = AccountCreate(name="Zero Test", type="checking", balance=Decimal("500.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    update_data = AccountUpdate(balance=Decimal("0.00"))
    await update_account(session, account.id, test_workspace.id, update_data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_update_account_balance_with_date(session: AsyncSession, test_user, test_workspace):
    """Updating balance with balance_date updates the opening tx date."""
    data = AccountCreate(name="Date Test", type="checking", balance=Decimal("1000.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    new_date = date(2025, 6, 15)
    update_data = AccountUpdate(balance=Decimal("1500.00"), balance_date=new_date)
    await update_account(session, account.id, test_workspace.id, update_data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.date == new_date
    assert opening.amount == Decimal("1500.00")


@pytest.mark.asyncio
async def test_update_account_balance_date_only_updates_opening(session: AsyncSession, test_user, test_workspace):
    """Updating only balance_date moves the existing opening transaction."""
    data = AccountCreate(name="Date Only Test", type="checking", balance=Decimal("1000.00"), currency="BRL")
    account = await create_account(session, test_workspace.id, test_user.id, data)

    new_date = date(2025, 7, 20)
    update_data = AccountUpdate(balance_date=new_date)
    await update_account(session, account.id, test_workspace.id, update_data)

    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()
    assert opening.date == new_date
    assert opening.amount == Decimal("1000.00")


@pytest.mark.asyncio
async def test_update_bank_connected_raises(session: AsyncSession, test_user, test_workspace, test_connection):
    """Updating a bank-connected account raises ValueError."""
    account = await _make_account(
        session, test_user.id, "Connected",
        connection_id=test_connection.id, external_id="ext-1",
    )
    data = AccountUpdate(name="Hacked")
    with pytest.raises(ValueError, match="bank-connected"):
        await update_account(session, account.id, test_workspace.id, data)


@pytest.mark.asyncio
async def test_update_bank_connected_type_override(
    session: AsyncSession, test_user, test_workspace, test_connection
):
    """The account type can be overridden on a bank-connected account (issue #271)."""
    account = await _make_account(
        session, test_user.id, "mBank Savings", acc_type="checking",
        connection_id=test_connection.id, external_id="ext-type",
    )
    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="savings")
    )
    assert updated is not None
    assert updated.type == "savings"


@pytest.mark.asyncio
async def test_update_bank_connected_type_override_clears_card_metadata(
    session: AsyncSession, test_user, test_workspace, test_connection
):
    """Overriding a connected card to a non-card type drops stale card metadata."""
    account = await _make_account(
        session, test_user.id, "Was a card", acc_type="credit_card",
        connection_id=test_connection.id, external_id="ext-card",
    )
    account.credit_limit = Decimal("5000.00")
    account.statement_close_day = 10
    await session.commit()

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="checking")
    )
    assert updated is not None
    assert updated.type == "checking"
    assert updated.credit_limit is None
    assert updated.statement_close_day is None


@pytest.mark.asyncio
async def test_update_account_not_found(session: AsyncSession, test_user, test_workspace):
    """Updating nonexistent account returns None."""
    data = AccountUpdate(name="Ghost")
    result = await update_account(session, uuid.uuid4(), test_workspace.id, data)
    assert result is None


# ---------------------------------------------------------------------------
# delete_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_manual_account(session: AsyncSession, test_user, test_workspace):
    """Deleting a manual account returns True."""
    account = await _make_account(session, test_user.id, "To Delete")
    result = await delete_account(session, account.id, test_workspace.id)
    assert result is True

    # Verify it's gone
    assert await get_account(session, account.id, test_workspace.id) is None


@pytest.mark.asyncio
async def test_delete_bank_connected_raises(session: AsyncSession, test_user, test_workspace, test_connection):
    """Deleting a bank-connected account raises ValueError."""
    account = await _make_account(
        session, test_user.id, "Connected",
        connection_id=test_connection.id, external_id="ext-del",
    )
    with pytest.raises(ValueError, match="bank-connected"):
        await delete_account(session, account.id, test_workspace.id)


@pytest.mark.asyncio
async def test_delete_account_not_found(session: AsyncSession, test_user, test_workspace):
    """Deleting nonexistent account returns False."""
    result = await delete_account(session, uuid.uuid4(), test_workspace.id)
    assert result is False


@pytest.mark.asyncio
async def test_delete_account_with_import_logs(session: AsyncSession, test_user, test_workspace):
    """Regression (#110): deleting an account with import_logs must succeed and
    cascade-delete the orphaned log rows instead of tripping the FK constraint."""
    from sqlalchemy import select

    account = await _make_account(session, test_user.id, "With Imports")
    log = ImportLog(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        filename="stmt.ofx", format="ofx", transaction_count=3,
    )
    session.add(log)
    await session.commit()
    log_id = log.id

    result = await delete_account(session, account.id, test_workspace.id)
    assert result is True

    assert await get_account(session, account.id, test_workspace.id) is None
    orphan = await session.execute(
        select(ImportLog).where(ImportLog.id == log_id)
    )
    assert orphan.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_delete_account_with_recurring_transactions(session: AsyncSession, test_user, test_workspace):
    """Regression (#110, @stanleyndachi): deleting an account with a recurring
    transaction must succeed; the recurring rows cascade away since a schedule
    without an account can't post."""
    from sqlalchemy import select

    account = await _make_account(session, test_user.id, "With Recurring")
    rec = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        description="Rent", amount=Decimal("1000.00"), currency="BRL",
        type="debit", frequency="monthly",
        start_date=date.today(), next_occurrence=date.today(),
    )
    session.add(rec)
    await session.commit()
    rec_id = rec.id

    result = await delete_account(session, account.id, test_workspace.id)
    assert result is True

    orphan = await session.execute(
        select(RecurringTransaction).where(RecurringTransaction.id == rec_id)
    )
    assert orphan.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_delete_account_with_imported_transactions(session: AsyncSession, test_user, test_workspace):
    """Regression (#110 v2, @ivancarlosti): deleting an account whose transactions
    were imported from a file must succeed. The imported rows reference the
    import_log via transactions.import_id — deleting import_logs first would
    trip transactions_import_id_fkey until that reference is cleared."""
    from sqlalchemy import select

    account = await _make_account(session, test_user.id, "Imported Txns")
    log = ImportLog(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        filename="stmt.ofx", format="ofx", transaction_count=1,
    )
    session.add(log)
    await session.flush()

    tx = await _add_txn(
        session, test_user.id, account.id,
        amount=42.0, txn_type="debit", txn_date=date.today(),
        source="import",
    )
    tx.import_id = log.id
    await session.commit()
    log_id = log.id
    tx_id = tx.id

    result = await delete_account(session, account.id, test_workspace.id)
    assert result is True

    assert await get_account(session, account.id, test_workspace.id) is None

    session.expire_all()
    orphan_log = await session.execute(
        select(ImportLog).where(ImportLog.id == log_id)
    )
    assert orphan_log.scalar_one_or_none() is None
    orphan_tx = await session.execute(
        select(Transaction).where(Transaction.id == tx_id)
    )
    assert orphan_tx.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_delete_account_with_linked_goal(session: AsyncSession, test_user, test_workspace):
    """Regression (#110): deleting an account tracked by a goal must succeed;
    the goal survives with account_id nulled out (progress history is kept)."""
    from sqlalchemy import select

    account = await _make_account(session, test_user.id, "Goal Tracked")
    goal = Goal(
        id=uuid.uuid4(), user_id=test_user.id, name="Emergency fund",
        target_amount=Decimal("10000.00"), current_amount=Decimal("2500.00"),
        currency="BRL", tracking_type="account", account_id=account.id,
    )
    session.add(goal)
    await session.commit()
    goal_id = goal.id

    result = await delete_account(session, account.id, test_workspace.id)
    assert result is True

    session.expire_all()
    surviving = await session.execute(
        select(Goal).where(Goal.id == goal_id)
    )
    kept = surviving.scalar_one()
    assert kept.account_id is None
    assert kept.current_amount == Decimal("2500.00")


# ---------------------------------------------------------------------------
# close_account / reopen_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_account(session: AsyncSession, test_user, test_workspace):
    """Closing a manual account sets is_closed and closed_at."""
    account = await _make_account(session, test_user.id, "To Close")
    closed = await close_account(session, account.id, test_workspace.id)

    assert closed is not None
    assert closed.is_closed is True
    assert closed.closed_at is not None


@pytest.mark.asyncio
async def test_close_bank_connected_keeps_link(session: AsyncSession, test_user, test_workspace, test_connection):
    """Closing a bank-connected account keeps its connection link.

    Sync uses (connection_id, external_id) to find the row; unlinking on close
    caused sync to create a duplicate active account (issue #90). The is_closed
    flag alone is enough to keep sync from touching it.
    """
    account = await _make_account(
        session, test_user.id, "Connected Close",
        connection_id=test_connection.id, external_id="ext-close",
    )
    closed = await close_account(session, account.id, test_workspace.id)

    assert closed is not None
    assert closed.connection_id == test_connection.id
    assert closed.is_closed is True


@pytest.mark.asyncio
async def test_close_already_closed_raises(session: AsyncSession, test_user, test_workspace):
    """Closing an already-closed account raises ValueError."""
    account = await _make_account(session, test_user.id, "Already Closed")
    await close_account(session, account.id, test_workspace.id)

    with pytest.raises(ValueError, match="already closed"):
        await close_account(session, account.id, test_workspace.id)


@pytest.mark.asyncio
async def test_close_not_found(session: AsyncSession, test_user, test_workspace):
    """Closing nonexistent account returns None."""
    result = await close_account(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_reopen_account(session: AsyncSession, test_user, test_workspace):
    """Reopening a closed account clears is_closed and closed_at."""
    account = await _make_account(session, test_user.id, "Reopen Test")
    await close_account(session, account.id, test_workspace.id)

    reopened = await reopen_account(session, account.id, test_workspace.id)
    assert reopened is not None
    assert reopened.is_closed is False
    assert reopened.closed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checkpoint_days_ago", "known_closure", "expected_days_ago"),
    [(5, True, 120), (150, True, 150), (None, True, None), (5, False, None)],
)
async def test_reopen_migrated_connected_account_resets_feed_checkpoint(
    session: AsyncSession, test_account, test_workspace,
    checkpoint_days_ago, known_closure, expected_days_ago,
):
    """Rewind migrated closed feeds without discarding an older checkpoint."""
    assert test_account.connection_id is not None
    assert test_account.external_id is not None
    await close_account(session, test_account.id, test_workspace.id)
    now = datetime.now(timezone.utc)
    test_account.closed_at = now - timedelta(days=120) if known_closure else None
    link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        connection_id=test_account.connection_id,
        external_id=test_account.external_id,
        is_primary_feed=True,
        status="active",
        last_synced_at=(
            now - timedelta(days=checkpoint_days_ago)
            if checkpoint_days_ago is not None else None
        ),
    )
    session.add(link)
    await session.commit()

    reopened = await reopen_account(session, test_account.id, test_workspace.id)
    assert reopened is not None
    await session.refresh(link)
    if expected_days_ago is None:
        assert link.last_synced_at is None
    else:
        assert link.last_synced_at is not None
        assert link.last_synced_at.replace(tzinfo=timezone.utc) == now - timedelta(days=expected_days_ago)
    assert link.is_primary_feed
    assert link.account_id == reopened.id


@pytest.mark.asyncio
async def test_reopen_not_closed_raises(session: AsyncSession, test_user, test_workspace):
    """Reopening a non-closed account raises ValueError."""
    account = await _make_account(session, test_user.id, "Open")
    with pytest.raises(ValueError, match="not closed"):
        await reopen_account(session, account.id, test_workspace.id)


@pytest.mark.asyncio
async def test_reopen_not_found(session: AsyncSession, test_user, test_workspace):
    """Reopening nonexistent account returns None."""
    result = await reopen_account(session, uuid.uuid4(), test_workspace.id)
    assert result is None


# ---------------------------------------------------------------------------
# get_accounts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_accounts_returns_list(session: AsyncSession, test_user, test_workspace):
    """get_accounts returns list with current_balance and previous_balance."""
    account = await _make_account(session, test_user.id, "List Test", balance="1000.00")
    await _add_txn(session, test_user.id, account.id, 1000, "credit", date.today(), source="opening_balance")

    accounts = await get_accounts(session, test_workspace.id)
    assert len(accounts) >= 1
    acc = next(a for a in accounts if a["id"] == account.id)
    assert acc["name"] == "List Test"
    assert "current_balance" in acc
    assert "previous_balance" in acc


@pytest.mark.asyncio
async def test_get_accounts_previous_balance_uses_each_account_currency(
    session: AsyncSession, test_user, test_workspace
):
    """Previous balances convert each transaction with its own account currency."""
    previous_month = date.today().replace(day=1) - timedelta(days=1)
    brl_account = await _make_account(session, test_user.id, "BRL Account", currency="BRL")
    usd_account = await _make_account(session, test_user.id, "USD Account", currency="USD")

    brl_txn = await _add_txn(
        session, test_user.id, brl_account.id, 100, "credit", previous_month
    )
    usd_txn = await _add_txn(
        session, test_user.id, usd_account.id, 20, "credit", previous_month
    )
    usd_txn.currency = "USD"
    brl_txn.amount_primary = Decimal("500.00")
    usd_txn.amount_primary = Decimal("100.00")
    await session.commit()

    accounts = await get_accounts(session, test_workspace.id)
    by_id = {account["id"]: account for account in accounts}

    assert by_id[brl_account.id]["previous_balance"] == pytest.approx(100.0)
    assert by_id[usd_account.id]["previous_balance"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_get_accounts_balance_date_ignores_opening_in_other_currency(
    session: AsyncSession, test_user, test_workspace
):
    """balance_date must come from the account-currency opening, not whichever currency is earliest.

    The subquery aggregated with func.min across every opening_balance row
    for the account regardless of currency, so a foreign-currency opening
    dated earlier than the real one (issue #1204) made the edit form offer
    the wrong date, and saving moved the real opening balance to it.
    """
    today = date.today()
    thirty_days_ago = today - timedelta(days=30)

    data = AccountCreate(
        name="Shared Limit Card", type="credit_card", balance=Decimal("1000.00"),
        currency="BRL", balance_date=today,
    )
    account = await create_account(session, test_workspace.id, test_user.id, data)

    # A much older foreign-currency opening on the same account must not win
    # the func.min(date) aggregate.
    await _add_txn(
        session, test_user.id, account.id, 50, "debit", thirty_days_ago,
        source="opening_balance", currency="USD",
    )

    accounts = await get_accounts(session, test_workspace.id)
    by_id = {acc["id"]: acc for acc in accounts}
    assert by_id[account.id]["balance_date"] == today


@pytest.mark.asyncio
async def test_get_accounts_excludes_closed(session: AsyncSession, test_user, test_workspace):
    """get_accounts excludes closed accounts by default."""
    account = await _make_account(session, test_user.id, "Closed Account")
    await close_account(session, account.id, test_workspace.id)

    accounts = await get_accounts(session, test_workspace.id)
    ids = [a["id"] for a in accounts]
    assert account.id not in ids


@pytest.mark.asyncio
async def test_get_accounts_includes_closed_when_requested(session: AsyncSession, test_user, test_workspace):
    """get_accounts includes closed accounts when include_closed=True."""
    account = await _make_account(session, test_user.id, "Closed Visible")
    await close_account(session, account.id, test_workspace.id)

    accounts = await get_accounts(session, test_workspace.id, include_closed=True)
    ids = [a["id"] for a in accounts]
    assert account.id in ids


@pytest.mark.asyncio
async def test_get_accounts_credit_card_negated_balance(session: AsyncSession, test_user, test_workspace, test_connection):
    """Bank-connected credit_card current_balance is negated."""
    account = await _make_account(
        session, test_user.id, "CC Connected",
        acc_type="credit_card", balance="3000.00",
        connection_id=test_connection.id, external_id="ext-cc",
    )
    accounts = await get_accounts(session, test_workspace.id)
    cc = next(a for a in accounts if a["id"] == account.id)
    # For bank-connected CC: current_balance = -balance
    assert cc["current_balance"] == pytest.approx(-3000.0)


# ---------------------------------------------------------------------------
# get_account_summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_account_summary_manual(session: AsyncSession, test_user, test_workspace):
    """Summary for manual account computes balance from transactions."""
    account = await _make_account(session, test_user.id, "Summary Test")
    today = date.today()

    # Add opening balance and some transactions
    await _add_txn(session, test_user.id, account.id, 5000, "credit", today, source="opening_balance")
    await _add_txn(session, test_user.id, account.id, 200, "debit", today)
    await _add_txn(session, test_user.id, account.id, 100, "credit", today)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["current_balance"] == pytest.approx(4900.0)  # 5000 - 200 + 100
    assert summary["monthly_income"] == pytest.approx(100.0)  # excludes opening_balance
    assert summary["monthly_expenses"] == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_get_account_summary_bank_connected(session: AsyncSession, test_user, test_workspace, test_connection):
    """Summary for bank-connected account uses stored balance."""
    account = await _make_account(
        session, test_user.id, "Connected Summary",
        balance="7500.00",
        connection_id=test_connection.id, external_id="ext-sum",
    )
    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["current_balance"] == pytest.approx(7500.0)


@pytest.mark.asyncio
async def test_get_account_summary_credit_card_bank(session: AsyncSession, test_user, test_workspace, test_connection):
    """Bank-connected credit_card summary negates balance."""
    account = await _make_account(
        session, test_user.id, "CC Bank",
        acc_type="credit_card", balance="2000.00",
        connection_id=test_connection.id, external_id="ext-cc-sum",
    )
    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["current_balance"] == pytest.approx(-2000.0)


@pytest.mark.asyncio
async def test_get_account_summary_with_date_range(session: AsyncSession, test_user, test_workspace):
    """Summary filters income/expenses by date range."""
    account = await _make_account(session, test_user.id, "Date Range Test")
    today = date.today()
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=15)

    await _add_txn(session, test_user.id, account.id, 1000, "credit", last_month)
    await _add_txn(session, test_user.id, account.id, 500, "credit", today)

    # Query only this month
    summary = await get_account_summary(
        session, account.id, test_workspace.id,
        date_from=today.replace(day=1), date_to=today,
    )
    assert summary is not None
    assert summary["monthly_income"] == pytest.approx(500.0)


@pytest.mark.asyncio
async def test_get_account_summary_excludes_transfers(session: AsyncSession, test_user, test_workspace):
    """Summary excludes transfer pair transactions from income/expenses."""
    account = await _make_account(session, test_user.id, "Transfer Exclude")
    today = date.today()
    pair_id = uuid.uuid4()

    await _add_txn(session, test_user.id, account.id, 300, "debit", today, transfer_pair_id=pair_id)
    await _add_txn(session, test_user.id, account.id, 100, "debit", today)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    # Only the non-transfer debit counts
    assert summary["monthly_expenses"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_get_account_summary_not_found(session: AsyncSession, test_user, test_workspace):
    """Summary for nonexistent account returns None."""
    result = await get_account_summary(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_get_account_summary_excludes_pending_non_cc(session: AsyncSession, test_user, test_workspace):
    """Non-CC manual accounts exclude pending from current_balance.

    Mirrors the get_accounts behavior: credit 100 posted + debit 20 pending →
    displayed balance is 100 (pending debit dropped), not 80.
    """
    account = await _make_account(session, test_user.id, "Summary Pending")
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 100, "credit", today)
    await _add_txn(session, test_user.id, account.id, 20, "debit", today, status="pending")

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["current_balance"] == pytest.approx(100.0)
    assert summary["monthly_expenses"] == pytest.approx(0.0)
    assert summary["projected_expenses"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_get_account_summary_keeps_pending_for_credit_card(session: AsyncSession, test_user, test_workspace):
    """A card's balance is the debt owed, and an authorized purchase is
    already owed. Keeping pending out would make the balance disagree with
    the card's own bill total, which includes it."""
    account = await _make_account(session, test_user.id, "Summary CC", acc_type="credit_card")
    today = date.today()
    await _add_txn(
        session, test_user.id, account.id, 100, "credit", today,
        source="opening_balance",
    )
    await _add_txn(session, test_user.id, account.id, 20, "debit", today, status="pending")

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    # 100 opening minus the 20 authorized purchase.
    assert summary["current_balance"] == pytest.approx(80.0)
    # P&L still waits for the charge to settle.
    assert summary["monthly_expenses"] == pytest.approx(0.0)
    assert summary["projected_expenses"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_charge_ignores_transfer_category(session: AsyncSession, test_user, test_workspace):
    """A charge tagged `treat_as_transfer` for budgeting purposes still
    counts toward the bill total: the bank doesn't care how the user
    categorized it later (issue #647)."""
    account = await _make_account(session, test_user.id, "CC Bill Debit", acc_type="credit_card")
    today = date.today()
    transfer_cat = await _make_category(session, test_user.id, treat_as_transfer=True)

    await _add_txn(session, test_user.id, account.id, 100, "debit", today)
    await _add_txn(session, test_user.id, account.id, 300, "debit", today, category_id=transfer_cat.id)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(400.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_pending_charge_with_transfer_category_counts(
    session: AsyncSession, test_user, test_workspace
):
    """The in-progress cycle's projected bill total must also stop
    excluding transfer-tagged charges while they're still pending, not
    just once they post — otherwise the total jumps the moment the charge
    settles."""
    account = await _make_account(session, test_user.id, "CC Bill Pending", acc_type="credit_card")
    today = date.today()
    transfer_cat = await _make_category(session, test_user.id, treat_as_transfer=True)

    await _add_txn(session, test_user.id, account.id, 100, "debit", today)
    await _add_txn(
        session, test_user.id, account.id, 300, "debit", today,
        status="pending", category_id=transfer_cat.id,
    )

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["projected_expenses"] == pytest.approx(400.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_unpaired_payment_credit_still_nets_out(
    session: AsyncSession, test_user, test_workspace
):
    """An unpaired card payment (no matching transfer leg — the paying
    account isn't connected, or the amount doesn't match exactly) is
    normally filed under a transfer-like category. That category tag must
    keep netting it against the bill, or a real repayment would count as
    new debt."""
    account = await _make_account(session, test_user.id, "CC Bill Payment", acc_type="credit_card")
    today = date.today()
    transfer_cat = await _make_category(session, test_user.id, treat_as_transfer=True)

    await _add_txn(session, test_user.id, account.id, 100, "debit", today)
    await _add_txn(session, test_user.id, account.id, 80, "credit", today, category_id=transfer_cat.id)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_nets_paired_payment_when_cycle_starts_flat(
    session: AsyncSession, test_user, test_workspace
):
    """An intermediate payment into the card (the credit leg of a paired
    transfer) nets against the bill total when the window started with no
    prior debt: nothing older exists for the payment to settle, so the
    bank bills the net (issue #668)."""
    account = await _make_account(session, test_user.id, "CC Mid Pay", acc_type="credit_card")
    today = date.today()
    pair_id = uuid.uuid4()

    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    await _add_txn(session, test_user.id, account.id, 100, "credit", today)
    await _add_txn(session, test_user.id, account.id, 400, "credit", today,
                   transfer_pair_id=pair_id)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    # 1000 (charge) - 100 (refund) - 400 (intermediate payment) = 500
    assert summary["monthly_expenses"] == pytest.approx(500.0)
    # the payment is not income; the refund still is
    assert summary["monthly_income"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_nets_only_payment_beyond_prior_debt(
    session: AsyncSession, test_user, test_workspace
):
    """With last cycle's bill still open when the window starts, a payment
    first settles that older debt; only the excess nets this cycle's bill
    total (issue #668)."""
    account = await _make_account(session, test_user.id, "CC Mid Pay Prior", acc_type="credit_card")
    today = date.today()
    last_month = today.replace(day=1) - timedelta(days=1)

    await _add_txn(session, test_user.id, account.id, 800, "debit", last_month)
    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    # 800 pays last cycle's bill, 400 is the intermediate payment.
    await _add_txn(session, test_user.id, account.id, 800, "credit", today,
                   transfer_pair_id=uuid.uuid4())
    await _add_txn(session, test_user.id, account.id, 400, "credit", today,
                   transfer_pair_id=uuid.uuid4())

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(600.0)
    assert summary["projected_expenses"] == pytest.approx(600.0)
    assert summary["monthly_income"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_payment_of_prior_debt_leaves_cycle_total(
    session: AsyncSession, test_user, test_workspace
):
    """Paying only last cycle's bill inside this window does not reduce
    this cycle's bill total (issue #668)."""
    account = await _make_account(session, test_user.id, "CC Prior Only", acc_type="credit_card")
    today = date.today()
    last_month = today.replace(day=1) - timedelta(days=1)

    await _add_txn(session, test_user.id, account.id, 800, "debit", last_month)
    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    await _add_txn(session, test_user.id, account.id, 800, "credit", today,
                   transfer_pair_id=uuid.uuid4())

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(1000.0)
    assert summary["projected_expenses"] == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_get_account_summary_card_carries_credit_left_by_earlier_cycles(
    session: AsyncSession, test_user, test_workspace
):
    """A credit an earlier cycle left on the card comes back as
    `carried_credit`, so the bill total can match the card's balance:
    100 spent and 25 refunded now, 25 left over from last month, owe 50
    (#2345)."""
    account = await _make_account(session, test_user.id, "CC Carried", acc_type="credit_card")
    today = date.today()
    last_month = today.replace(day=1) - timedelta(days=1)

    await _add_txn(session, test_user.id, account.id, 25, "credit", last_month)
    await _add_txn(session, test_user.id, account.id, 100, "debit", today)
    await _add_txn(session, test_user.id, account.id, 25, "credit", today)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["projected_expenses"] == pytest.approx(75.0)
    assert summary["carried_credit"] == pytest.approx(25.0)
    assert summary["projected_expenses"] - summary["carried_credit"] == pytest.approx(
        -summary["current_balance"]
    )


@pytest.mark.asyncio
async def test_get_account_summary_card_carries_no_old_debt(
    session: AsyncSession, test_user, test_workspace
):
    """Older debt is paid on its own bill: it never adds to this one."""
    account = await _make_account(session, test_user.id, "CC Old Debt", acc_type="credit_card")
    today = date.today()
    last_month = today.replace(day=1) - timedelta(days=1)

    await _add_txn(session, test_user.id, account.id, 800, "debit", last_month)
    await _add_txn(session, test_user.id, account.id, 100, "debit", today)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["carried_credit"] == pytest.approx(0.0)
    assert summary["projected_expenses"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_ignores_unconverted_foreign_prior_debt(
    session: AsyncSession, test_user, test_workspace
):
    """A foreign purchase before the window must not read 1:1 as older debt.

    Left at face value it swallows the cycle's payments, so the bill total
    stays inflated while the card balance already ignores the same purchase
    (#1263)."""
    account = await _make_account(
        session, test_user.id, "CC Foreign Prior", acc_type="credit_card"
    )
    today = date.today()
    last_month = today.replace(day=1) - timedelta(days=1)

    await _add_txn(
        session, test_user.id, account.id, 700000, "debit", last_month,
        currency="CLP",
    )
    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    await _add_txn(session, test_user.id, account.id, 400, "credit", today,
                   transfer_pair_id=uuid.uuid4())

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    # No older debt survives conversion, so the whole 400 nets this cycle.
    assert summary["monthly_expenses"] == pytest.approx(600.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_linked_pre_window_payment_is_not_prior_debt(
    session: AsyncSession, test_user, test_workspace
):
    """With a synced bill selected, a paired payment linked to that bill
    but dated before the window already counts as paid on the bill, so it
    must not also cancel the older debt: 100 prior debt and a 100 linked
    payment leave nothing to net against this cycle (issue #668)."""
    from datetime import datetime, timezone
    from app.models.credit_card_bill import CreditCardBill

    account = await _make_account(session, test_user.id, "CC Linked Pay", acc_type="credit_card")
    today = date.today()
    last_month = today.replace(day=1) - timedelta(days=1)
    bill = CreditCardBill(
        user_id=test_user.id, account_id=account.id, external_id="bill-668",
        due_date=today + timedelta(days=10), total_amount=Decimal("1000"),
        currency="BRL", created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(bill)
    await session.commit()

    await _add_txn(session, test_user.id, account.id, 100, "debit", last_month)
    payment = await _add_txn(session, test_user.id, account.id, 100, "credit", last_month,
                             transfer_pair_id=uuid.uuid4())
    charge = await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    payment.bill_id = bill.id
    charge.bill_id = bill.id
    await session.commit()

    summary = await get_account_summary(
        session, account.id, test_workspace.id, bill_id=bill.id,
    )
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(1000.0)
    assert summary["projected_expenses"] == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_nets_paired_payment_with_transfer_category(
    session: AsyncSession, test_user, test_workspace
):
    """A paired payment filed under a transfer-like category still nets
    the bill total: the transfer pair already proves it is a payment, so
    the category tag cannot flip it back into 'not a payment'
    (issue #668)."""
    account = await _make_account(session, test_user.id, "CC Mid Pay Cat", acc_type="credit_card")
    today = date.today()
    pair_id = uuid.uuid4()
    transfer_cat = await _make_category(session, test_user.id, treat_as_transfer=True)

    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    await _add_txn(session, test_user.id, account.id, 400, "credit", today,
                   transfer_pair_id=pair_id, category_id=transfer_cat.id)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(600.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_nets_pending_paired_payment_in_projection(
    session: AsyncSession, test_user, test_workspace
):
    """A payment the user marked pending still nets the projected bill
    total: the projection is the final-bill estimate, and a scheduled
    payment is part of it (issue #668)."""
    account = await _make_account(session, test_user.id, "CC Mid Pay Pending", acc_type="credit_card")
    today = date.today()
    pair_id = uuid.uuid4()

    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    await _add_txn(session, test_user.id, account.id, 400, "credit", today,
                   transfer_pair_id=pair_id, status="pending")

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(1000.0)
    assert summary["projected_expenses"] == pytest.approx(600.0)


@pytest.mark.asyncio
async def test_get_account_summary_bill_excludes_ignored_category_charge(
    session: AsyncSession, test_user, test_workspace
):
    """Unlike `treat_as_transfer`, a category the user explicitly marked
    `is_ignored` is a direct "don't count this" — those rows still render
    with an ignored badge elsewhere, so they should keep shrinking the
    bill total too."""
    account = await _make_account(session, test_user.id, "CC Bill Ignored", acc_type="credit_card")
    today = date.today()
    ignored_cat = await _make_category(session, test_user.id, is_ignored=True)

    await _add_txn(session, test_user.id, account.id, 100, "debit", today)
    await _add_txn(session, test_user.id, account.id, 50, "debit", today, category_id=ignored_cat.id)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["monthly_expenses"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_get_account_summary_opening_balance_connected_excludes_period_pending(
    session, test_user, test_workspace, test_connection, monkeypatch
):
    """Connected non-CC opening balance backs out period pending so the
    frontend walk (opening + displayed period rows) does not double count them.

    Provider balance 780 = posted 500 (last month) + posted 300 + pending −20
    (this month). opening_balance must be 500 (= posted before period), not
    480 (= 780 − posted-in-period, which would leave pending counted twice).
    """
    account = await _make_account(
        session, test_user.id, "Conn Opening", balance="780.00",
        connection_id=test_connection.id,
    )
    monkeypatch.setattr(account_service, "app_today", lambda: FROZEN_TODAY)
    today = FROZEN_TODAY
    month_start = today.replace(day=1)
    prev_month = (month_start - timedelta(days=1)).replace(day=1)
    await _add_txn(session, test_user.id, account.id, 500, "credit", prev_month + timedelta(days=5))
    await _add_txn(
        session, test_user.id, account.id, 300, "credit",
        # Clamped like the pending row below: on the 1st of the month this
        # would otherwise land in the future, fall outside the period the
        # summary backs out, and leave the provider snapshot counting it.
        min(month_start + timedelta(days=2), today),
    )
    pending_day = min(month_start + timedelta(days=4), today)
    await _add_txn(session, test_user.id, account.id, 20, "debit", pending_day, status="pending")

    summary = await get_account_summary(
        session, account.id, test_workspace.id,
        date_from=month_start, date_to=today,
    )
    assert summary is not None
    assert summary["current_balance"] == pytest.approx(780.0)
    assert summary["opening_balance"] == pytest.approx(500.0)


@pytest.mark.asyncio
async def test_get_account_summary_connected_keeps_recurring_pending_in_the_walk(
    session, test_user, test_workspace, test_connection, monkeypatch
):
    """A recurring placeholder still moves the projected balance on a
    connected account.

    The provider's 780 covers only what it reported, so backing the
    placeholder out of the opening balance would cancel it against the walk
    that re-applies it: the charge would sit in the forecast totals while the
    projected balance ignored it.
    """
    account = await _make_account(
        session, test_user.id, "Conn Recurring", balance="780.00",
        connection_id=test_connection.id,
    )
    monkeypatch.setattr(account_service, "app_today", lambda: FROZEN_TODAY)
    today = FROZEN_TODAY
    month_start = today.replace(day=1)
    prev_month = (month_start - timedelta(days=1)).replace(day=1)
    await _add_txn(session, test_user.id, account.id, 500, "credit", prev_month + timedelta(days=5))
    await _add_txn(
        session, test_user.id, account.id, 300, "credit",
        # Clamped like the pending row below: on the 1st of the month this
        # would otherwise land in the future, fall outside the period the
        # summary backs out, and leave the provider snapshot counting it.
        min(month_start + timedelta(days=2), today),
    )
    await _add_txn(
        session, test_user.id, account.id, 20, "debit",
        min(month_start + timedelta(days=4), today),
        source="recurring", status="pending",
    )

    summary = await get_account_summary(
        session, account.id, test_workspace.id,
        date_from=month_start, date_to=today,
    )
    assert summary is not None
    # The provider snapshot is untouched.
    assert summary["current_balance"] == pytest.approx(780.0)
    # 780 − 300 posted in period, with the placeholder left in so the frontend
    # walk lands on 760 rather than back on 780.
    assert summary["opening_balance"] == pytest.approx(480.0)
    assert summary["monthly_expenses"] == pytest.approx(0.0)
    assert summary["projected_expenses"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_get_account_summary_connected_excludes_future_rows_from_opening_balance(
    session, test_user, test_workspace, test_connection, monkeypatch
):
    """Future-dated rows remain projections and do not shift today's opening."""
    account = await _make_account(
        session, test_user.id, "Conn Future Rows", balance="780.00",
        connection_id=test_connection.id,
    )
    monkeypatch.setattr(account_service, "app_today", lambda: FROZEN_TODAY)
    today = FROZEN_TODAY
    month_start = today.replace(day=1)
    prev_month = (month_start - timedelta(days=1)).replace(day=1)
    await _add_txn(session, test_user.id, account.id, 500, "credit", prev_month + timedelta(days=5))
    await _add_txn(
        session, test_user.id, account.id, 300, "credit",
        # Clamped like the pending row below: on the 1st of the month this
        # would otherwise land in the future, fall outside the period the
        # summary backs out, and leave the provider snapshot counting it.
        min(month_start + timedelta(days=2), today),
    )
    await _add_txn(
        session, test_user.id, account.id, 20, "debit",
        min(month_start + timedelta(days=4), today), status="pending",
    )
    await _add_txn(
        session, test_user.id, account.id, 1000, "credit",
        today + timedelta(days=10),
    )

    summary = await get_account_summary(
        session, account.id, test_workspace.id,
        date_from=month_start, date_to=today,
    )

    assert summary is not None
    assert summary["opening_balance"] == pytest.approx(500.0)


@pytest.mark.asyncio
async def test_sync_opening_balance_ignores_future_and_ignored_rows(
    session, test_user, test_workspace, test_connection
):
    """Provider reconciliation uses only active rows dated through today."""
    account = await _make_account(
        session, test_user.id, "Sync Future Rows", balance="600.00",
        connection_id=test_connection.id,
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 500, "credit", today - timedelta(days=5))
    await _add_txn(session, test_user.id, account.id, 1000, "credit", today + timedelta(days=10))
    ignored = await _add_txn(session, test_user.id, account.id, 75, "debit", today - timedelta(days=2))
    ignored.is_ignored = True
    await session.commit()

    await sync_opening_balance_for_connected_account(session, account)
    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()

    assert opening.type == "credit"
    assert opening.amount == Decimal("100.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("balance", "expected"),
    [("600.00", Decimal("100.00")), ("500.00", None)],
    ids=["keeps-newest", "drops-all-when-balanced"],
)
async def test_sync_opening_balance_tolerates_duplicate_openings(
    session, test_user, test_workspace, test_connection, balance, expected
):
    """Two synthetic openings on one account must not break the sync (#1317)."""
    from datetime import datetime, timezone
    from sqlalchemy import select

    account = await _make_account(
        session, test_user.id, "Duplicate Openings", balance=balance,
        connection_id=test_connection.id,
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 500, "credit", today - timedelta(days=5))
    older = await _add_txn(
        session, test_user.id, account.id, 40, "credit", today - timedelta(days=30),
        source="opening_balance",
    )
    newer = await _add_txn(
        session, test_user.id, account.id, 70, "debit", today - timedelta(days=6),
        source="opening_balance",
    )
    older.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    newer.created_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    await session.commit()

    await sync_opening_balance_for_connected_account(session, account)
    await session.commit()

    openings = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )).scalars().all()

    if expected is None:
        assert openings == []
    else:
        assert [(o.id, o.type, o.amount) for o in openings] == [(newer.id, "credit", expected)]


@pytest.mark.asyncio
async def test_sync_opening_balance_ignores_other_currency_opening(
    session, test_user, test_workspace, test_connection
):
    """A foreign-currency opening_balance row must survive the sync untouched.

    The dedup step treated every opening_balance row on the account as a
    duplicate of the one being reconciled, regardless of currency, and the
    kept row had its amount, type and currency overwritten. A shared-limit
    card's foreign-currency opening is a second, legitimate row, not a
    duplicate: it must be left alone while the account-currency opening
    still reconciles normally.

    And surviving is not enough: once the row stays, the account's rows
    have to keep summing to the provider balance.
    """
    account = await _make_account(
        session, test_user.id, "Shared Limit Card", acc_type="credit_card", balance="600.00",
        connection_id=test_connection.id,
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 500, "credit", today - timedelta(days=5))
    foreign_opening = await _add_txn(
        session, test_user.id, account.id, 50, "debit", today - timedelta(days=30),
        source="opening_balance", currency="USD",
    )
    # 50 USD charged as 250 on a card kept in BRL. Without `amount_account`
    # a foreign row counts as zero (#353) and nothing below would move.
    foreign_opening.amount_account = Decimal("250.00")
    await session.commit()

    await sync_opening_balance_for_connected_account(session, account)
    await session.commit()

    from sqlalchemy import func, select

    from app.services._query_filters import signed_amount_expr

    # A card stores positive debt, so the ledger has to reconcile to -600.
    # Leaving the USD opening out of the offset left this at -850.
    total = (await session.execute(
        select(func.coalesce(func.sum(signed_amount_expr(account.currency)), 0)).where(
            Transaction.account_id == account.id,
        )
    )).scalar_one()
    assert Decimal(str(total)) == Decimal("-600.00")

    local_opening = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
            Transaction.currency == "BRL",
        )
    )).scalar_one()
    # The other rows add up to 250 (the 500 credit less the 250 the USD
    # opening is worth here), which leaves an offset of -850.
    assert local_opening.amount == Decimal("850.00")
    assert local_opening.type == "debit"

    await session.refresh(foreign_opening)
    assert foreign_opening.amount == Decimal("50.00")
    assert foreign_opening.currency == "USD"
    assert foreign_opening.type == "debit"


@pytest.mark.asyncio
@pytest.mark.parametrize("left_out_by", ["row", "category"])
async def test_keep_balance_as_manual_counts_an_ignored_opening_again(
    session, test_user, test_workspace, test_connection, left_out_by
):
    """An ignored opening is left out of a manual balance, so the offset has to bring it back.

    It stays the account's only opening: editing the account expects one.
    """
    account = await _make_account(
        session, test_user.id, "Checking", balance="500.00", connection_id=test_connection.id
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 12.34, "credit", today - timedelta(days=5))
    opening = await _add_txn(
        session, test_user.id, account.id, 487.66, "credit", today - timedelta(days=6), source="opening_balance"
    )
    if left_out_by == "row":
        opening.is_ignored = True
    else:
        ignored = Category(
            user_id=test_user.id, workspace_id=account.workspace_id, name="Left out", is_ignored=True
        )
        session.add(ignored)
        await session.flush()
        opening.category_id = ignored.id
    account.connection_id = None
    await session.commit()

    await keep_balance_as_manual(session, account, Decimal("500.00"))
    await session.commit()

    summary = await get_account_summary(session, account.id, account.workspace_id)
    assert summary is not None
    assert Decimal(str(summary["current_balance"])) == Decimal("500.00")
    await update_account(session, account.id, account.workspace_id, AccountUpdate(balance=Decimal("600.00")))


@pytest.mark.asyncio
async def test_keep_balance_as_manual_converts_the_new_opening_amount(
    session, test_user, test_workspace, test_connection
):
    """Reports read the converted amount, so it can't stay the one of the old opening."""
    assert test_user.primary_currency == "BRL"
    day = date.today() - timedelta(days=6)
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=day, rate=Decimal("5"), source="test"))
    account = await _make_account(
        session, test_user.id, "Dollars", balance="500.00", currency="USD", connection_id=test_connection.id
    )
    opening = await _add_txn(
        session, test_user.id, account.id, 100, "credit", day, source="opening_balance", currency="USD"
    )
    opening.amount_primary, opening.fx_rate_used = Decimal("500.00"), Decimal("5")
    account.connection_id = None
    await session.commit()

    await keep_balance_as_manual(session, account, Decimal("500.00"))
    await session.commit()

    await session.refresh(opening)
    assert (opening.amount, opening.amount_primary) == (Decimal("500.00"), Decimal("2500.00"))


@pytest.mark.asyncio
async def test_keep_balance_as_manual_converts_an_opening_moved_out_of_the_future(
    session, test_user, test_workspace, test_connection
):
    """The date picks the rate, so a moved opening converts again even when its amount stays."""
    assert test_user.primary_currency == "BRL"
    oldest = date.today() - timedelta(days=5)
    opening_day = oldest - timedelta(days=1)
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=opening_day, rate=Decimal("6.1"), source="test"))
    account = await _make_account(
        session, test_user.id, "Dollars", balance="500.00", currency="USD", connection_id=test_connection.id
    )
    await _add_txn(session, test_user.id, account.id, 70, "credit", oldest, currency="USD")
    opening = await _add_txn(
        session, test_user.id, account.id, 430, "credit", date.today() + timedelta(days=10),
        source="opening_balance", currency="USD",
    )
    opening.amount_primary, opening.fx_rate_used = Decimal("2150.00"), Decimal("5")
    account.connection_id = None
    await session.commit()

    await keep_balance_as_manual(session, account, Decimal("500.00"))
    await session.commit()

    await session.refresh(opening)
    assert (opening.date, opening.amount) == (opening_day, Decimal("430.00"))
    assert opening.amount_primary == Decimal("2623.00")


@pytest.mark.asyncio
async def test_keep_balance_as_manual_offsets_the_account_currency_opening(
    session, test_user, test_workspace, test_connection
):
    """Unlinking has to put the offset in the opening held in the account's currency.

    The lookup took any opening_balance row on the account, so with a
    foreign-currency opening alive it could rewrite that one instead. Its
    `amount_account` keeps the old value, so the offset never reaches the
    ledger and the account goes on showing the balance it had while synced.
    """
    account = await _make_account(
        session, test_user.id, "Shared Limit Card", acc_type="credit_card", balance="600.00",
        connection_id=test_connection.id,
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 500, "credit", today - timedelta(days=5))
    foreign_opening = await _add_txn(
        session, test_user.id, account.id, 50, "debit", today - timedelta(days=30),
        source="opening_balance", currency="USD",
    )
    foreign_opening.amount_account = Decimal("250.00")
    await session.commit()

    await sync_opening_balance_for_connected_account(session, account)
    await session.commit()

    # `unlink_connection` makes the account manual before asking it to keep
    # what it showed, which is where the 50 of debt the ledger does not have
    # comes from: the provider counted a charge the ledger still calls pending.
    account.connection_id = None
    await keep_balance_as_manual(session, account, Decimal("-650.00"))
    await session.commit()

    summary = await get_account_summary(session, account.id, account.workspace_id)
    assert summary is not None
    assert Decimal(str(summary["current_balance"])) == Decimal("-650.00")

    from sqlalchemy import select

    local_opening = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
            Transaction.currency == "BRL",
        )
    )).scalar_one()
    assert local_opening.amount == Decimal("900.00")
    assert local_opening.type == "debit"

    await session.refresh(foreign_opening)
    assert foreign_opening.amount == Decimal("50.00")
    assert foreign_opening.currency == "USD"
    assert foreign_opening.type == "debit"


@pytest.mark.asyncio
async def test_update_account_matches_opening_currency_case_insensitively(
    session, test_user, test_workspace
):
    """The account and its opening may name one currency in two cases.

    A sync stores the provider's code as it comes, so an account can be
    held as `brl` while its opening says `BRL`. Matching the two exactly
    would miss the opening here and write a second one, leaving the
    account with two and its balance counting both.
    """
    account = await _make_account(
        session, test_user.id, "Lowercase Currency", balance="100.00", currency="brl",
    )
    opening = await _add_txn(
        session, test_user.id, account.id, 100, "credit", date.today() - timedelta(days=30),
        source="opening_balance", currency="BRL",
    )

    from sqlalchemy import select

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(balance=Decimal("250.00"))
    )
    assert updated is not None

    openings = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )).scalars().all()
    assert len(openings) == 1
    assert openings[0].id == opening.id
    assert openings[0].amount == Decimal("250.00")


@pytest.mark.asyncio
async def test_sync_opening_balance_ignores_unconverted_foreign_rows(
    session, test_user, test_workspace, test_connection
):
    """A foreign row with no amount_primary must not be counted 1:1."""
    account = await _make_account(
        session, test_user.id, "Wise BRL", balance="1.02",
        connection_id=test_connection.id,
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 100, "credit", today - timedelta(days=1))
    await _add_txn(
        session, test_user.id, account.id, 700000, "credit", today,
        currency="CLP",
    )

    await sync_opening_balance_for_connected_account(session, account)
    from sqlalchemy import select
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
        )
    )
    opening = result.scalar_one()

    assert opening.type == "debit"
    assert opening.amount == Decimal("98.98")


@pytest.mark.asyncio
async def test_account_balance_ignores_unconverted_foreign_rows(
    session: AsyncSession, test_user, test_workspace
):
    """Net worth history must not read 700,000 CLP as 700,000 BRL."""
    account = await _make_account(session, test_user.id, "Wise BRL History", currency="BRL")
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 100, "credit", today - timedelta(days=1))
    await _add_txn(
        session, test_user.id, account.id, 700000, "credit", today,
        currency="CLP",
    )

    balance = await _account_balance_at(session, account.id, today, "BRL")
    assert balance == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_balance_counts_a_same_currency_row_stored_with_other_case(
    session: AsyncSession, test_user, test_workspace
):
    """A code that differs only by case still names the account's currency.

    The account schema stores the code as sent, while the transaction schema
    upper-cases it, so a ``brl`` account meets a ``BRL`` row. Comparing the
    codes literally would drop the row as an unconverted foreign one and
    report zero instead of the amount (#1263)."""
    account = await _make_account(
        session, test_user.id, "Lowercase BRL", currency="brl"
    )
    today = date.today()
    await _add_txn(
        session, test_user.id, account.id, 100, "credit", today, currency="BRL"
    )

    accounts = await get_accounts(session, test_workspace.id)
    listed = next(a for a in accounts if a["id"] == account.id)
    assert listed["current_balance"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_manual_account_reports_the_balance_its_history_ends_on(
    session: AsyncSession, test_user, test_workspace
):
    """An unconverted foreign row stays out of the balance and the history (#1263)."""
    account = await _make_account(session, test_user.id, "Manual BRL", currency="BRL")
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 100, "credit", today - timedelta(days=2))
    await _add_txn(
        session, test_user.id, account.id, 700000, "credit", today - timedelta(days=1),
        currency="CLP",
    )

    accounts = await get_accounts(session, test_workspace.id)
    listed = next(a for a in accounts if a["id"] == account.id)
    assert listed["current_balance"] == pytest.approx(100.0)

    summary = await get_account_summary(session, account.id, test_workspace.id)
    assert summary is not None
    assert summary["current_balance"] == pytest.approx(100.0)

    history = await get_account_balance_history(
        session, account.id, test_workspace.id,
        date_from=today - timedelta(days=3), date_to=today,
    )
    assert history is not None
    assert history[-1]["balance"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_period_opening_balance_ignores_unconverted_foreign_rows(
    session: AsyncSession, test_user, test_workspace
):
    """The running-balance seed must agree with the rows the walk applies (#1263)."""
    account = await _make_account(session, test_user.id, "Manual BRL Opening", currency="BRL")
    today = date.today()
    before_window = today - timedelta(days=3)
    await _add_txn(session, test_user.id, account.id, 50, "credit", before_window)
    await _add_txn(
        session, test_user.id, account.id, 700000, "credit", before_window,
        currency="CLP",
    )

    opening = await get_period_opening_balance(session, account, today)
    assert opening == pytest.approx(50.0)


# ---------------------------------------------------------------------------
# get_account_balance_history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_account_balance_history(session: AsyncSession, test_user, test_workspace):
    """Balance history returns daily balance series."""
    account = await _make_account(session, test_user.id, "History Test")
    today = date.today()

    await _add_txn(session, test_user.id, account.id, 1000, "credit", today.replace(day=1), source="opening_balance")
    await _add_txn(session, test_user.id, account.id, 200, "debit", today.replace(day=min(5, today.day)))

    history = await get_account_balance_history(
        session, account.id, test_workspace.id,
        date_from=today.replace(day=1), date_to=today,
    )
    assert history is not None
    assert len(history) > 0
    # Each entry has date and balance
    assert "date" in history[0]
    assert "balance" in history[0]


@pytest.mark.asyncio
async def test_get_account_balance_history_not_found(session: AsyncSession, test_user, test_workspace):
    """Balance history for nonexistent account returns None."""
    result = await get_account_balance_history(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_get_account_balance_history_default_dates(session: AsyncSession, test_user, test_workspace):
    """Balance history uses current month if no dates provided."""
    account = await _make_account(session, test_user.id, "Default Dates")
    await _add_txn(session, test_user.id, account.id, 1000, "credit", date.today(), source="opening_balance")

    history = await get_account_balance_history(session, account.id, test_workspace.id)
    assert history is not None
    assert len(history) > 0


@pytest.mark.asyncio
async def test_get_account_balance_history_credit_card_counts_pending(
    session: AsyncSession, test_user, test_workspace,
):
    """A manual card's history ends on the balance the accounts list shows.

    The card was paid ahead and a large purchase is still pending; counting
    posted rows only would end the series in credit while the list reports
    the debt.
    """
    account = await _make_account(
        session, test_user.id, "CC Pending", acc_type="credit_card",
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 1500, "credit", today)
    await _add_txn(session, test_user.id, account.id, 2000, "debit", today, status="pending")

    history = await get_account_balance_history(
        session, account.id, test_workspace.id,
        date_from=today, date_to=today,
    )
    assert history is not None
    assert history[-1]["balance"] == pytest.approx(-500.0)

    [listed] = await get_accounts(session, test_workspace.id)
    assert listed["current_balance"] == pytest.approx(history[-1]["balance"])


@pytest.mark.asyncio
async def test_get_account_balance_history_connected_card_skips_pending(
    session: AsyncSession, test_user, test_workspace, test_connection,
):
    """A connected card's history stays posted-only.

    Its list balance is the provider snapshot, which never saw a recurring
    placeholder; counting the pending placeholder would push the history
    past the debt the provider reports.
    """
    account = await _make_account(
        session, test_user.id, "CC Connected Pending",
        acc_type="credit_card", balance="1000.00",
        connection_id=test_connection.id, external_id="ext-cc-pending",
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 1000, "debit", today)
    await _add_txn(
        session, test_user.id, account.id, 200, "debit", today,
        source="recurring", status="pending",
    )

    history = await get_account_balance_history(
        session, account.id, test_workspace.id,
        date_from=today, date_to=today,
    )
    assert history is not None
    assert history[-1]["balance"] == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_get_account_balance_history_credit_card_negated(
    session: AsyncSession, test_user, test_workspace, test_connection,
):
    """Balance history for bank-connected credit_card applies sign negation."""
    account = await _make_account(
        session, test_user.id, "CC History",
        acc_type="credit_card", balance="1000.00",
        connection_id=test_connection.id, external_id="ext-cc-hist",
    )
    today = date.today()
    await _add_txn(session, test_user.id, account.id, 500, "debit", today)

    history = await get_account_balance_history(
        session, account.id, test_workspace.id,
        date_from=today, date_to=today,
    )
    assert history is not None
    assert len(history) == 1
    # CC with connection_id has sign=-1.0: a debit (spending) on CC
    # produces negative balance, negated to positive (showing debt increase)
    assert history[0]["balance"] == pytest.approx(500.0)


# ---------------------------------------------------------------------------
# SimpleFIN credit-card balance-sign normalization
# ---------------------------------------------------------------------------


async def _make_provider_connection(
    session: AsyncSession, user_id: uuid.UUID, provider: str,
) -> "uuid.UUID":
    from datetime import datetime, timezone
    from app.models.bank_connection import BankConnection
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user_id, provider=provider,
        external_id=f"ext-{provider}-{uuid.uuid4().hex[:8]}",
        institution_name=f"{provider} bank", credentials={"token": "fake"},
        status="active", last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    await session.refresh(conn)
    return conn.id


def test_provider_to_internal_balance_flips_card():
    """SimpleFIN reports card debt as a negative number; normalize to positive."""
    assert _provider_to_internal_balance(
        "simplefin", "credit_card", Decimal("-500.00")
    ) == Decimal("500.00")


def test_provider_to_internal_balance_checking_unchanged():
    """A SimpleFIN non-card balance is already in the right convention."""
    assert _provider_to_internal_balance(
        "simplefin", "checking", Decimal("1500.00")
    ) == Decimal("1500.00")


def test_provider_to_internal_balance_other_provider_unchanged():
    """Pluggy/Enable already use positive-for-debt — never flip their cards."""
    assert _provider_to_internal_balance(
        "pluggy", "credit_card", Decimal("500.00")
    ) == Decimal("500.00")
    assert _provider_to_internal_balance(
        "enable_banking", "credit_card", Decimal("500.00")
    ) == Decimal("500.00")


def test_provider_to_internal_balance_reads_a_card_from_its_available_credit():
    """Enable Banking can report a card's free credit instead of the debt;
    what the card owes is the rest of the limit (issue #624)."""
    assert _provider_to_internal_balance(
        "enable_banking",
        "credit_card",
        Decimal("0"),
        available_credit=Decimal("4900.00"),
        credit_limit=Decimal("5000.00"),
    ) == Decimal("100.00")


def test_provider_to_internal_balance_needs_a_limit_for_available_credit():
    """Without a limit there is no debt to derive; the provider's reading stays."""
    assert _provider_to_internal_balance(
        "enable_banking",
        "credit_card",
        Decimal("0"),
        available_credit=Decimal("4900.00"),
    ) == Decimal("0")


def test_provider_to_internal_balance_ignores_available_credit_on_other_types():
    """Only a card reads free credit as debt; another type keeps its balance."""
    assert _provider_to_internal_balance(
        "enable_banking",
        "checking",
        Decimal("4900.00"),
        available_credit=Decimal("4900.00"),
        credit_limit=Decimal("5000.00"),
    ) == Decimal("4900.00")


@pytest.mark.asyncio
async def test_update_simplefin_account_to_credit_card_flips_balance(
    session: AsyncSession, test_user, test_workspace,
):
    """Decisive case: a SimpleFIN account stores debt as a negative balance under
    type="checking". When the user overrides the type to credit_card, the stored
    balance must flip to positive-for-debt so the downstream negation in
    serialize_account / dashboard yields -500 (owed) instead of +500 — without
    the flip the card double-counts in net worth (≈2x the debt)."""
    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")
    account = await _make_account(
        session, test_user.id, "SimpleFIN Card", acc_type="checking",
        balance="-500.00", connection_id=conn_id, external_id="sf-card-1",
    )

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="credit_card")
    )
    assert updated is not None
    assert updated.type == "credit_card"
    # Stored balance flips to positive-for-debt (matches Pluggy/Enable).
    assert updated.balance == Decimal("500.00")
    # Resolved/serialized balance is negative = the user owes 500.
    payload = serialize_account(updated, None, None)
    assert payload["current_balance"] == pytest.approx(-500.0)


@pytest.mark.asyncio
async def test_update_simplefin_account_away_from_credit_card_flips_back(
    session: AsyncSession, test_user, test_workspace,
):
    """Reverse direction: moving a SimpleFIN card back to a non-card type must
    flip the stored balance back to the raw provider sign so it stays
    consistent with a fresh sync (which writes the raw negative value)."""
    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")
    account = await _make_account(
        session, test_user.id, "SimpleFIN WasCard", acc_type="credit_card",
        balance="500.00", connection_id=conn_id, external_id="sf-card-2",
    )

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="checking")
    )
    assert updated is not None
    assert updated.type == "checking"
    assert updated.balance == Decimal("-500.00")


@pytest.mark.asyncio
async def test_update_pluggy_account_to_credit_card_does_not_flip(
    session: AsyncSession, test_user, test_workspace,
):
    """No double-count for non-SimpleFIN providers: a Pluggy account already
    uses positive-for-debt, so a type edit must NOT touch the stored balance."""
    conn_id = await _make_provider_connection(session, test_user.id, "pluggy")
    account = await _make_account(
        session, test_user.id, "Pluggy Card", acc_type="checking",
        balance="500.00", connection_id=conn_id, external_id="pl-card-1",
    )

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="credit_card")
    )
    assert updated is not None
    assert updated.type == "credit_card"
    # Untouched — Pluggy was already positive-for-debt.
    assert updated.balance == Decimal("500.00")
    payload = serialize_account(updated, None, None)
    assert payload["current_balance"] == pytest.approx(-500.0)


@pytest.mark.asyncio
async def test_update_simplefin_type_change_not_crossing_card_keeps_balance(
    session: AsyncSession, test_user, test_workspace,
):
    """A SimpleFIN type edit that doesn't cross the credit_card boundary (e.g.
    checking → savings) must leave the stored balance alone."""
    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")
    account = await _make_account(
        session, test_user.id, "SimpleFIN Savings", acc_type="checking",
        balance="1500.00", connection_id=conn_id, external_id="sf-sav-1",
    )

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="savings")
    )
    assert updated is not None
    assert updated.type == "savings"
    assert updated.balance == Decimal("1500.00")


def test_provider_to_internal_balance_flips_loan():
    assert _provider_to_internal_balance(
        "simplefin", "loan", Decimal("-250000.00")
    ) == Decimal("250000.00")


def test_provider_to_internal_balance_stores_any_loan_as_positive_debt():
    for provider in ("enable_banking", "pluggy", "simplefin"):
        assert _provider_to_internal_balance(
            provider, "loan", Decimal("-250000.00")
        ) == Decimal("250000.00")
        assert _provider_to_internal_balance(
            provider, "loan", Decimal("250000.00")
        ) == Decimal("250000.00")


def test_provider_to_internal_balance_keeps_checking_raw():
    """A loan synced before loans existed is stored as checking; its balance
    must keep the bank's sign so it still shows as debt, not flip to an asset."""
    assert _provider_to_internal_balance(
        "enable_banking", "checking", Decimal("-250000.00")
    ) == Decimal("-250000.00")






@pytest.mark.asyncio
async def test_update_simplefin_loan_to_credit_card_keeps_liability_sign(
    session: AsyncSession, test_user, test_workspace,
):
    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")
    account = await _make_account(
        session,
        test_user.id,
        "SimpleFIN Mortgage",
        acc_type="loan",
        balance="250000.00",
        connection_id=conn_id,
        external_id="sf-loan-card-1",
    )

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="credit_card")
    )

    assert updated is not None
    assert updated.balance == Decimal("250000.00")
    assert serialize_account(updated, None, None)["current_balance"] == pytest.approx(-250000.0)


@pytest.mark.asyncio
async def test_update_simplefin_loan_to_checking_flips_balance_to_asset_sign(
    session: AsyncSession, test_user, test_workspace,
):
    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")
    account = await _make_account(
        session,
        test_user.id,
        "SimpleFIN Mortgage",
        acc_type="loan",
        balance="250000.00",
        connection_id=conn_id,
        external_id="sf-loan-checking-1",
    )

    updated = await update_account(
        session, account.id, test_workspace.id, AccountUpdate(type="checking")
    )

    assert updated is not None
    assert updated.balance == Decimal("-250000.00")


# ----- per-account institution resolution (issue #345) ------------------------


def _mem_connection(**overrides):
    from app.models.bank_connection import BankConnection

    defaults = dict(
        provider="simplefin",
        external_id="CON-1",
        institution_name="First Bank",
        logo_url="https://logos.example/first.png",
    )
    defaults.update(overrides)
    return BankConnection(**defaults)


def _mem_institution(name="Second Brokerage", logo_url="https://logos.example/second.png"):
    from app.models.institution import Institution

    return Institution(name=name, logo_url=logo_url)


def _mem_multi_connection(**overrides):
    """A connection spanning two institutions (multi-institution link)."""
    return _mem_connection(
        institutions=[_mem_institution("First Bank", None), _mem_institution()],
        **overrides,
    )


def test_institution_falls_back_to_connection_when_account_has_none():
    """Pluggy/Enable accounts have no institution row — connection wins."""
    from app.services.account_service import _institution

    acc = Account(name="Checking", type="checking")
    name, logo = _institution(acc, _mem_connection())
    assert name == "First Bank"
    assert logo == "https://logos.example/first.png"


def test_institution_prefers_the_accounts_own_on_multi_links():
    """On a link spanning several institutions, each account shows its own."""
    from app.services.account_service import _institution

    acc = Account(name="Brokerage", type="investment")
    acc.institution = _mem_institution()
    name, logo = _institution(acc, _mem_multi_connection())
    assert name == "Second Brokerage"
    assert logo == "https://logos.example/second.png"


def test_institution_never_mixes_name_and_logo_on_multi_links():
    """On a multi-institution link, an account whose institution has no logo
    must not borrow the connection's — that would pair one bank's name with
    another bank's icon."""
    from app.services.account_service import _institution

    acc = Account(name="Brokerage", type="investment")
    acc.institution = _mem_institution(logo_url=None)
    name, logo = _institution(acc, _mem_multi_connection())
    assert name == "Second Brokerage"
    assert logo is None


def test_institution_single_link_falls_back_to_connection_logo():
    """On a single-institution link the connection's logo is the same bank's,
    so it fills in when the institution row has none (review on #654)."""
    from app.services.account_service import _institution

    acc = Account(name="Checking", type="checking")
    acc.institution = _mem_institution("First Bank", logo_url=None)
    conn = _mem_connection(institutions=[acc.institution])
    name, logo = _institution(acc, conn)
    assert name == "First Bank"
    assert logo == "https://logos.example/first.png"


def test_institution_rename_wins_on_single_links_but_not_multi():
    """Renaming a single-bank link relabels its accounts (review on #654);
    renaming a multi-institution link labels the link, not the banks."""
    from app.services.account_service import _institution

    single = _mem_connection(display_name="My Bank")
    with_own = Account(name="Checking", type="checking")
    with_own.institution = _mem_institution("First Bank")
    single.institutions = [with_own.institution]
    assert _institution(with_own, single)[0] == "My Bank"

    multi = _mem_multi_connection(display_name="My Bank Link")
    at_second = Account(name="Brokerage", type="investment")
    at_second.institution = multi.institutions[1]
    assert _institution(at_second, multi)[0] == "Second Brokerage"

    hint_less = Account(name="Other", type="checking")
    assert _institution(hint_less, multi)[0] == "My Bank Link"


def test_institution_manual_account_has_none():
    from app.services.account_service import _institution

    assert _institution(Account(name="Wallet", type="checking"), None) == (None, None)


def _hint(name, logo=None, ext=None):
    from app.providers.base import AccountData

    return AccountData(
        external_id="x", name="A", type="checking",
        balance=Decimal("0"), currency="USD",
        institution_external_id=ext, institution_name=name, institution_logo_url=logo,
    )


@pytest.mark.asyncio
async def test_resolve_institution_matches_by_org_id_across_renames(
    session: AsyncSession, test_user,
):
    """A bank renamed on the provider side updates its row in place — same id,
    new name — instead of minting a new row (review on #654)."""
    from app.services.connection_service import _resolve_institution

    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")

    first = await _resolve_institution(
        session, conn_id, {}, _hint("Chase Bank", "https://logos.example/old.png", ext="CON-1")
    )
    assert first is not None
    renamed = await _resolve_institution(
        session, conn_id, {}, _hint("Chase", "https://logos.example/new.png", ext="CON-1")
    )
    assert renamed is not None
    assert renamed.id == first.id
    assert renamed.name == "Chase"
    # The favicon-derived logo follows the provider too — a rename that
    # moves domains must not keep the old bank's icon.
    assert renamed.logo_url == "https://logos.example/new.png"


@pytest.mark.asyncio
async def test_resolve_institution_adopts_legacy_name_row(
    session: AsyncSession, test_user,
):
    """A row created before the server sent org ids is adopted by the first
    id-carrying hint with the same name, keeping its accounts attached."""
    from app.services.connection_service import _resolve_institution

    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")

    legacy = await _resolve_institution(session, conn_id, {}, _hint("Chase Bank"))
    assert legacy is not None and legacy.external_id is None
    adopted = await _resolve_institution(session, conn_id, {}, _hint("Chase Bank", ext="CON-1"))
    assert adopted is not None
    assert adopted.id == legacy.id
    assert adopted.external_id == "CON-1"


@pytest.mark.asyncio
async def test_resolve_institution_same_name_different_orgs_stay_distinct(
    session: AsyncSession, test_user,
):
    """Two logins at the same bank (same display name, different org ids)
    must not collapse into one row."""
    from app.services.connection_service import _resolve_institution

    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")

    one = await _resolve_institution(session, conn_id, {}, _hint("Fidelity", ext="CON-1"))
    two = await _resolve_institution(session, conn_id, {}, _hint("Fidelity", ext="CON-2"))
    assert one is not None and two is not None
    assert one.id != two.id


@pytest.mark.asyncio
async def test_resolve_institution_upserts_and_reuses(session: AsyncSession, test_user):
    """One row per identity; first sighting wins the logo, later sightings
    backfill a missing one; no hint → no row."""
    from app.services.connection_service import _resolve_institution

    conn_id = await _make_provider_connection(session, test_user.id, "simplefin")

    cache = {}
    first = await _resolve_institution(session, conn_id, cache, _hint("Chase Bank"))
    assert first is not None and first.logo_url is None
    again = await _resolve_institution(
        session, conn_id, {}, _hint("Chase Bank", "https://logos.example/chase.png")
    )
    assert again is not None
    assert again.id == first.id  # reused across cache misses
    assert again.logo_url == "https://logos.example/chase.png"  # backfilled
    assert await _resolve_institution(session, conn_id, cache, _hint(None)) is None
    assert await _resolve_institution(session, conn_id, cache, _hint("   ")) is None


def test_clean_logo_url_drops_overlong_urls():
    """A URL longer than the column is dropped, not truncated — a truncated
    URL is a broken URL (review on #654)."""
    from app.services.connection_service import _clean_logo_url

    assert _clean_logo_url("https://ok.example/logo.png") == "https://ok.example/logo.png"
    assert _clean_logo_url("https://long.example/" + "a" * 500) is None
    assert _clean_logo_url("   ") is None
    assert _clean_logo_url(None) is None
