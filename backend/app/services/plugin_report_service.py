"""Reports a plugin declares: a query Securo runs and a chart Securo draws (ADR 0028).

Nothing of the plugin runs. The report names what to add up (`measure`), how
to split it (`group_by`) and, optionally, which categories count; this module
adds up the workspace's transactions with the same rules as Securo's own
spending figures (`_query_filters`): posted rows, category lines, no
transfers or ignored categories, in the viewer's primary currency, by the
reporting date the card accounting mode picks.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account, account_shown_name
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.payee import Payee
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins.manifest import Manifest, Report, parse_manifest
from app.services._query_filters import (
    _others_share_in_primary,
    _viewer_member_ids,
    any_line_in,
    counts_as_spending,
    counts_as_user_pnl,
    is_income,
    line_category_id,
    line_primary_or_amount,
    money_back_amount,
    money_back_ids,
    reporting_date_col,
    with_category_lines,
)
from app.services import financial_month
from app.services.category_defaults import default_category_source_keys
from app.services.rule_service import resolve_default_category_keys
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.module_service import ModuleId, resolve_modules
from app.services.viewer_currency import viewer_currency

if TYPE_CHECKING:
    from app.plugins.report_view import ReportView

#: The key a group's row takes when it has none (no category, no payee).
NONE_KEY = "none"
#: The key the groups past the report's `limit` add up under.
OTHER_KEY = "other"
#: Longest period a report reads, as Securo's own reports.
MAX_DAYS = 731


class PluginReportNotFound(Exception):
    """The plugin isn't installed in the workspace, or has no report by that key."""


@dataclass(frozen=True)
class ReportRow:
    key: str
    #: What the row is called; None for the "none" and "other" rows, which the frontend names.
    label: Optional[str]
    value: Decimal
    color: Optional[str] = None


@dataclass(frozen=True)
class ReportResult:
    report: Report
    currency: str
    rows: list[ReportRow]
    total: Decimal


async def installed_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plugin_id: str,
    key: str,
    kind: Literal["reports", "widgets"] = "reports",
) -> tuple[WorkspacePlugin, Manifest, Report]:
    """The report, or dashboard widget (ADR 0034), as the workspace installed it: never from the catalog."""
    record = await session.scalar(
        select(WorkspacePlugin).where(
            WorkspacePlugin.workspace_id == workspace_id,
            WorkspacePlugin.plugin_id == plugin_id,
            WorkspacePlugin.enabled.is_(True),
        )
    )
    if record is None or not record.manifest:
        raise PluginReportNotFound
    manifest = parse_manifest(record.manifest)
    report = next((r for r in getattr(manifest.contributes, kind) if r.key == key), None)
    if report is None:
        raise PluginReportNotFound
    return record, manifest, report


async def _category_ids(
    session: AsyncSession, workspace_id: uuid.UUID, manifest: Manifest, keys: list[str]
) -> set[uuid.UUID]:
    """The workspace's categories a report's keys name.

    A key the plugin contributes is the category it created (or the one of
    the same name it found there on install); any other key is one of
    Securo's defaults. A key that names nothing in the workspace is skipped.
    """
    rows = (
        await session.execute(
            select(
                Category.id,
                Category.name,
                Category.source,
                Category.source_key,
                Category.is_system,
                Category.is_hidden,
            ).where(Category.workspace_id == workspace_id)
        )
    ).all()
    own = {source_key: cid for cid, _, source, source_key, _, _ in rows if source == manifest.id and source_key}
    by_name = {name: cid for cid, name, _, _, _, _ in rows}
    unkeyed_by_name = {
        name: str(cid) for cid, name, _, source_key, _, _ in rows if source_key is None
    }
    by_default_key = default_category_source_keys(
        (cid, source, source_key, is_sys, is_hid)
        for cid, _, source, source_key, is_sys, is_hid in rows
    )
    defaults = {
        k: uuid.UUID(v)
        for k, v in resolve_default_category_keys(
            unkeyed_by_name,
            categories_by_source_key=by_default_key,
        ).items()
    }
    contributed = {c.key: c for c in manifest.contributes.categories}
    found: set[uuid.UUID] = set()
    for key in keys:
        if key in contributed:
            match = own.get(key) or next(
                (by_name[name] for name in contributed[key].name.values() if name in by_name), None
            )
        else:
            match = defaults.get(key)
        if match is not None:
            found.add(match)
    return found


