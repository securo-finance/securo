"""Whether a closed credit-card bill was paid (ADR 0085).

A bill is settled by the payments made after it closed and up to the next
close. They come from the payments the provider lists on its bills and from the
payment credits on the card; one payment often shows up in both, so a credit
that matches a listed payment is counted once.

A card with no published bills is read from its own rows: the cycle's charges
are the total, and payments go to the older debt first. A synced history starts
somewhere in the middle, so there `CardHistory.older` says what is owed from
before.
"""

import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from heapq import heappop, heappush
from typing import Literal, NamedTuple, Optional

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import Transaction
from app.services._query_filters import is_not_ignored, signed_amount_expr
from app.services.card_credits import (
    is_card_payment_credit,
    reported_closing_date,
    tx_amount_in_account_currency,
)
from app.services.credit_card_service import close_date_for_bill, compute_effective_date

ZERO = Decimal("0")

#: The bank may post a payment some days after the date its bill lists.
_SAME_PAYMENT_DAYS = 5

#: Longest a bill stays the newest closed one, with room for a late due date.
RECENT_BILL_DAYS = 100

BillStatus = Literal["open", "partial", "paid"]


@dataclass(frozen=True)
class Payment:
    amount: Decimal
    date: date
    pending: bool = False
    #: When the money left the payer, if that is later than ``date``: a pending
    #: card credit is confirmed by the posted debit it is paired with.
    confirmed_on: Optional[date] = None


def _cash_on(payment: Payment) -> date:
    """The day a payment is known to have left the payer."""
    return payment.confirmed_on or payment.date


@dataclass(frozen=True)
class PaymentCredit:
    """A bill payment among the card's own rows."""

    transaction_id: uuid.UUID
    currency: str
    amount: Decimal
    #: In the card's currency; zero when the row was never converted.
    account_amount: Decimal
    date: date
    pending: bool
    #: The date of the posted debit the credit is paired with, when it differs.
    confirmed_on: Optional[date] = None


@dataclass(frozen=True)
class Settlement:
    due_date: date
    total_amount: Decimal
    currency: str
    status: BillStatus
    paid_amount: Decimal
    #: Payments the bank has not confirmed yet. Not part of `paid_amount`.
    pending_amount: Decimal
    remaining_amount: Decimal
    last_payment_date: Optional[date]
    #: Confirmed money beyond the total of a bill that stops at it: paid
    #: ahead of the next bill. Not part of `paid_amount`.
    paid_beyond: Decimal = ZERO


def settle(
    due_date: date,
    total: Decimal,
    currency: str,
    payments: Iterable[Payment],
    *,
    already_owed: Decimal = ZERO,
    up_to_total: bool = False,
) -> Settlement:
    """The state of a bill of ``total`` after ``payments``, which pay
    ``already_owed`` (debt older than this bill) first.

    With ``up_to_total``, what is paid stops at the bill's total: a published
    bill already nets what was paid ahead of it, so money beyond its total
    is paid ahead of the next one, not of this one (#2557).
    """
    payments = list(payments)
    confirmed = sum((p.amount for p in payments if not p.pending), ZERO)
    pending = sum((p.amount for p in payments if p.pending), ZERO)
    paid = max(ZERO, confirmed - already_owed)
    pending = max(ZERO, confirmed + pending - already_owed) - paid
    beyond = ZERO
    if up_to_total:
        beyond = max(ZERO, paid - max(ZERO, total))
        # A bill in credit has nothing to pay.
        paid = min(paid, max(ZERO, total))
        pending = min(pending, max(ZERO, total) - paid)
    remaining = max(ZERO, total - paid)
    status: BillStatus = "paid" if remaining == 0 else "partial" if paid > 0 else "open"
    return Settlement(
        due_date=due_date,
        total_amount=total,
        currency=currency,
        status=status,
        paid_amount=paid,
        pending_amount=pending,
        remaining_amount=remaining,
        last_payment_date=_paid_on(payments, already_owed + paid) if paid > 0 else None,
        paid_beyond=beyond,
    )


def _paid_on(payments: Sequence[Payment], amount: Decimal) -> date:
    """The day the confirmed ``payments`` reached ``amount``."""
    confirmed = sorted((p for p in payments if not p.pending), key=lambda p: p.date)
    running = ZERO
    for payment in confirmed:
        running += payment.amount
        if running >= amount:
            return payment.date
    return confirmed[-1].date


