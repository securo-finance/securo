"""One month on one sheet: what came in, the fixed bills, the card bills and
everything else that left the accounts, each with what is already settled and
what is still waiting.

It follows the money of the accounts, not the spending the dashboard's cards
show: a card counts once, by the bill due in the month, and its purchases are
not listed. Transfers, investments and ignored rows stay out, by the same
filters as every other total (`_query_filters`). What they moved is told as
one amount, `outside`, so the sheet always ends on the real account balance.
A bill counts in a month's result only by what left the accounts in it, and a
payment made in another month than its bill's is told in `outside`. So is the
part of a row that reimburses another one (ADR 0033), which is neither income
nor money back on spending; the spending it paid back stays whole.

The month is the workspace's financial month (ADR 0105). It is named by its key
date, the first of a calendar month, which is what steps from one month to the
next and what the projections are asked for; `_Months` gives the days it covers.
A card's own bills stay on the calendar, by their due date, so they are read one
calendar month at a time: a financial month can take in two of them.
"""

import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from itertools import groupby
from typing import Literal, NamedTuple, Optional

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.app_clock import app_timezone, app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.payee import Payee
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.month_sheet import (
    MonthSheet,
    MonthSheetDay,
    MonthSheetOutside,
    MonthSheetRow,
    MonthSheetSection,
)
from app.services import dashboard_service, financial_month
from app.services._query_filters import (
    money_back_amount,
    money_back_ids,
    counts_as_pnl,
    is_not_ignored,
    line_amount,
    line_category_id,
    line_primary_or_amount,
    with_category_lines,
)
from app.services.card_bill_status_service import (
    RECENT_BILL_DAYS,
    CardHistory,
    Settlement,
    get_bill_currencies,
    cycle_close_due_in,
    get_bill_settlements,
    get_credit_for_month,
    get_listed_credits,
)
from app.services.card_credits import _CARD_PAYMENT_WORDS, is_card_payment_credit, tx_amount_in_account_currency
from app.services.fx_rate_service import convert_or_none
from app.services.reimbursement_netting import live_allocations_for, reimbursement_share_fractions
from app.services.text_similarity import normalize_words
from app.services.viewer_currency import viewer_currency

ZERO = Decimal("0")
_CENT = Decimal("0.01")
#: Words of a card's bill payment, as `normalize_words` gives them.
_CARD_WORDS = frozenset({"card", "cartao", "tarjeta", "fatura"})
_PAYMENT_WORDS = _CARD_PAYMENT_WORDS | {"bill", "pago", "pay"}
_NAME_FILLERS = frozenset({"credit", "credito", "crédito", "de", "do", "da", "of", "del", "la"})
#: A balance further ahead than this would be a guess built on guesses.
_FURTHEST_BALANCE = timedelta(days=366)
#: What is planned on a card for the bill due in a month: due dates and amounts.
_PlannedFor = Callable[[date, date], Awaitable[Sequence[tuple[date, Decimal]]]]


def _section(rows: Iterable[MonthSheetRow]) -> MonthSheetSection:
    ordered = sorted(rows, key=lambda row: (row.date, row.description.lower()))
    return MonthSheetSection(
        rows=ordered,
        total=sum(
            (row.amount - row.paid_outside_month for row in ordered if not row.unconverted_currency),
            ZERO,
        ),
    )


@dataclass(frozen=True)
class _Months:
    """The workspace's financial months, each named by its key date."""

    rule: financial_month.FinancialMonthRule

    def of(self, day: date) -> date:
        return financial_month.key_date(financial_month.month_of(self.rule, day))

    def bounds(self, month: date) -> tuple[date, date]:
        """The first day of a key's month and the first day after it."""
        span = financial_month.resolve(self.rule, month, month)
        return span.start, span.end + timedelta(days=1)


async def get_month_sheet(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
) -> MonthSheet:
    today = app_today()
    months = _Months(await financial_month.load_rule(session, workspace_id))
    month = month.replace(day=1) if month else months.of(today)
    this_month = months.of(today)
    start, end = months.bounds(month)
    user = await session.get(User, user_id)
    currency = user.primary_currency if user else get_settings().default_currency

    history = CardHistory()

    async def build(
        of: date, unpaid: Optional["_Owed"] = None
    ) -> tuple[MonthSheet, "_Owed", "_Owed"]:
        return await _movements(
            session, workspace_id, user_id, months, of, account_ids, currency, history, unpaid
        )

    async def cash(on: date) -> Decimal:
        return await _cash_balance(session, workspace_id, on, account_ids, currency)

    if month > this_month:
        near = month <= this_month + _FURTHEST_BALANCE
        # A month ahead opens with what the months before it should leave. The
        # bills they left unpaid are out of it, and a later payment is theirs.
        # What they pay beyond their bills comes off the bills that follow.
        opening = await cash(today) if near else ZERO
        unpaid: Optional[_Owed] = None
        step = this_month
        while near and step < month:
            before, _, unpaid = await build(step, unpaid)
            opening += _still_to_move(before)
            step = _next_month(step)
        sheet, _, _ = await build(month, unpaid)
        sheet.result = _net(sheet, lambda row: row.amount - row.paid_outside_month)
        if not near:
            return sheet
        sheet.opening_balance = opening
        sheet.expected_balance = opening + _still_to_move(sheet)
        return sheet

    sheet, paid, _ = await build(month)
    sheet.opening_balance = await cash(start - timedelta(days=1))
    until = min(today, end - timedelta(days=1))
    sheet.balance = await cash(until)
    sheet.days = await _days(session, workspace_id, account_ids, start, until, sheet.balance, cash)
    sheet.outside_items += await _outside_items(
        session, workspace_id, account_ids, start, until, currency, paid, months.bounds(this_month)[0],
    )
    # What no payment in the month accounts for did not leave in it.
    for row in sheet.cards.rows:
        if not row.unconverted_currency:
            elsewhere = paid.take(row.settled_amount - row.paid_outside_month, row.account_id)
            row.paid_outside_month += elsewhere
            sheet.cards.total -= elsewhere
    sheet.result = _net(sheet, _moved)
    sheet.outside = sheet.balance - sheet.opening_balance - sheet.result
    # What moved the balance and nothing names.
    if rest := sheet.outside - sum((item.amount for item in sheet.outside_items), ZERO):
        sheet.outside_items.append(MonthSheetOutside(name=None, amount=rest))
    if month == this_month:
        sheet.expected_balance = sheet.balance + _still_to_move(sheet)
    return sheet


def _next_month(start: date) -> date:
    return (start + timedelta(days=32)).replace(day=1)


def _net(
    sheet: MonthSheet, amount: Callable[[MonthSheetRow], Decimal], *, unconverted: bool = False
) -> Decimal:
    """Income less everything else, each row counted by ``amount``. Rows without
    a rate are left out unless ``amount`` is already in the sheet's currency."""
    def total(*sections: MonthSheetSection) -> Decimal:
        return sum(
            (amount(row) for section in sections for row in section.rows
             if unconverted or not row.unconverted_currency),
            ZERO,
        )

    return total(sheet.income) - total(sheet.fixed, sheet.cards, sheet.variable)


def _moved(row: MonthSheetRow) -> Decimal:
    """The part of a row that is already in the account balance."""
    if row.kind == "card":
        return row.settled_amount - row.paid_outside_month
    # What is left is at the balance's rate, which can differ from the row's.
    return ZERO if row.remaining else row.amount


def _still_to_move(sheet: MonthSheet) -> Decimal:
    """What the month still does to the balance."""
    return _net(sheet, lambda row: row.remaining, unconverted=True) + sum(
        (item.amount for item in sheet.outside_ahead), ZERO
    )


def _in_balance(tx: Transaction, account: Account, today: date, month_start: date) -> bool:
    """Whether the account balance already holds the row.

    A posted row is in it from its date on, whether or not the person marked
    it as paid, so the mark never moves the balance. A connected account's
    balance is the bank's, which counts what is pending there too; a row of our
    own making, from a schedule, is not in it (as in the dashboard's forecast).
    Only today's balance is the bank's: a past month's is worked back from it
    without what is pending, so only what is dated from ``month_start``, the
    first day of the current month, counts."""
    if tx.date > today:
        return False
    return tx.status == "posted" or (
        account.connection_id is not None
        and tx.source != "recurring"
        and tx.date >= month_start
    )