def _month(day: date) -> str:
    return day.strftime("%Y-%m")


def _months_between(start: date, end: date) -> list[str]:
    months, year, month = [], start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


#: The other members' shares of a report row's income, debits and money back.
Offsets = tuple[Decimal, Decimal, Decimal]
NO_OFFSETS: Offsets = (Decimal("0"), Decimal("0"), Decimal("0"))


async def _owner_share_offsets(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    report: Report,
    start: date,
    end: date,
    report_date: Any,
    currency: str,
    account_ids: Optional[list[uuid.UUID]],
    category_ids: Optional[set[uuid.UUID]],
    month_key: Callable[[date], str],
) -> dict[str, Offsets]:
    """The non-owner shares of the viewer's own split rows, per report row.

    A split expense the viewer paid counts for the viewer's share only, the
    share-only model the dashboard and the native reports keep: this reads
    what the other members owe on the viewer's own split rows, by the same
    group key and filters the report totals use, so `run_report` takes them
    off each row. Empty for a workspace without group splits.
    """
    from app.models.transaction_split import TransactionSplit

    owner_columns = (
        Transaction.id,
        Transaction.category_id,
        Transaction.type,
        Transaction.currency,
        Transaction.amount,
        Transaction.amount_primary,
        Transaction.date,
    )
    stmt = (
        select(*owner_columns, func.sum(TransactionSplit.share_amount))
        .select_from(TransactionSplit)
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
    )
    if report.group_by == "category":
        key_col: Any = Category.id
        stmt = stmt.outerjoin(Category, Transaction.category_id == Category.id)
    elif report.group_by == "category_group":
        key_col = CategoryGroup.id
        stmt = stmt.outerjoin(Category, Transaction.category_id == Category.id).outerjoin(
            CategoryGroup, Category.group_id == CategoryGroup.id
        )
    elif report.group_by == "payee":
        key_col = func.coalesce(Payee.name, Transaction.payee)
        stmt = stmt.outerjoin(Payee, Transaction.payee_id == Payee.id)
    elif report.group_by == "account":
        key_col = Account.id
        stmt = stmt.join(Account, Transaction.account_id == Account.id)
    else:  # month
        key_col = report_date

    filters: list[Any] = [
        Transaction.user_id == user_id,
        Transaction.workspace_id == workspace_id,
        TransactionSplit.group_member_id.notin_(_viewer_member_ids(user_id)),
        report_date >= start,
        report_date <= end,
        Transaction.source != "opening_balance",
        Transaction.status == "posted",
        counts_as_user_pnl(Transaction.category_id),
    ]
    if account_ids is not None:
        filters.append(Transaction.account_id.in_(account_ids))
    if category_ids is not None:
        filters.append(or_(Transaction.category_id.in_(category_ids), any_line_in(category_ids)))

    result = await session.execute(
        stmt.add_columns(key_col).where(*filters).group_by(*owner_columns, key_col)
    )
    rows = result.all()
    money_back = await money_back_ids(session, [row[1] for row in rows])
    offsets: dict[str, Offsets] = {}
    rates: dict[tuple[str, date], Optional[Decimal]] = {}
    for row in rows:
        tx_id, category_id, tx_type, currency_code, amount, amount_primary, tx_date = row[:7]
        others, group = row[7], row[8]
        # A share comes off at the rate stored on its row, the same value
        # the total it is subtracted from was built with, never today's.
        share = await _others_share_in_primary(
            session, (tx_id, category_id, tx_type, currency_code, amount, amount_primary, tx_date, others),
            currency, rates,
        )
        if not share:
            continue
        key = month_key(group) if report.group_by == "month" else (
            str(group) if group is not None else NONE_KEY
        )
        credit, debit, returned = offsets.get(key, NO_OFFSETS)
        if tx_type == "credit" and category_id in money_back:
            returned += share
        elif tx_type == "credit":
            credit += share
        else:
            debit += share
        offsets[key] = (credit, debit, returned)
    return offsets


