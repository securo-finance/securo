"""Purchase lots behind a manual holding's history backfill (#1260).

A lot is ``{ticker, date, amount}``: cash put into one holding on one day.
"""

import string
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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


def cumulative_by_date(lots: list[PurchaseLot]) -> list[tuple[date, Decimal]]:
    """``(date, total invested up to and including that date)``, one per day."""
    per_day: dict[date, Decimal] = {}
    for lot in lots:
        per_day[lot.date] = per_day.get(lot.date, Decimal("0")) + lot.amount.quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
    total = Decimal("0")
    series: list[tuple[date, Decimal]] = []
    for day in sorted(per_day):
        total += per_day[day]
        series.append((day, total))
    return series