async def _cash_balance(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    on: date,
    account_ids: Optional[list[uuid.UUID]],
    currency: str,
) -> Decimal:
    """The available balance the dashboard shows, at the end of a day."""
    buckets = await dashboard_service._total_balance_by_currency(
        session, workspace_id, on, account_ids,
        account_types=dashboard_service._CASH_ACCOUNT_TYPES, open_on_cutoff=True,
    )
    total, _ = await dashboard_service._sum_to_primary(session, buckets, currency, on)
    return Decimal(str(total)).quantize(_CENT)


async def _days(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: Optional[list[uuid.UUID]],
    start: date,
    until: date,
    balance: Decimal,
    cash: Callable[[date], Awaitable[Decimal]],
) -> list[MonthSheetDay]:
    """The balance at the end of each day something moved it, read as the
    opening one is: an account counts until it closes, and what is pending
    today stays out of the days before. The last day is always the figure the
    sheet ends on."""
    accounts = [
        account for account in await session.scalars(
            select(Account).where(
                Account.workspace_id == workspace_id,
                Account.type.in_(dashboard_service._CASH_ACCOUNT_TYPES),
            )
        )
        if account_ids is None or account.id in account_ids
    ]
    if not accounts:
        return []
    moved = set(await session.scalars(
        select(Transaction.date).distinct().where(
            Transaction.workspace_id == workspace_id,
            Transaction.account_id.in_([account.id for account in accounts]),
            Transaction.date >= start,
            Transaction.date <= until,
        )
    ))
    for account in accounts:
        closed = account.closed_at if account.is_closed else None
        if closed is None:
            continue
        # SQLite hands timestamps back without a timezone.
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=timezone.utc)
        on = closed.astimezone(app_timezone()).date()
        if start <= on <= until:
            moved.add(on)
    days = [MonthSheetDay(date=day, balance=await cash(day)) for day in sorted(moved)]
    # Today's balance can differ from that snapshot, by what is pending or by
    # today's rate: it gets its own point, and the earlier days keep theirs.
    if days and days[-1].balance != balance:
        if days[-1].date == until:
            days[-1].balance = balance
        else:
            days.append(MonthSheetDay(date=until, balance=balance))
    return days


async def _movements(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    months: _Months,
    month: date,
    account_ids: Optional[list[uuid.UUID]],
    currency: str,
    history: CardHistory,
    unpaid: Optional["_Owed"],
) -> tuple[MonthSheet, "_Owed", "_Owed"]:
    """The month's four sections, without the balances around them, what of
    each credit line's bills was paid in the month, and what of them no payment
    covers yet, with what is paid ahead of later ones. ``unpaid`` is that last
    part of the month before."""
    start, end = months.bounds(month)
    everyone = list(await session.scalars(select(Account).where(Account.workspace_id == workspace_id)))
    accounts = [account for account in everyone if account_ids is None or account.id in account_ids]
    cards = [account for account in accounts if account.type == "credit_card"]
    ledger = {
        account.id: account for account in accounts
        if account.type in dashboard_service._CASH_ACCOUNT_TYPES
    }
    card_ids = {card.id for card in cards}
    card_words = {card.id: _card_name_words(card) for card in cards}
    # Nothing more happens on a closed account, whose balance is not counted.
    still_open = [account_id for account_id, account in ledger.items() if not account.is_closed]

    # A line's payment may be on a card left out of the chosen accounts.
    lines = _credit_lines(cards, everyone)
    line_of = {card.id: line[0].id for line in lines for card in line}
    purchases = await _planned_purchases(
        session, workspace_id, user_id, [card for line in lines for card in line], month
    ) if cards else {}

    async def read_cards(paid_by: Optional[date]) -> list[_CardBills]:
        return [
            state for line in lines
            for state in await _card_bills(
                session, line, months, month, purchases,
                planned_for=lambda card: _planner(session, workspace_id, user_id, months, card),
                paid_by=paid_by, history=history,
            )
        ]

    today = app_today()
    this_month = months.of(today)
    month_start = months.bounds(this_month)[0]
    # A past month's balance ends with it, so later payments have not left it.
    states = await read_cards(end - timedelta(days=1) if end <= today else None)
    billed = [
        (await _bill_row(session, state.card, bill, currency), bill.currency)
        for state in states if state.card.id in card_ids
        for bill in state.bills if bill.total > 0
    ]
    bills = [row for row, _ in billed]
    # What had been paid of each bill before the month began. A month ahead
    # has nothing of its own paid yet.
    if month > this_month:
        for row in bills:
            row.paid_outside_month = row.settled_amount
    elif bills:
        earlier: dict[tuple[uuid.UUID, date], Decimal] = {}
        for state in await read_cards(start - timedelta(days=1)):
            for bill in state.bills:
                # When nothing says how it was paid, nothing says when either.
                if bill.paid is not None and bill.total > 0:
                    row = await _bill_row(session, state.card, bill, currency)
                    earlier[state.card.id, bill.due] = row.settled_amount
        for row in bills:
            row.paid_outside_month = min(
                row.settled_amount, earlier.get((row.account_id, row.date), ZERO)
            )
    carried_of: list[tuple[uuid.UUID, Decimal, str]] = []
    # A payment both sides still hold as pending does not pay the bill yet, but
    # the bank's balance already let it go: the sheet must not take it again.
    pays_in = _PaysIn(
        {card.id: card.currency.upper() for line in lines for card in line},
        await get_bill_currencies(session, line_of) if cards else {},
    )
    pending = _Owed(line_of)
    if month == this_month and cards:
        for card_id, amount, code in await _pending_in_balance(
            session, workspace_id, ledger, set(line_of), pays_in, start, currency
        ):
            pending.add(card_id, amount, code)
    # A bill left unpaid is still to leave the accounts: the current month
    # carries it, and the months ahead open without it.
    carried = []
    if month == this_month:
        for state in states:
            # Nothing more happens on a closed card.
            if state.card.id not in card_ids or state.card.is_closed:
                continue
            for code, (due, left) in state.older.items():
                amount, _ = await convert_or_none(
                    session, left, code, currency, today, allow_fetch=False
                ) if code != currency.upper() else (left, None)
                if amount is None or not (amount := amount.quantize(_CENT)):
                    continue
                if amount := amount - pending.take(amount, state.card.id, code):
                    carried.append(MonthSheetOutside(
                        name=state.card.display_name or state.card.name, date=due, amount=-amount,
                    ))
                    carried_of.append((state.card.id, amount, code))
    for row, code in billed:
        if taken := pending.take(row.remaining, row.account_id, code):
            _settle_more(row, taken)
    paid = _Owed(line_of)
    # What each card's bill on the sheet still owes: a payment to the card
    # counts there, and only what it pays beyond that moves the forecast.
    owed = unpaid or _Owed(line_of)
    # A payment the balance let go beyond the month's bills is ahead of the next.
    owed.keep_ahead(pending)
    if month > this_month:
        # What the months before pay ahead left the forecast there already.
        for row, code in billed:
            if taken := owed.take_ahead(row.remaining, row.account_id, code):
                _settle_more(row, taken)
                row.paid_outside_month += taken
    for row, code in billed:
        # A bill no rate converts is out of the totals, so it takes no payment.
        if not row.unconverted_currency:
            paid.add(row.account_id, row.settled_amount - row.paid_outside_month, code)
        if row.remaining > 0:
            owed.add(row.account_id, row.remaining, code)
    for card_id, amount, code in carried_of:
        owed.add(card_id, amount, code)
    rows, reimbursed, outside = await _ledger_rows(
        session, workspace_id, ledger, card_ids, card_words, owed, pays_in, start, end, currency
    )
    outside += carried
    if month == this_month:
        # What is still pending from before the month has not moved the cash
        # yet: it leaves in this month's forecast, outside its spending, and
        # the months ahead start from there.
        outside += await _outside_ahead(
            session, workspace_id, ledger, card_ids, card_words, owed, pays_in, start, end, currency, {}, {},
            carried=True, month_start=month_start,
        )
    planned, outside_planned = await _projected_rows(
        session, workspace_id, user_id, {account_id: ledger[account_id] for account_id in still_open},
        card_words, owed, pays_in, month, account_ids is None, currency,
    )
    rows += planned
    sheet = MonthSheet(
        month=month,
        start=start,
        end=end - timedelta(days=1),
        today=app_today(),
        currency=currency,
        income=_section(row for row in rows if row.kind == "income"),
        fixed=_section(row for row in rows if row.kind == "fixed"),
        cards=_section(bills),
        variable=_section(row for row in rows if row.kind == "variable"),
        outside_items=reimbursed,
        outside_ahead=sorted(outside + outside_planned, key=lambda item: (item.date or start, item.name or "")),
    )
    return sheet, paid, owed