def _less_others(measure: str, total: Decimal, money_back: Decimal, offsets: Offsets) -> Decimal:
    """A row's total without the part that belongs to the other members.

    Their shares never take expenses below zero, but the money back left to
    the viewer does, as in the dashboard and the native report (#1177).
    """
    credit, debit, returned = offsets
    if measure == "net":
        return total - (credit + returned - debit)
    if measure == "income":
        return total - credit
    return max(min(Decimal("0"), returned - money_back), total - debit + returned)


async def run_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    manifest: Manifest,
    report: Report,
    start: date,
    end: date,
    account_ids: Optional[list[uuid.UUID]] = None,
    month_rule: Optional[financial_month.FinancialMonthRule] = None,
) -> ReportResult:
    """Add up the period's transactions as the report asks.

    Rows grouped by month are calendar months, or the financial months of
    `month_rule` (a dashboard widget's, ADR 0105).
    """
    if end < start or (end - start).days > MAX_DAYS:
        raise ValueError(f"the period must run forward and span at most {MAX_DAYS} days")
    user = await session.get(User, user_id)
    currency = user.primary_currency if user else get_settings().default_currency
    accounting_mode = await get_credit_card_accounting_mode(session)
    report_date = reporting_date_col(accounting_mode)
    end = min(end, app_today())

    amount = line_primary_or_amount(await viewer_currency(session, currency))
    # The category decides whether a credit is income or money back, which
    # takes off the expenses (ADR 0086).
    if report.measure == "expenses":
        measured = counts_as_spending(line_category_id())
        value = case((Transaction.type == "credit", -func.abs(amount)), else_=func.abs(amount))
    elif report.measure == "income":
        measured = is_income(line_category_id())
        value = func.abs(amount)
    else:
        measured = Transaction.type.in_(("debit", "credit"))
        value = case((Transaction.type == "credit", func.abs(amount)), else_=-func.abs(amount))

    returned = money_back_amount(line_category_id(), func.abs(amount))

    scope: list[Any] = []
    category_ids: Optional[set[uuid.UUID]] = None
    if account_ids is not None:
        scope.append(Transaction.account_id.in_(account_ids))
    if report.categories:
        category_ids = await _category_ids(session, workspace_id, manifest, report.categories)
        if not category_ids:
            return ReportResult(report, currency, [], Decimal("0"))
        scope.append(line_category_id().in_(category_ids))
    filters: list[Any] = [
        Transaction.workspace_id == workspace_id,
        measured,
        report_date >= start,
        report_date <= end,
        Transaction.source != "opening_balance",
        Transaction.status == "posted",
        counts_as_user_pnl(line_category_id()),
        *scope,
    ]
    def month_key(day: date) -> str:
        return _month(day) if month_rule is None else financial_month.month_of(month_rule, day).key

    offsets = await _owner_share_offsets(
        session, workspace_id, user_id, report, start, end, report_date, currency, account_ids, category_ids,
        month_key,
    )

    if report.group_by == "month":
        stmt = with_category_lines(select(report_date, func.sum(value), func.sum(returned)).select_from(Transaction))
        result = await session.execute(stmt.where(*filters).group_by(report_date))
        totals: dict[str, Decimal] = defaultdict(Decimal)
        month_back: dict[str, Decimal] = defaultdict(Decimal)
        for day, total, back in result.all():
            if day is not None:
                month = month_key(day)
                totals[month] += Decimal(str(total or 0))
                month_back[month] += Decimal(str(back or 0))
        for month, shares in offsets.items():
            adjusted = _less_others(
                report.measure, totals.get(month, Decimal("0")), month_back.get(month, Decimal("0")), shares
            )
            # As the dashboard's period totals: income never goes below zero,
            # expenses can when more came back than was spent.
            totals[month] = max(Decimal("0"), adjusted) if report.measure == "income" else adjusted
        months = (
            _months_between(start, end)
            if month_rule is None
            else [m.key for m in financial_month.months_between(month_rule, start, end)]
        )
        rows = [ReportRow(m, m, totals.get(m, Decimal("0"))) for m in months]
        return ReportResult(report, currency, rows, sum((r.value for r in rows), Decimal("0")))

    base = with_category_lines(select().select_from(Transaction))
    if report.group_by == "category":
        key_col, label_col, color_col = Category.id, Category.name, Category.color
        stmt = base.outerjoin(Category, line_category_id() == Category.id)
    elif report.group_by == "category_group":
        key_col, label_col, color_col = CategoryGroup.id, CategoryGroup.name, CategoryGroup.color
        stmt = base.outerjoin(Category, line_category_id() == Category.id).outerjoin(
            CategoryGroup, Category.group_id == CategoryGroup.id
        )
    elif report.group_by == "payee":
        label_expr = func.coalesce(Payee.name, Transaction.payee)
        key_col, label_col, color_col = label_expr, label_expr, None
        stmt = base.outerjoin(Payee, Transaction.payee_id == Payee.id)
    else:  # account
        key_col, label_col, color_col = Account.id, account_shown_name(), None
        stmt = base.join(Account, Transaction.account_id == Account.id)

    columns = [key_col, label_col, func.sum(value), func.sum(returned)] + ([color_col] if color_col is not None else [])
    group = [key_col, label_col] + ([color_col] if color_col is not None else [])
    result = await session.execute(stmt.add_columns(*columns).where(*filters).group_by(*group))
    rows = []
    # A group that got back more than it spent has no row, but still takes
    # off the total, so the total is the dashboard's.
    grand_total = Decimal("0")
    for row in result.all():
        key, label, total = row[0], row[1], Decimal(str(row[2] or 0))
        color = row[4] if color_col is not None else None
        row_key = str(key) if key is not None else NONE_KEY
        # The shares come off before the row is dropped: a group whose gross
        # total is zero can still hold a nonzero share of the viewer's own
        # (a 100 credit beside a 100 split debit where a friend owes 40).
        total = _less_others(
            report.measure, total, Decimal(str(row[3] or 0)), offsets.get(row_key, NO_OFFSETS)
        )
        grand_total += max(Decimal("0"), total) if report.measure == "income" else total
        if total == 0 or (report.measure != "net" and total < 0):
            continue
        rows.append(ReportRow(row_key, label if key is not None else None, total, color))
    rows.sort(key=lambda r: abs(r.value), reverse=True)
    if len(rows) > report.limit:
        kept, rest = rows[: report.limit - 1], rows[report.limit - 1 :]
        rows = kept + [ReportRow(OTHER_KEY, None, sum((r.value for r in rest), Decimal("0")))]
    return ReportResult(report, currency, rows, grand_total)


