from typing import Optional

from pydantic import BaseModel, Field


class DashboardSummary(BaseModel):
    total_balance: dict[str, float]  # currency -> amount
    total_balance_primary: float = 0.0  # consolidated in primary currency
    projected_balance: dict[str, float] = Field(
        default_factory=dict
    )  # current balance plus forecast rows
    projected_balance_primary: float = 0.0  # consolidated projected balance
    balance_date: str  # ISO date string, e.g. "2026-03-02"
    monthly_income: float
    monthly_expenses: float
    monthly_income_primary: float = 0.0
    monthly_expenses_primary: float = 0.0
    projected_income: float = 0.0
    projected_expenses: float = 0.0
    projected_income_primary: float = 0.0
    projected_expenses_primary: float = 0.0
    accounts_count: int
    pending_categorization: int
    pending_categorization_amount: float
    assets_value: dict[str, float] = Field(default_factory=dict)  # currency -> total asset value
    assets_value_primary: float = 0.0
    # Liquid / near-liquid cash (checking + savings + wallet). Not investments.
    cash_balance: dict[str, float] = Field(default_factory=dict)
    cash_balance_primary: float = 0.0
    # Brokerage / investment *accounts* (type=investment). Distinct from assets_value.
    investment_accounts: dict[str, float] = Field(default_factory=dict)
    investment_accounts_primary: float = 0.0
    primary_currency: str = "USD"
    # No real FX rate for at least one currency bucket: the *_primary totals
    # sum that bucket at 1:1, so they are an estimate, not a conversion.
    # Same flag the account list carries (issue #1165).
    fx_fallback: bool = False
    # Net pending balance from group splits (in primary currency).
    # Negative = the user is a net debtor (others paid for them, debt
    # owed). Positive = the user is a net creditor (paid for others,
    # waiting to be paid back). Computed from group balance lines so
    # it already accounts for any partial settlements.
    pending_shares_net: float = 0.0


class SpendingByCategory(BaseModel):
    category_id: Optional[str]
    category_name: str
    category_icon: str
    category_color: str
    # Posted-only, so the breakdown sums to the expenses card.
    total: float
    # Actual plus forecast, mirroring the card's projected sub-line.
    projected_total: float = 0.0
    percentage: float


class MonthlyTrend(BaseModel):
    month: str  # "2026-01"
    income: float
    expenses: float


class DailyBalance(BaseModel):
    day: int
    balance: Optional[float]  # None for future days beyond cutoff


class DailyBaseline(BaseModel):
    day: int
    median: Optional[float] = None  # None when fewer than 2 months contribute
    lower_quartile: Optional[float] = None  # None when fewer than 3 contribute
    upper_quartile: Optional[float] = None  # None when fewer than 3 contribute


class BalanceHistory(BaseModel):
    current: list[DailyBalance]
    # True when the curve counts linked rows for the user's share only
    # (netting); False when it is the real balance, including when netting was
    # asked for but the chart is scoped to some accounts.
    netted: bool = False
    opening_balance: float
    baseline: list[DailyBaseline]  # cumulative change since month opening
    comparison: Optional[list[DailyBalance]] = None
    # The months ("YYYY-MM") the chart was compared to: the ones asked for,
    # or when none were, those with data among the previous 12.
    comparison_months: list[str] = []
    comparison_month: Optional[str] = None
    comparison_opening_balance: Optional[float] = None


class ProjectedCategoryLine(BaseModel):
    """One part of a projected occurrence of a split recurring template."""

    category_id: str
    category_name: Optional[str] = None
    category_icon: Optional[str] = None
    category_color: Optional[str] = None
    amount: float
    treat_as_transfer: bool = False
    pnl_direction: str = "expense"


class ProjectedTransaction(BaseModel):
    recurring_id: str
    account_id: Optional[str] = None
    description: str
    amount: float
    amount_primary: Optional[float] = None
    currency: str
    type: str  # debit, credit
    date: str  # YYYY-MM-DD
    # The date the month list files it under: the card bill's due date in
    # accrual mode, else ``date``.
    reporting_date: Optional[str] = None
    category_id: Optional[str]
    category_name: Optional[str]
    category_icon: Optional[str]
    category_color: Optional[str] = None
    category_treat_as_transfer: bool = False
    # "income" or "expense": the total the occurrence counts in (#1177).
    pnl_direction: str = "expense"
    # Split template: `category_*` are empty and the parts are listed here.
    has_category_lines: bool = False
    category_lines: list[ProjectedCategoryLine] = []


class GettingStartedProgress(BaseModel):
    """Which first steps the workspace has already taken."""

    accounts: bool
    transactions: bool
    bank_connection: bool
    budget: bool
    goal: bool
    shared: bool
