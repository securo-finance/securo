import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.currency import parse_supported_currency
from app.core.money import MAX_MONEY_AMOUNT
from app.schemas.bank_connection import AccountConnectionLinkRead

LoanKind = Literal["mortgage", "auto", "personal", "student", "other"]
LoanRatePeriod = Literal["monthly", "yearly_effective", "yearly_nominal"]
LoanAmortization = Literal["price", "sac"]


class LoanReadjustment(BaseModel):
    """A correction of an indexed loan contract (see loan_schedule.Readjustment)."""

    date: date
    # A deflation index can correct the contract down, so a negative percent
    # is allowed; -100 would wipe the debt out and is not a correction.
    percent: Decimal = Field(gt=-100, le=100, max_digits=9, decimal_places=6)


class LoanPastPaymentResolution(BaseModel):
    """Per-installment user choice when generating or regenerating past loan payments."""

    number: int = Field(ge=1, le=1200)
    action: Literal["link", "generate", "skip"]
    transaction_id: Optional[uuid.UUID] = None

    @model_validator(mode="after")
    def _validate_target(self) -> "LoanPastPaymentResolution":
        if self.action == "link" and self.transaction_id is None:
            raise ValueError("Linking an installment requires a transaction_id")
        if self.action == "generate" and self.transaction_id is not None:
            raise ValueError("Generating a new payment cannot include a transaction_id")
        return self


def _check_resolutions(
    value: Optional[list[LoanPastPaymentResolution]],
) -> Optional[list[LoanPastPaymentResolution]]:
    if not value:
        return value
    seen_numbers: set[int] = set()
    seen_linked_txs: set[uuid.UUID] = set()
    for row in value:
        if row.number in seen_numbers:
            raise ValueError("Each installment number may appear at most once")
        seen_numbers.add(row.number)
        if row.action == "link" and row.transaction_id is not None:
            if row.transaction_id in seen_linked_txs:
                raise ValueError("A transaction can only be linked to one installment")
            seen_linked_txs.add(row.transaction_id)
    return value


class LoanReadjustmentRead(BaseModel):
    date: date
    percent: float


def _check_readjustments(value: Optional[list[LoanReadjustment]]) -> Optional[list[LoanReadjustment]]:
    if value is None:
        return value
    if len({readjustment.date for readjustment in value}) != len(value):
        raise ValueError("Two readjustments share a date; combine them into one")
    return sorted(value, key=lambda readjustment: readjustment.date)


class AccountBase(BaseModel):
    name: str
    type: str
    balance: Decimal
    currency: str = "USD"
    # Loan accounts only: the property or vehicle the loan is secured against.
    secured_asset_id: Optional[uuid.UUID] = None


