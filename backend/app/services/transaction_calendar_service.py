import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, Optional, cast

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.core.currency import same_currency
from app.models.account import Account
from app.models.category import Category
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.transaction_calendar import (
    TransactionCalendarDay,
    TransactionCalendarItem,
    TransactionCalendarResponse,
)
from app.services.dashboard_service import (
    _balance_at,
    _daily_balance_deltas_by_date,
    _get_forecast_transactions,
    _installment_purchase_effects_by_date,
    _is_held_installment,
)
from app.services._query_filters import (
    line_cents,
    line_cents_after_share,
    pnl_direction,
    reporting_date_col,
    reporting_date_value,
)
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.fx_rate_service import convert as fx_convert
from app.services.viewer_currency import ViewerCurrency, viewer_currency
from app.services.recurring_transaction_service import (
    MAX_EFFECTIVE_SHIFT_DAYS,
    effective_date_for,
    get_occurrences_in_range,
    occurrence_rules,
)


async def get_transaction_calendar(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    account_ids: Optional[list[uuid.UUID]] = None,
    date_basis: Literal["reporting", "bank"] = "reporting",
) -> TransactionCalendarResponse:
    """Build a read-only month-grid transaction calendar.

    The calendar shows posted/manual transactions plus virtual recurring
    occurrences. Virtual rows are never persisted; they only affect the daily
    projected ending balance returned by this read endpoint.
    """
    if month is None:
        month = app_today().replace(day=1)
    month_start = month.replace(day=1)
    if month_start.month == 12:
        month_end = month_start.replace(year=month_start.year + 1, month=1)
    else:
        month_end = month_start.replace(month=month_start.month + 1)

    # Sunday-start grid to match the existing mock/reference. The response
    # includes spillover days so frontend layout does not need to make extra
    # balance queries for previous/next month cells.
    grid_start = month_start - timedelta(days=(month_start.weekday() + 1) % 7)
    last_month_day = month_end - timedelta(days=1)
    grid_end = last_month_day + timedelta(days=6 - ((last_month_day.weekday() + 1) % 7) + 1)

    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency
    # Another member's row is stamped in their display currency; the day
    # panel shows it in the viewer's, like the list (#269, #440).
    viewer = await viewer_currency(session, primary_currency)
    accounting_mode = (
        await get_credit_card_accounting_mode(session)
        if date_basis == "reporting"
        else "cash"
    )
    activity_date_col = (
        reporting_date_col(accounting_mode)
        if date_basis == "reporting"
        else Transaction.date
    )

    requested_account_ids = account_ids
    if requested_account_ids is not None and len(requested_account_ids) == 0:
        return _empty_calendar(
            month_start, grid_start, grid_end, primary_currency, requested_account_ids
        )

    days = {
        d: TransactionCalendarDay(
            date=d,
            in_month=month_start <= d < month_end,
            ending_balance=0.0,
        )
        for d in _date_range(grid_start, grid_end)
    }

    start_balance = await _balance_at(
        session,
        workspace_id,
        grid_start - timedelta(days=1),
        primary_currency_hint=primary_currency,
        account_ids=requested_account_ids,
        include_pending=True,
    )

    # A future calendar month starts after today's current balance. Carry real
    # forecast rows that fall in the gap into the projected seed, just like
    # virtual recurring occurrences are carried below.
    if grid_start > app_today():
        before_grid_rows = await _get_forecast_transactions(
            session, workspace_id, app_today() + timedelta(days=1), grid_start,
            requested_account_ids,
        )
        for tx in before_grid_rows:
            if tx.is_ignored or (tx.category and tx.category.is_ignored):
                continue
            if _is_held_installment(tx):
                # Today's provider balance already holds it.
                continue
            start_balance += await _signed_balance_delta_primary(
                session, tx, primary_currency
            )

    actual_rows = await _load_actual_transactions(
        session,
        workspace_id,
        grid_start,
        grid_end,
        requested_account_ids,
        activity_date_col,
    )
    balance_deltas = await _daily_balance_deltas_by_date(
        session,
        workspace_id,
        grid_start,
        grid_end,
        primary_currency_hint=primary_currency,
        account_ids=requested_account_ids,
    )
    # The seed leaves out the future installments of purchases made inside
    # the grid (#2280); they join the walk on the day of the purchase.
    for effect_date, effect in (await _installment_purchase_effects_by_date(
        session, workspace_id, grid_start, grid_end,
        primary_currency_hint=primary_currency, account_ids=requested_account_ids,
    )).items():
        balance_deltas[effect_date] = balance_deltas.get(effect_date, 0.0) + effect
    for tx in actual_rows:
        activity_date = _activity_date(tx, date_basis, accounting_mode)
        if activity_date not in days:
            continue
        day = days[activity_date]
        amount_primary = await _viewer_primary_amount(session, viewer, tx, primary_currency)

        parts = _category_parts(tx)
        is_transfer = _is_transfer_item(tx, parts)
        ignored = bool(tx.is_ignored or (tx.category and tx.category.is_ignored))
        if not ignored and not tx.exclude_from_pnl:
            # A split row lands part by part: its transfer-like parts in the
            # transfer bucket, the rest in income or expense.
            for (category, ratio), part_amount in zip(parts, _part_amounts(tx, amount_primary)):
                if _is_transfer_part(tx, category):
                    transfer_delta = (
                        await _signed_balance_delta_primary(session, tx, primary_currency)
                    ) * ratio
                    day.transfer_net += transfer_delta
                    day.actual_transfer_net += transfer_delta
                    day.has_transfer = True
                elif tx.source != "opening_balance":
                    if pnl_direction(tx.type, category) == "income":
                        day.income += part_amount
                        day.actual_income += part_amount
                        day.has_income = True
                    else:
                        # Money back on a spending category takes off it (#1177).
                        if tx.type == "credit":
                            part_amount = -part_amount
                        day.expense += part_amount
                        day.actual_expense += part_amount
                        day.has_expense = True

        day.actual_count += 1
        day.items.append(
            _actual_item(tx, activity_date, amount_primary, is_transfer, ignored)
        )

    # Like the dashboard and the reports, a view filtered to some accounts
    # keeps linked rows whole: a link may cross accounts the filter leaves out.
    nets_reimbursements = requested_account_ids is None
    if nets_reimbursements:
        await _net_reimbursements(
            session,
            days,
            workspace_id,
            user_id,
            primary_currency,
            grid_start,
            grid_end,
            activity_date_col,
            use_effective_date=date_basis == "reporting" and accounting_mode == "accrual",
        )

    forecast_rows = await _get_forecast_transactions(
        session,
        workspace_id,
        grid_start,
        grid_end,
        requested_account_ids,
        range_date_col=activity_date_col,
        future_date_col=Transaction.date,
    )
    # A pending or future row on a reimbursement link counts only the share
    # the link leaves it, as in the dashboard's projection (ADR 0033).
    from app.services.reimbursement_netting import reimbursement_share_fractions

    reimbursed = (
        await reimbursement_share_fractions(
            session, forecast_rows, clamp=True, in_primary=True,
            primary_currency=primary_currency,
        )
        if nets_reimbursements
        else {}
    )
    hidden_forecast_principals = await _hidden_mortgage_principal_ids(
        session, forecast_rows, requested_account_ids
    )
    forecast_deltas: dict[date, float] = {}
    for tx in forecast_rows:
        activity_date = _activity_date(tx, date_basis, accounting_mode)
        if activity_date not in days:
            continue
        day = days[activity_date]
        amount_primary = await _viewer_primary_amount(session, viewer, tx, primary_currency)
        share = reimbursed.get(tx.id, Decimal("1"))
        counted_primary = amount_primary * float(share)
        parts = _category_parts(tx)
        is_transfer = _is_transfer_item(tx, parts)
        ignored = bool(tx.is_ignored or (tx.category and tx.category.is_ignored))
        if not ignored and not tx.exclude_from_pnl:
            for (category, ratio), counted_part in zip(parts, _part_amounts(tx, amount_primary, share)):
                if _is_transfer_part(tx, category):
                    delta = (
                        await _signed_balance_delta_primary(session, tx, primary_currency)
                    ) * ratio
                    day.transfer_net += delta
                    day.projected_transfer_net += delta
                    day.has_transfer = True
                elif not counted_primary:
                    continue
                elif pnl_direction(tx.type, category) == "income":
                    day.income += counted_part
                    day.projected_income += counted_part
                    day.has_income = True
                else:
                    spent = -counted_part if tx.type == "credit" else counted_part
                    day.expense += spent
                    day.projected_expense += spent
                    day.has_expense = True
        if tx.id not in hidden_forecast_principals:
            day.projected_count += 1
            day.items.append(
                _forecast_item(tx, activity_date, amount_primary, is_transfer, ignored)
            )

        # Forecast rows are excluded from actual deltas but included in the
        # projected walk. The seed already contains forecast rows before the
        # grid; rows inside the grid are applied here. An installment a
        # provider balance holds is in the seed or the purchase effects from
        # the day of its purchase (#2280), so it stays a calendar item only.
        if not ignored and not _is_held_installment(tx):
            forecast_deltas[tx.date] = forecast_deltas.get(tx.date, 0.0) + await _signed_balance_delta_primary(
                session, tx, primary_currency
            )

    projected_items, projected_deltas, carried_projected_delta = await _project_recurring_items(
        session,
        workspace_id,
        primary_currency,
        grid_start,
        grid_end,
        requested_account_ids,
    )
    start_balance += carried_projected_delta
    for item, signed_delta, parts in projected_items:
        day = days[item.date]
        # Ignored projections stay out of every aggregate, exactly like ignored
        # actuals: out of the activity buckets here, and out of the balance deltas
        # built in _project_recurring_items. A recurring the user chose to ignore
        # must not move a projected balance that will not move once it posts.
        if not item.is_ignored:
            # A split template lands part by part, like a split actual.
            for category, part_delta in parts:
                if category and category.treat_as_transfer:
                    day.transfer_net += part_delta
                    day.projected_transfer_net += part_delta
                    day.has_transfer = True
                elif pnl_direction(item.type, category) == "income":
                    day.income += part_delta
                    day.projected_income += part_delta
                    day.has_income = True
                else:
                    # A debit's delta is negative; money back is positive.
                    day.expense -= part_delta
                    day.projected_expense -= part_delta
                    day.has_expense = True
        day.projected_count += 1
        day.items.append(item)

    for delta_date, delta in projected_deltas.items():
        balance_deltas[delta_date] = balance_deltas.get(delta_date, 0.0) + delta
    for delta_date, delta in forecast_deltas.items():
        balance_deltas[delta_date] = balance_deltas.get(delta_date, 0.0) + delta

    running = start_balance
    response_days: list[TransactionCalendarDay] = []
    for d in _date_range(grid_start, grid_end):
        running += balance_deltas.get(d, 0.0)
        day = days[d]
        day.ending_balance = round(running, 2)
        day.income = round(day.income, 2)
        day.expense = round(day.expense, 2)
        day.transfer_net = round(day.transfer_net, 2)
        day.actual_income = round(day.actual_income, 2)
        day.actual_expense = round(day.actual_expense, 2)
        day.actual_transfer_net = round(day.actual_transfer_net, 2)
        day.projected_income = round(day.projected_income, 2)
        day.projected_expense = round(day.projected_expense, 2)
        day.projected_transfer_net = round(day.projected_transfer_net, 2)
        day.items.sort(key=lambda item: (item.kind != "actual", item.type, item.description.lower()))
        response_days.append(day)

    return TransactionCalendarResponse(
        month=month_start.strftime("%Y-%m"),
        currency=primary_currency,
        account_ids=requested_account_ids,
        days=response_days,
    )


