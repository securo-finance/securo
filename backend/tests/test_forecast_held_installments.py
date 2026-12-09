"""Forecasts of a connected card whose provider balance holds its future
installments.

Today's balance of such a card already counts every installment dated after
today (#473, #1554). A forecast must not take those installments off again on
their dates. The cash views (cash flow, the dashboard's projected balance)
move them out of the starting balance and let each one leave on its date; the
balance curve and the calendar start from the real balance and skip them.
Projections of income and expense still list each one in its own month.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest
from sqlalchemy import select, update

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.fx_rate import FxRate
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.services.dashboard_service import get_balance_history, get_summary
from app.services.loan_schedule import add_months
from app.services.report_service import get_cash_flow_report
from app.services.transaction_calendar_service import get_transaction_calendar


async def _card(
    session, user, workspace, *, credit_limit: Optional[str], connected: bool = True,
    balance: str = "400",
) -> Account:
    connection_id = None
    if connected:
        conn = BankConnection(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
            external_id=f"ext-{uuid.uuid4().hex[:8]}", institution_name="Card Bank",
            credentials={}, status="active",
            last_sync_at=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc),
        )
        session.add(conn)
        await session.flush()
        connection_id = conn.id
    card = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        connection_id=connection_id, name="Card", type="credit_card",
        balance=Decimal(balance if connected else "0"),
        credit_limit=Decimal(credit_limit) if credit_limit is not None else None,
        currency=user.primary_currency or "BRL",
    )
    session.add(card)
    await session.commit()
    return card


async def _installments(
    session, card: Account, *, status: str = "pending", source: str = "sync"
) -> list[date]:
    """Installments 2 and 3 of 200 of a purchase made five days ago, dated
    one and two months from today."""
    today = date.today()
    purchased = today - timedelta(days=5)
    dates = [add_months(today, 1), add_months(today, 2)]
    for number, on in zip((2, 3), dates):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
            account_id=card.id, description=f"Purchase {number}/3",
            amount=Decimal("200"), date=on, type="debit", source=source,
            currency=card.currency, status=status,
            installment_number=number, total_installments=3,
            installment_purchase_date=purchased,
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()
    return dates


def _next_month() -> date:
    return add_months(date.today().replace(day=1), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
@pytest.mark.parametrize(("offset", "expected"), [(0, 0.0), (1, -200.0), (2, -400.0), (3, -400.0)])
async def test_projected_balance_takes_only_the_installments_billed_by_then(
    session, test_user, test_workspace, status, offset, expected
):
    """The projection starts without the installments the card's balance
    holds (-400 + 400) and takes off those billed by the month's end."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status=status)
    month = add_months(date.today().replace(day=1), offset)

    summary = await get_summary(session, test_workspace.id, test_user.id, month=month)

    assert summary.total_balance[card.currency] == pytest.approx(-400.0)
    assert summary.projected_balance[card.currency] == pytest.approx(expected)
    if offset == 1:
        # Still an expense of the month it is billed in.
        assert summary.projected_expenses == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_projected_balance_leaves_a_closed_cards_installments_in(
    session, test_user, test_workspace
):
    """A card closed after the balance date still counts on that date, but
    the projection applies none of its rows: its installments stay in."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card)
    card.is_closed = True
    card.closed_at = datetime.now(timezone.utc) - timedelta(days=1)
    await session.commit()

    summary = await get_summary(
        session, test_workspace.id, test_user.id, month=_next_month(),
        balance_date=date.today() - timedelta(days=3),
    )

    assert summary.projected_balance[card.currency] == pytest.approx(
        summary.total_balance[card.currency]
    )


@pytest.mark.asyncio
async def test_projected_balance_from_a_past_balance_date_takes_installments_off_once(
    session, test_user, test_workspace
):
    """Bought after the balance date, the installments are not in that day's
    balance; the projection takes off only the one the month bills."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card)  # bought five days ago

    summary = await get_summary(
        session, test_workspace.id, test_user.id, month=_next_month(),
        balance_date=date.today() - timedelta(days=10),
    )

    assert summary.total_balance[card.currency] == pytest.approx(0.0)
    assert summary.projected_balance[card.currency] == pytest.approx(-200.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("credit_limit", "connected", "expected"),
    [
        # Debt derived from bills (#1254): the installments are not in it yet.
        (None, True, -600.0),
        # A manual card owes a row from its date on.
        ("5000", False, -200.0),
    ],
)
async def test_projected_balance_still_applies_installments_no_balance_holds(
    session, test_user, test_workspace, credit_limit, connected, expected
):
    card = await _card(
        session, test_user, test_workspace, credit_limit=credit_limit, connected=connected
    )
    await _installments(session, card)

    summary = await get_summary(session, test_workspace.id, test_user.id, month=_next_month())

    assert summary.projected_balance[card.currency] == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
