"""A purchase belongs to one bill, whether or not the bank linked it yet.

A synced bill carries the purchases the bank linked to it. Purchases with no
bill yet are placed by the cycle they were made in: from the previous bill's
close day up to the day before this bill's close. The bill view used to place
them by purchase date up to the bill's DUE date instead, so a purchase made
between the close and the due date counted on the closed bill and again on
the next cycle (internal QA task 801).
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import Transaction
from app.services import account_service
from app.services.account_service import get_account_summary
from app.services.credit_card_service import (
    bill_purchase_window,
    close_date_for_bill,
    compute_effective_date,
)
from app.services.transaction_service import get_transactions

TODAY = date(2026, 12, 4)


@pytest.fixture(autouse=True)
def _frozen_today(monkeypatch):
    monkeypatch.setattr(account_service, "app_today", lambda: TODAY)


async def _card(session, user, workspace, close_day, due_day) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name=f"card {close_day}/{due_day}", type="credit_card",
        balance=Decimal("0"), currency="BRL",
        statement_close_day=close_day, payment_due_day=due_day,
    )
    session.add(account)
    await session.flush()
    return account


async def _bill(session, user, workspace, account, due, total) -> CreditCardBill:
    bill = CreditCardBill(
        user_id=user.id, workspace_id=workspace.id, account_id=account.id,
        external_id=f"bill-{due.isoformat()}", due_date=due,
        total_amount=Decimal(total), currency="BRL",
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    session.add(bill)
    await session.flush()
    return bill


async def _purchase(
    session, user, workspace, account, on, amount, *, bill=None, override=None,
) -> Transaction:
    effective = override or (bill.due_date if bill else compute_effective_date(
        on, account.statement_close_day, account.payment_due_day,
    ))
    tx = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        account_id=account.id, description=f"purchase {on}",
        amount=Decimal(amount), currency="BRL", amount_primary=Decimal(amount),
        date=on, effective_date=effective, effective_bill_date=override,
        type="debit", source="sync", status="posted",
        bill_id=bill.id if bill else None,
        created_at=datetime.now(timezone.utc),
    )
    session.add(tx)
    await session.flush()
    return tx


def _bill_window(bill, prev_bill):
    """The window the account page sends for a bill (rangeForBill)."""
    return prev_bill.due_date + timedelta(days=1), bill.due_date


async def _total(session, workspace, account, start, end, **scope):
    """The card's "Bill total" for a window, as the account page reads it."""
    summary = await get_account_summary(
        session, account.id, workspace.id, date_from=start, date_to=end, **scope,
    )
    assert summary is not None
    return Decimal(str(summary["projected_expenses"])).quantize(Decimal("0.01"))


async def _bill_total(session, workspace, account, bill, prev_bill):
    start, end = _bill_window(bill, prev_bill)
    return await _total(session, workspace, account, start, end, bill_id=bill.id)


async def _bill_rows(session, user, workspace, account, bill, prev_bill):
    start, end = _bill_window(bill, prev_bill)
    rows, _, _ = await get_transactions(
        session, workspace.id, user.id, account_id=account.id, bill_id=bill.id,
        from_date=start, to_date=end, accounting_mode="cash",
    )
    return {tx.id for tx in rows}


async def _open_cycle_total(session, workspace, account, start, end):
    return await _total(session, workspace, account, start, end, unbilled_only=True)


@pytest_asyncio.fixture
async def card_c(session, test_user, test_workspace):
    """Closes on the 25th, due on the 5th. The December bill (closed 25/11)
    is published; the purchases of 27/11 and 02/12 have no bill yet."""
    account = await _card(session, test_user, test_workspace, 25, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "300.00")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "1596.35")
    await _purchase(session, test_user, test_workspace, account, date(2026, 10, 10), "300.00", bill=nov)
    linked = [
        await _purchase(session, test_user, test_workspace, account, date(2026, 10, 25), "500.00", bill=dec),
        await _purchase(session, test_user, test_workspace, account, date(2026, 11, 24), "1096.35", bill=dec),
    ]
    after_close = [
        await _purchase(session, test_user, test_workspace, account, date(2026, 11, 27), "212.26"),
        await _purchase(session, test_user, test_workspace, account, date(2026, 12, 2), "249.27"),
    ]
    await session.commit()
    return account, nov, dec, linked, after_close