def _empty_calendar(
    month_start: date,
    grid_start: date,
    grid_end: date,
    primary_currency: str,
    account_ids: list[uuid.UUID],
) -> TransactionCalendarResponse:
    return TransactionCalendarResponse(
        month=month_start.strftime("%Y-%m"),
        currency=primary_currency,
        account_ids=account_ids,
        days=[
            TransactionCalendarDay(
                date=d,
                in_month=month_start <= d < _next_month(month_start),
                ending_balance=0.0,
            )
            for d in _date_range(grid_start, grid_end)
        ],
    )


def _next_month(month_start: date) -> date:
    if month_start.month == 12:
        return month_start.replace(year=month_start.year + 1, month=1)
    return month_start.replace(month=month_start.month + 1)


def _date_range(start: date, end: date):
    current = start
    while current < end:
        yield current
        current += timedelta(days=1)


def _visible_mortgage_principal_clause(account_ids: Optional[list[uuid.UUID]]):
    """Hide synthetic principal repayments whose linked payer is also in view.

    In a combined view (all accounts, or a selection that includes the paying
    account), the payer's full mortgage expense is already shown so omitting
    the synthetic principal leg avoids duplicates. When filtering to the loan
    without its payer, keep the principal repayment visible so daily ending
    balance changes still have a matching transaction row.
    """
    if account_ids is None:
        return Transaction.source != MORTGAGE_PRINCIPAL_SOURCE
    payment_tx = aliased(Transaction)
    payer_in_view = exists(
        select(1)
        .select_from(MortgagePaymentAllocation)
        .join(payment_tx, payment_tx.id == MortgagePaymentAllocation.payment_transaction_id)
        .where(
            MortgagePaymentAllocation.loan_transaction_id == Transaction.id,
            payment_tx.account_id.in_(account_ids),
        )
    )
    return or_(Transaction.source != MORTGAGE_PRINCIPAL_SOURCE, ~payer_in_view)