def _without_twins(
    listed: Sequence[Payment], credits: Sequence[Payment]
) -> tuple[tuple[Payment, ...], tuple[tuple[Payment, Payment], ...]]:
    """The credits left after pairing as many as possible with a listed payment
    of the same amount, the closest dates first, and the pairs made. Both come
    in date order."""
    # For the listed payments so far and the first n credits: how many pair,
    # how far apart (negative), the credits left and the pairs.
    best = [(0, 0, tuple(credits[:n]), ()) for n in range(len(credits) + 1)]
    for payment in listed:
        row = [best[0]]
        for n, credit in enumerate(credits):
            pairs, closeness, left, matched = row[n]
            options = [best[n + 1], (pairs, closeness, (*left, credit), matched)]
            days = abs((credit.date - payment.date).days)
            if days <= _SAME_PAYMENT_DAYS:
                pairs, closeness, left, matched = best[n]
                options.append((pairs + 1, closeness - days, left, (*matched, (payment, credit))))
            row.append(max(options, key=lambda option: option[:2]))
        best = row
    return best[-1][2], best[-1][3]


def _merge_with_twins(
    listed: Sequence[Payment], credits: Sequence[Payment]
) -> tuple[list[Payment], list[tuple[Payment, Payment]]]:
    """`merge_payments`, and each listed payment a credit was found to be."""
    merged = list(listed)
    twins: list[tuple[Payment, Payment]] = []
    for amount in {credit.amount for credit in credits}:
        left, pairs = _without_twins(*(
            sorted((p for p in source if p.amount == amount), key=lambda p: p.date)
            for source in (listed, credits)
        ))
        merged += left
        twins += pairs
    return merged, twins


def merge_payments(listed: Sequence[Payment], credits: Sequence[Payment]) -> list[Payment]:
    """The listed payments, plus the credits that are not one of them."""
    return _merge_with_twins(listed, credits)[0]


def _paid_by(
    merged: Sequence[Payment], twins: Sequence[tuple[Payment, Payment]], paid_by: date
) -> list[Payment]:
    """The payments made by ``paid_by``. A listed payment a confirmed ledger
    credit was found to be takes that credit's day, for the cut-off and for the
    bill it settles: the ledger shows when the money left."""
    twin_of = {id(payment): credit for payment, credit in twins}
    dated = [
        replace(payment, date=credit.date, confirmed_on=credit.confirmed_on)
        if (credit := twin_of.get(id(payment))) is not None and not credit.pending
        else payment
        for payment in merged
    ]
    return [payment for payment in dated if _cash_on(payment) <= paid_by]


def _listed_payments(bills: Iterable[CreditCardBill]) -> dict[str, list[Payment]]:
    """Every payment the provider lists on ``bills``, once each, by its currency.

    A bill may list the payment of one in another currency. On one bill, an id
    names one payment per currency, and one without an id is known by its
    currency, amount and date: twice on a bill is two. Across bills, the same
    currency, amount and date is the same payment, also under another id: a
    bank can list a payment on the bill before and on the bill after, each with
    an id of its own. So each payment counts as many times as the bill that
    lists it most often has it.
    """
    # An id keeps the payment it named first, as a bill listed it.
    named: dict[tuple[str, str], tuple[str, Payment]] = {}
    most: Counter[tuple[str, Payment]] = Counter()
    for bill in bills:
        listed: dict[object, tuple[str, Payment]] = {}
        unnamed: Counter[tuple[str, Payment]] = Counter()
        for raw in bill.payments or []:
            try:
                payment = Payment(Decimal(raw["amount"]), date.fromisoformat(raw["date"]))
                entry = (str(raw["currency"]).upper(), payment)
            except (KeyError, TypeError, ValueError, InvalidOperation):
                continue
            if external_id := raw.get("external_id"):
                key: object = (entry[0], str(external_id))
                entry = named.setdefault((entry[0], str(external_id)), entry)
            else:
                unnamed[entry] += 1
                key = (entry, unnamed[entry])
            listed.setdefault(key, entry)
        on_bill = Counter(listed.values())
        for entry, times in on_bill.items():
            most[entry] = max(most[entry], times)
    by_currency: dict[str, list[Payment]] = defaultdict(list)
    for (currency, payment), times in most.items():
        # Each its own object: `_paid_by` tells equal payments apart by identity.
        by_currency[currency] += [replace(payment) for _ in range(times)]
    return by_currency


def _closed_on(bill: CreditCardBill, close_day: Optional[int]) -> Optional[date]:
    # Strictly before the due date, so a payment on the due day of a card that
    # closes that same day is for the bill that falls due.
    reported = reported_closing_date(bill)
    if reported is None and close_day:
        return close_date_for_bill(bill.due_date, close_day)
    return reported


def _made_by(credit: PaymentCredit, today: date) -> bool:
    """Whether the money left by ``today``: a card can date its side after the
    debit that paid it."""
    return min(credit.date, credit.confirmed_on or credit.date) <= today


def _in_account_currency(credits: Iterable[PaymentCredit]) -> list[Payment]:
    return [
        Payment(c.account_amount, c.date, c.pending, c.confirmed_on)
        for c in credits if c.account_amount > 0
    ]