@pytest.mark.asyncio
async def test_purchase_after_close_stays_off_the_closed_bill(session, test_user, test_workspace, card_c):
    account, nov, dec, linked, after_close = card_c

    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("1596.35")
    assert await _bill_rows(session, test_user, test_workspace, account, dec, nov) == {
        tx.id for tx in linked
    }
    # The open cycle [25/11, 24/12] is the only place they count.
    assert await _open_cycle_total(
        session, test_workspace, account, date(2026, 11, 25), date(2026, 12, 24),
    ) == Decimal("461.53")


@pytest.mark.asyncio
async def test_each_purchase_counts_in_one_bar(session, test_user, test_workspace, card_c):
    account, nov, dec, _, _ = card_c
    # Oldest bill: the page sends a 45-day window before its due date.
    nov_total = await _total(
        session, test_workspace, account,
        nov.due_date - timedelta(days=45), nov.due_date, bill_id=nov.id,
    )
    dec_total = await _bill_total(session, test_workspace, account, dec, nov)
    open_total = await _open_cycle_total(
        session, test_workspace, account, date(2026, 11, 25), date(2026, 12, 24),
    )

    assert (nov_total, dec_total, open_total) == (
        Decimal("300.00"), Decimal("1596.35"), Decimal("461.53"),
    )
    spent = Decimal("300.00") + Decimal("1596.35") + Decimal("461.53")
    assert nov_total + dec_total + open_total == spent


@pytest.mark.asyncio
async def test_unbilled_purchase_before_close_counts_on_the_bill(session, test_user, test_workspace, card_c):
    """A manual purchase the bank never linked still counts on the bill its
    cycle closes into, including one made between the previous close and
    the previous due date (it was never part of the November bill)."""
    account, nov, dec, _, _ = card_c
    before_prev_due = await _purchase(session, test_user, test_workspace, account, date(2026, 11, 1), "40.00")
    before_close = await _purchase(session, test_user, test_workspace, account, date(2026, 11, 20), "30.00")
    await session.commit()

    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("1666.35")
    rows = await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert {before_prev_due.id, before_close.id} <= rows
    nov_rows, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, account_id=account.id, bill_id=nov.id,
        from_date=nov.due_date - timedelta(days=45), to_date=nov.due_date,
        accounting_mode="cash",
    )
    assert before_prev_due.id not in {tx.id for tx in nov_rows}


@pytest.mark.asyncio
async def test_bill_override_still_wins(session, test_user, test_workspace, card_c):
    """A purchase after the close, moved by hand onto the December bill
    (#162) with a date that is not the bill's due date, so no bill is
    linked, still counts there."""
    account, nov, dec, _, _ = card_c
    moved = await _purchase(
        session, test_user, test_workspace, account, date(2026, 11, 28), "10.00",
        override=date(2026, 12, 3),
    )
    await session.commit()

    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("1606.35")
    assert moved.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prev_due, due, last_in, first_out",
    [
        # Closes on the 31st, so on the 30th in November.
        (date(2026, 11, 10), date(2026, 12, 10), date(2026, 11, 29), date(2026, 11, 30)),
        # And on the 28th in February.
        (date(2027, 2, 10), date(2027, 3, 10), date(2027, 2, 27), date(2027, 2, 28)),
    ],
)
async def test_card_closing_on_the_31st(
    session, test_user, test_workspace, prev_due, due, last_in, first_out,
):
    account = await _card(session, test_user, test_workspace, 31, 10)
    prev = await _bill(session, test_user, test_workspace, account, prev_due, "0")
    bill = await _bill(session, test_user, test_workspace, account, due, "0")
    inside = await _purchase(session, test_user, test_workspace, account, last_in, "70.00")
    outside = await _purchase(session, test_user, test_workspace, account, first_out, "90.00")
    await session.commit()

    rows = await _bill_rows(session, test_user, test_workspace, account, bill, prev)
    assert inside.id in rows
    assert outside.id not in rows