def _settle_more(row: MonthSheetRow, amount: Decimal) -> None:
    # What is left is at today's rate, and the bill at its own.
    row.settled_amount += _share(row.amount - row.settled_amount, amount / row.remaining)
    row.remaining -= amount
    row.status = "partial" if row.remaining else "settled"


async def _pending_in_balance(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    accounts: dict[uuid.UUID, Account],
    card_ids: set[uuid.UUID],
    pays_in: "_PaysIn",
    start: date,
    currency: str,
) -> list[tuple[uuid.UUID, Decimal, str]]:
    """The card payments of the month the bank's balance already holds while
    both their sides are pending: the card paid, what it settles there, and the
    currency of the bills it is for."""
    today = app_today()
    debits = [
        tx for tx in await session.scalars(
            select(Transaction).where(
                Transaction.workspace_id == workspace_id,
                Transaction.account_id.in_(accounts),
                Transaction.type == "debit",
                Transaction.status == "pending",
                Transaction.date >= start,
                Transaction.transfer_pair_id.is_not(None),
                is_not_ignored(),
            )
        )
        if _in_balance(tx, accounts[tx.account_id], today, start)
    ]
    if not debits:
        return []
    # A posted card side has already paid its bill, and so has one the bank lists on it.
    sides = await _card_sides(session, workspace_id, debits, card_ids)
    unconfirmed = {pair_id: side for pair_id, side in sides.items() if side.status == "pending"}
    listed = await _listed(session, unconfirmed.values())
    rates: dict[str, Optional[Decimal]] = {}
    paid = []
    for tx in debits:
        side = unconfirmed.get(tx.transfer_pair_id)
        if side is None or side.id in listed:
            continue
        code = pays_in(side.account_id, side.currency)
        charged = await _cash_worth(session, tx, accounts[tx.account_id], currency, rates)
        paid.append((side.account_id, await _settles(session, side, charged, code, currency, rates), code))
    return paid


async def _ledger_rows(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    accounts: dict[uuid.UUID, Account],
    card_ids: set[uuid.UUID],
    card_words: dict[uuid.UUID, tuple[frozenset[str], ...]],
    owed: "_Owed",
    pays_in: "_PaysIn",
    start: date,
    end: date,
    currency: str,
) -> tuple[list[MonthSheetRow], list[MonthSheetOutside], list[MonthSheetOutside]]:
    """The month's rows of the cash accounts, what of them moved the balance as
    a reimbursement, and what is still to move without being income or
    spending. A split row counts only its parts that are not transfers."""
    if not accounts:
        return [], [], []
    today = app_today()
    month_start = (await financial_month.month_range(session, workspace_id, None, today))[0]
    viewer = await viewer_currency(session, currency)
    result = await session.execute(
        with_category_lines(
            select(
                Transaction,
                func.sum(func.abs(line_primary_or_amount(viewer))),
                func.sum(func.abs(line_amount())),
                func.sum(money_back_amount(line_category_id(), line_primary_or_amount(viewer))),
                RecurringTransaction.description, Payee.name,
            )
            .select_from(Transaction)
        )
        .outerjoin(
            RecurringTransaction, RecurringTransaction.id == Transaction.recurring_transaction_id
        )
        .outerjoin(Payee, Payee.id == Transaction.payee_id)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.account_id.in_(accounts),
            Transaction.date >= start,
            Transaction.date < end,
            Transaction.source != "opening_balance",
            counts_as_pnl(line_category_id()),
        )
        .group_by(Transaction.id, RecurringTransaction.description, Payee.name)
    )
    found = result.unique().all()
    kept = await _kept_shares(session, workspace_id, [row[0].id for row in found], currency)
    rows = []
    reimbursed: list[MonthSheetOutside] = []
    reimbursing: list[MonthSheetOutside] = []
    counted: dict[uuid.UUID, Decimal] = {}
    rates: dict[str, Optional[Decimal]] = {}
    for tx, total, own_total, back, bill_name, payee_name in found:
        total = Decimal(str(total or 0)).quantize(_CENT)
        if not total:
            continue
        # Less than a cent abroad is stored as zero, beside what it is worth here.
        counted[tx.id] = (
            Decimal(str(own_total or 0)) / abs(Decimal(str(tx.amount))) if tx.amount else Decimal(1)
        )
        account = accounts[tx.account_id]
        unconverted = tx.amount_primary is None and tx.currency.upper() != currency.upper()
        remaining = ZERO
        in_balance = _in_balance(tx, account, today, month_start)
        if not in_balance:
            # The account is charged even while no rate gives the row an amount.
            if account.is_closed:
                continue
            whole = await _cash_worth(session, tx, account, currency, rates)
            remaining = _share(whole, counted[tx.id])
        settled = tx.is_paid and tx.status == "posted"
        spending: Literal["fixed", "variable"] = (
            "fixed" if tx.recurring_transaction_id is not None else "variable"
        )
        name = bill_name or _short_name(tx, payee_name)
        back = abs(Decimal(str(back or 0))).quantize(_CENT)
        # Read before the linked part comes off, which can leave less than a cent.
        returned = back / abs(total)
        if tx.id in kept:
            # The linked part moves the balance like any row, off the sheet's
            # sections.
            moved = total - _share(total, kept[tx.id])
            to_move = remaining - _share(remaining, kept[tx.id])
            total, remaining = total - moved, remaining - to_move
            back = _share(back, kept[tx.id])
            sign = 1 if tx.type == "credit" else -1
            if not in_balance and to_move:
                reimbursing.append(MonthSheetOutside(name=name, date=tx.date, amount=sign * to_move))
            elif in_balance and moved and not unconverted:
                reimbursed.append(MonthSheetOutside(name=name, date=tx.date, amount=sign * moved))
        parts: list[tuple[Literal["income", "fixed", "variable"], Decimal, Decimal]]
        if tx.type == "credit":
            # A credit in a category without `is_income` is money back on the
            # spending (ADR 0086): it comes off there instead of adding to income.
            back_remaining = _share(remaining, returned)
            parts = [
                ("income", total - back, remaining - back_remaining),
                (spending, -back, -back_remaining),
            ]
        else:
            parts = [(spending, total, remaining)]
        for kind, amount, left in parts:
            if not amount and not left:
                continue
            rows.append(MonthSheetRow(
                kind=kind,
                transaction_id=tx.id,
                recurring_id=tx.recurring_transaction_id,
                account_id=tx.account_id,
                description=name,
                detail=tx.description,
                date=tx.date,
                amount=amount,
                settled_amount=amount if settled else ZERO,
                remaining=left,
                status="settled" if settled else "waiting",
                # A pending row settles when the bank posts it, not by hand.
                can_settle=tx.status == "posted",
                unconverted_currency=tx.currency.upper() if unconverted else None,
            ))
    return rows, reimbursed, reimbursing + await _outside_ahead(
        session, workspace_id, accounts, card_ids, card_words, owed, pays_in, start, end, currency, counted, rates,
        month_start=month_start,
    )


async def _kept_shares(
    session: AsyncSession, workspace_id: uuid.UUID, ids: list[uuid.UUID], currency: str
) -> dict[uuid.UUID, Decimal]:
    """For the rows among ``ids`` that reimburse others, the share of what each
    counts that is not linked. A row is never both sides of a link."""
    counterparts = {
        allocation.counterpart_id
        for allocation, _ in await live_allocations_for(session, ids, workspace_id)
    } & set(ids)
    if not counterparts:
        return {}
    rows = await session.scalars(
        select(Transaction)
        .options(selectinload(Transaction.category))
        .where(Transaction.id.in_(counterparts))
    )
    return await reimbursement_share_fractions(
        session, rows.unique().all(), clamp=True, in_primary=True, primary_currency=currency
    )


