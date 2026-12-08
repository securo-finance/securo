import uuid
from datetime import date as _Date
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.currency import clean_currency_input
from app.core.money import bounded_money
from app.schemas.transaction_category_line import (
    TransactionCategoryLineRead,
    TransactionCategoryLinesInput,
)

WeekendAdjustment = Literal["none", "previous_friday", "next_monday"]
RecurringFrequency = Literal["weekly", "biweekly", "monthly", "quarterly", "semiannual", "yearly"]
DayOfMonth = Annotated[int, Field(ge=1, le=31)]


class RecurringTransactionCreate(BaseModel):
    description: str
    amount: Decimal
    currency: str = "USD"
    type: Literal["debit", "credit"]
    frequency: str  # weekly, biweekly, monthly, quarterly, semiannual, yearly
    weekend_adjustment: WeekendAdjustment = "none"
    day_of_month: Optional[DayOfMonth] = None
    start_date: _Date
    end_date: Optional[_Date] = None
    account_id: uuid.UUID
    category_id: Optional[uuid.UUID] = None
    skip_first: bool = False  # Set true when first occurrence already created as a transaction
    auto_generate: bool = True  # Materialize occurrences; when false, wait for the real charge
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


class RecurringTransactionUpdate(BaseModel):
    description: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    type: Optional[Literal["debit", "credit"]] = None
    frequency: Optional[RecurringFrequency] = None
    weekend_adjustment: Optional[WeekendAdjustment] = None
    day_of_month: Optional[DayOfMonth] = None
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
