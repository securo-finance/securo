"""Shared SQLAlchemy filter fragments for report/dashboard queries.

Centralizes the "what counts as real income/expense" definition so every
aggregation site agrees. Changes to the rule (e.g. adding a new exclusion
signal) only need to be made here.
"""
import uuid
from datetime import date
from decimal import Decimal
from itertools import accumulate
from typing import TYPE_CHECKING, Iterable, Optional

from sqlalchemy import (
    ARRAY, Uuid, and_, any_, case, exists, func, literal_column, not_, or_, select, true,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.app_clock import app_today
from app.core import row_security
from app.core.money import as_stored_amount
from app.core.shared_scope import (
    bound_workspace_id,
    in_bound_workspace,
    invited_group_member_ids,
)
from app.models.account import Account
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import CARD_PAYMENT, CARD_REFUND, Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.services.category_defaults import (
    DEFAULT_CATEGORIES,
    DEFAULT_KEY_TO_VARIANTS,
    VARIANT_TO_DEFAULT_KEY,
    normalize_category_name,
)

if TYPE_CHECKING:
    from app.services.viewer_currency import ViewerCurrency


def is_confirmed():
    """SQL filter: the charge is settled rather than merely authorized.

    One of the two independent axes a transaction sits on. This one is about
    *confirmation*: a pending row is real money already committed, it just
    has not cleared yet. It says nothing about when the row is dated.
    """
    return Transaction.status == "posted"


def is_not_future(as_of: date):
    """SQL filter: the transaction has already happened by ``as_of``.

    The other axis, and a pure date question. A future-dated row is forecast
    no matter how confirmed it is; a past-dated row has happened no matter
    whether the bank has cleared it.
    """
    return Transaction.date <= as_of


def is_inside_provider_snapshot():
    """SQL filter: the provider's balance already accounts for this row.

    A connected account's current balance is the number the provider sends,
    not a sum of our rows, and providers net out the pending charges they
    report. A row typed by hand is ambiguous the same way, since the user is
    usually copying a charge the bank is already showing them.

    A recurring placeholder is the one case we can be sure about: we invented
    the row from a schedule, so no provider has ever seen it. Treating it as
    already counted makes it cancel itself out, leaving a charge that shows up
    in the forecast totals but moves no balance.
    """
    return Transaction.source != "recurring"


def counts_in_current_balance(as_of: date):
    """SQL filter: the row belongs in the balance labelled "current".

    Composed from the two axes above so the definition lives in one place and
    moving the line later is a change here rather than at every query site.

    Today the line sits at "confirmed and not future", with one exception:
    a credit card's balance is the debt owed, and an authorized purchase is
    already owed, so pending card rows stay in. Without that carve-out the
    card's balance understates the debt while its own bill total includes it.
    """
    return and_(
        is_not_future(as_of),
        or_(is_confirmed(), Account.type == "credit_card"),
    )


def amount_in_account_currency(account_currency):
    """SQL expression: a row's amount in its account's currency.

    A row in another currency counts with ``amount_account``, its value in the
    account's currency (ADR 0027), never with ``amount_primary``, which follows
    the owner's display currency. An unconverted one contributes zero
    instead of being read 1:1 (#353, #1263). Falling back to the native amount
    there is how a 700,000 CLP purchase became 700,000 BRL in the ledger.

    The codes are compared upper-cased on both sides: a row and its account can
    name the same currency in different cases, because imports store whatever
    the file or adapter sent (OFX ``Ccy`` included) and the account keeps the
    code as given, while the transaction schema upper-cases what it accepts.

    Pass a currency code, or ``Account.currency`` from a query that joins the
    account, so a correlated aggregate uses each row's own account.
    """
    return case(
        (
            func.upper(Transaction.currency) == func.upper(account_currency),
            Transaction.amount,
        ),
        else_=func.coalesce(Transaction.amount_account, 0),
    )


def signed_amount_expr(account_currency):
    """`amount_in_account_currency`, signed: credit → +, debit → −."""
    amount = amount_in_account_currency(account_currency)
    return case(
        (Transaction.type == "credit", amount),
        else_=-amount,
    )


def account_totals_aggregate_first(
    account_ids: Iterable[uuid.UUID],
    *row_filters,
    label: str,
    signed: bool = True,
    account_filter=None,
):
    """Per-account sum of `amount_in_account_currency`, aggregated before the join.

    The same total as summing `signed_amount_expr(Account.currency)` (or the
    unsigned amount) over transactions joined to accounts, grouped by account,
    for the rows that pass ``row_filters`` and that are not ignored, directly
    or through their category. ``account_filter`` is the part of the filter
    that reads the account or the row's status, as a function of the grouped
    rows (``.c.status``) and ``Account``.

    Used only with row security on (issue #2055). There the planner multiplies
    the policy's workspace clause by the ``account_id IN (...)`` as if they
    were independent, estimates a few hundred rows per account where there
    are tens of thousands, and joins every row to its account in a nested
    loop. Summing the transactions first, by account, currency and status,
    leaves a handful of rows for the join. With row security off the joined
    form keeps its parallel plan and is faster, so it stays as it is there.
    """
    native = Transaction.amount
    converted = func.coalesce(Transaction.amount_account, 0)
    if signed:
        native = case((Transaction.type == "credit", native), else_=-native)
        converted = case((Transaction.type == "credit", converted), else_=-converted)
    currency = func.upper(Transaction.currency)
    grouped = (
        select(
            Transaction.account_id,
            currency.label("currency"),
            Transaction.status,
            func.sum(native).label("native"),
            func.sum(converted).label("converted"),
        )
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(list(account_ids)),
            Transaction.is_ignored == False,
            or_(Transaction.category_id.is_(None), Category.is_ignored == False),
            *row_filters,
        )
        .group_by(Transaction.account_id, currency, Transaction.status)
        .subquery()
    )
    amount = case(
        (grouped.c.currency == func.upper(Account.currency), grouped.c.native),
        else_=grouped.c.converted,
    )
    query = (
        select(grouped.c.account_id, func.coalesce(func.sum(amount), 0).label(label))
        .join(Account, grouped.c.account_id == Account.id)
        .group_by(grouped.c.account_id)
    )
    if account_filter is not None:
        query = query.where(account_filter(grouped, Account))
    return query


def is_card_refund():
    """A credit the bank calls a refund (ADR 0083). Never NULL, so it can be
    negated."""
    return and_(
        Transaction.type == "credit",
        Transaction.card_credit_kind.is_not_distinct_from(CARD_REFUND),
    )


def is_paired_card_payment():
    """The credit leg of a paired transfer: the pair shows the money moved
    between the user's own accounts, unless the bank calls it a refund."""
    return and_(
        Transaction.type == "credit",
        Transaction.transfer_pair_id.is_not(None),
        not_(is_card_refund()),
    )


def is_card_repayment():
    """A payment into a card: the credit leg of a transfer, which the bill
    totals net against older debt first (issue #668), or an unpaired credit
    the bank calls a payment or that is filed in a transfer-like category,
    which `counts_on_bill` keeps off the bill and leaves to the older debt.
    A credit the bank calls a refund is neither."""
    transfer_category = and_(
        Transaction.category_id.is_not(None),
        Transaction.category_id.in_(_transfer_category_ids()),
    )
    return and_(
        Transaction.type == "credit",
        Transaction.source != "opening_balance",
        not_(is_card_refund()),
        or_(
            Transaction.transfer_pair_id.is_not(None),
            Transaction.card_credit_kind.is_not_distinct_from(CARD_PAYMENT),
            transfer_category,
        ),
    )


def _effective_date_is_a_placement():
    """Whether a row's ``effective_date`` places it on a bill.
    ``compute_effective_date`` always lands after the purchase date, so an
    ``effective_date`` equal to the purchase date is only the fallback of a
    card without both cycle days, except on a sync-pending row, which the
    pending guard keeps off every bill whose due date it does not name."""
    return or_(
        Transaction.effective_date > Transaction.date,
        and_(Transaction.source == "sync", Transaction.status == "pending"),
    )


def preclassified_to_bill(bill_due_date):
    """A row no bill is linked to that the cycle math already filed on the
    bill due on ``bill_due_date`` (sync-pending charges of the open bill,
    issue #92). NULL-safe, so it can be negated."""
    return func.coalesce(
        and_(
            Transaction.effective_date == bill_due_date,
            _effective_date_is_a_placement(),
        ),
        False,
    )