async def _hidden_mortgage_principal_ids(
    session: AsyncSession,
    rows: Sequence[Transaction],
    account_ids: Optional[list[uuid.UUID]],
) -> set[uuid.UUID]:
    principal_ids = [tx.id for tx in rows if tx.source == MORTGAGE_PRINCIPAL_SOURCE]
    if not principal_ids:
        return set()
    if account_ids is None:
        return set(principal_ids)
    payment_tx = aliased(Transaction)
    result = await session.execute(
        select(MortgagePaymentAllocation.loan_transaction_id)
        .join(payment_tx, payment_tx.id == MortgagePaymentAllocation.payment_transaction_id)
        .where(
            MortgagePaymentAllocation.loan_transaction_id.in_(principal_ids),
            payment_tx.account_id.in_(account_ids),
        )
    )
    return {row[0] for row in result.all() if row[0] is not None}


async def _load_actual_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    account_ids: Optional[list[uuid.UUID]],
    activity_date_col,
) -> list[Transaction]:
    stmt = (
        select(Transaction)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.workspace_id == workspace_id,
            activity_date_col >= start,
            activity_date_col < end,
            Transaction.date <= app_today(),
            Transaction.status == "posted",
            _visible_mortgage_principal_clause(account_ids),
        )
        .options(
            selectinload(Transaction.account),
            selectinload(Transaction.category),
            selectinload(Transaction.payee_entity),
        )
        .order_by(activity_date_col.asc(), Transaction.created_at.asc())
    )
    if account_ids is not None:
        stmt = stmt.where(Transaction.account_id.in_(account_ids))
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _net_reimbursements(
    session: AsyncSession,
    days: dict[date, TransactionCalendarDay],
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    primary_currency: str,
    start: date,
    end: date,
    activity_date_col,
    *,
    use_effective_date: bool,
) -> None:
    """Take reimbursement allocations off the days' posted activity (ADR 0033).

    The same parts the dashboard subtracts: a payback's allocated part leaves
    its own day's income, and the same amount leaves the purchase's day's
    expense. Balances keep every row whole, so only the activity buckets move.
    """
    from app.services.reimbursement_netting import reimbursement_offset_parts

    from app.services._query_filters import money_back_ids

    extra_filters = [Transaction.date <= app_today()]
    touched: set[date] = set()
    parts = await reimbursement_offset_parts(
        session, user_id, start, end,
        use_effective_date=use_effective_date,
        primary_currency=primary_currency,
        workspace_id=workspace_id,
        date_expr=activity_date_col,
        extra_filters=extra_filters,
        # The calendar lists posted rows by bank date up to today, whatever
        # their reporting date; the filter above keeps the same rows.
        cutoff=end,
    )
    # A money-back credit sits in the expense bucket, negated (#1177), so
    # what comes off it comes off there with the sign turned, as on the
    # dashboard (owner_split_offset).
    money_back = await money_back_ids(
        session, [part.category_id for part in parts if part.type == part.row_type == "credit"]
    )
    for part in parts:
        day = days.get(_as_date(part.label))
        if day is None:
            continue
        amount = float(part.amount)
        if part.type != "credit":
            day.expense -= amount
            day.actual_expense -= amount
        elif part.row_type == "credit" and part.category_id in money_back:
            day.expense += amount
            day.actual_expense += amount
        else:
            day.income -= amount
            day.actual_income -= amount
        touched.add(day.date)
    for d in touched:
        day = days[d]
        day.has_income = round(day.income, 2) != 0
        day.has_expense = round(day.expense, 2) != 0