async def _cash_worth(
    session: AsyncSession,
    tx: Transaction,
    account: Account,
    currency: str,
    rates: dict[str, Optional[Decimal]],
) -> Decimal:
    """What a row will take from or bring to the balance: the
    account's own charge, at the rate the balance is read with. The row's
    reporting stamp can be one the person typed."""
    charge = tx_amount_in_account_currency(tx, account.currency)
    return await _worth_today(session, charge, account.currency, currency, rates)


async def _worth_today(
    session: AsyncSession, amount: Decimal, code: str, currency: str, rates: dict[str, Optional[Decimal]]
) -> Decimal:
    """``amount`` of ``code`` in ``currency``, at the rate the balance is read with."""
    worth, _ = await dashboard_service._sum_to_primary(
        session, {code: float(amount)}, currency, app_today(), rates
    )
    return Decimal(str(worth)).quantize(_CENT, rounding=ROUND_HALF_UP)


async def _settles(
    session: AsyncSession,
    side: Transaction,
    charged: Decimal,
    code: str,
    currency: str,
    rates: dict[str, Optional[Decimal]],
) -> Decimal:
    """What a payment takes off its card's bills in ``code``: what reached the
    card, on its ``side``. A card in another currency is charged at the bank's
    own rate, so what left the account, ``charged``, is not what the bill
    counts. Nor is what the card made of a payment in the bill's own currency:
    20 dollars pay a bill of 20 dollars at any rate."""
    if side.currency.upper() == code:
        worth = await _worth_today(session, abs(Decimal(str(side.amount))), code, currency, rates)
    else:
        worth = await _cash_worth(session, side, side.account, currency, rates)
    return worth or charged


def _share(whole: Decimal, share: Decimal) -> Decimal:
    """The counted part of ``whole``, in cents; what is outside is the rest of it."""
    return (whole * share).quantize(_CENT, rounding=ROUND_HALF_UP)


async def _outside_ahead(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    accounts: dict[uuid.UUID, Account],
    card_ids: set[uuid.UUID],
    card_words: dict[uuid.UUID, tuple[frozenset[str], ...]],
    owed: "_Owed",
    pays_in: "_PaysIn",
    start: date,
    end: date,
    currency: str,
    counted: dict[uuid.UUID, Decimal],
    rates: dict[str, Optional[Decimal]],
    *,
    carried: bool = False,
    month_start: date,
) -> list[MonthSheetOutside]:
    """What the month's rows still move besides income and spending, a loan
    payment or an investment: the part of each one ``counted`` leaves out.

    ``carried`` reads instead what is still pending from before the month,
    whole: none of it is the month's income or spending. A connected account's
    balance is the bank's and holds its own pending rows already, so only a row
    of our own making counts there, as in the dashboard's forecast."""
    today = app_today()
    when = (
        [Transaction.date < start, Transaction.status == "pending"] if carried
        else [Transaction.date >= start, Transaction.date < end,
              or_(Transaction.status == "pending", Transaction.date > today)]
    )
    result = await session.execute(
        select(Transaction, Category, Payee.name)
        .outerjoin(Category, Category.id == Transaction.category_id)
        .outerjoin(Payee, Payee.id == Transaction.payee_id)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.account_id.in_(accounts),
            Transaction.source != "opening_balance",
            *when,
            is_not_ignored(),
        )
    )
    waiting = [
        (tx, category, payee_name) for tx, category, payee_name in result.unique().all()
        if not accounts[tx.account_id].is_closed
        and not (category is not None and category.is_ignored)
        and (
            (accounts[tx.account_id].connection_id is None or tx.source == "recurring")
            if carried
            else not _in_balance(tx, accounts[tx.account_id], today, month_start)
        )
        and counted.get(tx.id, ZERO) < 1
    ]
    card_sides = await _card_sides(session, workspace_id, [tx for tx, _, _ in waiting], card_ids | owed.cards)
    listed = await _listed(session, (
        side for tx, _, _ in waiting
        if tx.type == "debit" and (side := card_sides.get(tx.transfer_pair_id)) is not None
        and not _counted_by_card(side, tx, today)
    ))
    amounts: dict[uuid.UUID, Decimal] = {}
    for tx, _, _ in waiting:
        whole = await _cash_worth(session, tx, accounts[tx.account_id], currency, rates)
        amount = whole - _share(whole, counted.get(tx.id, ZERO))
        amounts[tx.id] = amount if tx.type == "credit" else -amount
    # Between two of these accounts, what leaves one reaches the other. Only
    # the difference of an exchange is left, on the side that sends.
    legs = Counter(tx.transfer_pair_id for tx, _, _ in waiting if tx.transfer_pair_id)
    nets: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    for tx, _, _ in waiting:
        if tx.transfer_pair_id:
            nets[tx.transfer_pair_id] += amounts[tx.id]
    items = []
    for tx, category, payee_name in sorted(waiting, key=lambda row: (row[0].date, str(row[0].id))):
        amount = amounts[tx.id]
        side = card_sides.get(tx.transfer_pair_id)
        if side is not None and tx.type == "debit":
            # The bill on the sheet holds what it owes; the rest leaves too. A
            # payment the card already counts has settled its bill: it leaves whole.
            if not _counted_by_card(side, tx, today) and side.id not in listed:
                code = pays_in(side.account_id, side.currency)
                amount += owed.pay(
                    await _settles(session, side, -amount, code, currency, rates), side.account_id, code
                )
        elif tx.transfer_pair_id and legs[tx.transfer_pair_id] > 1:
            amount = nets[tx.transfer_pair_id] if tx.type == "debit" else ZERO
        elif tx.transfer_pair_id is None and tx.type == "debit" and _pays_a_card(
            category.name if category else None, tx.description, tx.original_description
        ) and (named := _named_card(card_words, tx.description, tx.original_description)) is not None:
            # Its words name a card whose bill is on the sheet: that bill holds
            # what it owes. A payment whose card is unknown leaves whole.
            amount += owed.pay(-amount, named, pays_in(named))
        if amount:
            items.append(MonthSheetOutside(
                name=_short_name(tx, payee_name), category=category.name if category else None,
                date=tx.date, amount=amount,
            ))
    return items


class _PaysIn(NamedTuple):
    """The currency of the bills a payment to a card is for, as
    `card_bill_status_service` settles them: the payment's own when the card
    has bills in it, else the card's."""

    card_currency: Mapping[uuid.UUID, str]
    bill_currencies: Mapping[uuid.UUID, set[str]]

    def __call__(self, card: uuid.UUID, paid_in: Optional[str] = None) -> str:
        code = (paid_in or "").upper()
        return code if code in self.bill_currencies.get(card, ()) else self.card_currency[card]


class _Owed:
    """What the card bills on the sheet still owe. The cards of a shared line
    owe together: a payment to any of them settles them all. What is paid
    beyond that is kept for the bills of the months that follow, in the same
    currency: dollars paid ahead are not for a bill in reais. Every amount is
    in the sheet's currency; the bill's only tells them apart."""

    def __init__(self, line_of: Mapping[uuid.UUID, uuid.UUID]) -> None:
        self._line_of = line_of
        #: By credit line, then by the bills' currency.
        self._amounts: dict[Optional[uuid.UUID], dict[str, Decimal]] = defaultdict(dict)
        self._ahead: dict[tuple[Optional[uuid.UUID], str], Decimal] = defaultdict(lambda: ZERO)

    @property
    def cards(self) -> set[uuid.UUID]:
        """Every card of the lines, those left out of the chosen accounts too."""
        return set(self._line_of)

    def _key(self, card: Optional[uuid.UUID]) -> Optional[uuid.UUID]:
        return self._line_of.get(card, card) if card is not None else None

    def add(self, card: Optional[uuid.UUID], amount: Decimal, code: str) -> None:
        amounts = self._amounts[self._key(card)]
        amounts[code] = amounts.get(code, ZERO) + amount

    def __contains__(self, card: Optional[uuid.UUID]) -> bool:
        return self._key(card) in self._amounts

    def take(self, paid: Decimal, card: Optional[uuid.UUID], code: Optional[str] = None) -> Decimal:
        """Take up to ``paid`` off what is owed, what is in ``code`` first, and
        say how much was taken."""
        amounts = self._amounts.get(self._key(card), {})
        taken = ZERO
        for own in sorted(amounts, key=lambda own: own != code):
            part = max(ZERO, min(amounts[own], paid - taken))
            amounts[own] -= part
            taken += part
        return taken

    def pay(self, paid: Decimal, card: uuid.UUID, code: str) -> Decimal:
        """As `take`, for a payment still to be made: what it pays beyond what
        is owed is ahead of the next bills in ``code``."""
        taken = self.take(paid, card, code)
        self._ahead[self._key(card), code] += paid - taken
        return taken

    def take_ahead(self, wanted: Decimal, card: Optional[uuid.UUID], code: str) -> Decimal:
        """Take up to ``wanted`` of what was paid ahead in ``code``, and say how much."""
        key = self._key(card), code
        taken = max(ZERO, min(self._ahead.get(key, ZERO), wanted))
        if taken:
            self._ahead[key] -= taken
        return taken

    def keep_ahead(self, rest: "_Owed") -> None:
        """Count as paid ahead what no bill took of ``rest``."""
        for line, amounts in rest._amounts.items():
            for code, amount in amounts.items():
                self._ahead[line, code] += amount