@pytest.mark.asyncio
async def test_close_day_equal_to_due_day(session, test_user, test_workspace):
    """Close on the 5th and due on the 5th: the bill due 05/12 closed on
    05/11, so a purchase on 06/11 is the January bill's, never both."""
    account = await _card(session, test_user, test_workspace, 5, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "0")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "0")
    early = await _purchase(session, test_user, test_workspace, account, date(2026, 11, 4), "20.00")
    late = await _purchase(session, test_user, test_workspace, account, date(2026, 11, 6), "50.00")
    await session.commit()

    assert late.effective_date == jan.due_date
    dec_rows = await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    jan_rows = await _bill_rows(session, test_user, test_workspace, account, jan, dec)
    assert (early.id in dec_rows, late.id in dec_rows) == (True, False)
    assert (early.id in jan_rows, late.id in jan_rows) == (False, True)
    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("20.00")


@pytest.mark.asyncio
async def test_payment_after_close_pays_the_closed_bill(session, test_user, test_workspace):
    """A payment into the card between the close (25/11) and the due date
    (05/12) settles the December bill, as before this fix: it stays on the
    bill window, not on the cycle it was made in, and reaches the January
    bill only as older debt already paid down."""
    account = await _card(session, test_user, test_workspace, 25, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "100.00")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "0")
    await _purchase(session, test_user, test_workspace, account, date(2026, 11, 10), "100.00", bill=dec)
    payment = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="payment 2026-11-28",
        amount=Decimal("40.00"), currency="BRL", amount_primary=Decimal("40.00"),
        date=date(2026, 11, 28),
        effective_date=compute_effective_date(date(2026, 11, 28), 25, 5),
        type="credit", source="manual", status="posted",
        transfer_pair_id=uuid.uuid4(), created_at=datetime.now(timezone.utc),
    )
    session.add(payment)
    await session.commit()

    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("60.00")
    assert payment.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert payment.id not in await _bill_rows(session, test_user, test_workspace, account, jan, dec)
    assert await _bill_total(session, test_workspace, account, jan, dec) == Decimal("0.00")


@pytest.mark.asyncio
async def test_unpaired_payment_after_close_stays_older_debt(session, test_user, test_workspace):
    """An unpaired payment filed in a transfer-like category (28/11, after
    the close) settles the December bill as older debt, like a paired one:
    the January bill's later paired payment of 50 still nets against
    January's purchase."""
    account = await _card(session, test_user, test_workspace, 25, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "100.00")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "0")
    transfers = Category(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Card payment", treat_as_transfer=True,
    )
    session.add(transfers)
    await session.flush()
    await _purchase(session, test_user, test_workspace, account, date(2026, 11, 10), "100.00", bill=dec)
    await _purchase(session, test_user, test_workspace, account, date(2026, 12, 1), "80.00")

    def credit(on, amount, **extra):
        return Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account.id, description=f"payment {on}",
            amount=Decimal(amount), currency="BRL", amount_primary=Decimal(amount),
            date=on, effective_date=compute_effective_date(on, 25, 5),
            type="credit", source="manual", status="posted",
            created_at=datetime.now(timezone.utc), **extra,
        )

    unpaired = credit(date(2026, 11, 28), "100.00", category_id=transfers.id)
    session.add_all([unpaired, credit(date(2026, 12, 20), "50.00", transfer_pair_id=uuid.uuid4())])
    await session.commit()

    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("100.00")
    assert unpaired.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert unpaired.id not in await _bill_rows(session, test_user, test_workspace, account, jan, dec)
    assert await _bill_total(session, test_workspace, account, jan, dec) == Decimal("30.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, dec_total, jan_total, on_dec", [
    ("refund", "100.00", "70.00", False),
    ("payment", "100.00", "80.00", True),
])
async def test_the_banks_word_places_a_credit_made_after_the_close(
    session, test_user, test_workspace, kind, dec_total, jan_total, on_dec,
):
    """A refund of 28/11 belongs to the cycle it was made in, even filed as a
    transfer. A payment of the same day settles the December bill, even with
    no category."""
    account = await _card(session, test_user, test_workspace, 25, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "100.00")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "0")
    transfers = Category(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Card payment", treat_as_transfer=True,
    )
    session.add(transfers)
    await session.flush()
    await _purchase(session, test_user, test_workspace, account, date(2026, 11, 10), "100.00", bill=dec)
    await _purchase(session, test_user, test_workspace, account, date(2026, 12, 1), "80.00")
    credit = await _purchase(session, test_user, test_workspace, account, date(2026, 11, 28), "10.00")
    credit.type = "credit"
    credit.card_credit_kind = kind
    credit.category_id = transfers.id if kind == "refund" else None
    await session.commit()

    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal(dec_total)
    assert await _bill_total(session, test_workspace, account, jan, dec) == Decimal(jan_total)
    assert (credit.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)) is on_dec
    assert (credit.id in await _bill_rows(session, test_user, test_workspace, account, jan, dec)) is not on_dec