def _as_date(value) -> Optional[date]:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return None


def _category_parts(tx: Transaction) -> list[tuple[Optional[Category], float]]:
    """`(category, share)` for each part of `tx`: one part for a plain row,
    one per category line for a row split across categories."""
    total = abs(float(tx.amount or 0))
    if not tx.has_category_lines or not tx.category_lines or not total:
        return [(tx.category, 1.0)]
    # A line cannot be saved in an ignored category, but the category can be
    # ignored while the split is being saved; leave that part out, as the
    # shared P/L filters do.
    return [
        (line.category, float(line.amount) / total)
        for line in tx.category_lines
        if not (line.category and line.category.is_ignored)
    ]


def _split_cents(amount: float, lines: Sequence) -> list[float]:
    """`amount` over a split's lines in the cents the totals read for each
    (`line_cents`), for the lines `_category_parts` keeps. Rounding each
    part on its own can tip a cent the wrong way when the parts land in
    opposite buckets (a credit split between income and money back)."""
    cents = line_cents(
        Decimal(str(round(amount, 2))), [Decimal(str(line.amount)) for line in lines]
    )
    return [
        float(part)
        for line, part in zip(lines, cents)
        if not (line.category and line.category.is_ignored)
    ]


def _part_amounts(tx: Transaction, amount: float, share: Decimal = Decimal("1")) -> list[float]:
    """`share` of `amount`, what the whole of `tx` is worth, for each part of
    `_category_parts(tx)`, in its order. What a reimbursement leaves out comes
    off each line's own cents, as the posted netting does: splitting the
    remainder instead can land a cent on the other side."""
    if not tx.has_category_lines or not tx.category_lines or not tx.amount:
        return [amount * float(share)]
    if share == 1:
        return _split_cents(amount, tx.category_lines)
    cents = line_cents_after_share(tx, Decimal(str(round(amount, 2))), share)
    return [
        float(part)
        for line, part in zip(tx.category_lines, cents)
        if not (line.category and line.category.is_ignored)
    ]