# --- Code reports ---------------------------------------------------------------

#: Most transactions handed to a code report in one run.
MAX_INPUT_TRANSACTIONS = 20_000


class CodeReportUnavailable(Exception):
    """Plugins with code can't run here (no runner), or the runner can't be reached."""


class CodeReportFailed(Exception):
    """The plugin's report raised, timed out, or returned something that isn't a view."""


_CENT = Decimal("0.01")


def _money(value: Any) -> str | None:
    return None if value is None else str(value)


def _money_cents(value: Decimal | float | None) -> str | None:
    if value is None:
        return None
    return str(Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP))


async def _transactions_input(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    primary_currency: str,
    start: date,
    end: date,
    account_ids: Optional[list[uuid.UUID]],
    report_date: Any,
) -> dict[str, Any]:
    """The period's transactions as the workspace keeps them, split lines included.

    Each row carries `my_share_amount` and `my_share_amount_primary`: the
    viewer's part of it, so a code report adds up what the native figures
    count. A row the viewer paid with a group split counts only the viewer's
    share (the other members' shares come off, as in `run_report`); any
    other row counts whole. `amount_primary` is read in the viewer's currency,
    so another member's stamp is converted like everywhere else (ADR 0032).
    """
    from app.models.transaction_category_line import TransactionCategoryLine
    from app.models.transaction_split import TransactionSplit

    filters: list[Any] = [Transaction.workspace_id == workspace_id, report_date >= start, report_date <= end]
    if account_ids is not None:
        filters.append(Transaction.account_id.in_(account_ids))
    rows = (
        await session.execute(
            select(
                Transaction.id, report_date, Transaction.description, Transaction.amount, Transaction.type,
                Transaction.currency, Transaction.amount_primary, Transaction.category_id, Transaction.account_id,
                func.coalesce(Payee.name, Transaction.payee), Transaction.status, Transaction.source,
                Transaction.is_ignored, Transaction.user_id, Transaction.date,
            )
            .outerjoin(Payee, Transaction.payee_id == Payee.id)
            .where(*filters)
            .order_by(report_date, Transaction.id)
            .limit(MAX_INPUT_TRANSACTIONS + 1)
        )
    ).all()
    truncated = len(rows) > MAX_INPUT_TRANSACTIONS
    rows = rows[:MAX_INPUT_TRANSACTIONS]
    ids = [row[0] for row in rows]
    lines: dict[uuid.UUID, list[dict[str, Any]]] = defaultdict(list)
    for chunk in range(0, len(ids), 1000):
        result = await session.execute(
            select(TransactionCategoryLine.transaction_id, TransactionCategoryLine.category_id,
                   TransactionCategoryLine.amount)
            .where(TransactionCategoryLine.transaction_id.in_(ids[chunk : chunk + 1000]))
            .order_by(TransactionCategoryLine.position)
        )
        for tx_id, category_id, amount in result.all():
            lines[tx_id].append({"category_id": str(category_id) if category_id else None, "amount": _money(amount)})

    viewer_member_ids = set((await session.execute(_viewer_member_ids(user_id))).scalars().all())
    others_by_tx: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    # Every share is read, also when the viewer has no member entry of their
    # own in the group: then each share belongs to someone else, as the query
    # report counts it, so the two figures stay equal.
    for chunk in range(0, len(ids), 1000):
        result = await session.execute(
            select(
                TransactionSplit.transaction_id,
                TransactionSplit.group_member_id,
                TransactionSplit.share_amount,
            ).where(TransactionSplit.transaction_id.in_(ids[chunk : chunk + 1000]))
        )
        for tx_id, member_id, share in result.all():
            if member_id not in viewer_member_ids:
                others_by_tx[tx_id] += Decimal(str(share or 0))

    viewer = await viewer_currency(session, primary_currency)
    rates: dict[tuple[str, date], Optional[Decimal]] = {}
    out: list[dict[str, Any]] = []
    for (
        tx_id, day, description, amount, kind, currency, amount_primary, category_id, account_id, payee,
        status, source, ignored, owner_id, tx_date,
    ) in rows:
        amount_primary = await viewer.convert(
            session, owner_id, amount_primary, tx_date, currency=currency, amount=amount
        )
        full = abs(Decimal(str(amount or 0)))
        others = others_by_tx.get(tx_id, Decimal("0")) if owner_id == user_id else Decimal("0")
        my_share = full - others
        my_share_primary = None if amount_primary is None else abs(Decimal(str(amount_primary)))
        if others and my_share_primary is not None:
            shared_primary = await _others_share_in_primary(
                session,
                (tx_id, category_id, kind, currency, amount, amount_primary, tx_date, others),
                primary_currency,
                rates,
            )
            if shared_primary is not None:
                my_share_primary -= shared_primary
        out.append(
            {
                "id": str(tx_id),
                "date": day.isoformat() if day else None,
                "description": description,
                "amount": _money(amount),
                "type": kind,
                "currency": currency,
                "amount_primary": _money(amount_primary),
                "my_share_amount": _money(my_share),
                "my_share_amount_primary": _money(my_share_primary),
                "category_id": str(category_id) if category_id else None,
                "category_lines": lines.get(tx_id, []),
                "account_id": str(account_id),
                "payee": payee,
                "status": status,
                "source": source,
                "is_ignored": bool(ignored),
            }
        )
    return {"rows": out, "truncated": truncated}