def _card_name_words(card: Account) -> tuple[frozenset[str], ...]:
    """The words of each of a card's names that tell it from another card."""
    generic = _CARD_WORDS | _PAYMENT_WORDS | _NAME_FILLERS
    names = (frozenset(normalize_words(text)) - generic for text in (card.name, card.display_name) if text)
    return tuple(name for name in names if name)


def _named_card(
    card_words: dict[uuid.UUID, tuple[frozenset[str], ...]], *descriptions: Optional[str]
) -> Optional[uuid.UUID]:
    """The one card one of whose names a payment's words carry, if exactly one does."""
    words = {word for text in descriptions for word in normalize_words(text)}
    named = [card for card, names in card_words.items() if any(name <= words for name in names)]
    return named[0] if len(named) == 1 else None


def _pays_a_card(category: Optional[str], *descriptions: Optional[str]) -> bool:
    """Whether a movement out of income and expense pays a card, by its category
    or by its own words. The bill still to pay is on the sheet, and it would
    count twice."""
    named = set(normalize_words(category))
    # "Credit card" or "Card payment", not "Card investments".
    if named & _CARD_WORDS and named <= _CARD_WORDS | _PAYMENT_WORDS | _NAME_FILLERS:
        return True
    words = {word for text in descriptions for word in normalize_words(text)}
    return "fatura" in words or not (
        _CARD_WORDS.isdisjoint(words) or _PAYMENT_WORDS.isdisjoint(words)
    )


async def _card_sides(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    rows: Sequence[Transaction],
    card_ids: set[uuid.UUID],
) -> dict[Optional[uuid.UUID], Transaction]:
    """The row on a card of each pair among ``rows``, by pair id."""
    pair_ids = {tx.transfer_pair_id for tx in rows if tx.transfer_pair_id}
    if not pair_ids or not card_ids:
        return {}
    sides = await session.scalars(
        select(Transaction)
        .options(selectinload(Transaction.account), selectinload(Transaction.category))
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.transfer_pair_id.in_(pair_ids),
            Transaction.account_id.in_(card_ids),
        )
    )
    return {side.transfer_pair_id: side for side in sides.unique()}


def _counted_by_card(side: Transaction, debit: Transaction, today: date) -> bool:
    """Whether the card's bills already count its ``side`` of a payment whose
    ``debit`` is still to leave, as `card_bill_status_service` reads it."""
    if side.date > today or side.is_ignored or (side.category is not None and side.category.is_ignored):
        return False
    return side.status == "posted" or (debit.status == "posted" and side.source != "recurring")


async def _listed(session: AsyncSession, sides: Iterable[Transaction]) -> set[uuid.UUID]:
    """Those of ``sides`` the bank already lists as a payment on the card's bill."""
    cards = {side.account_id: side.account for side in sides}
    return await get_listed_credits(session, cards.values()) if cards else set()


async def _outside_items(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: Optional[list[uuid.UUID]],
    start: date,
    until: date,
    currency: str,
    paid: _Owed,
    month_start: date,
) -> list[MonthSheetOutside]:
    """The movements behind `outside` that have a name: transfers that leave
    the cash accounts, loans, investments, and card payments beyond what
    ``paid`` says the sheet's bills took in the month. What they take is
    removed from ``paid``."""
    viewer = await viewer_currency(session, currency)
    part = func.abs(line_primary_or_amount(viewer))
    net = func.sum(case((Transaction.type == "credit", part), else_=-part))
    filters = [] if account_ids is None else [Transaction.account_id.in_(account_ids)]
    result = await session.execute(
        with_category_lines(
            select(Transaction, Account, Category.name, Payee.name, net).select_from(Transaction)
        )
        .outerjoin(Category, Category.id == line_category_id())
        .join(Account, Account.id == Transaction.account_id)
        .outerjoin(Payee, Payee.id == Transaction.payee_id)
        .where(
            Transaction.workspace_id == workspace_id,
            Account.type.in_(dashboard_service._CASH_ACCOUNT_TYPES),
            Transaction.date >= start,
            Transaction.date <= until,
            Transaction.source != "opening_balance",
            is_not_ignored(),
            or_(Category.id.is_(None), Category.is_ignored.is_(False)),
            or_(Transaction.transfer_pair_id.is_not(None), Category.treat_as_transfer.is_(True)),
            *filters,
        )
        .group_by(Transaction.id, Account.id, Category.id, Category.name, Payee.name)
        .order_by(Transaction.date, Category.name, Transaction.id)
    )
    today = app_today()
    moved: dict[uuid.UUID, tuple[Transaction, Optional[str], Optional[str], Decimal]] = {}
    for tx, account, category, payee_name, total in result.unique().all():
        if _in_balance(tx, account, today, month_start):
            _, first, _, before = moved.get(tx.id, (tx, category, payee_name, ZERO))
            moved[tx.id] = (tx, first, payee_name, before + Decimal(str(total or 0)))
    cards = list(await session.scalars(
        select(Account).where(Account.workspace_id == workspace_id, Account.type == "credit_card")
    ))
    card_words = {card.id: _card_name_words(card) for card in cards if card.id in paid}
    card_sides = await _card_sides(
        session, workspace_id, [row[0] for row in moved.values()], {card.id for card in cards}
    )
    # Between two of these accounts, what leaves one reaches the other.
    legs = Counter(row[0].transfer_pair_id for row in moved.values() if row[0].transfer_pair_id)
    nets: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    for tx, _, _, amount in moved.values():
        if tx.transfer_pair_id:
            nets[tx.transfer_pair_id] += amount
    items = []
    for tx, category, payee_name, amount in moved.values():
        side = card_sides.get(tx.transfer_pair_id)
        card = side.account_id if side is not None else None
        if card is None and tx.transfer_pair_id and legs[tx.transfer_pair_id] > 1:
            amount = nets[tx.transfer_pair_id] if tx.type == "debit" else ZERO
        elif tx.type == "debit":
            if card is None and tx.transfer_pair_id is None and _pays_a_card(
                category, tx.description, tx.original_description
            ):
                card = _named_card(card_words, tx.description, tx.original_description)
            if card is not None:
                amount += paid.take(-amount, card)
        if amount := amount.quantize(_CENT):
            items.append(MonthSheetOutside(
                name=_short_name(tx, payee_name), category=category, date=tx.date, amount=amount,
            ))
    return items


def _short_name(tx: Transaction, payee_name: Optional[str]) -> str:
    """A bank's own text ("Transfer sent|SOMEONE") says little in a narrow
    column, so it gives way to who the money came from or went to."""
    if "|" not in tx.description:
        return tx.description
    return payee_name or tx.payee or tx.description.rsplit("|", 1)[1].strip() or tx.description