def _is_transfer_part(tx: Transaction, category: Optional[Category]) -> bool:
    """Whether one part of the row moves money between two accounts.

    The same rule as `_query_filters.is_transfer`: a linked pair leg or a
    transfer category. `source == "transfer"` alone is not one. A transfer is
    always written as two legs, so a `source` row with no pair is a leg whose
    pair was unlinked or whose other side was deleted, and the profit and loss
    figures count it as income or expense. Badging it as a transfer here would
    make the calendar disagree with the totals of the same screen.
    """
    return bool(tx.transfer_pair_id) or bool(category and category.treat_as_transfer)


def _all_parts_are_transfers(
    parts: Sequence[tuple[Optional[Category], float]],
) -> bool:
    """Every part left to count is transfer-like, and at least one is left.

    The empty case is the point: `all([])` is True, so a split whose lines
    were all dropped (their categories are ignored) used to read as a
    transfer even though nothing of it counts as a transfer at all.
    """
    return bool(parts) and all(
        bool(category and category.treat_as_transfer) for category, _ in parts
    )


def _is_transfer_item(tx: Transaction, parts: list[tuple[Optional[Category], float]]) -> bool:
    """Whether the row itself is badged as a transfer.

    A linked pair leg is a transfer on its own, and so is a split whose every
    counted part sits in a transfer category. A row with a transfer part and
    an expense part is not a transfer row: it simply lands part by part in the
    day's buckets. `source == "transfer"` without a pair is not enough, since
    the totals count that row as income or expense (issue #993).
    """
    return bool(tx.transfer_pair_id) or _all_parts_are_transfers(parts)


def _activity_date(
    tx: Transaction,
    date_basis: Literal["reporting", "bank"],
    accounting_mode: str,
) -> date:
    if date_basis == "bank":
        return tx.date
    return reporting_date_value(tx, accounting_mode)


async def _positive_primary_amount(
    session: AsyncSession,
    amount: Decimal,
    currency: str,
    primary_currency: str,
    stamped_primary: Decimal | float | None = None,
) -> float:
    if currency == primary_currency:
        return float(abs(amount))
    if stamped_primary is not None:
        return float(abs(Decimal(str(stamped_primary))))
    converted, _ = await fx_convert(session, abs(amount), currency, primary_currency)
    return float(converted)


