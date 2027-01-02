import uuid
from datetime import date as _Date
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from app.core.currency import clean_currency_input
from app.core.money import bounded_money
from app.schemas.transaction_category_line import (
    TransactionCategoryLineRead,
    TransactionCategoryLinesInput,
)

WeekendAdjustment = Literal["none", "previous_friday", "next_monday"]
RecurringFrequency = Literal[
    "weekly", "biweekly", "fourweekly", "monthly", "quarterly", "semiannual",
    "yearly", "biennial", "triennial",
]
DayOfMonth = Annotated[int, Field(ge=1, le=31)]
# Months never have fewer than eighteen business days; 23 is the most any
# month has, so a larger number could only ever mean "the last one".
BusinessDay = Annotated[int, Field(ge=1, le=23)]
GraceDays = Annotated[int, Field(ge=0, le=15)]
AmountTolerance = Annotated[Decimal, Field(ge=0, le=50)]


def _validate_holiday_calendar(value):
    """``BR``, ``br-sp`` and `` BR-SP `` all mean ``BR-SP``; blank means none."""
    if value is None:
        return None
    from app.services.business_days import is_supported_holiday_calendar

    text = str(value).strip()
    if not text:
        return None
    country, _, subdivision = text.partition("-")
    if not country:
        # A subdivision alone names no calendar; taking it for "none" would
        # silently drop the holidays.
        raise ValueError(f"Unsupported holiday calendar: {value}")
    code = country.upper() + (f"-{subdivision}" if subdivision else "")
    if not is_supported_holiday_calendar(code):
        # Subdivision codes are mostly upper case (SP, NY) but not all of
        # them are, so retry upper-cased before refusing.
        upper = code.upper()
        if not is_supported_holiday_calendar(upper):
            raise ValueError(f"Unsupported holiday calendar: {value}")
        code = upper
    return code


HolidayCalendar = Annotated[
    Annotated[str, Field(max_length=32)], AfterValidator(_validate_holiday_calendar)
]

