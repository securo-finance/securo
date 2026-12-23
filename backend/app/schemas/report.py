import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field


class ReportBreakdown(BaseModel):
    key: str
    label: str
    value: float
    color: str


class ReportDataRange(BaseModel):
    """Oldest and newest transaction dates the workspace has (issue #765)."""

    min_date: str | None = None
    max_date: str | None = None


class ReportSummary(BaseModel):
    primary_value: float
    change_amount: float
    change_percent: float | None
    breakdowns: list[ReportBreakdown]
    # True when some amount had no exchange rate to the primary currency and
    # was counted 1:1, so the totals are an estimate (net worth only).
    fx_fallback: bool = False


class ReportCompositionItem(BaseModel):
    key: str
    label: str
    value: float
    color: str
    group: str


class ReportDataPoint(BaseModel):
    date: str
    value: float
    breakdowns: dict[str, float]
    change: float | None = None
    composition: list[ReportCompositionItem] = []


class CashFlowTimingChange(BaseModel):
    from_date: date
    to_date: date
    amount: Decimal = Field(max_digits=15, decimal_places=2)


class CashFlowScenarioRequest(CashFlowTimingChange):
    """The cash flow report's settings plus the payment to move."""
    months: int = Field(6, ge=1, le=12)
    interval: Literal["daily", "weekly", "monthly"] = "daily"
    baseline: bool = False
    account_ids: list[uuid.UUID] | None = None

    def timing_change(self) -> CashFlowTimingChange:
        return CashFlowTimingChange(
            from_date=self.from_date, to_date=self.to_date, amount=self.amount,
        )


class CashFlowScenarioResult(BaseModel):
    runway_date: date | None
    lowest_balance: Decimal
    lowest_balance_date: date


class ReportMeta(BaseModel):
    type: str
    series_keys: list[str]
    currency: str
    interval: str
    forecast_start_date: str | None = None
    baseline_active: bool = False
    baseline_lookback_days: int | None = None
    # Cash flow only. ``runway_date`` is the first day (YYYY-MM-DD) the
    # projected balance goes below zero, or None when it stays at or above
    # zero through the horizon. ``lowest_balance`` is the minimum projected
    # balance from today to the end of the horizon, on ``lowest_balance_date``.
    runway_date: str | None = None
    lowest_balance: float | None = None
    lowest_balance_date: str | None = None
    scenario: CashFlowScenarioResult | None = None
    # Cash flow only: the card installments still to be billed that the
    # starting balance leaves out, as a positive amount owed. Each one leaves
    # on its own date in the projection instead.
    held_installments: float | None = None


class CategoryTrendItem(BaseModel):
    key: str
    label: str
    color: str
    total: float
    group: str
    series: list[ReportDataPoint]


class ReportResponse(BaseModel):
    summary: ReportSummary
    trend: list[ReportDataPoint]
    meta: ReportMeta
    composition: list[ReportCompositionItem] = []
    category_trend: list[CategoryTrendItem] = []


class CategoryStatementRow(BaseModel):
    """One line of the income & expense statement.

    ``values`` are signed net amounts in the primary currency (credits
    positive, debits negative), aligned with ``CategoryStatementResponse.months``.
    """

    key: str
    kind: str  # "group" | "category" | "uncategorized"
    label: str | None
    icon: str | None = None
    color: str | None = None
    category_ids: list[str] = []
    # Set on the uncategorized rows only: they are split by transaction type,
    # so a drill-down has to filter by it to match the row.
    txn_type: str | None = None
    values: list[float]
    children: list["CategoryStatementRow"] = []


class CategoryStatementSection(BaseModel):
    totals: list[float]
    rows: list[CategoryStatementRow]


class CategoryStatementResponse(BaseModel):
    currency: str
    # "YYYY-MM", newest first: the selected month, then the ones before it.
    months: list[str]
    income: CategoryStatementSection
    expenses: CategoryStatementSection


class PluginReportRow(BaseModel):
    """One group of a plugin's report: a category, a payee, a month..."""

    key: str
    #: Null for rows the frontend names itself: `none` (no category or payee) and `other`.
    label: str | None
    value: float
    color: str | None = None


class PluginReportResponse(BaseModel):
    """A plugin's report for the period asked (ADR 0028).

    A query report comes back as `rows` Securo added up; a code report as the
    `view` the plugin computed, already checked.
    """

    key: str
    code: bool = False
    measure: str | None = None
    group_by: str | None = None
    chart: str | None = None
    currency: str
    rows: list[PluginReportRow] = []
    total: float = 0
    view: dict[str, Any] | None = None