@pytest.mark.asyncio
async def test_fallback_effective_date_is_not_a_bill_placement(session, test_user, test_workspace):
    """Without a due day the effective date is the purchase date itself, so
    a purchase on 05/12 only looks filed on the December bill (due 05/12).
    It was made after the close (25/11) and counts on the January bill only."""
    account = await _card(session, test_user, test_workspace, 25, None)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "0")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "0")
    purchase = await _purchase(session, test_user, test_workspace, account, date(2026, 12, 5), "100.00")
    await session.commit()

    assert purchase.effective_date == dec.due_date
    assert purchase.id not in await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert purchase.id in await _bill_rows(session, test_user, test_workspace, account, jan, dec)
    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("0.00")


@pytest.mark.asyncio
async def test_row_filed_on_the_bill_is_not_also_older_debt(session, test_user, test_workspace):
    """A row the bank unlinked from the December bill keeps its due date
    (05/12) as effective date, though it was made before the cycle (20/10).
    It counts on the December bill, so it is not also older debt that the
    paired payment of 28/11 would settle first."""
    account = await _card(session, test_user, test_workspace, 25, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "160.00")
    await _purchase(session, test_user, test_workspace, account, date(2026, 11, 10), "100.00", bill=dec)
    unlinked = await _purchase(session, test_user, test_workspace, account, date(2026, 10, 20), "60.00")
    unlinked.effective_date = dec.due_date
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="payment 2026-11-28",
        amount=Decimal("160.00"), currency="BRL", amount_primary=Decimal("160.00"),
        date=date(2026, 11, 28),
        effective_date=compute_effective_date(date(2026, 11, 28), 25, 5),
        type="credit", source="manual", status="posted",
        transfer_pair_id=uuid.uuid4(), created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    assert unlinked.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("0.00")
    # Its purchase date falls in the November cycle, but it is filed on
    # December, so November leaves it out (the page's 45-day window).
    nov_start = nov.due_date - timedelta(days=45)
    nov_rows, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, account_id=account.id, bill_id=nov.id,
        from_date=nov_start, to_date=nov.due_date, accounting_mode="cash",
    )
    assert unlinked.id not in {tx.id for tx in nov_rows}
    assert await _total(
        session, test_workspace, account, nov_start, nov.due_date, bill_id=nov.id,
    ) == Decimal("0.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "due_day, made_on, status",
    [
        # Filed on December (effective date 05/12), made inside January's cycle.
        (5, date(2026, 11, 28), "posted"),
        # No due day: a sync-pending purchase on 05/12 stays on December.
        (None, date(2026, 12, 5), "pending"),
    ],
)
async def test_row_filed_on_an_earlier_bill_is_older_debt(
    session, test_user, test_workspace, due_day, made_on, status,
):
    """A row the December bill takes by its effective date is older debt
    for January whatever its purchase date, so January's later payment of
    50 settles it first and January still reads its 80 of charges."""
    account = await _card(session, test_user, test_workspace, 25, due_day)
    await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "0")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "80.00")
    await _purchase(session, test_user, test_workspace, account, date(2026, 12, 1), "80.00", bill=jan)
    filed = await _purchase(session, test_user, test_workspace, account, made_on, "60.00")
    filed.effective_date = dec.due_date
    filed.status = status
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="payment 2026-12-20",
        amount=Decimal("50.00"), currency="BRL", amount_primary=Decimal("50.00"),
        date=date(2026, 12, 20), effective_date=date(2026, 12, 20),
        type="credit", source="manual", status="posted",
        transfer_pair_id=uuid.uuid4(), created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    assert filed.id not in await _bill_rows(session, test_user, test_workspace, account, jan, dec)
    assert await _bill_total(session, test_workspace, account, jan, dec) == Decimal("80.00")


