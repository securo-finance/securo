import uuid
from datetime import date, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, select, func, case, extract, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import row_security
from app.core.app_clock import app_timezone, app_today
from app.core.config import get_settings
from app.core.currency import same_currency
from app.core.money import as_stored_amount
from app.core.shared_scope import in_bound_workspace
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.models.category import Category
from app.models.recurring_transaction import RecurringTransaction
from app.schemas.dashboard import DashboardSummary, SpendingByCategory, MonthlyTrend, ProjectedCategoryLine, ProjectedTransaction, DailyBalance, DailyBaseline, BalanceHistory
from app.services._query_filters import (
    account_totals_aggregate_first,
    account_counts_in_reports,
    counts_as_user_pnl,
    line_amount,
    line_amount_primary,
    line_category_id,
    line_primary_or_amount,
    user_pnl_parts,
    income_amount,
    money_back_amount,
    is_money_back,
    pnl_direction,
    money_back_ids,
    split_by_direction,
    user_pnl_directions,
    with_category_lines,
    forecast_owner_share_fractions,
    owner_split_offset_by_category,
    owner_split_offset_pnl,
    owner_split_offset_pnl_parts,
    reporting_date_col,
    reporting_date_value,
    resolve_viewer_category_map,
    signed_amount_expr,
    viewer_shared_pnl,
    viewer_shared_spending_by_category,
)
from app.services import financial_month, invoice_forecast_service
from app.services.financial_month import FinancialMonthRule
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.credit_card_service import compute_effective_date
from app.services.recurring_transaction_service import (
    MAX_EFFECTIVE_SHIFT_DAYS,
    get_occurrences_in_range,
    occurrence_rules,
)
from app.services.asset_service import get_asset_values_at
from app.services.fx_rate_service import RateBook, _resolve_rate, convert
from app.services.loan_schedule import add_months
from app.services.viewer_currency import viewer_currency
from app.models.user import User

# Name of the spending bucket with no category. The web app shows its own
# translated label for it (the row with no category_id); this is only what
# other API callers read.
UNCATEGORIZED_NAME = "Uncategorized"

BASELINE_MONTHS = 12
BASELINE_MIN_MONTHS = 3
_TAIL_ANCHOR = 27


def _month_range(month: date) -> tuple[date, date]:
    """Return (month_start, month_end) for a given date."""
    month_start = month.replace(day=1)
    if month.month == 12:
        month_end = month.replace(year=month.year + 1, month=1, day=1)
    else:
        month_end = month.replace(month=month.month + 1, day=1)
    return month_start, month_end


def _span(rule: FinancialMonthRule, day: date) -> tuple[date, date]:
    """(start, end exclusive) of the financial month containing `day`."""
    month = financial_month.month_of(rule, day)
    return month.start, month.end + timedelta(days=1)


async def _materialized_recurring_occurrences(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    recurring_ids: set[uuid.UUID],
    range_start: date,
    range_end: date,
) -> set[tuple[uuid.UUID, date]]:
    """Return linked recurring occurrences already represented by real rows."""
    if not recurring_ids:
        return set()

    result = await session.execute(
        select(Transaction.recurring_transaction_id, Transaction.date).where(
            Transaction.workspace_id == workspace_id,
            Transaction.recurring_transaction_id.in_(recurring_ids),
            Transaction.date >= range_start,
            Transaction.date < range_end,
        )
    )
    return {
        (recurring_id, transaction_date)
        for recurring_id, transaction_date in result.all()
        if recurring_id is not None
    }


# A card purchase is due at most a month after it (the next close) plus
# another month (the due day after that close).
_MAX_BILL_LAG = timedelta(days=62)


async def _card_cycles(
    session: AsyncSession, workspace_id: uuid.UUID, account_ids: set[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """Close and due day of each credit card in ``account_ids`` that has both.

    Only cards reachable from ``workspace_id``: sync can move a card to
    another workspace while its rule stays here, and that workspace's billing
    setup must not date this one's projections. Such a rule keeps its own date.
    """
    if not account_ids:
        return {}
    result = await session.execute(
        select(Account.id, Account.statement_close_day, Account.payment_due_day)
        .outerjoin(BankConnection)
        .where(
            Account.id.in_(account_ids),
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
            Account.type == "credit_card",
            Account.statement_close_day.is_not(None),
            Account.payment_due_day.is_not(None),
        )
    )
    return {account_id: (close, due) for account_id, close, due in result.all()}


def _dated_occurrences(
    rec: RecurringTransaction,
    range_start: date,
    range_end: date,
    card_cycle: Optional[tuple[int, int]] = None,
) -> list[tuple[date, date]]:
    """Occurrences of ``rec`` reported in ``[range_start, range_end)``.

    Each one is ``(occurrence date, reporting date)``. With a card cycle the
    reporting date is the due date of the bill the purchase falls on, the
    same date ``compute_effective_date`` gives the row once it exists, so a
    purchase before the range can land in it and one inside can leave it.
    """
    occurrences = get_occurrences_in_range(
        start=rec.next_occurrence,
        frequency=rec.frequency,
        end_date=rec.end_date,
        range_start=range_start - _MAX_BILL_LAG if card_cycle else range_start,
        range_end=range_end,
        intended_day=rec.day_of_month or rec.start_date.day,
        **occurrence_rules(rec),
    )
    if card_cycle is None:
        return [(occ_date, occ_date) for occ_date in occurrences]
    dated = [(occ_date, compute_effective_date(occ_date, *card_cycle)) for occ_date in occurrences]
    return [(occ_date, due) for occ_date, due in dated if range_start <= due < range_end]


async def _get_recurring_projections(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    month_start: date,
    month_end: date,
    account_ids: Optional[list[uuid.UUID]] = None,
    *,
    include_transfer_like: bool = False,
    accounting_mode: str = "cash",
) -> list[dict]:
    """Compute virtual recurring transaction projections for a month.
    Pure read — no DB writes. Returns list of dicts with category_id, amount, type, currency.

    When ``account_ids`` is given (Collection filter), only recurring rules on
    those accounts are projected. Empty list → no projections.

    Transfer-like categories are excluded by default because most callers use
    these rows for P&L, budgets, reports, or spending. Balance projections can
    opt in because transfers and investment applications still move cash in
    the affected account. Ignored categories never participate.

    ``accounting_mode`` is for the P&L callers: in ``"accrual"`` a rule on a
    credit card is reported on its bill's due date, like the real rows those
    callers sum (#1379). Balance callers keep the default, the day the card's
    balance moves."""
    if account_ids is not None and len(account_ids) == 0:
        return []
    filters = [
        RecurringTransaction.workspace_id == workspace_id,
        RecurringTransaction.is_active == True,
        RecurringTransaction.start_date < month_end + timedelta(days=MAX_EFFECTIVE_SHIFT_DAYS),
        or_(
            RecurringTransaction.category_id.is_(None),
            Category.is_ignored.is_not(True),
        ),
    ]
    if not include_transfer_like:
        filters.append(or_(
            RecurringTransaction.category_id.is_(None),
            Category.treat_as_transfer.is_not(True),
        ))
    stmt = (
        select(RecurringTransaction)
        .outerjoin(Category, RecurringTransaction.category_id == Category.id)
        .outerjoin(Account, RecurringTransaction.account_id == Account.id)
        .where(
            *filters,
            # Unassigned rules still project; selection below overrides only
            # the totals preference, not workspace membership.
            *([or_(Account.id.is_(None), Account.exclude_from_reports == False)]
              if account_ids is None else []),
        )
    )
    if account_ids:
        stmt = stmt.where(RecurringTransaction.account_id.in_(account_ids))
    result = await session.execute(stmt)
    recurring_list = list(result.scalars().all())
    card_cycles = (
        await _card_cycles(
            session, workspace_id, {rec.account_id for rec in recurring_list if rec.account_id}
        )
        if accounting_mode == "accrual"
        else {}
    )

    # A recurrence may already have been materialized without its nominal
    # pointer being advanced yet (for example by generate-ahead workflows).
    # Suppress the matching virtual row so clients never render or total the
    # same occurrence twice.
    materialized_occurrences = await _materialized_recurring_occurrences(
        session,
        workspace_id,
        {rec.id for rec in recurring_list},
        month_start - _MAX_BILL_LAG if card_cycles else month_start,
        month_end,
    )

    projections = []
    for rec in recurring_list:
        # Compute occurrences from the nominal pointer; linked rows are
        # filtered explicitly below because the pointer can lag materialization.
        occurrences = _dated_occurrences(
            rec, month_start, month_end, card_cycles.get(rec.account_id)
        )
        # A split template projects one row per part, in its own category,
        # so totals by category read the parts; every other total adds the
        # parts back up to the template amount.
        parts = (
            [
                (line.category_id, float(line.amount))
                for line in rec.category_lines
                if not (line.category and line.category.is_ignored)
                and (include_transfer_like or not (line.category and line.category.treat_as_transfer))
            ]
            if rec.has_category_lines and rec.category_lines
            else [(rec.category_id, float(rec.amount))]
        )
        for occ_date, report_date in occurrences:
            if (rec.id, occ_date) in materialized_occurrences:
                continue
            for part_category_id, part_amount in parts:
                projections.append({
                    "account_id": rec.account_id,
                    "category_id": part_category_id,
                    "amount": part_amount,
                    "type": rec.type,
                    "currency": rec.currency,
                    "date": report_date,
                })
    return projections


async def _get_forecast_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    range_start: date,
    range_end: date,
    account_ids: Optional[list[uuid.UUID]] = None,
    range_date_col=None,
    future_date_col=None,
    where=(),
    *,
    for_calendar_display: bool = False,
) -> list[Transaction]:
    """Return real rows that belong to the forecast, not the current balance.

    A pending row is forecast regardless of its date. A posted row dated after
    today is also forecast: this is how future installments and generate-ahead
    recurring rows follow the same rule as bank pending rows without needing a
    source-specific branch at every consumer.

    ``range_date_col`` controls period attribution. ``future_date_col`` may
    keep actual-versus-forecast classification on the movement date when those
    timelines differ. ``where`` narrows the rows in the query, before they are
    loaded.
    """
    if account_ids is not None and len(account_ids) == 0:
        return []

    today = app_today()
    bucket_date = range_date_col if range_date_col is not None else Transaction.date
    future_date = future_date_col if future_date_col is not None else bucket_date
    stmt = (
        select(Transaction)
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Account.is_closed == False,
            bucket_date >= range_start,
            bucket_date < range_end,
            Transaction.source != "opening_balance",
            or_(
                Transaction.status == "pending",
                future_date > today,
            ),
            *where,
        )
        .options(
            selectinload(Transaction.account),
            selectinload(Transaction.category),
            # `split_by_direction` tells a group split from a reimbursement.
            selectinload(Transaction.splits),
        )
        .order_by(Transaction.date.asc(), Transaction.created_at.asc())
    )
    if account_ids is not None:
        stmt = stmt.where(Transaction.account_id.in_(account_ids))
    elif not for_calendar_display:
        stmt = stmt.where(Account.exclude_from_reports.is_(False))
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _sum_to_primary(
    session: AsyncSession,
    buckets: dict[str, float],
    primary_currency: str,
    target_date: Optional[date],
    rates: Optional[dict[str, Optional[Decimal]]] = None,
) -> tuple[float, bool]:
    """Sum per-currency buckets in the primary currency, real rates only.

    A bucket without a real rate is kept at its native amount (1:1) and the
    returned flag reports the estimate, so the UI can surface it instead of
    a foreign balance passing as converted (issue #1165, same rule as the
    account list in app/api/accounts.py).

    ``rates`` keeps each currency's resolved rate (or its absence) for the
    other sums of the same read, at the same ``target_date``.
    """
    rates = {} if rates is None else rates
    total = 0.0
    fx_fallback = False
    for currency, amount in buckets.items():
        if currency == primary_currency:
            total += float(amount)
            continue
        if not amount:
            # Zero is zero in any currency: no rate needed, nothing estimated.
            continue
        if currency not in rates:
            rates[currency] = await _resolve_rate(
                session, currency, primary_currency, target_date
            )
        rate = rates[currency]
        if rate is None:
            fx_fallback = True
            total += float(amount)
            continue
        total += float(as_stored_amount(Decimal(str(amount)) * rate))
    return total, fx_fallback


def pending_categorization_filters(
    workspace_id: uuid.UUID, account_ids: Optional[list[uuid.UUID]] = None,
) -> list:
    """The rows waiting for a category, as the dashboard's counter counts
    them: uncategorized rows that count toward the user's P/L, not opening
    balances, not rows split across categories and not rows of a closed
    account (#2172)."""
    return [
        Transaction.workspace_id == workspace_id,
        Transaction.account_id.not_in(select(Account.id).where(Account.is_closed.is_(True))),
        Transaction.category_id.is_(None),
        Transaction.has_category_lines.is_(False),
        Transaction.source != "opening_balance",
        counts_as_user_pnl(Transaction.category_id, account_ids),
    ]


async def count_pending_categorization(session: AsyncSession, workspace_id: uuid.UUID) -> int:
    """How many rows wait for a category: the dashboard's number, without
    the rest of the summary."""
    count = await session.scalar(
        select(func.count()).select_from(Transaction).where(*pending_categorization_filters(workspace_id))
    )
    return int(count or 0)


