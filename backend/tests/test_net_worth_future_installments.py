"""Past balance snapshots of a connected card whose provider balance holds its
future installments (#2280).

Today's debt is the provider balance as-is, future installments included
(#473, pinned by #1554). A snapshot before today leaves out the installments
of purchases made after it, which were not debt yet, and keeps those of
purchases made on or before it.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.transaction import Transaction
from app.services.dashboard_service import (
    _account_balance_at,
    _account_balances_at,
    _balance_at,
    _installment_purchase_effects_by_date,
    _total_balance_by_currency,
    get_balance_history,
)
from app.services.transaction_calendar_service import get_transaction_calendar


async def _card(session, user, workspace, *, balance: str, credit_limit: Optional[str]) -> Account:
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
        external_id=f"ext-{uuid.uuid4().hex[:8]}", institution_name="Card Bank",
        credentials={}, status="active",
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    card = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, connection_id=conn.id,
        name="Card", type="credit_card", balance=Decimal(balance),
        credit_limit=Decimal(credit_limit) if credit_limit is not None else None,
        currency=user.primary_currency or "BRL",
    )
    session.add(card)
    await session.commit()
    return card


async def _charge(
    session, card: Account, amount, on: date, *,
    purchased: Optional[date] = None, number: Optional[int] = None,
    status: str = "pending", ignored: bool = False,
    category_id: Optional[uuid.UUID] = None,
    currency: Optional[str] = None, amount_account: Optional[str] = None,
    source: str = "sync",
) -> Transaction:
    row = Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, description="Purchase", amount=Decimal(str(amount)),
        date=on, type="debit", source=source, currency=currency or card.currency,
        amount_account=Decimal(amount_account) if amount_account is not None else None,
        status=status, category_id=category_id,
        installment_purchase_date=purchased, installment_number=number,
        total_installments=3 if number else None, is_ignored=ignored,
        created_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await session.commit()
    return row


async def _card_with_two_purchases(session, user, workspace, *, credit_limit="5000"):
    """A card owing 650: 100 billed five days ago, 200 left of a purchase made
    40 days ago, 300 left of one made 20 days ago, and a 50 future charge that
    names no purchase. Future installments ignored, or in an ignored category,
    are in no balance."""
    today = date.today()
    card = await _card(session, user, workspace, balance="650", credit_limit=credit_limit)
    await _charge(session, card, 100, today - timedelta(days=5), status="posted")
    for number, days_ahead in ((2, 20), (3, 50)):
        await _charge(
            session, card, 100, today + timedelta(days=days_ahead),
            purchased=today - timedelta(days=40), number=number,
        )
    for number, days_ahead in ((2, 40), (3, 70)):
        await _charge(
            session, card, 150, today + timedelta(days=days_ahead),
            purchased=today - timedelta(days=20), number=number,
        )
    await _charge(session, card, 50, today + timedelta(days=15))
    await _charge(
        session, card, 999, today + timedelta(days=15),
        purchased=today - timedelta(days=20), number=2, ignored=True,
    )
    hidden = Category(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Ignored", is_ignored=True,
    )
    session.add(hidden)
    await session.commit()
    await _charge(
        session, card, 888, today + timedelta(days=15),
        purchased=today - timedelta(days=20), number=2, category_id=hidden.id,
    )
    return card


@pytest.mark.asyncio
@pytest.mark.parametrize("include_pending", [False, True])
async def test_past_snapshots_leave_out_installments_bought_after_them(
    session, test_user, test_workspace, include_pending
):
    card = await _card_with_two_purchases(session, test_user, test_workspace)
    today = date.today()
    expected = {
        today: -650.0,
        # The purchase of 20 days ago is on the cutoff: still debt.
        today - timedelta(days=20): -550.0,
        # 20 days ago comes after: its 300 were not owed yet.
        today - timedelta(days=30): -250.0,
        # Neither purchase existed; the charge naming none stays (#1554).
        today - timedelta(days=50): -50.0,
    }

    batched = await _account_balances_at(
        session, [card], list(expected), include_pending=include_pending
    )
    for cutoff, value in expected.items():
        single = await _account_balance_at(
            session, card, cutoff, include_pending=include_pending
        )
        totals = await _total_balance_by_currency(
            session, test_workspace.id, cutoff, include_pending=include_pending
        )
        assert single == pytest.approx(value), cutoff
        assert batched[(card.id, cutoff)] == pytest.approx(value), cutoff
        assert totals[card.currency] == pytest.approx(value), cutoff


@pytest.mark.asyncio
async def test_a_card_with_no_published_limit_keeps_its_past_snapshots(
    session, test_user, test_workspace
):
    """A card whose debt is derived from its bills (#1254) never had its
    future installments in its balance, so none comes off a past snapshot."""
    card = await _card_with_two_purchases(
        session, test_user, test_workspace, credit_limit=None
    )
    cutoff = date.today() - timedelta(days=50)

    assert await _account_balance_at(session, card, cutoff) == pytest.approx(-550.0)
    batched = await _account_balances_at(session, [card], [cutoff])
    assert batched[(card.id, cutoff)] == pytest.approx(-550.0)
    totals = await _total_balance_by_currency(session, test_workspace.id, cutoff)
    assert totals[card.currency] == pytest.approx(-550.0)


@pytest.mark.asyncio
async def test_a_later_installment_carrying_its_own_date_belongs_to_its_series(
    session, test_user, test_workspace
):
    """Some providers send a later installment's own date as its purchase date.
    Its number dates the series back to the real purchase, so a snapshot
    taken after that purchase still holds it."""
    today = date.today()
    card = await _card(session, test_user, test_workspace, balance="200", credit_limit="5000")
    # Installment 4 of a purchase made about 100 days ago.
    on = today + timedelta(days=30)
    await _charge(session, card, 200, on, purchased=on, number=4)

    cutoff = today - timedelta(days=40)
    assert await _account_balance_at(session, card, cutoff) == pytest.approx(-200.0)
    batched = await _account_balances_at(session, [card], [cutoff])
    assert batched[(card.id, cutoff)] == pytest.approx(-200.0)

    # Before the series began, it was not debt.
    before = today - timedelta(days=150)
    assert await _account_balance_at(session, card, before) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_balance_history_takes_a_purchase_on_its_day(
    session, test_user, test_workspace
):
    """A past month's curve starts without the installments of a purchase made
    during it and takes them on that day, so it ends on the next snapshot."""
    today = date.today()
    month_start = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    month_end = today.replace(day=1)
    purchased = month_start + timedelta(days=10)
    card = await _card(session, test_user, test_workspace, balance="400", credit_limit="5000")
    await _charge(session, card, 200, today + timedelta(days=30), purchased=purchased, number=2)
    await _charge(session, card, 200, today + timedelta(days=60), purchased=purchased, number=3)

    history = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month_start,
        comparison_months=[(month_start - timedelta(days=1)).replace(day=1)],
    )

    assert history.opening_balance == pytest.approx(0.0)
    by_day = {point.day: point.balance for point in history.current}
    assert by_day[purchased.day - 1] == pytest.approx(0.0)
    assert by_day[purchased.day] == pytest.approx(-400.0)
    last_day = (month_end - timedelta(days=1)).day
    assert by_day[last_day] == pytest.approx(
        await _balance_at(session, test_workspace.id, month_end - timedelta(days=1))
    )


def _previous_month(month: date) -> date:
    return (month.replace(day=1) - timedelta(days=1)).replace(day=1)


async def _purchase_last_month(session, user, workspace) -> tuple[Account, date]:
    """A 3x purchase of 200 made on the 11th of last month: the first
    installment billed then, the other two dated after today."""
    today = date.today()
    purchased = _previous_month(today) + timedelta(days=10)
    card = await _card(session, user, workspace, balance="600", credit_limit="5000")
    await _charge(session, card, 200, purchased, purchased=purchased, number=1, status="posted")
    await _charge(session, card, 200, today + timedelta(days=30), purchased=purchased, number=2)
    await _charge(session, card, 200, today + timedelta(days=60), purchased=purchased, number=3)
    return card, purchased


@pytest.mark.asyncio
async def test_balance_history_comparison_takes_a_purchase_on_its_day(
    session, test_user, test_workspace
):
    today = date.today()
    _, purchased = await _purchase_last_month(session, test_user, test_workspace)
    last_month = _previous_month(today)

    history = await get_balance_history(
        session, test_workspace.id, test_user.id,
        month=today.replace(day=1), comparison_months=[last_month],
    )

    assert history.comparison_opening_balance == pytest.approx(0.0)
    by_day = {point.day: point.balance for point in history.comparison or []}
    assert by_day[purchased.day - 1] == pytest.approx(0.0)
    assert by_day[purchased.day] == pytest.approx(-600.0)
    last_day = (today.replace(day=1) - timedelta(days=1)).day
    assert by_day[last_day] == pytest.approx(
        await _balance_at(session, test_workspace.id, today.replace(day=1) - timedelta(days=1))
    )


@pytest.mark.asyncio
async def test_purchase_effects_stay_inside_the_months_asked_for(
    session, test_user, test_workspace
):
    """The baseline reads whole comparison months: a purchase outside them
    moves none of their days."""
    today = date.today()
    _, purchased = await _purchase_last_month(session, test_user, test_workspace)
    last_month = _previous_month(today)
    two_months_ago = _previous_month(last_month)

    inside = await _installment_purchase_effects_by_date(
        session, test_workspace.id, two_months_ago, today.replace(day=1),
        month_starts=[two_months_ago, last_month],
    )
    outside = await _installment_purchase_effects_by_date(
        session, test_workspace.id, two_months_ago, today.replace(day=1),
        month_starts=[two_months_ago],
    )

    assert inside == {purchased: pytest.approx(-400.0)}
    assert outside == {}


@pytest.mark.asyncio
async def test_calendar_ends_today_on_the_provider_balance(
    session, test_user, test_workspace
):
    """The calendar starts from the day before its grid and walks the rows: a
    purchase made inside the grid brings its future installments on its day,
    so today ends on the provider balance."""
    today = date.today()
    purchased = today - timedelta(days=min(today.day - 1, 3))
    card = await _card(session, test_user, test_workspace, balance="400", credit_limit="5000")
    await _charge(session, card, 200, today + timedelta(days=30), purchased=purchased, number=2)
    await _charge(session, card, 200, today + timedelta(days=60), purchased=purchased, number=3)

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=today.replace(day=1)
    )

    ending = {day.date: day.ending_balance for day in calendar.days}
    assert ending[today] == pytest.approx(-400.0)
    assert ending[today] == pytest.approx(
        await _balance_at(session, test_workspace.id, today, include_pending=True)
    )


@pytest.mark.asyncio
async def test_balance_history_keeps_an_earlier_purchase_in_its_opening(
    session, test_user, test_workspace
):
    """A purchase made before the month is already in its opening snapshot,
    so the curve does not take it on a second time."""
    today = date.today()
    month = _previous_month(today)
    purchased = month - timedelta(days=20)
    card = await _card(session, test_user, test_workspace, balance="400", credit_limit="5000")
    await _charge(session, card, 200, today + timedelta(days=30), purchased=purchased, number=2)
    await _charge(session, card, 200, today + timedelta(days=60), purchased=purchased, number=3)

    history = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month,
        comparison_months=[_previous_month(month)],
    )

    assert history.opening_balance == pytest.approx(-400.0)
    assert history.current[-1].balance == pytest.approx(-400.0)


@pytest.mark.asyncio
async def test_a_manual_card_counts_its_rows_on_their_own_dates(
    session, test_user, test_workspace
):
    """A manual card's balance is its rows, never a provider number: a
    published limit on it adds nothing on the purchase day."""
    today = date.today()
    month = _previous_month(today)
    purchased = month + timedelta(days=10)
    card = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Manual card", type="credit_card", balance=Decimal("0"),
        credit_limit=Decimal("5000"), currency=test_user.primary_currency or "BRL",
    )
    session.add(card)
    await session.commit()
    await _charge(session, card, 200, purchased, purchased=purchased, number=1, status="posted")
    await _charge(
        session, card, 200, today + timedelta(days=30), purchased=purchased, number=2,
        status="posted",
    )

    history = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month,
        comparison_months=[_previous_month(month)],
    )

    assert history.current[-1].balance == pytest.approx(-200.0)
    assert history.current[-1].balance == pytest.approx(
        await _balance_at(session, test_workspace.id, today.replace(day=1) - timedelta(days=1))
    )


@pytest.mark.asyncio
async def test_a_foreign_installment_comes_off_at_its_account_value(
    session, test_user, test_workspace
):
    """A row in another currency counts at its value in the card's currency
    (ADR 0027), as everywhere else in a balance."""
    today = date.today()
    card = await _card(session, test_user, test_workspace, balance="500", credit_limit="5000")
    other = "USD" if card.currency != "USD" else "EUR"
    await _charge(
        session, card, 100, today + timedelta(days=30),
        purchased=today - timedelta(days=5), number=2,
        currency=other, amount_account="500",
    )

    cutoff = today - timedelta(days=10)
    assert await _account_balance_at(session, card, cutoff) == pytest.approx(0.0)
    batched = await _account_balances_at(session, [card], [cutoff])
    assert batched[(card.id, cutoff)] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_net_worth_report_leaves_out_installments_bought_later(
    session, test_user, test_workspace
):
    from app.services.report_service import get_net_worth_report

    today = date.today()
    purchased = min(today, today.replace(day=1) + timedelta(days=1))
    card = await _card(session, test_user, test_workspace, balance="400", credit_limit="5000")
    await _charge(session, card, 200, today + timedelta(days=30), purchased=purchased, number=2)
    await _charge(session, card, 200, today + timedelta(days=60), purchased=purchased, number=3)

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=3, currency=card.currency
    )

    assert [p.value for p in report.trend[:-1]] == pytest.approx([0.0] * (len(report.trend) - 1))
    assert report.trend[-1].value == pytest.approx(-400.0)


@pytest.mark.asyncio
async def test_a_comparison_month_whose_only_change_is_a_purchase_is_drawn(
    session, test_user, test_workspace
):
    """A comparison month with no row of its own still moves by the future
    installments of a purchase made in it, so it has a curve."""
    today = date.today()
    last_month = _previous_month(today)
    purchased = last_month + timedelta(days=10)
    card = await _card(session, test_user, test_workspace, balance="400", credit_limit="5000")
    await _charge(session, card, 200, today + timedelta(days=30), purchased=purchased, number=2)
    await _charge(session, card, 200, today + timedelta(days=60), purchased=purchased, number=3)

    history = await get_balance_history(
        session, test_workspace.id, test_user.id,
        month=today.replace(day=1), comparison_months=[last_month],
    )

    assert history.comparison is not None
    by_day = {point.day: point.balance for point in history.comparison}
    assert by_day[purchased.day - 1] == pytest.approx(0.0)
    assert by_day[purchased.day] == pytest.approx(-400.0)


@pytest.mark.asyncio
async def test_purchase_effects_convert_a_day_once_per_currency(
    session, test_user, test_workspace
):
    """Installments of a purchase on a card in another currency are summed
    before the conversion, as the snapshot is, so per-row rounding does not
    build up on the purchase day."""
    from app.models.fx_rate import FxRate
    from app.services.fx_rate_service import RateBook
    from app.services.loan_schedule import add_months

    today = date.today()
    primary = test_user.primary_currency or "BRL"
    foreign = "EUR" if primary != "EUR" else "GBP"
    session.add(FxRate(base_currency="USD", quote_currency=foreign, date=today,
                       rate=Decimal("7"), source="test"))
    if primary != "USD":
        session.add(FxRate(base_currency="USD", quote_currency=primary, date=today,
                           rate=Decimal("1"), source="test"))
    await session.commit()
    card = await _card(session, test_user, test_workspace, balance="399.96", credit_limit="5000")
    card.currency = foreign
    await session.commit()
    # A day no later than the 28th, so no installment is clamped to a
    # shorter month whatever day the test runs.
    purchased = today.replace(day=1) - timedelta(days=4)
    # Twelve installments, all dated after today.
    first = 2 if add_months(purchased, 1) > today else 3
    for number in range(first, first + 12):
        await _charge(
            session, card, "33.33", add_months(purchased, number - 1),
            purchased=purchased, number=number,
        )

    effects = await _installment_purchase_effects_by_date(
        session, test_workspace.id, purchased, today + timedelta(days=1),
        primary_currency_hint=primary,
    )
    whole, _ = await RateBook(session).convert(Decimal("-399.96"), foreign, primary)

    # Converted row by row the day would read 12 x -4.76 = -57.12.
    assert effects == {purchased: pytest.approx(float(whole))}
    assert float(whole) == pytest.approx(-57.14)


@pytest.mark.asyncio
async def test_a_month_end_purchase_stays_on_its_day(session, test_user, test_workspace):
    """A series bought on the 31st has installments on shorter months' last
    day. Their dates moved back fall in the purchase's own month, a day or
    more early, so the stored purchase date wins and the whole series lands
    on one day."""
    from app.services.loan_schedule import add_months

    today = date.today()
    # The last 31st before today, at least a month back.
    month = _previous_month(today)
    while True:
        try:
            purchased = month.replace(day=31)
            break
        except ValueError:
            month = _previous_month(month)
    card = await _card(session, test_user, test_workspace, balance="1000", credit_limit="5000")
    for number in range(2, 12):
        on = add_months(purchased, number - 1)
        if on > today:
            await _charge(session, card, 100, on, purchased=purchased, number=number)

    effects = await _installment_purchase_effects_by_date(
        session, test_workspace.id, purchased.replace(day=1), purchased + timedelta(days=1),
    )

    assert list(effects) == [purchased]


@pytest.mark.asyncio
async def test_a_series_entered_by_hand_on_a_connected_card_is_not_held(
    session, test_user, test_workspace
):
    """The provider's balance holds only the installments it sent. A series
    the user entered by hand (source manual) is not in it, so a past snapshot
    keeps it out as before and no curve applies it on its purchase day."""
    today = date.today()
    purchased = today - timedelta(days=5)
    card = await _card(session, test_user, test_workspace, balance="0", credit_limit="5000")
    for number, months_ahead in ((1, 1), (2, 2)):
        await _charge(
            session, card, 200, today.replace(day=1) + timedelta(days=32 * months_ahead),
            purchased=purchased, number=number, source="manual",
        )

    before = await _account_balance_at(session, card, today - timedelta(days=10))
    effects = await _installment_purchase_effects_by_date(
        session, test_workspace.id, purchased - timedelta(days=1), today + timedelta(days=1),
    )

    assert before == pytest.approx(0.0)
    assert effects == {}