def settle_bills(
    account: Account,
    bills: Sequence[CreditCardBill],
    credits: Sequence[PaymentCredit],
    today: date,
    *,
    currencies: set[str],
    paid_by: Optional[date] = None,
) -> dict[uuid.UUID, Settlement]:
    """The settlement of each closed bill, by bill id.

    A bill whose close is unknown or still ahead has none. ``bills`` may be a
    recent slice, but must include every bill after its oldest one;
    ``currencies`` are those of every bill of the card.
    """
    by_currency: dict[str, list[CreditCardBill]] = defaultdict(list)
    for bill in bills:
        by_currency[bill.currency.upper()].append(bill)
    listed = _listed_payments(bills)
    # A credit pays the bills in its own currency. Only when the card has none
    # does it pay, converted, those in the card's.
    received: dict[str, list[Payment]] = defaultdict(list)
    converted: list[PaymentCredit] = []
    for credit in credits:
        if credit.currency in currencies:
            received[credit.currency].append(
                Payment(credit.amount, credit.date, credit.pending, credit.confirmed_on)
            )
        else:
            converted.append(credit)
    received[account.currency.upper()] += _in_account_currency(converted)
    settlements: dict[uuid.UUID, Settlement] = {}
    for currency, own_bills in by_currency.items():
        payments, twins = _merge_with_twins(listed.get(currency, []), received.get(currency, []))
        if paid_by is not None:
            payments = _paid_by(payments, twins, paid_by)
        settlements |= _settle_one_currency(account, own_bills, payments, today)
    return settlements


def _settle_one_currency(
    account: Account, bills: Sequence[CreditCardBill], payments: Sequence[Payment], today: date
) -> dict[uuid.UUID, Settlement]:
    closes = sorted(
        (
            (close, bill)
            for bill in bills
            if (close := _closed_on(bill, account.statement_close_day)) is not None
        ),
        key=lambda pair: (pair[0], pair[1].due_date),
    )
    settlements: dict[uuid.UUID, Settlement] = {}
    for index, (close, bill) in enumerate(closes):
        if close > today:
            break
        # A payment on the close day is for the bill before: cards that close
        # on their due day receive it then. Until the bank publishes the next
        # bill, the newest one takes what arrives: the debt is the same.
        until = closes[index + 1][0] if index + 1 < len(closes) else date.max
        settlements[bill.id] = settle(
            bill.due_date,
            Decimal(bill.total_amount),
            bill.currency,
            [p for p in payments if close < p.date <= until],
            up_to_total=True,
        )
    return settlements


async def _payment_credits(
    session: AsyncSession, accounts: dict[uuid.UUID, Account], since: date,
    until: Optional[date] = None,
) -> dict[uuid.UUID, list[PaymentCredit]]:
    """The bill payments received by each card from ``since`` to ``until``, today by default."""
    # A card lists the rows of its open bill as pending. The posted debit a
    # payment is paired with shows the money already left.
    other_leg = aliased(Transaction)
    posted_leg = (
        select(func.min(other_leg.date))
        .where(
            other_leg.transfer_pair_id == Transaction.transfer_pair_id,
            other_leg.id != Transaction.id,
            other_leg.type == "debit",
            other_leg.status == "posted",
        )
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Transaction, Category, posted_leg)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(accounts),
            Transaction.type == "credit",
            Transaction.date >= since,
            Transaction.date <= (until or app_today()),
            Transaction.source != "opening_balance",
            # Pending, a recurring row only holds the place of the bank's.
            or_(Transaction.source != "recurring", Transaction.status == "posted"),
            Transaction.is_ignored.is_(False),
            or_(Transaction.category_id.is_(None), Category.is_ignored.is_(False)),
        )
    )
    payments: dict[uuid.UUID, list[PaymentCredit]] = defaultdict(list)
    for tx, category, debited_on in rows.all():
        if not is_card_payment_credit(tx, category):
            continue
        pending = tx.status == "pending"
        payments[tx.account_id].append(PaymentCredit(
            transaction_id=tx.id,
            currency=tx.currency.upper(),
            amount=abs(Decimal(str(tx.amount))),
            account_amount=tx_amount_in_account_currency(tx, accounts[tx.account_id].currency),
            date=tx.date,
            pending=pending and debited_on is None,
            # Paired, a payment left the payer the day its debit posted, before
            # or after the card's credit.
            confirmed_on=debited_on if debited_on is not None and debited_on != tx.date else None,
        ))
    return payments


async def get_bill_currencies(
    session: AsyncSession, account_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, set[str]]:
    """The currencies each card has ever had a bill in; cards without bills are left out."""
    rows = await session.execute(
        select(CreditCardBill.account_id, CreditCardBill.currency)
        .where(CreditCardBill.account_id.in_(account_ids))
        .distinct()
    )
    currencies: dict[uuid.UUID, set[str]] = defaultdict(set)
    for account_id, currency in rows:
        currencies[account_id].add(currency.upper())
    return currencies


