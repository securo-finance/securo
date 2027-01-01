import uuid
from datetime import date as _date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel


class MonthSheetRow(BaseModel):
    kind: Literal["income", "fixed", "card", "variable"]
    #: Set when the row is in the ledger; a planned one is not there yet.
    transaction_id: Optional[uuid.UUID] = None
    recurring_id: Optional[uuid.UUID] = None
    account_id: Optional[uuid.UUID] = None
    description: str
    #: The transaction's own description, when the row is in the ledger.
    detail: Optional[str] = None
    date: _date
    amount: Decimal
    settled_amount: Decimal = Decimal("0")
    #: The part of a card bill's `settled_amount` that did not leave the chosen
    #: accounts in this month: paid in an earlier one, or with no payment of
    #: theirs to show for it. It stays out of `result`.
    paid_outside_month: Decimal = Decimal("0")
    #: What the account balance does not hold yet, whatever was marked by hand, at
    #: the rate the balance is read with.
    remaining: Decimal = Decimal("0")
    #: `planned` is a recurring transaction still to happen, `open` a card bill
    #: still taking purchases.
    status: Literal["settled", "partial", "waiting", "planned", "open"]
    #: Whether the person can mark it as paid by hand.
    can_settle: bool = False
    #: The currency the amounts are in when no rate brings them to the sheet's.
    #: The row then stays out of every total.
    unconverted_currency: Optional[str] = None


class MonthSheetSection(BaseModel):
    rows: list[MonthSheetRow]
    #: What the rows take from or bring to the chosen accounts in this month: the
    #: part of a card bill in `paid_outside_month` is not in it.
    total: Decimal


class MonthSheetOutside(BaseModel):
    """A movement that is neither income nor spending. The last one can come
    without a name or a date: what is left of `outside` unexplained."""

    name: Optional[str] = None
    category: Optional[str] = None
    date: Optional[_date] = None
    amount: Decimal


class MonthSheetDay(BaseModel):
    date: _date
    #: What the cash accounts held at the end of the day.
    balance: Decimal


class MonthSheet(BaseModel):
    """A month of the accounts: see `month_sheet_service`."""

    #: The key date of the month, the first of a calendar month.
    month: _date
    #: The first and last day the month covers, by the workspace's financial
    #: month (ADR 0105).
    start: _date
    end: _date
    #: The workspace's day, which can differ from the reader's.
    today: _date
    currency: str
    income: MonthSheetSection
    fixed: MonthSheetSection
    cards: MonthSheetSection
    variable: MonthSheetSection
    #: What the cash accounts held when the month began. For a month ahead it is
    #: an expectation, and None when the month is too far to tell.
    opening_balance: Optional[Decimal] = None
    #: What the sheet's rows moved so far (all they will move, for a month ahead).
    result: Decimal = Decimal("0")
    #: What moved the balance without counting on the sheet's rows: transfers,
    #: loans, investments, card payments for another month's bill and ignored rows.
    outside: Decimal = Decimal("0")
    outside_items: list[MonthSheetOutside] = []
    #: The movements of that kind still to happen: a loan payment, an investment.
    outside_ahead: list[MonthSheetOutside] = []
    #: Each day so far on which the balance moved.
    days: list[MonthSheetDay] = []
    #: The real balance, now or at the end of a past month.
    balance: Optional[Decimal] = None
    #: The balance at month end once everything waiting is settled.
    expected_balance: Optional[Decimal] = None