async def _projected_rows(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    accounts: dict[uuid.UUID, Account],
    card_words: dict[uuid.UUID, tuple[frozenset[str], ...]],
    owed: "_Owed",
    pays_in: "_PaysIn",
    start: date,
    include_without_account: bool,
    currency: str,
) -> tuple[list[MonthSheetRow], list[MonthSheetOutside]]:
    """The recurring transactions still to happen in the month, and what of
    them is neither income nor spending."""
    ledger = {str(account_id) for account_id in accounts}
    rows: list[MonthSheetRow] = []
    outside: list[MonthSheetOutside] = []
    rates: dict[str, Optional[Decimal]] = {}
    projections = await dashboard_service.get_projected_transactions(
        session, workspace_id, user_id, start, accounting_mode="cash"
    )
    money_back = await money_back_ids(session, [
        uuid.UUID(str(cid)) for item in projections
        for cid in [item.category_id, *(line.category_id for line in item.category_lines or [])]
        if cid
    ])
    for item in projections:
        if item.account_id not in ledger and not (
            item.account_id is None and include_without_account
        ):
            continue
        unconverted = item.amount_primary is None and item.currency.upper() != currency.upper()
        whole = abs(Decimal(str(item.amount_primary if item.amount_primary is not None else item.amount)))
        amount = whole
        back = ZERO
        if item.has_category_lines and item.amount:
            counted = sum(line.amount for line in item.category_lines if not line.treat_as_transfer)
            amount = whole * Decimal(str(counted)) / abs(Decimal(str(item.amount)))
            returned = sum(
                line.amount for line in item.category_lines
                if not line.treat_as_transfer and line.category_id
                and uuid.UUID(str(line.category_id)) in money_back
            )
            back = whole * Decimal(str(returned)) / abs(Decimal(str(item.amount)))
        elif item.category_treat_as_transfer:
            amount = ZERO
        elif item.category_id and uuid.UUID(str(item.category_id)) in money_back:
            back = whole
        amount = amount.quantize(_CENT)
        back = back.quantize(_CENT) if item.type == "credit" else ZERO
        on = date.fromisoformat(item.date)
        # Without a rate the row stays in its own currency, but the cash it
        # moves is read as the balance reads the account: its charge in the
        # account's currency (none while no rate gives one, as a posted row
        # without a rate counts nothing there), at the balance's rate.
        cash = whole
        if unconverted:
            charge: Optional[Decimal] = abs(Decimal(str(item.amount)))
            account = accounts.get(uuid.UUID(item.account_id)) if item.account_id else None
            charged_in = account.currency if account is not None else item.currency
            if charged_in.upper() != item.currency.upper():
                charge, _ = await convert_or_none(
                    session, charge, item.currency, charged_in, app_today(), allow_fetch=False
                )
            worth = 0.0
            if charge:
                worth, _ = await dashboard_service._sum_to_primary(
                    session, {charged_in: float(charge)}, currency, app_today(), rates
                )
            cash = Decimal(str(worth))

        def in_cash(value: Decimal) -> Decimal:
            return (cash * value / whole).quantize(_CENT, rounding=ROUND_HALF_UP) if whole else ZERO

        rest = whole.quantize(_CENT) - amount
        if rest and not unconverted and item.type == "debit" and _pays_a_card(
            item.category_name, item.description
        ):
            named = _named_card(card_words, item.description)
            if named is not None and cash:
                rest -= owed.pay(in_cash(rest), named, pays_in(named)) * whole / cash
        if rest:
            outside.append(MonthSheetOutside(
                name=item.description, category=item.category_name, date=on,
                amount=in_cash(rest) if item.type == "credit" else -in_cash(rest),
            ))
        parts: list[tuple[Literal["income", "fixed"], Decimal]] = (
            [("income", amount - back), ("fixed", -back)]
            if item.type == "credit" else [("fixed", amount)]
        )
        for kind, value in parts:
            if not value:
                continue
            rows.append(MonthSheetRow(
                kind=kind,
                recurring_id=uuid.UUID(item.recurring_id),
                account_id=uuid.UUID(item.account_id) if item.account_id else None,
                description=item.description,
                date=on,
                amount=value,
                remaining=in_cash(value),
                status="planned",
                unconverted_currency=item.currency.upper() if unconverted else None,
            ))
    return rows, outside


def _credit_lines(cards: Iterable[Account], accounts: Iterable[Account]) -> list[list[Account]]:
    """``cards`` with the ones each shares its credit line with, as
    `get_shared_line_bills` groups them: a closed card is on its own."""
    shared: dict[str, list[Account]] = defaultdict(list)
    for account in accounts:
        if account.type == "credit_card" and not account.is_closed and account.shared_balance_group:
            shared[account.shared_balance_group].append(account)
    lines: dict[object, list[Account]] = {}
    for card in cards:
        if card.is_closed or not card.shared_balance_group:
            lines[card.id] = [card]
        else:
            lines[card.shared_balance_group] = shared[card.shared_balance_group]
    return list(lines.values())


def _planner(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, months: _Months, card: Account
) -> _PlannedFor:
    """What recurring rules will charge on ``card`` for the bills due from one
    day until before another."""
    async def planned_for(start: date, end: date) -> Sequence[tuple[date, Decimal]]:
        found: list[tuple[date, Decimal]] = []
        month, last = months.of(start), months.of(end - timedelta(days=1))
        while month <= last:
            purchases = await _planned_purchases(session, workspace_id, user_id, [card], month)
            found += [(due, amount) for due, amount in purchases.get(card.id, []) if start <= due < end]
            month = _next_month(month)
        return found
    return planned_for


async def _planned_purchases(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, cards: list[Account], start: date
) -> dict[uuid.UUID, list[tuple[date, Decimal]]]:
    """What recurring rules will still charge on each card for the bill due in
    the month: the due date and the amount in the card's currency."""
    by_id = {str(card.id): card for card in cards}
    today = app_today()
    purchases: dict[uuid.UUID, list[tuple[date, Decimal]]] = defaultdict(list)
    for item in await dashboard_service.get_projected_transactions(
        session, workspace_id, user_id, start, accounting_mode="accrual"
    ):
        card = by_id.get(item.account_id or "")
        due = date.fromisoformat(item.reporting_date or item.date)
        if card is None or card.is_closed or due < today:
            continue
        if item.type == "credit" and item.category_treat_as_transfer:
            continue  # It pays the bill.
        amount = abs(Decimal(str(item.amount)))
        if item.currency.upper() != card.currency.upper():
            _, rate = await convert_or_none(
                session, Decimal("1"), item.currency, card.currency, today, allow_fetch=False
            )
            if rate is None:
                continue
            amount *= rate
        purchases[card.id].append((due, amount.quantize(_CENT) * (1 if item.type == "debit" else -1)))
    return purchases


@dataclass
class _Bill:
    """A card's bill due in the month, in its own currency."""

    due: date
    total: Decimal
    #: None when nothing says how it was paid.
    paid: Optional[Decimal]
    currency: str
    #: Still taking purchases.
    is_open: bool = False
    #: Added up from the card's rows, so what was paid ahead is still to take.
    from_rows: bool = False
    #: The later statement of the month that holds what is unpaid of it.
    carried_by: Optional["_Bill"] = None
    #: The published statement's id; None for one added up from rows.
    id: Optional[uuid.UUID] = None


@dataclass
class _CardBills:
    """One card while its bills are read, from the oldest to the month's."""

    card: Account
    planned: Sequence[tuple[date, Decimal]]
    planned_for: _PlannedFor
    settlements: dict[uuid.UUID, Settlement]
    #: By currency, what was paid beyond the bills read so far.
    ahead: dict[str, Decimal] = field(default_factory=lambda: defaultdict(lambda: ZERO))
    previous_due: Optional[date] = None
    bills: list[_Bill] = field(default_factory=list)
    #: By currency, what is still owed of bills due before the month, and when
    #: the newest of them was due.
    older: dict[str, tuple[date, Decimal]] = field(default_factory=dict)
    #: What the card's rows say of older debt and credit, read or not yet.
    credit_read: bool = False


