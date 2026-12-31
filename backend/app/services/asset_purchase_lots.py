"""Purchase lots behind a manual holding's history backfill (#1260).

A lot is ``{ticker, date, amount}``: cash put into one holding on one day.
"""

import string
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset_value import COST_SOURCE, MARKET_HISTORY_SOURCE
from app.models.transaction import Transaction

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class PurchaseLot:
    ticker: str
    date: date
    amount: Decimal
    currency: str | None = None


def ticker_key(value: str) -> str:
    return value.strip().casefold()


async def lots_from_transactions(
    session: AsyncSession, workspace_id: uuid.UUID, description_prefix: str
) -> list[PurchaseLot]:
    """One lot per debit whose description starts with ``description_prefix``
    (case ignored). The ticker is the first word after the prefix. Rows the
    person set aside (``is_ignored``) are left out."""
    escaped = (
        description_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    rows = (
        await session.scalars(
            select(Transaction)
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.type == "debit",
                Transaction.is_ignored.is_(False),
                Transaction.description.ilike(f"{escaped}%", escape="\\"),
            )
            .order_by(Transaction.date, Transaction.id)
        )
    ).all()

    lots: list[PurchaseLot] = []
    for row in rows:
        words = row.description[len(description_prefix) :].split()
        ticker = words[0].strip(string.punctuation) if words else ""
        amount = abs(row.amount)
        if ticker and amount > 0:
            lots.append(PurchaseLot(ticker, row.date, amount, row.currency))
    return lots


def cumulative_by_date(lots: Iterable[tuple[date, Decimal]]) -> list[tuple[date, Decimal]]:
    """``(date, total invested up to and including that date)``, one per day."""
    per_day: dict[date, Decimal] = {}
    for day, amount in lots:
        per_day[day] = per_day.get(day, Decimal("0")) + amount.quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
    total = Decimal("0")
    series: list[tuple[date, Decimal]] = []
    for day in sorted(per_day):
        total += per_day[day]
        series.append((day, total))
    return series


class PurchaseFieldsConflict(ValueError):
    """The holding already says something else about its purchase."""


StoredValue = tuple[date, Decimal, str]  # (date, amount, source)


@dataclass(frozen=True)
class CostPlan:
    purchase_date: date
    purchase_price: Decimal
    #: Cost totals the holding should hold afterwards.
    points: list[tuple[date, Decimal]]
    #: Those not stored yet.
    new_points: list[tuple[date, Decimal]]
    #: Totals left out so an existing valuation keeps standing: (date, total, valuation).
    skipped: list[tuple[date, Decimal, Decimal]]
    #: Stored rows that go away: earlier cost totals, and replaced valuations.
    removed: list[StoredValue]


def plan_cost_history(
    series: Sequence[tuple[date, Decimal]],
    *,
    purchase_date: date | None,
    purchase_price: Decimal | None,
    stored: Sequence[StoredValue],
    overwrite_purchase_fields: bool,
    replace_valuations: bool,
) -> CostPlan:
    """Work out what a lot backfill writes, from what the holding has now.

    The purchase price and the cost totals move together: fields that say
    otherwise are refused rather than kept next to totals that disagree. Cost
    totals are rewritten as a whole. A valuation is what the holding was
    reported worth, so no total is written on or after the first one, unless
    ``replace_valuations``. A provider's own point for a day always stands.
    """
    new_date, new_price = series[0][0], series[-1][1]
    if not overwrite_purchase_fields:
        differs = [
            f"{name} is {current} and the lots give {proposed}"
            for name, current, proposed in (
                ("purchase_date", purchase_date, new_date),
                ("purchase_price", purchase_price, new_price),
            )
            if current is not None and current != proposed
        ]
        if differs:
            raise PurchaseFieldsConflict(
                f"{'; '.join(differs)}. Pass overwrite_purchase_fields=true to replace "
                "them; the lots must then be the holding's whole purchase history"
            )

    valuations = sorted(
        (row for row in stored if row[2] not in (COST_SOURCE, MARKET_HISTORY_SOURCE)),
        key=lambda row: row[0],
    )
    synced_days = {day for day, _, source in valuations if source == "sync"}

    points: list[tuple[date, Decimal]] = []
    skipped: list[tuple[date, Decimal, Decimal]] = []
    for day, total in series:
        standing = [amount for on, amount, _ in valuations if on <= day]
        if standing and (day in synced_days or not replace_valuations):
            skipped.append((day, total, standing[-1]))
        else:
            points.append((day, total))

    wanted = set(points)
    point_days = {day for day, _ in points}
    have = {(day, amount) for day, amount, source in stored if source == COST_SOURCE}
    removed: list[StoredValue] = []
    for day, amount, source in stored:
        stale = source == COST_SOURCE and (day, amount) not in wanted
        replaced = source in ("manual", "rule") and day in point_days
        if stale or replaced:
            removed.append((day, amount, source))
    return CostPlan(
        purchase_date=new_date,
        purchase_price=new_price,
        points=points,
        new_points=[point for point in points if point not in have],
        skipped=skipped,
        removed=sorted(removed),
    )
