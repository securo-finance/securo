from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.transaction import Transaction
from app.models.category import Category
from app.services import financial_month
from app.services._query_filters import (
    counts_as_spending,
    is_income,
    is_money_back,
    is_not_transfer,
    is_not_ignored,
    reporting_date_col,
    line_category_id,
    line_primary_or_amount,
    with_category_lines,
)
from mcp_server.auth import CallContext
from mcp_server.registry import ToolInputError, tool
from mcp_server.tools._helpers import num, parse_bool, parse_date, parse_uuid_list, resolve_workspace_id


@tool(
    name="aggregate",
    description=(
        "Aggregate transactions without writing custom SQL. Choose a metric "
        "(sum|count|avg) and a group_by (category|month|account|payee|day). "
        "Returns a list of {bucket, value, count} rows. With group_by=month "
        "each bucket is one of the workspace's financial months, which need not "
        "be the calendar month: with a start day of 21, 2026-11 runs from 21 "
        "October to 20 November. Amounts use the "
        "user's primary currency when available, falling back to native. "
        "By default counts only POSTED transactions (status='posted') and "
        "excludes transfers (exclude_transfers=true) — set status='all' or "
        "'pending' to include scheduled/recurring rows, and "
        "exclude_transfers=false to include transfers. "
        "Synthetic opening_balance rows are also excluded by default (matching "
        "list_transactions and P&L reports); to reconcile full table counts "
        "when pending rows or transfers exist, pass "
        "include_opening_balance=true alongside status='all' and "
        "exclude_transfers=false."
    ),
    parameters={
        "type": "object",
        "properties": {
            "metric": {"type": "string", "enum": ["sum", "count", "avg"], "default": "sum"},
            "group_by": {"type": "string", "enum": ["category", "month", "account", "payee", "day"], "default": "category"},
            "accounting_mode": {"type": "string", "enum": ["cash", "accrual"], "description": "Use accrual to group and filter by effective debit/bill date, including manual date overrides. Omitted preserves purchase-date behavior."},
            "exclude_ignored": {"type": "boolean", "default": False, "description": "Exclude transactions and category parts marked ignored."},
            "from_date": {"type": "string", "format": "date"},
            "to_date": {"type": "string", "format": "date"},
            "account_ids": {"type": "array", "items": {"type": "string", "format": "uuid"}},
            "category_ids": {"type": "array", "items": {"type": "string", "format": "uuid"}},
            "payee_id": {"type": "string", "format": "uuid", "description": "Restrict to a single payee — useful for 'how much did I spend at X?'"},
            "currency": {"type": "string", "description": "Restrict to one native currency (BRL, USD, EUR, ...)"},
            "tx_type": {"type": "string", "enum": ["expense", "income"], "description": "Filter to expenses or income only. A credit filed in a category without is_income is money back: it counts with the expenses, as a negative amount, not with income."},
            "description_contains": {"type": "string", "description": "Case-insensitive substring match against the transaction description — use this to scope to a merchant/keyword like 'uber', 'spotify', 'amigos do bem'."},
            "status": {"type": "string", "enum": ["posted", "pending", "all"], "default": "posted", "description": "Default 'posted' = only money that already moved. Use 'pending' for scheduled/recurring not yet settled, or 'all' to include both."},
            "exclude_transfers": {"type": "boolean", "default": True, "description": "Leave out transfers: paired transfer legs and rows in a category flagged treat_as_transfer."},
            "include_opening_balance": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Include synthetic opening_balance rows. False by default "
                    "(matching list_transactions and P&L reports); when "
                    "reconciling full table counts (and pending rows or "
                    "transfers exist), pair include_opening_balance=true with "
                    "status='all' and exclude_transfers=false since aggregate "
                    "defaults to status='posted' and exclude_transfers=true."
                ),
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 25, "description": "Max bucket rows in the result. Capped at 50."},
        },
        "additionalProperties": False,
    },
    tags=["read", "aggregate"],
)
async def aggregate(
    *,
    session: AsyncSession,
    ctx: CallContext,
    metric: str = "sum",
    group_by: str = "category",
    accounting_mode: str | None = None,
    exclude_ignored: bool | None = False,
    from_date: str | None = None,
    to_date: str | None = None,
    account_ids: list[str] | None = None,
    category_ids: list[str] | None = None,
    payee_id: str | None = None,
    currency: str | None = None,
    tx_type: str | None = None,
    description_contains: str | None = None,
    status: str = "posted",
    exclude_transfers: bool = True,
    include_opening_balance: bool | None = False,
    limit: int = 25,
) -> dict[str, Any]:
    # Hard cap regardless of LLM input — keeps payload small enough for
    # token-tight providers.
    limit = max(1, min(int(limit), 50))
    include_opening_balance = parse_bool(
        include_opening_balance, field="include_opening_balance", default=False
    )
    exclude_ignored = parse_bool(exclude_ignored, field="exclude_ignored", default=False)
    if accounting_mode not in (None, "cash", "accrual"):
        raise ToolInputError("accounting_mode must be cash or accrual")
    period_date = reporting_date_col(accounting_mode) if accounting_mode else Transaction.date
    ws_id = await resolve_workspace_id(session, ctx)
    # Read category parts: a transaction split across categories becomes one
    # row per part, so every sum below takes the part's share and every
    # count is distinct per transaction.
    amount_col = line_primary_or_amount()
    category_col = line_category_id()
    tx_count = func.count(func.distinct(Transaction.id))
    if tx_type == "expense":
        # Money back takes off the spending it returns to (ADR 0086).
        amount_col = case((is_money_back(category_col), -func.abs(amount_col)), else_=amount_col)

    fd = parse_date(from_date)
    td = parse_date(to_date)

    def filtered(*columns: Any):
        """The rows the totals cover, selecting `columns`."""
        q = with_category_lines(select(*columns).select_from(Transaction)).where(
            Transaction.workspace_id == ws_id
        )
        if exclude_ignored:
            q = q.where(is_not_ignored(category_col))
        if fd:
            q = q.where(period_date >= fd)
        if td:
            q = q.where(period_date <= td)
        accs = parse_uuid_list(account_ids)
        if accs:
            q = q.where(Transaction.account_id.in_(accs))
        cats = parse_uuid_list(category_ids)
        if cats:
            q = q.where(category_col.in_(cats))
        if payee_id:
            # parse_uuid_list returns a list — single payee_id wrapped works too.
            pids = parse_uuid_list([payee_id])
            if pids:
                q = q.where(Transaction.payee_id == pids[0])
        if currency:
            q = q.where(Transaction.currency == currency.upper())
        if description_contains:
            q = q.where(Transaction.description.ilike(f"%{description_contains}%"))
        # Status: default to "posted" so totals reflect money that actually
        # moved. The model can opt into "pending" or "all" when the user
        # explicitly asks about scheduled/projected amounts.
        if status == "posted":
            q = q.where(Transaction.status == "posted")
        elif status == "pending":
            q = q.where(Transaction.status == "pending")
        # status == "all" → no filter

        # The category decides whether a credit is income or money back on
        # expenses. Amount sign isn't authoritative: some imports normalize it.
        if tx_type == "expense":
            q = q.where(counts_as_spending(category_col))
        elif tx_type == "income":
            q = q.where(is_income(category_col))

        if exclude_transfers:
            # Paired transfers and rows in a `treat_as_transfer` category, the
            # same transfers the reports leave out of income and expenses.
            q = q.where(is_not_transfer(category_col))

        if not include_opening_balance:
            # Synthetic opening-balance rows seed an account's initial balance
            # rather than representing real income/expense, so exclude them by
            # default (matching list_transactions and P&L reports).
            q = q.where(Transaction.source != "opening_balance")

        return q

    # Set when the grouping names only the dates it was built over.
    month_window = None
    # Group expression + label expression.
    if group_by == "category":
        bucket_id = category_col
        label_q = select(Category.id, Category.name).where(Category.workspace_id == ws_id)
    elif group_by == "account":
        bucket_id = Transaction.account_id
        label_q = None
    elif group_by == "payee":
        bucket_id = Transaction.payee_id
        label_q = None
    elif group_by == "month":
        # Financial months, like the reports (ADR 0105).
        rule = await financial_month.load_rule(session, ws_id)
        today = app_today()
        first, last = today, today
        if rule != financial_month.DEFAULT_RULE:
            low, high = (
                await session.execute(filtered(func.min(period_date), func.max(period_date)))
            ).one()
            # With no data there is nothing to name, whatever was asked for.
            if low is not None:
                # A date typed centuries away would ask for months that cannot
                # be named, or thousands of them; it is left out.
                first, last = max(low, date(1900, 1, 1)), min(high, date(2200, 12, 31))
            month_window = (first, last)
        bucket_id = financial_month.key_expression(rule, period_date, first, last)
        label_q = None
    elif group_by == "day":
        bucket_id = func.to_char(period_date, "YYYY-MM-DD")
        label_q = None
    else:
        return {"error": f"unknown group_by: {group_by}"}

    if metric == "sum":
        value_expr = func.sum(amount_col)
    elif metric == "avg":
        # Per transaction, not per part.
        value_expr = func.sum(amount_col) / func.nullif(tx_count, 0)
    else:  # count
        value_expr = tx_count

    q = filtered(bucket_id.label("bucket"), value_expr.label("value"), tx_count.label("count"))
    # A row committed since the bounds were read has no key: leave it out
    # rather than report it under no month.
    if month_window:
        q = q.where(period_date >= month_window[0], period_date <= month_window[1])

    q = q.group_by(bucket_id).order_by(value_expr.desc().nulls_last()).limit(int(limit))

    rows = (await session.execute(q)).mappings().all()
    label_map: dict[Any, str] = {}
    if label_q is not None:
        for cid, cname in (await session.execute(label_q)).all():
            label_map[cid] = cname

    items = [
        {
            "bucket": str(r["bucket"]) if r["bucket"] is not None else None,
            "label": label_map.get(r["bucket"]),
            "value": num(r["value"]),
            "count": int(r.get("count", 0)),
        }
        for r in rows
    ]
    return {
        "accounting_mode": accounting_mode,
        "date_basis": "reporting_date" if accounting_mode else "purchase_date",
        "metric": metric,
        "group_by": group_by,
        "from_date": fd.isoformat() if fd else None,
        "to_date": td.isoformat() if td else None,
        "items": items,
        "total": len(items),
    }