async def test_cash_flow_takes_each_held_installment_off_in_its_own_month(
    session, test_user, test_workspace, status
):
    """The walk starts without the installments the card's balance holds
    (-400 + 400) and each one leaves in the month it is billed in."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    dates = await _installments(session, card, status=status)

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(0.0)
    assert report.meta.held_installments == pytest.approx(400.0)
    assert totals["projectedExpenses"] == pytest.approx(400.0)
    assert totals["endingBalance"] == pytest.approx(-400.0)
    trend = {p.date: p.value for p in report.trend}
    assert trend[f"{dates[0]:%Y-%m}"] == pytest.approx(-200.0)
    assert trend[f"{dates[1]:%Y-%m}"] == pytest.approx(-400.0)


@pytest.mark.asyncio
async def test_cash_flow_takes_a_foreign_cards_installments_out_at_the_walks_rate(
    session, test_user, test_workspace
):
    """The start loses what the walk puts back (the rows' stamped primary
    amounts, not today's rate), so the forecast ends on the debt."""
    session.add(FxRate(
        base_currency="USD", quote_currency=test_user.primary_currency or "BRL",
        date=date.today(), rate=Decimal("5"), source="test",
    ))
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    card.currency = "USD"
    await session.commit()
    await _installments(session, card, status="posted")
    await session.execute(
        update(Transaction).where(Transaction.account_id == card.id)
        .values(amount_primary=Decimal("800"))
    )
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly",
        test_user.primary_currency or "BRL",
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(-2000.0 + 1600.0)
    assert totals["endingBalance"] == pytest.approx(-2000.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
@pytest.mark.parametrize("months", [6, 1])
async def test_cash_flow_keeps_installments_the_walk_skips_in_the_start(
    session, test_user, test_workspace, status, months
):
    """Installments in a category treated as a transfer never enter the walk,
    so they stay in the starting balance, inside the chart or past its end
    (a one-month chart ends before the second one)."""
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transfer", icon="x", color="#000000", treat_as_transfer=True,
    )
    session.add(category)
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status=status)
    await session.execute(
        update(Transaction).where(Transaction.account_id == card.id)
        .values(category_id=category.id)
    )
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, months, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(-400.0)
    assert totals["endingBalance"] == pytest.approx(-400.0)
    assert report.meta.held_installments is None


@pytest.mark.asyncio
async def test_a_collection_leaves_other_cards_installments_out(
    session, test_user, test_workspace
):
    other = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, other)
    card = await _card(session, test_user, test_workspace, credit_limit="5000", balance="1000")

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency,
        account_ids=[card.id],
    )
    summary = await get_summary(
        session, test_workspace.id, test_user.id, month=_next_month(), account_ids=[card.id]
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(-1000.0)
    assert totals["endingBalance"] == pytest.approx(-1000.0)
    assert summary.projected_balance == pytest.approx({card.currency: -1000.0})


@pytest.mark.asyncio
async def test_a_future_month_curve_starts_on_the_provider_balance(
    session, test_user, test_workspace
):
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card)
    month = add_months(_next_month(), 1)

    history = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month,
        comparison_months=[add_months(month, -1)],
    )

    assert history.opening_balance == pytest.approx(-400.0)
    assert history.current[-1].balance == pytest.approx(-400.0)


@pytest.mark.asyncio
async def test_calendar_lists_held_installments_without_moving_the_balance(
    session, test_user, test_workspace
):
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    dates = await _installments(session, card)
    month = add_months(_next_month(), 1)

    calendar = await get_transaction_calendar(session, test_workspace.id, test_user.id, month=month)

    days = {day.date: day for day in calendar.days}
    assert all(day.ending_balance == pytest.approx(-400.0) for day in calendar.days)
    shown = [day for on, day in days.items() if on in dates]
    assert shown and all(day.items and day.projected_expense == pytest.approx(200.0) for day in shown)