async def _card_bills(
    session: AsyncSession,
    line: Sequence[Account],
    months: _Months,
    month: date,
    planned: Mapping[uuid.UUID, Sequence[tuple[date, Decimal]]],
    planned_for: Callable[[Account], _PlannedFor],
    paid_by: Optional[date],
    history: CardHistory,
) -> list[_CardBills]:
    """The bills due in the month of the cards of one credit line, most often
    a card alone: the published ones, else the cards' rows and what is
    ``planned`` to be charged before they close. Only what was paid by
    ``paid_by`` counts, when given.

    Money paid before a bill closes can make the bank publish it smaller, down
    to zero. It left the accounts all the same, so it is added back, as paid.

    One payment settles every card of a shared line and lands on one of them,
    so what a card received beyond its own bills pays the others', and what
    the line owes from before is paid ahead of the month's bills.
    """
    start, end = months.bounds(month)
    published: dict[uuid.UUID, list[CreditCardBill]] = defaultdict(list)
    for bill in await session.scalars(
        select(CreditCardBill)
        .where(
            CreditCardBill.account_id.in_([card.id for card in line]),
            # Every bill before: a payment ahead of the close shows there,
            # and what was paid beyond one is carried from bill to bill.
            CreditCardBill.due_date < end,
        )
        .order_by(CreditCardBill.due_date)
    ):
        published[bill.account_id].append(bill)
    states = {
        card.id: _CardBills(
            card, planned.get(card.id, []), planned_for(card),
            await get_bill_settlements(session, card, published[card.id], paid_by=paid_by),
        )
        for card in line
    }

    by_month = sorted((bill for bills in published.values() for bill in bills), key=lambda b: b.due_date)
    # A later statement includes what an earlier one left unpaid.
    newest = {(bill.account_id, bill.currency.upper()): bill for bill in by_month}
    recent = app_today() - timedelta(days=RECENT_BILL_DAYS)
    # A calendar month at a time: two cycles a financial month takes in are still
    # settled one after the other, the later one holding what the earlier left.
    for _, bills in groupby(by_month, key=lambda bill: bill.due_date.replace(day=1)):
        short: list[tuple[CreditCardBill, Decimal]] = []
        for bill in bills:
            _, missing = await _read_bill(session, states[bill.account_id], bill, start)
            short.append((bill, missing))
        for bill, missing in short:
            if bill.due_date < start:
                code = bill.currency.upper()
                missing -= _take_ahead(states.values(), code, missing)
                if missing > 0 and newest[bill.account_id, code] is bill and bill.due_date >= recent:
                    states[bill.account_id].older[code] = (bill.due_date, missing)

    billed_ever = set(await session.scalars(
        select(CreditCardBill.account_id)
        .where(CreditCardBill.account_id.in_(states))
        .distinct()
    ))
    # A payment on any card of the line can be for another's rows.
    cards = [state.card for state in states.values()]
    for card_id, state in states.items():
        for since, until in await _card_windows(session, state, start, end, published[card_id]):
            if not any(since <= bill.due_date < until for bill in published[card_id]):
                await _read_rows(
                    session, state, since, until, billed=card_id in billed_ever, line=cards,
                    history=history, paid_by=paid_by,
                )
        state.bills.sort(key=lambda bill: bill.due)

    def own_first(state: _CardBills) -> list[_CardBills]:
        return [state, *(other for other in states.values() if other is not state)]

    # What the line owes from before, then what is planned on each card, come
    # out of what was paid ahead before any of the month's bills does.
    for state in states.values():
        for code, (due, left) in list(state.older.items()):
            left -= _take_ahead(own_first(state), code, left)
            if left > 0:
                state.older[code] = (due, left)
            else:
                del state.older[code]
    for card_id, state in states.items():
        if card_id not in billed_ever and state.ahead[state.card.currency.upper()] > 0:
            state.ahead[state.card.currency.upper()] = await _spend_planned(state, start)
    gross: set[int] = set()
    for state in states.values():
        _mark_carried(state.bills)
        if len(states) > 1:
            gross.update([id(bill) for bill in state.bills if await _published_gross(session, state, bill)])
    # Every card's own bill comes before what it pays of another's.
    for own in (True, False):
        for state in states.values():
            payers = [state] if own else list(states.values())
            for bill in state.bills:
                # A statement published gross of what is left of this one takes
                # the line's payment itself.
                if bill.paid is not None and (bill.from_rows or len(states) > 1) and id(bill) not in gross:
                    bill.paid += _take_ahead(payers, bill.currency, bill.total - bill.paid)
    for state in states.values():
        for bill in state.bills:
            if bill.carried_by is None:
                continue
            if bill.paid is not None:
                bill.total = min(bill.total, bill.paid)
            elif bill.due >= app_today():
                # Not due yet, so nothing was paid of it: all of it is in the later one.
                bill.total = ZERO

    return list(states.values())


async def _card_windows(
    session: AsyncSession, state: _CardBills, start: date, end: date,
    published: Sequence[CreditCardBill],
) -> list[tuple[date, date]]:
    """The stretches of [start, end) to read a card's rows by, each holding one
    bill at most: its calendar months there, those with a bill. A card with no
    cycle days bills what is charged in the month, so the month stays whole
    unless a ``published`` bill in it covers only part."""
    card = state.card
    if not (card.statement_close_day and card.payment_due_day) and not any(
        start <= bill.due_date < end for bill in published
    ):
        return [(start, end)]
    windows, since = [], start
    while since < end:
        until = min(_next_month(since.replace(day=1)), end)
        if (
            cycle_close_due_in(card, since, until)
            or any(since <= due < until for due, _ in state.planned)
            or (await _bill_from_rows(session, card, since, until))[0]
        ):
            windows.append((since, until))
        since = until
    return windows or [(start, end)]


def _mark_carried(bills: list[_Bill]) -> None:
    """A later statement includes what an earlier one left unpaid. When a month
    holds both, the earlier one, published or added up from the card's rows,
    counts only what was paid of it."""
    later: dict[str, list[_Bill]] = defaultdict(list)
    for bill in reversed(bills):
        month = bill.due.replace(day=1)
        bill.carried_by = next(
            (other for other in reversed(later[bill.currency]) if other.due.replace(day=1) > month), None,
        )
        # A bill added up from rows is no statement: it carries nothing.
        if not bill.from_rows:
            later[bill.currency].append(bill)


async def _published_gross(session: AsyncSession, state: _CardBills, bill: _Bill) -> bool:
    """Whether the statement carrying ``bill`` holds all that is unpaid of it
    beside its own purchases. A smaller one was published net of a payment the
    line received on another card."""
    later = bill.carried_by
    if later is None:
        return False
    month = later.due.replace(day=1)
    # What the bank billed, whatever reports leave out, in the statement's currency.
    card = state.card
    charged = ZERO
    for tx in await _card_rows(session, card, month, _next_month(month), ignored_too=True):
        if tx.bill_id not in (None, later.id):
            continue  # Billed on another statement.
        if tx.currency.upper() == later.currency:
            amount = abs(tx.amount)
        elif later.currency == card.currency.upper() and tx.amount_account is not None:
            amount = abs(tx.amount_account)
        else:
            # A row that says nothing of this statement's currency: take it as net.
            return False
        charged += amount if tx.type == "debit" else -amount
    return later.total >= bill.total - (bill.paid or ZERO) + charged


def _take_ahead(cards: Iterable[_CardBills], code: str, wanted: Decimal) -> Decimal:
    """Take up to ``wanted`` from what the cards were paid beyond their bills."""
    taken = ZERO
    for state in cards:
        part = min(max(ZERO, state.ahead[code]), wanted - taken)
        if part > 0:
            state.ahead[code] -= part
            taken += part
    return taken