class AccountCreate(BaseModel):
    name: str
    type: str
    balance: Decimal = Field(
        default=Decimal("0.00"),
        ge=-MAX_MONEY_AMOUNT,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    balance_date: Optional[date] = None
    # `validate_default` so an instance that does not support USD refuses the
    # omitted field too instead of storing it unvalidated.
    currency: str = Field(default="USD", validate_default=True)
    secured_asset_id: Optional[uuid.UUID] = None
    credit_limit: Optional[Decimal] = Field(
        default=None,
        ge=-MAX_MONEY_AMOUNT,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    statement_close_day: Optional[int] = None
    payment_due_day: Optional[int] = None
    minimum_payment: Optional[Decimal] = Field(
        default=None,
        ge=-MAX_MONEY_AMOUNT,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    card_brand: Optional[str] = None
    card_level: Optional[str] = None
    # Loan accounts only: contract terms, all optional (see loan_schedule.py).
    loan_kind: Optional[LoanKind] = None
    loan_original_amount: Optional[Decimal] = Field(
        default=None,
        gt=0,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    loan_interest_rate: Optional[Decimal] = Field(default=None, ge=0, le=100)
    loan_rate_period: Optional[LoanRatePeriod] = None
    loan_term_months: Optional[int] = Field(default=None, ge=1, le=600)
    loan_first_payment_date: Optional[date] = None
    loan_amortization: Optional[LoanAmortization] = None
    loan_readjustments: Optional[list[LoanReadjustment]] = Field(default=None, max_length=600)
    # Loan accounts only: when True and contract terms + a past balance_date
    # are provided, generate transactions for installments due between
    # balance_date (exclusive) and today (inclusive). When
    # past_payments_account_id is set (or create_past_payments_account is True),
    # full payments are posted as expenses on that account with linked mortgage
    # breakdowns; otherwise principal-only credits are posted directly on the loan.
    generate_past_payments: bool = False
    past_payments_account_id: Optional[uuid.UUID] = None
    create_past_payments_account: bool = False
    past_payments_account_name: Optional[str] = Field(default=None, max_length=255)
    past_payments_category_id: Optional[uuid.UUID] = None
    past_payments_fees: Optional[Decimal] = Field(
        default=None,
        ge=0,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    skip_existing_past_payments: bool = True
    past_payments_resolutions: Optional[list[LoanPastPaymentResolution]] = Field(
        default=None, max_length=1200
    )
    confirm_duplicate_loan: bool = False

    _readjustments = field_validator("loan_readjustments")(_check_readjustments)
    _resolutions = field_validator("past_payments_resolutions")(_check_resolutions)

    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        # The column is varchar(3): " eur " reached the database and failed
        # there with a 500, while "brl" and "XYZ" were stored as typed.
        return parse_supported_currency(value) if isinstance(value, str) else value


class AccountUpdate(BaseModel):
    name: Optional[str] = None
    display_name: Optional[str] = None
    type: Optional[str] = None
    secured_asset_id: Optional[uuid.UUID] = None
    balance: Optional[Decimal] = Field(
        default=None,
        ge=-MAX_MONEY_AMOUNT,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    balance_date: Optional[date] = None
    credit_limit: Optional[Decimal] = Field(
        default=None,
        ge=-MAX_MONEY_AMOUNT,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    statement_close_day: Optional[int] = None
    payment_due_day: Optional[int] = None
    minimum_payment: Optional[Decimal] = Field(
        default=None,
        ge=-MAX_MONEY_AMOUNT,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    card_brand: Optional[str] = None
    card_level: Optional[str] = None
    # Loan accounts only: contract terms, all optional (see loan_schedule.py).
    loan_kind: Optional[LoanKind] = None
    loan_original_amount: Optional[Decimal] = Field(
        default=None,
        gt=0,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    loan_interest_rate: Optional[Decimal] = Field(default=None, ge=0, le=100)
    loan_rate_period: Optional[LoanRatePeriod] = None
    loan_term_months: Optional[int] = Field(default=None, ge=1, le=600)
    loan_first_payment_date: Optional[date] = None
    loan_amortization: Optional[LoanAmortization] = None
    loan_readjustments: Optional[list[LoanReadjustment]] = Field(default=None, max_length=600)
    confirm_duplicate_loan: bool = False
    regenerate_past_payments: bool = False
    past_payments_fees: Optional[Decimal] = Field(
        default=None,
        ge=0,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )
    past_payments_resolutions: Optional[list[LoanPastPaymentResolution]] = Field(
        default=None, max_length=1200
    )

    _readjustments = field_validator("loan_readjustments")(_check_readjustments)
    _resolutions = field_validator("past_payments_resolutions")(_check_resolutions)


class AccountReservedBalanceRead(BaseModel):
    """Provider-held reserved funds inside an account (cofrinhos). Read-only:
    the sync owns these rows, so they are absent from Create/Update."""

    id: uuid.UUID
    external_id: str
    name: Optional[str] = None
    currency: str
    amount: float

    model_config = ConfigDict(from_attributes=True)


class BillSettlementRead(BaseModel):
    """What was paid of a closed credit-card bill (ADR 0085)."""

    due_date: date
    total_amount: float
    currency: str
    status: Literal["open", "partial", "paid"]
    paid_amount: float
    # Payments the bank has not confirmed yet, not part of `paid_amount`.
    pending_amount: float
    remaining_amount: float
    last_payment_date: Optional[date] = None

    model_config = ConfigDict(from_attributes=True)


class AccountRead(AccountBase):
    id: uuid.UUID
    user_id: uuid.UUID
    connection_id: Optional[uuid.UUID] = None
    external_id: Optional[str] = None
    display_name: Optional[str] = None
    # Last 4 chars of the bank's identifier, when the provider exposes one.
    # Read-only: absent from AccountUpdate because sync owns it.
    masked_number: Optional[str] = None
    # The account's own institution (issue #345), falling back to the linked
    # BankConnection's when the provider doesn't distinguish. Null for manual
    # accounts.
    institution_name: Optional[str] = None
    institution_logo_url: Optional[str] = None
    current_balance: float = 0.0
    # Provider-owned reserves are a separate display-only breakdown. Their
    # relationship to the provider's balance is not guaranteed (ADR 0022).
    reserved_balances: list[AccountReservedBalanceRead] = []
    # Sum of the same-currency reservations, in the account's currency.
    reserved_total: float = 0.0
    previous_balance: Optional[float] = None
    # Date of the opening-balance transaction; null when there is none.
    balance_date: Optional[date] = None
    balance_primary: Optional[float] = None
    # True when the account is in a foreign currency and no real FX rate is
    # available, so balance_primary is left unset rather than a 1:1 guess.
    fx_fallback: bool = False
    credit_limit: Optional[float] = None
    available_credit: Optional[float] = None
    statement_close_day: Optional[int] = None
    payment_due_day: Optional[int] = None
    next_close_date: Optional[date] = None
    next_due_date: Optional[date] = None
    # The card's newest closed bill. Null when there is none to speak of; the
    # due dates above then say all that is known.
    current_bill: Optional[BillSettlementRead] = None
    minimum_payment: Optional[float] = None
    card_brand: Optional[str] = None
    card_level: Optional[str] = None
    loan_kind: Optional[str] = None
    loan_original_amount: Optional[float] = None
    loan_interest_rate: Optional[float] = None
    loan_rate_period: Optional[str] = None
    loan_term_months: Optional[int] = None
    loan_first_payment_date: Optional[date] = None
    loan_amortization: Optional[str] = None
    loan_readjustments: Optional[list[LoanReadjustmentRead]] = None
    # Loan accounts only: count of live auto-generated past payment breakdowns on
    # paying accounts, and whether deleting this loan can undo them atomically
    # (True only when generated rows exist and no non-generated breakdown exists).
    generated_past_payments_count: int = 0
    can_undo_generated_past_payments: bool = False
    # Loan accounts only: count of standalone `loan_generated` rows posted
    # directly on the loan (principal-only credits or readjustments), and
    # whether past payments can be regenerated on edit (True when generated
    # payer rows or standalone rows exist and no hand-entered breakdown exists).
    generated_standalone_payments_count: int = 0
    can_regenerate_past_payments: bool = False
    shared_balance_group: Optional[str] = None
    # What a card pays on its next due date, in the account's currency: the
    # newest closed bill while it is still to pay, else the cycle due next
    # (issue #2519). A card on a shared credit line reports its own open bill
    # (earliest due_date on or after today), which the sidebar leads with so
    # every card stops repeating the contract-wide balance (#684). On a line
    # with one card and no upcoming published bill, use the cycle fallback.
    # Null for other accounts and for a card with neither.
    open_bill_total: Optional[float] = None
    # Same bill converted to the user's primary currency. None when the
    # account is already in it or no real FX rate is available.
    open_bill_total_primary: Optional[float] = None
    # On a shared credit line, what the line still owes on its cards' open
    # bills, its payments counted: a line's payment lands on one card, so
    # each card's own bill can't say it was paid. The same on every card of
    # the line; a single-card line can use the computed cycle fallback.
    # Null off a shared line or when the line's bill is unknown.
    line_open_bill_total: Optional[float] = None
    line_open_bill_total_primary: Optional[float] = None
    is_closed: bool = False
    closed_at: Optional[datetime] = None
    connection_links: list[AccountConnectionLinkRead] = []

    model_config = ConfigDict(from_attributes=True)


class AccountCardRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    masked_number: str
    label: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class AccountCardLabelUpdate(BaseModel):
    id: uuid.UUID
    # Required so an item without a label cannot erase one by accident; an
    # explicit empty value clears the alias. The final four is never editable
    # here because it is supplied by the financial institution.
    label: str = Field(max_length=80)

    @field_validator("label")
    @classmethod
    def _reject_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Label cannot contain a NUL character")
        return value


class AccountCardsUpdate(BaseModel):
    cards: list[AccountCardLabelUpdate] = Field(default_factory=list, max_length=100)


class CreditCardBillRead(BaseModel):
    """Provider-agnostic credit-card bill (fatura) — issue #92.

    Provider-specific extras live in `raw_data` on the model but are not
    exposed here so that consumers don't form provider-shaped dependencies.
    """

    id: uuid.UUID
    account_id: uuid.UUID
    external_id: str
    due_date: date
    total_amount: float
    currency: str
    minimum_payment: Optional[float] = None
    # Null while the bill is still open for purchases.
    settlement: Optional[BillSettlementRead] = None

    model_config = ConfigDict(from_attributes=True)


class AccountSummary(BaseModel):
    account_id: uuid.UUID
    current_balance: float
    opening_balance: float
    monthly_income: float
    monthly_expenses: float
    projected_income: float = 0.0
    projected_expenses: float = 0.0
    # Credit card only: the credit earlier cycles left on the card (#2345).
    carried_credit: float = 0.0
    current_balance_primary: Optional[float] = None
    opening_balance_primary: Optional[float] = None
    monthly_income_primary: Optional[float] = None
    monthly_expenses_primary: Optional[float] = None
    projected_income_primary: Optional[float] = None
    projected_expenses_primary: Optional[float] = None
    carried_credit_primary: Optional[float] = None
    # True when no real FX rate is available, so the *_primary fields are
    # left unset rather than a 1:1 guess.
    fx_fallback: bool = False


class AccountRunningBalancePoint(BaseModel):
    """End-of-day balance on the account page's walk (#1202)."""

    date: date
    balance: float
    balance_primary: Optional[float] = None


class LoanInstallmentRead(BaseModel):
    number: int
    due_date: date
    payment: float
    interest: float
    principal: float
    balance: float
    # The combined percent of the readjustments applied from this installment on.
    readjusted_by: Optional[float] = None


class LoanPastPaymentCandidate(BaseModel):
    transaction_id: uuid.UUID
    date: date
    amount: float
    description: str
    can_link: bool
    currently_linked: bool = False


class LoanPastPaymentsMatchedPayment(BaseModel):
    number: int
    due_date: date
    scheduled_amount: float
    fees_amount: float = 0.0
    recommended_action: Literal["link", "skip"] = "link"
    candidates: list[LoanPastPaymentCandidate] = []


class LoanPastPaymentsPreviewRequest(BaseModel):
    account_id: Optional[uuid.UUID] = None
    balance: Decimal = Field(gt=0, le=MAX_MONEY_AMOUNT, allow_inf_nan=False)
    balance_date: date
    currency: Optional[str] = None
    loan_original_amount: Decimal = Field(gt=0, le=MAX_MONEY_AMOUNT, allow_inf_nan=False)
    loan_interest_rate: Decimal = Field(ge=0, le=100)
    loan_rate_period: LoanRatePeriod
    loan_term_months: int = Field(ge=1, le=600)
    loan_first_payment_date: date
    loan_amortization: LoanAmortization
    loan_readjustments: Optional[list[LoanReadjustment]] = Field(default=None, max_length=600)
    past_payments_account_id: Optional[uuid.UUID] = None
    create_past_payments_account: bool = False
    past_payments_fees: Optional[Decimal] = Field(
        default=None,
        ge=0,
        le=MAX_MONEY_AMOUNT,
        allow_inf_nan=False,
    )

    _readjustments = field_validator("loan_readjustments")(_check_readjustments)

    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        return parse_supported_currency(value) if isinstance(value, str) else value


class LoanPastPaymentsPreviewRead(BaseModel):
    total_count: int
    expense_count: int
    expense_total: float
    principal_only_count: int
    principal_only_total: float
    matched_count: int = 0
    matched_total: float = 0.0
    unmatched_expense_total: float = 0.0
    matched_payments: list[LoanPastPaymentsMatchedPayment] = []
    duplicate_loan_detected: bool = False
    duplicate_loan_name: Optional[str] = None
    stop_reason: Optional[Literal["payment_below_interest", "no_due_dates"]] = None


class LoanScheduleRead(BaseModel):
    """A loan's payment schedule, computed from its contract terms on read."""

    account_id: uuid.UUID
    currency: str
    # What the account's own transactions say is still owed (never negative).
    current_debt: float
    # False until every term the schedule needs is set; `missing` lists them.
    configured: bool
    missing: list[str] = []
    monthly_payment: Optional[float] = None
    payments_due: Optional[int] = None
    remaining_payments: Optional[int] = None
    next_payment: Optional[LoanInstallmentRead] = None
    # From the real balance: the next installment's split and the payments left
    # at this pace, which differ from the contract's once the balance does.
    projected_remaining_payments: Optional[int] = None
    projected_next_payment: Optional[LoanInstallmentRead] = None
    projected_remaining_interest: Optional[float] = None
    # Those payments one by one, from the real balance to zero; empty when the
    # payment does not cover the interest or the payoff is out of reach.
    projected_installments: list[LoanInstallmentRead] = []
    scheduled_balance: Optional[float] = None
    # Positive when less is owed than the contract expects by now.
    ahead_by: Optional[float] = None
    total_interest: Optional[float] = None
    total_paid: Optional[float] = None
    payoff_date: Optional[date] = None
    projected_payoff_date: Optional[date] = None
    paid_off: bool = False
    installments: list[LoanInstallmentRead] = []


class LoanBalanceUpdate(BaseModel):
    """What the lender says is owed on a date, to bring the ledger in line."""

    balance: Decimal = Field(ge=0, le=MAX_MONEY_AMOUNT, allow_inf_nan=False)
    date: date
    description: str = Field(min_length=1, max_length=500)
    # Category of the adjustment when the debt grew (interest, indexation).
    category_id: Optional[uuid.UUID] = None


class LoanBalanceAdjustment(BaseModel):
    # Positive when the debt grew, negative when it fell, zero when the
    # ledger already matched and nothing was recorded.
    adjustment: float
    current_debt: float
    transaction_id: Optional[uuid.UUID] = None


class AccountBalanceUpdate(BaseModel):
    """The real balance of a manual account today, to bring the ledger in line."""

    # On a credit card this is what is owed, as a positive amount.
    balance: Decimal = Field(max_digits=15, decimal_places=2)
    description: str = Field(min_length=1, max_length=500)
    exclude_from_pnl: bool = False


class AccountBalanceAdjustment(BaseModel):
    # Signed change of the balance: positive is a credit, zero when the ledger
    # already matched and nothing was recorded.
    adjustment: float
    # As on the account, so a card's debt is negative.
    current_balance: float
    transaction_id: Optional[uuid.UUID] = None
