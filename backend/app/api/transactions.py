import csv
import io
import uuid
from decimal import Decimal
from datetime import date
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.currency import UnsupportedCurrency, normalize_currency_code
from app.core.database import get_async_session
from app.core.module_gate import require_module_write
from app.core.money import MoneyOutOfRange, as_stored_amount
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.models.account import Account, account_shown_name
from app.models.transaction import Transaction
from app.schemas.transaction import BulkAddToGroupRequest, BulkCategorizeRequest, DescriptionSuggestion, BulkFlagRequest, BulkTagsRequest, CreateCounterpartRequest, FlaggedSummary, InstallmentSeriesCreate, LinkTransferRequest, TagCount, TransactionBulkDeleteRequest, TransactionCreate, TransactionRead, TransactionTransferCounterpart, TransactionUpdate, TransferCreate, TransferRead
from app.schemas.transaction_calendar import TransactionCalendarResponse
from app.services import transaction_service
from app.services.asset_income_service import IncomeLinkError, links_for
from app.services.transaction_service import FlagDue, ReimbursementFilter
from app.services.category_line_service import csv_export_parts
from app.services.csv_safety import csv_safe as _csv_safe
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.transaction_calendar_service import get_transaction_calendar
from app.services._query_filters import reporting_date_value
from app.services.viewer_currency import viewer_currency
from app.services.module_service import ModuleId, resolve_modules

router = APIRouter(prefix="/api/transactions", tags=["transactions"])

# The month grid builds its edges with date arithmetic and, for a future
# month, carries every recurring occurrence since today. The farther the
# requested month, the longer one worker stays on the request, and a month at
# the ends of the supported calendar overflows the date math. Fifty years past
# today is beyond any planning horizon and keeps that walk short (#598).
_MAX_CALENDAR_MONTH_YEARS = 50

# Text columns go through `_csv_safe` (app.services.csv_safety): a spreadsheet
# evaluates any cell that starts with a formula leader, so a description like
# "=HYPERLINK(...)" runs as live content when the export is opened (CSV
# injection, CWE-1236). The amounts, dates and codes below are written by this
# endpoint and cannot carry a payload.


async def _attach_invoice_links(session, ctx, items: list) -> None:
    """Mark the rows on this page that settle an invoice.

    One query for the whole page rather than one per row: this is the
    hottest list in the product and an N+1 here would be felt.

    Skipped entirely unless the workspace has the invoicing module, so a
    personal workspace pays nothing — not a query, not a field on the
    response. The import is local for the same reason the check is: the
    transaction list must not grow a hard dependency on a module most
    workspaces never enable.
    """
    from app.services.module_service import ModuleId, resolve_modules

    if ModuleId.INVOICES.value not in resolve_modules(ctx.workspace):
        return

    from app.schemas.transaction import TransactionInvoiceLink
    from app.services.invoice_service import invoice_links_for_transactions

    links = await invoice_links_for_transactions(
        session, ctx.workspace.id, [item.id for item in items]
    )
    for item in items:
        item.invoice_links = [
            TransactionInvoiceLink(**link) for link in links.get(item.id, [])
        ]


async def _attach_asset_links(session, ctx, items: list) -> None:
    """Name the holdings each credit on this page pays out for (#2457).

    One query for the page, and none unless the workspace has the assets
    module: the chip belongs to that module, and the transaction core reads
    nothing from it. Nor for an access token without the assets scope: the
    chip names the token's holdings. The guards that keep a linked credit consistent
    (`asset_income_service.check_edit`, the transfer refusals) run whatever
    the module state, since a module turned off keeps its data.
    """
    if (
        not items
        or ModuleId.ASSETS.value not in resolve_modules(ctx.workspace)
        or not ctx.token_grants("assets:read")
    ):
        return
    found = await links_for(session, ctx.workspace.id, [item.id for item in items])
    for item in items:
        item.asset_links = found.get(item.id)