def filed_on_a_bill(other_than=None):
    """A row whose ``effective_date`` places it on one of its card's
    bills, other than the one due on ``other_than`` when given. Such a row
    counts on that bill only, so the purchase window of another bill does
    not take it too, and it is older debt exactly for the bills after it.
    The bill table is aliased so a ``other_than`` subquery on it is not
    correlated to this one."""
    bill = aliased(CreditCardBill)
    bill_match = [
        bill.account_id == Transaction.account_id,
        bill.due_date == Transaction.effective_date,
    ]
    if other_than is not None:
        bill_match.append(bill.due_date != other_than)
    return and_(
        _effective_date_is_a_placement(),
        exists(select(bill.id).where(*bill_match)),
    )


def in_bill_window(
    date_col,
    date_from: Optional[date],
    date_to: Optional[date],
    purchase_window: Optional[tuple[date, date]],
    bill_due_date,
):
    """Whether a row no bill is linked to belongs to the bill whose window
    is ``[date_from, date_to]`` (previous due date + 1, due date).

    A row moved by hand onto a bill (``effective_bill_date``, #162) names it
    by its due date, so it is placed by the bill window. So is a payment into
    the card (``is_card_repayment``): one made between the close and the due
    date pays this bill, not the cycle it was made in. Any other row is
    placed by the cycle it was made in, ``purchase_window`` from
    ``credit_card_service.bill_purchase_window``, so a purchase made after
    the close counts only on the next bill, or by ``preclassified_to_bill``
    when the cycle math already filed it on this bill's due date
    ``bill_due_date``. A row filed on another existing bill
    (``filed_on_a_bill``) stays there, so a row counts on one bill at most.
    Without a purchase window every row is placed by the bill window."""
    bounds = []
    if date_from is not None:
        bounds.append(date_col >= date_from)
    if date_to is not None:
        bounds.append(date_col <= date_to)
    in_window = and_(true(), *bounds)
    if purchase_window is None:
        return in_window
    first, last = purchase_window
    by_bill_window = or_(
        Transaction.effective_bill_date.is_not(None), is_card_repayment(),
    )
    return or_(
        and_(by_bill_window, in_window),
        and_(
            not_(by_bill_window),
            or_(
                and_(
                    date_col >= first, date_col <= last,
                    not_(filed_on_a_bill(other_than=bill_due_date)),
                ),
                preclassified_to_bill(bill_due_date),
            ),
        ),
    )


def reporting_date_col(accounting_mode: str):
    """Return the SQL date expression used for period attribution.

    A user-supplied reporting override wins first while the provider `date`
    remains immutable bank truth. Credit-card bill overrides retain their
    existing priority over the cash/accrual base date.
    """
    base = (
        Transaction.effective_date
        if accounting_mode == "accrual"
        else Transaction.date
    )
    return func.coalesce(
        Transaction.reporting_date_override,
        Transaction.effective_bill_date,
        base,
    )


def reporting_date_value(transaction: Transaction, accounting_mode: str) -> date:
    """Python equivalent of :func:`reporting_date_col` for loaded rows."""
    return (
        transaction.reporting_date_override
        or transaction.effective_bill_date
        or (transaction.effective_date if accounting_mode == "accrual" else transaction.date)
    )