async def _viewer_primary_amount(
    session: AsyncSession, viewer: ViewerCurrency, tx: Transaction, primary_currency: str
) -> float:
    """A row's amount in the viewer's currency, as the list shows it.

    Another member's stamp is converted from their currency (#269), and a
    row already in the viewer's currency reads as its own amount (#463).
    """
    if await viewer.stamp_currency(session, tx.user_id) != viewer.currency:
        shown = await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        if shown is not None:
            return float(abs(shown))
    return await _positive_primary_amount(
        session, tx.amount, tx.currency, primary_currency, tx.amount_primary
    )


async def _signed_balance_delta_primary(
    session: AsyncSession,
    tx: Transaction,
    primary_currency: str,
) -> float:
    account_currency = tx.account.currency if tx.account else tx.currency
    # A cross-currency row counts only once its account-currency amount was
    # stamped; reading it 1:1 is how 700,000 CLP became 700,000 BRL (#353).
    # The codes can differ by case, so compare them normalized.
    effective = (
        tx.amount
        if same_currency(tx.currency, account_currency)
        else Decimal(str(tx.amount_account or 0))
    )
    amount = abs(Decimal(str(effective)))
    if account_currency != primary_currency:
        amount, _ = await fx_convert(session, amount, account_currency, primary_currency)
    signed = amount if tx.type == "credit" else -amount
    return float(signed)


def _actual_item(
    tx: Transaction,
    activity_date: date,
    amount_primary: float,
    is_transfer: bool,
    ignored: bool,
) -> TransactionCalendarItem:
    category = tx.category
    account = tx.account
    return TransactionCalendarItem(
        kind="actual",
        id=tx.id,
        date=activity_date,
        description=tx.description,
        amount=float(tx.amount),
        amount_primary=amount_primary,
        currency=tx.currency,
        type=cast(Literal["debit", "credit"], tx.type),
        account_id=tx.account_id,
        account_name=account.display_name or account.name if account else None,
        category_id=tx.category_id,
        category_name=category.name if category else None,
        category_icon=category.icon if category else None,
        category_color=category.color if category else None,
        status=tx.status,
        source=tx.source,
        transfer_pair_id=tx.transfer_pair_id,
        is_transfer=is_transfer,
        is_ignored=ignored,
        has_category_lines=bool(tx.has_category_lines),
        exclude_from_pnl=bool(tx.exclude_from_pnl),
    )


def _forecast_item(
    tx: Transaction,
    activity_date: date,
    amount_primary: float,
    is_transfer: bool,
    ignored: bool,
) -> TransactionCalendarItem:
    category = tx.category
    account = tx.account
    return TransactionCalendarItem(
        kind="projected",
        id=tx.id,
        date=activity_date,
        description=tx.description,
        amount=float(tx.amount),
        amount_primary=amount_primary,
        currency=tx.currency,
        type=cast(Literal["debit", "credit"], tx.type),
        account_id=tx.account_id,
        account_name=account.display_name or account.name if account else None,
        category_id=tx.category_id,
        category_name=category.name if category else None,
        category_icon=category.icon if category else None,
        category_color=category.color if category else None,
        status=tx.status,
        source=tx.source,
        transfer_pair_id=tx.transfer_pair_id,
        is_transfer=is_transfer,
        is_ignored=ignored,
        has_category_lines=bool(tx.has_category_lines),
        exclude_from_pnl=bool(tx.exclude_from_pnl),
    )


def _count_occurrences_before(recurring: RecurringTransaction, end: date) -> int:
    """Count still-virtual effective occurrences before ``end`` without truncating."""
    nominal_start = recurring.next_occurrence
    first_effective = effective_date_for(recurring, nominal_start)
    range_start = min(nominal_start, first_effective)
    range_end = end
    if recurring.end_date is not None:
        final_effective = effective_date_for(recurring, recurring.end_date)
        range_end = min(range_end, final_effective + timedelta(days=1))

    # The helper stops at the requested range, so a long carry horizon is read
    # in one pass; it used to stop at 201 occurrences, which this chunked loop
    # worked around and which quietly undercounted anything longer (#1904).
    return len(get_occurrences_in_range(
        start=nominal_start,
        frequency=recurring.frequency,
        end_date=recurring.end_date,
        range_start=range_start,
        range_end=range_end,
        intended_day=recurring.day_of_month or recurring.start_date.day,
        **occurrence_rules(recurring),
    ))