async def get_bill_settlements(
    session: AsyncSession, account: Account, bills: Sequence[CreditCardBill],
    *, paid_by: Optional[date] = None,
) -> dict[uuid.UUID, Settlement]:
    """The settlement of each closed bill in ``bills``, by bill id, counting
    only what was paid by ``paid_by`` when given."""
    if not bills:
        return {}
    since = min(bill.due_date for bill in bills) - timedelta(days=RECENT_BILL_DAYS)
    today = app_today()
    credits = await _payment_credits(session, {account.id: account}, since, date.max)
    currencies = await get_bill_currencies(session, [account.id])
    # The bill before the oldest one may be where the bank lists its payment.
    sources = await session.scalars(
        select(CreditCardBill).where(
            CreditCardBill.account_id == account.id, CreditCardBill.due_date >= since
        )
    )
    settlements = settle_bills(
        account, sources.all(), [c for c in credits[account.id] if _made_by(c, today)], today,
        currencies=currencies[account.id], paid_by=paid_by,
    )
    return {bill.id: settlements[bill.id] for bill in bills if bill.id in settlements}


async def get_listed_credits(session: AsyncSession, accounts: Iterable[Account]) -> set[uuid.UUID]:
    """The paired credits on ``accounts`` that settle no bill by themselves,
    ignored or not made yet, but that the bank lists on one: the listed payment
    has settled it. The listed payments go first to the credits `settle_bills`
    counts, matched as it does: one of those stands for no other."""
    by_id = {account.id: account for account in accounts}
    bills: dict[uuid.UUID, list[CreditCardBill]] = defaultdict(list)
    for bill in await session.scalars(select(CreditCardBill).where(CreditCardBill.account_id.in_(by_id))):
        bills[bill.account_id].append(bill)
    today, found = app_today(), set()
    for account_id, own_bills in bills.items():
        account = by_id[account_id]
        currencies = {bill.currency.upper() for bill in own_bills}
        listed = {code: rows for code, rows in _listed_payments(own_bills).items() if code in currencies}
        if not listed:
            continue
        since = min(p.date for rows in listed.values() for p in rows) - timedelta(days=_SAME_PAYMENT_DAYS)
        # By identity: two equal payments are two.
        ids: dict[int, uuid.UUID] = {}
        settling: dict[str, list[Payment]] = defaultdict(list)
        counted: set[uuid.UUID] = set()
        for credit in (await _payment_credits(session, {account_id: account}, since, date.max))[account_id]:
            if not _made_by(credit, today):
                continue
            counted.add(credit.transaction_id)
            own = credit.currency in currencies
            payment = Payment(credit.amount if own else credit.account_amount, credit.date)
            settling[credit.currency if own else account.currency.upper()].append(payment)
            if credit.pending:
                ids[id(payment)] = credit.transaction_id
        waiting: dict[str, list[Payment]] = defaultdict(list)
        for tx in await session.scalars(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.type == "credit",
                Transaction.transfer_pair_id.is_not(None),
                Transaction.date >= since,
                Transaction.id.not_in(counted),
            )
        ):
            own = tx.currency.upper() in currencies
            payment = Payment(
                abs(Decimal(str(tx.amount))) if own else tx_amount_in_account_currency(tx, account.currency), tx.date
            )
            waiting[tx.currency.upper() if own else account.currency.upper()].append(payment)
            ids[id(payment)] = tx.id
        for code, payments in listed.items():
            _, taken = _merge_with_twins(payments, settling[code])
            used = {id(payment) for payment, _ in taken}
            _, twins = _merge_with_twins([p for p in payments if id(p) not in used], waiting[code])
            found |= {ids[id(credit)] for _, credit in (*taken, *twins) if id(credit) in ids}
    return found


@dataclass(frozen=True)
class _Cycle:
    """The newest closed cycle of a card with no published bills."""

    close: date
    due: date
    previous_close: date
    previous_due: date
    #: Of the bill before the previous one.
    oldest_due: date


def _closed_cycle(account: Account, today: date) -> Optional[_Cycle]:
    close_day, due_day = account.statement_close_day, account.payment_due_day
    if not close_day or not due_day:
        return None
    day = timedelta(days=1)
    close = close_date_for_bill(today + day, close_day)
    previous = close_date_for_bill(close, close_day)
    oldest = close_date_for_bill(previous, close_day)
    due, previous_due, oldest_due = (
        compute_effective_date(d - day, close_day, due_day) for d in (close, previous, oldest)
    )
    return _Cycle(close, due, previous, previous_due, oldest_due)


def _owing_rows() -> tuple:
    """Which of a card's rows say what it owes. The payments are also left out,
    by row: a person can move one to another bill, and only its own date says
    what it pays."""
    return (
        is_not_ignored(),
        # A recurring payment the bank has not listed, as in `_payment_credits`.
        not_(and_(
            Transaction.source == "recurring",
            Transaction.status == "pending",
            Transaction.type == "credit",
        )),
    )


