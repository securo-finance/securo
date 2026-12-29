"""Lifecycle entities — recurring transactions, assets, goals, budgets.

These come up in 'do I have any subscriptions?' / 'how are my goals
going?' / 'list my investments' type questions. Surfacing them as
first-class tools keeps the agent from falling back to text search.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.asset_group import AssetGroup
from app.models.user import User
from app.models.workspace import Workspace
from app.services import (
    asset_service,
    asset_transaction_service,
    budget_service,
    goal_service,
    portfolio_performance_service,
    recurring_transaction_service,
)
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import (
    num,
    parse_bool,
    parse_date,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)


# Mirrors asset_transaction_service._VALID_KINDS, which is private.
_LEDGER_KINDS = frozenset({"buy", "sell", "split"})


async def _group_names(session: AsyncSession, workspace_id) -> dict[str, str]:
    """id -> name for the workspace's asset groups ("wallets").

    A plain two-column select, not asset_group_service.get_groups: that one
    rolls up values and resolves institutions per group, which is wasted
    work when all we need is a label.
    """
    result = await session.execute(
        select(AssetGroup.id, AssetGroup.name).where(AssetGroup.workspace_id == workspace_id)
    )
    return {str(gid): name for gid, name in result.all()}


@tool(
    name="list_recurring_transactions",
    description=(
        "List the user's recurring transactions / subscriptions. Each row "
        "has frequency (weekly/monthly/...), next_occurrence, amount, "
        "category, and account. Use this — not list_transactions search — "
        "to answer 'what subscriptions do I have?' or 'show my recurring "
        "expenses'."
    ),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
    tags=["read", "recurring"],
)
async def list_recurring_transactions(
    *, session: AsyncSession, ctx: CallContext
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await recurring_transaction_service.get_recurring_transactions(session, ws_id)
    items = [
        {
            "id": str(r.id),
            "description": r.description,
            "amount": num(r.amount),
            "currency": r.currency,
            "type": r.type,
            "frequency": r.frequency,
            "weekend_adjustment": r.weekend_adjustment,
            "interval": getattr(r, "interval", None),
            "next_occurrence": r.next_occurrence.isoformat() if getattr(r, "next_occurrence", None) else None,
            "start_date": r.start_date.isoformat() if getattr(r, "start_date", None) else None,
            "end_date": r.end_date.isoformat() if r.end_date else None,
            "is_active": bool(getattr(r, "is_active", True)),
            "category_id": str(r.category_id) if getattr(r, "category_id", None) else None,
            # Split template: category_id is null on purpose and every
            # occurrence starts with these parts.
            "category_lines": (
                [
                    {
                        "category_id": str(line.category_id),
                        "category_name": line.category.name if line.category else None,
                        "amount": num(line.amount),
                        "share_pct": num(line.share_pct),
                    }
                    for line in r.category_lines
                ]
                if r.has_category_lines
                else None
            ),
            "account_id": str(r.account_id) if getattr(r, "account_id", None) else None,
        }
        for r in rows
    ]
    return {"items": items, "total": len(items)}


@tool(
    name="list_assets",
    description=(
        "List the user's investments / assets (stocks, crypto, CDBs, real "
        "estate, etc.) with current value and grouping. Use for 'what "
        "investments do I have?' or 'show my portfolio'. Ledger-backed "
        "holdings also carry cost basis: `average_price` (weighted-average "
        "cost per unit), `total_invested` (cost basis of the units still "
        "held), `gain_loss` (unrealized), `realized_gain` (from past sells) "
        "and `transaction_count`. Answer 'how much did I pay for X?' from "
        "these fields, and use list_asset_transactions for the individual "
        "buys and sells. A `transaction_count` of 0 means the holding has no "
        "ledger: `average_price` and `total_invested` are null, but "
        "`gain_loss` can still come from a purchase price entered on the "
        "holding itself, and `realized_gain` reads 0 once a ledger has been "
        "emptied. `gain_loss` and `realized_gain` are price only: add "
        "`payout_total` (dividends, interest and other payouts, before tax; "
        "null with none) for the total return. `yield_on_cost` is the income "
        "of the last twelve months as a percentage of cost, null when units "
        "were sold in that time. "
        "`current_value`, the cost fields, `gain_loss`, `realized_gain` and "
        "`payout_total` are in the holding's own `currency`: never add "
        "`payout_total` to a `_primary` figure. "
        "For totals across holdings use `current_value_primary` and "
        "`gain_loss_primary`, already converted to the user's "
        "`primary_currency` (returned alongside the items). They are null "
        "when no exchange rate is available: report those holdings "
        "separately in their own currency, never add their native amounts "
        "to a primary-currency total."
    ),
    parameters={
        "type": "object",
        "properties": {
            "include_archived": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    },
    tags=["read", "assets"],
)
async def list_assets(
    *, session: AsyncSession, ctx: CallContext, include_archived: bool = False
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await asset_service.get_assets(session, ws_id, include_archived=include_archived)
    group_names = await _group_names(session, ws_id)
    user = await session.get(User, ctx.user_id)
    primary_currency = user.primary_currency if user else None
    items: list[dict[str, Any]] = []
    rates: dict = {}
    for r in rows:
        # Unlike the REST list, holdings already in the primary currency get
        # their native amounts copied across: an agent summing
        # current_value_primary should only meet null where a conversion is
        # genuinely missing, not wherever no conversion was needed.
        if primary_currency:
            await asset_service.stamp_primary_values(
                session, r, primary_currency, rates
            )
        d = r.model_dump(mode="json") if hasattr(r, "model_dump") else dict(r.__dict__)
        group_id = str(d.get("group_id")) if d.get("group_id") else None
        items.append({
            "id": str(d.get("id")) if d.get("id") else None,
            "name": d.get("name"),
            "display_name": d.get("display_name"),
            "type": d.get("type"),
            "currency": d.get("currency"),
            "current_value": num(d.get("current_value")),
            "current_value_primary": num(d.get("current_value_primary")),
            "ticker": d.get("ticker"),
            "units": num(d.get("units")),
            "group_id": group_id,
            "group_name": group_names.get(group_id) if group_id else None,
            "average_price": num(d.get("average_price")),
            "total_invested": num(d.get("total_invested")),
            "gain_loss": num(d.get("gain_loss")),
            "gain_loss_primary": num(d.get("gain_loss_primary")),
            "realized_gain": num(d.get("realized_gain")),
            "payout_total": num(d.get("payout_total")),
            "yield_on_cost": num(d.get("yield_on_cost")),
            "transaction_count": int(d.get("transaction_count") or 0),
            "is_archived": bool(d.get("is_archived", False)),
        })
    return {"items": items, "total": len(items), "primary_currency": primary_currency}


@tool(
    name="get_portfolio_performance",
    description=(
        "Calculate the portfolio's cash-flow-adjusted return, optional market "
        "benchmark comparison and risk metrics with the same engine as the "
        "Assets > Performance screen. Use for 'how did my portfolio do?', "
        "'compare my investments with the S&P 500' or 'show my Sharpe ratio'. "
        "Returns cover the requested period, count the payouts recorded on the "
        "holdings (dividends, interest) before tax, and use the workspace's "
        "currency. Payouts in `unconverted_payout_currencies` are left out for "
        "lack of an exchange rate. "
        "The summary omits the chart series by default; set include_series true "
        "only when the individual portfolio and benchmark points are needed. "
        "Use list_assets for current holdings and cost basis, not this tool."
    ),
    parameters={
        "type": "object",
        "properties": {
            "period": {
                "type": "string",
                "enum": ["3m", "6m", "ytd", "1y", "3y", "5y", "max"],
                "default": "1y",
            },
            "method": {
                "type": "string",
                "enum": ["twr", "mwr"],
                "default": "twr",
                "description": (
                    "twr is the standard time-weighted return and carries risk "
                    "metrics; mwr is the money-weighted IRR and has no risk metrics"
                ),
            },
            "asset_group_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "description": "Restrict to holdings in these wallets",
            },
            "asset_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "description": "Restrict to these holding ids from list_assets",
            },
            "benchmark_provider": {
                "type": "string",
                "enum": ["yahoo", "b3", "custom"],
                "description": "Benchmark provider; pair with benchmark_symbol",
            },
            "benchmark_symbol": {
                "type": "string",
                "maxLength": 64,
                "description": (
                    "Yahoo/B3 symbol such as ^GSPC, IBOV or B3:DI, "
                    "or a custom benchmark UUID"
                ),
            },
            "end_date": {
                "type": "string",
                "format": "date",
                "description": "Optional inclusive end date (YYYY-MM-DD)",
            },
            "include_series": {
                "type": "boolean",
                "default": False,
                "description": "Include the chart points and MWR input series",
            },
        },
        "additionalProperties": False,
    },
    tags=["read", "assets"],
)
async def get_portfolio_performance(
    *,
    session: AsyncSession,
    ctx: CallContext,
    period: str = "1y",
    method: str = "twr",
    asset_group_ids: list[str] | None = None,
    asset_ids: list[str] | None = None,
    benchmark_provider: str | None = None,
    benchmark_symbol: str | None = None,
    end_date: str | None = None,
    include_series: bool = False,
) -> dict[str, Any]:
    if period not in {"3m", "6m", "ytd", "1y", "3y", "5y", "max"}:
        raise ValueError("period must be one of 3m, 6m, ytd, 1y, 3y, 5y or max")
    if method not in {"twr", "mwr"}:
        raise ValueError("method must be 'twr' or 'mwr'")
    if (benchmark_provider is None) != (benchmark_symbol is None):
        raise ValueError("benchmark_provider and benchmark_symbol must be provided together")
    include_series = parse_bool(include_series, field="include_series", default=False)

    comparisons: list[tuple[str, str]] = []
    if benchmark_provider is not None and benchmark_symbol is not None:
        provider = benchmark_provider.strip().lower()
        symbol = benchmark_symbol.strip()
        if provider not in {"yahoo", "b3", "custom"}:
            raise ValueError("benchmark_provider must be yahoo, b3 or custom")
        if not symbol or len(symbol) > 64:
            raise ValueError("benchmark_symbol must contain between 1 and 64 characters")
        if provider == "custom":
            try:
                uuid.UUID(symbol)
            except ValueError as exc:
                raise ValueError("benchmark_symbol must be a custom benchmark UUID") from exc
        comparisons = [(provider, symbol)]

    ws_id = await resolve_workspace_id(session, ctx)
    workspace = await session.get(Workspace, ws_id)
    if workspace is None:
        raise ValueError("No workspace available for this user")
    if not get_settings().performance_benchmarks_enabled:
        comparisons = []

    result = await portfolio_performance_service.get_portfolio_performance_multi(
        session,
        ws_id,
        ctx.user_id,
        workspace.default_currency,
        comparisons,
        period,
        parse_uuid_list(asset_group_ids),
        asset_ids=parse_uuid_list(asset_ids),
        end_date=parse_date(end_date),
        method=method,  # type: ignore[arg-type]
    )
    payload = result.model_dump(mode="json")
    if not include_series:
        payload.pop("points", None)
        payload.pop("money_weighted", None)
    return payload


@tool(
    name="list_asset_transactions",
    description=(
        "List the buy, sell and split entries of the user's investment "
        "ledger, newest first. Use for 'when did I buy X?', 'what did I pay "
        "for X?' or 'show my orders'. Filter by asset_id, ticker, kind "
        "(buy/sell/split) and "
        "date range; every filter is applied before the limit, so narrowing "
        "a range returns the newest rows inside it. Each row carries "
        "quantity, price per unit (in the asset's currency), fee, date, "
        "source and the asset's name and ticker. A split row has no "
        "quantity, price or fee: `old_units` became `new_units` on its date "
        "(a 100-for-1 split is 1 -> 100). `total` counts the rows "
        "returned; `has_more` is true when more rows match than the limit "
        "let through, so narrow the range or raise the limit (up to 500) "
        "before treating the list as complete. There is no offset: if a "
        "single day alone holds more than 500 matching rows, the rest of "
        "that day cannot be listed. Dividends and staking rewards are "
        "NOT here: the ledger only records buys, sells and splits, and any other "
        "`kind` is rejected. For the resulting position and cost basis use "
        "list_assets."
    ),
    parameters={
        "type": "object",
        "properties": {
            "asset_id": {"type": "string", "format": "uuid", "description": "Restrict to one holding (id from list_assets)"},
            "ticker": {"type": "string", "description": "Restrict by ticker, e.g. 'MSFT' or 'BTC-EUR'. Case-insensitive."},
            "kind": {"type": "string", "enum": ["buy", "sell", "split"], "description": "Only purchases, sales or stock splits"},
            "from_date": {"type": "string", "format": "date", "description": "Inclusive lower bound (YYYY-MM-DD)"},
            "to_date": {"type": "string", "format": "date", "description": "Inclusive upper bound (YYYY-MM-DD)"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100, "description": "Max rows (default 100, capped at 500)"},
        },
        "additionalProperties": False,
    },
    tags=["read", "assets"],
)
async def list_asset_transactions(
    *,
    session: AsyncSession,
    ctx: CallContext,
    asset_id: str | None = None,
    ticker: str | None = None,
    kind: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int | None = 100,
) -> dict[str, Any]:
    # The service drops a kind it does not recognise, which would hand back
    # the whole ledger looking filtered — the REST API answers 422 instead.
    # Normalise the casing an LLM is likely to send, then refuse the rest,
    # "" included: the REST pattern rejects it too.
    if kind is not None:
        kind = kind.lower()
        if kind not in _LEDGER_KINDS:
            raise ValueError(
                f"kind must be 'buy', 'sell' or 'split', got {kind!r}: the ledger "
                "does not record dividends or staking rewards"
            )
    capped = max(1, min(int(limit if limit is not None else 100), 500))
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await asset_transaction_service.list_workspace_transactions(
        session,
        ws_id,
        asset_id=parse_uuid(asset_id),
        ticker=ticker,
        kind=kind,
        from_date=parse_date(from_date),
        to_date=parse_date(to_date),
        # One row past the cap tells a full page apart from a truncated one.
        limit=capped + 1,
    )
    has_more = len(rows) > capped
    rows = rows[:capped]
    items = [
        {
            "id": str(t.id),
            "asset_id": str(t.asset_id),
            "asset_name": t.asset_name,
            "ticker": t.ticker,
            "kind": t.kind,
            "quantity": num(t.quantity),
            "price": num(t.price),
            "fee": num(t.fee),
            "currency": t.currency,
            "date": t.date.isoformat() if t.date else None,
            "source": t.source,
            "notes": t.notes,
            "old_units": t.old_units,
            "new_units": t.new_units,
        }
        for t in rows
    ]
    return {"items": items, "total": len(items), "has_more": has_more}


@tool(
    name="list_goals",
    description=(
        "List the user's savings / financial goals with target, current "
        "amount, deadline, and progress. Use for 'how are my goals "
        "going?' / 'am I on track?'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "Filter by status (e.g. 'active', 'completed')"},
        },
        "additionalProperties": False,
    },
    tags=["read", "goals"],
)
async def list_goals(
    *, session: AsyncSession, ctx: CallContext, status: str | None = None
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await goal_service.get_goals(session, ws_id, ctx.user_id, status=status)
    items: list[dict[str, Any]] = []
    for r in rows:
        d = r.model_dump(mode="json") if hasattr(r, "model_dump") else dict(r.__dict__)
        items.append({
            "id": str(d.get("id")) if d.get("id") else None,
            "name": d.get("name"),
            "target_amount": num(d.get("target_amount")),
            "current_amount": num(d.get("current_amount")),
            "currency": d.get("currency"),
            "deadline": d.get("target_date"),
            "status": d.get("status"),
            "progress_pct": num(d.get("percentage")),
            "category_id": str(d.get("category_id")) if d.get("category_id") else None,
        })
    return {"items": items, "total": len(items)}


@tool(
    name="list_budgets",
    description=(
        "List the raw budget rows (category + monthly amount). For "
        "spending vs budget comparison use get_budget_vs_actual instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "month": {"type": "string", "format": "date", "description": "Any date inside the target month; omit for all months"},
        },
        "additionalProperties": False,
    },
    tags=["read", "budgets"],
)
async def list_budgets(
    *, session: AsyncSession, ctx: CallContext, month: str | None = None
) -> dict[str, Any]:
    target = parse_date(month)
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await budget_service.get_budgets(session, ws_id, month=target)
    items = [
        {
            "id": str(b.id),
            "category_id": str(b.category_id) if b.category_id else None,
            "amount": num(b.amount),
            "currency": b.currency,
            "month": b.month.isoformat() if getattr(b, "month", None) else None,
            "is_recurring": bool(getattr(b, "is_recurring", False)),
        }
        for b in rows
    ]
    return {"items": items, "total": len(items)}