@pytest.mark.asyncio
@pytest.mark.parametrize(("credit_limit", "connected"), [(None, True), ("5000", False)])
async def test_cash_flow_walk_still_applies_installments_no_balance_holds(
    session, test_user, test_workspace, credit_limit, connected
):
    card = await _card(
        session, test_user, test_workspace, credit_limit=credit_limit, connected=connected
    )
    await _installments(session, card, status="posted")

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["endingBalance"] == pytest.approx(totals["startingBalance"] - 400.0)
    assert report.meta.held_installments is None


async def _future_charge_naming_no_purchase(session, card: Account) -> None:
    session.add(Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, description="Future charge", amount=Decimal("50"),
        date=add_months(date.today(), 1), type="debit", source="sync",
        currency=card.currency, status="posted",
        installment_number=2, total_installments=3,
        created_at=datetime.now(timezone.utc),
    ))
    await session.commit()


@pytest.mark.asyncio
async def test_a_future_row_naming_no_purchase_still_moves_the_forecasts(
    session, test_user, test_workspace
):
    """Only rows that say which purchase they belong to are taken as held,
    as in the past snapshots (#1554)."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _future_charge_naming_no_purchase(session, card)

    summary = await get_summary(session, test_workspace.id, test_user.id, month=_next_month())
    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency
    )

    assert summary.projected_balance[card.currency] == pytest.approx(-450.0)
    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["endingBalance"] == pytest.approx(-450.0)


@pytest.mark.asyncio
async def test_cash_flow_walks_a_past_installment_back_out_of_last_month(
    session, test_user, test_workspace
):
    """An installment dated today or earlier is a real movement: the walk
    back from today's balance still takes it out of last month."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    purchased = date.today().replace(day=1)
    session.add(Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, description="Purchase 1/3", amount=Decimal("200"),
        date=purchased, type="debit", source="sync", currency=card.currency,
        status="posted", installment_number=1, total_installments=3,
        installment_purchase_date=purchased, created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency
    )

    last_month = f"{add_months(purchased, -1):%Y-%m}"
    assert [p.value for p in report.trend if p.date == last_month] == [pytest.approx(-200.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", [0, 1])
async def test_netted_curve_takes_a_held_installments_reimbursed_part_out(
    session, test_user, test_workspace, which
):
    """A held installment linked to a reimbursement stays whole in the
    starting balance, so netting still takes its linked part out (ADR 0033):
    the netted curve ends where the real one does. ``which`` puts the
    installment before the month shown (carried) or inside it."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    dates = await _installments(session, card)
    anchor = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == card.id, Transaction.date == dates[which]
        )
    )).scalar_one()
    checking = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Checking", type="checking", balance=Decimal("0"), currency=card.currency,
    )
    session.add(checking)
    await session.flush()
    payback = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=checking.id, description="Payback", amount=Decimal("200"),
        date=date.today() - timedelta(days=1), type="credit", source="manual",
        currency=card.currency, status="posted", created_at=datetime.now(timezone.utc),
    )
    session.add(payback)
    await session.flush()
    session.add(ReimbursementAllocation(
        workspace_id=test_workspace.id, anchor_id=anchor.id,
        counterpart_id=payback.id, amount=Decimal("200"),
    ))
    await session.commit()
    month = add_months(_next_month(), 1)

    real = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month,
        comparison_months=[add_months(month, -1)], netting=False,
    )
    netted = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month,
        comparison_months=[add_months(month, -1)],
    )

    assert netted.netted is True
    assert real.current[-1].balance == pytest.approx(-200.0)
    assert netted.current[-1].balance == pytest.approx(real.current[-1].balance)


@pytest.mark.asyncio
async def test_accrual_cash_flow_takes_out_an_installment_billed_past_the_chart(
    session, test_user, test_workspace
):
    """In accrual mode the walk dates a row by its bill. An installment dated
    inside the chart but billed after it is taken out of the start too, so
    the start leaves out every held installment and the end keeps the one
    the chart never bills."""
    from app.services import admin_service

    await admin_service.set_app_setting(session, "credit_card_accounting_mode", "accrual")
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status="posted")
    last = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == card.id, Transaction.installment_number == 3
        )
    )).scalar_one()
    last.effective_date = add_months(last.date, 3)
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 2, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert report.meta.held_installments == pytest.approx(400.0)
    assert totals["startingBalance"] == pytest.approx(0.0)
    assert totals["endingBalance"] == pytest.approx(-200.0)


@pytest.mark.asyncio
async def test_cash_flow_takes_a_pending_installment_off_once_when_billed_before_its_date(
    session, test_user, test_workspace
):
    """A pending row is walked on its bill date. Billed inside the chart but
    dated after it, it is taken out of the start once, not also as past the
    chart."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status="pending")
    last = (await session.execute(select(Transaction).where(
        Transaction.account_id == card.id, Transaction.installment_number == 3
    ))).scalar_one()
    last.date = add_months(date.today(), 4)
    last.effective_date = last.date
    last.effective_bill_date = add_months(date.today(), 1)
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 2, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert report.meta.held_installments == pytest.approx(400.0)
    assert totals["startingBalance"] == pytest.approx(0.0)
    assert totals["endingBalance"] == pytest.approx(-400.0)


@pytest.mark.asyncio
async def test_accrual_cash_flow_keeps_a_past_dated_installment_in_the_start(
    session, test_user, test_workspace
):
    """An installment dated today or earlier is debt today, whatever its bill
    date: it stays in the start."""
    from app.services import admin_service

    await admin_service.set_app_setting(session, "credit_card_accounting_mode", "accrual")
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status="posted")
    first = (await session.execute(select(Transaction).where(
        Transaction.account_id == card.id, Transaction.installment_number == 2
    ))).scalar_one()
    first.date = date.today() - timedelta(days=1)
    first.effective_date = add_months(date.today(), 4)
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 2, "monthly", card.currency
    )

    assert report.meta.held_installments == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_cash_flow_nets_a_held_credit_installment(session, test_user, test_workspace):
    """A refunded installment nets against the debt: nothing is left out, so
    there is nothing to label."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status="posted")
    refund = (await session.execute(select(Transaction).where(
        Transaction.account_id == card.id, Transaction.installment_number == 3
    ))).scalar_one()
    refund.type = "credit"
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency
    )

    assert report.meta.held_installments is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
async def test_a_series_entered_by_hand_on_a_connected_card_still_moves_the_forecasts(
    session, test_user, test_workspace, status
):
    """Only installments the provider sent are in its balance. A series the
    user entered by hand is not, so every forecast applies it on its date."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000", balance="0")
    await _installments(session, card, status=status, source="manual")
    month = add_months(_next_month(), 1)

    summary = await get_summary(session, test_workspace.id, test_user.id, month=_next_month())
    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 6, "monthly", card.currency
    )
    history = await get_balance_history(
        session, test_workspace.id, test_user.id, month=month,
        comparison_months=[add_months(month, -1)],
    )

    assert summary.projected_balance[card.currency] == pytest.approx(-200.0)
    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(0.0)
    assert totals["endingBalance"] == pytest.approx(-400.0)
    assert report.meta.held_installments is None
    assert history.current[-1].balance == pytest.approx(-400.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
@pytest.mark.parametrize("months", [6, 1])
async def test_cash_flow_takes_out_only_the_counted_lines_of_a_split_installment(
    session, test_user, test_workspace, status, months
):
    """Each installment of 200 is split 150 to a category treated as a
    transfer and 50 to spending. The walk applies 50 of each, so only 50 of
    each leaves the start, inside the chart or past its end."""
    transfer = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transfer", icon="x", color="#000000", treat_as_transfer=True,
    )
    spend = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Spend", icon="x", color="#000000",
    )
    session.add_all([transfer, spend])
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status=status)
    for tx in (await session.execute(
        select(Transaction).where(Transaction.account_id == card.id)
    )).scalars():
        tx.has_category_lines, tx.category_id = True, None
        session.add_all([
            TransactionCategoryLine(
                id=uuid.uuid4(), transaction_id=tx.id, category_id=transfer.id,
                amount=Decimal("150"), position=0,
            ),
            TransactionCategoryLine(
                id=uuid.uuid4(), transaction_id=tx.id, category_id=spend.id,
                amount=Decimal("50"), position=1,
            ),
        ])
    await session.commit()
    workspace_id, user_id, currency = test_workspace.id, test_user.id, card.currency
    session.expire_all()

    report = await get_cash_flow_report(session, workspace_id, user_id, months, "monthly", currency)

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(-300.0)
    assert totals["endingBalance"] == pytest.approx(-400.0 if months == 6 else -350.0)
    assert report.meta.held_installments == pytest.approx(100.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("months", [6, 1])
async def test_cash_flow_keeps_installments_left_out_of_pnl_in_the_start(
    session, test_user, test_workspace, months
):
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card)
    await session.execute(
        update(Transaction).where(Transaction.account_id == card.id)
        .values(exclude_from_pnl=True)
    )
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, months, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == pytest.approx(-400.0)
    assert report.meta.held_installments is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