async def _accounts_input(session: AsyncSession, workspace_id: uuid.UUID, account_ids: Optional[list[uuid.UUID]]):
    from app.services.account_service import get_accounts

    picked = {str(a) for a in account_ids} if account_ids is not None else None
    return [
        {
            "id": str(a["id"]),
            "name": a.get("display_name") or a["name"],
            "type": a["type"],
            "currency": a["currency"],
            "balance": a["current_balance"],
            "institution": a.get("institution_name"),
            "connected": a.get("connection_id") is not None,
        }
        for a in await get_accounts(session, workspace_id)
        if picked is None or str(a["id"]) in picked
    ]


async def _categories_input(session: AsyncSession, workspace_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(
                Category.id, Category.name, Category.color, Category.icon, Category.group_id, CategoryGroup.name,
                Category.treat_as_transfer, Category.is_ignored, Category.source, Category.source_key,
            )
            .outerjoin(CategoryGroup, Category.group_id == CategoryGroup.id)
            .where(Category.workspace_id == workspace_id)
            .order_by(Category.name)
        )
    ).all()
    return [
        {
            "id": str(cid), "name": name, "color": color, "icon": icon,
            "group_id": str(group_id) if group_id else None, "group": group,
            "treat_as_transfer": bool(transfer), "is_ignored": bool(ignored),
            # A category the report's plugin created, by its key in the manifest.
            "plugin_key": key if source else None, "plugin": source,
        }
        for cid, name, color, icon, group_id, group, transfer, ignored, source, key in rows
    ]