def is_not_ignored(category_id=None):
    """SQL filter: the row is not one the user told us to disregard.

    Only the ignore signal, without the transfer/settlement family that
    `counts_as_pnl` folds in, because hiding rows from a *list* is a
    different question from leaving them out of a *total*: a transfer still
    belongs in the ledger the user is reading.

    Matches what the UI badges as ignored, which is the transaction flag or
    its category's — see `TransactionRead.reflect_ignored_category`. A list
    that hid one but not the other would leave visibly-ignored rows behind
    and look broken.

    Aggregations over category parts pass their line category expression;
    ordinary ledger lists omit it and retain row-category semantics.
    """
    if category_id is None:
        category_id = Transaction.category_id
    return and_(
        Transaction.is_ignored.is_(False),
        or_(
            category_id.is_(None),
            category_id.not_in(
                select(Category.id).where(Category.is_ignored.is_(True))
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Category parts
#
# A transaction split across categories keeps one row and its full amount;
# `transaction_category_lines` says how much of it belongs to each category.
# Anything that totals money *by category*, or that drops a category from a
# total (transfer-like and ignored categories), has to read those lines, or
# a split row would land as "uncategorized" or be counted whole.
#
# Aggregations do that with one LEFT JOIN: a plain row stays one row, a split
# row becomes one row per line. Every amount summed after the join must then
# be the line's share (`line_amount`, `line_amount_primary`), and every count
# must be `count(DISTINCT Transaction.id)`.
#
# Balances, bills, net worth and payee totals read the whole row and must
# never join the lines.
# ---------------------------------------------------------------------------

CATEGORY_LINE = aliased(TransactionCategoryLine, name="category_line")


def with_category_lines(stmt):
    """Join a statement over `transactions` to its category lines."""
    return stmt.outerjoin(CATEGORY_LINE, CATEGORY_LINE.transaction_id == Transaction.id)


def line_category_id():
    """The category of a joined part: the line's, or the row's own."""
    return func.coalesce(CATEGORY_LINE.category_id, Transaction.category_id)


def line_amount():
    """The joined part's amount, with the sign of its transaction."""
    return case(
        (CATEGORY_LINE.id.is_(None), Transaction.amount),
        (Transaction.amount < 0, -CATEGORY_LINE.amount),
        else_=CATEGORY_LINE.amount,
    )


def _lines_before():
    """What the joined part's earlier lines (by position) add up to."""
    earlier = aliased(TransactionCategoryLine, name="earlier_line")
    return (
        select(func.coalesce(func.sum(earlier.amount), 0))
        .where(
            earlier.transaction_id == CATEGORY_LINE.transaction_id,
            earlier.position < CATEGORY_LINE.position,
        )
        .correlate(CATEGORY_LINE)
        .scalar_subquery()
    )


def _line_share_in_cents(total):
    """The joined part's share of `total`, a row-level figure in cents.

    Each part is the rounded running total through it minus the rounded
    running total before it, so the parts are whole cents and add up to
    `total` exactly (10.00 in three equal lines is 3.33, 3.34 and 3.33).
    Unrounded shares (3.333...) left every view to round on its own: the
    Statement per category, the dashboard per month, the budget not at all.
    Multiplying before dividing keeps an exact share exact (150 * 100 / 150
    is 100); the `* 1.0` keeps SQLite from dividing two integers.
    """
    whole = func.nullif(func.abs(Transaction.amount), 0)
    before = _lines_before()

    def running(amount):
        return func.round((total * amount * literal_column("1.0")) / whole, 2)

    return case(
        (CATEGORY_LINE.id.is_(None), total),
        else_=running(before + CATEGORY_LINE.amount) - running(before),
    )


def line_amount_primary(viewer: Optional["ViewerCurrency"] = None):
    """The joined part's `amount_primary` (NULL when the row has none).

    In whole cents that add up to the row's own, see `_line_share_in_cents`.
    With a `viewer`, the stamp is read in their currency, so another
    member's row is converted instead of taken as theirs.
    """
    primary = viewer.amount() if viewer is not None else Transaction.amount_primary
    return _line_share_in_cents(primary)


def line_primary_or_amount(viewer: Optional["ViewerCurrency"] = None):
    """The joined part in primary currency, falling back to its own amount."""
    return func.coalesce(line_amount_primary(viewer), line_amount())


def line_amount_account():
    """The joined part's share of `amount_account` (NULL when the row has none).

    Same arithmetic as `line_amount_primary`, for the account's currency.
    """
    return _line_share_in_cents(Transaction.amount_account)


def line_account_or_amount():
    """The joined part in its account's currency, falling back to its own amount."""
    return func.coalesce(line_amount_account(), line_amount())


def any_line_in(category_ids):
    """SQL filter: some category line of the row is in `category_ids`."""
    return exists().where(
        TransactionCategoryLine.transaction_id == Transaction.id,
        TransactionCategoryLine.category_id.in_(category_ids),
    )


def _transfer_category_ids():
    return select(Category.id).where(Category.treat_as_transfer.is_(True))


def _non_pnl_category_ids():
    return select(Category.id).where(
        or_(Category.treat_as_transfer.is_(True), Category.is_ignored.is_(True))
    )


def _money_back_category_ids():
    return select(Category.id).where(Category.is_income.is_(False))


def is_money_back(category_id):
    """SQL filter: a credit (or part of one) that is money back on spending,
    not income (#1177).

    The category decides: a credit filed in a category without `is_income`
    gives money back to that category's spending and nets against it. A
    credit in an income category, or with no category, is income. Pass
    `line_category_id()` after `with_category_lines`, as for
    `counts_as_pnl`.

    Under row security the category of a row shared from another workspace
    is hidden, so Postgres answers for it (`shared_classification`).
    """
    own = and_(
        Transaction.type == "credit",
        category_id.is_not(None),
        category_id.in_(_money_back_category_ids()),
    )
    if not row_security.enabled():
        return own
    return or_(own, shared_row_where(lambda c: c.money_back))


def counts_as_spending(category_id):
    """SQL filter: a row (or part) in the expense total: a debit, or a
    credit that takes off it (`is_money_back`)."""
    return or_(Transaction.type == "debit", is_money_back(category_id))


def is_income(category_id):
    """SQL filter: a credit (or part) that counts as income. Never NULL."""
    return and_(Transaction.type == "credit", not_(is_money_back(category_id)))


def money_back_amount(category_id, amount):
    """What a row (or part) gives back to spending (`is_money_back`), to be
    taken off the expense total. Summed apart from debits so each total
    keeps its own sign handling."""
    return case((is_money_back(category_id), amount), else_=0)


def income_amount(category_id, amount):
    """What a row (or part) adds to income: a credit that is not money back."""
    return case((is_income(category_id), amount), else_=0)


def credit_is_money_back(category: Optional[Category]) -> bool:
    """Python twin of `is_money_back` for a credit already known to be one."""
    return category is not None and not category.is_income


def pnl_direction(tx_type: str, category: Optional[Category]) -> Optional[str]:
    """Which total a row (or part) of `tx_type` in `category` counts in:
    "income", "expense" (a money-back credit counts there, negated), or
    None for a type that counts in neither."""
    if tx_type == "debit":
        return "expense"
    if tx_type == "credit":
        return "expense" if credit_is_money_back(category) else "income"
    return None


async def money_back_ids(
    session: AsyncSession, category_ids: Iterable[Optional[uuid.UUID]]
) -> set[uuid.UUID]:
    """The ids among `category_ids` a credit in which is money back."""
    wanted = {cid for cid in category_ids if cid is not None}
    if not wanted:
        return set()
    rows = await session.scalars(
        select(Category.id).where(Category.id.in_(wanted), Category.is_income.is_(False))
    )
    return set(rows.all())


def is_transfer(category_id):
    """SQL filter: the row (or part) is a transfer rather than income or expense.

    Either both legs were matched (`transfer_pair_id` set), or the category
    is flagged `treat_as_transfer` (one-sided movements such as an
    investment application). `category_id` is `line_category_id()` after
    `with_category_lines`, so a split row is judged part by part.
    """
    return or_(
        Transaction.transfer_pair_id.is_not(None),
        category_id.in_(_transfer_category_ids()),
    )


def is_not_transfer(category_id):
    """SQL filter: the negation of `is_transfer`, safe for uncategorized rows.

    `~is_transfer()` would also drop rows with no category: their
    `category_id IN (...)` is NULL, so the whole negation is NULL.
    """
    return and_(
        Transaction.transfer_pair_id.is_(None),
        or_(category_id.is_(None), category_id.not_in(_transfer_category_ids())),
    )


def is_transfer_row():
    """SQL filter for a transaction *list*: the row is a paired transfer, or
    its category or any of its category lines is transfer-like. A list shows
    whole rows, so it cannot join the lines."""
    shared = []
    if row_security.enabled():
        shared.append(shared_row_where(lambda c: or_(c.transfer, c.transfer_amount.is_not(None))))
    return or_(
        is_transfer(Transaction.category_id),
        any_line_in(_transfer_category_ids()),
        *shared,
    )


def shared_classification():
    """The owner's classification of the rows shared from another workspace,
    for row security, where their categories and lines are hidden (ADR 0043,
    issue #2080). See `securo_shared_classification` in `row_security`."""
    return (
        func.securo_shared_classification()
        .table_valued(
            "transaction_id", "transfer", "ignored", "lines_counting",
            "transfer_amount", "outside_amount", "money_back", "money_back_amount", "account_excluded",
        )
        .render_derived()
    )


def shared_row_where(pick):
    """SQL filter: the row is a shared one whose classification meets
    `pick(columns)`. Read as `id = ANY(ARRAY(...))`, one InitPlan, so the
    planner keeps the list's own access path."""
    c = shared_classification().c
    ids = func.array(
        select(c.transaction_id).where(pick(c)).scalar_subquery(),
        type_=ARRAY(Uuid),
    )
    return Transaction.id == any_(ids)


def counts_as_pnl(category_id):
    """SQL filter: True when a transaction (or one part of a split
    transaction) should contribute to income/expense totals.

    `category_id` is required on purpose: pass `line_category_id()` after
    `with_category_lines`, so a split row's transfer-like or ignored parts
    drop out alone. Passing `Transaction.category_id` is only right where
    the rows cannot be split (group-split shares, for instance).

    Excludes:
      - paired transfers (both legs were matched; already cancel out),
      - parts in categories flagged `treat_as_transfer` (one-sided
        movements like investment applications where the counterpart is
        an Asset/Holding, not another Account),
      - transactions flagged `is_ignored=True` (user-marked as not to be reported),
      - transactions flagged `exclude_from_pnl=True` (kept in balance,
        omitted from income and expense calculations),
      - parts in categories flagged `is_ignored=True` (user-marked as not to be reported).

    Does NOT exclude `source='opening_balance'` — callers that already
    filter those keep doing so; this helper only handles the transfer-like
    exclusion family so both rules stay visible at each call site.

    With row security on, the categories and category lines of a row shared
    from another workspace are hidden (ADR 0043), so the category test above
    lets every such row through. Postgres names the ones their owner keeps
    out, and they stay out here too (issue #2080).
    """
    shared_outside = []
    if row_security.enabled():
        by_lines = category_id is not Transaction.category_id

        def out(c):
            # By the row's own category, as this judges a row; by lines, also
            # a split row none of whose lines counts, as it judges each part.
            flags = [c.transfer, c.ignored]
            if by_lines:
                flags.append(c.lines_counting.is_(False))
            return or_(*flags)

        shared_outside.append(~shared_row_where(out))
    return and_(
        Transaction.transfer_pair_id.is_(None),
        Transaction.is_ignored.is_(False),
        Transaction.exclude_from_pnl.is_(False),
        # Settlement *debits* are repayments of debts that were already
        # booked as an expense via the share. Counting them would
        # double-count. Settlement *credits*, however, represent the
        # receiver actually getting the cash back — they offset the
        # over-recorded expense from when the receiver paid the full
        # parent transaction. So we keep credits, drop debits.
        ~and_(Transaction.source == "settlement", Transaction.type == "debit"),
        or_(category_id.is_(None), category_id.not_in(_non_pnl_category_ids())),
        *shared_outside,
    )


def user_pnl_parts(tx: Transaction) -> list[tuple[Optional[uuid.UUID], Optional[Category], Decimal]]:
    """Python twin of `counts_as_user_pnl` for loops over loaded rows.

    Returns the parts of `tx` that count toward the user's P/L as
    `(category_id, category, ratio)`, where `ratio` is the part's share of
    the transaction: one entry with ratio 1 for a plain row, one per counted
    line for a split row, nothing when the row does not count. The row must
    have `category` loaded (lines load their category themselves).
    """
    if (
        tx.transfer_pair_id
        or tx.is_ignored
        or tx.exclude_from_pnl
        or tx.source == "settlement"
    ):
        return []

    if not tx.has_category_lines or not tx.category_lines:
        return [(tx.category_id, tx.category, Decimal("1"))] if category_counts_as_pnl(tx.category) else []
    total = abs(Decimal(str(tx.amount)))
    if not total:
        return []
    return [
        (line.category_id, line.category, Decimal(str(line.amount)) / total)
        for line in tx.category_lines
        if category_counts_as_pnl(line.category)
    ]


def category_counts_as_pnl(category: Optional[Category]) -> bool:
    """Python twin of the category half of `counts_as_pnl`."""
    return not (category and (category.treat_as_transfer or category.is_ignored))


def user_pnl_directions(tx: Transaction) -> tuple[Decimal, Decimal]:
    """Share of `tx` that counts as income and as expense, from
    `user_pnl_parts`. A money-back part (#1177) gives a negative expense
    share, so `amount * expense share` nets it against spending."""
    income = Decimal("0")
    expense = Decimal("0")
    for _, category, ratio in user_pnl_parts(tx):
        direction = pnl_direction(tx.type, category)
        if direction == "income":
            income += ratio
        elif direction == "expense":
            expense += ratio if tx.type == "debit" else -ratio
    return income, expense


def line_cents(total: Decimal, amounts: list[Decimal]) -> list[Decimal]:
    """`total` over lines of these `amounts`, in their order: the Python twin
    of `_line_share_in_cents` (running totals, rounded), so a loaded row gives
    each line the cents the totals read for it. Pass every line, counted or
    not: leaving one out moves the cents of the ones after it."""
    whole = sum(amounts, Decimal("0"))
    if not whole:
        return [Decimal("0") for _ in amounts]
    running = [as_stored_amount(total * through / whole) for through in accumulate(amounts)]
    return [through - before for before, through in zip([Decimal("0"), *running], running)]


def taken_by_line(counted: list[Decimal], cents: Decimal, amounts: list[Decimal]) -> list[Decimal]:
    """`cents` taken off a row, for each of its lines that count: `counted` is
    what the totals read for them and `amounts` the lines' own. No line gives
    more than it counts: the cents of a part can land on a line that has none
    of the whole (0.01 of 0.02 over three equal lines), so those go to the
    first lines with cents left. Everything they count takes off those very
    cents, so none stays behind."""
    shares = line_cents(cents, amounts)
    if not Decimal("0") < cents <= sum(counted, Decimal("0")):
        return shares
    capped = [min(share, most) for share, most in zip(shares, counted)]
    left = cents - sum(capped, Decimal("0"))
    for i, most in enumerate(counted):
        more = min(left, most - capped[i])
        capped[i] += more
        left -= more
    return capped


def line_cents_after_share(
    tx: Transaction, amount: Decimal, share: Decimal = Decimal("1"), *, whole_row: bool = False
) -> list[Decimal]:
    """`share` of `amount`, what the whole of split `tx` is worth, for each of
    its lines in order, in the cents the posted totals read: each line's own
    cents less its cents of what `share` leaves out. A reimbursement takes
    only from the lines that count; `whole_row` takes from every line, as the
    other members' part of a group split does (`share_by_line`)."""
    lines = tx.category_lines
    amounts = [Decimal(str(line.amount)) for line in lines]
    counts = [category_counts_as_pnl(line.category) for line in lines]
    cents = line_cents(amount, amounts)
    if share == 1:
        return cents
    # A share is cut at 28 digits, so the noise goes before half a cent
    # is rounded.
    noise = Decimal("1e-12")
    if whole_row:
        off = line_cents(as_stored_amount((amount * (1 - share)).quantize(noise)), amounts)
    else:
        kept = [line_amount for line_amount, counted in zip(amounts, counts) if counted]
        read = [part for part, counted in zip(cents, counts) if counted]
        taken = amount * (1 - share) * sum(kept, Decimal("0")) / sum(amounts, Decimal("0"))
        most = sum(read, Decimal("0"))
        whole = as_stored_amount(taken.quantize(noise)) if share > noise else most
        each = iter(taken_by_line(read, whole if abs(whole) <= abs(most) else most, kept))
        off = [next(each) if counted else Decimal("0") for counted in counts]
    return [part - less for part, less in zip(cents, off)]


def split_by_direction(
    tx: Transaction, amount: Decimal, share: Decimal = Decimal("1")
) -> tuple[Decimal, Decimal]:
    """`share` of `amount`, what the whole of `tx` is worth, as (income,
    expense) by the directions of `user_pnl_directions`.

    A split row gives each line the cents it will count once posted: rounded
    by direction, 100.01 in two halves is 50.01 twice. What `share` leaves
    out comes off line by line too, as the posted offsets do, because the
    cents of the remainder are not the remainder of the cents. Needs
    `tx.splits` loaded when `share` is not 1.
    """
    if not user_pnl_parts(tx) or not tx.has_category_lines or not tx.category_lines:
        income_share, expense_share = user_pnl_directions(tx)
        return amount * share * income_share, amount * share * expense_share
    lines = tx.category_lines
    counts = [category_counts_as_pnl(line.category) for line in lines]
    cents = line_cents_after_share(tx, amount, share, whole_row=bool(share != 1 and tx.splits))
    income = expense = Decimal("0")
    for line, part, counted in zip(lines, cents, counts):
        if not counted:
            continue
        direction = pnl_direction(tx.type, line.category)
        if direction == "income":
            income += part
        elif direction == "expense":
            expense += part if tx.type == "debit" else -part
    return income, expense


def user_pnl_ratio(tx: Transaction) -> Decimal:
    """Share of `tx` that counts toward the user's P/L (0 to 1)."""
    return sum((ratio for _, _, ratio in user_pnl_parts(tx)), Decimal("0"))


def counts_on_bill(net_payments: bool = False):
    """SQL filter: True when a transaction belongs on a credit-card bill.

    A bill total is an *amount owed*, not a reporting figure, and the two
    answer to different authorities: the bill has to match what the bank
    says you owe, while P/L answers to how the user chose to categorize
    their spending. So the card's cycle total cannot reuse
    `counts_as_pnl`. Every judgment that helper makes about what counts
    as *spending* is a judgment the bank never made.

    Kept out, because they are genuinely not charges on this bill:
      - paired transfers, by default (the bill *payment* is not a
        purchase). With ``net_payments=True`` the *credit* leg of a
        paired transfer counts instead: an intermediate payment into the
        card shrinks the amount owed, the way a refund does. Callers
        net only what is left after the payment settles any debt that
        was already outstanding (banks apply repayments oldest first),
        see `get_account_summary`.
      - settlement debits (a repayment of a share already booked),
      - rows the user flagged `is_ignored`, on the transaction or its
        category. Those leave the account balance too, so dropping them
        from the bill keeps the card's two numbers telling one story.

    `treat_as_transfer` categories are handled asymmetrically, and this is
    the whole point of the helper:
      - kept in for *debits*: buying an investment or paying a consortium
        installment with the card still lands on the statement, so a
        charge doesn't stop being owed to the bank because of how it was
        tagged afterwards (issue #647).
      - dropped for *credits*: an unpaired card payment (the payer's
        account isn't connected, the amount doesn't match exactly, or it
        was a partial payment) is normally filed under a transfer-like
        category, and letting it through here would net it against new
        debt instead of being a repayment of it.

    What the bank says a credit is comes before both the pair and the
    category (`card_credit_kind`, ADR 0083): a refund counts here however
    it was filed or paired, and an unpaired payment stays off the bill even
    with no category. When the bank doesn't say, the category rule is a
    judgment call: dropping transfer-tagged credits errs toward the more
    common case (an unmatched payment silently shrinking the bill every
    cycle) over the rarer one (a refund of a transfer-tagged purchase
    failing to shrink it back).

    Deliberately spelled out rather than defined as "`counts_as_pnl`
    minus a clause": a filter for what a *report* excludes will keep
    growing as the product learns new ways to say "don't count this",
    and a bill total must not inherit those. Every clause here is one
    somebody chose for the bill.
    """
    ignored_category = Transaction.category_id.in_(
        select(Category.id).where(Category.is_ignored.is_(True))
    )
    transfer_category = Transaction.category_id.in_(
        select(Category.id).where(Category.treat_as_transfer.is_(True))
    )
    transfer_clause = or_(Transaction.transfer_pair_id.is_(None), is_card_refund())
    category_clause = or_(
        Transaction.type == "debit",
        is_card_refund(),
        and_(
            Transaction.card_credit_kind.is_distinct_from(CARD_PAYMENT),
            or_(Transaction.category_id.is_(None), ~transfer_category),
        ),
    )
    if net_payments:
        # Neither the pair itself nor a transfer-like category on it can
        # keep a paired payment off the bill.
        transfer_clause = or_(transfer_clause, is_paired_card_payment())
        category_clause = or_(category_clause, is_paired_card_payment())
    return and_(
        transfer_clause,
        Transaction.is_ignored.is_(False),
        ~and_(Transaction.source == "settlement", Transaction.type == "debit"),
        or_(Transaction.category_id.is_(None), ~ignored_category),
        category_clause,
    )


def account_counts_in_reports(account_ids: Optional[list[uuid.UUID]] = None):
    """Account participation only; callers retain their authorization filters.

    An explicit selection, including an empty one, overrides the preference
    but never broadens the selected set. The subquery needs no Account join.
    """
    if account_ids is not None:
        return Transaction.account_id.in_(account_ids)
    participates = Transaction.account_id.not_in(
        select(Account.id).where(Account.exclude_from_reports.is_(True))
    )
    if row_security.enabled():
        # A shared transaction is visible even when its parent account isn't.
        return and_(participates, ~shared_row_where(lambda c: c.account_excluded))
    return participates


def counts_in_rollup(category_id, account_ids: Optional[list[uuid.UUID]] = None):
    """SQL filter: P&L-counting AND the account participates in rollups.

    For rollup consumers of ``counts_as_pnl`` that are not already
    ``counts_as_user_pnl`` consumers (cash-flow queries, baseline means,
    shared viewer splits, the transactions-list summary). Deliberately
    separate from ``counts_as_pnl`` itself: per-account totals keep their
    own semantics, and ``counts_on_bill`` answers to the bank.
    """
    return and_(counts_as_pnl(category_id), account_counts_in_reports(account_ids))


def counts_as_user_pnl(category_id, account_ids: Optional[list[uuid.UUID]] = None):
    """SQL filter for *user-level* P/L (dashboard, reports, budgets).

    Stricter than `counts_as_pnl`: also drops settlement *credits*. Under
    the share-only model an owner's expense for a split tx is just their
    share, so the corresponding settlement credits would double-count.
    Per-account stats still use `counts_as_pnl` because account ledgers
    track real cash through the account, not user P/L.

    Implicit totals also omit accounts flagged ``exclude_from_reports``;
    deliberate account selection overrides that preference only.
    """
    return and_(
        counts_as_pnl(category_id),
        Transaction.source != "settlement",
        account_counts_in_reports(account_ids),
    )


def counts_as_user_pnl_row(account_ids: Optional[list[uuid.UUID]] = None):
    """SQL filter for a transaction *list*: the row counts toward the user's
    P/L, judging a split row by its parts (it counts when any part does).
    A list shows whole rows, so it cannot join the lines."""
    shared = []
    if row_security.enabled():
        # The lines of a row shared from another workspace are hidden.
        shared.append(shared_row_where(lambda c: c.lines_counting.is_(True)))
    return and_(
        counts_as_user_pnl(Transaction.category_id, account_ids),
        or_(
            Transaction.has_category_lines.is_(False),
            exists().where(
                TransactionCategoryLine.transaction_id == Transaction.id,
                TransactionCategoryLine.category_id.not_in(_non_pnl_category_ids()),
            ),
            *shared,
        ),
    )


def _viewer_member_ids(user_id: uuid.UUID):
    """The user's own member entries: linked_user_id matches OR is_self=true
    in a group they own. The first form covers groups they're invited to;
    the second covers their own groups (where is_self=true marks the owner)."""
    from app.models.group import Group, GroupMember

    return (
        select(GroupMember.id)
        .outerjoin(Group, Group.id == GroupMember.group_id)
        .where(
            or_(
                GroupMember.linked_user_id == user_id,
                and_(GroupMember.is_self == True, Group.user_id == user_id),
            )
        )
    )


def member_shares(user_id: uuid.UUID):
    """Subquery: what the user owes of each split row, as a linked member.

    The share other people's rows of a shared workspace count for the viewer.
    The self-member of a group they own is left out on purpose, as in the
    category statement: those rows keep counting whole for the owner.
    """
    from app.models.group import GroupMember
    from app.models.transaction_split import TransactionSplit

    return (
        select(
            TransactionSplit.transaction_id,
            func.sum(TransactionSplit.share_amount).label("share"),
        )
        .join(GroupMember, GroupMember.id == TransactionSplit.group_member_id)
        .where(GroupMember.linked_user_id == user_id, GroupMember.is_self.is_(False))
        .group_by(TransactionSplit.transaction_id)
        .subquery()
    )


async def member_split_rows(
    session: AsyncSession,
    user_id: uuid.UUID,
    filters: tuple,
    viewer: Optional["ViewerCurrency"] = None,
    lead: tuple = (),
):
    """One row per split expense another member of the workspace paid and the
    viewer is part of: the part that is not the viewer's share.

    The workspace totals hold these rows at their full amount, so this comes
    off them to leave the viewer's share, the way the category
    statement does it. Same columns as :func:`_owner_split_rows`, after the
    ``lead`` ones; the stamp is read in the viewer's currency, with the
    totals' own fallback, so the share comes off at the value they added.
    Credits stay whole, as in the statement.
    """
    shares = member_shares(user_id)
    stamp = viewer.amount() if viewer is not None else Transaction.amount_primary
    result = await session.execute(
        select(
            *lead,
            Transaction.id,
            Transaction.category_id,
            Transaction.type,
            Transaction.currency,
            Transaction.amount,
            func.coalesce(stamp, Transaction.amount).label("amount_primary"),
            Transaction.date,
            (func.abs(Transaction.amount) - shares.c.share).label("others"),
        )
        .join(shares, shares.c.transaction_id == Transaction.id)
        .where(
            *filters,
            Transaction.user_id != user_id,
            Transaction.type == "debit",
        )
    )
    return result.all()


async def _owner_split_rows(
    session: AsyncSession,
    user_id: uuid.UUID,
    month_start: date,
    month_end: date,
    use_effective_date: bool,
    workspace_id: Optional[uuid.UUID],
    primary_currency: Optional[str] = None,
    stamped_members_only: bool = False,
):
    """One row per posted split transaction of the user's: the non-owner
    shares summed in the row's own currency, next to what is needed to
    bring them into the primary currency. With a workspace, the split
    expenses its other members paid are included
    (:func:`member_split_rows`).

    A credit that settles group debts (their receiver transaction) gives a
    row too: the settled part is money paid back, not income, the way a
    settlement's own credit never counts. Any remainder stays income."""
    from app.models.group_settlement import GroupSettlement
    from app.models.transaction_split import TransactionSplit
    from app.services.viewer_currency import viewer_currency

    date_col = reporting_date_col("accrual" if use_effective_date else "cash")
    columns = (
        Transaction.id,
        Transaction.category_id,
        Transaction.type,
        Transaction.currency,
        Transaction.amount,
        Transaction.amount_primary,
        Transaction.date,
    )
    row_filters = (
        *([Transaction.workspace_id == workspace_id] if workspace_id is not None else []),
        Transaction.source != "opening_balance",
        date_col >= month_start,
        date_col < month_end,
        date_col <= app_today(),
        Transaction.status == "posted",
        counts_as_user_pnl(Transaction.category_id),
    )
    filters = (Transaction.user_id == user_id, *row_filters)
    result = await session.execute(
        select(*columns, func.sum(TransactionSplit.share_amount))
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
        .where(*filters, TransactionSplit.group_member_id.notin_(_viewer_member_ids(user_id)))
        .group_by(*columns)
    )
    settled = await session.execute(
        select(*columns, func.sum(GroupSettlement.amount))
        .join(Transaction, GroupSettlement.receiver_transaction_id == Transaction.id)
        .where(*filters, Transaction.type == "credit")
        .group_by(*columns)
    )
    rows = [*result.all(), *settled.all()]
    if workspace_id is not None:
        viewer = await viewer_currency(session, primary_currency) if primary_currency else None
        if stamped_members_only:
            row_filters += (Transaction.amount_primary.is_not(None),)
        rows += await member_split_rows(session, user_id, row_filters, viewer)
    return rows


async def _others_share_in_primary(
    session: AsyncSession,
    row,
    primary_currency: Optional[str],
    rates: dict[tuple[str, date], Optional[Decimal]],
    *,
    in_cents: bool = True,
) -> Optional[Decimal]:
    """The non-owner shares of one row, in the primary currency.

    The shares are scaled by the row's own ``amount_primary / amount``, so
    they come off the total at the rate stored on the row, the same value
    the totals they are subtracted from were built with (#1337). A row with
    no stored conversion is converted at its date, and a missing rate gives
    ``None``: the 1:1 fallback would turn a foreign share into the same
    number in the primary currency. ``rates`` keeps each currency and date
    the aggregation resolved, found or not, so a day with no rate is looked
    up once rather than once per row.

    The share comes back in cents, so every report subtracts the same ones.
    A caller that adds several parts of one row and rounds the sum itself
    (reimbursement netting splits one refund's cents over its allocations)
    asks for ``in_cents=False``: rounding each part first lets the sum drift
    a cent from the row's own.
    """
    _id, _cat, _type, currency, amount, amount_primary, tx_date, others = row
    others = Decimal(str(others or 0))
    if not others:
        return None
    if primary_currency is None:
        return others
    full = abs(Decimal(str(amount or 0)))
    if amount_primary is not None and full:
        if not in_cents:
            return others * abs(Decimal(str(amount_primary))) / full
        return others_in_stamp(others, amount, amount_primary)
    if (currency or "").upper() == primary_currency.upper():
        return others

    from app.services import fx_rate_service

    key = (currency, tx_date)
    if key not in rates:
        rates[key] = await fx_rate_service._resolve_rate(
            session, currency, primary_currency, tx_date
        )
    rate = rates[key]
    if rate is None:
        return None
    return as_stored_amount(others * rate) if in_cents else others * rate


async def credit_lines(
    session: AsyncSession, transaction_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[uuid.UUID, Decimal, bool]]]:
    """The category lines of split credits, for `share_by_line`: category,
    amount, and whether the line counts in income or expense."""
    ids = set(transaction_ids)
    out: dict[uuid.UUID, list[tuple[uuid.UUID, Decimal, bool]]] = {}
    if not ids:
        return out
    rows = await session.execute(
        select(
            TransactionCategoryLine.transaction_id,
            TransactionCategoryLine.category_id,
            TransactionCategoryLine.amount,
            TransactionCategoryLine.category_id.not_in(_non_pnl_category_ids()),
        )
        .where(TransactionCategoryLine.transaction_id.in_(ids))
        .order_by(TransactionCategoryLine.transaction_id, TransactionCategoryLine.position)
    )
    for tx_id, category_id, amount, counts in rows:
        out.setdefault(tx_id, []).append((category_id, Decimal(str(amount)), bool(counts)))
    return out


def share_by_line(
    category_id: Optional[uuid.UUID],
    share: Decimal,
    lines: Optional[list[tuple[uuid.UUID, Decimal, bool]]],
) -> list[tuple[Optional[uuid.UUID], Decimal]]:
    """What comes off a credit, per category: its lines can be part income
    and part money back (#1177), so each takes its part. `share` is of the
    whole credit, so it is shared over every line, and a line out of income
    and expense keeps its part out. The cents are the ones the totals read
    for each line (`_line_share_in_cents`: running totals, rounded), so a
    credit settled in full leaves none behind. A credit with no lines takes
    it all in its own category."""
    if not lines or share <= 0:
        return [(category_id, share)]
    cents = line_cents(share, [amount for _cat, amount, _counts in lines])
    return [(cat, part) for (cat, _amount, counts), part in zip(lines, cents) if counts]


def others_in_stamp(others, amount, stamp) -> Decimal:
    """``others``, a part of a row in the row's own currency, at the rate
    the row's ``stamp`` holds, rounded to cents (ADR 0008).

    A converted part is usually a fraction of a cent. Every report takes it
    off its totals through here, one row at a time, so each one subtracts
    the same cents: summing exact parts let the statement, which rounds per
    category, land a cent away from the dashboard, which rounds the total,
    and left budgets with values like 208.36417.
    """
    full = abs(Decimal(str(amount or 0)))
    if not full:
        return Decimal("0")
    return as_stored_amount(
        Decimal(str(others or 0)) * abs(Decimal(str(stamp or 0))) / full
    )


async def owner_split_offset_pnl(*args, **kwargs) -> tuple[float, float]:
    """Return (income_offset, expense_offset); see
    :func:`owner_split_offset_pnl_parts`."""
    income, expense, _money_back = await owner_split_offset_pnl_parts(*args, **kwargs)
    return income, expense


async def owner_split_offset_pnl_parts(
    session: AsyncSession,
    user_id: uuid.UUID,
    month_start: date,
    month_end: date,
    use_effective_date: bool = False,
    primary_currency: Optional[str] = None,
    workspace_id: Optional[uuid.UUID] = None,
    stamped_members_only: bool = False,
) -> tuple[float, float, float]:
    """Return (income_offset, expense_offset, money_back_offset): the third
    is what of the expense offset comes off money-back credits, as a
    positive amount. The first two are the totals to *subtract*
    from the owner's full-amount aggregations so only their own share
    remains. We sum every split share that belongs to a non-owner
    member; subtracting that from the parent's full amount leaves the
    owner's share. A split expense another member of the workspace paid
    comes off the same way, down to the viewer's share. Reimbursement
    allocations come off the same way (see `reimbursement_netting`); an
    offset is negative where one adds to a total. A total that leaves
    out rows with no ``amount_primary`` passes ``stamped_members_only``, so
    nothing comes off it for another member's row it never added.

    Without ``primary_currency`` the shares are summed as stored, in each
    row's own currency; with it they are brought into that currency by
    :func:`_others_share_in_primary`."""
    rows = await _owner_split_rows(
        session, user_id, month_start, month_end, use_effective_date, workspace_id,
        primary_currency=primary_currency,
        stamped_members_only=stamped_members_only,
    )
    from app.services.reimbursement_netting import reimbursement_offset_parts

    parts = await reimbursement_offset_parts(
        session, user_id, month_start, month_end,
        use_effective_date=use_effective_date,
        primary_currency=primary_currency,
        workspace_id=workspace_id,
    )
    # A money-back credit sits in the expense total, negated (#1177), so
    # what comes off it comes off there, with the sign turned.
    lines = await credit_lines(session, [row.id for row in rows if row.type == "credit"])
    money_back = await money_back_ids(
        session,
        [row.category_id for row in rows if row.type == "credit"]
        + [cat for parts_ in lines.values() for cat, _amount, _counts in parts_]
        + [part.category_id for part in parts if part.type == part.row_type == "credit"],
    )
    rates: dict[tuple[str, date], Optional[Decimal]] = {}
    income_total = Decimal("0")
    expense_total = Decimal("0")
    money_back_total = Decimal("0")
    for row in rows:
        share = await _others_share_in_primary(session, row, primary_currency, rates)
        if share is None:
            continue
        if row.type == "credit":
            for cat_id, part_share in share_by_line(row.category_id, share, lines.get(row.id)):
                if cat_id in money_back:
                    expense_total -= part_share
                    money_back_total += part_share
                else:
                    income_total += part_share
        elif row.type == "debit":
            expense_total += share
    for part in parts:
        if part.type != "credit":
            expense_total += part.amount
        elif part.row_type == "credit" and part.category_id in money_back:
            expense_total -= part.amount
            money_back_total += part.amount
        else:
            income_total += part.amount
    return float(income_total), float(expense_total), float(money_back_total)


async def owner_split_offset_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    month_start: date,
    month_end: date,
    use_effective_date: bool = False,
    primary_currency: Optional[str] = None,
    workspace_id: Optional[uuid.UUID] = None,
) -> dict:
    """Per-category, sum of non-owner shares on owner-side debit splits —
    subtract from full owner debits to get the owner's category share.
    Currency handling as in :func:`owner_split_offset_pnl`.

    Reimbursement parts in the debit direction come off too. What comes off
    a money-back credit adds back to spending, since the credit was taken off
    it (a refund linked to its purchase must not lower the category twice).
    An income credit is in no spending total, so nothing is added back."""
    rows = await _owner_split_rows(
        session,
        user_id,
        month_start,
        month_end,
        use_effective_date,
        workspace_id,
        primary_currency=primary_currency,
    )
    from app.services.reimbursement_netting import reimbursement_offset_parts

    parts = await reimbursement_offset_parts(
        session, user_id, month_start, month_end,
        use_effective_date=use_effective_date,
        primary_currency=primary_currency,
        workspace_id=workspace_id,
    )
    lines = await credit_lines(session, [row.id for row in rows if row.type == "credit"])
    money_back = await money_back_ids(
        session,
        [row.category_id for row in rows if row.type == "credit"]
        + [cat for parts_ in lines.values() for cat, _amount, _counts in parts_]
        + [part.category_id for part in parts if part.type == part.row_type == "credit"],
    )
    rates: dict[tuple[str, date], Optional[Decimal]] = {}
    totals: dict = {}
    for row in rows:
        share = await _others_share_in_primary(session, row, primary_currency, rates)
        if share is None:
            continue
        if row.type == "debit":
            totals[row.category_id] = totals.get(row.category_id, Decimal("0")) + share
            continue
        # A money-back credit nets the category (#1177): its others' share
        # comes off by adding back.
        for cat_id, part_share in share_by_line(row.category_id, share, lines.get(row.id)):
            if cat_id in money_back:
                totals[cat_id] = totals.get(cat_id, Decimal("0")) - part_share
    for part in parts:
        if part.type == "debit":
            amount = part.amount
        elif part.row_type == "credit" and part.category_id in money_back:
            amount = -part.amount
        else:
            continue
        totals[part.category_id] = totals.get(part.category_id, Decimal("0")) + amount
    return {cat_id: float(total) for cat_id, total in totals.items()}


async def forecast_owner_share_fractions(
    session: AsyncSession,
    user_id: uuid.UUID,
    transactions: Iterable[Transaction],
    *,
    primary_currency: Optional[str] = None,
) -> dict[uuid.UUID, Decimal]:
    """Map split forecast rows to the fraction that is the user's cost.

    Their own rows keep what the other members' shares leave; a split expense
    another member of the workspace paid keeps the user's share, as
    :func:`member_split_rows` does for posted rows.

    The `owner_split_offset_*` helpers only see posted rows dated up to today.
    Pending and future-dated rows reach the projections one by one through
    `_get_forecast_transactions`, so the share-only rule is applied per row
    instead. The fraction comes from the split amounts in the row's own
    currency, so multiplying it into `amount_primary` keeps the conversion
    already stored on the row and needs no FX lookup.

    Reimbursement allocations give their sides a fraction the same way (see
    `reimbursement_share_fractions`, which reads both sides' stamps in
    `primary_currency`, the viewer's). Rows with nothing to take off are left
    out; callers treat a missing id as 1.
    """
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit
    from app.services.reimbursement_netting import reimbursement_share_fractions

    rows = list(transactions)
    # A row with a group split never nets an allocation, so the two sets of
    # fractions never meet on the same row. Links belong to the workspace, so
    # every row in the list nets, not just the user's own.
    reimbursed = await reimbursement_share_fractions(
        session, rows, clamp=True, in_primary=True, primary_currency=primary_currency
    )

    own_rows: dict[uuid.UUID, Transaction] = {}
    others_rows: dict[uuid.UUID, Transaction] = {}
    for tx in rows:
        if tx.user_id == user_id:
            own_rows[tx.id] = tx
        elif tx.type == "debit":
            others_rows[tx.id] = tx

    fractions: dict[uuid.UUID, Decimal] = {}
    if others_rows:
        shares = member_shares(user_id)
        owed = await session.execute(
            select(shares.c.transaction_id, shares.c.share).where(
                shares.c.transaction_id.in_(list(others_rows))
            )
        )
        for tx_id, share in owed.all():
            full = abs(Decimal(str(others_rows[tx_id].amount)))
            if full:
                fractions[tx_id] = Decimal(str(share or 0)) / full
    if not own_rows:
        return {**reimbursed, **fractions}

    viewer_member_ids = (
        select(GroupMember.id)
        .outerjoin(Group, Group.id == GroupMember.group_id)
        .where(
            or_(
                GroupMember.linked_user_id == user_id,
                and_(GroupMember.is_self == True, Group.user_id == user_id),
            )
        )
    )
    result = await session.execute(
        select(TransactionSplit.transaction_id, func.sum(TransactionSplit.share_amount))
        .where(
            TransactionSplit.transaction_id.in_(list(own_rows)),
            TransactionSplit.group_member_id.notin_(viewer_member_ids),
        )
        .group_by(TransactionSplit.transaction_id)
    )

    for tx_id, others in result.all():
        full = abs(Decimal(str(own_rows[tx_id].amount)))
        if not full:
            continue
        # Signed and unclamped, like the posted offset: an exact split may
        # give a member a negative share, and the owner's share then exceeds
        # the row.
        fractions[tx_id] = 1 - Decimal(str(others or 0)) / full
    return {**reimbursed, **fractions}


async def viewer_shares_in_primary(
    session: AsyncSession,
    keys: tuple,
    where: tuple,
    primary_currency: str,
    viewer: Optional["ViewerCurrency"] = None,
) -> dict[tuple, tuple[Decimal, Decimal]]:
    """The viewer's split shares of rows they did not create, in their
    currency: ``{key: (income, expense)}`` grouped by the ``keys`` columns.

    A share is its row's stamp read in the viewer's currency (converted at
    the row's date, see `ViewerCurrency`) times ``share / amount``: the same
    value the transactions list gives the projected row, so a report slice
    and its drill-down agree to the cent (#269). A row without a stamp has
    its shares converted from the row's currency, as before.

    Each share is rounded to cents before it is added (ADR 0008): a converted
    share is usually a fraction of a cent, and adding the exact values would
    let a total grouped by category round apart from the same total taken
    whole, a cent off between the statement and the dashboard.

    ``where`` holds the caller's filters; the query joins `TransactionSplit`
    to `Transaction`. A money-back credit (`is_money_back`) takes its share
    off the expense, which is negative when more came back than was spent.
    """
    from app.core.money import as_stored_amount
    from app.models.transaction_split import TransactionSplit
    from app.services.fx_rate_service import convert as _convert
    from app.services.viewer_currency import viewer_currency

    if viewer is None:
        viewer = await viewer_currency(session, primary_currency)

    out: dict[tuple, tuple[Decimal, Decimal]] = {}

    # The row's own category decides, as the shared projections read it.
    money_back = is_money_back(Transaction.category_id).label("money_back")

    def _add(key: tuple, txn_type: str, is_back: bool, share: Decimal) -> None:
        income, expense = out.get(key, (Decimal("0"), Decimal("0")))
        share = as_stored_amount(share)
        if is_back:
            expense -= share
        elif txn_type == "credit":
            income += share
        elif txn_type == "debit":
            expense += share
        out[key] = (income, expense)

    # One row per share: the arithmetic runs on Decimals here, not in the
    # database, so every engine rounds the same value.
    stamped = await session.execute(
        select(
            *keys,
            Transaction.type,
            money_back,
            TransactionSplit.share_amount,
            viewer.amount(),
            Transaction.amount,
        )
        .select_from(TransactionSplit)
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
        .where(*where, Transaction.amount_primary.isnot(None))
    )
    for row in stamped.all():
        txn_type, is_back, share, stamp, amount = row[-5:]
        full = abs(Decimal(str(amount or 0)))
        if not full:
            continue
        _add(
            tuple(row[: len(keys)]),
            txn_type,
            is_back,
            Decimal(str(share or 0)) * abs(Decimal(str(stamp or 0))) / full,
        )

    unstamped = await session.execute(
        select(
            *keys, Transaction.type, money_back, TransactionSplit.share_amount, Transaction.currency
        )
        .select_from(TransactionSplit)
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
        .where(*where, Transaction.amount_primary.is_(None))
    )
    rates: dict[str, Decimal] = {}
    for row in unstamped.all():
        txn_type, is_back, share, currency = row[-4:]
        if currency not in rates:
            _, rates[currency] = await _convert(
                session, Decimal("1"), currency, primary_currency
            )
        # Signed, like the stamped rows: an exact split may give the viewer
        # a negative share, which lowers the total instead of adding to it.
        _add(
            tuple(row[: len(keys)]),
            txn_type,
            is_back,
            Decimal(str(share or 0)) * rates[currency],
        )
    return out


def _viewer_shared_filters(
    user_id: uuid.UUID,
    month_start: date,
    month_end: date,
    use_effective_date: bool,
    exclude_workspace_id: Optional[uuid.UUID],
) -> tuple:
    from app.models.transaction_split import TransactionSplit

    # Cross-workspace group share projection: every membership of the
    # viewer, their own self-member included (#1305). The rows they
    # created are already counted by the workspace-scoped filter at the
    # caller, so `user_id != user_id` keeps them out here.
    date_col = reporting_date_col("accrual" if use_effective_date else "cash")
    return (
        TransactionSplit.group_member_id.in_(invited_group_member_ids(user_id)),
        in_bound_workspace(Transaction.workspace_id),
        # Avoid double-counting if the viewer also owns the parent.
        Transaction.user_id != user_id,
        # The same two types the summary sums, so a row with an unknown
        # stored type adds to neither (#345).
        Transaction.type.in_(("credit", "debit")),
        Transaction.source != "opening_balance",
        date_col >= month_start,
        date_col < month_end,
        date_col <= app_today(),
        Transaction.status == "posted",
        # Shares must follow the parent account's rollup participation.
        counts_in_rollup(Transaction.category_id),
        *(
            [Transaction.workspace_id != exclude_workspace_id]
            if exclude_workspace_id is not None
            else []
        ),
    )


def _spending_share():
    """A split share as it enters the expense total: a money-back credit's
    takes off it."""
    from app.models.transaction_split import TransactionSplit

    return case(
        (Transaction.type == "debit", TransactionSplit.share_amount),
        (is_money_back(Transaction.category_id), -TransactionSplit.share_amount),
        else_=0,
    )


async def viewer_shared_pnl(
    session: AsyncSession,
    user_id: uuid.UUID,
    month_start: date,
    month_end: date,
    use_effective_date: bool = False,
    primary_currency: Optional[str] = None,
    exclude_workspace_id: Optional[uuid.UUID] = None,
) -> tuple[float, float]:
    """Return (income, expense) totals contributed by transactions the
    viewer doesn't own but participates in via a group split.

    Concert tickets paid by a friend show up as the viewer's share in
    their own spending picture — without inflating account balances.

    `exclude_workspace_id` leaves out transactions of that workspace, for
    callers whose base total already counts them there.

    With `primary_currency`, the shares are read in that currency through
    :func:`viewer_shares_in_primary` (each at its row's date). Otherwise,
    sums are taken in raw nominal terms (only safe when all shares are
    same-currency, e.g., during single-currency tests).
    """
    from app.models.transaction_split import TransactionSplit

    where = _viewer_shared_filters(
        user_id, month_start, month_end, use_effective_date, exclude_workspace_id
    )
    if primary_currency is not None:
        totals = await viewer_shares_in_primary(session, (), where, primary_currency)
        income, expense = totals.get((), (Decimal("0"), Decimal("0")))
        return float(income), float(expense)

    result = await session.execute(
        select(
            func.sum(
                income_amount(Transaction.category_id, TransactionSplit.share_amount)
            ),
            func.sum(_spending_share()),
        )
        .select_from(TransactionSplit)
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
        .where(*where)
    )
    # Nominal sum (caller is responsible for currency homogeneity).
    income_total, expense_total = result.one()
    return float(income_total or 0), float(expense_total or 0)


async def viewer_shared_spending_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    month_start: date,
    month_end: date,
    use_effective_date: bool = False,
    primary_currency: Optional[str] = None,
    exclude_workspace_id: Optional[uuid.UUID] = None,
) -> dict:
    """Return {category_id (uuid|None): total_share_expense_float} for
    transactions where the viewer participates via a group split.

    `exclude_workspace_id` leaves out transactions of that workspace, for
    callers that already count them there.

    With `primary_currency`, totals are in that currency as in
    :func:`viewer_shared_pnl`; otherwise raw nominal sums (single-currency
    only)."""
    from app.models.transaction_split import TransactionSplit

    where = (
        *_viewer_shared_filters(
            user_id, month_start, month_end, use_effective_date, exclude_workspace_id
        ),
        counts_as_spending(Transaction.category_id),
    )
    if primary_currency is not None:
        totals = await viewer_shares_in_primary(
            session, (Transaction.category_id,), where, primary_currency
        )
        return {
            key[0]: float(expense)
            for key, (_income, expense) in totals.items()
            if expense
        }

    result = await session.execute(
        select(Transaction.category_id, func.sum(_spending_share()))
        .select_from(TransactionSplit)
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
        .where(*where)
        .group_by(Transaction.category_id)
    )
    out: dict = {}
    for cat_id, total in result.all():
        out[cat_id] = out.get(cat_id, 0.0) + float(total or 0)
    return out


