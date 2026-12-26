"""The remaining installments of a connected card's purchase, before the bank
lists them.

Some providers list every installment of a purchase from the day it is made,
each dated in the month it is billed. Others, Pluggy on most Brazilian cards
among them, list only the installment of the bill that is open: a purchase in
12 installments shows one row a month, and the months after the current bill
look empty in forecasts, budgets and the calendar.

Each synced installment says which purchase it belongs to and where it is in
the series (``installment_number`` of ``total_installments``, with the
purchase date and total). From the latest one that arrived, this module writes
the installments still to come as the rows a provider that lists them would
have sent: ``source == "sync"``, ``pending``, carrying the same installment
fields. Balances, forecasts and the held-installment rules then read them the
way they already read such rows, with no branch of their own.

A projection is a synthetic row, like the ``bill_charge:*`` rows: its
``external_id`` starts with ``installment_projection:``, sync matching never
takes it for a provider row, and each run rewrites the account's projections
from what the bank sent. When the real installment arrives, its projection is
dropped. A projection is always dated after today, so the provider balance a
sync reconciles against (``sync_opening_balance_for_connected_account``) never
counts one; it is dropped once the bill it was projected on is due.
"""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.transaction import Transaction
from app.services.loan_schedule import add_months

PROJECTION_PREFIX = "installment_projection:"

# "STORE 05/12" names the installment it is; its projection names its own.
_NUMBERED = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})\s*$")

# How far apart the purchase dates of one purchase's installments can be, and
# how much its installments' amounts can differ: banks date some installments
# a day off the first one's purchase, and round the first installment apart.
_SAME_PURCHASE_DAYS = 3
_SAME_AMOUNT_CENTS = Decimal("0.10")


def is_projection(tx: Transaction) -> bool:
    """Whether ``tx`` is a projected installment, not a row a provider sent."""
    return bool(tx.external_id and tx.external_id.startswith(PROJECTION_PREFIX))


def projects_installments(account: Account) -> bool:
    """Whether ``account`` is a card whose installments come from a provider."""
    return bool(account.connection_id and account.type == "credit_card")


@dataclass
class _Series:
    """The installments a provider sent of what it says is one purchase."""

    purchased: date
    total: int
    total_amount: Optional[Decimal]
    tx_type: str
    currency: str
    numbers: set[int] = field(default_factory=set)
    latest_number: int = 0
    latest: Optional[Transaction] = None

    def take(self, number: int, tx: Transaction) -> None:
        self.numbers.add(number)
        if self.latest is None or (number, tx.date) > (self.latest_number, self.latest.date):
            self.latest_number, self.latest = number, tx

    def is_same_purchase(self, other: "_Series") -> bool:
        """Whether ``other`` is this purchase under a purchase date a few days
        off. Two purchases of the same amount on close days each have their
        own installment 1, 2, ..., so two series sharing a number never are."""
        if (self.total, self.tx_type, self.currency) != (
            other.total, other.tx_type, other.currency
        ):
            return False
        if None not in (self.total_amount, other.total_amount) and (
            self.total_amount != other.total_amount
        ):
            return False
        if abs((self.purchased - other.purchased).days) > _SAME_PURCHASE_DAYS:
            return False
        if self.latest is None or other.latest is None:
            return False
        if abs(Decimal(self.latest.amount) - Decimal(other.latest.amount)) > _SAME_AMOUNT_CENTS:
            return False
        return not (self.numbers & other.numbers)

    def absorb(self, other: "_Series") -> None:
        self.purchased = min(self.purchased, other.purchased)
        self.total_amount = self.total_amount or other.total_amount
        for number in other.numbers:
            self.numbers.add(number)
        if other.latest is not None and other.latest_number > self.latest_number:
            self.latest_number, self.latest = other.latest_number, other.latest


def _series_of(sent: Sequence[Transaction]) -> list[_Series]:
    """The purchases behind ``sent``, one series each."""
    by_key: dict[tuple, _Series] = {}
    for tx in sent:
        purchased, number, total = (
            tx.installment_purchase_date, tx.installment_number, tx.total_installments
        )
        if purchased is None or number is None or total is None:
            continue
        currency = (tx.currency or "").upper()
        key = (purchased, total, tx.installment_total_amount, tx.type, currency)
        series = by_key.get(key)
        if series is None:
            series = by_key[key] = _Series(
                purchased, total, tx.installment_total_amount, tx.type, currency
            )
        series.take(number, tx)
    merged: list[_Series] = []
    for series in sorted(by_key.values(), key=lambda s: s.purchased):
        same = next((kept for kept in merged if kept.is_same_purchase(series)), None)
        if same is None:
            merged.append(series)
        else:
            same.absorb(series)
    return merged