@pytest.mark.asyncio
async def test_purchase_counts_when_the_bank_moves_the_due_date(session, test_user, test_workspace):
    """The bank moved the December bill to 07/12 (a business day). An
    unlinked purchase of 10/11 computes 05/12, the due date of no bill, so
    it still counts by the cycle it was made in."""
    account = await _card(session, test_user, test_workspace, 25, 5)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 7), "0")
    purchase = await _purchase(session, test_user, test_workspace, account, date(2026, 11, 10), "25.00")
    await session.commit()

    assert purchase.effective_date == date(2026, 12, 5)
    assert purchase.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert await _bill_total(session, test_workspace, account, dec, nov) == Decimal("25.00")


@pytest.mark.asyncio
async def test_pending_purchase_on_the_due_date_stays_on_one_bill(session, test_user, test_workspace):
    """Without a due day, a sync-pending purchase made on 05/12 keeps its
    purchase date as effective date. The pending guard keeps it off the
    January bill, so it stays on the December bill it names rather than
    on none."""
    account = await _card(session, test_user, test_workspace, 25, None)
    nov = await _bill(session, test_user, test_workspace, account, date(2026, 11, 5), "0")
    dec = await _bill(session, test_user, test_workspace, account, date(2026, 12, 5), "0")
    jan = await _bill(session, test_user, test_workspace, account, date(2027, 1, 5), "0")
    pending = await _purchase(session, test_user, test_workspace, account, date(2026, 12, 5), "100.00")
    pending.status = "pending"
    await session.commit()

    assert pending.id in await _bill_rows(session, test_user, test_workspace, account, dec, nov)
    assert pending.id not in await _bill_rows(session, test_user, test_workspace, account, jan, dec)


@pytest.mark.parametrize(
    "start, end, close_day, expected",
    [
        # Close 25 / due 5: the December bill holds 25/10 to 24/11.
        (date(2026, 11, 6), date(2026, 12, 5), 25, (date(2026, 10, 25), date(2026, 11, 24))),
        # Due before close (close 24 / due 18): the August bill holds 24/06 to 23/07.
        (date(2026, 7, 19), date(2026, 8, 18), 24, (date(2026, 6, 24), date(2026, 7, 23))),
        # Close 31 clamps to the month's last day.
        (date(2026, 11, 11), date(2026, 12, 10), 31, (date(2026, 10, 31), date(2026, 11, 29))),
        (None, date(2026, 12, 10), 31, None),
        (date(2026, 11, 11), date(2026, 12, 10), None, None),
    ],
)
def test_bill_purchase_window(start, end, close_day, expected):
    assert bill_purchase_window(start, end, close_day) == expected


def test_close_date_for_bill_matches_the_cycle_math():
    # (5, 5) and (28, 31) close on the due date itself, a clamp in February
    # for the second: the bill then closed the month before.
    for due_day, close_day in ((5, 25), (18, 24), (10, 31), (25, 5), (5, 5), (28, 31)):
        purchase = date(2026, 1, 1)
        while purchase < date(2027, 3, 1):
            due = compute_effective_date(purchase, close_day, due_day)
            close = close_date_for_bill(due, close_day)
            assert close - timedelta(days=40) < purchase < close, (purchase, due, close)
            purchase += timedelta(days=1)