async def get_summary(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    balance_date: Optional[date] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    asset_group_ids: Optional[list[uuid.UUID]] = None,
    accounting_mode: Optional[str] = None,
) -> DashboardSummary:
    today = app_today()
    month_start, month_end = await financial_month.month_range(
        session, workspace_id, month or None, today
    )

    # Collection filter (issue #105): show the *raw* P&L/balances of the
    # collection's accounts, plus the assets in its wallets (asset_group_ids);
    # group-split redistribution and cross-group shares are gated off so the
    # filtered numbers stay self-consistent. A wallet-only collection (wallets
    # but no accounts) still filters — coerce accounts to empty.
    if asset_group_ids is not None and account_ids is None:
        account_ids = []
    filtered = account_ids is not None
    acct_filter = [Transaction.account_id.in_(account_ids)] if filtered else []

    # Reporting mode is a global app setting (admin-controlled). When "accrual",
    # aggregation queries bucket credit card transactions by the bill's due
    # date (effective_date) instead of the purchase date — gives a true
    # cash-flow view. A caller can ask for the other mode for this read only.
    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency
    accounting_mode = accounting_mode or await get_credit_card_accounting_mode(session)
    report_date = reporting_date_col(accounting_mode)

    # Compute the effective cutoff date for balance calculation
    if balance_date:
        cutoff = balance_date
    elif month_end <= today:
        # Past month: last day of that month
        cutoff = month_end - timedelta(days=1)
    else:
        # Current or future month: today
        cutoff = today

    # ``total_balance`` is deliberately current/posted-only. Forecast rows are
    # accumulated separately so a future installment or pending bank row never
    # silently changes the number labelled as the current balance.
    # Net worth, cash and investment accounts read the same accounts at the
    # same cutoff, so they are summed in one pass (issue #697). Cash vs
    # investment *accounts* (issue #959) are typed so the UI never labels
    # brokerage cash as "available"; net worth still includes both + assets.
    open_accounts = await _get_open_accounts(
        session, workspace_id, account_ids, closed_after=cutoff
    )
    balances = await _balances_by_currency_for_types(
        session, workspace_id, cutoff, account_ids,
        {
            "total": None,
            "cash": _CASH_ACCOUNT_TYPES,
            "investment": _INVESTMENT_ACCOUNT_TYPES,
        },
        open_on_cutoff=True,
        accounts=open_accounts,
    )
    total_balance = balances["total"]
    projected_balance = dict(total_balance)

    # For current/future months, project the balance by adding recurring
    # projections and real forecast rows from cutoff+1 through month_end.
    # A month that has already elapsed has no forecast: `cutoff` is its own
    # last day there, so `month_end > cutoff` alone would still let the whole
    # pending backlog land on a month that is already history.
    if month_end > cutoff and month_end > today:
        projection_start = cutoff + timedelta(days=1)
        # A card's provider balance already holds its future installments.
        # The projection moves them out of the start and applies each one on
        # its own date below, so none is counted twice and the month shows
        # only the installments it bills.
        for currency, unbilled in (await _unbilled_installments_by_currency(
            session,
            [a for a in open_accounts if _open_on(a, cutoff) and not a.is_closed],
            cutoff,
        )).items():
            projected_balance[currency] = projected_balance.get(currency, 0.0) - unbilled
        balance_projections = await _get_recurring_projections(
            session,
            workspace_id,
            projection_start,
            month_end,
            account_ids,
            include_transfer_like=True,
        )
        for proj in balance_projections:
            signed = proj["amount"] if proj["type"] == "credit" else -proj["amount"]
            projected_balance[proj["currency"]] = projected_balance.get(proj["currency"], 0.0) + signed

        # Pending rows are forecast regardless of their transaction date. A
        # future-month dashboard still needs to carry an old/stale pending row
        # into the projected balance, so do not narrow this query to the
        # selected month's start.
        balance_forecast_start = date.min
        balance_forecast_transactions = await _get_forecast_transactions(
            session, workspace_id, balance_forecast_start, month_end, account_ids
        )
        for tx in balance_forecast_transactions:
            if tx.is_ignored or (tx.category and tx.category.is_ignored):
                continue
            # A connected provider is authoritative for today's current
            # number. If it exposes a pending row dated today or earlier, do
            # not add that same row again to the projected walk. A recurring
            # placeholder is the exception: we generated it from a schedule, so
            # it is missing from that number and still has to be applied.
            if (
                tx.account
                and tx.account.connection_id
                and tx.status == "pending"
                and tx.date <= today
                and tx.source != "recurring"
            ):
                continue
            account_currency = tx.account.currency if tx.account else tx.currency
            projected_balance[account_currency] = (
                projected_balance.get(account_currency, 0.0)
                + _signed_transaction_amount(tx)
            )

        # Money promised but not yet moved. An invoice is a claim rather
        # than a movement, so it never entered here for free, and adding
        # it before matching existed would have counted the same money
        # twice: the open invoice and the pending bank credit that pays
        # it. Only the *unallocated* balance is carried, so the moment a
        # payment is linked the claim shrinks and the transaction above
        # carries the forecast alone.
        #
        # Filtered by account? No. A claim has no account until it is
        # paid, so narrowing the dashboard to one account cannot include
        # it without inventing where the money will land.
        # `is None`, not falsy: a collection holding only wallets narrows
        # the report to an empty set of bank accounts, and an empty list
        # means filtered to nothing rather than not filtered at all.
        if account_ids is None:
            for claim in await invoice_forecast_service.claims_in_range(
                session, workspace_id, projection_start, month_end
            ):
                projected_balance[claim.currency] = (
                    projected_balance.get(claim.currency, 0.0) + float(claim.signed)
                )

    # Monthly income and expenses — exclude opening_balance so initial deposits
    # don't inflate the month's income figure. counts_as_user_pnl() skips
    # paired transfers, transfer-like categories AND settlement movements
    # (whose offset is already in the owner's share, see share-only model).
    # Only posted (settled) transactions count in the actual period totals;
    # pending and future rows are layered into the forecast fields below.
    monthly_result = await session.execute(
        with_category_lines(
            select(
                func.sum(income_amount(line_category_id(), line_amount())),
                func.sum(case((Transaction.type == "debit", line_amount()), else_=0)),
                func.sum(money_back_amount(line_category_id(), line_amount())),
            ).select_from(Transaction)
        )
        .where(
            Transaction.workspace_id == workspace_id,
            report_date >= month_start,
            report_date < month_end,
            report_date <= today,
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            counts_as_user_pnl(line_category_id(), account_ids),
            *acct_filter,
        )
    )
    monthly_row = monthly_result.one()
    monthly_income = float(monthly_row[0] or 0)
    # Money back on spending (#1177) comes off the expenses.
    monthly_expenses = float(monthly_row[1] or 0) - abs(float(monthly_row[2] or 0))

    shared_income = shared_expenses = 0.0
    if not filtered:
        # Subtract non-owner shares of the user's own split txs — they paid
        # for the others, so those amounts aren't their actual cost.
        own_offset_inc, own_offset_exp = await owner_split_offset_pnl(
            session,
            user_id,
            month_start,
            month_end,
            use_effective_date=accounting_mode == "accrual",
            workspace_id=workspace_id,
        )
        monthly_income -= own_offset_inc
        monthly_expenses -= own_offset_exp

        # Add the viewer's share from group splits where they're a linked
        # member but not the owner. Their concert ticket paid by a friend
        # is a real expense in their P/L picture.
        shared_income, shared_expenses = await viewer_shared_pnl(
            session, user_id, month_start, month_end,
            use_effective_date=accounting_mode == "accrual",
            exclude_workspace_id=workspace_id,
        )
        monthly_income += shared_income
        monthly_expenses += shared_expenses

    # Keep actual and forecast totals separate. Pending rows, future-dated
    # installments and generate-ahead rows belong only to the projected view.
    real_monthly_income = monthly_income
    real_monthly_expenses = monthly_expenses
    projected_monthly_income = real_monthly_income
    projected_monthly_expenses = real_monthly_expenses

    # Add virtual recurring projections
    projections = await _get_recurring_projections(
        session, workspace_id, month_start, month_end, account_ids,
        accounting_mode=accounting_mode,
    )
    forecast_transactions = await _get_forecast_transactions(
        session, workspace_id, month_start, month_end, account_ids,
        range_date_col=report_date,
    )
    # Same share-only rule as the posted totals above, and gated the same way.
    # The primary totals multiply a share into the row read in the viewer's
    # currency, so their fractions read the stamps in it. The native loop
    # below multiplies into the row's own amount and keeps the owner's.
    forecast_fractions = (
        {} if filtered
        else await forecast_owner_share_fractions(
            session, user_id, forecast_transactions, primary_currency=primary_currency
        )
    )
    native_forecast_fractions = (
        {} if filtered
        else await forecast_owner_share_fractions(session, user_id, forecast_transactions)
    )
    money_back = await money_back_ids(
        session, [proj.get("category_id") for proj in projections if proj["type"] == "credit"]
    )
    for proj in projections:
        if proj["type"] != "credit":
            projected_monthly_expenses += proj["amount"]
        elif proj.get("category_id") in money_back:
            projected_monthly_expenses -= proj["amount"]
        else:
            projected_monthly_income += proj["amount"]
    for tx in forecast_transactions:
        income_share, expense_share = user_pnl_directions(tx)
        if not income_share and not expense_share:
            continue
        income, expense = split_by_direction(
            tx, tx.amount, native_forecast_fractions.get(tx.id, Decimal("1"))
        )
        projected_monthly_income += float(income)
        projected_monthly_expenses += float(expense)

    # Account count — the active collection's accounts when filtered, else all
    # accounts in this workspace (manual + bank-connected).
    if filtered:
        accounts_count = len(account_ids)
    else:
        accounts_count = await session.scalar(
            select(func.count())
            .select_from(Account)
            .where(Account.workspace_id == workspace_id)
        ) or 0

    viewer = await viewer_currency(session, primary_currency)

    # Pending categorization: uncategorized rows that count toward the
    # user's P/L. That is the same filter the uncategorized list behind the
    # counter uses (user_pnl_only), so ignored rows, rows excluded from P/L,
    # transfer pairs and settlement movements stay out of both. Opening
    # balances are left out too, and so are rows split across categories:
    # they have no category of their own but every part has one. Closed
    # accounts are not something to act on, so their rows stay out of both
    # as well: the list asks for them with `open_accounts_only` (#2172).
    pending_cat_filters = pending_categorization_filters(workspace_id, account_ids)
    # The rows are in different currencies, so the total is read in the
    # viewer's display currency (#462) through the same expression the rest
    # of the app totals a row's value with: its primary stamp, converted at
    # the row's date when another owner stamped it. Reading the stamp even
    # for a row already in the viewer's currency is what keeps a typed
    # conversion (ADR 0031) on the figure the user typed instead of the
    # account charge (#467). A row with no stamp counts its own amount when
    # it is already in the viewer's currency, and counts nothing when it is
    # foreign, as the drill-down skips it instead of taking another
    # currency's figure as theirs. The codes are compared upper-cased, like
    # `amount_in_account_currency`: imports store whatever case they got.
    pending_amount = func.abs(
        func.coalesce(
            viewer.amount(),
            case(
                (
                    func.upper(Transaction.currency) == viewer.currency.upper(),
                    Transaction.amount,
                ),
            ),
        )
    )
    pending_categorization_result = await session.execute(
        select(
            func.count(),
            func.coalesce(func.sum(pending_amount), 0),
        )
        .select_from(Transaction)
        .where(*pending_cat_filters)
    )
    pending_categorization, pending_categorization_amount = (
        pending_categorization_result.one()
    )
    pending_categorization_amount = abs(float(pending_categorization_amount or 0))

    # Asset values — use cutoff so past months show historical values. Under a
    # collection filter, include only assets in the collection's wallets
    # (asset_group_ids); a collection with no wallets → no assets.
    assets_value, assets_value_primary = await get_asset_values_at(
        session, workspace_id, as_of_date=cutoff, primary_currency=primary_currency,
        by_workspace=True,
        group_ids=(asset_group_ids or []) if filtered else None,
    )

    cash_balance = balances["cash"]
    investment_accounts = balances["investment"]

    # Add asset values to total balance
    for currency, amount in assets_value.items():
        total_balance[currency] = total_balance.get(currency, 0.0) + amount
        projected_balance[currency] = projected_balance.get(currency, 0.0) + amount

    # Convert totals to primary currency. A currency bucket without a real
    # rate stays at its native amount and sets the flag, so the estimate is
    # visible instead of foreign money passing as converted (issue #1165).
    cutoff_rates: dict[str, Optional[Decimal]] = {}
    total_balance_primary, fx_fallback = await _sum_to_primary(
        session, total_balance, primary_currency, cutoff, cutoff_rates
    )
    projected_balance_primary, projected_fx_fallback = await _sum_to_primary(
        session, projected_balance, primary_currency, cutoff, cutoff_rates
    )
    cash_balance_primary, cash_fx_fallback = await _sum_to_primary(
        session, cash_balance, primary_currency, cutoff, cutoff_rates
    )
    investment_accounts_primary, investment_fx_fallback = await _sum_to_primary(
        session, investment_accounts, primary_currency, cutoff, cutoff_rates
    )
    fx_fallback = (
        fx_fallback
        or projected_fx_fallback
        or cash_fx_fallback
        or investment_fx_fallback
    )

    # Convert income/expenses to primary currency using amount_primary when available
    # Use real-only totals (without projections) to avoid double-counting;
    # projections are added separately below via convert(). Other people's
    # shares come off them: their converted amounts are added once, below.
    monthly_income_primary = real_monthly_income - shared_income
    monthly_expenses_primary = real_monthly_expenses - shared_expenses

    # Use amount_primary sums for more accurate multi-currency income/expenses.
    # Same posted-only rule as the native-currency totals above. Another
    # member's stamp is in their currency, so it is read in the viewer's.
    primary_result = await session.execute(
        with_category_lines(
            select(
                func.sum(income_amount(line_category_id(), line_amount_primary(viewer))),
                func.sum(case((Transaction.type == "debit", line_amount_primary(viewer)), else_=0)),
                func.sum(money_back_amount(line_category_id(), line_amount_primary(viewer))),
            ).select_from(Transaction)
        )
        .where(
            Transaction.workspace_id == workspace_id,
            report_date >= month_start,
            report_date < month_end,
            report_date <= today,
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            counts_as_user_pnl(line_category_id(), account_ids),
            Transaction.amount_primary.isnot(None),
            *acct_filter,
        )
    )
    primary_row = primary_result.one()
    if primary_row[0] is not None or primary_row[1] is not None:
        monthly_income_primary = float(primary_row[0] or 0)
        monthly_expenses_primary = (
            abs(float(primary_row[1] or 0)) - abs(float(primary_row[2] or 0))
        )

    if not filtered:
        # Apply share-only offset in primary currency (FX-converted).
        own_offset_inc_pri, own_offset_exp_pri = await owner_split_offset_pnl(
            session,
            user_id,
            month_start,
            month_end,
            use_effective_date=accounting_mode == "accrual",
            primary_currency=primary_currency,
            workspace_id=workspace_id,
            # The sum above leaves out rows with no stamp.
            stamped_members_only=True,
        )
        monthly_income_primary -= own_offset_inc_pri
        monthly_expenses_primary -= own_offset_exp_pri

    # Add the viewer's shares of rows other people created in other
    # workspaces, read in the viewer's currency at each row's date, like
    # the rows the transactions list projects. Rows of this workspace are
    # already in the sum above, whole, so they stay out here (#269).
    # Gated under a collection filter — those parent transactions live in
    # other users'/workspaces' accounts, outside the filtered account set.
    if not filtered:
        shared_inc_pri, shared_exp_pri = await viewer_shared_pnl(
            session, user_id, month_start, month_end,
            use_effective_date=accounting_mode == "accrual",
            primary_currency=primary_currency,
            exclude_workspace_id=workspace_id,
        )
        monthly_income_primary += shared_inc_pri
        monthly_expenses_primary += shared_exp_pri

    projected_income_primary = monthly_income_primary
    projected_expenses_primary = monthly_expenses_primary

    # Add recurring projections to primary forecast totals (convert each)
    for proj in projections:
        proj_converted, _ = await convert(
            session, Decimal(str(proj["amount"])),
            proj["currency"], primary_currency,
        )
        if proj["type"] != "credit":
            projected_expenses_primary += float(proj_converted)
        elif proj.get("category_id") in money_back:
            projected_expenses_primary -= float(proj_converted)
        else:
            projected_income_primary += float(proj_converted)
    for tx in forecast_transactions:
        income_share, expense_share = user_pnl_directions(tx)
        if not income_share and not expense_share:
            continue
        stamped = await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        if stamped is not None:
            forecast_converted = stamped
        else:
            forecast_converted, _ = await convert(
                session, Decimal(str(tx.amount)), tx.currency, primary_currency,
            )
        # The magnitude of the row alone: the owner's share can be negative,
        # and abs() after it would flip it.
        income, expense = split_by_direction(
            tx, abs(forecast_converted), forecast_fractions.get(tx.id, Decimal("1"))
        )
        projected_income_primary += float(income)
        projected_expenses_primary += float(expense)

    # Aggregate the user's net pending balance across all groups they
    # participate in. We reuse the group balance computation so partial
    # settlements are already netted out.
    pending_shares_net = (
        0.0
        if filtered
        else await _compute_pending_shares_net(
            session, workspace_id, user_id, primary_currency
        )
    )

    return DashboardSummary(
        total_balance=total_balance,
        total_balance_primary=round(total_balance_primary, 2),
        projected_balance=projected_balance,
        projected_balance_primary=round(projected_balance_primary, 2),
        balance_date=cutoff.isoformat(),
        monthly_income=real_monthly_income,
        monthly_expenses=real_monthly_expenses,
        monthly_income_primary=round(monthly_income_primary, 2),
        monthly_expenses_primary=round(monthly_expenses_primary, 2),
        projected_income=projected_monthly_income,
        projected_expenses=projected_monthly_expenses,
        projected_income_primary=round(projected_income_primary, 2),
        projected_expenses_primary=round(projected_expenses_primary, 2),
        accounts_count=accounts_count,
        pending_categorization=pending_categorization,
        pending_categorization_amount=pending_categorization_amount,
        assets_value=assets_value,
        assets_value_primary=round(assets_value_primary, 2),
        cash_balance=cash_balance,
        cash_balance_primary=round(cash_balance_primary, 2),
        investment_accounts=investment_accounts,
        investment_accounts_primary=round(investment_accounts_primary, 2),
        primary_currency=primary_currency,
        fx_fallback=fx_fallback,
        pending_shares_net=round(pending_shares_net, 2),
    )