def _projection_external_id(account_id: uuid.UUID, series: _Series, number: int) -> str:
    # The earliest purchase date names the series: a later installment a day
    # off does not move it.
    identity = uuid.uuid5(
        account_id,
        f"{series.purchased.isoformat()}|{series.total}|{series.tx_type}|{series.currency}",
    )
    return f"{PROJECTION_PREFIX}{identity.hex}:{number}"


def _renumbered(text: str, number: int, total: int) -> str:
    """``text`` with its trailing ``k/n`` changed to this installment's."""
    match = _NUMBERED.search(text)
    if not match or int(match.group(2)) != total:
        return text
    width = len(match.group(1))
    return f"{text[: match.start()]}{number:0{width}d}/{match.group(2)}"


async def refresh_installment_projections(
    session: AsyncSession, account: Account
) -> None:
    """Write the installments still to come of each purchase on ``account``.

    For every purchase the provider sent installments of, the installments
    after the latest one that arrived are projected a month apart from it, on
    the same day of the month and the same bill due day. One already sent is
    never projected, and a projection whose bill is due by today is left out:
    by then the bank has listed the real one, or the purchase was cancelled.
    A purchase whose next installment should already have been listed is not
    projected at all: it was cancelled, refunded or paid off early.
    Rows from earlier runs are updated in place, and those no longer wanted
    are deleted. Does not commit.
    """
    if not projects_installments(account):
        return
    today = app_today()

    sent = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.source == "sync",
                or_(
                    Transaction.external_id.is_(None),
                    Transaction.external_id.not_like(f"{PROJECTION_PREFIX}%"),
                ),
                Transaction.installment_purchase_date.is_not(None),
                Transaction.installment_number.is_not(None),
                Transaction.total_installments > 1,
                Transaction.is_ignored.is_(False),
            )
        )
    ).scalars().all()
    # Every projection, an ignored one too: it keeps its row and the
    # person's choice instead of coming back as a second one.
    existing: dict[str, Transaction] = {
        tx.external_id: tx
        for tx in (
            await session.execute(
                select(Transaction).where(
                    Transaction.account_id == account.id,
                    Transaction.external_id.like(f"{PROJECTION_PREFIX}%"),
                )
            )
        ).scalars()
        if tx.external_id
    }

    wanted: set[str] = set()
    for series in _series_of(sent):
        source, sent_number, total = series.latest, series.latest_number, series.total
        if source is None:
            continue
        if add_months(source.effective_date or source.date, 1) <= today:
            # The next installment's bill is due and the bank never listed
            # it: the purchase was cancelled, refunded or paid off early.
            continue
        for number in range(sent_number + 1, total + 1):
            if number in series.numbers:
                continue
            months = number - sent_number
            due = add_months(source.effective_date or source.date, months)
            if due <= today:
                continue
            # The bank dates an installment on its bill's cycle, which can
            # move a few days; the row itself stays after today so it never
            # enters the balance the provider reported.
            on = max(add_months(source.date, months), today + timedelta(days=1))
            external_id = _projection_external_id(account.id, series, number)
            wanted.add(external_id)
            tx = existing.get(external_id)
            if tx is None:
                tx = Transaction(
                    user_id=source.user_id,
                    workspace_id=source.workspace_id,
                    account_id=account.id,
                    external_id=external_id,
                    source="sync",
                    status="pending",
                    type=source.type,
                    is_read=True,
                )
                session.add(tx)
            tx.description = _renumbered(source.description, number, total)
            tx.original_description = (
                _renumbered(source.original_description, number, total)
                if source.original_description is not None
                else None
            )
            tx.payee = source.payee
            tx.payee_id = source.payee_id
            tx.category_id = source.category_id
            tx.amount = source.amount
            tx.currency = source.currency
            tx.amount_primary = source.amount_primary
            tx.amount_account = source.amount_account
            tx.amount_account_source = source.amount_account_source
            tx.date = on
            tx.effective_date = due
            tx.card_masked_number = source.card_masked_number
            tx.source_connection_id = source.source_connection_id
            tx.installment_number = number
            tx.total_installments = total
            tx.installment_purchase_date = source.installment_purchase_date
            tx.installment_total_amount = source.installment_total_amount

    # The real installment arrived, its bill came due, or the purchase is no
    # longer one the bank sends installments of.
    for external_id, tx in existing.items():
        if external_id not in wanted:
            await session.delete(tx)
    await session.flush()