async def _attach_transfer_counterparts(
    session: AsyncSession, workspace_id: uuid.UUID, items: list[TransactionRead]
) -> None:
    """Name the account each transfer row is linked to, for the badge.

    The list marks transfer rows with a badge but said nothing about what
    the row is connected to (issue #810). Both legs of a pair share
    ``transfer_pair_id``, so one query over the page's pair ids fetches
    every other leg in the workspace. The other leg is found even when
    the account filter keeps it off the page, and a page without
    transfers costs nothing: no query, no field change.
    """
    pair_ids = {item.transfer_pair_id for item in items if item.transfer_pair_id}
    if not pair_ids:
        return

    result = await session.execute(
        select(
            Transaction.id,
            Transaction.transfer_pair_id,
            Transaction.account_id,
            # The name the rest of the UI shows: the user's override, or
            # the provider's name when there is none.
            account_shown_name(),
        )
        .join(Account, Account.id == Transaction.account_id)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.transfer_pair_id.in_(pair_ids),
        )
    )
    legs: dict[uuid.UUID, list[tuple[uuid.UUID, uuid.UUID, str]]] = {}
    for tx_id, pair_id, account_id, account_name in result:
        legs.setdefault(pair_id, []).append((tx_id, account_id, account_name))

    for item in items:
        if item.transfer_pair_id is None:
            continue
        for tx_id, account_id, account_name in legs.get(item.transfer_pair_id, []):
            if tx_id != item.id:
                item.transfer_counterpart = TransactionTransferCounterpart(
                    account_id=account_id, account_name=account_name
                )
                break


def _tag_fx_fallback(tx: TransactionRead, primary_currency: str) -> TransactionRead:
    """Set fx_fallback=True when a cross-currency tx isn't backed by a real rate.

    Covers both the legacy 1:1 fallback rate and rows left unconverted (NULL)
    because no rate was available at stamp time (issue #353). The UI uses this
    to warn the user and offer a manual rate.
    """
    if tx.currency != primary_currency and (
        tx.amount_primary is None
        or tx.fx_rate_used is None
        or tx.fx_rate_used == 1.0
    ):
        tx.fx_fallback = True
    return tx


async def _in_viewer_currency(
    session: AsyncSession, primary_currency: str, items: list[TransactionRead]
) -> list[TransactionRead]:
    """Show each row's stamp in the viewer's currency (#269).

    `amount_primary` is in the display currency of the row's owner; a row
    another member of a shared workspace created can be stamped in theirs.
    Those are converted at the row's date, with the rates and rounding the
    list footer and the dashboard use, so the rows add up to the totals.
    Only the response objects change; the stored stamp stays the owner's.
    """
    viewer = await viewer_currency(session, primary_currency)
    if not viewer.has_foreign_owners:
        return items
    await viewer.load_stamps(session, (item.user_id for item in items))
    for item in items:
        stamp = await viewer.stamp_currency(session, item.user_id)
        if stamp == viewer.currency:
            continue
        own_amount = (
            normalize_currency_code(item.currency) == viewer.currency
            and item.amount_primary is not None
        )
        if not own_amount:
            # Judged on the stored stamp, in its owner's currency: converting
            # a legacy 1:1 stamp scales it and rewrites `fx_rate_used`, which
            # would hide the warning. A row read as its own amount needs no
            # rate, so it carries no warning.
            _tag_fx_fallback(item, stamp)
        ratio = await viewer.ratio(session, item.user_id, item.date)
        converted = await viewer.convert(
            session, item.user_id, item.amount_primary, item.date,
            currency=item.currency, amount=item.amount,
        )
        if item.reimbursed_part_primary is not None and item.amount_primary:
            # At the rate the row itself is read at.
            item.reimbursed_part_primary = (
                as_stored_amount(
                    item.reimbursed_part_primary
                    * abs(converted / Decimal(str(item.amount_primary)))
                )
                if converted is not None
                else None
            )
        if (
            item.matched_amount_primary is not None
            and item.amount_primary
            and converted is not None
            and not own_amount
        ):
            # At the rate the row itself is read at too, so an excess lands
            # on the card's cents: USD 1.01 read as BRL 4.55 at 4.5.
            item.matched_amount_primary = as_stored_amount(
                Decimal(str(item.matched_amount_primary))
                * abs(converted / Decimal(str(item.amount_primary)))
            )
        else:
            item.matched_amount_primary = await viewer.convert(
                session, item.user_id, item.matched_amount_primary, item.date,
                currency=item.currency, amount=item.matched_amount,
            )
        item.amount_primary = float(converted) if converted is not None else None
        if item.amount_primary is not None and item.amount:
            item.fx_rate_used = float(
                abs(Decimal(str(item.amount_primary)) / Decimal(str(item.amount)))
            )
        elif item.fx_rate_used is not None:
            item.fx_rate_used = float(Decimal(str(item.fx_rate_used)) * ratio)
    return items


