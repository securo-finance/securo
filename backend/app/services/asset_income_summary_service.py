"""Income the holdings paid, for the Income tab of the Assets page (#2457).

Reads payouts through the rules of `asset_income_service`: what counts as
received (`received_by`, a return of capital left out) and the payment date
(`paid_on`, the credit's for a linked payout). The ex-date places nothing
here: a payout is income on the day it is paid.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.user import User
from app.schemas.asset_income import (
    AssetIncomeByHolding,
    AssetIncomeByType,
    AssetIncomeMonth,
    AssetIncomeRecorded,
    AssetIncomeSummary,
    IncomeType,
)
from app.services import asset_service
from app.services.asset_income_service import NOT_INCOME_TYPES, paid_on, received_by, with_credit
from app.services.fx_rate_service import DatedRateBook

_ZERO = Decimal("0")

# 50 years. A longer list leaves out the months with no income: a mistyped
# year would add thousands of them, and the chart would take seconds to draw.
_MAX_MONTHS_WITH_GAPS = 600


@dataclass
class _Sum:
    gross: Decimal = _ZERO
    net: Decimal = _ZERO

    def add(self, gross: Decimal, net: Decimal) -> None:
        self.gross += gross
        self.net += net

    def figures(self) -> dict[str, Decimal]:
        return {"gross": self.gross, "tax_withheld": self.gross - self.net, "net": self.net}


@dataclass
class _Month:
    total: _Sum = field(default_factory=_Sum)
    by_type: dict[IncomeType, Decimal] = field(default_factory=dict)
    by_holding: dict[uuid.UUID, Decimal] = field(default_factory=dict)


@dataclass
class _Holding:
    asset: Asset
    total: _Sum = field(default_factory=_Sum)
    recorded: dict[str, _Sum] = field(default_factory=dict)


def _months_through(first: date, last: date) -> list[date]:
    """Every month from `first`'s to `last`'s, as its first day."""
    start = first.year * 12 + first.month - 1
    end = last.year * 12 + last.month - 1
    return [date(index // 12, index % 12 + 1, 1) for index in range(start, end + 1)]


async def get_summary(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    start_date: Optional[date] = None,
    asset_group_ids: Optional[list[uuid.UUID]] = None,
) -> AssetIncomeSummary:
    """Income received since `start_date` (always, when left out), by month,
    by type and by holding, in the user's currency.

    Each payout converts at the stored rate of its payment date, to the cent,
    so the three breakdowns add up to the same total. One in a currency with
    no rate is left out and its currency named, never added 1:1 (#574).
    Holdings count as they do in the portfolio's history: sold ones do,
    archived ones only when sold.
    """
    user = await session.get(User, user_id)
    primary = user.primary_currency if user else get_settings().default_currency
    today = app_today()

    stmt = (
        with_credit(
            select(AssetIncome, Asset, paid_on()).join(Asset, Asset.id == AssetIncome.asset_id)
        )
        .where(
            AssetIncome.workspace_id == workspace_id,
            AssetIncome.income_type.not_in(NOT_INCOME_TYPES),
            received_by(today),
            asset_service.counts_in_history(),
        )
        .order_by(paid_on(), AssetIncome.id)
    )
    if start_date is not None:
        stmt = stmt.where(paid_on() >= start_date)
    if asset_group_ids:
        stmt = stmt.where(Asset.group_id.in_(asset_group_ids))
    rows = (await session.execute(stmt)).all()

    # Stored rates only: opening the tab never calls the rate provider.
    book = DatedRateBook(session, allow_fetch=False)
    total = _Sum()
    months: dict[date, _Month] = {}
    types: dict[IncomeType, _Sum] = {}
    holdings: dict[uuid.UUID, _Holding] = {}
    unconverted: set[str] = set()
    for income, asset, paid in rows:
        recorded_gross = income.amount
        recorded_net = income.amount - income.tax_withheld
        gross = await book.convert_or_none(recorded_gross, income.currency, primary, paid)
        net = await book.convert_or_none(recorded_net, income.currency, primary, paid)
        if gross is None or net is None:
            unconverted.add(income.currency)
            continue

        income_type = cast(IncomeType, income.income_type)
        month = months.setdefault(paid.replace(day=1), _Month())
        month.by_type[income_type] = month.by_type.get(income_type, _ZERO) + net
        month.by_holding[asset.id] = month.by_holding.get(asset.id, _ZERO) + net
        holding = holdings.setdefault(asset.id, _Holding(asset))
        holding.recorded.setdefault(income.currency, _Sum()).add(recorded_gross, recorded_net)
        for running in (total, month.total, types.setdefault(income_type, _Sum()), holding.total):
            running.add(gross, net)

    # Months with no income are listed too, so the chart keeps its scale.
    listed = (
        [(day, months.get(day, _Month())) for day in _months_through(start_date or min(months), today)]
        if months
        else []
    )
    if len(listed) > _MAX_MONTHS_WITH_GAPS:
        listed = sorted(months.items())
    return AssetIncomeSummary(
        currency=primary,
        **total.figures(),
        months=[
            AssetIncomeMonth(
                month=day,
                **entry.total.figures(),
                by_type=entry.by_type,
                by_holding=entry.by_holding,
            )
            for day, entry in listed
        ],
        by_type=[
            AssetIncomeByType(income_type=income_type, **running.figures())
            for income_type, running in sorted(types.items(), key=lambda item: (-item[1].net, item[0]))
        ],
        by_holding=[
            AssetIncomeByHolding(
                asset_id=asset_id,
                asset_name=holding.asset.display_label,
                ticker=holding.asset.ticker,
                asset_type=holding.asset.type,
                isin=holding.asset.isin,
                is_sold=asset_service.is_sold(holding.asset, today),
                **holding.total.figures(),
                recorded=[
                    AssetIncomeRecorded(currency=currency, gross=part.gross, net=part.net)
                    for currency, part in sorted(holding.recorded.items())
                ],
            )
            for asset_id, holding in sorted(
                holdings.items(), key=lambda item: (-item[1].total.net, item[1].asset.display_label)
            )
        ],
        unconverted_currencies=sorted(unconverted),
    )