async def _compute_pending_shares_net(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    primary_currency: str,
) -> float:
    """Sum, in primary currency, the user's net position across every
    group they belong to.

    For each group:
      - Owner: sum of (positive lines) - sum of (abs negative lines).
        Positive net = others owe them; negative = they owe.
      - Linked member: their own line. Positive line = they owe the
        owner; we flip the sign so the dashboard shows it as negative
        (net liability).
    """
    from app.models.group import Group, GroupMember
    from app.services.balance_service import compute_balances

    # Scope to groups that live in the CURRENT workspace (where the
    # user is the creator) PLUS groups they're a linked member of from
    # other workspaces (cross-workspace projection). Drop `is_self`
    # links — those are the user's own self-member in their own group,
    # already accounted for by the workspace-scoped path.
    owned_q = await session.execute(
        select(Group.id).where(
            Group.user_id == user_id,
            Group.workspace_id == workspace_id,
        )
    )
    owned_ids = {row[0] for row in owned_q.all()}
    # Bound to one workspace (an access token), only groups that live in it
    # count, like the shared expenses above.
    linked_q = await session.execute(
        select(GroupMember.group_id, GroupMember.id)
        .join(Group, Group.id == GroupMember.group_id)
        .where(
            GroupMember.linked_user_id == user_id,
            GroupMember.is_self.is_(False),
            in_bound_workspace(Group.workspace_id),
        )
    )
    linked_rows = list(linked_q.all())
    linked_ids = {row.group_id for row in linked_rows} - owned_ids
    member_id_for_group = {row.group_id: row.id for row in linked_rows}

    total_primary = 0.0
    for gid in owned_ids | linked_ids:
        balances = await compute_balances(session, gid, workspace_id, user_id)
        if not balances:
            continue
        for line in balances["lines"]:
            line_amount = float(line["amount"])
            currency = line["currency"]
            if gid in owned_ids:
                # Positive = member owes the owner (an asset).
                # Negative = owner owes the member (a liability).
                signed = line_amount
            else:
                # Linked-member view: only the line about *us* matters
                # to our personal net. Flip the sign — `compute_balances`
                # frames it from the owner's perspective.
                if line["member_id"] != member_id_for_group[gid]:
                    continue
                signed = -line_amount
            converted, _ = await convert(
                session, Decimal(str(signed)), currency, primary_currency
            )
            total_primary += float(converted)
    return total_primary


async def get_spending_by_category(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
) -> list[SpendingByCategory]:
    today = app_today()
    month_start, month_end = await financial_month.month_range(
        session, workspace_id, month or None, today
    )
    filtered = account_ids is not None
    acct_filter = [Transaction.account_id.in_(account_ids)] if filtered else []

    user = await session.get(User, user_id)
    accounting_mode = await get_credit_card_accounting_mode(session)
    primary_currency = user.primary_currency if user else get_settings().default_currency
    report_date = reporting_date_col(accounting_mode)

    # Real transactions grouped by category (exclude transfer-like movements
    # and closed accounts). Use amount_primary for multi-currency support,
    # read in the viewer's currency.
    viewer = await viewer_currency(session, primary_currency)
    result = await session.execute(
        with_category_lines(
            select(
                Category.id,
                Category.name,
                Category.icon,
                Category.color,
                func.sum(case((Transaction.type == "debit", line_primary_or_amount(viewer)), else_=0)),
                func.sum(money_back_amount(line_category_id(), line_primary_or_amount(viewer))),
            ).select_from(Transaction)
        )
        .outerjoin(Category, line_category_id() == Category.id)
        .where(
            Transaction.workspace_id == workspace_id,
            # A credit filed in a spending category nets it (#1177).
            or_(Transaction.type == "debit", is_money_back(line_category_id())),
            report_date >= month_start,
            report_date < month_end,
            report_date <= today,
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            counts_as_user_pnl(line_category_id(), account_ids),
            *acct_filter,
        )
        .group_by(Category.id, Category.name, Category.icon, Category.color)
        .order_by(func.sum(line_primary_or_amount(viewer)).desc())
    )

    # Build a dict of category_id -> {name, icon, color, total}
    spending_map: dict[str | None, dict] = {}
    for row in result.all():
        cat_id = str(row[0]) if row[0] else None
        spending_map[cat_id] = {
            "name": row[1] or UNCATEGORIZED_NAME,
            "icon": row[2] or "circle-help",
            "color": row[3] or "#6B7280",
            "total": abs(float(row[4] or 0)) - abs(float(row[5] or 0)),
            "projected": 0.0,
        }

    # Subtract non-owner shares per category — owner-side splits should
    # contribute only the owner's share, not the full amount.
    owner_offset = {} if filtered else await owner_split_offset_by_category(
        session,
        user_id,
        month_start,
        month_end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        workspace_id=workspace_id,
    )
    for cat_uuid, offset_total in owner_offset.items():
        cat_id = str(cat_uuid) if cat_uuid else None
        if cat_id in spending_map:
            spending_map[cat_id]["total"] -= offset_total

    # Add shared shares — the viewer's portion of group-split debits
    # they participate in but don't own. The category comes from the
    # parent transaction.
    shared_by_cat = {} if filtered else await viewer_shared_spending_by_category(
        session, user_id, month_start, month_end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        exclude_workspace_id=workspace_id,
    )
    if shared_by_cat:
        cat_map = await resolve_viewer_category_map(
            session, shared_by_cat.keys(), workspace_id
        )
        unmapped_ids = {
            cid
            for cid in shared_by_cat
            if cid is not None and cat_map.get(cid) is None
        }
        unmapped_meta: dict[uuid.UUID, dict] = {}
        if unmapped_ids:
            meta_rows = (
                await session.execute(
                    select(Category.id, Category.name, Category.icon, Category.color).where(
                        Category.id.in_(unmapped_ids)
                    )
                )
            ).all()
            unmapped_meta = {
                row[0]: {"name": row[1], "icon": row[2], "color": row[3]}
                for row in meta_rows
            }
        for cat_uuid, share_total in shared_by_cat.items():
            mapped_cat = cat_map.get(cat_uuid) if cat_uuid is not None else None
            if mapped_cat is not None:
                cat_id = str(mapped_cat.id)
                meta = {
                    "name": mapped_cat.name,
                    "icon": mapped_cat.icon,
                    "color": mapped_cat.color,
                }
            elif cat_uuid is not None:
                cat_id = str(cat_uuid)
                meta = unmapped_meta.get(
                    cat_uuid,
                    {"name": UNCATEGORIZED_NAME, "icon": "circle-help", "color": "#6B7280"},
                )
            else:
                cat_id = None
                meta = {"name": UNCATEGORIZED_NAME, "icon": "circle-help", "color": "#6B7280"}
            if cat_id in spending_map:
                spending_map[cat_id]["total"] += share_total
            else:
                spending_map[cat_id] = {
                    "name": meta["name"],
                    "icon": meta["icon"],
                    "color": meta["color"],
                    "total": share_total,
                    "projected": 0.0,
                }

    # Add virtual recurring projections (debits, and credits that give money
    # back to a category, #1177), converted to primary currency
    projections = await _get_recurring_projections(
        session, workspace_id, month_start, month_end, account_ids,
        accounting_mode=accounting_mode,
    )
    # We need category info for recurring projections — fetch categories
    cat_cache: dict[str, dict] = {}
    money_back = await money_back_ids(session, [proj["category_id"] for proj in projections])
    for proj in projections:
        if proj["type"] != "debit" and proj["category_id"] not in money_back:
            continue
        cat_id = str(proj["category_id"]) if proj["category_id"] else None
        if cat_id and cat_id not in cat_cache:
            # Fetch category info
            cat_result = await session.execute(
                select(Category.name, Category.icon, Category.color)
                .where(Category.id == proj["category_id"])
            )
            cat_row = cat_result.one_or_none()
            if cat_row:
                cat_cache[cat_id] = {"name": cat_row[0], "icon": cat_row[1], "color": cat_row[2]}
            else:
                cat_cache[cat_id] = {"name": UNCATEGORIZED_NAME, "icon": "circle-help", "color": "#6B7280"}

        # Convert projection amount to primary currency
        proj_amount, _ = await convert(
            session, Decimal(str(proj["amount"])), proj["currency"], primary_currency,
        )
        proj_amount_float = float(proj_amount if proj["type"] == "debit" else -proj_amount)

        if cat_id in spending_map:
            spending_map[cat_id]["projected"] += proj_amount_float
        else:
            info = cat_cache.get(cat_id, {"name": UNCATEGORIZED_NAME, "icon": "circle-help", "color": "#6B7280"})
            spending_map[cat_id] = {
                "name": info["name"],
                "icon": info["icon"],
                "color": info["color"],
                "total": 0.0,
                "projected": proj_amount_float,
            }

    # Pending and future-dated real transactions are forecast rows. They are
    # deliberately layered after posted actuals, alongside recurring rules.
    forecast_transactions = await _get_forecast_transactions(
        session, workspace_id, month_start, month_end, account_ids,
        range_date_col=report_date,
    )
    forecast_fractions = (
        {} if filtered
        else await forecast_owner_share_fractions(
            session, user_id, forecast_transactions, primary_currency=primary_currency
        )
    )
    for tx in forecast_transactions:
        parts = [
            (category_id, category, ratio if tx.type == "debit" else -ratio)
            for category_id, category, ratio in user_pnl_parts(tx)
            if pnl_direction(tx.type, category) == "expense"
        ]
        if not parts:
            continue
        stamped = await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        if stamped is not None:
            tx_amount = abs(stamped)
        else:
            tx_amount, _ = await convert(
                session,
                Decimal(str(abs(tx.amount))),
                tx.currency,
                primary_currency,
            )
        share = float(forecast_fractions.get(tx.id, 1))
        for part_category_id, category, ratio in parts:
            cat_id = str(part_category_id) if part_category_id else None
            if cat_id and cat_id not in cat_cache:
                cat_cache[cat_id] = {
                    "name": category.name if category else UNCATEGORIZED_NAME,
                    "icon": category.icon if category else "circle-help",
                    "color": category.color if category else "#6B7280",
                }
            projected_amount = float(tx_amount * ratio) * share
            if cat_id in spending_map:
                spending_map[cat_id]["projected"] += projected_amount
            else:
                info = cat_cache.get(
                    cat_id,
                    {"name": UNCATEGORIZED_NAME, "icon": "circle-help", "color": "#6B7280"},
                )
                spending_map[cat_id] = {**info, "total": 0.0, "projected": projected_amount}

    # `total` stays posted-only so the breakdown adds up to the expenses card,
    # which is also posted-only. The forecast rides along in `projected_total`
    # (actual + forecast) for callers that want the same split the card shows.
    # Only the categories with spending share the 100%: one with more money
    # back than spending is not in the breakdown (#1177).
    grand_total = sum(max(entry["total"], 0.0) for entry in spending_map.values())
    spending = []
    for cat_id, entry in sorted(spending_map.items(), key=lambda x: x[1]["total"], reverse=True):
        # A negative owner share can pull the projection below zero. Keep the
        # category for its posted spending, but never project less than zero.
        projected_total = entry["total"] + entry.get("projected", 0.0)
        if projected_total <= 0 and entry["total"] <= 0:
            continue
        spending.append(SpendingByCategory(
            category_id=cat_id,
            category_name=entry["name"],
            category_icon=entry["icon"],
            category_color=entry["color"],
            total=max(entry["total"], 0.0),
            projected_total=max(projected_total, 0.0),
            percentage=(max(entry["total"], 0.0) / grand_total * 100) if grand_total else 0,
        ))

    return spending