async def _read_all_in_viewer_currency(
    session: AsyncSession, ctx: WorkspaceContext, rows
) -> list[TransactionRead]:
    """Rows as the list shows them: stamps in the viewer's currency, then
    tagged, with the holdings a credit pays out for. Every response the
    transaction dialog can open must read like this; it sends
    `amount_primary` back as it got it (#440)."""
    primary_currency = ctx.user.primary_currency
    items = [TransactionRead.model_validate(tx, from_attributes=True) for tx in rows]
    await _attach_asset_links(session, ctx, items)
    viewer = await viewer_currency(session, primary_currency)
    # The warning is judged on each row as it was stored, in its owner's
    # currency: a converted row's rate is rewritten, and a 1.0 it lands on
    # by chance is not the legacy fallback.
    await viewer.load_stamps(session, (item.user_id for item in items))
    converted = {
        item.id for item in items
        if await viewer.stamp_currency(session, item.user_id) != viewer.currency
    }
    for item in items:
        if item.id not in converted:
            _tag_fx_fallback(item, primary_currency)
    return await _in_viewer_currency(session, primary_currency, items)


async def _read_in_viewer_currency(
    session: AsyncSession, ctx: WorkspaceContext, tx
) -> TransactionRead:
    return (await _read_all_in_viewer_currency(session, ctx, [tx]))[0]


class TransactionsSummary(BaseModel):
    """Income / expense / net totals across all rows matching the active
    filters (issue #185). Amounts are in the user's primary currency.
    Floats (not Decimal) so the JSON payload matches `amount_primary`
    and the frontend gets plain numbers.

    `excluded` (issue #242) is the absolute total of everything filtered
    out of income/expense for the same rows — paired transfers,
    `treat_as_transfer` categories (transfers, investments, custom) and
    ignored items — i.e. the complement of `counts_as_pnl()`."""
    income: float
    expense: float
    net: float
    excluded: float
    currency: str


class PaginatedTransactions(BaseModel):
    items: list[TransactionRead]
    total: int
    page: int
    limit: int
    summary: Optional[TransactionsSummary] = None
    # With `collapse_transfers`, `total` counts rows and this the transactions
    # behind them; null otherwise.
    transaction_total: Optional[int] = None


class MarkAllReadResult(BaseModel):
    """How many rows the "mark all as read" action cleared (issue #636)."""

    updated: int


def _merge_id_filters(
    single: Optional[uuid.UUID], many: Optional[List[uuid.UUID]]
) -> Optional[List[uuid.UUID]]:
    """Combine the legacy single-id query param with the new list param."""
    ids: list[uuid.UUID] = []
    if many:
        ids.extend(many)
    if single and single not in ids:
        ids.append(single)
    return ids or None