async def _owed(
    session: AsyncSession, account: Account, credits: Sequence[PaymentCredit], *where
) -> Decimal:
    """Charges less refunds."""
    signed = await session.scalar(
        select(func.coalesce(func.sum(signed_amount_expr(account.currency)), 0)).where(
            Transaction.account_id == account.id,
            Transaction.id.not_in([c.transaction_id for c in credits]),
            *_owing_rows(), *where,
        )
    )
    return -Decimal(str(signed)).quantize(Decimal("0.01"))


async def _owed_at_close(
    session: AsyncSession,
    account: Account,
    credits: Sequence[PaymentCredit],
    payments: Sequence[Payment],
    cycle: _Cycle,
    history: "CardHistory",
) -> Decimal:
    """What was owed from before ``cycle`` when it closed. Negative is money
    paid ahead of the close."""
    if account.connection_id is not None:
        await history.load(session, [account])
        older, _ = history.older(
            account, [account],
            previous_due=cycle.previous_due, due=cycle.due, close=cycle.close,
        )
        return older
    # The whole ledger, opening balance included. An unconfirmed payment has
    # not paid anything yet, whatever its date.
    return await _owed(
        session, account, credits, _before(cycle.previous_due, cycle.due)
    ) - sum((p.amount for p in payments if not p.pending and p.date < cycle.close), ZERO)


class _Row(NamedTuple):
    """One of a card's rows that say what it owes."""

    day: date
    #: The due date of the bill it is on.
    due: date
    opening: bool
    #: Negative for a refund.
    owed: Decimal


@dataclass(order=True)
class _Debt:
    """What is still unpaid of a charge. The oldest bill's sorts first."""

    due: date
    day: date
    order: int
    left: Decimal = field(compare=False)


#: How long after a synced history starts a payment can still be for the bill
#: that closed before it: one cycle.
_UNSEEN_BILL_DAYS = timedelta(days=31)
#: How long past due a charge still waits for its own payment before an opening
#: credit covers it: longer than a late payment takes, shorter than a cycle.
_LATE_PAYMENT_DAYS = timedelta(days=10)