async def get_monthly_trend(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    months: int = 6,
    account_ids: Optional[list[uuid.UUID]] = None,
) -> list[MonthlyTrend]:
    filtered = account_ids is not None
    acct_filter = [Transaction.account_id.in_(account_ids)] if filtered else []
    today = app_today()
    accounting_mode = await get_credit_card_accounting_mode(session)
    report_date = reporting_date_col(accounting_mode)
    rule = await financial_month.load_rule(session, workspace_id)
    first_day = today
    if rule != financial_month.DEFAULT_RULE:
        # The CASE key needs the window it covers: back to the oldest row.
        oldest_day = (await session.execute(
            select(func.min(report_date)).where(Transaction.workspace_id == workspace_id)
        )).scalar()
        first_day = min(oldest_day or today, today)
    month_expr = financial_month.key_expression(rule, report_date, first_day, today)
    month_label = month_expr.label('month')
    # A row imported since `first_day` was read, dated before its month, has no key.
    keyed = [] if rule == financial_month.DEFAULT_RULE else [month_expr.is_not(None)]
    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency
    viewer = await viewer_currency(session, primary_currency)
    primary_amt = line_primary_or_amount(viewer)
    result = await session.execute(
        with_category_lines(
            select(
                month_label,
                func.sum(income_amount(line_category_id(), primary_amt)),
                func.sum(case((Transaction.type == "debit", primary_amt), else_=0)),
                func.sum(money_back_amount(line_category_id(), primary_amt)),
            ).select_from(Transaction)
        )
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.source != "opening_balance",
            report_date <= today,
            *keyed,
            Transaction.status == "posted",
            counts_as_user_pnl(line_category_id(), account_ids),
            *acct_filter,
        )
        .group_by(month_label)
        .order_by(month_label.desc())
        .limit(months)
    )

    # Per month: income, expenses less money back, money back.
    trend_map: dict[str, list[float]] = {}
    for row in result.all():
        trend_map[row[0]] = [
            float(row[1] or 0), abs(float(row[2] or 0)) - abs(float(row[3] or 0)),
            abs(float(row[3] or 0)),
        ]

    # Keep the dashboard trend's current month useful even when its only
    # activity is still pending or future-dated. Those rows are forecast data,
    # not actuals, but this endpoint has no separate actual/projected series.
    current = financial_month.month_of(rule, today)
    oldest = financial_month.shift_key(current.key, -max(months - 1, 0))
    forecast_start = financial_month.span_of_key(rule, oldest).start
    forecast_end = current.end + timedelta(days=1)
    forecast_transactions = await _get_forecast_transactions(
        session, workspace_id, forecast_start, forecast_end, account_ids,
        range_date_col=report_date,
    )
    forecast_fractions = (
        {} if filtered
        else await forecast_owner_share_fractions(
            session, user_id, forecast_transactions, primary_currency=primary_currency
        )
    )
    for tx in forecast_transactions:
        income_share, expense_share = user_pnl_directions(tx)
        if not income_share and not expense_share:
            continue
        tx_report_date = reporting_date_value(tx, accounting_mode)
        month_key = financial_month.month_of(rule, tx_report_date).key
        bucket = trend_map.setdefault(month_key, [0.0, 0.0, 0.0])
        stamped = await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        if stamped is not None:
            amount = abs(float(stamped))
        else:
            converted, _ = await convert(
                session, Decimal(str(abs(tx.amount))), tx.currency, primary_currency,
            )
            amount = abs(float(converted))
        income, expense = split_by_direction(
            tx, Decimal(str(amount)), forecast_fractions.get(tx.id, Decimal("1"))
        )
        bucket[0] += float(income)
        bucket[1] += float(expense)
        bucket[2] += max(0.0, -float(expense))

    trends_raw = sorted(
        ((month, values[0], values[1], values[2]) for month, values in trend_map.items()),
        key=lambda row: row[0],
        reverse=True,
    )[:months]

    # Subtract owner non-owner-share offsets per month, and add the
    # viewer's shares of others' splits.
    adjusted: list[MonthlyTrend] = []
    for month_str, income, expenses, returned in trends_raw:
        span = financial_month.span_of_key(rule, month_str)
        m_start, m_end = span.start, span.end + timedelta(days=1)
        if filtered:
            own_inc, own_exp, own_back, shared_inc, shared_exp = 0.0, 0.0, 0.0, 0.0, 0.0
        else:
            own_inc, own_exp, own_back = await owner_split_offset_pnl_parts(
                session, user_id, m_start, m_end,
                use_effective_date=accounting_mode == "accrual",
                primary_currency=primary_currency,
                workspace_id=workspace_id,
            )
            shared_inc, shared_exp = await viewer_shared_pnl(
                session, user_id, m_start, m_end,
                use_effective_date=accounting_mode == "accrual",
                primary_currency=primary_currency,
                exclude_workspace_id=workspace_id,
            )
        adjusted.append(
            MonthlyTrend(
                month=month_str,
                income=max(0.0, income - own_inc + shared_inc),
                # Others' shares never take spending below zero, but money back
                # does: the month's net keeps what came back (#1177).
                expenses=max(min(0.0, own_back - returned), expenses - own_exp) + shared_exp,
            )
        )

    return list(reversed(adjusted))


async def get_projected_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    *,
    account_id: Optional[uuid.UUID] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    accounting_mode: Optional[str] = None,
) -> list[ProjectedTransaction]:
    """Return virtual recurring transaction projections for a month,
    enriched with description and category info for display.

    A date range is inclusive at the API boundary. It is useful for Account
    Detail, while the month argument remains the compact dashboard contract.

    Transfer-like rules stay in: this lists upcoming movements rather than
    P&L, and an investment contribution is money that will leave the account.
    The P&L-shaped callers exclude them on their own side, through
    ``_get_recurring_projections(include_transfer_like=False)``.

    The month list sits beside that month's totals, so in accrual mode a rule
    on a credit card is listed in the month its bill is due, with that due
    date as ``reporting_date`` (#1379). A date range lists occurrences by
    their own date. ``accounting_mode`` overrides the instance's for a month.
    """
    requested_mode, accounting_mode = accounting_mode, "cash"
    if (from_date is None) != (to_date is None):
        raise ValueError("from_date and to_date must be provided together")
    if from_date and to_date:
        if from_date > to_date:
            raise ValueError("from_date must be before or equal to to_date")
        range_start, range_end = from_date, to_date + timedelta(days=1)
    else:
        range_start, range_end = await financial_month.month_range(
            session, workspace_id, month or None, app_today()
        )
        accounting_mode = requested_mode or await get_credit_card_accounting_mode(session)

    # Get user's primary currency for live conversion
    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency

    stmt = (
        select(RecurringTransaction)
        .outerjoin(Category, RecurringTransaction.category_id == Category.id)
        .where(
            RecurringTransaction.workspace_id == workspace_id,
            RecurringTransaction.is_active == True,
            RecurringTransaction.start_date < range_end + timedelta(days=MAX_EFFECTIVE_SHIFT_DAYS),
            or_(
                RecurringTransaction.category_id.is_(None),
                Category.is_ignored.is_not(True),
            ),
        )
    )
    if account_id is not None:
        stmt = stmt.where(RecurringTransaction.account_id == account_id)
    result = await session.execute(stmt)
    recurring_list = list(result.scalars().all())
    card_cycles = (
        await _card_cycles(
            session, workspace_id, {rec.account_id for rec in recurring_list if rec.account_id}
        )
        if accounting_mode == "accrual"
        else {}
    )

    materialized_occurrences = await _materialized_recurring_occurrences(
        session,
        workspace_id,
        {rec.id for rec in recurring_list},
        range_start - _MAX_BILL_LAG if card_cycles else range_start,
        range_end,
    )

    # Pre-fetch categories for all recurring templates that have one
    cat_ids = {r.category_id for r in recurring_list if r.category_id}
    cat_map: dict[uuid.UUID, tuple[str, str, str, bool]] = {}
    money_back = await money_back_ids(
        session,
        cat_ids | {line.category_id for r in recurring_list for line in r.category_lines},
    )
    if cat_ids:
        cat_result = await session.execute(
            select(
                Category.id,
                Category.name,
                Category.icon,
                Category.color,
                Category.treat_as_transfer,
            )
            .where(Category.id.in_(cat_ids))
        )
        for row in cat_result.all():
            cat_map[row[0]] = (row[1], row[2], row[3], bool(row[4]))

    projections: list[ProjectedTransaction] = []
    for rec in recurring_list:
        occurrences = _dated_occurrences(
            rec, range_start, range_end, card_cycles.get(rec.account_id)
        )
        cat_name, cat_icon, cat_color, cat_is_transfer = (
            cat_map.get(rec.category_id, (None, None, None, False))
            if rec.category_id
            else (None, None, None, False)
        )

        # Convert to primary currency at the latest real rate. A missing rate
        # stays unknown; virtual projections must never manufacture a 1:1
        # conversion just to render a number.
        amt_primary = None
        if rec.currency != primary_currency:
            rate = await _resolve_rate(
                session, rec.currency, primary_currency,
            )
            if rate is not None:
                amt_primary = float(
                    as_stored_amount(Decimal(str(rec.amount)) * rate)
                )

        for occ_date, report_date in occurrences:
            if (rec.id, occ_date) in materialized_occurrences:
                continue
            projections.append(ProjectedTransaction(
                recurring_id=str(rec.id),
                account_id=str(rec.account_id) if rec.account_id else None,
                description=rec.description,
                amount=float(rec.amount),
                amount_primary=amt_primary,
                currency=rec.currency,
                type=rec.type,
                date=occ_date.isoformat(),
                reporting_date=report_date.isoformat(),
                category_id=str(rec.category_id) if rec.category_id else None,
                category_name=cat_name,
                category_icon=cat_icon,
                category_color=cat_color,
                category_treat_as_transfer=cat_is_transfer,
                # The total it counts in (#1177): a credit filed in a spending
                # category takes off expenses instead of adding to income.
                pnl_direction=(
                    "expense"
                    if rec.type == "debit" or rec.category_id in money_back
                    else "income"
                ),
                has_category_lines=bool(rec.has_category_lines),
                category_lines=[
                    ProjectedCategoryLine(
                        category_id=str(line.category_id),
                        category_name=line.category.name if line.category else None,
                        category_icon=line.category.icon if line.category else None,
                        category_color=line.category.color if line.category else None,
                        amount=float(line.amount),
                        pnl_direction=(
                            "expense"
                            if rec.type == "debit" or line.category_id in money_back
                            else "income"
                        ),
                        treat_as_transfer=bool(line.category and line.category.treat_as_transfer),
                    )
                    for line in (rec.category_lines if rec.has_category_lines else [])
                    # An ignored part never counts anywhere, so it is not
                    # offered to category views either.
                    if not (line.category and line.category.is_ignored)
                ],
            ))

    return projections


def _signed_transaction_amount(tx: Transaction) -> float:
    """Return a loaded transaction's signed amount in its account currency.

    An unconverted cross-currency row contributes zero rather than being read
    1:1, for the same reason as ``signed_amount_expr`` (issue #353).
    """
    account_currency = tx.account.currency if tx.account else tx.currency
    amount = (
        tx.amount
        if same_currency(tx.currency, account_currency)
        else (tx.amount_account or 0)
    )
    signed = amount if tx.type == "credit" else -amount
    return float(signed)


async def _signed_forecast_amount_primary(
    session: AsyncSession,
    tx: Transaction,
    primary_currency: str,
    rates: Optional[RateBook] = None,
) -> float:
    """Convert a loaded forecast row's signed account amount to primary."""
    account_currency = tx.account.currency if tx.account else tx.currency
    rates = rates or RateBook(session)
    converted, _ = await rates.convert(
        Decimal(str(_signed_transaction_amount(tx))),
        account_currency,
        primary_currency,
    )
    return float(converted)


def _primary_amount_expr():
    """Amount in primary currency: uses amount_primary when available, falls back to amount."""
    return func.coalesce(Transaction.amount_primary, Transaction.amount)


def _signed_primary_expr():
    """Signed amount in primary currency: credit → +, debit → −."""
    amt = _primary_amount_expr()
    return case(
        (Transaction.type == "credit", amt),
        else_=-amt,
    )


async def _get_open_accounts(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: Optional[list[uuid.UUID]] = None,
    closed_after: Optional[date] = None,
) -> list[Account]:
    """Get all non-closed accounts for a workspace.

    ``closed_after`` also returns accounts closed after that date, for
    snapshots taken while they were still open.

    When ``account_ids`` is provided (an active Collection filter, issue #105),
    restrict to that subset. An empty list returns no accounts — a collection
    with no members shows nothing rather than everything.
    Implicit balances omit accounts flagged ``exclude_from_reports``;
    explicit selection restores their ordinary balances.
    """
    if account_ids is not None and len(account_ids) == 0:
        return []
    stmt = (
        select(Account)
        .outerjoin(BankConnection)
        .where(
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
            or_(Account.is_closed == False, Account.closed_at > closed_after)
            if closed_after else Account.is_closed == False,
            *([Account.exclude_from_reports == False] if account_ids is None else []),
        )
    )
    if account_ids:
        stmt = stmt.where(Account.id.in_(account_ids))
    result = await session.execute(stmt)
    return [row[0] for row in result.all()]


def _open_on(account: Account, cutoff: date) -> bool:
    """Whether an account counts in a balance snapshot taken on ``cutoff``.

    An account closed after the cutoff was still open on it. A closed card on
    a shared credit line stays out: its frozen balance can't be reconciled
    with the line's live one, and the open cards already carry that debt.
    """
    if not account.is_closed:
        return True
    closed_at = account.closed_at
    # SQLite hands timestamps back without a timezone.
    if closed_at is not None and closed_at.tzinfo is None:
        closed_at = closed_at.replace(tzinfo=timezone.utc)
    return (
        closed_at is not None
        and closed_at.astimezone(app_timezone()).date() > cutoff
        and not (account.type == "credit_card" and account.shared_balance_group)
    )


