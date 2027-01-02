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

A row from another member's workspace is counted under the viewer's own
equivalent category, as the transactions list and the reports show it
(#2782). Without an equivalent it keeps its own.
"""

import uuid
from collections import defaultdict
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.currency import normalize_currency_code
from app.models.category import Category
from app.models.group import GroupMember
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.services._query_filters import resolve_viewer_category_map
from app.services.fx_rate_service import DatedRateBook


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

    # One row per transaction: each is converted and rounded on its own, so
    # moving a row to another category can't change the headline.
    rows = (await session.execute(
        select(
            Transaction.date,
            Transaction.currency,
            Transaction.amount,
            Transaction.workspace_id,
            Category.id,
            Category.name,
            Category.color,
        )
        .select_from(Transaction)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.id.in_(_group_transactions(group_id)),
            Transaction.type == "debit",
        )
    )).all()

    category_map = await resolve_viewer_category_map(
        session,
        {row.id for row in rows if row.workspace_id != workspace_id},
        workspace_id,
    )

    # Stored rates only: a page load never fetches from outside (ADR 0016).
    # With no rate the book reads 1:1, like the balances. One book for the
    # request loads each currency's rates once instead of querying per row.
    rates = DatedRateBook(session, allow_fetch=False)
    by_month: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    by_category: dict[Optional[uuid.UUID], dict] = {}
    for on, currency, amount, _row_workspace_id, category_id, name, color in rows:
        mapped = category_map.get(category_id)
        if mapped is not None:
            category_id, name, color = mapped.id, mapped.name, mapped.color
        code = normalize_currency_code(currency) or group_currency
        value, _ = await rates.convert(
            Decimal(str(amount or 0)), code, group_currency, on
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