class CardHistory:
    """The rows and payments of synced cards, read once for all the cards and
    months of one request, whatever payment window the caller loaded."""

    def __init__(self) -> None:
        self._rows: dict[uuid.UUID, list[_Row]] = {}
        self._payments: dict[uuid.UUID, list[Payment]] = {}
        self._read: dict[tuple, tuple[dict, dict, Decimal]] = {}

    async def load(self, session: AsyncSession, cards: Iterable[Account]) -> None:
        missing = {card.id: card for card in cards if card.id not in self._rows}
        if not missing:
            return
        # One dated ahead pays nothing yet, and is no refund either.
        credits = await _payment_credits(session, missing, date.min, date.max)
        today = app_today()
        paying = {c.transaction_id for own in credits.values() for c in own}
        for card_id in missing:
            self._rows[card_id] = []
            self._payments[card_id] = _in_account_currency(
                c for c in credits[card_id] if _made_by(c, today)
            )
        rows = await session.execute(
            select(
                Transaction.account_id, Transaction.id, Transaction.date, Transaction.effective_date,
                Transaction.source, signed_amount_expr(Account.currency),
            )
            .join(Account, Account.id == Transaction.account_id)
            .where(Transaction.account_id.in_(missing), *_owing_rows())
        )
        for card_id, tx_id, day, due, source, signed in rows.all():
            if tx_id not in paying:
                self._rows[card_id].append(
                    _Row(day, due, source == "opening_balance", -Decimal(str(signed)))
                )

    def payments(self, card: Account, paid_by: Optional[date] = None) -> list[Payment]:
        """The card's confirmed payments, only those made by ``paid_by`` when given."""
        return [
            p for p in self._payments[card.id]
            if not p.pending and (paid_by is None or _cash_on(p) <= paid_by)
        ]

    def older(
        self,
        card: Account,
        line: Sequence[Account],
        *,
        previous_due: date,
        due: date,
        close: date,
        paid_by: Optional[date] = None,
    ) -> tuple[Decimal, Optional[date]]:
        """What a synced ``card`` with no published bills owed from before the
        bill due on ``due`` when it closed, and when the newest of that debt
        was due. Negative is this bill's own charges paid ahead. ``line`` is
        the synced cards of its credit line, itself included, already loaded.

        The rows of the whole line are read in order. Each payment made before
        the close pays what had been charged by its day, the oldest bill first,
        on whichever card, and money beyond that paid rows the history lacks.
        The synthetic opening balance, when a debt, is the bill that closed
        before the history: it takes payments first for one cycle and is never
        carried. A credit one stands for payments the bank didn't list: it
        covers what is `_LATE_PAYMENT_DAYS` past due when a payment arrives.

        A payment the bank didn't list leaves a bill unpaid here, so what is
        carried is never more than the line's whole ledger, opening balance
        included, says was owed before this bill: that is what the bank's own
        balance confirms. Debt is remembered as long as a published bill is,
        `RECENT_BILL_DAYS` from its due date.
        """
        key = (tuple(member.id for member in line), previous_due, close, paid_by)
        if key not in self._read:
            self._read[key] = self._pay_in_order(line, previous_due, close, paid_by)
        unpaid, refunds, ledger = self._read[key]
        since = min(app_today(), due) - timedelta(days=RECENT_BILL_DAYS)
        older = [d for d in unpaid[card.id] if since <= d.due <= previous_due]
        current = sum(
            (r.owed for r in self._rows[card.id] if not r.opening and previous_due < r.due <= due),
            ZERO,
        )
        current_unpaid = sum((d.left for d in unpaid[card.id] if previous_due < d.due <= due), ZERO)
        owed = sum((d.left for d in older), ZERO) - current + current_unpaid - refunds.get(card.id, ZERO)
        # Paid ahead is only what the whole ledger also has: a payment can be
        # for debt from before the history, which the charges here don't list.
        owed = max(owed, min(ZERO, ledger))
        return owed.quantize(Decimal("0.01")), max((d.due for d in older), default=None)

    def _pay_in_order(
        self, line: Sequence[Account], previous_due: date, close: date, paid_by: Optional[date]
    ) -> tuple[dict[uuid.UUID, list[_Debt]], dict[uuid.UUID, Decimal], Decimal]:
        """What of each card's charges the payments made before ``close`` left
        unpaid, the refunds that had nothing to take off, and what the line's
        whole ledger says was owed before the bill."""
        rows = [(member.id, row) for member in line for row in self._rows[member.id]]
        payments = [
            p for member in line for p in self.payments(member, paid_by) if p.date < close
        ]
        #: What the whole ledger says was owed before the bill.
        ledger = sum(
            (row.owed for _, row in rows if row.opening or row.due <= previous_due), ZERO
        ) - sum((p.amount for p in payments), ZERO)
        #: An opening credit: payments the bank did not list.
        unlisted = sum((-row.owed for _, row in rows if row.opening and row.owed < 0), ZERO)
        #: Due on the last day a payment can be for them.
        openings = [
            _Debt(row.day + _UNSEEN_BILL_DAYS, row.day, 0, row.owed)
            for _, row in rows if row.opening and row.owed > 0
        ]
        # A day's charges come before its payments.
        events = sorted(
            [((row.day, 0, row.due), card_id, row.owed) for card_id, row in rows if not row.opening]
            + [((p.date, 1, p.date), None, p.amount) for p in payments],
            key=lambda event: event[0],
        )
        #: Per card, a heap of what is unpaid: paid off, a charge leaves it.
        unpaid: dict[uuid.UUID, list[_Debt]] = {member.id: [] for member in line}
        refunds: dict[uuid.UUID, Decimal] = {}

        def pay(amount: Decimal, cards: Sequence[uuid.UUID]) -> Decimal:
            """Pay the oldest debt on ``cards`` first; what is left over."""
            while amount > 0:
                heaps = [unpaid[card_id] for card_id in cards if unpaid[card_id]]
                if not heaps:
                    break
                heap = min(heaps, key=lambda h: h[0])
                part = min(amount, heap[0].left)
                heap[0].left -= part
                amount -= part
                if not heap[0].left:
                    heappop(heap)
            return amount

        for order, ((day, _, due), card_id, amount) in enumerate(events):
            if card_id is None:
                late = sum(
                    (d.left for heap in unpaid.values() for d in heap if d.due + _LATE_PAYMENT_DAYS < day),
                    ZERO,
                )
                # The oldest first, so only the late ones are reached.
                covered = min(unlisted, late)
                pay(covered, list(unpaid))
                unlisted -= covered
                for opening in openings:
                    if day <= opening.due:
                        part = min(amount, opening.left)
                        opening.left -= part
                        amount -= part
                pay(amount, list(unpaid))
            elif amount < 0:
                # A refund comes off its own card's debt, then the line's.
                left = pay(pay(-amount, [card_id]), list(unpaid))
                refunds[card_id] = refunds.get(card_id, ZERO) + left
            else:
                for holder in (card_id, *refunds):
                    part = min(amount, refunds.get(holder, ZERO))
                    if part:
                        refunds[holder] -= part
                        amount -= part
                if amount:
                    heappush(unpaid[card_id], _Debt(due, day, order, amount))

        owed_before = sum(
            (d.left for heap in unpaid.values() for d in heap if d.due <= previous_due), ZERO
        )
        pay(owed_before - max(ZERO, ledger), list(unpaid))
        return unpaid, refunds, ledger


def _before(previous_due: date, due: date):
    """The rows owed before the bill due on ``due``, an opening balance on it included."""
    return or_(
        Transaction.effective_date <= previous_due,
        and_(Transaction.effective_date <= due, Transaction.source == "opening_balance"),
    )