async def _project_recurring_items(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    primary_currency: str,
    start: date,
    end: date,
    account_ids: Optional[list[uuid.UUID]],
) -> tuple[
    list[tuple[TransactionCalendarItem, float, list[tuple[Optional[Category], float]]]], dict[date, float], float
]:
    """Each occurrence with its signed delta and, per part, `(category,
    signed delta of that part)`."""
    stmt = (
        select(RecurringTransaction)
        .join(Account, RecurringTransaction.account_id == Account.id)
        .outerjoin(Category, RecurringTransaction.category_id == Category.id)
        .where(
            RecurringTransaction.workspace_id == workspace_id,
            RecurringTransaction.is_active == True,
            RecurringTransaction.start_date < end + timedelta(days=MAX_EFFECTIVE_SHIFT_DAYS),
            Account.is_closed == False,
        )
        .options(
            selectinload(RecurringTransaction.account),
            selectinload(RecurringTransaction.category),
        )
    )
    if account_ids is not None:
        stmt = stmt.where(RecurringTransaction.account_id.in_(account_ids))
    result = await session.execute(stmt)
    recurring_rows = list(result.scalars().all())

    items: list[tuple[TransactionCalendarItem, float, list[tuple[Optional[Category], float]]]] = []
    deltas: dict[date, float] = {}
    carried_delta = 0.0
    for rec in recurring_rows:
        if rec.account_id is None:
            continue
        occurrences = get_occurrences_in_range(
            start=rec.next_occurrence,
            frequency=rec.frequency,
            end_date=rec.end_date,
            range_start=start,
            range_end=end,
            intended_day=rec.day_of_month or rec.start_date.day,
            **occurrence_rules(rec),
        )
        category = rec.category
        account = rec.account
        amount_primary = await _positive_primary_amount(
            session, rec.amount, rec.currency, primary_currency, rec.amount_primary
        )
        signed_delta = amount_primary if rec.type == "credit" else -amount_primary
        is_transfer = bool(category and category.treat_as_transfer)
        is_ignored = bool(category and category.is_ignored)
        template_total = abs(float(rec.amount or 0))
        parts: list[tuple[Optional[Category], float]]
        if rec.has_category_lines and rec.category_lines and template_total:
            kept = [
                line for line in rec.category_lines
                if not (line.category and line.category.is_ignored)
            ]
            # Same rule as a posted split: nothing left to count is not a
            # transfer (issue #993).
            is_transfer = _all_parts_are_transfers(
                [(line.category, float(line.amount) / template_total) for line in kept]
            )
            sign = 1.0 if rec.type == "credit" else -1.0
            parts = [
                (line.category, sign * part)
                for line, part in zip(kept, _split_cents(amount_primary, rec.category_lines))
            ]
        else:
            parts = [(category, signed_delta)]
        if not is_ignored:
            carried_delta += _count_occurrences_before(rec, start) * signed_delta
        for occ_date in occurrences:
            item = TransactionCalendarItem(
                kind="projected",
                recurring_id=rec.id,
                date=occ_date,
                description=rec.description,
                amount=float(rec.amount),
                amount_primary=amount_primary,
                currency=rec.currency,
                type=cast(Literal["debit", "credit"], rec.type),
                account_id=rec.account_id,
                account_name=account.display_name or account.name if account else None,
                category_id=rec.category_id,
                category_name=category.name if category else None,
                category_icon=category.icon if category else None,
                category_color=category.color if category else None,
                source="recurring",
                is_transfer=is_transfer,
                is_ignored=is_ignored,
                has_category_lines=bool(rec.has_category_lines),
            )
            items.append((item, signed_delta, parts))
            # The row is still listed, but an ignored occurrence never moves the
            # projected balance: _daily_balance_deltas_by_date already leaves the
            # posted version out, so counting the projection here would promise a
            # balance that reverts the day the recurring actually posts.
            if not is_ignored:
                deltas[occ_date] = deltas.get(occ_date, 0.0) + signed_delta
    return items, deltas, carried_delta