async def _goals_input(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> list[dict[str, Any]]:
    """The workspace's goals, with tracked balances resolved and amounts in the viewer's currency."""
    from app.services.goal_service import get_goals

    goals = await get_goals(session, workspace_id, user_id)
    return [
        {
            "id": str(g.id),
            "name": g.name,
            "target_amount": _money_cents(g.target_amount),
            "current_amount": _money_cents(g.current_amount),
            "currency": g.currency,
            "target_amount_primary": _money_cents(
                g.target_amount_primary if g.target_amount_primary is not None else g.target_amount
            ),
            "current_amount_primary": _money_cents(
                g.current_amount_primary if g.current_amount_primary is not None else g.current_amount
            ),
            "target_date": g.target_date.isoformat() if g.target_date else None,
            "tracking_type": g.tracking_type,
            "account_id": str(g.account_id) if g.account_id else None,
            "account_name": g.account_name,
            "asset_id": str(g.asset_id) if g.asset_id else None,
            "asset_name": g.asset_name,
            "asset_group_id": str(g.asset_group_id) if g.asset_group_id else None,
            "asset_group_name": g.asset_group_name,
            "status": g.status,
            "icon": g.icon,
            "color": g.color,
            "position": g.position,
            "percentage": g.percentage,
            "monthly_contribution": _money_cents(g.monthly_contribution),
            "on_track": g.on_track,
            "created_at": g.created_at.isoformat() if g.created_at else None,
        }
        for g in goals
    ]


def _exact(value: Optional[Decimal]) -> str | None:
    """A quantity or unit price as stored, without the column's trailing zeros."""
    return None if value is None else format(Decimal(value).normalize(), "f")


#: Holding fields taken as `AssetRead` gives them; money and quantities are
#: read exact from the model instead (its floats bend 8-decimal units), and the
#: name is the one people see (ADR 0092).
_ASSET_READ_FIELDS = {
    "id", "type", "ticker", "ticker_exchange", "isin", "currency", "purchase_date", "sell_date",
    "maturity_date", "last_price_at", "source", "group_id", "is_archived", "is_sold",
}


async def _assets_input(
    session: AsyncSession, workspace_id: uuid.UUID, currency: str
) -> list[dict[str, Any]]:
    """The workspace's holdings, archived and sold ones too, in the Assets screen's order.

    Like goals, this ignores the report's period. Quantities and prices come
    exact from the model; the current value is the one the Assets screen
    shows, also in the viewer's currency.
    """
    from app.models.asset import Asset
    from app.models.asset_group import AssetGroup
    from app.services.asset_service import get_assets, stamp_primary_values

    reads = await get_assets(session, workspace_id, include_archived=True)
    rates: dict[str, Optional[Decimal]] = {}
    for read in reads:
        await stamp_primary_values(session, read, currency, rates)
    rows = (
        await session.execute(
            select(Asset, AssetGroup.name)
            .outerjoin(AssetGroup, AssetGroup.id == Asset.group_id)
            .where(Asset.workspace_id == workspace_id)
        )
    ).all()
    by_id = {asset.id: (asset, group_name) for asset, group_name in rows}

    holdings = []
    for read in reads:
        if read.id not in by_id:  # deleted between the two reads
            continue
        asset, group_name = by_id[read.id]
        ledger_backed = asset.average_price is not None
        holding = read.model_dump(mode="json", include=_ASSET_READ_FIELDS)
        holding.update(
            name=asset.display_label,
            units=_exact(asset.units),
            average_price=_exact(asset.average_price),
            cost_basis=_money_cents(asset.purchase_price) if ledger_backed else None,
            realized_gain=_money_cents(asset.realized_gain),
            purchase_price=None if ledger_backed else _money_cents(asset.purchase_price),
            sell_price=_money_cents(asset.sell_price),
            current_value=_money_cents(read.current_value),
            current_value_primary=_money_cents(read.current_value_primary),
            last_price=_exact(asset.last_price),
            group_name=group_name,
        )
        holdings.append(holding)
    return holdings


async def _asset_transactions_input(session: AsyncSession, workspace_id: uuid.UUID) -> list[dict[str, Any]]:
    """Every buy, sell and split of the workspace's holdings, whatever the period.

    An average cost needs every trade since the first buy. Listed in the order
    Securo replays a ledger in (`_replay_order`), so a plugin replaying a
    holding's trades gets its own units; the id settles the rest. A synced
    holding is the exception: it keeps the units its provider reports, which
    can differ from the replay.
    """
    from app.models.asset_transaction import AssetTransaction
    from app.services.asset_transaction_service import _replay_order

    trades = (
        await session.execute(select(AssetTransaction).where(AssetTransaction.workspace_id == workspace_id))
    ).scalars()
    return [
        {
            "id": str(t.id),
            "asset_id": str(t.asset_id),
            "kind": t.kind,
            "date": t.date.isoformat(),
            "quantity": _exact(t.quantity),
            "price": _exact(t.price),
            "fee": _money_cents(t.fee),
            "old_units": t.old_units,
            "new_units": t.new_units,
            # Rows entered before 8-decimal quantities: their splits replay at 6.
            "legacy_quantity_precision": t.legacy_quantity_precision,
            "source": t.source,
        }
        for t in sorted(trades, key=lambda t: (*_replay_order(t), str(t.id)))
    ]


async def read_inputs(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    inputs: Sequence[str],
    currency: str,
    account_ids: Optional[list[uuid.UUID]] = None,
) -> dict[str, Any]:
    """The data a plugin's view or action asked for in its manifest, read now. All but transactions, which need a period."""
    data: dict[str, Any] = {}
    if "accounts" in inputs:
        data["accounts"] = await _accounts_input(session, workspace_id, account_ids)
    if "categories" in inputs:
        data["categories"] = await _categories_input(session, workspace_id)
    if "goals" in inputs:
        data["goals"] = await _goals_input(session, workspace_id, user_id)
    if "assets" in inputs or "asset_transactions" in inputs:
        # A workspace without the assets module has its holdings closed to
        # the API (ADR 0054), so a plugin doesn't get them this way either.
        workspace = await session.get(Workspace, workspace_id)
        has_assets = workspace is not None and ModuleId.ASSETS.value in resolve_modules(workspace)
        if "assets" in inputs:
            data["assets"] = await _assets_input(session, workspace_id, currency) if has_assets else []
        if "asset_transactions" in inputs:
            data["asset_transactions"] = await _asset_transactions_input(session, workspace_id) if has_assets else []
    return data


async def run_code_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    record: WorkspacePlugin,
    report: Report,
    start: date,
    end: date,
    account_ids: Optional[list[uuid.UUID]] = None,
    lang: str = "en",
) -> Any:
    """Run a plugin's own report in the runner and return the view it drew (ADR 0028).

    The plugin gets only the inputs its manifest names, read for this
    workspace with the period and accounts the viewer picked, and returns a
    view of blocks; what it returns is checked before anyone sees it. A
    dashboard widget (ADR 0034) runs the same way through its `widget` method.
    It reads the plugin's store and never writes to it (ADR 0118): viewers
    open views too.
    """
    from app.plugins import runner, storage
    from app.plugins.report_view import InvalidView, parse_view

    if end < start or (end - start).days > MAX_DAYS:
        raise ValueError(f"the period must run forward and span at most {MAX_DAYS} days")
    if not runner.configured():
        raise CodeReportUnavailable("plugins with code need the plugin runner (the `plugins` profile)")
    user = await session.get(User, user_id)
    currency = user.primary_currency if user else get_settings().default_currency
    report_date = reporting_date_col(await get_credit_card_accounting_mode(session))

    data = await read_inputs(session, workspace_id, user_id, report.inputs, currency, account_ids)
    if "transactions" in report.inputs:
        data["transactions"] = await _transactions_input(
            session, workspace_id, user_id, currency, start, end, account_ids, report_date
        )
    params = {
        report.METHOD: report.key,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "today": app_today().isoformat(),
        "currency": currency,
        "lang": lang,
        "account_ids": [str(a) for a in account_ids] if account_ids is not None else None,
        "data": data,
    }
    securo = {"workspace_id": str(workspace_id), report.METHOD: report.key}
    store = storage.Access(session, workspace_id, record.plugin_id, writable=False)

    async def call() -> Any:
        async with runner.RunnerClient() as client:
            return await client.call(
                record.plugin_id, report.METHOD, params, securo=securo, commit=record.commit, queue="views", store=store
            )

    try:
        try:
            result = await call()
        except runner.RunnerRefused as exc:
            # The runner lost this commit (a new volume): put it back once, as a sync does.
            from app.plugins.connections import _reinstall

            if exc.status != 404 or not await _reinstall(session, record):
                raise
            result = await call()
    except runner.PluginCallFailed as exc:
        raise CodeReportFailed(store.mask(f"{exc.kind}: {exc.message}")[:500]) from None
    except runner.RunnerRefused as exc:
        raise CodeReportUnavailable(f"the plugin runner refused the {report.NOUN} ({exc.status})") from None
    except runner.RunnerUnavailable as exc:
        raise CodeReportUnavailable(str(exc)) from None
    try:
        view = parse_view(result)
    except InvalidView as exc:
        raise CodeReportFailed(str(exc)[:500]) from None
    if view.currency is None:
        view.currency = currency
    return view