async def get_credit_for_month(
    session: AsyncSession, account: Account, start: date, end: date, *,
    line: Sequence[Account], history: CardHistory, paid_by: Optional[date] = None,
) -> tuple[Decimal, Optional[date], Optional[date]]:
    """For a card with no published bills: the confirmed payments left for the
    bill due from ``start`` until before ``end`` once the older debt took its
    part, the day that bill closes, when the card says, and when the newest of
    the older debt was due. ``line`` is the cards of its credit line, itself
    included, and ``history`` what the request has read of the synced ones.

    Payments made before the close count as well as later ones. Negative is
    older debt still to pay. Unlike `_settle_from_rows`, a bill past due and
    not covered has its answer too: its caller asks about that very month.
    """
    cycle = _cycle_due_in(account, start, end)
    close = cycle.close if cycle else None
    day = timedelta(days=1)
    if account.connection_id is not None:
        members = [c for c in line if c.connection_id is not None]
        await history.load(session, members)
        # Without cycle days, a bill is what is charged in the month.
        older, older_due = history.older(
            account, members,
            previous_due=cycle.previous_due if cycle else start - day,
            due=cycle.due if cycle else end - day,
            close=close or start,
            paid_by=paid_by,
        )
        paid = sum((p.amount for p in history.payments(account, paid_by) if p.date >= (close or start)), ZERO)
        return paid - older, close, older_due
    credits = await _payment_credits(session, {account.id: account}, date.min, date.max)
    today = app_today()
    payments = [
        p for p in _in_account_currency(c for c in credits[account.id] if _made_by(c, today))
        if not p.pending and (paid_by is None or _cash_on(p) <= paid_by)
    ]
    older = await _owed(session, account, credits[account.id], _before(start - day, end - day))
    older_due = await session.scalar(
        select(func.max(Transaction.effective_date)).where(
            Transaction.account_id == account.id,
            Transaction.type == "debit",
            Transaction.effective_date < start,
            is_not_ignored(),
        )
    ) if older > 0 else None
    return sum((p.amount for p in payments), ZERO) - older, close, older_due


def cycle_close_due_in(account: Account, start: date, end: date) -> Optional[date]:
    """The day the bill due from ``start`` until before ``end`` closes, when the
    card's cycle days say there is one."""
    cycle = _cycle_due_in(account, start, end)
    return cycle.close if cycle else None


def _cycle_due_in(account: Account, start: date, end: date) -> Optional[_Cycle]:
    """The card's cycle whose bill is due from ``start`` until before ``end``."""
    day = timedelta(days=1)
    cycle = _closed_cycle(account, end - day)
    while cycle is not None and cycle.due >= end:
        cycle = _closed_cycle(account, cycle.close - day)
    return cycle if cycle is not None and cycle.due >= start else None


async def _settle_from_rows(
    session: AsyncSession, account: Account, credits: Sequence[PaymentCredit], today: date,
    history: CardHistory,
) -> Optional[Settlement]:
    """The newest closed cycle of a card with no published bills.

    None when the cycle has nothing to pay, or is past due and not covered:
    there is no statement that says it is late, so the card keeps counting
    down to its next due date.
    """
    cycle = _closed_cycle(account, today)
    if cycle is None:
        return None

    payments = _in_account_currency(credits)
    charges = await _owed(
        session, account, credits,
        Transaction.effective_date > cycle.previous_due,
        Transaction.effective_date <= cycle.due,
        Transaction.source != "opening_balance",
    )
    if charges <= 0:
        return None
    older = await _owed_at_close(session, account, credits, payments, cycle, history)
    # Paid ahead of the close: the bill is smaller by that much.
    total = max(ZERO, charges + min(ZERO, older))
    settlement = settle(
        cycle.due,
        total,
        account.currency,
        [
            p for p in payments
            if p.date >= cycle.close or (p.pending and p.date >= cycle.previous_close)
        ],
        already_owed=max(ZERO, older),
    )
    covered = settlement.pending_amount >= settlement.remaining_amount
    return settlement if covered or cycle.due >= today else None


async def get_current_settlements(
    session: AsyncSession, accounts: Iterable[Account]
) -> dict[uuid.UUID, Settlement]:
    """The newest closed bill of each credit card, by account id."""
    cards = {a.id: a for a in accounts if a.type == "credit_card" and not a.is_closed}
    if not cards:
        return {}
    today = app_today()
    since = today - timedelta(days=RECENT_BILL_DAYS)
    bills: dict[uuid.UUID, list[CreditCardBill]] = defaultdict(list)
    currencies = await get_bill_currencies(session, cards)
    if currencies:
        for bill in await session.scalars(
            select(CreditCardBill).where(
                CreditCardBill.account_id.in_(currencies), CreditCardBill.due_date >= since
            )
        ):
            bills[bill.account_id].append(bill)
    # The oldest of those bills may have been paid well before its due date.
    credits = await _payment_credits(session, cards, since - timedelta(days=RECENT_BILL_DAYS))

    history = CardHistory()
    await history.load(session, [
        card for account_id, card in cards.items()
        if account_id not in currencies and card.connection_id is not None
    ])

    current: dict[uuid.UUID, Settlement] = {}
    for account_id, card in cards.items():
        if account_id not in currencies:
            settlement = await _settle_from_rows(session, card, credits[account_id], today, history)
        else:
            closed = settle_bills(
                card, bills[account_id], credits[account_id], today,
                currencies=currencies[account_id],
            )
            settlement = max(
                closed.values(),
                key=lambda s: (s.due_date, s.currency.upper() == card.currency.upper()),
                default=None,
            )
            if settlement is not None and not _speaks_for_today(card, settlement, today):
                settlement = None
        if settlement is not None:
            current[account_id] = settlement
    return current