def any_unmapped_pnl_line(mapped_category_ids: Iterable[uuid.UUID]):
    """SQL filter: some non-ignored, non-transfer category line is not in
    ``mapped_category_ids`` (or any such line exists when empty)."""
    mapped = list(mapped_category_ids)
    clauses = [
        TransactionCategoryLine.transaction_id == Transaction.id,
        TransactionCategoryLine.category_id.not_in(_non_pnl_category_ids()),
    ]
    if mapped:
        clauses.append(TransactionCategoryLine.category_id.notin_(mapped))
    return exists().where(*clauses)


def _default_key_for_category(cat: Category) -> Optional[str]:
    """Canonical default key for `cat`: `source_key` first (for renamed defaults), then name."""
    if cat.source is None and cat.source_key in DEFAULT_CATEGORIES:
        return cat.source_key
    if cat.source_key is not None:
        return None
    return VARIANT_TO_DEFAULT_KEY.get(normalize_category_name(cat.name))


async def resolve_viewer_category_map(
    session: AsyncSession,
    foreign_cat_ids: Iterable[Optional[uuid.UUID]],
    viewer_workspace_id: uuid.UUID,
) -> dict[uuid.UUID, Optional[Category]]:
    """Map foreign category IDs onto equivalent categories in ``viewer_workspace_id``.

    Matches first by exact normalized name, then via canonical default key
    (`source_key` or ``DEFAULT_CATEGORIES`` cross-language variants/aliases),
    enforcing ``(treat_as_transfer, is_ignored)`` compatibility and deterministic
    tie-breaking. Never returns a foreign ``Category`` instance (unmapped IDs
    resolve to ``None``).
    """
    ids = {cid for cid in foreign_cat_ids if cid is not None}
    if not ids:
        return {}

    foreign_cats = (
        await session.execute(select(Category).where(Category.id.in_(ids)))
    ).scalars().all()
    viewer_cats = (
        await session.execute(
            select(Category)
            .where(Category.workspace_id == viewer_workspace_id)
            .order_by(
                Category.is_hidden.asc(),
                Category.is_system.desc(),
                Category.name,
                Category.id,
            )
        )
    ).scalars().all()

    by_norm_name: dict[str, list[Category]] = {}
    by_default_key: dict[str, list[Category]] = {}
    for vcat in viewer_cats:
        norm = normalize_category_name(vcat.name)
        by_norm_name.setdefault(norm, []).append(vcat)
        default_key = _default_key_for_category(vcat)
        if default_key is not None:
            by_default_key.setdefault(default_key, []).append(vcat)

    def _compatible(fcat: Category, vcat: Category) -> bool:
        return (
            vcat.treat_as_transfer == fcat.treat_as_transfer
            and vcat.is_ignored == fcat.is_ignored
        )

    mapping: dict[uuid.UUID, Optional[Category]] = {cid: None for cid in ids}
    for fcat in foreign_cats:
        if fcat.workspace_id == viewer_workspace_id:
            mapping[fcat.id] = fcat
            continue
        norm = normalize_category_name(fcat.name)
        match = next(
            (vcat for vcat in by_norm_name.get(norm, ()) if _compatible(fcat, vcat)),
            None,
        )
        if match is None:
            default_key = _default_key_for_category(fcat)
            if default_key is not None:
                match = next(
                    (
                        vcat
                        for vcat in by_default_key.get(default_key, ())
                        if _compatible(fcat, vcat)
                    ),
                    None,
                )
        mapping[fcat.id] = match
    return mapping


