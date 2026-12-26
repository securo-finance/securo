"""A purchase made on the close day belongs to the next bill, also when
today is the close day (issue #2220).

A card that closes on the 4th and is due on the 11th: the purchase of 04/11
is on the bill that closes 04/12, and the one of 04/12 opens the next cycle.
On 04/12 itself the bill that just closed, its list of purchases and the
card's bars must not take the 04/12 purchase in. The days before and after
the close are checked too, since the report was that only the close day
went wrong.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.transaction import Transaction
from app.services import account_service, card_bill_status_service, transaction_service
from app.services.account_service import get_account_summary, get_accounts
from app.services.credit_card_service import compute_effective_date, get_cycle_dates
from app.services.transaction_service import get_transactions

CLOSE_DAY, DUE_DAY = 4, 11
CLOSE = date(2026, 12, 4)
THIS_CYCLE = (date(2026, 11, 4), date(2026, 12, 3))
NEXT_CYCLE = (date(2026, 12, 4), date(2027, 1, 3))


@pytest.fixture(params=[CLOSE, date(2026, 12, 3), date(2026, 12, 5)], ids=str)
def today(request, monkeypatch):
    """The close day, and the days around it for comparison."""
    for module in (account_service, transaction_service, card_bill_status_service):
        monkeypatch.setattr(module, "app_today", lambda: request.param)
    return request.param


async def _purchase(session, user, workspace, account, on, amount) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        account_id=account.id, description=f"purchase {on}",
        amount=Decimal(amount), currency="BRL", amount_primary=Decimal(amount),
        date=on, effective_date=compute_effective_date(on, CLOSE_DAY, DUE_DAY),
        type="debit", source="manual", status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add(tx)
    await session.flush()
    return tx


@pytest_asyncio.fixture
async def card(session, test_user, test_workspace):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="card 4/11", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=CLOSE_DAY, payment_due_day=DUE_DAY,
    )
    session.add(account)
    await session.flush()
    this_cycle = await _purchase(
        session, test_user, test_workspace, account, date(2026, 11, 4), "100.00",
    )
    next_cycle = await _purchase(
        session, test_user, test_workspace, account, CLOSE, "185.38",
    )
    await session.commit()
    return account, this_cycle, next_cycle


async def _bar(session, workspace, account, cycle) -> Decimal:
    """A bar's total, as the account page reads it for a card without bills."""
    summary = await get_account_summary(
        session, account.id, workspace.id, date_from=cycle[0], date_to=cycle[1],
    )
    assert summary is not None
    return Decimal(str(summary["projected_expenses"])).quantize(Decimal("0.01"))


async def _rows(session, user, workspace, account, cycle) -> set[uuid.UUID]:
    rows, _, _ = await get_transactions(
        session, workspace.id, user.id, account_id=account.id,
        from_date=cycle[0], to_date=cycle[1], accounting_mode="cash",
    )
    return {tx.id for tx in rows}


def test_close_day_purchase_falls_due_on_the_next_bill():
    assert compute_effective_date(date(2026, 11, 4), CLOSE_DAY, DUE_DAY) == date(2026, 12, 11)
    assert compute_effective_date(CLOSE, CLOSE_DAY, DUE_DAY) == date(2027, 1, 11)


def test_closing_bill_is_announced_on_the_close_day(today):
    cycle = get_cycle_dates(CLOSE_DAY, DUE_DAY, today)
    assert cycle["next_due_date"] == date(2026, 12, 11)
    assert cycle["next_close_date"] == CLOSE


@pytest.mark.asyncio
async def test_each_bar_counts_its_own_cycle(session, test_user, test_workspace, card, today):
    account, _, _ = card
    assert await _bar(session, test_workspace, account, THIS_CYCLE) == Decimal("100.00")
    assert await _bar(session, test_workspace, account, NEXT_CYCLE) == Decimal("185.38")


@pytest.mark.asyncio
async def test_each_list_holds_its_own_cycle(session, test_user, test_workspace, card, today):
    account, this_cycle, next_cycle = card
    assert await _rows(session, test_user, test_workspace, account, THIS_CYCLE) == {this_cycle.id}
    assert await _rows(session, test_user, test_workspace, account, NEXT_CYCLE) == {next_cycle.id}


@pytest.mark.asyncio
async def test_bill_that_just_closed_leaves_the_close_day_out(
    session, test_user, test_workspace, card, today,
):
    if today < CLOSE:
        pytest.skip("the bill closes on the 4th")
    account, _, _ = card
    [listed] = [a for a in await get_accounts(session, test_workspace.id) if a["id"] == account.id]
    bill = listed["current_bill"]
    assert bill is not None
    assert bill["due_date"] == date(2026, 12, 11)
    assert Decimal(str(bill["total_amount"])) == Decimal("100.00")