def _speaks_for_today(card: Account, settlement: Settlement, today: date) -> bool:
    """Whether the card still shows this bill once it is past due."""
    if settlement.due_date >= today:
        return True
    if settlement.pending_amount < settlement.remaining_amount:
        # One payment settles every card on a shared line and lands on one of
        # them, so no payment here doesn't mean this card's bill is late.
        return card.shared_balance_group is None
    # Covered, it is shown until the next cycle closes.
    cycle = _closed_cycle(card, today)
    return cycle is None or cycle.previous_due < settlement.due_date


async def get_shared_line_bills(
    session: AsyncSession, accounts: Iterable[Account]
) -> dict[str, Optional[Decimal]]:
    """What each shared credit line still owes on its cards' open bills, by
    ``shared_balance_group``, in the cards' currency.

    A line's payment lands on one of its cards, and each card's own
    settlement stops at its bill's total, so a card can't tell what the line
    paid. The line's open bills (each card's earliest bill due on or after
    today) are settled together by every payment its cards received since
    the earliest of them closed. None when a card has no such bill, its close
    is unknown, or the bills are in another currency than the cards': the
    line's balance stands in then."""
    today = app_today()
    groups: dict[str, list[Account]] = defaultdict(list)
    for account in accounts:
        if account.type == "credit_card" and not account.is_closed and account.shared_balance_group:
            groups[account.shared_balance_group].append(account)
    if not groups:
        return {}
    cards = {card.id: card for members in groups.values() for card in members}
    open_bills: dict[uuid.UUID, CreditCardBill] = {}
    # An earlier bill may be where the bank lists the payment of these.
    recent: dict[uuid.UUID, list[CreditCardBill]] = defaultdict(list)
    for bill in await session.scalars(
        select(CreditCardBill)
        .where(
            CreditCardBill.account_id.in_(cards),
            CreditCardBill.due_date >= today - timedelta(days=RECENT_BILL_DAYS),
        )
        .order_by(CreditCardBill.due_date)
    ):
        recent[bill.account_id].append(bill)
        if bill.due_date >= today:
            open_bills.setdefault(bill.account_id, bill)
    currencies = await get_bill_currencies(session, cards)
    closes = {
        account_id: _closed_on(bill, cards[account_id].statement_close_day)
        for account_id, bill in open_bills.items()
    }
    known = [close for close in closes.values() if close is not None]
    credits = await _payment_credits(session, cards, min(known)) if known else {}

    owed: dict[str, Optional[Decimal]] = {}
    for group, members in groups.items():
        bills = [open_bills.get(card.id) for card in members]
        line_closes = [closes.get(card.id) for card in members]
        currency = members[0].currency.upper()
        if (
            any(bill is None for bill in bills)
            or any(close is None for close in line_closes)
            or any(card.currency.upper() != currency for card in members)
            or any(bill.currency.upper() != currency for bill in bills if bill is not None)
        ):
            owed[group] = None
            continue
        line_bills = [bill for bill in bills if bill is not None]
        closed = min(close for close in line_closes if close is not None)
        # As `settle_bills`: a credit pays the bills in its own currency, and
        # only when its card has none in it does it pay these, converted.
        received: list[Payment] = []
        for card in members:
            own = currencies.get(card.id, set())
            for credit in credits.get(card.id, []):
                if credit.currency == currency:
                    received.append(Payment(credit.amount, credit.date, credit.pending))
                elif credit.currency not in own and credit.account_amount > 0:
                    received.append(Payment(credit.account_amount, credit.date, credit.pending))
        listed = _listed_payments(bill for card in members for bill in recent[card.id])
        payments = [
            payment
            for payment in merge_payments(listed.get(currency, []), received)
            if closed < payment.date <= today
        ]
        settlement = settle(
            min(bill.due_date for bill in line_bills),
            sum((Decimal(bill.total_amount) for bill in line_bills), ZERO),
            currency,
            payments,
            up_to_total=True,
        )
        covered = settlement.status == "paid" or (
            settlement.pending_amount > 0 and settlement.pending_amount >= settlement.remaining_amount
        )
        owed[group] = ZERO if covered else settlement.remaining_amount
    return owed