def _holds_future_installments(account: Account) -> bool:
    """Whether a connected account's provider balance holds its future installments.

    A connected card that publishes its credit limit reports its debt as the
    limit in use, which already holds the installments dated after today (the
    reading the available credit makes of it, issue #1185). A card whose debt
    is derived from its bills (no limit published, issue #1254) leaves them
    out, and so does every other account type.
    """
    return bool(
        account.connection_id
        and account.type == "credit_card"
        and account.credit_limit is not None
    )


def _series_purchase_date(
    row_date: date, purchase_date: date, installment_number: Optional[int]
) -> date:
    """When the purchase behind an installment was made.

    Providers do not always repeat the purchase date on every installment:
    some send each later installment's own date in its place. The row's date
    moved back by the installments before it says when the series began, and
    is taken only when it falls in an earlier month than the stored date.
    Within the same month the stored date wins: a series bought on the 29th
    to 31st has installments clamped to a shorter month's last day, which
    would otherwise move the purchase back a day or more and spread one
    purchase over several days.
    """
    if installment_number and installment_number > 1:
        try:
            inferred = add_months(row_date, -(installment_number - 1))
        except (ValueError, OverflowError):
            # A number no real series reaches would date the purchase before
            # year 1: keep the date the provider sent.
            return purchase_date
        if (inferred.year, inferred.month) < (purchase_date.year, purchase_date.month):
            return inferred
    return purchase_date


def _held_installment_clause():
    """The rows a provider balance holds from the day of their purchase: the
    installments the provider sent (``source == "sync"``) that say which
    purchase they belong to, on an account ``_holds_future_installments``
    names. The query must join ``Account``."""
    return and_(
        Account.connection_id.is_not(None),
        Account.type == "credit_card",
        Account.credit_limit.is_not(None),
        Transaction.source == "sync",
        Transaction.installment_purchase_date.is_not(None),
    )


def _is_held_installment(tx: Transaction) -> bool:
    """``_held_installment_clause`` for a loaded row (its ``account`` loaded).

    Such a row is in a walk's starting point or purchase effects from the day
    of its purchase, so a forecast that adds rows on their own date skips it
    in the balance, while still listing it."""
    return bool(
        tx.account is not None
        and _holds_future_installments(tx.account)
        and tx.source == "sync"
        and tx.installment_purchase_date is not None
    )


def _installment_purchased_on(
    row_date: date, purchase_date: date, number: Optional[int], today: date
) -> date:
    """The day an installment became debt in its provider balance: its
    series' purchase, never later than the row itself or today."""
    return min(_series_purchase_date(row_date, purchase_date, number), row_date, today)