async def drawable(
    session: AsyncSession, record: WorkspacePlugin, view: ReportView, *, widgets: bool = True, can_save: bool = False
) -> dict[str, Any]:
    """The view as the API sends it (ADR 0114).

    A `custom` block goes out as its fallback, an ordinary block, with what
    the browser needs for the widget beside it in `custom`: a client that
    doesn't know widgets draws the fallback. Without `widgets` that is all
    there is. An access token gets that, as `data` is meant for the plugin's
    own script and the token may be another plugin's. `custom` also says
    which actions save and whether the reader may run them (ADR 0118), so a
    widget can turn its button off: the save route checks for itself.
    """
    from app.plugins import scripts
    from app.plugins.report_view import CustomBlock

    answer = view.model_dump(exclude_none=True)
    custom = {i: block for i, block in enumerate(view.blocks) if isinstance(block, CustomBlock)}
    if not custom:
        return answer
    manifest = parse_manifest(record.manifest)
    saves = [action.key for action in manifest.actions if action.saves]
    kept = await scripts.checksums(session, record.plugin_id, record.commit)
    for i, block in custom.items():
        if block.script not in manifest.view_scripts:
            raise CodeReportFailed(f"the view names a script the plugin doesn't have: {block.script}")
        plain = block.fallback.model_dump(exclude_none=True)
        plain |= block.model_dump(include={"title", "width"}, exclude_none=True)
        # A script can be gone, while the plugin is updated for example: then the plain version is all there is.
        if widgets and block.script in kept:
            plain["custom"] = {
                "plugin_id": record.plugin_id,
                "workspace_id": str(record.workspace_id),
                "commit": record.commit,
                "script": kept[block.script],
                "libraries": manifest.view_scripts[block.script].libraries,
                "height": block.height,
                "data": block.data,
                "saves": saves,
                "can_save": can_save and bool(saves),
            }
        answer["blocks"][i] = plain
    return answer