async def matching_foreign_category_ids(
    session: AsyncSession,
    viewer_cat_ids: Iterable[uuid.UUID],
    viewer_workspace_id: uuid.UUID,
    *,
    candidate_foreign_cat_ids: Optional[Iterable[uuid.UUID]] = None,
) -> set[uuid.UUID]:
    """Return foreign category IDs that resolve to any of ``viewer_cat_ids``
    in ``viewer_workspace_id`` (symmetric inverse of ``resolve_viewer_category_map``)."""
    if bound_workspace_id() is not None:
        return set()

    target_ids = {cid for cid in viewer_cat_ids if cid is not None}
    if not target_ids:
        return set()

    cand_ids: Optional[set[uuid.UUID]] = None
    if candidate_foreign_cat_ids is not None:
        cand_ids = {cid for cid in candidate_foreign_cat_ids if cid is not None}
        if not cand_ids:
            return set()

    viewer_cats = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == viewer_workspace_id,
                Category.id.in_(target_ids),
            )
        )
    ).scalars().all()
    if not viewer_cats:
        return set()

    target_norms: set[str] = set()
    target_default_keys: set[str] = set()
    target_sigs: set[tuple[bool, bool]] = set()
    for vcat in viewer_cats:
        norm = normalize_category_name(vcat.name)
        target_norms.add(norm)
        default_key = _default_key_for_category(vcat)
        if default_key is not None:
            target_default_keys.add(default_key)
            target_norms.update(DEFAULT_KEY_TO_VARIANTS[default_key])
        target_sigs.add((vcat.treat_as_transfer, vcat.is_ignored))

    foreign_query = select(Category).where(
        Category.workspace_id != viewer_workspace_id,
        in_bound_workspace(Category.workspace_id),
    )
    if cand_ids is not None:
        foreign_query = foreign_query.where(Category.id.in_(cand_ids))
    foreign_cats = (await session.execute(foreign_query)).scalars().all()

    prematched_ids = [
        fcat.id
        for fcat in foreign_cats
        if (
            normalize_category_name(fcat.name) in target_norms
            or _default_key_for_category(fcat) in target_default_keys
        )
        and (fcat.treat_as_transfer, fcat.is_ignored) in target_sigs
    ]
    if not prematched_ids:
        return set()

    resolved = await resolve_viewer_category_map(
        session, prematched_ids, viewer_workspace_id
    )
    return {
        fid
        for fid, vcat in resolved.items()
        if vcat is not None and vcat.id in target_ids
    }