async def _held_installments(
    session: AsyncSession, accounts: list[Account], after: date
) -> dict[uuid.UUID, list[tuple[date, date, bool, float]]]:
    """Per account, the installments its provider balance holds that a
    snapshot on or after ``after`` may have to move, each as (row date,
    purchase date, pending, signed amount in the account's currency).

    Only accounts for which ``_holds_future_installments`` is true, and only
    rows the provider sent that say which purchase they belong to: a row
    without a purchase date counts on its own date, as before (#1554), and a
    series entered by hand is not in the provider's balance. A posted row
    dated on or before ``after`` is already where it belongs in every such
    snapshot, so it is not read. Ignored rows and rows in an ignored category
    stay out, as everywhere else in a balance.
    """
    ids = [a.id for a in accounts if _holds_future_installments(a)]
    if not ids:
        return {}
    today = app_today()
    rows = await session.execute(
        select(
            Transaction.account_id,
            Transaction.date,
            Transaction.installment_purchase_date,
            Transaction.installment_number,
            Transaction.status,
            signed_amount_expr(Account.currency),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(ids),
            _held_installment_clause(),
            or_(Transaction.date > after, Transaction.status == "pending"),
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
    )
    held: dict[uuid.UUID, list[tuple[date, date, bool, float]]] = {}
    for account_id, row_date, purchase_date, number, status, signed in rows.all():
        purchased = _installment_purchased_on(row_date, purchase_date, number, today)
        held.setdefault(account_id, []).append(
            (row_date, purchased, status == "pending", float(signed or 0))
        )
    return held


def _held_installment_shift(
    installments: list[tuple[date, date, bool, float]],
    cutoff: date,
    *,
    today: date,
    include_pending: bool,
) -> float:
    """What a past snapshot takes off the provider balance, on top of the rows
    after it, so each installment the balance holds counts from the day of its
    purchase (#2280).

    The snapshot already takes off the rows dated after the cutoff and, when
    posted-only, the pending ones. An installment of a purchase made after the
    cutoff was not debt yet and comes off too; one of a purchase made on or
    before it was, even when billed later, so it goes back in.
    """
    shift = 0.0
    for row_date, purchased, pending, amount in installments:
        taken_off = row_date <= today and (
            row_date > cutoff or (pending and not include_pending)
        )
        owed = purchased <= cutoff
        if owed and taken_off:
            shift -= amount
        elif not owed and not taken_off:
            shift += amount
    return shift


def _held_by_provider_balance(tx: Transaction) -> bool:
    """Whether a forecast row dated after today is already inside its
    account's current balance (``_is_held_installment``).

    A balance walk that starts from today's provider balance and applies the
    row again on its date counts it twice; projections of income and expense
    still list it in its own month. The rows are the ones
    ``_future_installments`` reads.
    """
    return _is_held_installment(tx) and tx.date > app_today()


def _held_by_provider_balance_expr():
    """``_held_by_provider_balance`` as a SQL condition, for queries that read
    columns instead of rows. The query must join ``Account``."""
    return and_(_held_installment_clause(), Transaction.date > app_today())


async def _future_installments(
    session: AsyncSession, accounts: list[Account], *, infer_purchase: bool = False,
) -> dict[uuid.UUID, list[tuple[date, float]]]:
    """Per account, the installments dated after today that its provider balance
    holds, each as (purchase date, signed amount in the account's currency).

    The rows ``_held_by_provider_balance`` names. Status does not matter, since
    the provider balance holds them pending or posted. Ignored rows and rows
    in an ignored category stay out, as everywhere else in a balance. The
    purchase date is the one the provider sent unless ``infer_purchase`` asks
    for the series' own (``_installment_purchased_on``), which only a past
    cutoff needs.
    """
    ids = [a.id for a in accounts if _holds_future_installments(a)]
    if not ids:
        return {}
    today = app_today()
    rows = await session.execute(
        select(
            Transaction.account_id,
            Transaction.date,
            Transaction.installment_purchase_date,
            Transaction.installment_number,
            signed_amount_expr(Account.currency),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(ids),
            _held_by_provider_balance_expr(),
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
    )
    held: dict[uuid.UUID, list[tuple[date, float]]] = {}
    for account_id, row_date, purchase_date, number, signed in rows.all():
        purchased = (
            _installment_purchased_on(row_date, purchase_date, number, today)
            if infer_purchase else purchase_date
        )
        held.setdefault(account_id, []).append((purchased, float(signed or 0)))
    return held


async def _unbilled_installments_by_currency(
    session: AsyncSession, accounts: list[Account], cutoff: Optional[date] = None,
) -> dict[str, float]:
    """Per currency, the signed sum of the future installments that the
    accounts' provider balances hold (``_future_installments``). With a past
    ``cutoff``, only those already bought by then: the balance at that date
    leaves the later purchases out (``_bought_after``).

    A cash projection takes them out of its starting balance and applies each
    one on its own date instead, so the line shows the month the money leaves
    rather than carrying the whole debt from today.
    """
    past = cutoff is not None and cutoff < app_today()
    currency_of = {account.id: account.currency for account in accounts}
    totals: dict[str, float] = {}
    for account_id, installments in (
        await _future_installments(session, accounts, infer_purchase=past)
    ).items():
        currency = currency_of[account_id]
        held = sum(amount for _, amount in installments)
        if past:
            held -= _bought_after(installments, cutoff)
        totals[currency] = totals.get(currency, 0.0) + held
    return totals


def _bought_after(installments: list[tuple[date, float]], cutoff: date) -> float:
    """The signed sum of the installments whose purchase came after ``cutoff``:
    debt today's provider balance holds that did not exist on that date."""
    return sum(amount for purchased, amount in installments if purchased > cutoff)


async def _account_balance_at(
    session: AsyncSession,
    account: Account,
    cutoff: date,
    *,
    include_pending: bool = False,
) -> float:
    """Get balance for a single account at a specific date.

    The default is the current/posted view: pending rows and future-dated rows
    do not affect it. Connected accounts are the one explicit exception at the
    current cutoff: their provider balance is returned verbatim so it keeps
    matching the bank app. Forecast callers add pending/future rows separately.
    """
    today = app_today()
    balance_cutoff = min(cutoff, today)
    if account.connection_id:
        # Start from the provider's authoritative current balance
        current_bal = float(account.balance)
        if account.type in {"credit_card", "loan"}:
            current_bal = -current_bal

        # The provider number is the source of truth for the current balance,
        # including whatever pending entries the provider happens to include.
        if cutoff >= today:
            return current_bal

        status_filter = [] if include_pending else [Transaction.status == "posted"]
        # Subtract activity after cutoff to get the balance AT cutoff
        # Exclude ignored transactions from balance calculation
        delta_after = await session.scalar(
            select(func.coalesce(func.sum(signed_amount_expr(account.currency)), 0))
            .outerjoin(Category, Transaction.category_id == Category.id)
            .where(
                Transaction.account_id == account.id,
                Transaction.date > cutoff,
                Transaction.date <= today,
                Transaction.is_ignored == False,
                *status_filter,
                or_(
                    Transaction.category_id.is_(None),
                    Category.is_ignored == False,
                ),
            )
        )
        historical = current_bal - float(delta_after or 0)
        if not include_pending:
            # Provider snapshots can include pending rows. Remove those from
            # historical posted-only snapshots; the current snapshot above is
            # intentionally left untouched to preserve provider parity.
            pending_delta = await session.scalar(
                select(func.coalesce(func.sum(signed_amount_expr(account.currency)), 0))
                .outerjoin(Category, Transaction.category_id == Category.id)
                .where(
                    Transaction.account_id == account.id,
                    Transaction.date <= today,
                    Transaction.status == "pending",
                    Transaction.is_ignored == False,
                    or_(
                        Transaction.category_id.is_(None),
                        Category.is_ignored == False,
                    ),
                )
            )
            historical -= float(pending_delta or 0)
        # The provider balance holds each installment from its purchase
        # (#2280), whenever it is billed.
        installments = (await _held_installments(session, [account], cutoff)).get(account.id, [])
        historical -= _held_installment_shift(
            installments, cutoff, today=today, include_pending=include_pending
        )
        return historical
    else:
        # Manual: sum signed transactions up to cutoff
        # Exclude ignored transactions from balance calculation
        status_filter = [] if include_pending else [Transaction.status == "posted"]
        result = await session.scalar(
            select(func.coalesce(func.sum(signed_amount_expr(account.currency)), 0))
            .outerjoin(Category, Transaction.category_id == Category.id)
            .where(
                Transaction.account_id == account.id,
                Transaction.date <= balance_cutoff,
                Transaction.is_ignored == False,
                *status_filter,
                or_(
                    Transaction.category_id.is_(None),
                    Category.is_ignored == False,
                ),
            )
        )
        return float(result or 0)


async def _daily_sums(
    session: AsyncSession,
    account_ids: list[uuid.UUID],
    currency: str,
    *filters,
) -> dict[uuid.UUID, list[tuple[date, Decimal]]]:
    """Per account, the signed total of each day's rows, oldest day first.

    The same rows ``_account_balance_at`` counts: ignored transactions and rows
    in an ignored category stay out, whichever workspace wrote them.
    """
    signed = signed_amount_expr(currency)
    rows = await session.execute(
        select(Transaction.account_id, Transaction.date, func.sum(signed))
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(account_ids),
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
            *filters,
        )
        .group_by(Transaction.account_id, Transaction.date)
        .order_by(Transaction.account_id, Transaction.date)
    )
    days: dict[uuid.UUID, list[tuple[date, Decimal]]] = {}
    for account_id, day, total in rows.all():
        days.setdefault(account_id, []).append((day, Decimal(str(total or 0))))
    return days


def _running_totals(
    days: list[tuple[date, Decimal]], columns: list[date]
) -> list[Decimal]:
    """The sum of the days on or before each column, for columns in order."""
    totals: list[Decimal] = []
    running = Decimal("0")
    i = 0
    for column in columns:
        while i < len(days) and days[i][0] <= column:
            running += days[i][1]
            i += 1
        totals.append(running)
    return totals


async def _account_balances_at(
    session: AsyncSession,
    accounts: list[Account],
    cutoffs: list[date],
    *,
    include_pending: bool = False,
) -> dict[tuple[uuid.UUID, date], float]:
    """Balances of many accounts at many dates, from a handful of queries.

    ``_account_balance_at`` answers one account at one date, and a report with
    twelve snapshots asked it once per account per snapshot: a year-long net
    worth trend over five accounts ran the same per-account sums 56 times
    (issue #584). This reads them together and returns exactly the number
    ``_account_balance_at`` returns for each pair.

    Each currency's accounts are read once as one total per account and day,
    and the cutoffs are running sums over those days. A daily trend used to be
    one SUM column per cutoff, so the database added every row once per day of
    the range: a daily year over a few thousand rows took seconds (issue #866).

    Manual cutoffs are capped at today, as there, so two cutoffs after today
    share a value. Connected accounts are the same: from today on the provider
    balance is returned verbatim, and before it the provider balance has the
    activity after the cutoff (and, by default, the pending rows) taken off.
    """
    if not accounts or not cutoffs:
        return {}

    today = app_today()
    wanted = sorted(set(cutoffs))
    balances: dict[tuple[uuid.UUID, date], float] = {}
    status_filter = [] if include_pending else [Transaction.status == "posted"]

    manual: dict[str, list[Account]] = {}
    connected: dict[str, list[Account]] = {}
    for account in accounts:
        bucket = connected if account.connection_id else manual
        bucket.setdefault(account.currency, []).append(account)

    for currency, group in manual.items():
        columns = sorted({min(cutoff, today) for cutoff in wanted})
        column_index = {cutoff: i for i, cutoff in enumerate(columns)}
        days = await _daily_sums(
            session, [a.id for a in group], currency,
            Transaction.date <= columns[-1], *status_filter,
        )
        for account in group:
            totals = _running_totals(days.get(account.id, []), columns)
            for cutoff in wanted:
                balances[(account.id, cutoff)] = float(totals[column_index[min(cutoff, today)]])

    for currency, group in connected.items():
        ids = [a.id for a in group]
        before_today = sorted({cutoff for cutoff in wanted if cutoff < today})
        before_index = {cutoff: i for i, cutoff in enumerate(before_today)}
        days = (
            await _daily_sums(
                session, ids, currency, Transaction.date <= today, *status_filter,
            )
            if before_today else {}
        )
        pending: dict[uuid.UUID, float] = {}
        if not include_pending:
            signed = signed_amount_expr(currency)
            rows = await session.execute(
                select(
                    Transaction.account_id,
                    func.coalesce(func.sum(signed), 0),
                )
                .outerjoin(Category, Transaction.category_id == Category.id)
                .where(
                    Transaction.account_id.in_(ids),
                    Transaction.is_ignored == False,
                    or_(
                        Transaction.category_id.is_(None),
                        Category.is_ignored == False,
                    ),
                    Transaction.date <= today,
                    Transaction.status == "pending",
                )
                .group_by(Transaction.account_id)
            )
            pending = {row[0]: float(row[1] or 0) for row in rows.all()}
        installments = (
            await _held_installments(session, group, before_today[0]) if before_today else {}
        )
        for account in group:
            current = float(account.balance)
            if account.type in {"credit_card", "loan"}:
                current = -current
            account_days = days.get(account.id, [])
            # The activity after a cutoff, up to today: every day's total
            # less the days on or before the cutoff.
            whole = sum((amount for _, amount in account_days), Decimal("0"))
            upto = _running_totals(account_days, before_today)
            for cutoff in wanted:
                if cutoff >= today:
                    balances[(account.id, cutoff)] = current
                    continue
                value = current - float(whole - upto[before_index[cutoff]])
                if not include_pending:
                    value -= pending.get(account.id, 0.0)
                value -= _held_installment_shift(
                    installments.get(account.id, []), cutoff,
                    today=today, include_pending=include_pending,
                )
                balances[(account.id, cutoff)] = value

    return balances


# Account types treated as spendable / near-liquid cash on the dashboard.
# Investment brokerage accounts and credit cards are excluded on purpose.
_CASH_ACCOUNT_TYPES = frozenset({"checking", "savings", "wallet"})
_INVESTMENT_ACCOUNT_TYPES = frozenset({"investment"})


def _account_totals_query(account_ids: list[uuid.UUID], *filters):
    """Per account, the signed total of its rows that pass ``filters``, leaving
    out ignored rows and rows in an ignored category, whichever workspace
    wrote them. With row security on, summed before the join to accounts
    (issue #2055); off, the joined form keeps its parallel plan."""
    if row_security.enabled():
        return account_totals_aggregate_first(account_ids, *filters, label="total")
    signed = signed_amount_expr(Account.currency)
    return (
        select(Transaction.account_id, func.coalesce(func.sum(signed), 0))
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(account_ids),
            Transaction.is_ignored == False,
            *filters,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
        .group_by(Transaction.account_id)
    )


async def _total_balance_by_currency(
    session: AsyncSession, workspace_id: uuid.UUID, cutoff: date,
    account_ids: Optional[list[uuid.UUID]] = None,
    *,
    include_pending: bool = False,
    account_types: Optional[frozenset[str]] = None,
    open_on_cutoff: bool = False,
) -> dict[str, float]:
    """Get total balance across open accounts at a date, grouped by currency.

    When ``account_types`` is set, only accounts whose ``type`` is in that set
    are included (used to split cash vs investment without changing net worth).

    ``open_on_cutoff`` counts the accounts that were open on ``cutoff``,
    including those closed since, the same set the net-worth report sums for
    that date. Without it only accounts open today are counted.
    """
    totals = await _balances_by_currency_for_types(
        session, workspace_id, cutoff, account_ids,
        {"selected": account_types},
        include_pending=include_pending,
        open_on_cutoff=open_on_cutoff,
    )
    return totals["selected"]


async def _balances_by_currency_for_types(
    session: AsyncSession, workspace_id: uuid.UUID, cutoff: date,
    account_ids: Optional[list[uuid.UUID]],
    type_sets: dict[str, Optional[frozenset[str]]],
    *,
    include_pending: bool = False,
    open_on_cutoff: bool = False,
    accounts: Optional[list[Account]] = None,
) -> dict[str, dict[str, float]]:
    """``_total_balance_by_currency`` for several account-type filters at once.

    Each key of ``type_sets`` gets the totals of its filter (``None`` for every
    account), the same numbers a separate call per filter returns. The
    accounts are loaded and summed once for all of them: the dashboard summary
    asks for net worth, cash and investment accounts on every load, and three
    separate passes were most of its statements (issue #697). A caller that
    already loaded them (``_get_open_accounts`` with ``closed_after=cutoff``)
    passes ``accounts``.
    """
    if open_on_cutoff:
        if accounts is None:
            accounts = await _get_open_accounts(
                session, workspace_id, account_ids, closed_after=cutoff
            )
        all_accounts = [a for a in accounts if _open_on(a, cutoff)]
    elif accounts is not None:
        all_accounts = accounts
    else:
        all_accounts = await _get_open_accounts(session, workspace_id, account_ids)
    selections = {
        key: [a for a in all_accounts if types is None or a.type in types]
        for key, types in type_sets.items()
    }
    chosen_ids = {a.id for chosen in selections.values() for a in chosen}
    accounts = [a for a in all_accounts if a.id in chosen_ids]
    if not accounts:
        return {key: {} for key in type_sets}

    today = app_today()
    balance_cutoff = min(cutoff, today)
    connected = [account for account in accounts if account.connection_id]
    manual = [account for account in accounts if not account.connection_id]

    # Resolve every account of the same kind in one aggregate instead of one
    # query per account. This matters especially for balance-history, which
    # asks for two historical cutoffs and used to multiply the round-trips by
    # the number of accounts.
    async def grouped_sums(account_ids: list[uuid.UUID], *filters) -> dict[uuid.UUID, float]:
        if not account_ids:
            return {}
        result = await session.execute(_account_totals_query(account_ids, *filters))
        return {row[0]: float(row[1] or 0) for row in result.all()}

    manual_sums = await grouped_sums(
        [account.id for account in manual],
        Transaction.date <= balance_cutoff,
        *([] if include_pending else [Transaction.status == "posted"]),
    )

    connected_deltas: dict[uuid.UUID, float] = {}
    connected_pending: dict[uuid.UUID, float] = {}
    connected_installments: dict[uuid.UUID, list[tuple[date, date, bool, float]]] = {}
    if connected and cutoff < today:
        connected_installments = await _held_installments(session, connected, cutoff)
        connected_ids = [account.id for account in connected]
        connected_deltas = await grouped_sums(
            connected_ids,
            Transaction.date > cutoff,
            Transaction.date <= today,
            *([] if include_pending else [Transaction.status == "posted"]),
        )
        if not include_pending:
            connected_pending = await grouped_sums(
                connected_ids,
                Transaction.date <= today,
                Transaction.status == "pending",
            )

    balances: dict[uuid.UUID, float] = {}
    for account in accounts:
        if account.connection_id:
            bal = float(account.balance)
            if account.type in {"credit_card", "loan"}:
                bal = -bal
            if cutoff < today:
                bal -= connected_deltas.get(account.id, 0.0)
                if not include_pending:
                    bal -= connected_pending.get(account.id, 0.0)
                bal -= _held_installment_shift(
                    connected_installments.get(account.id, []), cutoff,
                    today=today, include_pending=include_pending,
                )
        else:
            bal = manual_sums.get(account.id, 0.0)
        balances[account.id] = bal

    shared_current: dict[uuid.UUID, float] = {}

    async def totals_of(chosen: list[Account]) -> dict[str, float]:
        grouped: dict[str, list[Account]] = {}
        for account in chosen:
            key = account.shared_balance_group or str(account.id)
            grouped.setdefault(key, []).append(account)

        totals: dict[str, float] = {}
        for group in grouped.values():
            total = sum(balances[account.id] for account in group)
            if len(group) > 1 and group[0].shared_balance_group:
                # Every card in the group carries the same shared debt, so
                # `total` counts it len(group) times; strip the duplicates.
                first = group[0].id
                if first not in shared_current:
                    shared_current[first] = await _account_balance_at(
                        session,
                        group[0],
                        today,
                        include_pending=include_pending,
                    )
                total -= shared_current[first] * (len(group) - 1)
            currency = group[0].currency
            totals[currency] = totals.get(currency, 0) + total
        return totals

    return {key: await totals_of(chosen) for key, chosen in selections.items()}


async def _balance_at(
    session: AsyncSession, workspace_id: uuid.UUID, cutoff: date,
    *, primary_currency_hint: Optional[str] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    include_pending: bool = False,
    rates: Optional[RateBook] = None,
) -> float:
    """Get total balance across all open accounts at a specific date, converted to primary currency.

    `primary_currency_hint` lets callers avoid an extra User lookup when they
    already know the workspace's primary currency. `rates` shares the resolved
    rates with the other snapshots of the same read (issue #582).
    """
    totals = await _total_balance_by_currency(
        session, workspace_id, cutoff, account_ids, include_pending=include_pending
    )
    if not totals:
        return 0.0

    primary_currency = primary_currency_hint or get_settings().default_currency
    rates = rates or RateBook(session)

    total = 0.0
    for currency, amount in totals.items():
        if currency == primary_currency:
            total += amount
            continue
        converted, _ = await rates.convert(Decimal(str(amount)), currency, primary_currency)
        total += float(converted)
    return total


def _balance_history_date_expr(accounting_mode: str):
    """Date column used by Balance Evolution.

    In ``accrual`` mode, credit-card spending moves to the bill due date
    (``reporting_date_col('accrual')``), while paired transfers and
    ``treat_as_transfer`` CC repayments stay on ``Transaction.date`` so a
    checking-to-card payment never splits across two months (ADR 0018).
    """
    if accounting_mode != "accrual":
        return Transaction.date
    return case(
        (
            or_(
                Transaction.transfer_pair_id.is_not(None),
                and_(
                    Account.type == "credit_card",
                    Category.treat_as_transfer.is_(True),
                    Transaction.type == "credit",
                ),
            ),
            Transaction.date,
        ),
        else_=reporting_date_col("accrual"),
    )


def _balance_history_tx_date(tx: Transaction, accounting_mode: str) -> date:
    """Python counterpart to ``_balance_history_date_expr`` for loaded rows."""
    if accounting_mode != "accrual":
        return tx.date
    if tx.transfer_pair_id is not None:
        return tx.date
    if (
        tx.account
        and tx.account.type == "credit_card"
        and tx.category
        and tx.category.treat_as_transfer
        and tx.type == "credit"
    ):
        return tx.date
    return reporting_date_value(tx, "accrual")


async def _accrual_straddle_adjustment(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    cutoff: date,
    *,
    primary_currency_hint: Optional[str] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    rates: Optional[RateBook] = None,
) -> float:
    """Adjust a physical ``_balance_at(cutoff)`` onto the accrual timeline.

    ``effective_cutoff = min(cutoff, app_today())`` matches ``_total_balance_by_currency``
    so future months do not double-count with ``carried_forecasts``.
    Subtracts posted non-opening rows that have already happened physically
    (``Transaction.date <= effective_cutoff < eff_col``) and adds rows whose
    accrual date has already arrived (``eff_col <= effective_cutoff < Transaction.date``).
    """
    if account_ids is not None and not account_ids:
        return 0.0

    today = app_today()
    effective_cutoff = min(cutoff, today)
    eff_col = _balance_history_date_expr("accrual")
    signed = signed_amount_expr(Account.currency)
    primary_currency = primary_currency_hint or get_settings().default_currency
    rates = rates or RateBook(session)

    common_filters = [
        Transaction.workspace_id == workspace_id,
        account_counts_in_reports(account_ids),
        Account.is_closed == False,
        Account.type != "loan",
        Transaction.is_ignored == False,
        Transaction.source != "opening_balance",
        or_(
            Transaction.category_id.is_(None),
            Category.is_ignored == False,
        ),
        # An installment a provider balance holds moves the balance on the
        # day of its purchase, in either mode (#2280).
        ~_held_installment_clause(),
    ]

    # When ``cutoff >= today``, ``_total_balance_by_currency`` reads a connected
    # account's provider balance directly without backing out pending charges
    # dated on or before today. Include those connected pending rows in the
    # forward-straddle adjustment so a future-month chart starts before the
    # bill due date and applies the charge on ``eff_col`` instead of day 1.
    forward_status_filter = (
        or_(
            Transaction.status == "posted",
            and_(
                Account.connection_id.is_not(None),
                Transaction.status == "pending",
            ),
        )
        if cutoff >= today
        else Transaction.status == "posted"
    )

    adjustment = 0.0

    forward_rows = await session.execute(
        select(Account.currency, func.sum(signed))
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            *common_filters,
            forward_status_filter,
            Transaction.date <= effective_cutoff,
            eff_col > effective_cutoff,
        )
        .group_by(Account.currency)
    )
    for currency, raw_amount in forward_rows.all():
        amount = raw_amount or 0
        if currency != primary_currency:
            amount, _ = await rates.convert(Decimal(str(amount)), currency, primary_currency)
        adjustment -= float(amount)

    backward_rows = await session.execute(
        select(Account.currency, func.sum(signed))
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            *common_filters,
            Transaction.status == "posted",
            eff_col <= effective_cutoff,
            Transaction.date > effective_cutoff,
        )
        .group_by(Account.currency)
    )
    for currency, raw_amount in backward_rows.all():
        amount = raw_amount or 0
        if currency != primary_currency:
            amount, _ = await rates.convert(Decimal(str(amount)), currency, primary_currency)
        adjustment += float(amount)

    return adjustment


