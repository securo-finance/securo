"""Group spending aggregates.

The group page shows three figures that describe the group as a whole:
how much has moved through it, how that splits by month, and how it
splits by category. They are computed here, in SQL, for the same reason
balances are: the recent-transactions list is capped at 20 rows, so
deriving totals from it describes the last few weeks while claiming to
describe the group.

Amounts are in the group's currency, the one the page labels them with
and the one its balances already convert to: a row in that currency reads
as its own ``amount``, any other row is converted at its date with the
stored rates. ``amount_primary`` is in a member's display currency, so a
NOK workspace read a BRL group's spending in kroner under a BRL label
(#2192).

All three figures count debits only: money coming back into the group
(rent received, a refund) isn't spending, and the headline has to match
the category bar it sits above.
"""

import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.currency import normalize_currency_code
from app.models.category import Category
from app.models.group import GroupMember
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.services.fx_rate_service import convert


def _group_transactions(group_id: uuid.UUID):
    """Transactions carrying a split for any member of this group."""
    member_ids = select(GroupMember.id).where(GroupMember.group_id == group_id)
    return (
        select(TransactionSplit.transaction_id)
        .where(TransactionSplit.group_member_id.in_(member_ids))
        .distinct()
    )


async def compute_summary(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[dict]:
    # Same visibility rule as balances: workspace members plus
    # cross-workspace linked members all see the same totals.
    from app.services.group_service import get_group_visible

    group = await get_group_visible(session, group_id, workspace_id, user_id)
    if not group:
        return None

    group_currency = normalize_currency_code(group.default_currency) or group.default_currency

    # One row per day, currency and category: the conversion needs the date
    # and the currency, the two breakdowns need the month and the category.
    rows = await session.execute(
        select(
            Transaction.date,
            Transaction.currency,
            Category.id,
            Category.name,
            Category.color,
            func.sum(Transaction.amount),
        )
        .select_from(Transaction)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.id.in_(_group_transactions(group_id)),
            Transaction.type == "debit",
        )
        .group_by(
            Transaction.date,
            Transaction.currency,
            Category.id,
            Category.name,
            Category.color,
        )
    )

    by_month: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    by_category: dict[Optional[uuid.UUID], dict] = {}
    for on, currency, category_id, name, color, amount in rows.all():
        value = await _in_group_currency(
            session, Decimal(str(amount or 0)), currency, group_currency, on
        )
        by_month[on.strftime("%Y-%m")] += value
        entry = by_category.setdefault(
            category_id,
            {
                "category_id": category_id,
                "name": name,
                "color": color,
                "total": Decimal("0"),
            },
        )
        entry["total"] += value

    months = [{"month": m, "total": by_month[m]} for m in sorted(by_month)]
    categories = sorted(by_category.values(), key=lambda c: c["total"], reverse=True)
    # The headline is the same rows bucketed differently: summing the
    # buckets keeps it equal to the trend and to the category bar.
    total = sum((m["total"] for m in months), Decimal("0"))

    return {
        "group_id": group_id,
        "default_currency": group.default_currency,
        "total_moved": total,
        "months": months,
        "categories": categories,
    }


async def _in_group_currency(
    session: AsyncSession,
    amount: Decimal,
    currency: Optional[str],
    group_currency: str,
    on: date,
) -> Decimal:
    """A row's amount in the group's currency, at the row's date.

    Reads stored rates only: a page load never fetches from outside
    (ADR 0016). With no rate, ``convert`` reads 1:1, like the balances."""
    code = normalize_currency_code(currency) or group_currency
    if code == group_currency:
        return amount
    converted, _ = await convert(
        session, amount, code, group_currency, on, allow_fetch=False
    )
    return converted