def _normalize_keywords(value):
    """Store keywords as one comma-separated string, blanks dropped."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(part) for part in value]
    else:
        parts = str(value).split(",")
    cleaned = [part.strip() for part in parts if part.strip()]
    return ", ".join(cleaned) or None


MatchKeywords = Annotated[
    Optional[Annotated[str, Field(max_length=500)]], BeforeValidator(_normalize_keywords)
]

# A bill that ends before it starts has no occurrence at all. Ending on the
# start day is one occurrence and is allowed.
END_BEFORE_START = "end_date cannot be before start_date"
# Switching on a bill whose end comes before its next occurrence would leave it
# on with nothing left to generate.
ALREADY_ENDED = "This recurring transaction has already ended. Move its end date to turn it back on."


def ends_before_start(start: Optional[_Date], end: Optional[_Date]) -> bool:
    return start is not None and end is not None and end < start


class RecurringTransactionCreate(BaseModel):
    description: str
    amount: Decimal
    currency: str = "USD"
    type: Literal["debit", "credit"]
    frequency: str  # one of RecurringFrequency
    weekend_adjustment: WeekendAdjustment = "none"
    day_of_month: Optional[DayOfMonth] = None
    business_day: Optional[BusinessDay] = None
    count_saturdays: bool = False
    holiday_calendar: Optional[HolidayCalendar] = None
    grace_days: GraceDays = 0
    payee_id: Optional[uuid.UUID] = None
    follow_last_amount: bool = False
    match_keywords: MatchKeywords = None
    amount_tolerance_percent: AmountTolerance = Decimal("0")
    start_date: _Date
    end_date: Optional[_Date] = None
    account_id: uuid.UUID
    category_id: Optional[uuid.UUID] = None
    skip_first: bool = False  # Set true when first occurrence already created as a transaction
    auto_generate: bool = True  # Materialize occurrences; when false, wait for the real charge
    # A copy of a paused bill starts paused.
    is_active: bool = True
    # The existing transaction this bill is made from. It is linked to the new
    # bill, so it stops offering "make recurring" and counts as the first
    # occurrence the series already has.
    source_transaction_id: Optional[uuid.UUID] = None
    # Split across categories; every occurrence starts with these parts.
    category_lines: Optional[TransactionCategoryLinesInput] = None

    # Trimmed and upper-case, never empty or null. Whether the code is
    # supported is checked against the account in the service, as for a
    # transaction (#497).
    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        return clean_currency_input(value, allow_null=False)

    @field_validator("amount")
    @classmethod
    def check_amount_bounds(cls, value: Decimal) -> Decimal:
        return bounded_money(value)

    @model_validator(mode="after")
    def check_date_range(self) -> "RecurringTransactionCreate":
        if ends_before_start(self.start_date, self.end_date):
            raise ValueError(END_BEFORE_START)
        return self


class RecurringTransactionUpdate(BaseModel):
    description: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    type: Optional[Literal["debit", "credit"]] = None
    frequency: Optional[RecurringFrequency] = None
    weekend_adjustment: Optional[WeekendAdjustment] = None
    day_of_month: Optional[DayOfMonth] = None
    business_day: Optional[BusinessDay] = None
    count_saturdays: Optional[bool] = None
    holiday_calendar: Optional[HolidayCalendar] = None
    grace_days: Optional[GraceDays] = None
    payee_id: Optional[uuid.UUID] = None
    follow_last_amount: Optional[bool] = None
    match_keywords: MatchKeywords = None
    amount_tolerance_percent: Optional[AmountTolerance] = None
    start_date: Optional[_Date] = None
    end_date: Optional[_Date] = None
    account_id: Optional[uuid.UUID] = None
    category_id: Optional[uuid.UUID] = None
    is_active: Optional[bool] = None
    auto_generate: Optional[bool] = None
    category_lines: Optional[TransactionCategoryLinesInput] = None

    # The column is NOT NULL: an explicit null or an empty code is a 422, not
    # a 500 at commit. Leaving it out changes nothing.
    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        return clean_currency_input(value, allow_null=False)

    @field_validator("amount")
    @classmethod
    def check_amount_bounds(cls, value: Optional[Decimal]) -> Decimal:
        # The column is NOT NULL; left out, the amount is not changed.
        if value is None:
            raise ValueError("amount cannot be null")
        return bounded_money(value)


class HolidaySubdivision(BaseModel):
    code: str
    name: str


class HolidayCalendarCountry(BaseModel):
    country: str
    subdivisions: list[HolidaySubdivision]


def holiday_calendar_countries() -> list[HolidayCalendarCountry]:
    """Every holiday calendar a rule can avoid, by country."""
    from app.services.business_days import supported_holiday_calendars

    return [
        HolidayCalendarCountry(
            country=country,
            subdivisions=[{"code": code, "name": name} for code, name in subdivisions.items()],
        )
        for country, subdivisions in supported_holiday_calendars().items()
    ]


class RecurringTransactionRead(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    account_id: Optional[uuid.UUID] = None
    category_id: Optional[uuid.UUID] = None
    description: str
    amount: Decimal
    currency: str
    type: str
    frequency: str
    weekend_adjustment: WeekendAdjustment = "none"
    day_of_month: Optional[int] = None
    business_day: Optional[int] = None
    count_saturdays: bool = False
    holiday_calendar: Optional[str] = None
    grace_days: int = 0
    payee_id: Optional[uuid.UUID] = None
    follow_last_amount: bool = False
    match_keywords: Optional[str] = None
    amount_tolerance_percent: float = 0
    start_date: _Date
    end_date: Optional[_Date] = None
    is_active: bool
    auto_generate: bool = True
    next_occurrence: _Date
    amount_primary: Optional[float] = None
    fx_rate_used: Optional[float] = None
    has_category_lines: bool = False
    category_lines: list[TransactionCategoryLineRead] = []
    # "detected" when Securo created it from a pattern in the transactions
    # (ADR 0077); null when a person made it.
    source: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

    @computed_field
    @property
    def next_due_date(self) -> _Date:
        """The day the next occurrence is actually due.

        ``next_occurrence`` is the nominal pointer the schedule advances by;
        a weekend adjustment or a business-day rule moves the real day.
        """
        from app.services.recurring_transaction_service import adjust_weekend_date

        return adjust_weekend_date(
            self.next_occurrence,
            self.weekend_adjustment,
            business_day=self.business_day,
            count_saturdays=self.count_saturdays,
            holiday_calendar=self.holiday_calendar,
        )


class RecurringGenerateNow(BaseModel):
    """Which occurrence the caller is asking for: the bill's ``next_occurrence``
    as it was shown. The request is refused when the bill has moved on."""

    next_occurrence: _Date


class RecurringGenerateNowRead(BaseModel):
    """One bill's next occurrence, generated on request.

    Exactly one of the two counts is 1: a row was written, or a real charge
    that already paid the occurrence is linked to the bill instead, by this
    request or since before it. ``due_date`` is the day that occurrence was
    due: the request names the nominal date, and the bill's weekend or
    business-day rule may have changed since the caller read it.
    """

    generated: int
    linked: int
    due_date: _Date
    recurring: RecurringTransactionRead


class RecurringMonthSummary(BaseModel):
    """What the active recurring definitions add up to in one month, in the
    primary currency, counting each occurrence that falls in it."""

    month: _Date
    currency: str
    income: Decimal
    expenses: Decimal
    net: Decimal
    # Occurrences of transfer-like categories, kept out of the totals.
    transfer_count: int
    # Occurrences left out because no exchange rate could be found.
    unconverted_count: int