@router.get("", response_model=PaginatedTransactions)
async def list_transactions(
    account_id: Optional[uuid.UUID] = Query(None),
    account_ids: Optional[List[uuid.UUID]] = Query(None),
    linked_card_ids: Optional[List[uuid.UUID]] = Query(None),
    category_id: Optional[uuid.UUID] = Query(None),
    category_ids: Optional[List[uuid.UUID]] = Query(None),
    payee_id: Optional[uuid.UUID] = Query(None),
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    bill_id: Optional[uuid.UUID] = Query(None, description="Filter by credit-card bill (issue #92); takes precedence over from/to"),
    group_id: Optional[uuid.UUID] = Query(None, description="Filter to transactions split through this group; widens visibility for linked members"),
    unbilled_only: bool = Query(False, description="Cycle-math fallback only: exclude txs already linked to any bill (used for in-progress CC cycles)"),
    statement_view: bool = Query(False, description="Filter credit-card statement-cycle transactions by purchase date, independent of accounting mode"),
    q: Optional[str] = Query(None),
    uncategorized: bool = Query(False),
    shared_as_uncategorized: bool = Query(False, description="With `uncategorized`, also list the viewer's shares of expenses from other workspaces, as the reports count them"),
    type: Optional[str] = Query(None, description="credit|debit, `transfer` for the transfer family, or `income`/`expense` for the total a row counts in: a credit filed in a spending category lists with the expenses (#1177)"),
    status: Optional[str] = Query(None, description="Filter by transaction status (posted|pending)"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500),
    include_opening_balance: bool = Query(
        False,
        description="Include synthetic opening_balance rows in items and `total`; excluded by default so counts and lists omit account-seeding rows unless true",
    ),
    include_running_balance: bool = Query(False, description="Fill running_balance per row (issue #1202): one account, `from` set, include_opening_balance, default order, and no filter beyond a credit card's statement window (`bill_id`/`unbilled_only`); null otherwise"),
    exclude_transfers: bool = Query(False),
    collapse_transfers: bool = Query(False, description="List a linked transfer as one row, the outgoing one, with the incoming leg in `transfer_leg`; `total` and `limit` then count rows. Only when both legs match the filters (#2688)"),
    user_pnl_only: bool = Query(False, description="Return only rows that count toward dashboard/user income/expense totals"),
    workspace_only: bool = Query(False, description="Only rows of this workspace: drop the viewer's shares of group expenses that live in another workspace (queue views, #469)"),
    open_accounts_only: bool = Query(False, description="Drop rows of closed accounts, as the dashboard's categorize counter does (#2172)"),
    exclude_ignored: bool = Query(False, description="Drop rows the user marked ignored, or whose category is ignored"),
    exclude_hidden_from_dashboard: bool = Query(False, description="Drop rows marked hidden from the dashboard (display only; they still count in totals, #2056)"),
    flagged: bool = Query(False, description="Return only rows the user flagged"),
    unpaid_only: bool = Query(False, description="Return only rows not yet marked as paid (issue #15)"),
    flag_due: Optional[FlagDue] = Query(None, description="Flagged rows past their reminder date (overdue) or due within a week (soon)"),
    unread_only: bool = Query(False, description="Only rows nobody has reviewed yet (issue #636)"),
    reimbursement: Optional[ReimbursementFilter] = Query(None, description="Rows by their place in a reimbursement link: `linked` (either side), `anchor` (has reimbursements linked to it), `counterpart` (is a reimbursement of another row) or `unlinked`"),
    tags: Optional[List[str]] = Query(None),
    min_amount: Optional[float] = Query(None, ge=0, description="Filter to transactions with absolute amount >= this value (primary currency)."),
    max_amount: Optional[float] = Query(None, ge=0, description="Filter to transactions with absolute amount <= this value (primary currency)."),
    sort_by: Optional[str] = Query(None, description="Column to sort by (date|amount|description|payee|category|account|type|status|flag_due_date). Default: date desc."),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    accounting_mode: Optional[Literal["cash", "accrual"]] = Query(
        None, description="Overrides the instance's card accounting mode for this read"
    ),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    mode = accounting_mode or await get_credit_card_accounting_mode(session)
    collapsed = transaction_service.CollapsedTransfers() if collapse_transfers else None
    transactions, total, summary = await transaction_service.get_transactions(
        session, ctx.workspace.id, ctx.user_id,
        account_ids=_merge_id_filters(account_id, account_ids),
        linked_card_ids=linked_card_ids,
        category_ids=_merge_id_filters(category_id, category_ids),
        payee_id=payee_id, from_date=from_date, to_date=to_date, page=page, limit=limit,
        include_opening_balance=include_opening_balance, search=q, uncategorized=uncategorized,
        shared_as_uncategorized=shared_as_uncategorized,
        txn_type=type, exclude_transfers=exclude_transfers,
        user_pnl_only=user_pnl_only,
        exclude_ignored=exclude_ignored,
        exclude_hidden_from_dashboard=exclude_hidden_from_dashboard,
        flagged_only=flagged,
        flag_due=flag_due,
        unpaid_only=unpaid_only,
        unread_only=unread_only,
        reimbursement=reimbursement,
        status=status,
        accounting_mode=mode,
        tags=tags,
        bill_id=bill_id,
        group_id=group_id,
        unbilled_only=unbilled_only,
        statement_view=statement_view,
        sort_by=sort_by,
        sort_dir=sort_dir,
        min_amount=min_amount,
        max_amount=max_amount,
        include_summary=True,
        include_running_balance=include_running_balance,
        primary_currency=ctx.user.primary_currency,
        workspace_only=workspace_only,
        open_accounts_only=open_accounts_only,
        collapse_transfers=collapsed,
    )
    primary_currency = ctx.user.primary_currency
    # The nested legs are read along with the rows, in the same queries.
    legs = collapsed.legs if collapsed else {}
    items = await _read_all_in_viewer_currency(session, ctx, [*transactions, *legs.values()])
    await _attach_invoice_links(session, ctx, items)
    await _attach_transfer_counterparts(session, ctx.workspace.id, items)
    items, leg_items = items[: len(transactions)], items[len(transactions) :]
    leg_of = dict(zip(legs, leg_items))
    for item in items:
        item.transfer_leg = leg_of.get(item.id)
    summary_out = (
        TransactionsSummary(**summary, currency=primary_currency)
        if summary is not None
        else None
    )
    return PaginatedTransactions(
        items=items,
        total=total,
        page=page,
        limit=limit,
        summary=summary_out,
        transaction_total=collapsed.transaction_total if collapsed else None,
    )


@router.get("/calendar", response_model=TransactionCalendarResponse)
async def transaction_calendar(
    month: Optional[date] = Query(None),
    account_id: Optional[uuid.UUID] = Query(None),
    account_ids: Optional[List[uuid.UUID]] = Query(None),
    date_basis: Literal["reporting", "bank"] = Query("reporting"),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if month is not None:
        # Refuse before any date math or occurrence walk: a month at the ends
        # of the calendar used to overflow into a 500, and a far future month
        # kept the worker counting for minutes. Compared by year, since the
        # grid ignores the day (#598).
        today = app_today()
        if abs(month.year - today.year) > _MAX_CALENDAR_MONTH_YEARS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"month must be within {_MAX_CALENDAR_MONTH_YEARS} years of today"
                ),
            )
    return await get_transaction_calendar(
        session,
        ctx.workspace.id,
        ctx.user_id,
        month,
        account_ids=_merge_id_filters(account_id, account_ids),
        date_basis=date_basis,
    )