async def _read_bill(
    session: AsyncSession, state: _CardBills, bill: CreditCardBill, start: date
) -> tuple[str, Decimal]:
    """Settle a published ``bill``, carrying what was paid beyond it. Says
    what it is still short of, and in which currency."""
    card = state.card
    code = bill.currency.upper()
    paid_ahead = state.ahead[code]
    if paid_ahead and state.previous_due is not None and code == card.currency.upper():
        # The months with no bill published between the two took their own
        # purchases from the credit first.
        paid_ahead = await _spend_credit(
            session, card, paid_ahead, state.previous_due, bill.due_date.replace(day=1), state.planned_for,
        )
    state.previous_due = bill.due_date
    settlement = state.settlements.get(bill.id)
    # A payment the bank has not confirmed is still in the cash balance.
    paid = settlement.paid_amount if settlement else None
    billed = max(ZERO, Decimal(bill.total_amount))
    # What was paid beyond this bill, with what was left from the ones
    # before it, is ahead of the next one, less what this one took of it.
    received = (paid or ZERO) + (settlement.paid_beyond if settlement else ZERO)
    state.ahead[code] = max(ZERO, paid_ahead + received - billed)
    short = max(ZERO, billed - received - paid_ahead) if settlement else ZERO
    if paid_ahead and bill.due_date < start:
        month = bill.due_date.replace(day=1)
        _, charged = await _bill_from_rows(session, card, month, _next_month(month))
        if _net_of_credit(billed, charged, paid_ahead):
            # Published net of the credit: it took what its purchases used.
            # Only a bill it took down to zero leaves some of it for the
            # next one: a total above zero is what the bank says is still
            # owed after all of it, whatever the rows here add up to.
            used = paid_ahead if billed > 0 else min(paid_ahead, charged)
            state.ahead[code] = paid_ahead - used + max(ZERO, received - billed)
            short = max(ZERO, billed - received) if settlement else ZERO
    if bill.due_date >= start:
        total = billed
        if paid_ahead:
            credit = paid_ahead
            # Some banks publish what is left to pay, some the whole bill:
            # the bill's own purchases tell which one this is. Net of the
            # credit, the bill was what its purchases took of it.
            due_month = bill.due_date.replace(day=1)
            _, charged = await _bill_from_rows(session, card, due_month, _next_month(due_month))
            if _net_of_credit(billed, charged, paid_ahead):
                # Only what was taken off the total was paid by the credit.
                credit = min(paid_ahead, max(ZERO, charged - billed))
                total += credit
                # As above, what the purchases used is not there for another card.
                used = paid_ahead if billed > 0 else min(paid_ahead, charged)
                state.ahead[code] = paid_ahead - used + max(ZERO, received - billed)
            paid = min(total, (paid or ZERO) + credit)
        state.bills.append(_Bill(bill.due_date, total, paid, code, id=bill.id))
    return code, short


async def _read_rows(
    session: AsyncSession, state: _CardBills, start: date, end: date, *, billed: bool,
    line: Sequence[Account], history: CardHistory, paid_by: Optional[date],
) -> None:
    """The bill due from ``start`` until before ``end``, of a card with none
    published for it. ``billed`` says whether the card has any published bill.
    Older debt and credit are read once, at the first such stretch."""
    card, today, code = state.card, app_today(), state.card.currency.upper()
    due, total = await _bill_from_rows(session, card, start, end)
    planned = [(on, amount) for on, amount in state.planned if start <= on < end]
    closes = None if billed else cycle_close_due_in(card, start, end)
    if not state.credit_read:
        state.credit_read = True
        if not billed:
            # Nothing the bank says: the card's own payments tell what is owed.
            credit, closes, older_due = await get_credit_for_month(
                session, card, start, end, line=line, history=history, paid_by=paid_by
            )
            state.ahead[code] = max(ZERO, credit)
            if credit < 0:
                state.older[code] = (older_due or start - timedelta(days=1), -credit)
        elif state.previous_due is not None:
            state.ahead[code] = await _spend_credit(
                session, card, state.ahead[code], state.previous_due, start, state.planned_for,
            )
    if due is None or due >= today:
        total += sum((amount for _, amount in planned), ZERO)
        due = max([*([due] if due else []), *(on for on, _ in planned)], default=None)
    if due is None or total <= 0:
        return
    if billed and due < today:
        # The bank publishes this card's bills, but not this one. Nothing says
        # how it was paid.
        state.bills.append(_Bill(due, total, None, code, from_rows=True))
        return
    is_open = due >= today and (closes is None or closes > today)
    state.bills.append(_Bill(due, total, ZERO, code, is_open, from_rows=True))


async def _spend_planned(state: _CardBills, until: date) -> Decimal:
    """What is left of the card's credit after the purchases still planned for
    the bills due before ``until``. As in `_spend_credit`, past the furthest
    month with a balance none is counted."""
    month = app_today().replace(day=1)
    credit = state.ahead[state.card.currency.upper()]
    if until > month + _FURTHEST_BALANCE:
        return ZERO
    while month < until and credit > 0:
        planned = await state.planned_for(month, min(_next_month(month), until))
        credit -= sum((amount for _, amount in planned), ZERO)
        month = _next_month(month)
    return max(ZERO, credit)


async def _bill_row(session: AsyncSession, card: Account, bill: _Bill, currency: str) -> MonthSheetRow:
    due, total = bill.due, bill.total
    # Nothing says how a past bill was paid: it is taken as settled, as the
    # account's page does not call it late either.
    paid = bill.paid if bill.paid is not None else total if due < app_today() else ZERO
    paid = min(paid, total)
    remaining = total - paid
    unconverted = None
    if bill.currency != currency.upper():
        # What is still to pay leaves at the balance's rate, today's.
        left, _ = await convert_or_none(
            session, remaining, bill.currency, currency, app_today(), allow_fetch=False
        )
        _, rate = await convert_or_none(
            session, Decimal("1"), bill.currency, currency, min(due, app_today()), allow_fetch=False
        )
        if rate is None or left is None:
            unconverted = bill.currency
        else:
            total, paid = (total * rate).quantize(_CENT), (paid * rate).quantize(_CENT)
            remaining = left if due < app_today() else total - paid
    return MonthSheetRow(
        kind="card",
        account_id=card.id,
        description=card.display_name or card.name,
        date=due,
        amount=total,
        settled_amount=paid,
        remaining=ZERO if unconverted else remaining,
        unconverted_currency=unconverted,
        status="settled" if paid >= total else "partial" if paid > 0 else "open" if bill.is_open else "waiting",
    )


def _net_of_credit(billed: Decimal, charged: Decimal, paid_ahead: Decimal) -> bool:
    """Whether a bill was published net of ``paid_ahead``: its total is closer
    to what its purchases came to less the credit than to the purchases."""
    return abs(billed - max(ZERO, charged - paid_ahead)) < abs(billed - charged)


async def _spend_credit(
    session: AsyncSession,
    card: Account,
    credit: Decimal,
    last_due: date,
    until: date,
    planned_for: Optional[_PlannedFor] = None,
) -> Decimal:
    """What is left of a card's ``credit`` from the bill due on ``last_due``
    once each month after it, up to ``until`` and with no bill published, took
    what its own purchases used of it, recorded or still planned, as its own
    bill counts them.

    The walk stops at the furthest month the sheet gives a balance for: past
    it, what the credit still covers is not worked out, and none is counted.
    """
    month = _next_month(last_due.replace(day=1))
    furthest = app_today().replace(day=1) + _FURTHEST_BALANCE
    while month < until and credit:
        if month > furthest:
            return ZERO
        stop = min(_next_month(month), until)
        due, used = await _bill_from_rows(session, card, month, stop)
        if planned_for is not None and (due is None or due >= app_today()):
            used += sum((amount for _, amount in await planned_for(month, stop)), ZERO)
        credit -= min(credit, max(ZERO, used))
        month = _next_month(month)
    return credit


async def _card_rows(
    session: AsyncSession, card: Account, start: date, end: date, *, ignored_too: bool = False
) -> list[Transaction]:
    """The purchases and refunds of the card's bill, its payments left out."""
    result = await session.execute(
        select(Transaction, Category)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id == card.id,
            Transaction.effective_date >= start,
            Transaction.effective_date < end,
            Transaction.source != "opening_balance",
            *([] if ignored_too else [is_not_ignored()]),
            or_(Transaction.type == "debit", Transaction.type == "credit"),
        )
    )
    return [
        tx
        for tx, category in result.unique().all()
        if not (tx.type == "credit" and is_card_payment_credit(tx, category))
    ]


async def _bill_from_rows(
    session: AsyncSession, card: Account, start: date, end: date
) -> tuple[Optional[date], Decimal]:
    """The due date and total of the bill the card's own rows add up to."""
    due: Optional[date] = None
    total = ZERO
    for tx in await _card_rows(session, card, start, end):
        amount = tx_amount_in_account_currency(tx, card.currency)
        total += amount if tx.type == "debit" else -amount
        due = max(due, tx.effective_date) if due else tx.effective_date
    return due, total.quantize(_CENT)