async def test_cash_flow_start_does_not_move_with_the_horizon_on_a_foreign_card(
    session, test_user, test_workspace, status
):
    """An installment the chart bills and one it leaves past its end come
    out of the start at the same value (the row's stamp, not today's rate),
    so changing only the horizon keeps the starting balance."""
    primary = test_user.primary_currency or "BRL"
    session.add(FxRate(
        base_currency="USD", quote_currency=primary,
        date=date.today(), rate=Decimal("5"), source="test",
    ))
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    card.currency = "USD"
    await session.commit()
    await _installments(session, card, status=status)
    await session.execute(
        update(Transaction).where(Transaction.account_id == card.id)
        .values(amount_primary=Decimal("800"))
    )
    await session.commit()

    starts, held = [], []
    for months in (6, 1):  # the second installment is past a one-month chart
        report = await get_cash_flow_report(
            session, test_workspace.id, test_user.id, months, "monthly", primary
        )
        totals = {b.key: b.value for b in report.summary.breakdowns}
        starts.append(totals["startingBalance"])
        held.append(report.meta.held_installments)

    assert starts == [pytest.approx(-2000.0 + 1600.0)] * 2
    assert held == [pytest.approx(1600.0)] * 2


@pytest.mark.asyncio
async def test_cash_flow_start_has_no_sub_cent_residual(session, test_user, test_workspace):
    """A card whose whole debt is held installments starts at exactly zero,
    not at a float residual below it that would read as already negative."""
    card = await _card(
        session, test_user, test_workspace, credit_limit="5000", balance="0.8"
    )
    today = date.today()
    # In floats, -0.8 - (-0.1 - 0.7) is -1.1e-16, not zero.
    for number, amount in ((2, "0.1"), (3, "0.7")):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
            account_id=card.id, description=f"Purchase {number}/3",
            amount=Decimal(amount), date=add_months(today, number + 6), type="debit",
            source="sync", currency=card.currency, status="posted",
            installment_number=number, total_installments=3,
            installment_purchase_date=today - timedelta(days=5),
            created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 1, "monthly", card.currency
    )

    totals = {b.key: b.value for b in report.summary.breakdowns}
    assert totals["startingBalance"] == 0
    assert report.meta.runway_date is None


@pytest.mark.asyncio
async def test_an_installment_number_past_the_calendar_does_not_break_the_forecasts(
    session, test_user, test_workspace
):
    """A provider row numbered 32767 would date its purchase before year 1.
    Neither the dashboard projection nor the cash flow needs that date, and
    a past snapshot keeps the date the provider sent."""
    card = await _card(session, test_user, test_workspace, credit_limit="5000")
    await _installments(session, card, status="posted")
    await session.execute(
        update(Transaction).where(Transaction.account_id == card.id)
        .values(installment_number=32767, total_installments=32767)
    )
    await session.commit()

    summary = await get_summary(session, test_workspace.id, test_user.id, month=_next_month())
    report = await get_cash_flow_report(
        session, test_workspace.id, test_user.id, 1, "monthly", card.currency
    )
    past = await get_summary(
        session, test_workspace.id, test_user.id, month=_next_month(),
        balance_date=date.today() - timedelta(days=3),
    )

    assert summary.projected_balance[card.currency] == pytest.approx(-200.0)
    assert report.meta.held_installments == pytest.approx(400.0)
    assert past.projected_balance[card.currency] is not None