@router.get("/flagged-summary", response_model=FlaggedSummary)
async def get_flagged_summary(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """How many rows are flagged, past their reminder date, or due soon."""
    return await transaction_service.flagged_summary(session, ctx.workspace.id)


@router.get("/description-suggestions", response_model=list[DescriptionSuggestion])
async def description_suggestions(
    q: str = Query("", max_length=100),
    limit: int = Query(8, ge=1, le=20),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Descriptions used before in this workspace that contain ``q``."""
    return await transaction_service.suggest_descriptions(session, ctx.workspace.id, q, limit)


@router.get("/tags", response_model=list[TagCount])
async def list_tags(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Tags in use in what the list shows, most used first, with their counts."""
    return await transaction_service.list_tags(session, ctx.workspace.id, ctx.user_id)


@router.get("/export")
async def export_transactions(
    account_id: Optional[uuid.UUID] = Query(None),
    account_ids: Optional[List[uuid.UUID]] = Query(None),
    linked_card_ids: Optional[List[uuid.UUID]] = Query(None),
    category_id: Optional[uuid.UUID] = Query(None),
    category_ids: Optional[List[uuid.UUID]] = Query(None),
    payee_id: Optional[uuid.UUID] = Query(None),
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    q: Optional[str] = Query(None),
    uncategorized: bool = Query(False),
    type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    exclude_ignored: bool = Query(False, description="Drop rows the user marked ignored, or whose category is ignored"),
    flagged: bool = Query(False, description="Export only rows the user flagged"),
    unpaid_only: bool = Query(False, description="Export only rows not yet marked as paid (issue #15)"),
    flag_due: Optional[FlagDue] = Query(None, description="Flagged rows past their reminder date (overdue) or due within a week (soon)"),
    unread_only: bool = Query(False, description="Export only rows nobody has reviewed yet (issue #636)"),
    reimbursement: Optional[ReimbursementFilter] = Query(None, description="Rows by their place in a reimbursement link: `linked` (either side), `anchor` (has reimbursements linked to it), `counterpart` (is a reimbursement of another row) or `unlinked`"),
    tags: Optional[List[str]] = Query(None),
    transaction_ids: Optional[List[uuid.UUID]] = Query(None, description="If set, exports exactly these rows (scoped to the workspace); other filters are ignored."),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    accounting_mode = await get_credit_card_accounting_mode(session)
    if transaction_ids:
        # Selection-only export: bypass user-facing filters but keep the
        # service-level workspace/visibility scoping intact.
        transactions, _, _ = await transaction_service.get_transactions(
            session, ctx.workspace.id, ctx.user_id,
            skip_pagination=True,
            accounting_mode=accounting_mode,
            transaction_ids=transaction_ids,
        )
    else:
        transactions, _, _ = await transaction_service.get_transactions(
            session, ctx.workspace.id, ctx.user_id,
            account_ids=_merge_id_filters(account_id, account_ids),
            linked_card_ids=linked_card_ids,
            category_ids=_merge_id_filters(category_id, category_ids),
            payee_id=payee_id, from_date=from_date, to_date=to_date,
            search=q, uncategorized=uncategorized, txn_type=type, status=status, skip_pagination=True,
            accounting_mode=accounting_mode,
            exclude_ignored=exclude_ignored,
            flagged_only=flagged,
            flag_due=flag_due,
            unpaid_only=unpaid_only,
            unread_only=unread_only,
            reimbursement=reimbursement,
            tags=tags,
        )

    output = io.StringIO()
    output.write("﻿")  # UTF-8 BOM for Excel
    writer = csv.writer(output)
    writer.writerow(["date", "description", "amount", "type", "currency", "category", "account", "payee", "payee_name", "notes", "status", "source", "amount_primary", "fx_rate_used", "split_group", "split_index", "reporting_date", "reporting_date_override"])
    for tx in transactions:
        # A transaction split across categories leaves one row per part, so
        # a spreadsheet summing `amount` by `category` gets the same figures
        # as the reports. `split_group` (the transaction id) and
        # `split_index` let an import put the parts back together.
        for amount, amount_primary, category, split_group, split_index in csv_export_parts(tx):
            writer.writerow([
                tx.date.isoformat(),
                _csv_safe(tx.description),
                str(amount),
                tx.type,
                tx.currency,
                _csv_safe(category.name if category else ""),
                _csv_safe(tx.account.shown_name if tx.account else ""),
                _csv_safe(tx.payee),
                _csv_safe(getattr(tx, "payee_name", "")),
                _csv_safe(tx.notes),
                tx.status,
                tx.source,
                str(amount_primary) if amount_primary is not None else "",
                str(tx.fx_rate_used) if tx.fx_rate_used is not None else "",
                split_group,
                split_index,
                reporting_date_value(tx, accounting_mode).isoformat(),
                tx.reporting_date_override.isoformat() if tx.reporting_date_override else "",
            ])

    output.seek(0)
    today = app_today().isoformat()
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="transactions-{today}.csv"'},
    )


@router.patch("/bulk-categorize")
async def bulk_categorize(
    data: BulkCategorizeRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # Counted before the update: split rows are left alone, and the client
    # says how many, whatever page it is showing by the time this returns.
    skipped_split = await transaction_service.count_split_rows(
        session, ctx.workspace.id, data.transaction_ids
    )
    try:
        count = await transaction_service.bulk_update_category(
            session, ctx.workspace.id, data.transaction_ids, data.category_id
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {"updated": count, "skipped_split": skipped_split}


@router.patch("/bulk-add-tags")
async def bulk_add_tags(
    data: BulkTagsRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    count = await transaction_service.bulk_add_tags(
        session, ctx.workspace.id, data.transaction_ids, data.tags
    )
    return {"updated": count}


@router.patch("/bulk-flag")
async def bulk_flag(
    data: BulkFlagRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    count = await transaction_service.bulk_set_flag(
        session, ctx.workspace.id, data.transaction_ids, data.is_flagged, data.flag_due_date
    )
    return {"updated": count}


@router.patch("/bulk-remove-tags")
async def bulk_remove_tags(
    data: BulkTagsRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    count = await transaction_service.bulk_remove_tags(
        session, ctx.workspace.id, data.transaction_ids, data.tags
    )
    return {"updated": count}


@router.patch("/bulk-add-to-group")
async def bulk_add_to_group(
    data: BulkAddToGroupRequest,
    # It writes split rows into a group, so it is part of split_groups even
    # though it sits on the transactions router.
    ctx: WorkspaceContext = Depends(require_module_write(ModuleId.SPLIT_GROUPS)),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await transaction_service.bulk_add_to_group(
            session,
            ctx.workspace.id,
            ctx.user_id,
            data.transaction_ids,
            data.group_id,
            share_type=data.share_type,
            member_splits=data.member_splits,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/transfer", response_model=TransferRead, status_code=status.HTTP_201_CREATED)
async def create_transfer(
    data: TransferCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        debit_tx, credit_tx = await transaction_service.create_transfer(
            session, ctx.workspace.id, ctx.user_id, data
        )
        debit_full = await transaction_service.get_transaction(session, debit_tx.id, ctx.workspace.id)
        credit_full = await transaction_service.get_transaction(session, credit_tx.id, ctx.workspace.id)

        if debit_tx.transfer_pair_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="transfer_pair cannot be null")

        return TransferRead(
            debit=await _read_in_viewer_currency(session, ctx, debit_full),
            credit=await _read_in_viewer_currency(session, ctx, credit_full),
            transfer_pair_id=debit_tx.transfer_pair_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/link-transfer", response_model=TransferRead)
async def link_transfer(
    data: LinkTransferRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Link two existing transactions as an inter-account transfer pair."""
    try:
        debit_tx, credit_tx = await transaction_service.link_existing_as_transfer(
            session, ctx.workspace.id, data.transaction_ids
        )
        debit_full = await transaction_service.get_transaction(session, debit_tx.id, ctx.workspace.id)
        credit_full = await transaction_service.get_transaction(session, credit_tx.id, ctx.workspace.id)

        if debit_tx.transfer_pair_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="transfer_pair cannot be null")

        return TransferRead(
            debit=await _read_in_viewer_currency(session, ctx, debit_full),
            credit=await _read_in_viewer_currency(session, ctx, credit_full),
            transfer_pair_id=debit_tx.transfer_pair_id,
        )
    except IncomeLinkError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail(ctx.token_grants("assets:read"))
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/{transaction_id}/create-counterpart", response_model=TransferRead, status_code=status.HTTP_201_CREATED)
async def create_counterpart(
    transaction_id: uuid.UUID,
    data: CreateCounterpartRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Mark a transaction as a transfer by auto-creating its counterpart in
    another (typically manual) account."""
    try:
        debit_tx, credit_tx = await transaction_service.create_transfer_counterpart(
            session, ctx.workspace.id, ctx.user_id, transaction_id, data.to_account_id
        )
        debit_full = await transaction_service.get_transaction(session, debit_tx.id, ctx.workspace.id)
        credit_full = await transaction_service.get_transaction(session, credit_tx.id, ctx.workspace.id)

        if debit_tx.transfer_pair_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="transfer_pair cannot be null")

        return TransferRead(
            debit=await _read_in_viewer_currency(session, ctx, debit_full),
            credit=await _read_in_viewer_currency(session, ctx, credit_full),
            transfer_pair_id=debit_tx.transfer_pair_id,
        )
    except IncomeLinkError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail(ctx.token_grants("assets:read"))
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/{transaction_id}/transfer-candidates", response_model=list[TransactionRead])
async def get_transfer_candidates(
    transaction_id: uuid.UUID,
    limit: int = Query(10, ge=1, le=50),
    window_days: int = Query(30, ge=1, le=365),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Return ranked candidate transactions to link as a transfer counterpart."""
    anchor = await transaction_service.get_transaction(session, transaction_id, ctx.workspace.id)
    if not anchor:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    candidates = await transaction_service.get_transfer_candidates(
        session, ctx.workspace.id, transaction_id, limit=limit, window_days=window_days
    )
    return await _read_all_in_viewer_currency(session, ctx, candidates)


@router.get("/{transaction_id}/transfer-pair", response_model=Optional[TransactionRead])
async def get_transfer_pair(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Return the counterpart leg of a transfer, or null when not linked."""
    anchor = await transaction_service.get_transaction(session, transaction_id, ctx.workspace.id)
    if not anchor:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    pair = await transaction_service.get_transfer_pair(
        session, ctx.workspace.id, transaction_id
    )
    if not pair:
        return None
    return await _read_in_viewer_currency(session, ctx, pair)


@router.get("/{transaction_id}", response_model=TransactionRead)
async def get_transaction(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    transaction = await transaction_service.get_transaction(session, transaction_id, ctx.workspace.id)
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.post("/installments", response_model=list[TransactionRead], status_code=status.HTTP_201_CREATED)
async def create_installment_series(
    data: InstallmentSeriesCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Create a manual installment series: repeats the base transaction
    N times, each parcel carrying the shared installment fingerprint."""
    try:
        created = await transaction_service.create_installment_series(
            session, ctx.workspace.id, ctx.user_id, data
        )
    except UnsupportedCurrency as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return await _read_all_in_viewer_currency(session, ctx, created)


@router.post("", response_model=TransactionRead, status_code=status.HTTP_201_CREATED)
async def create_transaction(
    data: TransactionCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        transaction = await transaction_service.create_transaction(
            session, ctx.workspace.id, ctx.user_id, data
        )
        full_tx = await transaction_service.get_transaction(session, transaction.id, ctx.workspace.id)
        return await _read_in_viewer_currency(session, ctx, full_tx)
    except (MoneyOutOfRange, UnsupportedCurrency) as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.patch("/{transaction_id}", response_model=TransactionRead)
async def update_transaction(
    transaction_id: uuid.UUID,
    data: TransactionUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        transaction = await transaction_service.update_transaction(
            session, transaction_id, ctx.workspace.id, ctx.user_id, data
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except (MoneyOutOfRange, UnsupportedCurrency) as e:
        raise HTTPException(status_code=422, detail=str(e))
    except IncomeLinkError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail(ctx.token_grants("assets:read"))
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    transaction = await transaction_service.get_transaction(session, transaction.id, ctx.workspace.id)
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.patch("/{transaction_id}/ignore", response_model=TransactionRead)
async def toggle_ignore_transaction(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        transaction = await transaction_service.toggle_ignore_transaction(
            session, transaction_id, ctx.workspace.id
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.patch("/{transaction_id}/read", response_model=TransactionRead)
async def mark_transaction_read(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Clear the "new" marker of one transaction (issue #636). Idempotent."""
    transaction = await transaction_service.mark_transaction_read(
        session, transaction_id, ctx.workspace.id
    )
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.patch("/{transaction_id}/unread", response_model=TransactionRead)
async def mark_transaction_unread(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Put the "new" marker back on one transaction (issue #2039). Idempotent."""
    transaction = await transaction_service.mark_transaction_unread(
        session, transaction_id, ctx.workspace.id
    )
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.post("/read-all", response_model=MarkAllReadResult)
async def mark_all_transactions_read(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Mark every unread transaction of the workspace as read (issue #636)."""
    updated = await transaction_service.mark_all_transactions_read(
        session, ctx.workspace.id
    )
    return MarkAllReadResult(updated=updated)


@router.post("/{transaction_id}/post-today", response_model=TransactionRead)
async def post_transaction_today(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """One-click "it cleared today" for a pending transaction.

    Marks a manual transaction as posted and stamps today's calendar date,
    resolved in the workspace's timezone. Synchronized rows reject the action
    because their date remains provider-owned.
    """
    try:
        transaction = await transaction_service.post_transaction_today(
            session, transaction_id, ctx.workspace.id
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.patch("/{transaction_id}/unlink-recurring", response_model=TransactionRead)
async def unlink_recurring_transaction(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    transaction = await transaction_service.unlink_recurring_transaction(
        session, transaction_id, ctx.workspace.id
    )
    if not transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transaction not found or not linked to a recurring bill",
        )
    return await _read_in_viewer_currency(session, ctx, transaction)


@router.delete("/{transaction_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_transaction(
    transaction_id: uuid.UUID,
    apply_to: str = Query("this", pattern="^(this|future|all)$", description="Installment-series scope: this row only (default), this + later installments, or the whole series. Ignored for non-installment transactions."),
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        deleted = await transaction_service.delete_transaction(
            session, transaction_id, ctx.workspace.id, apply_to
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")


@router.post("/bulk-delete", status_code=status.HTTP_200_OK)
async def bulk_delete_transactions(
    data: TransactionBulkDeleteRequest,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        deleted_count = await transaction_service.bulk_delete_transactions(
            session, ctx.workspace.id, data.transaction_ids
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {"deleted": deleted_count}