def _balance_row_filters(
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    *,
    account_ids: Optional[list[uuid.UUID]] = None,
    include_pending: bool = False,
    exclude_opening_balance: bool = False,
    month_starts: Optional[list[date]] = None,
    date_col=None,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> list:
    """The rows that move the balance curve, over [start, end) or whole months.

    One definition for the real deltas and for what netting takes off them, so
    the two always look at the same rows. `date_col` is the date the curve puts
    a row on (`_balance_history_date_expr`), `Transaction.date` by default. The
    query must join `Account` and outer-join `Category`.
    """
    day = date_col if date_col is not None else Transaction.date
    date_filters = (
        [
            or_(*[
                and_(day >= window[0], day < window[1])
                for window in (_span(rule, month_start) for month_start in month_starts)
            ])
        ]
        if month_starts is not None
        else [day >= start, day < end]
    )
    return [
        *_balance_eligibility_filters(workspace_id, account_ids),
        *date_filters,
        day <= app_today(),
        *([] if include_pending else [Transaction.status == "posted"]),
        *([Transaction.source != "opening_balance"] if exclude_opening_balance else []),
    ]


def _balance_eligibility_filters(
    workspace_id: uuid.UUID,
    account_ids: Optional[list[uuid.UUID]] = None,
) -> list:
    """Which rows can be in the balance curve at all, whatever their date or
    status: an open account the chart covers, and neither the row nor its
    category ignored. Same joins as `_balance_row_filters`."""
    return [
        Transaction.workspace_id == workspace_id,
        Account.is_closed == False,
        Transaction.is_ignored == False,
        or_(
            Transaction.category_id.is_(None),
            Category.is_ignored == False,
        ),
        account_counts_in_reports(account_ids),
    ]


async def _daily_balance_deltas_by_date(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    *,
    primary_currency_hint: Optional[str] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    include_pending: bool = False,
    exclude_opening_balance: bool = False,
    month_starts: Optional[list[date]] = None,
    rates: Optional[RateBook] = None,
    date_col=None,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> dict[date, float]:
    """Get daily balance deltas for a date range [start, end), keyed by date.

    Computes per-account in native currency (a foreign row counts only once
    ``amount_primary`` was stamped), grouped by date and account currency, then
    converts each currency to primary. This is consistent with
    ``_balance_at`` and avoids per-transaction FX conversion loops.
    """
    signed = signed_amount_expr(Account.currency)
    if month_starts is not None and not month_starts:
        return {}
    effective_date_col = date_col if date_col is not None else Transaction.date
    bucket_date = effective_date_col.label("bucket_date")
    filters = _balance_row_filters(
        workspace_id, start, end,
        account_ids=account_ids,
        include_pending=include_pending,
        exclude_opening_balance=exclude_opening_balance,
        month_starts=month_starts,
        rule=rule,
        date_col=effective_date_col,
    )
    result = await session.execute(
        select(
            bucket_date,
            Account.currency,
            func.sum(signed),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(*filters)
        .group_by(bucket_date, Account.currency)
    )

    primary_currency = primary_currency_hint or get_settings().default_currency
    rates = rates or RateBook(session)
    deltas: dict[date, float] = {}
    for tx_date, currency, raw_amount in result.all():
        amount = raw_amount or 0
        if currency != primary_currency:
            converted, _ = await rates.convert(Decimal(str(amount)), currency, primary_currency)
            amount = converted
        deltas[tx_date] = deltas.get(tx_date, 0.0) + float(amount)
    return deltas


async def _netting_effects_by_date(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    *,
    primary_currency_hint: Optional[str] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    include_pending: bool = False,
    exclude_opening_balance: bool = False,
    month_starts: Optional[list[date]] = None,
    date_col=None,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> dict[date, float]:
    """What netting adds to each day's balance delta, keyed by date.

    The balance curve counts every row whole; "netted" counts a row linked to
    others only for the share that is still its own (ADR 0033), so a dinner
    paid for four moves the line by the user's share, once, and the paybacks
    move it not at all.

    Each allocation moves one amount: what its counterpart's allocated part
    is worth in the counterpart's account, in the primary currency. It comes
    off the counterpart's day and goes onto the anchor's, so the two cancel
    exactly and a settled link leaves the curve where the real balance ends,
    even when the two rows were booked at different rates (the difference is
    real money and stays in the curve, on the anchor's day).

    Each effect lands on the day the curve puts its row on (`date_col`, as in
    `_daily_balance_deltas_by_date`), so in accrual mode a netted card purchase
    takes its linked part out on the bill date, with the purchase itself.

    Reimbursement links are the one kind of netting today. Others join in here.
    """
    from app.services.reimbursement_netting import live_allocations_for, on_a_live_link

    if month_starts is not None and not month_starts:
        return {}
    curve_date = date_col if date_col is not None else Transaction.date
    filters = _balance_row_filters(
        workspace_id, start, end,
        account_ids=account_ids,
        include_pending=include_pending,
        exclude_opening_balance=exclude_opening_balance,
        month_starts=month_starts,
        rule=rule,
        date_col=curve_date,
    )
    result = await session.execute(
        select(Transaction.id, curve_date.label("curve_date"))
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(*filters, ~_held_installment_clause(), on_a_live_link(workspace_id))
    )
    in_curve: dict[uuid.UUID, date] = {tx_id: day for tx_id, day in result.all()}
    # An installment a provider balance holds is in the curve from the day of
    # its purchase, pending or posted (``_installment_purchase_effects_by_date``),
    # so its share moves there too.
    today = app_today()
    held = await session.execute(
        select(
            Transaction.id, Transaction.date,
            Transaction.installment_purchase_date, Transaction.installment_number,
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            *_balance_eligibility_filters(workspace_id, account_ids),
            _held_installment_clause(),
            on_a_live_link(workspace_id),
        )
    )
    for tx_id, row_date, purchase_date, number in held.all():
        purchased = _installment_purchased_on(row_date, purchase_date, number, today)
        if month_starts is not None:
            inside = any(
                lower <= purchased < upper
                for lower, upper in (_span(rule, m) for m in month_starts)
            )
        else:
            inside = start <= purchased < end
        if inside:
            in_curve[tx_id] = purchased
    if not in_curve:
        return {}
    pairs = await live_allocations_for(session, in_curve, workspace_id)

    # Both ends of a link must be able to be in the curve, whatever their date:
    # netting one end whose partner the curve leaves out (a closed account, an
    # ignored row) would move money in and never take it out. A counterpart
    # outside the window still says what its part is worth.
    link_ids = {allocation.counterpart_id for allocation, _ in pairs} | {
        allocation.anchor_id for allocation, _ in pairs
    }
    eligible_rows = await session.execute(
        select(Transaction, Account.currency)
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(Transaction.id.in_(link_ids), *_balance_eligibility_filters(workspace_id, account_ids))
    )
    account_currency_of = {tx.id: (tx, currency) for tx, currency in eligible_rows.all()}

    primary_currency = primary_currency_hint or get_settings().default_currency
    effects: dict[date, float] = {}

    def add(day: date, amount: Decimal) -> None:
        effects[day] = effects.get(day, 0.0) + float(amount)

    for allocation, amount in pairs:
        if (
            allocation.counterpart_id not in account_currency_of
            or allocation.anchor_id not in account_currency_of
        ):
            continue
        counterpart, account_currency = account_currency_of[allocation.counterpart_id]
        full = abs(Decimal(str(counterpart.amount or 0)))
        if not full:
            continue
        in_account = (
            Decimal(str(counterpart.amount))
            if (counterpart.currency or "").upper() == (account_currency or "").upper()
            else Decimal(str(counterpart.amount_account or 0))
        )
        signed = abs(in_account) if counterpart.type == "credit" else -abs(in_account)
        moved = signed * amount / full
        if account_currency != primary_currency:
            moved, _ = await convert(session, moved, account_currency, primary_currency)
        if allocation.counterpart_id in in_curve:
            add(in_curve[allocation.counterpart_id], -moved)
        if allocation.anchor_id in in_curve:
            add(in_curve[allocation.anchor_id], moved)
    return effects


async def _installment_purchase_effects_by_date(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    *,
    primary_currency_hint: Optional[str] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    month_starts: Optional[list[date]] = None,
    rates: Optional[RateBook] = None,
    include_pending: bool = False,
    date_col=None,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> dict[date, float]:
    """What the installments a provider balance holds add to each day of a
    walk over [start, end), in the primary currency.

    A past snapshot of a card whose provider balance holds its installments
    counts each one from the day of its purchase (#2280). A curve that starts
    from such a snapshot and walks the rows day by day takes them on here, on
    the day of the purchase, and takes back the ones the daily deltas
    (``_daily_balance_deltas_by_date`` with the same ``include_pending`` and
    ``date_col``) counted on the day they were billed. It then ends each day
    on that day's snapshot instead of drifting by them. The rows are the ones
    ``_held_installments`` reads, among the accounts the curve covers.
    """
    if month_starts is not None and not month_starts:
        return {}
    today = app_today()
    curve_date = date_col if date_col is not None else Transaction.date
    first = min(_span(rule, m)[0] for m in month_starts) if month_starts else start
    result = await session.execute(
        select(
            Transaction.date,
            curve_date.label("curve_date"),
            Transaction.installment_purchase_date,
            Transaction.installment_number,
            Transaction.status,
            Account.currency,
            signed_amount_expr(Account.currency),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            *_balance_eligibility_filters(workspace_id, account_ids),
            _held_installment_clause(),
            or_(Transaction.date >= first, curve_date >= first),
        )
    )

    def in_window(day: date) -> bool:
        if month_starts is None:
            return start <= day < end
        return any(
            lower <= day < upper
            for lower, upper in (_span(rule, month_start) for month_start in month_starts)
        )

    # Summed per day and currency before converting, as the daily deltas are,
    # so the rounding matches the snapshot the curve ends on.
    native: dict[tuple[date, str], Decimal] = {}

    def add(day: date, currency: str, amount: Decimal) -> None:
        key = (day, currency)
        native[key] = native.get(key, Decimal("0")) + amount

    for row_date, billed, purchase_date, number, status, currency, signed in result.all():
        amount = Decimal(str(signed or 0))
        purchased = _installment_purchased_on(row_date, purchase_date, number, today)
        if in_window(purchased):
            add(purchased, currency, amount)
        counted = (include_pending or status == "posted") and billed <= today
        if counted and in_window(billed):
            add(billed, currency, -amount)

    primary_currency = primary_currency_hint or get_settings().default_currency
    rates = rates or RateBook(session)
    effects: dict[date, float] = {}
    for (day, currency), amount in native.items():
        if not amount:
            continue
        if currency != primary_currency:
            amount, _ = await rates.convert(amount, currency, primary_currency)
        effects[day] = effects.get(day, 0.0) + float(amount)
    return effects


async def _daily_deltas(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    *,
    primary_currency_hint: Optional[str] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    include_pending: bool = False,
    exclude_opening_balance: bool = False,
    rates: Optional[RateBook] = None,
    date_col=None,
) -> dict[int, float]:
    """Daily balance deltas for [start, end), keyed by the day's place in it.

    The first day is 1, so for a calendar month the key is the day of the month.
    """
    by_date = await _daily_balance_deltas_by_date(
        session,
        workspace_id,
        start,
        end,
        primary_currency_hint=primary_currency_hint,
        account_ids=account_ids,
        include_pending=include_pending,
        exclude_opening_balance=exclude_opening_balance,
        rates=rates,
        date_col=date_col,
    )
    return {(tx_date - start).days + 1: amount for tx_date, amount in by_date.items()}


def _baseline_from_deltas(
    deltas: dict[date, float],
    month_starts: list[date],
    target_days: int,
    today: date,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> list[DailyBaseline]:
    """Per-day median and P25/P75 of cumulative change across months with data."""
    by_day: dict[int, list[float]] = {}
    for month_start in month_starts:
        month_start, month_end = _span(rule, month_start)
        days = (month_end - month_start).days
        if any(month_start <= d < month_end for d in deltas):
            cumulative = []
            running = 0.0
            for day in range(1, days + 1):
                running += deltas.get(month_start + timedelta(days=day - 1), 0.0)
                cumulative.append(running)
            for day in range(1, target_days + 1):
                source_day = _source_day(day, target_days, days)
                # Days after today have no data yet; don't carry the balance flat.
                if month_start + timedelta(days=source_day - 1) > today:
                    continue
                by_day.setdefault(day, []).append(cumulative[source_day - 1])

    baseline = []
    for day in range(1, target_days + 1):
        values = sorted(by_day.get(day, []))
        if len(values) < 2:
            baseline.append(DailyBaseline(day=day))
            continue
        baseline.append(DailyBaseline(
            day=day,
            median=round(_percentile(values, 0.5), 2),
            lower_quartile=(
                round(_percentile(values, 0.25), 2)
                if len(values) >= BASELINE_MIN_MONTHS else None
            ),
            upper_quartile=(
                round(_percentile(values, 0.75), 2)
                if len(values) >= BASELINE_MIN_MONTHS else None
            ),
        ))
    return baseline

def _source_day(day: int, target_days: int, source_days: int) -> int:
    """Map a day of the target month onto a source month of a different length.

    Days up to the anchor match by calendar day; the tail is stretched linearly so
    the last day always maps to the last day (month-end income lines up). A
    financial month can be shorter than the anchor, so the anchor stays below
    both lengths.
    """
    anchor = min(_TAIL_ANCHOR, target_days - 1, source_days - 1)
    if day <= anchor or target_days == source_days:
        return min(day, source_days)
    frac = (day - anchor) / (target_days - anchor)
    return min(source_days, round(anchor + frac * (source_days - anchor)))


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile of a non-empty sorted list, q in [0, 1]."""
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _months_before(month: date, count: int) -> list[date]:
    months = []
    cursor = month.replace(day=1)
    for _ in range(count):
        cursor = (cursor - timedelta(days=1)).replace(day=1)
        months.append(cursor)
    return list(reversed(months))


def _normalize_comparison_months(
    comparison_months: Optional[list[date]], viewed_month: date
) -> list[date]:
    if comparison_months is None:
        return _months_before(viewed_month, BASELINE_MONTHS)
    if not comparison_months:
        raise ValueError("At least one comparison month is required")

    months = sorted({month.replace(day=1) for month in comparison_months})
    if len(months) > 24:
        raise ValueError("A maximum of 24 comparison months is allowed")
    if any(month >= viewed_month for month in months):
        raise ValueError("Comparison months must be before the viewed month")
    return months


async def get_balance_history_months(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: Optional[list[uuid.UUID]] = None,
    accounting_mode: Optional[str] = None,
) -> list[str]:
    """The months ("YYYY-MM") with posted data the chart can compare to.

    `accounting_mode` spares the read when the caller already has it.
    """
    if account_ids is not None and not account_ids:
        return []

    if accounting_mode is None:
        accounting_mode = await get_credit_card_accounting_mode(session)
    date_col = _balance_history_date_expr(accounting_mode)
    rule = await financial_month.load_rule(session, workspace_id)
    today = app_today()
    if rule == financial_month.DEFAULT_RULE:
        group_by = [extract("year", date_col), extract("month", date_col)]
    else:
        # The CASE key needs the window it covers: back to the oldest row.
        # Joined as below: in accrual mode the date expression reads the
        # account and the category, which may be absent.
        oldest_day = (await session.execute(
            select(func.min(date_col))
            .select_from(Transaction)
            .join(Account, Transaction.account_id == Account.id)
            .outerjoin(Category, Transaction.category_id == Category.id)
            .where(Transaction.workspace_id == workspace_id)
        )).scalar()
        first_day = min(oldest_day or today, today)
        group_by = [financial_month.key_expression(rule, date_col, first_day, today).label("month")]
    result = await session.execute(
        select(*group_by)
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Account.is_closed == False,
            Account.type != "loan",
            account_counts_in_reports(account_ids),
            date_col <= app_today(),
            Transaction.status == "posted",
            Transaction.is_ignored == False,
            Transaction.source != "opening_balance",
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
        .group_by(*group_by)
        .order_by(*group_by)
    )
    if rule == financial_month.DEFAULT_RULE:
        return [f"{int(year):04d}-{int(month):02d}" for year, month in result.all()]
    return [row[0] for row in result.all() if row[0] is not None]


async def _default_comparison_months(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    viewed_month: date,
    account_ids: Optional[list[uuid.UUID]],
    accounting_mode: str,
) -> Optional[list[date]]:
    """The months with data among the 12 before the viewed one.

    The same months the dashboard picks from `get_balance_history_months`
    when the person chose none, so it can ask for the chart without asking
    for the months first. None (the last 12) when none of them has data.
    """
    first = _months_before(viewed_month, BASELINE_MONTHS)[0]
    months = [
        date(int(value[:4]), int(value[5:7]), 1)
        for value in await get_balance_history_months(
            session, workspace_id, account_ids, accounting_mode
        )
    ]
    selected = [month for month in months if first <= month < viewed_month]
    return selected or None


async def get_balance_history(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    comparison_months: Optional[list[date]] = None,
    netting: bool = True,
) -> BalanceHistory:
    """The month's running balance, with the previous months to compare it to.

    `netting` counts rows linked by reimbursements only for the share that is
    the user's own (ADR 0033) instead of the money that passed through the
    accounts. It applies only to the whole workspace: a subset of accounts
    cannot say which side of a link it holds, so a filtered chart stays real.
    `BalanceHistory.netted` says whether it was applied.
    """
    today = app_today()
    rule = await financial_month.load_rule(session, workspace_id)
    span = financial_month.resolve(rule, month or None, today)
    # Months are chosen by key (its first day); their rows are read over spans.
    viewed_key = financial_month.key_date(span)
    month_start, month_end = span.start, span.end + timedelta(days=1)
    accounting_mode = await get_credit_card_accounting_mode(session)
    date_col = _balance_history_date_expr(accounting_mode)

    if comparison_months is None:
        comparison_months = await _default_comparison_months(
            session, workspace_id, viewed_key, account_ids, accounting_mode
        )
    selected_comparison_months = _normalize_comparison_months(
        comparison_months, viewed_key
    )
    comparison_starts = [
        financial_month.span_of_key(rule, f"{key.year:04d}-{key.month:02d}").start
        for key in selected_comparison_months
    ]

    is_current = month_start <= today < month_end
    days_in_month = (month_end - month_start).days
    cutoff_day = (today - month_start).days + 1 if is_current else days_in_month

    def day_of(day: date) -> int:
        return (day - month_start).days + 1

    # Look up the user's primary currency once so the helpers can avoid
    # re-querying.
    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency

    # Loans are long-term debt: they count in net worth, not in the money this
    # curve tracks, so it leaves them out (like the sidebar accounts total).
    loan_ids = set((await session.execute(
        select(Account.id).where(Account.workspace_id == workspace_id, Account.type == "loan")
    )).scalars())
    balance_account_ids = account_ids
    if loan_ids:
        if account_ids is None:
            balance_account_ids = list((await session.execute(
                select(Account.id).where(
                    Account.workspace_id == workspace_id,
                    Account.type != "loan",
                    Account.exclude_from_reports == False,
                )
            )).scalars())
        else:
            balance_account_ids = [i for i in account_ids if i not in loan_ids]

    netted = netting and account_ids is None

    async def netting_effects(start: date, end: date, **kwargs) -> dict[date, float]:
        if not netted:
            return {}
        return await _netting_effects_by_date(
            session, workspace_id, start, end,
            primary_currency_hint=primary_currency, account_ids=balance_account_ids,
            exclude_opening_balance=True, date_col=date_col, rule=rule, **kwargs,
        )

    async def purchase_effects(start: date, end: date, **kwargs) -> dict[date, float]:
        return await _installment_purchase_effects_by_date(
            session, workspace_id, start, end,
            primary_currency_hint=primary_currency, account_ids=balance_account_ids,
            rates=rates, date_col=date_col, rule=rule, **kwargs,
        )

    def with_effects(
        deltas: dict[int, float], effects: dict[date, float], start: date
    ) -> dict[int, float]:
        merged = dict(deltas)
        for effect_date, effect in effects.items():
            index = (effect_date - start).days + 1
            merged[index] = merged.get(index, 0.0) + effect
        return merged

    # Every conversion below uses today's rate, so one book answers them all.
    rates = RateBook(session)

    # Starting balances. Netting moves money between days, so what it moved
    # before the month starts is part of where the month begins.
    current_start = await _balance_at(
        session, workspace_id, month_start - timedelta(days=1),
        primary_currency_hint=primary_currency, account_ids=balance_account_ids,
        rates=rates,
    )
    if accounting_mode == "accrual":
        current_start += await _accrual_straddle_adjustment(
            session,
            workspace_id,
            month_start - timedelta(days=1),
            primary_currency_hint=primary_currency,
            account_ids=balance_account_ids,
            rates=rates,
        )
    current_start += sum((await netting_effects(date.min, month_start)).values())

    # Daily deltas from real transactions
    current_deltas = await _daily_deltas(
        session, workspace_id, month_start, month_end,
        primary_currency_hint=primary_currency, account_ids=balance_account_ids,
        exclude_opening_balance=True, rates=rates, date_col=date_col,
    )
    current_deltas = with_effects(
        current_deltas, await netting_effects(month_start, month_end), month_start
    )
    current_deltas = with_effects(
        current_deltas, await purchase_effects(month_start, month_end), month_start
    )

    comparison = None
    comparison_month = None
    comparison_opening_balance = None
    baseline: list[DailyBaseline] = []
    if len(selected_comparison_months) == 1:
        comparison_month = selected_comparison_months[0]
        comparison_start, comparison_end = _span(rule, comparison_starts[0])
        comparison_opening_balance = await _balance_at(
            session,
            workspace_id,
            comparison_start - timedelta(days=1),
            primary_currency_hint=primary_currency,
            account_ids=balance_account_ids,
            rates=rates,
        )
        if accounting_mode == "accrual":
            comparison_opening_balance += await _accrual_straddle_adjustment(
                session,
                workspace_id,
                comparison_start - timedelta(days=1),
                primary_currency_hint=primary_currency,
                account_ids=balance_account_ids,
                rates=rates,
            )
        comparison_opening_balance += sum(
            (await netting_effects(date.min, comparison_start)).values()
        )
        comparison_deltas = await _daily_deltas(
            session,
            workspace_id,
            comparison_start,
            comparison_end,
            primary_currency_hint=primary_currency,
            account_ids=balance_account_ids,
            exclude_opening_balance=True,
            rates=rates,
            date_col=date_col,
        )
        # A month whose only change is a purchase's future installments still
        # moves the curve (#2280), so they count before asking for data.
        comparison_deltas = with_effects(
            comparison_deltas,
            await purchase_effects(comparison_start, comparison_end),
            comparison_start,
        )
        if comparison_deltas:
            comparison_deltas = with_effects(
                comparison_deltas,
                await netting_effects(comparison_start, comparison_end),
                comparison_start,
            )
            comparison = []
            comparison_balance = comparison_opening_balance
            comparison_days = (comparison_end - comparison_start).days
            for day in range(1, comparison_days + 1):
                comparison_balance += comparison_deltas.get(day, 0.0)
                is_future = comparison_start + timedelta(days=day - 1) > today
                comparison.append(DailyBalance(
                    day=day,
                    balance=None if is_future else round(comparison_balance, 2),
                ))
    else:
        baseline_deltas = await _daily_balance_deltas_by_date(
            session,
            workspace_id,
            comparison_starts[0],
            _span(rule, comparison_starts[-1])[1],
            primary_currency_hint=primary_currency,
            account_ids=balance_account_ids,
            exclude_opening_balance=True,
            month_starts=comparison_starts,
            rates=rates,
            date_col=date_col,
            rule=rule,
        )
        for effect_date, effect in (await netting_effects(
            comparison_starts[0],
            _span(rule, comparison_starts[-1])[1],
            month_starts=comparison_starts,
        )).items():
            baseline_deltas[effect_date] = baseline_deltas.get(effect_date, 0.0) + effect
        for effect_date, effect in (await purchase_effects(
            comparison_starts[0],
            _span(rule, comparison_starts[-1])[1],
            month_starts=comparison_starts,
        )).items():
            baseline_deltas[effect_date] = baseline_deltas.get(effect_date, 0.0) + effect
        baseline = _baseline_from_deltas(
            baseline_deltas, comparison_starts, days_in_month, today, rule
        )

    async def forecast_netting_shares(transactions: list[Transaction]) -> dict[uuid.UUID, float]:
        """The share of each pending or future row that still counts, as a float."""
        from app.services.reimbursement_netting import reimbursement_share_fractions

        shares = await reimbursement_share_fractions(session, transactions)
        return {tx_id: float(share) for tx_id, share in shares.items()}

    # Recurring projections for future days of current month (converted to primary currency)
    proj_deltas: dict[int, float] = {}
    if month_end > today:
        # A future month's chart starts from the posted-only current balance.
        # Carry forecast rows dated before that month into its projected
        # opening position. Connected accounts are the one exception: their
        # provider snapshot is authoritative and may already include pending
        # rows dated today or earlier.
        if month_start > today:
            carried_forecasts = await _get_forecast_transactions(
                session, workspace_id, date.min, month_start, balance_account_ids,
                range_date_col=date_col,
                future_date_col=date_col,
            )
            carried_shares = await forecast_netting_shares(carried_forecasts) if netted else {}
            for tx in carried_forecasts:
                if tx.is_ignored or (tx.category and tx.category.is_ignored):
                    continue
                if _is_held_installment(tx):
                    # The starting balance holds it since its purchase, and
                    # the netting before the month its share (#2280).
                    continue
                if (
                    tx.account
                    and tx.account.connection_id
                    and tx.status == "pending"
                    and tx.date <= today
                    and _balance_history_tx_date(tx, accounting_mode) <= today
                ):
                    # The snapshot already holds the whole row. Netting still
                    # takes the linked part of it out, or the anchor's share
                    # (counted in the starting balance above) and the row
                    # itself would both stay in.
                    if tx.id in carried_shares:
                        current_start += (carried_shares[tx.id] - 1.0) * await _signed_forecast_amount_primary(
                            session, tx, primary_currency, rates=rates
                        )
                    continue
                current_start += carried_shares.get(tx.id, 1.0) * await _signed_forecast_amount_primary(
                    session, tx, primary_currency, rates=rates
                )

        proj_start = max(month_start, today + timedelta(days=1))
        forecast_transactions = await _get_forecast_transactions(
            session,
            workspace_id,
            proj_start,
            month_end,
            balance_account_ids,
            range_date_col=date_col,
            future_date_col=date_col,
        )
        forecast_shares = await forecast_netting_shares(forecast_transactions) if netted else {}
        for tx in forecast_transactions:
            if tx.is_ignored or (tx.category and tx.category.is_ignored):
                continue
            if _is_held_installment(tx):
                # Counted from its purchase by the start or the purchase
                # effects, its share by the netting effects (#2280).
                continue
            amount = _signed_transaction_amount(tx) * forecast_shares.get(tx.id, 1.0)
            if (
                tx.account
                and tx.account.connection_id
                and tx.status == "pending"
                and tx.date <= today
                and _balance_history_tx_date(tx, accounting_mode) <= today
            ):
                continue
            converted, _ = await rates.convert(
                Decimal(str(amount)),
                tx.account.currency if tx.account else tx.currency,
                primary_currency,
            )
            eff_day = day_of(_balance_history_tx_date(tx, accounting_mode))
            proj_deltas[eff_day] = proj_deltas.get(eff_day, 0) + float(converted)

        projections = await _get_recurring_projections(
            session, workspace_id, proj_start, month_end, account_ids,
            accounting_mode=accounting_mode,
        )
        for proj in projections:
            if proj["account_id"] in loan_ids:
                continue
            day = day_of(proj["date"])
            proj_converted, _ = await rates.convert(
                Decimal(str(proj["amount"])), proj["currency"], primary_currency,
            )
            amount = float(proj_converted)
            signed = amount if proj["type"] == "credit" else -amount
            proj_deltas[day] = proj_deltas.get(day, 0) + signed

    # Build current month daily balances
    current_daily = []
    balance = current_start
    for day in range(1, days_in_month + 1):
        balance += current_deltas.get(day, 0) + proj_deltas.get(day, 0)
        current_daily.append(DailyBalance(
            day=day,
            balance=round(balance, 2) if day <= cutoff_day else None,
        ))

    return BalanceHistory(
        current=current_daily,
        netted=netted,
        opening_balance=round(current_start, 2),
        baseline=baseline,
        comparison=comparison,
        comparison_months=[value.strftime("%Y-%m") for value in selected_comparison_months],
        comparison_month=(
            comparison_month.strftime("%Y-%m") if comparison_month else None
        ),
        comparison_opening_balance=(
            round(comparison_opening_balance, 2)
            if comparison_opening_balance is not None else None
        ),
    )
