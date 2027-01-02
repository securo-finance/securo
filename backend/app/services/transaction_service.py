import functools
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field as dataclass_field
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable, Literal, Optional, ParamSpec, TypeVar, cast

from sqlalchemy import (
    ARRAY,
    CursorResult,
    Numeric,
    Uuid,
    and_,
    any_,
    case,
    delete,
    exists,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from app.core import row_security
from app.core.app_clock import app_today
from app.core.currency import check_transaction_currency, same_currency
from app.core.money import (
    MoneyOutOfRange,
    bounded_conversion,
    bounded_fx_rate,
    bounded_money,
    check_zero_rate,
)
from app.core.shared_scope import (
    bound_workspace_id,
    in_bound_workspace,
    invited_group_member_ids,
    viewer_member_predicate,
)
from app.models.transaction import USER_EDITED_KEY, Transaction, mark_payee_removed
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction_attachment import TransactionAttachment
from app.models.account import Account, account_shown_name
from app.models.account_card import AccountCard
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.payee import Payee
from app.models.user import User
from app.schemas.transaction import (
    DescriptionSuggestion,
    InstallmentSeriesCreate,
    TransactionCreate,
    TransactionUpdate,
    TransferCreate,
)
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import (
    asset_income_service,
    category_line_service,
    notification_service,
    reconciliation_service,
    reimbursement_service,
    rule_asset_links,
    split_service,
)
from app.services.account_service import get_account, get_running_balances
from app.services.deleted_synced_service import remember_deleted
from app.services.primary_restamp_service import RATE_SCALE, typed_primary_amount
from app.services.credit_card_service import (
    apply_effective_date,
    bill_purchase_window,
    cc_cycle_bill_due_dates,
    start_after_published_bill,
)
from app.services.reimbursement_netting import excess_rows, tag_reimbursed_parts
from app.services.rule_service import (
    apply_rules_to_transaction,
    keep_sharing_rule,
    link_posted_row,
    share_by_rule,
    settle_rows_by_rule,
)
from app.services.transfer_detection_service import detect_transfer_pairs
from app.services.fx_rate_service import (
    ACCOUNT_AMOUNT_FROM_BANK,
    ACCOUNT_AMOUNT_FROM_USER,
    PrimaryStamp,
    convert as fx_convert,
    has_exact_date_rate,
    rates_in_callers_transaction,
    resolve_primary_stamp,
    stamp_account_amount,
    stamp_primary_amount,
)
from app.services.viewer_currency import viewer_currency
from app.services._query_filters import (
    counts_as_spending,
    is_income,
    is_money_back,
    others_in_stamp,
    share_by_line,
    pnl_direction,
    CATEGORY_LINE,
    any_line_in,
    any_unmapped_pnl_line,
    category_counts_as_pnl,
    counts_as_pnl,
    counts_as_user_pnl_row,
    in_bill_window,
    is_not_ignored,
    is_transfer,
    is_transfer_row,
    line_category_id,
    line_primary_or_amount,
    matching_foreign_category_ids,
    reporting_date_col,
    reporting_date_value,
    resolve_viewer_category_map,
    shared_classification,
    shared_row_where,
    with_category_lines,
    member_shares,
)
from app.services.recurring_transaction_service import _advance_date
from app.services import goal_allocation_service
from app.services.goal_service import _lock_pocket_account


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _rates_with_the_write(
    write: Callable[_P, Awaitable[_R]],
) -> Callable[_P, Awaitable[_R]]:
    """Store a rate this write fetches on demand with the write itself.

    Outside this, the FX service commits the request's session as soon as it
    fetches a missing rate, which also stores the half-done row; a write that
    then fails would leave it behind (#2549). Inside, the rate is written in a
    savepoint and goes in, or out, with the write's own commit."""

    @functools.wraps(write)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with rates_in_callers_transaction():
            return await write(*args, **kwargs)

    return run


async def _candidate_foreign_category_ids(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    foreign_tx_ids_subq,
) -> set[uuid.UUID]:
    """Distinct foreign category IDs referenced by cross-workspace rows
    reachable in the current query scope (plain or split category lines)."""
    if bound_workspace_id() is not None or foreign_tx_ids_subq is None:
        return set()
    rows = await session.execute(
        with_category_lines(
            select(line_category_id()).select_from(Transaction)
        )
        .where(
            Transaction.id.in_(foreign_tx_ids_subq),
            Transaction.workspace_id != workspace_id,
            in_bound_workspace(Transaction.workspace_id),
            line_category_id().is_not(None),
        )
        .distinct()
    )
    return {cid for cid in rows.scalars().all() if cid is not None}


async def _ensure_category_in_workspace(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    category_id: Optional[uuid.UUID],
) -> None:
    if category_id is None:
        return
    result = await session.execute(
        select(Category.id).where(
            Category.id == category_id,
            Category.workspace_id == workspace_id,
        )
    )
    if result.scalar_one_or_none() is None:
        raise ValueError("Category not found")


async def _ensure_payee_in_workspace(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    payee_id: Optional[uuid.UUID],
) -> None:
    if payee_id is None:
        return
    result = await session.execute(
        select(Payee.id).where(
            Payee.id == payee_id,
            Payee.workspace_id == workspace_id,
        )
    )
    if result.scalar_one_or_none() is None:
        raise ValueError("Payee not found")


def _apply_fx_override(transaction, amount, amount_primary=None, fx_rate_used=None):
    """Apply manual FX override values to a transaction.

    - Both provided → use as-is
    - Only amount_primary → derive rate = amount_primary / amount
    - Only fx_rate_used → derive amount_primary = amount * fx_rate_used
    """
    from decimal import Decimal, ROUND_HALF_UP

    amount = Decimal(str(amount))
    if amount_primary is not None and fx_rate_used is not None:
        # An edit may leave `amount` out; only here is the row's amount known.
        try:
            check_zero_rate(amount, Decimal(str(amount_primary)), Decimal(str(fx_rate_used)))
        except ValueError as exc:
            raise MoneyOutOfRange(str(exc)) from exc
        transaction.amount_primary = Decimal(str(amount_primary))
        transaction.fx_rate_used = Decimal(str(fx_rate_used))
    elif amount_primary is not None:
        transaction.amount_primary = Decimal(str(amount_primary))
        if amount:
            transaction.fx_rate_used = _bounded_derived(
                bounded_fx_rate, Decimal(str(amount_primary)) / amount, "fx_rate_used"
            )
        else:
            transaction.fx_rate_used = Decimal("1")
    elif fx_rate_used is not None:
        transaction.fx_rate_used = Decimal(str(fx_rate_used))
        transaction.amount_primary = _bounded_derived(
            bounded_money, amount * Decimal(str(fx_rate_used)), "amount_primary"
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def _fx_override_in_owner_currency(
    session: AsyncSession,
    editor_id: uuid.UUID,
    tx: Transaction,
    update_data: dict,
    amount_primary_shown: Optional[Decimal] = None,
) -> dict:
    """Bring a conversion another member sent back to the row owner's currency.

    `amount_primary` is stamped in the owner's display currency, and the list
    shows it converted to the viewer's (#269). The dialog sends back what it
    was shown, so without this an edit of the description by a member who
    displays euros wrote 280,80 € over the owner's R$ 1.560 (#440).

    A conversion equal to what the editor was shown is dropped, so the
    owner's stamp (and the figure they typed) stays as it is. A changed one
    is converted into the owner's currency at the date the row is saved
    with, and refused when there is no stored rate to do that with.

    What the editor was shown is the `amount_primary_shown` the client sends
    with the save; a rate synced while the row was open moves the conversion
    the server would show now, so that one only stands in when the client
    did not say. The web dialog also leaves an untouched conversion out.
    """
    if (
        tx.user_id is None
        or tx.user_id == editor_id
        or not ({"amount_primary", "fx_rate_used"} & update_data.keys())
    ):
        return update_data
    editor = await session.get(User, editor_id)
    viewer = await viewer_currency(session, editor.primary_currency if editor else None)
    if await viewer.stamp_currency(session, tx.user_id) == viewer.currency:
        return update_data

    amount_primary = update_data.get("amount_primary")
    fx_rate = update_data.get("fx_rate_used")
    if amount_primary is None and fx_rate is None:
        # Clearing the conversion restamps it in the owner's currency.
        return update_data

    update_data = dict(update_data)
    amount = Decimal(str(update_data.get("amount", tx.amount)))
    amount_unchanged = amount == Decimal(str(tx.amount))
    shown = await viewer.convert(
        session, tx.user_id, tx.amount_primary, tx.date,
        currency=tx.currency, amount=tx.amount,
    )
    if amount_unchanged and shown is not None:
        # The stored stamp itself counts as an echo too: a client that read
        # the row unconverted sends it back as it was (#440).
        stored = Decimal(str(tx.amount_primary))
        seen = [shown, stored]
        if amount_primary_shown is not None:
            seen.append(Decimal(str(amount_primary_shown)).quantize(Decimal("0.01")))
        if amount_primary is not None:
            sent = Decimal(str(amount_primary)).quantize(Decimal("0.01"))
            echoed = sent in seen
        else:
            sent_rate = Decimal(str(fx_rate))
            echoed = (
                bool(amount)
                and any(
                    abs(sent_rate - abs(value / amount)) <= Decimal("1E-8")
                    for value in seen
                )
            ) or (
                tx.fx_rate_used is not None
                and abs(sent_rate - Decimal(str(tx.fx_rate_used))) <= Decimal("1E-8")
            )
        if echoed:
            update_data.pop("amount_primary", None)
            update_data.pop("fx_rate_used", None)
            return update_data

    # The echo is judged at the date the editor was shown; a conversion
    # they typed belongs to the date the row is saved with.
    on_date = update_data.get("date") or tx.date
    if not await viewer.has_rate(session, tx.user_id, on_date):
        raise ValueError(
            f"No exchange rate between {viewer.currency} and "
            f"{await viewer.stamp_currency(session, tx.user_id)} on {on_date.isoformat()} "
            "to save the converted amount in the owner's currency"
        )
    ratio = await viewer.ratio(session, tx.user_id, on_date)
    update_data.pop("fx_rate_used", None)
    if amount_primary is not None:
        update_data["amount_primary"] = _bounded_derived(
            bounded_money, Decimal(str(amount_primary)) / ratio, "amount_primary"
        ).quantize(Decimal("0.01"))
    else:
        update_data.pop("amount_primary", None)
        update_data["fx_rate_used"] = _bounded_derived(
            bounded_fx_rate, Decimal(str(fx_rate)) / ratio, "fx_rate_used"
        )
    return update_data


def _bounded_derived(bound, value, field):
    """A derived conversion bounded like a typed one (issue #321): an edit
    keeps the stored amount, so only here can its product be checked."""
    try:
        return bound(value, field, allow_zero=True)
    except ValueError as exc:
        raise MoneyOutOfRange(str(exc)) from exc


async def _keep_typed_primary(
    session: AsyncSession, transaction: Transaction, user_id: uuid.UUID
) -> None:
    """Remember the converted amount the user just typed (ADR 0031).

    `amount_primary` is rewritten when the display currency changes; this
    copy is what brings the typed figure back when it changes back.
    """
    user = await session.get(User, user_id)
    if (
        user is None
        or transaction.amount_primary is None
        or same_currency(transaction.currency, user.primary_currency)
    ):
        _drop_typed_primary(transaction)
        return
    transaction.amount_primary_typed = Decimal(str(transaction.amount_primary)).quantize(
        Decimal("0.01")
    )
    transaction.amount_primary_typed_currency = user.primary_currency


def _drop_typed_primary(transaction: Transaction) -> None:
    """Forget a typed conversion once the primary amount is derived again."""
    transaction.amount_primary_typed = None
    transaction.amount_primary_typed_currency = None


async def _restore_typed_primary(
    session: AsyncSession, transaction: Transaction, user_id: uuid.UUID
) -> bool:
    """Put back the typed conversion after a stamp derived it from a rate.

    Returns whether a typed figure was put back, so the caller knows the
    primary amount no longer comes from the rate.
    """
    user = await session.get(User, user_id)
    typed = typed_primary_amount(transaction, user.primary_currency) if user else None
    if typed is None:
        return False
    transaction.amount_primary, transaction.fx_rate_used = typed
    return True


FlagDue = Literal["overdue", "soon"]
# `linked`: either side of a reimbursement link; `anchor`: has reimbursements
# linked to it; `counterpart`: is itself a reimbursement of another row.
ReimbursementFilter = Literal["linked", "anchor", "counterpart", "unlinked"]
# "Soon" is today and the week after it.
FLAG_DUE_SOON_DAYS = 7


def _counts_in_total(direction: str, category_ids: Optional[Iterable[uuid.UUID]] = None):
    """SQL filter for a transaction list: the row, or a category line of it,
    counts in the income or in the expense total (`is_money_back`). With
    `category_ids`, the line that counts is one in those categories, so a
    credit part salary and part refund is no spending of Salary."""
    counting = [Category.treat_as_transfer.is_(False), Category.is_ignored.is_(False)]
    if category_ids is not None:
        counting.append(Category.id.in_(category_ids))
    if direction == "expense":
        shared = (
            [shared_row_where(lambda c: c.money_back_amount.is_not(None))]
            if row_security.enabled() else []
        )
        return or_(
            counts_as_spending(Transaction.category_id),
            and_(
                Transaction.type == "credit",
                any_line_in(select(Category.id).where(Category.is_income.is_(False), *counting)),
            ),
            *shared,
        )
    has_lines = exists().where(TransactionCategoryLine.transaction_id == Transaction.id)
    return and_(
        is_income(Transaction.category_id),
        or_(
            not_(has_lines),
            any_line_in(select(Category.id).where(Category.is_income.is_(True), *counting)),
        ),
    )


async def _shared_lines_share(
    session: AsyncSession, scope_ids, primary, share_fraction, *, transfer: bool
) -> dict:
    """{type: amount} of the viewer's part of the category lines of split rows
    shared from another workspace, with row security on (#2080).

    Such a row arrives without its lines (ADR 0043), so the summary sees one
    part. Postgres says, without the categories, how much of its lines is out
    of P/L (`transfer` False: for the rows only partly out, the share that
    moves from income or expense to excluded) or transfer-like (`transfer`
    True: what the transfer filter counts of it, all excluded). With
    `transfer` False, `"money_back"` is the part of the credits' counting
    lines that takes off spending instead of adding to income (#1177).
    """
    c = shared_classification().c
    if transfer:
        amount, back = c.transfer_amount, literal(None, Numeric)
        own = c.transfer.is_(False)
        which = (Transaction.transfer_pair_id.is_(None),)
    else:
        amount, back = c.outside_amount, c.money_back_amount
        own = c.lines_counting.is_(True)
        # Only what the summary counted: not a row out for another reason.
        which = (counts_as_pnl(Transaction.category_id),)
    # The few rows the function answers, read once. They drive the statement
    # through the primary key (`id = ANY(...)`, as in `shared_row_where`):
    # joined as a table instead, the planner guesses the function's size and
    # scans the whole transactions table to keep a handful of rows (#753).
    lines = (
        select(c.transaction_id, amount.label("amount"), back.label("back"))
        .where(or_(amount.is_not(None), back.is_not(None)), own)
        .cte("shared_lines")
        .prefix_with("MATERIALIZED")
    )
    ids = func.array(select(lines.c.transaction_id).scalar_subquery(), type_=ARRAY(Uuid))

    def share_of(part):
        return func.sum(
            func.abs(primary * part * literal_column("1.0"))
            / func.nullif(func.abs(Transaction.amount), 0)
            * share_fraction
        )

    rows = await session.execute(
        select(Transaction.type, share_of(lines.c.amount), share_of(lines.c.back))
        .join(lines, lines.c.transaction_id == Transaction.id)
        .where(
            Transaction.id == any_(ids),
            Transaction.id.in_(scope_ids),
            Transaction.type.in_(("credit", "debit")),
            *which,
        )
        .group_by(Transaction.type)
    )
    out: dict = {}
    for row_type, total, money_back in rows:
        out[row_type] = Decimal(str(total or 0))
        if money_back:
            out["money_back"] = out.get("money_back", Decimal("0")) + Decimal(str(money_back))
    return out


@dataclass
class CollapsedTransfers:
    """Asks `get_transactions` to list each linked transfer as one row (#2688),
    and carries back what that leaves out of the returned tuple."""

    #: The incoming leg of each pair on the page, by the id of its outgoing row.
    legs: dict[uuid.UUID, Transaction] = dataclass_field(default_factory=dict)
    #: Transactions in the filtered scope; the returned total counts rows.
    transaction_total: int = 0


def _collapsible_pairs(workspace_id: uuid.UUID, scope):
    """`transfer_pair_id`s that list as one row within `scope`, a query of the
    list: exactly two rows of the workspace hold the id, both in the scope, in
    different accounts, one debit and one credit.
    """
    # Rows of another workspace never pair, and only transfer rows matter.
    narrowed = [
        Transaction.workspace_id == workspace_id,
        Transaction.transfer_pair_id.is_not(None),
    ]
    listed = scope.where(*narrowed).with_only_columns(Transaction.id.label("id")).subquery()
    # Counted over every row holding the id: a third one the filters hide
    # still makes the pair ambiguous.
    return (
        select(Transaction.transfer_pair_id.label("pair_id"))
        .outerjoin(listed, listed.c.id == Transaction.id)
        .where(*narrowed)
        .group_by(Transaction.transfer_pair_id)
        # It reads `transactions` on its own, also inside a query of that table.
        .correlate(None)
        .having(
            func.count() == 2,
            func.count(listed.c.id) == 2,
            func.count(func.distinct(Transaction.account_id)) == 2,
            func.count().filter(Transaction.type == "debit") == 1,
            func.count().filter(Transaction.type == "credit") == 1,
        )
    )


async def get_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    account_id: Optional[uuid.UUID] = None,
    category_id: Optional[uuid.UUID] = None,
    payee_id: Optional[uuid.UUID] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    page: int = 1,
    limit: int = 50,
    include_opening_balance: bool = False,
    search: Optional[str] = None,
    uncategorized: bool = False,
    shared_as_uncategorized: bool = False,
    txn_type: Optional[str] = None,
    skip_pagination: bool = False,
    exclude_transfers: bool = False,
    account_ids: Optional[list[uuid.UUID]] = None,
    category_ids: Optional[list[uuid.UUID]] = None,
    accounting_mode: Optional[str] = None,
    tags: Optional[list[str]] = None,
    bill_id: Optional[uuid.UUID] = None,
    group_id: Optional[uuid.UUID] = None,
    unbilled_only: bool = False,
    statement_view: bool = False,
    sort_by: Optional[str] = None,
    sort_dir: str = "desc",
    transaction_ids: Optional[list[uuid.UUID]] = None,
    currency: Optional[str] = None,
    min_amount: Optional[float] = None,
    max_amount: Optional[float] = None,
    account_types: Optional[list[str]] = None,
    linked_card_ids: Optional[list[uuid.UUID]] = None,
    status: Optional[str] = None,
    include_summary: bool = False,
    user_pnl_only: bool = False,
    exclude_ignored: bool = False,
    exclude_hidden_from_dashboard: bool = False,
    flagged_only: bool = False,
    flag_due: Optional[FlagDue] = None,
    unpaid_only: bool = False,
    unread_only: bool = False,
    reimbursement: Optional[ReimbursementFilter] = None,
    include_running_balance: bool = False,
    primary_currency: Optional[str] = None,
    workspace_only: bool = False,
    open_accounts_only: bool = False,
    collapse_transfers: Optional[CollapsedTransfers] = None,
) -> tuple[list[Transaction], int, Optional[dict]]:
    """List transactions for a workspace.

    `workspace_id` scopes the tenant (which transactions are visible). `user_id`
    is the *viewer* — used for Splitwise projection (linked-member visibility,
    is-shared tagging) which is identity-based, not tenancy-based.

    `include_running_balance` fills `running_balance` (and, for an account in a
    currency other than `primary_currency`, `running_balance_primary`) when the
    list is one account's ledger from `from_date` in the default order, a
    credit card's statement window included; see `_running_balance_account`.

    `workspace_only` drops the viewer's shares of group expenses that live in
    another workspace, which the default scope adds. A queue the viewer clears
    from this workspace asks for it: the write that would clear the row is
    scoped to this workspace, so a shared row from another one stays pending
    forever (the unread queue and the dashboard's categorize counter, #469).

    `open_accounts_only` drops rows of closed accounts. The dashboard's
    categorize counter leaves them out (#2172), so the list it opens does too;
    report drill-downs keep them, as a closed account's history stays in the
    period totals (#1112).

    `collapse_transfers` lists a linked transfer as one row, its debit: the
    credit leg is left out of the rows and the returned total, and comes back
    in the object passed, enriched like any row. See `_collapsible_pairs`.
    The summary is the same either way.
    """
    # In "accrual" mode, bucket/order by effective_date so list filters
    # line up with the cash-flow view used by the dashboard and reports.
    # When the user has set a manual cycle override (effective_bill_date)
    # we honor it FIRST regardless of accounting mode — that's the whole
    # point of the override (issue #92, LucasFidelis suggestion). Shared
    # with the dashboard/report/budget aggregations so a transaction lands
    # in the same month everywhere (issue #232).
    date_col = reporting_date_col(accounting_mode or "cash")

    # Group-scope visibility: when the caller filters by a group they
    # have access to (owner or linked member), bypass the user-owns-it
    # check and return that group's transactions instead. Lets a linked
    # member view the owner's transactions for shared groups.
    use_group_scope = False
    if group_id is not None:
        from app.services.group_service import get_group_visible

        accessible = await get_group_visible(session, group_id, workspace_id, user_id)
        if accessible is None:
            return [], 0, None
        use_group_scope = True

    # CC statement views use bank-truth: charges fall in a cycle by purchase
    # date, independent of the user's cash/accrual reporting preference. The
    # explicit statement_view flag covers manual historical cycles that have
    # neither a bill_id nor unbilled_only (issue #1330).
    bill_view_date_col = func.coalesce(
        Transaction.effective_bill_date,
        Transaction.date,
    )
    in_statement_view = bill_id is not None or unbilled_only or statement_view
    filter_date_col = bill_view_date_col if in_statement_view else date_col
    # Base query: user's own transactions (manual or via account), or
    # group-scoped when `group_id` resolves to a visible group.
    load_options = (
        selectinload(Transaction.category),
        selectinload(Transaction.account),
        selectinload(Transaction.payee_entity),
        selectinload(Transaction.splits),
    )
    base_query = (
        select(Transaction)
        .outerjoin(Account)
        .outerjoin(BankConnection)
        .outerjoin(Payee, Transaction.payee_id == Payee.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .options(*load_options)
    )
    if transaction_ids:
        base_query = base_query.where(Transaction.id.in_(transaction_ids))
    foreign_tx_ids_subq = None
    union_shared_ids = None
    if use_group_scope:
        from app.models.group import GroupMember
        from app.models.transaction_split import TransactionSplit

        member_ids_subq = select(GroupMember.id).where(GroupMember.group_id == group_id)
        tx_ids_subq = (
            select(TransactionSplit.transaction_id)
            .where(TransactionSplit.group_member_id.in_(member_ids_subq))
            .distinct()
        )
        foreign_tx_ids_subq = tx_ids_subq
        # A group can hold splits of expenses from other workspaces; a token
        # bound to one workspace still reads only that workspace's.
        base_query = base_query.where(
            Transaction.id.in_(tx_ids_subq),
            in_bound_workspace(Transaction.workspace_id),
        )
    elif workspace_only:
        # A queue view of this workspace's own rows. Kept instead of the
        # generic scope so a caller that means "rows I can act on here" does
        # not pick up shares of another workspace's rows (#469).
        base_query = base_query.where(Transaction.workspace_id == workspace_id)
    else:
        # Default scope: transactions in this workspace PLUS cross-workspace
        # shares the viewer participates in. The union surfaces the
        # viewer's "Concert Tickets · share $90" from another workspace
        # alongside their own expenses; account-balance integrity is
        # preserved because the parent tx's account still belongs to the
        # original owner. Two predicates keep it from double-surfacing:
        # rows of this workspace are already native here, and rows the
        # viewer created are already native in their own workspace, so
        # they never come back as "shared" after a workspace switch.
        # Membership, not who created the parent, decides what the viewer
        # sees: the group owner gets the invited member's expense and the
        # invited member gets the owner's (#1305).
        from app.models.transaction_split import TransactionSplit

        viewer_member_ids = invited_group_member_ids(user_id)
        shared_tx_ids = (
            select(TransactionSplit.transaction_id)
            .join(Transaction, Transaction.id == TransactionSplit.transaction_id)
            .where(
                TransactionSplit.group_member_id.in_(viewer_member_ids),
                Transaction.workspace_id != workspace_id,
                Transaction.user_id != user_id,
                in_bound_workspace(Transaction.workspace_id),
            )
            .distinct()
        )
        foreign_tx_ids_subq = shared_tx_ids
        if _scope_as_union():
            # Read as two arms after the filters below (issue #2076): an `OR`
            # of the two hides the workspace_id index and scans the table.
            union_shared_ids = shared_tx_ids
        else:
            base_query = base_query.where(
                or_(
                    Transaction.workspace_id == workspace_id,
                    Transaction.id.in_(shared_tx_ids),
                )
            )

    # Exclude opening_balance transactions from the normal list unless explicitly requested
    if not include_opening_balance:
        base_query = base_query.where(Transaction.source != "opening_balance")

    # Apply filters
    # Multi-id filters take precedence over single-id filters.
    if account_ids:
        base_query = base_query.where(Transaction.account_id.in_(account_ids))
    elif account_id:
        base_query = base_query.where(Transaction.account_id == account_id)
    # A split row matches when any of its parts is in the filter.
    filter_category_ids = list(category_ids) if category_ids else (
        [category_id] if category_id else []
    )
    cand_foreign_cat_ids: Optional[set[uuid.UUID]] = None
    foreign_cat_ids: set[uuid.UUID] = set()
    if filter_category_ids:
        cand_foreign_cat_ids = await _candidate_foreign_category_ids(
            session, workspace_id, foreign_tx_ids_subq
        )
        if cand_foreign_cat_ids:
            foreign_cat_ids = await matching_foreign_category_ids(
                session,
                filter_category_ids,
                workspace_id,
                candidate_foreign_cat_ids=cand_foreign_cat_ids,
            )
            # Also allow drilling down directly on an unmapped foreign category
            # slice emitted by Dashboard or Income & Expenses reports.
            direct_foreign_candidates = set(filter_category_ids) & cand_foreign_cat_ids
            if direct_foreign_candidates:
                direct_resolved = await resolve_viewer_category_map(
                    session, direct_foreign_candidates, workspace_id
                )
                foreign_cat_ids |= {
                    cid
                    for cid in direct_foreign_candidates
                    if direct_resolved.get(cid) is None
                }
        cat_clauses = [
            and_(
                Transaction.workspace_id == workspace_id,
                or_(
                    Transaction.category_id.in_(filter_category_ids),
                    any_line_in(filter_category_ids),
                ),
            )
        ]
        if foreign_cat_ids:
            cat_clauses.append(
                and_(
                    Transaction.workspace_id != workspace_id,
                    or_(
                        Transaction.category_id.in_(foreign_cat_ids),
                        any_line_in(foreign_cat_ids),
                    ),
                )
            )
        base_query = base_query.where(or_(*cat_clauses))
    if payee_id:
        base_query = base_query.where(Transaction.payee_id == payee_id)
    if uncategorized and shared_as_uncategorized:
        # The reports' view of uncategorized: this workspace's rows without
        # a category, plus the viewer's shares of expenses from other
        # workspaces whose categories (or any PnL category line) do not map
        # to any category in this workspace.
        if cand_foreign_cat_ids is None:
            cand_foreign_cat_ids = await _candidate_foreign_category_ids(
                session, workspace_id, foreign_tx_ids_subq
            )
        mapped_foreign_ids: set[uuid.UUID] = set()
        if cand_foreign_cat_ids:
            viewer_cat_ids = (
                await session.execute(
                    select(Category.id).where(Category.workspace_id == workspace_id)
                )
            ).scalars().all()
            if viewer_cat_ids:
                mapped_foreign_ids = await matching_foreign_category_ids(
                    session,
                    viewer_cat_ids,
                    workspace_id,
                    candidate_foreign_cat_ids=cand_foreign_cat_ids,
                )
        plain_unmapped = (
            and_(
                Transaction.has_category_lines.is_(False),
                or_(
                    Transaction.category_id.is_(None),
                    Transaction.category_id.notin_(mapped_foreign_ids),
                ),
            )
            if mapped_foreign_ids
            else Transaction.has_category_lines.is_(False)
        )
        split_unmapped = and_(
            Transaction.has_category_lines.is_(True),
            any_unmapped_pnl_line(mapped_foreign_ids),
        )
        foreign_uncat_clause = and_(
            Transaction.workspace_id != workspace_id,
            Transaction.type == "debit",
            or_(plain_unmapped, split_unmapped),
        )
        base_query = base_query.where(
            or_(
                and_(
                    Transaction.workspace_id == workspace_id,
                    Transaction.category_id.is_(None),
                    Transaction.has_category_lines.is_(False),
                ),
                foreign_uncat_clause,
            ),
            Transaction.transfer_pair_id.is_(None),
        )
    elif uncategorized:
        # A split row has no category of its own, but every part has one.
        base_query = base_query.where(
            Transaction.category_id == None,
            Transaction.has_category_lines.is_(False),
            Transaction.transfer_pair_id.is_(None),
        )
    if exclude_transfers:
        base_query = base_query.where(Transaction.transfer_pair_id.is_(None))
    if user_pnl_only:
        # Closed accounts are not excluded here: their history stays in the
        # period totals this list drills into (issue #1112).
        base_query = base_query.where(counts_as_user_pnl_row())
    if exclude_ignored:
        # Only drops rows; the summary below keeps computing over the same
        # filtered set, so the totals a hidden list shows stay the totals of
        # what it is showing.
        base_query = base_query.where(is_not_ignored())
        if row_security.enabled():
            # The category of a row shared from another workspace is hidden.
            base_query = base_query.where(~shared_row_where(lambda c: c.ignored))
    if exclude_hidden_from_dashboard:
        # Display only (#2056): the dashboard's list asks for it, while its
        # totals come from the dashboard summary, which still counts the row.
        # Like every filter here, the summary below covers what the list shows.
        # The flag belongs to the workspace that set it, like a flag: a share
        # of another workspace's row is never hidden by the owner's choice.
        base_query = base_query.where(
            or_(
                Transaction.workspace_id != workspace_id,
                Transaction.hide_from_dashboard.is_(False),
            )
        )
    if flagged_only or flag_due is not None:
        base_query = base_query.where(_flagged_in_workspace(workspace_id, flag_due))
    if unpaid_only:
        base_query = base_query.where(Transaction.is_paid.is_(False))
    if unread_only:
        # The review queue of issue #636: only rows nobody has looked at yet.
        # Scoped to this workspace on purpose. The default list also surfaces
        # shared rows owned by another workspace, and the read endpoints only
        # clear rows of this one, so counting a shared row here would leave a
        # queue that never empties.
        base_query = base_query.where(
            Transaction.is_read.is_(False),
            Transaction.workspace_id == workspace_id,
        )
    if reimbursement is not None:
        base_query = base_query.where(_reimbursement_link_filter(workspace_id, reimbursement))
    if txn_type == "transfer":
        # Not a value of the `type` column: a transfer is still stored as a
        # credit or a debit, so this narrows to the transfer family instead.
        base_query = base_query.where(is_transfer_row())
    elif txn_type in ("income", "expense"):
        # Not a stored type either: the total a row counts in (#1177). The
        # dashboard's cards open their rows this way. A split credit can be
        # part income and part money back, so it lists in both.
        in_total = _counts_in_total(
            txn_type, set(filter_category_ids) | foreign_cat_ids if filter_category_ids else None
        )
        if user_pnl_only and from_date and to_date and not account_ids and not account_id:
            # An expense paid back more than in full is income for the excess,
            # as on the card (ADR 0033). Picked accounts count full amounts.
            if primary_currency is None:
                from app.models.user import User

                list_user = await session.get(User, user_id)
                primary_currency = list_user.primary_currency if list_user else None
            over = await excess_rows(
                session, user_id, workspace_id, txn_type, from_date, to_date,
                accounting_mode=accounting_mode or "cash",
                primary_currency=primary_currency,
                category_ids=set(filter_category_ids) if filter_category_ids else None,
            )
            if over:
                in_total = or_(in_total, Transaction.id.in_(over))
        base_query = base_query.where(in_total)
    elif txn_type:
        base_query = base_query.where(Transaction.type == txn_type)
    if status:
        base_query = base_query.where(Transaction.status == status)
    if currency:
        # Native-currency filter — match the column verbatim. Lets agents
        # answer "do I have any EUR transactions?" without text-searching
        # the description column.
        base_query = base_query.where(Transaction.currency == currency.upper())
    # The viewer's display currency: a row another member of a shared
    # workspace created is stamped in that member's currency, and the list
    # shows it converted (#269). Amount bounds, the amount sort and the
    # footer all read rows through it, so they agree with what is shown.
    viewer = None
    if (
        include_summary
        or min_amount is not None
        or max_amount is not None
        or sort_by == "amount"
    ):
        if primary_currency is None:
            from app.models.user import User

            viewer_user = await session.get(User, user_id)
            primary_currency = viewer_user.primary_currency if viewer_user else None
        viewer = await viewer_currency(session, primary_currency)
    if min_amount is not None or max_amount is not None:
        # Amount filters operate on the primary-currency value when
        # available so cross-currency totals make sense; fall back to the
        # native amount on rows that haven't been stamped yet. The stamp is
        # read in the viewer's currency, as the list shows it.
        assert viewer is not None
        amount_expr = func.coalesce(viewer.amount(), Transaction.amount)
        if min_amount is not None:
            base_query = base_query.where(amount_expr >= min_amount)
        if max_amount is not None:
            base_query = base_query.where(amount_expr <= max_amount)
    if account_types:
        base_query = base_query.where(Account.type.in_(account_types))
    if open_accounts_only:
        base_query = base_query.where(Account.is_closed.is_(False))
    if linked_card_ids:
        # A card final is scoped to its account. Filtering by AccountCard.id
        # avoids matching an unrelated account that happens to share the same
        # final four, and keeps user-owned labels as the UI's source of truth.
        linked_card_pairs = (
            select(AccountCard.account_id, AccountCard.masked_number)
            .where(
                AccountCard.workspace_id == workspace_id,
                AccountCard.id.in_(linked_card_ids),
            )
        )
        base_query = base_query.where(
            tuple_(Transaction.account_id, Transaction.card_masked_number).in_(
                linked_card_pairs
            )
        )
    # Bill-driven filter: when the caller passes bill_id, include
    #   (a) txs linked to this bill via Pluggy's billId mapping (handles
    #       charges the bank rolled into a bill whose nominal range doesn't
    #       contain them — e.g. a 30/03 charge in the May statement), AND
    #   (b) txs with NO bill_id (manual / OFX / CSV / recurring fills) whose
    #       bucketing date falls in the cycle window. Without (b) we'd drop
    #       user-added entries that exist precisely to compensate for txs
    #       the provider failed to fetch (issue #92, abdalanervoso's Wellhub
    #       case on Bradesco).
    # Without bill_id (cycle-math cycles or non-CC), apply the date window
    # straight to all txs.
    from sqlalchemy import and_ as _and

    # Single-account date window: if it is exactly one bill cycle of a
    # credit card account, membership is bill-based, not window-based.
    # A manual effective_bill_date names a bill by its DUE date, and a
    # due date can sit inside the NEXT cycle's purchase window (close 24
    # / due 18: the Aug bill is due 08-18, inside the Sep window 07-24 to
    # 08-23), so window bucketing put overridden txs on the wrong bill
    # and emptied their own bill (issue #563). The rule: no override
    # stays in the window exactly as before; an override belongs to this
    # bill when it falls after the previous bill's due date and on or
    # before this bill's due date, so every override date maps to
    # exactly one bill. Any other window shape, or an account whose
    # close/due days make two bills share a due date (degenerate), keeps
    # the historical behavior untouched. A published bill (`bill_id`)
    # applies the same rule to its rows without a bill link, so an
    # override set before its bill was published still lands on that bill
    # and on no other bar.
    cycle = None
    if from_date is not None and to_date is not None:
        # The list endpoint funnels the single account_id param into
        # account_ids, so accept either shape when exactly one account
        # is in scope. `account_ids` wins over `account_id`, as in the
        # account filter above, so the calendar is the listed account's.
        if account_ids:
            single_account = account_ids[0] if len(account_ids) == 1 else None
        else:
            single_account = account_id
        if single_account is not None:
            acct_row = (
                await session.execute(
                    select(
                        Account.type,
                        Account.statement_close_day,
                        Account.payment_due_day,
                    ).where(Account.id == single_account)
                )
            ).first()
            if acct_row is not None and acct_row[0] == "credit_card":
                cycle = cc_cycle_bill_due_dates(
                    from_date, to_date, acct_row[1], acct_row[2]
                )
                if cycle is not None and bill_id is None and unbilled_only:
                    # Same start as the bar's totals (see
                    # `start_after_published_bill`).
                    from app.models.credit_card_bill import CreditCardBill  # local — avoid cycle

                    latest_due = await session.scalar(
                        select(func.max(CreditCardBill.due_date)).where(
                            CreditCardBill.account_id == single_account,
                            CreditCardBill.due_date < cycle["this"],
                        )
                    )
                    cycle = start_after_published_bill(
                        cycle, from_date, acct_row[1], latest_due,
                    )
    if cycle is not None and bill_id is not None:
        # A published bill's view sends its due-to-due window, which can
        # also read as the purchase cycle of a later bill (close 6 / due 5).
        # The rule only holds when that cycle is this bill's own.
        from app.models.credit_card_bill import CreditCardBill  # local — avoid cycle

        bill_due = await session.scalar(
            select(CreditCardBill.due_date).where(CreditCardBill.id == bill_id)
        )
        if bill_due != cycle["this"]:
            cycle = None
    override = Transaction.effective_bill_date
    # Bill-based membership of this one cycle; None for any other window.
    in_cycle = None
    # Only the cycle still open today also catches overrides past its own
    # bill (issue #162): no bar exists for those yet.
    past_this_bill = None
    if (
        cycle is not None
        and not cycle["degenerate"]
        and from_date is not None
        and to_date is not None
    ):
        in_cycle = or_(
            _and(
                override.is_(None),
                filter_date_col >= from_date,
                filter_date_col <= to_date,
            ),
            _and(override > cycle["prev"], override <= cycle["this"]),
        )
        if to_date >= app_today():
            past_this_bill = override > cycle["this"]
    if bill_id is not None:
        from app.models.credit_card_bill import CreditCardBill  # local — avoid cycle
        bill_predicates = [Transaction.bill_id == bill_id]
        if from_date or to_date:
            from sqlalchemy import not_ as _not
            # Resolve the active bill's due_date once so we can trust
            # cycle-math classification when Pluggy hasn't tagged a tx yet.
            active_due_subq = (
                select(CreditCardBill.due_date)
                .where(CreditCardBill.id == bill_id)
                .scalar_subquery()
            )
            unlinked_clauses = [
                Transaction.bill_id.is_(None),
                # Sync-pending txs without a billId are normally deferred
                # (provider hasn't classified them) — but if our cycle-math
                # `apply_effective_date` already pre-classified them to THIS
                # bill's due_date, trust it and include them. That's the
                # in-progress case: pending charges the user can already see
                # in their bank app, classified by close-date math we
                # computed at sync time. Past closed bills aren't affected
                # because pending txs there have effective_date pointing
                # forward to a later bill (ingrid's case stays clean).
                # Issue #92, abdalanervoso's empty-May.
                #
                # Manual override (effective_bill_date) bypasses the
                # exclusion entirely: the user has hand-corrected the
                # bucketing and that signal beats both cycle-math
                # classification and sync-pending caution. Without this
                # carve-out, a pending tx whose override doesn't snap to
                # an existing bill's due_date (so bill_id stays null)
                # gets filtered out of every closed-bill view (issue #162).
                _not(_and(
                    Transaction.source == "sync",
                    Transaction.status == "pending",
                    Transaction.effective_bill_date.is_(None),
                    Transaction.effective_date != active_due_subq,
                )),
            ]
            # Same placement as the bill's totals: an unlinked purchase
            # counts on the bill its cycle closes into, so one made after
            # the close stays off it (internal QA task 801). When the window
            # is one of this card's cycles, it already is that purchase
            # window, and an override joins the bill whose due date it
            # names, as on the unbilled bars (#806).
            purchase_window: Optional[tuple[date, date]]
            if (
                in_cycle is not None
                and cycle is not None
                and from_date is not None
                and to_date is not None
            ):
                purchase_window = (from_date, to_date)
            else:
                close_day = (await session.execute(
                    select(Account.statement_close_day)
                    .join(CreditCardBill, CreditCardBill.account_id == Account.id)
                    .where(CreditCardBill.id == bill_id)
                )).scalar_one_or_none()
                purchase_window = bill_purchase_window(from_date, to_date, close_day)
            placed = in_bill_window(
                filter_date_col, from_date, to_date, purchase_window, active_due_subq,
            )
            if in_cycle is not None and cycle is not None:
                placed = or_(
                    _and(override.is_(None), placed),
                    _and(override > cycle["prev"], override <= cycle["this"]),
                )
            unlinked_clauses.append(placed)
            bill_predicates.append(_and(*unlinked_clauses))
        base_query = base_query.where(or_(*bill_predicates))
    else:
        # Cycle-math fallback (no bill_id was passed). The opt-in
        # `unbilled_only` flag is for callers that need a cycle without a
        # published bill on a CC account whose date window may overlap a
        # closed bill's range — they ask us to exclude already-billed txs so
        # the bar / list doesn't double-count them. The global /transactions
        # list and other generic callers leave it False.
        if unbilled_only:
            base_query = base_query.where(Transaction.bill_id.is_(None))
        if unbilled_only and in_cycle is not None:
            # Same bill-based rule as a published bill's cycle, so an
            # override lands on the one unbilled bar whose due date it
            # names (#806). A closed cycle whose bill is not published yet
            # has later bars after it, so it does not catch overrides past
            # its bill: catching there counted the row twice.
            if past_this_bill is not None:
                in_cycle = or_(in_cycle, past_this_bill)
            base_query = base_query.where(in_cycle)
        elif unbilled_only and to_date is not None:
            # Forward-pointing override catch (issue #162) for windows that
            # are not one cycle: a manual override pointing past this
            # window's right edge won't fit any closed bill window either,
            # so the window keeps it visible until a real bill anchors it.
            window_clauses = []
            if from_date:
                window_clauses.append(filter_date_col >= from_date)
            window_clauses.append(filter_date_col <= to_date)
            base_query = base_query.where(or_(
                _and(*window_clauses),
                _and(
                    override.is_not(None),
                    override > to_date,
                ),
            ))
        elif in_cycle is not None:
            base_query = base_query.where(in_cycle)
        else:
            if from_date:
                base_query = base_query.where(filter_date_col >= from_date)
            if to_date:
                base_query = base_query.where(filter_date_col <= to_date)
    if search:
        term = f"%{search}%"
        base_query = base_query.where(
            or_(
                Transaction.description.ilike(term),
                Transaction.payee.ilike(term),
                Transaction.notes.ilike(term),
                Payee.name.ilike(term),
            )
        )
    if tags:
        # Exact tag match using portable ILIKE patterns so `#test` never
        # matches `#test2`. Multiple tags are OR-combined (union) — a row
        # matches if it carries ANY of the requested tags. The four boundary
        # variants cover position at start / middle / end / standalone
        # (issue #88).
        clauses = []
        for raw_tag in tags:
            tag = raw_tag if raw_tag.startswith("#") else f"#{raw_tag}"
            clauses.extend([
                Transaction.notes == tag,
                Transaction.notes.ilike(f"{tag} %"),
                Transaction.notes.ilike(f"% {tag}"),
                Transaction.notes.ilike(f"% {tag} %"),
            ])
        base_query = base_query.where(or_(*clauses))

    # The default scope reads this workspace's rows through the workspace_id
    # index and the viewer's shares from other workspaces by primary key, in
    # one UNION ALL; the arms never overlap, since the second leaves out this
    # workspace. Count, summary and page all read the union, so pagination and
    # totals stay in one statement each.
    arms = None
    if union_shared_ids is not None:
        arms = (
            base_query.where(Transaction.workspace_id == workspace_id),
            base_query.where(
                Transaction.workspace_id != workspace_id,
                Transaction.id.in_(union_shared_ids),
            ),
        )

    # The ids of the rows in scope, for the statements that read them back.
    scope_ids = select(base_query.subquery().c.id) if arms is None else _union_of(arms)

    # Get total count. Collapsed transfers count it below, with their pairs.
    if arms is None:
        count_query = select(func.count()).select_from(base_query.subquery())
    else:
        count_query = select(func.count()).select_from(_union_of(arms).subquery())
    total = await session.scalar(count_query) if collapse_transfers is None else None

    # Filtered summary (issue #185): income / expense / net across ALL
    # rows matching the active filters — not just the current page — so
    # the UI can show an accurate total even when results span pages.
    # Cross-currency rows are normalized to their primary-currency amount
    # when stamped (coalesce → native amount as fallback for unstamped
    # rows). Computed before pagination so it covers the whole result set.
    summary: Optional[dict] = None
    if include_summary:
        assert viewer is not None
        # Income / expense / net use the shared `counts_as_pnl` definition
        # (issue #242) so the footer matches the dashboard & reports: paired
        # transfers, `treat_as_transfer` categories (transfers, investments,
        # custom) and ignored items are kept OUT of income/expense. It reads
        # category parts, so a split row counts part by part and, under a
        # category filter, only its parts in the filtered categories count.
        # Viewer share (issue #243): the footer is the viewer's P/L, the
        # same figure the dashboard and reports show — never the whole
        # amount of an expense someone else paid. A row projected from
        # another workspace counts the viewer's split share; a split row
        # the viewer paid counts what the other members' shares leave of
        # the amount it has now, because the bank sync rewrites `amount`
        # without touching the splits. An expense of this workspace that another
        # member paid counts the viewer's share when they are part of its
        # split, and whole when they are not or under an account filter, as in
        # the dashboard.
        # Rows without splits count whole. `share_amount` is in
        # the row's own currency, so the ratio rides the FX stamp already
        # stored on the row.
        from app.models.transaction_split import TransactionSplit

        row_has_splits = exists().where(
            TransactionSplit.transaction_id == Transaction.id
        )
        viewer_share = (
            select(func.coalesce(func.sum(TransactionSplit.share_amount), 0))
            .where(
                TransactionSplit.transaction_id == Transaction.id,
                TransactionSplit.group_member_id.in_(invited_group_member_ids(user_id)),
            )
            .scalar_subquery()
        )
        others_share = (
            select(func.coalesce(func.sum(TransactionSplit.share_amount), 0))
            .where(
                TransactionSplit.transaction_id == Transaction.id,
                TransactionSplit.group_member_id.notin_(
                    invited_group_member_ids(user_id)
                ),
            )
            .scalar_subquery()
        )
        member_share = member_shares(user_id)
        own_member_share = (
            select(member_share.c.share)
            .where(member_share.c.transaction_id == Transaction.id)
            .correlate(Transaction)
            .scalar_subquery()
        )
        # Under an account filter it counts whole, as in the reports and the
        # dashboard, which drop the split rules there.
        account_filtered = bool(account_ids) or account_id is not None
        viewer_share_fraction = case(
            # Another member's expense of this workspace: the viewer's share
            # when they are in its split.
            (
                and_(
                    literal(not account_filtered),
                    Transaction.workspace_id == workspace_id,
                    Transaction.user_id != user_id,
                    Transaction.type == "debit",
                    own_member_share.is_not(None),
                ),
                own_member_share / func.nullif(func.abs(Transaction.amount), 0),
            ),
            # Any other row of theirs is native here.
            (
                and_(
                    Transaction.workspace_id == workspace_id,
                    Transaction.user_id != user_id,
                ),
                literal(1),
            ),
            # The viewer's own split row: their share is what the others
            # don't have, read against the amount the row has now. The bank
            # sync rewrites `amount` and rescales the category lines but
            # never the splits, so dividing the stored shares by the new
            # total would go stale. Same rule as
            # `forecast_owner_share_fractions`.
            (
                and_(row_has_splits, Transaction.user_id == user_id),
                literal(1)
                - others_share / func.nullif(func.abs(Transaction.amount), 0),
            ),
            # A row projected from another workspace arrives as the
            # viewer's split share of a row someone else paid.
            (
                row_has_splits,
                viewer_share / func.nullif(func.abs(Transaction.amount), 0),
            ),
            else_=literal(1),
        )
        pnl_filter = counts_as_pnl(line_category_id())
        # The part takes the abs, the fraction keeps its sign: a sync that
        # shrinks the row below the other members' shares leaves the viewer
        # a negative remainder, and the dashboard counts it that way.
        # A credit in a spending category is money back on it (#1177): it
        # comes off the expense total instead of adding to income.
        parts_query = with_category_lines(
            select(
                case(
                    (is_money_back(line_category_id()), literal("money_back")),
                    else_=Transaction.type,
                ).label("type"),
                pnl_filter.label("counts"),
                (func.abs(line_primary_or_amount(viewer)) * viewer_share_fraction).label("amount"),
            ).select_from(Transaction)
        ).where(Transaction.id.in_(scope_ids))
        if filter_category_ids:
            all_filter_cat_ids = list(set(filter_category_ids) | foreign_cat_ids)
            parts_query = parts_query.where(line_category_id().in_(all_filter_cat_ids))
        if txn_type == "income":
            parts_query = parts_query.where(is_income(line_category_id()))
        elif txn_type == "expense":
            parts_query = parts_query.where(counts_as_spending(line_category_id()))
        if txn_type == "transfer":
            # The rows qualify by holding a transfer part; their income and
            # expense parts are not what this filter asks about.
            # Under row security a shared row's own transfer-like category is
            # hidden; its transfer-like lines are added below.
            shared_transfer = (
                [shared_row_where(lambda c: c.transfer)] if row_security.enabled() else []
            )
            parts_query = parts_query.where(
                or_(is_transfer(line_category_id()), *shared_transfer)
            )
        parts_subq = parts_query.subquery()
        summary_rows = await session.execute(
            select(
                parts_subq.c.type,
                parts_subq.c.counts,
                func.coalesce(func.sum(parts_subq.c.amount), 0),
            ).group_by(parts_subq.c.type, parts_subq.c.counts)
        )
        income = Decimal("0")
        expense = Decimal("0")
        # Excluded: the absolute total of everything filtered out of P/L for
        # the same rows (the complement of `counts_as_pnl`). Surfaces
        # transfer-like movement (e.g. how much was moved/invested) without
        # distorting income/expense/net.
        excluded = Decimal("0")
        for row_type, counts, row_total in summary_rows:
            row_total = Decimal(str(row_total or 0))
            if not counts:
                excluded += row_total
            elif row_type == "credit":
                income += row_total
            elif row_type == "debit":
                expense += row_total
            elif row_type == "money_back":
                expense -= row_total
        if row_security.enabled() and not filter_category_ids:
            # The same rows as the parts above: with the default scope read
            # as two arms, `base_query` alone has no workspace filter. Only
            # rows of another workspace are answered, so of the two arms only
            # the shared one can hold them; the other would read this whole
            # workspace for nothing (#753).
            lines = await _shared_lines_share(
                session,
                scope_ids if arms is None else arms[1].with_only_columns(Transaction.id),
                func.coalesce(viewer.amount(), Transaction.amount),
                viewer_share_fraction,
                transfer=txn_type == "transfer",
            )
            # Counted as income above, whole: the lines were hidden.
            money_back = lines.pop("money_back", Decimal("0"))
            income -= money_back
            expense -= money_back
            if txn_type != "transfer":
                income -= lines.get("credit", Decimal("0"))
                expense -= lines.get("debit", Decimal("0"))
            excluded += sum(lines.values(), Decimal("0"))

        summary = {
            "income": income,
            "expense": expense,
            "net": income - expense,
            "excluded": excluded,
        }

    # After the summary, which counts both legs, leave the credit of each
    # collapsible pair out of the rows. Only this workspace's arm holds them.
    own_scope = base_query if arms is None else arms[0]
    if collapse_transfers is not None:
        pairs = _collapsible_pairs(workspace_id, own_scope)
        # In one statement, so a transfer committed meanwhile is in both or none.
        pair_count = select(func.count()).select_from(pairs.subquery())
        listed_count, collapsed_count = (
            await session.execute(
                select(count_query.scalar_subquery(), pair_count.scalar_subquery())
            )
        ).one()
        collapse_transfers.transaction_total = listed_count
        total = listed_count - collapsed_count
        pairs = pairs.subquery()
        # A CTE, read again below: the statement of the page decides the
        # pairs once, so a write between two reads cannot lose a leg.
        credits = (
            select(Transaction.id.label("id"), Transaction.transfer_pair_id.label("pair_id"))
            .join(pairs, pairs.c.pair_id == Transaction.transfer_pair_id)
            .where(Transaction.workspace_id == workspace_id, Transaction.type == "credit")
            .cte("collapsed_credits")
        )
        # NOT EXISTS, which PostgreSQL plans as an anti-join however many
        # pairs there are.
        not_a_credit_leg = ~exists(
            select(credits.c.id).where(credits.c.id == Transaction.id)
        )
        if arms is None:
            base_query = base_query.where(not_a_credit_leg)
        else:
            arms = (arms[0].where(not_a_credit_leg), arms[1])

    # Apply ordering (and pagination unless skipped). Bill-view callers
    # order by purchase date so the in-cycle list matches the bank's own
    # statement ordering regardless of accounting mode.
    default_order_col = bill_view_date_col if in_statement_view else date_col
    sort_columns = {
        # `date` is the cycle/accrual-aware column the UI lists use so its
        # ordering matches the cash-flow & dashboard views.
        "date": default_order_col,
        # `transaction_date` orders strictly by Transaction.date (purchase
        # date), regardless of effective_bill_date. Useful for "what's my
        # most recent transaction?" where credit-card bill projections
        # would otherwise float old purchases to the top because their
        # bill due date is in the future.
        "transaction_date": Transaction.date,
        "amount": func.coalesce(
            viewer.amount() if viewer is not None else Transaction.amount_primary,
            Transaction.amount,
        ),
        "description": Transaction.description,
        "payee": Payee.name,
        # Split rows have no category of their own; keep them together,
        # apart from uncategorized rows.
        "category": case(
            (Transaction.has_category_lines.is_(True), literal("")),
            else_=Category.name,
        ),
        "account": account_shown_name(),
        "type": Transaction.type,
        "status": Transaction.status,
        "created_at": Transaction.created_at,
        "flag_due_date": Transaction.flag_due_date,
    }
    chosen_col = sort_columns.get(sort_by) if sort_by else None
    # Default: by date desc, with created_at as tiebreaker. id comes last
    # because a bank sync inserts its whole batch in one database
    # transaction, so those rows share created_at; without a unique key
    # the order between pages is undefined and rows repeat or vanish.
    order_keys: list[tuple] = [
        (default_order_col, False, False),
        (Transaction.created_at, False, False),
        (Transaction.id, False, False),
    ]
    if chosen_col is not None:
        # Always tie-break on date desc + created_at desc so equal values
        # stay in a sensible order (e.g. multiple txs with the same amount).
        # Flags without a reminder date come after the dated ones either way.
        order_keys.insert(0, (chosen_col, sort_dir == "asc", sort_by == "flag_due_date"))
    if arms is None:
        query = base_query.order_by(*_ordered(order_keys))
        if not skip_pagination:
            query = query.offset((page - 1) * limit).limit(limit)
    else:
        # Order and cut the page on the union's ids and sort keys, then load
        # only that page's rows by primary key.
        keys = [f"sort_{i}" for i in range(len(order_keys))]

        def ordered_on(table):
            return _ordered([(table.c[key], *how) for key, (_, *how) in zip(keys, order_keys)])

        scope = _union_of(
            arms, *(column.label(key) for (column, _, _), key in zip(order_keys, keys))
        ).subquery()
        page_ids = select(scope).order_by(*ordered_on(scope))
        if not skip_pagination:
            page_ids = page_ids.offset((page - 1) * limit).limit(limit)
        page_rows = page_ids.subquery()
        query = (
            select(Transaction)
            .join(page_rows, Transaction.id == page_rows.c.id)
            .options(*load_options)
            .order_by(*ordered_on(page_rows))
        )

    # The other legs of the page's pairs join the rows, so everything below
    # reads them like any row, and leave again before returning.
    legs: list[Transaction] = []
    if collapse_transfers is None:
        result = await session.execute(query)
        transactions = list(result.scalars().all())
    else:
        # Each debit comes with the id of the credit the page left out, found
        # by the index on the pair: the CTE has none.
        credit = aliased(Transaction)
        left_out = (
            select(credit.id)
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.type == "debit",
                Transaction.transfer_pair_id.in_(select(credits.c.pair_id)),
                credit.transfer_pair_id == Transaction.transfer_pair_id,
                credit.workspace_id == workspace_id,
                credit.type == "credit",
            )
            .correlate(Transaction)
            .scalar_subquery()
        )
        query = query.add_columns(left_out)
        page_result = (await session.execute(query)).all()
        transactions = [tx for tx, _ in page_result]
        debit_of = {credit_id: tx.id for tx, credit_id in page_result if credit_id}
        if debit_of:
            legs = list(
                await session.scalars(
                    select(Transaction)
                    .options(*load_options)
                    .where(
                        Transaction.workspace_id == workspace_id,
                        Transaction.id.in_(debit_of),
                    )
                )
            )
            collapse_transfers.legs = {debit_of[leg.id]: leg for leg in legs}
            transactions.extend(legs)

    # Batch-load attachment counts in a single query
    if transactions:
        tx_ids = [tx.id for tx in transactions]
        count_rows = await session.execute(
            select(
                TransactionAttachment.transaction_id,
                func.count(TransactionAttachment.id),
            )
            .where(TransactionAttachment.transaction_id.in_(tx_ids))
            .group_by(TransactionAttachment.transaction_id)
        )
        counts = {row[0]: row[1] for row in count_rows.all()}
        await reimbursement_service.annotate(session, transactions)
        for tx in transactions:
            tx.attachment_count = counts.get(tx.id, 0)
            tx.payee_name = tx.payee_entity.name if tx.payee_entity else None
            # The value `filter_date_col` read, so the list can show the
            # date it filtered and ordered the row by (#1386).
            tx.reporting_date = (
                tx.effective_bill_date or tx.date
                if in_statement_view
                else reporting_date_value(tx, accounting_mode or "cash")
            )
        # Tag shared rows with the viewer's share + the source group.
        # Owned rows stay as-is. We pre-compute the viewer's linked
        # member ids → group ids once, then look up each transaction's
        # split that targets one of those member ids.
        # Run for both default and group-scoped queries: when filtering
        # by `group_id`, a linked member sees the owner's transactions
        # and the frontend needs `is_shared` to lock them from edits.
        await _tag_shared_view(session, transactions, user_id, workspace_id)
        # Remap foreign categories on cross-workspace rows to equivalent
        # viewer-workspace categories (without dirtying SQLAlchemy objects).
        foreign_cat_ids_to_remap: set[uuid.UUID] = set()
        for tx in transactions:
            if tx.workspace_id != workspace_id:
                if tx.category_id is not None:
                    foreign_cat_ids_to_remap.add(tx.category_id)
                for line in tx.category_lines or ():
                    if line.category_id is not None:
                        foreign_cat_ids_to_remap.add(line.category_id)
        if foreign_cat_ids_to_remap:
            cat_map = await resolve_viewer_category_map(
                session, foreign_cat_ids_to_remap, workspace_id
            )
            for tx in transactions:
                if tx.workspace_id != workspace_id:
                    if tx.category_id is not None:
                        mapped_cat = cat_map.get(tx.category_id)
                        if mapped_cat is not None:
                            set_committed_value(tx, "category", mapped_cat)
                            set_committed_value(tx, "category_id", mapped_cat.id)
                    if tx.category_lines:
                        for line in tx.category_lines:
                            mapped_line_cat = cat_map.get(line.category_id)
                            if mapped_line_cat is not None:
                                set_committed_value(line, "category", mapped_line_cat)
                                set_committed_value(
                                    line, "category_id", mapped_line_cat.id
                                )
        # Paybacks recorded on these rows, so reopening one shows it.
        # Only on the viewer's own rows: another member's row could point at
        # a group the viewer can't see. A payback recorded in the payer's
        # workspace counts too: only a credit's owner can point a settlement
        # at it (#2207), and what is left to link must match what the API
        # takes.
        settled = await session.execute(
            select(GroupSettlement).where(
                GroupSettlement.receiver_transaction_id.in_(
                    [tx.id for tx in transactions if tx.user_id == user_id]
                ),
            )
        )
        settled_by: dict[uuid.UUID | None, list[GroupSettlement]] = {}
        for settlement in settled.scalars():
            settled_by.setdefault(settlement.receiver_transaction_id, []).append(settlement)
        for tx in transactions:
            # A per-request field for TransactionRead, not a column; set with
            # setattr so the model doesn't need to declare it.
            setattr(tx, "settled_by", settled_by.get(tx.id, []))

        if filter_category_ids:
            # The part of each split row inside the filter, so a drill-down
            # footer computed from the rows matches the report it came from.
            all_filter_cat_ids = list(set(filter_category_ids) | foreign_cat_ids)
            split_ids = [tx.id for tx in transactions if tx.has_category_lines]
            if split_ids:
                matched_rows = await session.execute(
                    select(CATEGORY_LINE.transaction_id, func.sum(CATEGORY_LINE.amount))
                    .join(Transaction, Transaction.id == CATEGORY_LINE.transaction_id)
                    .join(Category, Category.id == CATEGORY_LINE.category_id)
                    .where(
                        CATEGORY_LINE.transaction_id.in_(split_ids),
                        CATEGORY_LINE.category_id.in_(all_filter_cat_ids),
                        # Of a credit, only the lines on the listed total's side.
                        *([or_(
                            Transaction.type != "credit",
                            Category.is_income.is_(txn_type == "income"),
                        )] if txn_type in ("income", "expense") else []),
                    )
                    .group_by(CATEGORY_LINE.transaction_id)
                )
                matched = {row[0]: row[1] for row in matched_rows.all()}
                for tx in transactions:
                    if tx.id in matched:
                        _set_matched_part(tx, Decimal(str(matched[tx.id])))
        elif user_pnl_only:
            # The dashboard's Income and Expenses drill-downs: their cards
            # leave out a split row's parts in transfer-like and ignored
            # categories (`counts_as_pnl`), so the row lists only the rest.
            for tx in transactions:
                if not tx.has_category_lines or not tx.category_lines:
                    continue
                part = sum(
                    (
                        Decimal(str(line.amount))
                        for line in tx.category_lines
                        if category_counts_as_pnl(line.category)
                        # A card's own list counts only the lines on its side.
                        and (
                            txn_type not in ("income", "expense")
                            or pnl_direction(tx.type, line.category) == txn_type
                        )
                    ),
                    Decimal("0"),
                )
                if part != abs(Decimal(str(tx.amount))):
                    _set_matched_part(tx, part)

        if user_pnl_only and txn_type in ("income", "expense"):
            await tag_reimbursed_parts(
                session, transactions, user_id, workspace_id, txn_type,
                accounting_mode=accounting_mode or "cash",
                primary_currency=primary_currency,
                category_ids=set(filter_category_ids) if filter_category_ids else None,
            )
            _tag_settled_lines(
                transactions, settled_by, txn_type,
                set(filter_category_ids) | foreign_cat_ids if filter_category_ids else None,
            )

        if include_running_balance and from_date and primary_currency:
            running_account = await _running_balance_account(
                session, workspace_id,
                account_ids=account_ids or ([account_id] if account_id else []),
                narrowed=any((
                    category_id, category_ids, payee_id, search, uncategorized,
                    txn_type, tags, status, currency, account_types, transaction_ids,
                    min_amount is not None, max_amount is not None,
                    exclude_transfers, user_pnl_only, exclude_ignored, exclude_hidden_from_dashboard,
                    flagged_only, flag_due is not None,
                    unpaid_only, unread_only, reimbursement is not None,
                    open_accounts_only, group_id,
                    # `bill_id` and `unbilled_only` pick a card's statement
                    # window, not a smaller ledger: the walk still covers
                    # every row that moves the balance (#920).
                    # Without the opening row the walk misses its amount
                    # whenever it falls inside the range.
                    not include_opening_balance,
                )),
                default_order=not sort_by or (sort_by == "date" and sort_dir == "desc"),
            )
            if running_account is not None:
                balances = await get_running_balances(
                    session, running_account,
                    date_from=from_date,
                    row_ids=[tx.id for tx in transactions],
                    primary_currency=primary_currency,
                )
                for tx in transactions:
                    # A row deleted between the page query and the window
                    # query has no balance; leave it null rather than fail.
                    tx.running_balance, tx.running_balance_primary = balances.get(tx.id, (None, None))

    return transactions[: len(transactions) - len(legs)], total or 0, summary


def _set_matched_part(tx: Transaction, part: Decimal) -> None:
    """Tag a split row with the part of it a filtered list counts, so a
    drill-down footer computed from the rows matches the total it came from."""
    tx.matched_amount = part
    if tx.amount_primary is not None and tx.amount:
        tx.matched_amount_primary = (
            Decimal(str(tx.amount_primary)) * part / abs(Decimal(str(tx.amount)))
        ).quantize(Decimal("0.01"))


def _tag_settled_lines(
    transactions: list[Transaction],
    settled_by: dict[uuid.UUID | None, list[GroupSettlement]],
    direction: str,
    category_ids: Optional[set[uuid.UUID]],
) -> None:
    """Add to `reimbursed_part` what settlements take off the listed lines of
    a split credit, in the cents the totals take (`share_by_line`)."""
    for tx in transactions:
        settlements = settled_by.get(tx.id)
        if not settlements or tx.type != "credit" or tx.matched_amount is None:
            continue
        lines = [
            (line.category_id, Decimal(str(line.amount)), category_counts_as_pnl(line.category))
            for line in tx.category_lines or ()
        ]
        listed = {
            line.category_id
            for line in tx.category_lines or ()
            if pnl_direction(tx.type, line.category) == direction
            and (category_ids is None or line.category_id in category_ids)
        }

        def part_of(share: Decimal) -> Decimal:
            parts = share_by_line(None, share, lines)
            return sum((part for category, part in parts if category in listed), Decimal("0"))

        settled = sum((Decimal(str(one.amount)) for one in settlements), Decimal("0"))
        tx.reimbursed_part = (tx.reimbursed_part or Decimal("0")) + part_of(settled)
        if tx.amount_primary is not None:
            tx.reimbursed_part_primary = (tx.reimbursed_part_primary or Decimal("0")) + part_of(
                others_in_stamp(settled, tx.amount, tx.amount_primary)
            )


def _scope_as_union() -> bool:
    """Read the default scope as a UNION ALL (issue #2076).

    The `OR` form it replaced stays behind this switch as the reference
    `tests/test_transactions_list_union_postgres.py` compares the union with.
    """
    return True


def _union_of(arms, *columns):
    """UNION ALL of the arms' ids (as `id`) and `columns`, filters and joins kept."""
    return union_all(*(arm.with_only_columns(Transaction.id.label("id"), *columns) for arm in arms))


def _ordered(keys):
    """ORDER BY terms of `(column, ascending, nulls last)` keys."""
    terms = []
    for column, ascending, nulls_last in keys:
        term = column.asc() if ascending else column.desc()
        terms.append(term.nulls_last() if nulls_last else term)
    return terms


async def _running_balance_account(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: list[uuid.UUID],
    narrowed: bool,
    default_order: bool,
) -> Optional[Account]:
    """The account whose running balance the list can carry, if any (#1202).

    A running balance is exposed on one account's unfiltered ledger in its
    default display order. Reporting overrides can reorder rows, but each
    balance stays anchored to the bank-date ledger. A card's statement window
    is such a ledger: `bill_id` and `unbilled_only` only choose which rows the
    statement shows, so the walk behind them still starts from the debt carried
    into the window and the newest row lands on the account balance (#920).
    """
    if narrowed or not default_order or len(set(account_ids)) != 1:
        return None
    return await get_account(session, account_ids[0], workspace_id)


def _reimbursement_link_filter(workspace_id: uuid.UUID, mode: ReimbursementFilter):
    """Rows by their place in a reimbursement link, whatever the link's effect on reports."""
    is_anchor = Transaction.id.in_(
        select(ReimbursementAllocation.anchor_id).where(
            ReimbursementAllocation.workspace_id == workspace_id
        )
    )
    is_counterpart = Transaction.id.in_(
        select(ReimbursementAllocation.counterpart_id).where(
            ReimbursementAllocation.workspace_id == workspace_id
        )
    )
    return {
        "anchor": is_anchor,
        "counterpart": is_counterpart,
        "linked": or_(is_anchor, is_counterpart),
        "unlinked": ~or_(is_anchor, is_counterpart),
    }[mode]


def _flagged_in_workspace(workspace_id: uuid.UUID, flag_due: Optional[FlagDue] = None):
    """Rows flagged in this workspace, optionally narrowed by reminder date.

    Scoped to the workspace even where the list also shows rows shared from
    another one: a flag belongs to the workspace that set it.
    """
    clauses = [Transaction.workspace_id == workspace_id, Transaction.is_flagged.is_(True)]
    today = app_today()
    if flag_due == "overdue":
        clauses.append(Transaction.flag_due_date < today)
    elif flag_due == "soon":
        clauses.append(
            Transaction.flag_due_date.between(today, today + timedelta(days=FLAG_DUE_SOON_DAYS))
        )
    return and_(*clauses)


async def flagged_summary(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, int]:
    """Counts behind the flagged views: all, past their date, due soon."""
    today = app_today()
    soon_end = today + timedelta(days=FLAG_DUE_SOON_DAYS)
    row = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(Transaction.flag_due_date < today),
                func.count().filter(Transaction.flag_due_date.between(today, soon_end)),
            ).where(_flagged_in_workspace(workspace_id))
        )
    ).one()
    return {"flagged": row[0], "overdue": row[1], "due_soon": row[2]}


async def overdue_flags(session: AsyncSession, workspace_id: uuid.UUID) -> tuple[int, Optional[date]]:
    """How many flagged rows are past their reminder date, and the latest of those dates."""
    row = (
        await session.execute(
            select(func.count(), func.max(Transaction.flag_due_date)).where(
                _flagged_in_workspace(workspace_id), Transaction.flag_due_date < app_today()
            )
        )
    ).one()
    return row[0], row[1]


def _normalize_flag_update(tx: Transaction, update_data: dict) -> None:
    """Keep the flag and its reminder consistent within one edit.

    A reminder lives only on a flagged row: unflagging clears it, and a date or
    note sent for a row that is not flagged (and not being flagged in the same
    edit) is dropped. Dropping rather than flagging matters: a note saved as
    the user clicks Unflag can reach the server second, and must not bring the
    flag back.
    """
    if "flag_note" in update_data:
        note = (update_data["flag_note"] or "").strip()
        update_data["flag_note"] = note or None
    flagged_after = update_data.get("is_flagged", tx.is_flagged)
    if not flagged_after:
        update_data.pop("flag_due_date", None)
        update_data.pop("flag_note", None)
        if update_data.get("is_flagged") is False:
            update_data["flag_due_date"] = None
            update_data["flag_note"] = None


async def _tag_shared_view(
    session: AsyncSession,
    transactions: list[Transaction],
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> None:
    """Annotate transactions with split metadata for the viewer:

    - `is_shared`: true when the viewer doesn't own the parent but is a
      linked split member.
    - `viewer_share`: the viewer's share amount (only when shared).
    - `group_id`: the group the splits belong to. Set for both owner
      and linked-member views so the UI can show a group badge on
      either side.
    - `parent_owner_name`: friendly name of the parent owner; only
      meaningful for shared rows.

    Mutates the in-memory objects so Pydantic's from_attributes picks
    them up directly.
    """
    from app.models.group import Group, GroupMember

    # Every member row that represents the viewer: the memberships linked
    # to them, and the self-member they created in a group they own (#1305).
    member_rows = await session.execute(
        select(
            GroupMember.id,
            GroupMember.group_id,
            GroupMember.is_self,
            Group.user_id.label("owner_id"),
        )
        .outerjoin(Group, Group.id == GroupMember.group_id)
        .where(viewer_member_predicate(user_id))
    )
    # Split the two ends apart. The owner's self-member, linked or not,
    # only carries shares that live in another workspace (the invited
    # member's expense); inside the group's own workspace its parent row
    # is already native, so it is matched for cross-workspace rows only.
    member_to_group: dict[uuid.UUID, uuid.UUID] = {}
    self_member_to_group: dict[uuid.UUID, uuid.UUID] = {}
    for row in member_rows:
        if row.is_self and row.owner_id == user_id:
            self_member_to_group[row.id] = row.group_id
        else:
            member_to_group[row.id] = row.group_id

    # Map every split-member that appears in this batch → group, so we
    # can also tag owner-side transactions with their group. (The
    # viewer-linked map above only covers the viewer's own member ids.)
    all_split_member_ids: set[uuid.UUID] = set()
    for tx in transactions:
        for s in tx.splits or []:
            all_split_member_ids.add(s.group_member_id)
    split_member_to_group: dict[uuid.UUID, uuid.UUID] = {}
    if all_split_member_ids:
        rows = await session.execute(
            select(GroupMember.id, GroupMember.group_id).where(
                GroupMember.id.in_(all_split_member_ids)
            )
        )
        split_member_to_group = {row.id: row.group_id for row in rows}

    if not member_to_group and not self_member_to_group and not split_member_to_group:
        for tx in transactions:
            tx.is_shared = False
            tx.viewer_share = None
            tx.group_id = None
            tx.parent_owner_name = None
        return

    # Per-group lookups: the `is_self` member represents the parent
    # owner / payer. We need this for ALL groups touching this batch,
    # not just the viewer-linked ones — owners need their own
    # self-member id to compute their share. Cached once per call.
    all_group_ids = (
        set(member_to_group.values())
        | set(split_member_to_group.values())
        | set(self_member_to_group.values())
    )
    self_member_rows = await session.execute(
        select(GroupMember.id, GroupMember.group_id, GroupMember.name).where(
            GroupMember.group_id.in_(all_group_ids),
            GroupMember.is_self.is_(True),
        )
    )
    self_member_id_by_group: dict[uuid.UUID, uuid.UUID] = {}
    owner_name_by_group: dict[uuid.UUID, str] = {}
    for row in self_member_rows:
        self_member_id_by_group[row.group_id] = row.id
        owner_name_by_group[row.group_id] = row.name
    # Who actually paid a shared row: the member linked to the account
    # owner who created it. Falls back to the group's self-member for
    # shadow payers and for an owner whose self-member is unlinked.
    author_rows = await session.execute(
        select(GroupMember.group_id, GroupMember.linked_user_id, GroupMember.name).where(
            GroupMember.group_id.in_(all_group_ids),
            GroupMember.linked_user_id.is_not(None),
        )
    )
    author_name_by_group: dict[uuid.UUID, dict[uuid.UUID, str]] = {}
    for row in author_rows:
        author_name_by_group.setdefault(row.group_id, {})[row.linked_user_id] = row.name

    for tx in transactions:
        if tx.user_id == user_id:
            # Owner of the parent — not "shared" but still tag the
            # group_id so the UI can show a group badge for owners.
            # Also populate viewer_share with the owner's *own* split
            # share when they participate (is_self member appears in the
            # splits): the UI surfaces "your share: $X" alongside the
            # full amount that hit the account.
            tx.is_shared = False
            tx.parent_owner_name = None
            owner_group_id: Optional[uuid.UUID] = None
            for s in tx.splits or []:
                gid = split_member_to_group.get(s.group_member_id)
                if gid is not None:
                    owner_group_id = gid
                    break
            tx.group_id = owner_group_id
            self_mid = (
                self_member_id_by_group.get(owner_group_id)
                if owner_group_id is not None
                else None
            )
            # In someone else's group the payer is a linked member, and the
            # is_self member is the group's creator, not them.
            owner_split = next(
                (s for s in tx.splits or [] if s.group_member_id in member_to_group),
                None,
            ) or (
                next(
                    (s for s in tx.splits or [] if s.group_member_id == self_mid),
                    None,
                )
                if self_mid is not None
                else None
            )
            tx.viewer_share = owner_split.share_amount if owner_split else None
            continue
        # The viewer doesn't own this; find their split share. Their own
        # self-member only counts on a row from another workspace; in the
        # group's own workspace the parent is already native, above.
        match = next(
            (s for s in (tx.splits or []) if s.group_member_id in member_to_group),
            None,
        )
        matched_group = member_to_group.get(match.group_member_id) if match else None
        if match is None and tx.workspace_id != workspace_id:
            match = next(
                (s for s in (tx.splits or []) if s.group_member_id in self_member_to_group),
                None,
            )
            matched_group = (
                self_member_to_group.get(match.group_member_id) if match else None
            )
        if match is None:
            tx.is_shared = False
            tx.viewer_share = None
            tx.group_id = None
            tx.parent_owner_name = None
        else:
            tx.is_shared = True
            tx.viewer_share = match.share_amount
            tx.group_id = matched_group
            tx.parent_owner_name = (
                author_name_by_group.get(matched_group, {}).get(tx.user_id)
                or owner_name_by_group.get(matched_group)
            )
            # Hide attachment count on shared rows — Bob can see the
            # paperclip but the API would 403 the actual download
            # (attachment auth is owner-only). Avoid the dead-end UX
            # by not advertising files he can't open.
            tx.attachment_count = 0
            # The card ending belongs to the owner's workspace. Committed
            # value, so a later flush cannot write it back to the row.
            set_committed_value(tx, "card_masked_number", None)
            # So does the owner's flag and its reminder note.
            set_committed_value(tx, "is_flagged", False)
            set_committed_value(tx, "flag_due_date", None)
            set_committed_value(tx, "flag_note", None)
            # Hiding from the dashboard belongs to the workspace that set it
            # (#2056): cleared on another workspace's row, kept on this one's,
            # whose dashboard list leaves it out for every member.
            if tx.workspace_id != workspace_id:
                set_committed_value(tx, "hide_from_dashboard", False)


async def get_transaction(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Optional[Transaction]:
    """Fetch a single transaction by id, scoped to the workspace.

    ``for_update`` takes the row lock a mortgage breakdown save also takes, so
    a guard that checks for a breakdown and then edits the row cannot interleave
    with a breakdown being saved in between."""
    query = (
        select(Transaction)
        .where(
            Transaction.id == transaction_id,
            Transaction.workspace_id == workspace_id,
        )
        .options(
            selectinload(Transaction.category),
            selectinload(Transaction.payee_entity),
            selectinload(Transaction.splits),
        )
    )
    if for_update:
        query = query.with_for_update(of=Transaction)
    result = await session.execute(query)
    transaction = result.scalar_one_or_none()
    if transaction:
        count_result = await session.execute(
            select(func.count(TransactionAttachment.id)).where(
                TransactionAttachment.transaction_id == transaction.id
            )
        )
        transaction.attachment_count = count_result.scalar_one()
        transaction.payee_name = transaction.payee_entity.name if transaction.payee_entity else None
        await reimbursement_service.annotate(session, [transaction])
    return transaction


@_rates_with_the_write
async def create_transaction(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: TransactionCreate,
) -> Transaction:
    # Verify account belongs to the workspace
    account_result = await session.execute(
        select(Account)
        .outerjoin(BankConnection)
        .where(
            Account.id == data.account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    account = account_result.scalar_one_or_none()
    if not account:
        raise ValueError("Account not found")

    await _ensure_category_in_workspace(session, workspace_id, data.category_id)
    await _ensure_payee_in_workspace(session, workspace_id, data.payee_id)
    splits_by_category = bool(data.category_lines and data.category_lines.lines)
    if splits_by_category and data.category_id is not None:
        raise ValueError("Choose either a category or a split across categories")

    # Resolve currency: explicit value > account currency
    currency = (
        check_transaction_currency(data.currency, account.currency)
        if data.currency
        else account.currency
    )

    transaction = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=data.account_id,
        category_id=data.category_id,  # use provided category if given
        payee=data.payee_raw,
        payee_id=data.payee_id,
        external_id=data.external_id,
        description=data.description,
        amount=data.amount,
        currency=currency,
        date=data.date,
        type=data.type,
        source="manual",
        # Manually-entered transactions default to "posted" (settled),
        # matching the model default. Callers may still create them as
        # "pending" (not yet settled) via TransactionCreate.status.
        status=data.status or "posted",
        notes=data.notes,
        effective_bill_date=data.effective_bill_date,
        installment_number=data.installment_number,
        total_installments=data.total_installments,
        installment_total_amount=data.installment_total_amount,
        installment_purchase_date=data.installment_purchase_date,
    )
    # A manual entry starts unpaid (the model's default); only an explicit
    # value from the caller overrides that.
    if data.is_paid is not None:
        transaction.is_paid = data.is_paid
    if data.effective_bill_date is not None:
        await _resync_bill_link_from_override(session, transaction, account)
    apply_effective_date(transaction, account)
    session.add(transaction)
    await session.flush()  # get ID without committing

    # Lines first, so the rules below see a categorized row and leave its
    # category alone (they still rename, set the payee, and so on).
    await category_line_service.replace_lines(session, transaction, data.category_lines)

    # Apply rules only if no explicit category provided
    if not data.category_id:
        await apply_rules_to_transaction(
            session, user_id, transaction, skip_category_rules=splits_by_category
        )
    else:
        await keep_sharing_rule(session, transaction)

    # Stamp primary currency amount (manual override or auto)
    if data.amount_primary is not None or data.fx_rate_used is not None:
        _apply_fx_override(transaction, data.amount, data.amount_primary, data.fx_rate_used)
        await _keep_typed_primary(session, transaction, user_id)
        await stamp_account_amount(session, transaction, typed_primary=True)
    else:
        await stamp_primary_amount(session, user_id, transaction)

    if data.splits is not None:
        await split_service.replace_splits(session, transaction, data.splits, user_id)
        await session.flush()
        await notification_service.expenses_shared(session, user_id, [transaction])

    if data.goal_allocations is not None:
        await goal_allocation_service.replace_transaction_allocations(
            session, workspace_id, user_id, transaction, data.goal_allocations
        )

    # A payment recorded by hand settles an invoice exactly as a synced one
    # does. Someone who reconciles by typing the Pix in should not have to
    # then go and link it: that is the manual work the whole feature exists
    # to remove, and leaving this path out would remove it only for people
    # whose bank happens to be connected.
    await reconciliation_service.match_incoming(session, workspace_id, [transaction])

    # And a transfer recorded by hand finds its other leg exactly as a
    # synced one does (#1798). The new row is the only candidate, so two
    # rows that were already there are never paired on the strength of a
    # third one arriving.
    await detect_transfer_pairs(session, workspace_id, candidate_ids=[transaction.id])
    # Shared only now, so a row the step above paired as a transfer is not;
    # linked to a holding only now for the same reason.
    if data.splits is None:
        await share_by_rule(session, transaction)
    await rule_asset_links.link_rows(session, [transaction])

    await session.commit()
    await session.refresh(transaction, ["category", "splits", "goal_allocations", "category_lines"])
    return transaction


@_rates_with_the_write
async def create_installment_series(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: InstallmentSeriesCreate,
) -> list[Transaction]:
    """Create a manual installment series.

    Repeats ``data.base`` ``data.installments`` times: every parcel stores
    the base amount, date advanced by the given frequency (monthly/quarterly/
    semiannual/weekly/biweekly/yearly, matching recurring transactions), and the shared
    installment fingerprint (account, installment_purchase_date,
    total_installments, installment_total_amount = amount * installments)
    plus its 1-based installment_number, so the existing sync dedup matches
    bank-synced installments against these rows. The first parcel uses the
    requested status ("posted" by default); subsequent ones use
    ``data.installments_status`` ("pending" by default, "posted" only on an
    account without a bank connection). Month-end clamping is handled by the shared recurrence helper.
    """
    base = data.base
    if base.goal_allocations:
        raise ValueError("Pocket assignments are not supported for installment series")
    n = data.installments
    # Every installment carries the same split (each has the base amount).
    splits_by_category = bool(base.category_lines and base.category_lines.lines)
    if splits_by_category and base.category_id is not None:
        raise ValueError("Choose either a category or a split across categories")

    # Verify account belongs to the workspace (mirrors create_transaction)
    account_result = await session.execute(
        select(Account)
        .outerjoin(BankConnection)
        .where(
            Account.id == base.account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    account = account_result.scalar_one_or_none()
    if not account:
        raise ValueError("Account not found")
    if data.installments_status == "posted" and account.connection_id is not None:
        raise ValueError("Future installments cannot be posted on a bank-connected account")

    await _ensure_category_in_workspace(session, workspace_id, base.category_id)
    await _ensure_payee_in_workspace(session, workspace_id, base.payee_id)

    total = base.amount * n
    # Same rule as create_transaction, checked before any row is written.
    currency = (
        check_transaction_currency(base.currency, account.currency)
        if base.currency
        else account.currency
    )
    purchase_date = base.date
    intended_day = base.date.day
    series_id = uuid.uuid4()

    created: list[Transaction] = []
    installment_date = base.date
    for i in range(1, n + 1):
        if i > 1:
            installment_date = _advance_date(
                installment_date, data.frequency, intended_day=intended_day
            )

        tx = Transaction(
            user_id=user_id,
            workspace_id=workspace_id,
            account_id=base.account_id,
            category_id=base.category_id,
            payee=base.payee_raw,
            payee_id=base.payee_id,
            description=base.description,
            amount=base.amount,
            currency=currency,
            date=installment_date,
            type=base.type,
            source="manual",
            status=data.first_installment_status if i == 1 else data.installments_status,
            notes=base.notes,
            effective_bill_date=base.effective_bill_date,
            installment_number=i,
            total_installments=n,
            installment_total_amount=total,
            installment_purchase_date=purchase_date,
            installment_series_id=series_id,
        )
        # Same rule as create_transaction: unpaid unless the caller says so.
        if base.is_paid is not None:
            tx.is_paid = base.is_paid
        if base.effective_bill_date is not None:
            await _resync_bill_link_from_override(session, tx, account)
        apply_effective_date(tx, account)
        session.add(tx)
        await session.flush()  # get ID without committing
        created.append(tx)

    # Rules, FX stamping and splits run after every row has an ID so each
    # parcel is finalized exactly like a single manual transaction.
    for tx in created:
        if splits_by_category:
            await category_line_service.replace_lines(session, tx, base.category_lines)
            await apply_rules_to_transaction(session, user_id, tx, skip_category_rules=True)
        elif not base.category_id:
            await apply_rules_to_transaction(session, user_id, tx)
        else:
            await keep_sharing_rule(session, tx)
        if base.fx_rate_used is not None:
            _apply_fx_override(tx, tx.amount, None, base.fx_rate_used)
            await _keep_typed_primary(session, tx, user_id)
            await stamp_account_amount(session, tx, typed_primary=True)
        elif base.amount_primary is not None:
            _apply_fx_override(tx, tx.amount, base.amount_primary, None)
            await _keep_typed_primary(session, tx, user_id)
            await stamp_account_amount(session, tx, typed_primary=True)
        else:
            await stamp_primary_amount(session, user_id, tx)
        if base.splits is not None:
            await split_service.replace_splits(session, tx, base.splits, user_id)

    if base.splits is not None:
        await session.flush()
        await notification_service.expenses_shared(session, user_id, created)
        # Shared as entered, so no rule shares them; one may still link them.
        if any(rule_asset_links.pending(tx) for tx in created):
            await detect_transfer_pairs(session, workspace_id, candidate_ids=[tx.id for tx in created])
            await rule_asset_links.link_rows(session, created)
    else:
        # As a single entry does, find a transfer leg first, so a parcel
        # that pairs as one is not shared or linked to a holding. Only when a
        # rule would do either: otherwise a series is created as it always was.
        if any(
            getattr(tx, "_sharing_rule", None) is not None or rule_asset_links.pending(tx)
            for tx in created
        ):
            await detect_transfer_pairs(session, workspace_id, candidate_ids=[tx.id for tx in created])
        await settle_rows_by_rule(session, created)

    await session.commit()
    for tx in created:
        await session.refresh(tx, ["category", "splits", "goal_allocations", "category_lines"])
    return created


@_rates_with_the_write
async def create_transfer(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: TransferCreate,
) -> tuple[Transaction, Transaction]:
    if data.from_account_id == data.to_account_id:
        raise ValueError("Cannot transfer to the same account")

    # Verify both accounts belong to the workspace
    from_result = await session.execute(
        select(Account)
        .outerjoin(BankConnection)
        .where(
            Account.id == data.from_account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    from_account = from_result.scalar_one_or_none()
    if not from_account:
        raise ValueError("Source account not found")

    to_result = await session.execute(
        select(Account)
        .outerjoin(BankConnection)
        .where(
            Account.id == data.to_account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    to_account = to_result.scalar_one_or_none()
    if not to_account:
        raise ValueError("Destination account not found")

    if data.from_goal_allocations or data.to_goal_allocations:
        # Lock pocket-eligible accounts before inserting transaction rows, in
        # stable ID order, so opposite concurrent transfers and bank syncs
        # cannot deadlock. Credit cards cannot hold pockets and are skipped so
        # a transfer involving a card never contends with a card sync's UPDATE
        # on the card account row.
        locked_accounts = {
            acc.id: acc
            for acc in (
                await session.scalars(
                    select(Account)
                    .where(
                        Account.id.in_([from_account.id, to_account.id]),
                        Account.type != "credit_card",
                    )
                    .order_by(Account.id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        from_account = locked_accounts.get(from_account.id, from_account)
        to_account = locked_accounts.get(to_account.id, to_account)

    is_cross_currency = from_account.currency != to_account.currency
    if (
        not is_cross_currency
        and data.destination_amount is not None
    ):
        raise ValueError(
            "Destination amount must be absent for same-currency transfers."
        )

    transfer_pair_id = uuid.uuid4()
    from decimal import Decimal, ROUND_HALF_UP

    def _to_cents(value) -> Decimal:
        """Round to the 2 decimals both amount columns store.

        Without this the response would echo back a precision the database
        never kept, and `amount_primary`/`fx_rate_used` would be derived from
        an amount that isn't the one on the row.
        """
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    debit_amount = _to_cents(data.amount)
    amount_is_explicit = data.destination_amount is not None

    # Debit transaction (from account)
    debit_tx = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=data.from_account_id,
        description=data.description,
        amount=debit_amount,
        currency=from_account.currency,
        date=data.date,
        type="debit",
        source="transfer",
        notes=data.notes,
        transfer_pair_id=transfer_pair_id,
        transfer_amount_explicit=amount_is_explicit,
    )
    apply_effective_date(debit_tx, from_account)
    session.add(debit_tx)

    # Credit transaction (to account) — convert if cross-currency
    if is_cross_currency:
        if data.destination_amount is not None:
            credit_amount = _to_cents(data.destination_amount)
        else:
            converted, _ = await fx_convert(
                session, debit_amount, from_account.currency, to_account.currency, data.date
            )
            # The stored rate can carry an amount that fits past the column on
            # the other leg: 2e12 USD is 1e13 BRL (issue #1795).
            credit_amount = bounded_conversion(converted, "amount")
    else:
        credit_amount = debit_amount

    credit_tx = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=data.to_account_id,
        description=data.description,
        amount=credit_amount,
        currency=to_account.currency,
        date=data.date,
        type="credit",
        source="transfer",
        notes=data.notes,
        transfer_pair_id=transfer_pair_id,
        transfer_amount_explicit=amount_is_explicit,
    )
    apply_effective_date(credit_tx, to_account)
    session.add(credit_tx)
    await session.flush()

    # Each leg goes through the rules on its own, as a single transaction does
    # in `create_transaction`; the engine keeps both legs in their balances.
    await apply_rules_to_transaction(session, user_id, debit_tx)
    await apply_rules_to_transaction(session, user_id, credit_tx)

    # Stamp primary amounts on both
    await stamp_primary_amount(session, user_id, debit_tx)
    await stamp_primary_amount(session, user_id, credit_tx)

    # For cross-currency transfers, both sides should show the same primary amount
    if from_account.currency != to_account.currency and debit_tx.amount_primary is not None:
        credit_tx.amount_primary = debit_tx.amount_primary
        if credit_tx.amount and Decimal(str(credit_tx.amount)):
            credit_tx.fx_rate_used = debit_tx.amount_primary / Decimal(str(credit_tx.amount))

    if data.from_goal_allocations:
        await goal_allocation_service.replace_transaction_allocations(
            session, workspace_id, user_id, debit_tx, data.from_goal_allocations
        )
    if data.to_goal_allocations:
        await goal_allocation_service.replace_transaction_allocations(
            session, workspace_id, user_id, credit_tx, data.to_goal_allocations
        )

    await session.commit()
    await session.refresh(debit_tx, ["category", "goal_allocations"])
    await session.refresh(credit_tx, ["category", "goal_allocations"])
    return debit_tx, credit_tx


async def get_transfer_candidates(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_id: uuid.UUID,
    limit: int = 10,
    window_days: int = 30,
) -> list[Transaction]:
    """Return ranked transfer-pair candidates for the given anchor transaction.

    Filters: different account, opposing type, not already linked, within
    ``window_days`` of the anchor's date. Ranked by date proximity, then
    primary-currency amount closeness (so cross-currency pairs match well).
    """
    from datetime import timedelta
    from decimal import Decimal

    anchor = await get_transaction(session, transaction_id, workspace_id)
    if not anchor:
        return []
    if anchor.transfer_pair_id is not None or anchor.has_category_lines:
        return []
    if await reimbursement_service.is_linked(session, anchor.id):
        return []
    # Pairing either would be refused (`ensure_can_be_transfer`).
    if await asset_income_service.is_linked(session, anchor.id):
        return []

    opposing_type = "credit" if anchor.type == "debit" else "debit"
    from_date = anchor.date - timedelta(days=window_days)
    to_date = anchor.date + timedelta(days=window_days)

    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.id != anchor.id,
            Transaction.account_id != anchor.account_id,
            Transaction.type == opposing_type,
            Transaction.transfer_pair_id.is_(None),
            Transaction.has_category_lines.is_(False),
            ~reimbursement_service.linked_clause(),
            ~asset_income_service.linked_clause(),
            Transaction.source != "opening_balance",
            Transaction.date >= from_date,
            Transaction.date <= to_date,
        )
        .options(
            selectinload(Transaction.category),
            selectinload(Transaction.account),
            selectinload(Transaction.payee_entity),
            selectinload(Transaction.splits),
        )
    )
    candidates = list(result.scalars().all())

    anchor_amount_primary = (
        Decimal(str(anchor.amount_primary)) if anchor.amount_primary is not None else None
    )

    def score(tx: Transaction) -> tuple[int, Decimal]:
        date_diff = abs((tx.date - anchor.date).days)
        if anchor_amount_primary is not None and tx.amount_primary is not None:
            amount_diff = abs(
                Decimal(str(tx.amount_primary)).copy_abs()
                - anchor_amount_primary.copy_abs()
            )
        else:
            amount_diff = abs(
                Decimal(str(tx.amount)).copy_abs()
                - Decimal(str(anchor.amount)).copy_abs()
            )
        return (date_diff, amount_diff)

    candidates.sort(key=score)
    candidates = candidates[:limit]

    # Hydrate fields the schema needs
    if candidates:
        tx_ids = [tx.id for tx in candidates]
        count_rows = await session.execute(
            select(
                TransactionAttachment.transaction_id,
                func.count(TransactionAttachment.id),
            )
            .where(TransactionAttachment.transaction_id.in_(tx_ids))
            .group_by(TransactionAttachment.transaction_id)
        )
        counts = {row[0]: row[1] for row in count_rows.all()}
        for tx in candidates:
            tx.attachment_count = counts.get(tx.id, 0)
            tx.payee_name = tx.payee_entity.name if tx.payee_entity else None

    return candidates


async def get_transfer_pair(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_id: uuid.UUID,
) -> Optional[Transaction]:
    """Return the counterpart leg of a linked transfer, or None.

    Both legs share the same ``transfer_pair_id``, so the counterpart is the
    other row carrying that id — not a foreign key on the anchor itself.
    """
    anchor = await get_transaction(session, transaction_id, workspace_id)
    if not anchor or anchor.transfer_pair_id is None:
        return None

    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.transfer_pair_id == anchor.transfer_pair_id,
            Transaction.id != anchor.id,
        )
        .options(
            selectinload(Transaction.category),
            selectinload(Transaction.account),
            selectinload(Transaction.payee_entity),
            selectinload(Transaction.splits),
        )
        .limit(1)
    )
    pair = result.scalars().first()
    if pair:
        pair.payee_name = pair.payee_entity.name if pair.payee_entity else None
    return pair


async def link_existing_as_transfer(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
) -> tuple[Transaction, Transaction]:
    """Link two existing transactions as a transfer pair.

    Permissive by design: amounts don't have to match. Validation enforces
    workspace ownership, opposing types, different accounts, and that
    neither side is already part of an existing transfer.
    """
    if len(transaction_ids) != 2:
        raise ValueError("Exactly two transactions are required")
    if transaction_ids[0] == transaction_ids[1]:
        raise ValueError("Cannot link a transaction to itself")

    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.id.in_(transaction_ids),
            Transaction.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    txns = list(result.scalars().all())
    if len(txns) != 2:
        raise ValueError("Transaction not found")

    for tx in txns:
        if tx.transfer_pair_id is not None:
            raise ValueError("Transaction is already part of a transfer")
        await _ensure_not_mortgage_linked(session, workspace_id, tx)
        _ensure_not_split_by_category(tx)
        await reimbursement_service.ensure_can_be_transfer(session, tx.id)
        await asset_income_service.ensure_can_be_transfer(session, tx.id)

    if txns[0].account_id == txns[1].account_id:
        raise ValueError("Transactions must be in different accounts")

    types = {tx.type for tx in txns}
    if types != {"debit", "credit"}:
        raise ValueError("Transactions must be one debit and one credit")

    transfer_pair_id = uuid.uuid4()
    for tx in txns:
        tx.transfer_pair_id = transfer_pair_id

    await session.commit()
    for tx in txns:
        await session.refresh(tx, ["category"])

    debit_tx = next(tx for tx in txns if tx.type == "debit")
    credit_tx = next(tx for tx in txns if tx.type == "credit")
    return debit_tx, credit_tx


@_rates_with_the_write
async def create_transfer_counterpart(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    transaction_id: uuid.UUID,
    to_account_id: uuid.UUID,
) -> tuple[Transaction, Transaction]:
    """Mark an existing transaction as a transfer by auto-creating its
    counterpart in another account.

    Used when the counterpart account is manual (not bank-synced), so no
    matching transaction exists to link against. The counterpart mirrors the
    anchor's date / description / notes with the opposite type, converting the
    amount when the destination account uses a different currency.
    """
    from decimal import Decimal

    anchor = await get_transaction(session, transaction_id, workspace_id, for_update=True)
    if not anchor:
        raise ValueError("Transaction not found")
    if anchor.transfer_pair_id is not None:
        raise ValueError("Transaction is already part of a transfer")
    if anchor.account_id == to_account_id:
        raise ValueError("Counterpart must be in a different account")
    await _ensure_not_mortgage_linked(session, workspace_id, anchor)
    _ensure_not_split_by_category(anchor)
    await reimbursement_service.ensure_can_be_transfer(session, anchor.id)
    await asset_income_service.ensure_can_be_transfer(session, anchor.id)

    to_result = await session.execute(
        select(Account)
        .outerjoin(BankConnection)
        .where(
            Account.id == to_account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    to_account = to_result.scalar_one_or_none()
    if not to_account:
        raise ValueError("Destination account not found")

    opposing_type = "credit" if anchor.type == "debit" else "debit"

    # Convert the amount when the destination account uses another currency.
    if anchor.currency != to_account.currency:
        converted, _ = await fx_convert(
            session, Decimal(str(anchor.amount)), anchor.currency, to_account.currency, anchor.date
        )
        counterpart_amount = bounded_conversion(converted, "amount")
    else:
        counterpart_amount = anchor.amount

    transfer_pair_id = uuid.uuid4()

    counterpart_tx = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=to_account_id,
        description=anchor.description,
        amount=counterpart_amount,
        currency=to_account.currency,
        date=anchor.date,
        type=opposing_type,
        source="transfer",
        notes=anchor.notes,
        transfer_pair_id=transfer_pair_id,
    )
    apply_effective_date(counterpart_tx, to_account)
    session.add(counterpart_tx)

    # Link the anchor into the pair; reports exclude transfer_pair_id.
    anchor.transfer_pair_id = transfer_pair_id

    await session.flush()
    await stamp_primary_amount(session, user_id, counterpart_tx)

    # Cross-currency: keep both sides on the same primary amount.
    if anchor.currency != to_account.currency and anchor.amount_primary is not None:
        counterpart_tx.amount_primary = anchor.amount_primary
        if counterpart_tx.amount and Decimal(str(counterpart_tx.amount)):
            counterpart_tx.fx_rate_used = Decimal(str(anchor.amount_primary)) / Decimal(
                str(counterpart_tx.amount)
            )

    await session.commit()
    await session.refresh(anchor, ["category"])
    await session.refresh(counterpart_tx, ["category"])

    debit_tx = anchor if anchor.type == "debit" else counterpart_tx
    credit_tx = counterpart_tx if anchor.type == "debit" else anchor
    return debit_tx, credit_tx


async def _resync_bill_link_from_override(
    session: AsyncSession, transaction: Transaction, account: Optional[Account]
) -> None:
    """Re-link transaction.bill_id when the manual effective_bill_date changes.

    - Override SET to a date matching an existing bill's due_date → link to it.
    - Override SET to a date with no matching bill → keep bill_id null (the
      override still sets effective_date directly).
    - Override CLEARED → fall back to whatever Pluggy originally tagged via
      `creditCardMetadata.billId` in raw_data, if recoverable; else null.
    """
    from app.models.credit_card_bill import CreditCardBill  # local: avoid circular
    if account is None or account.type != "credit_card":
        return
    override = transaction.effective_bill_date
    if override is not None:
        # A card can have one bill per currency on the same due date (a BRL
        # card with a USD bill): prefer the row's currency, then the account's,
        # then the lowest id so the pick never depends on storage order. Older
        # bills may store the code in lower case, so both sides are upper-cased.
        bill = (
            await session.execute(
                select(CreditCardBill)
                .where(
                    CreditCardBill.account_id == account.id,
                    CreditCardBill.due_date == override,
                )
                .order_by(
                    case((func.upper(CreditCardBill.currency) == (transaction.currency or "").upper(), 0), else_=1),
                    case((func.upper(CreditCardBill.currency) == (account.currency or "").upper(), 0), else_=1),
                    CreditCardBill.id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        transaction.bill_id = bill.id if bill is not None else None
        return
    # Override cleared: try to recover the original Pluggy linkage.
    raw_bill_id = None
    if isinstance(transaction.raw_data, dict):
        meta = transaction.raw_data.get("creditCardMetadata") or {}
        raw_bill_id = meta.get("billId")
    if raw_bill_id:
        bill = (
            await session.execute(
                select(CreditCardBill).where(
                    CreditCardBill.account_id == account.id,
                    CreditCardBill.external_id == str(raw_bill_id),
                )
            )
        ).scalar_one_or_none()
        transaction.bill_id = bill.id if bill is not None else None
    else:
        transaction.bill_id = None


def _is_installment(tx: Transaction) -> bool:
    """Whether a row belongs to an installment series with a reliable identity.

    Only rows carrying ``installment_series_id`` (manual series, including
    parcels later absorbed by bank sync) have a unique series identity.
    Provider-synced installment metadata without a series ID is only a
    deduplication fingerprint, not a unique purchase identity, so it must not
    drive scoped edits or deletes.
    """
    return (
        tx.installment_series_id is not None
        and tx.installment_number is not None
        and tx.total_installments is not None
        and tx.total_installments > 1
    )


async def _get_series_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    tx: Transaction,
    apply_to: str,
    *,
    for_update: bool = False,
) -> list[Transaction]:
    """Return the sibling installments of ``tx``'s series, ordered by number.

    Series identity requires a stable ``installment_series_id`` (assigned when
    a manual series is created and preserved if bank sync later absorbs a
    parcel). Rows without ``installment_series_id`` have no reliable purchase
    identity, so they never expand to other rows and resolve only to ``[tx]``.

    For "future" only rows with installment_number >= the anchor's are
    returned.
    """
    if tx.installment_series_id is None:
        return [tx]

    conditions = [
        Transaction.workspace_id == workspace_id,
        Transaction.installment_series_id == tx.installment_series_id,
    ]
    if apply_to == "future" and tx.installment_number is not None:
        conditions.append(Transaction.installment_number >= tx.installment_number)
    query = select(Transaction).where(*conditions).order_by(Transaction.installment_number)
    if for_update:
        query = query.with_for_update()
    result = await session.execute(query)
    return list(result.scalars().all())


async def _resync_installment_series_total(
    session: AsyncSession, workspace_id: uuid.UUID, tx: Transaction
) -> None:
    """Keep ``installment_total_amount`` equal to the sum of the parcels.

    Editing a parcel's amount (with any scope) changes what the series is
    worth, and the stored total is what the transaction list renders in its
    installment tooltip. Only manual rows in a series carrying a series id are
    recomputed: for provider-synced rows the total is the bank's own figure
    and must stay as reported.

    Call only after an actual parcel amount change; an unchanged-amount save
    must preserve the stored total even when a synced row retains a series id.
    """
    if tx.installment_series_id is None:
        return
    result = await session.execute(
        select(Transaction).where(
            Transaction.workspace_id == workspace_id,
            Transaction.installment_series_id == tx.installment_series_id,
        )
    )
    siblings = list(result.scalars().all())
    if not siblings:
        return
    total = sum((row.amount for row in siblings), Decimal("0"))
    for row in siblings:
        if row.source != "sync":
            row.installment_total_amount = total


async def _lock_mutated_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    rows: list[Transaction],
    new_account_id: uuid.UUID | None = None,
) -> list[Transaction]:
    """Lock accounts first, then edited rows and transfer counterparts in ID order."""
    transaction_ids = {row.id for row in rows}
    pair_ids = {row.transfer_pair_id for row in rows if row.transfer_pair_id}
    query = select(Transaction).where(
        Transaction.workspace_id == workspace_id,
        or_(Transaction.id.in_(transaction_ids), Transaction.transfer_pair_id.in_(pair_ids)),
    )
    affected = list((await session.scalars(query.execution_options(populate_existing=True))).all())
    account_ids = {row.account_id for row in affected}
    if new_account_id:
        account_ids.add(new_account_id)
    # Credit cards cannot hold Pockets, so skipping them keeps edits on a card
    # from waiting behind a running card sync that does not touch Pockets.
    pocket_eligible_ids = set(
        (
            await session.scalars(
                select(Account.id).where(
                    Account.id.in_(account_ids),
                    Account.workspace_id == workspace_id,
                    Account.type != "credit_card",
                )
            )
        ).all()
    )
    for account_id in sorted(pocket_eligible_ids, key=str):
        await _lock_pocket_account(session, workspace_id, account_id)
    locked = list((await session.scalars(
        query.order_by(Transaction.id).with_for_update(of=Transaction)
        .execution_options(populate_existing=True)
    )).all())
    if any(row.account_id not in account_ids for row in locked):
        raise ValueError("Transaction account changed; retry this operation")
    if any(row.transfer_pair_id and row.transfer_pair_id not in pair_ids for row in locked):
        raise ValueError("Transaction transfer changed; retry this operation")
    return locked


def _preserve_original_description(tx: Transaction) -> None:
    """Keep the bank text before a user rename overwrites it.

    Rows that pre-date the original_description column have nothing stored,
    so without this a hand edit is indistinguishable from the provider's text
    and rename rules would clobber it. Manual rows have no bank text to keep.
    """
    if tx.original_description is None and tx.source != "manual":
        tx.original_description = tx.description


async def _apply_update_to_row(
    session: AsyncSession,
    user_id: uuid.UUID,
    tx: Transaction,
    update_data: dict,
    apply_to_transfer_pair: bool,
    splits_payload: Optional[TransactionSplitsInput],
    amount_primary_shown: Optional[Decimal] = None,
) -> None:
    """Apply a parsed TransactionUpdate payload to a single row.

    Shared by single-row edits and installment-series scoped edits so both
    paths behave identically (FX restamp, bill re-link, transfer cascade,
    splits replacement).
    """
    # Preflight already rejected amount/date changes. Drop equal provider values
    # so an idempotent form save cannot restamp FX or cascade to the manual leg.
    if tx.source == "sync" and ({"amount", "currency", "date"} & update_data.keys()):
        update_data = {
            key: value
            for key, value in update_data.items()
            if key not in {"amount", "currency", "date"} or value != getattr(tx, key)
        }

    # The stamp is in the row owner's display currency (ADR 0032), whoever
    # edits it; a conversion another member sent is brought back to it.
    update_data = await _fx_override_in_owner_currency(
        session, user_id, tx, update_data, amount_primary_shown
    )
    stamp_user_id = tx.user_id or user_id
    amount_changed = "amount" in update_data and update_data["amount"] != tx.amount
    has_fx_override = "amount_primary" in update_data or "fx_rate_used" in update_data
    override_amount_primary = update_data.get("amount_primary")
    override_fx_rate = update_data.get("fx_rate_used")
    heals_fx_on_post = (
        tx.status == "pending"
        and update_data.get("status") == "posted"
        and (
            tx.amount_primary is None
            or tx.fx_rate_used is None
            or tx.fx_rate_used == 1
        )
    )

    description_changed = (
        "description" in update_data
        and update_data["description"] != tx.description
    )
    if description_changed:
        _preserve_original_description(tx)
        tx.description_is_rule_managed = False

    previous_account_id = tx.account_id
    # Compared before the update: a save that resends the same amount must
    # not work out the account amount again.
    money_inputs_changed = any(
        key in update_data and update_data[key] != getattr(tx, key)
        for key in ("amount", "currency")
    )
    currency_changed = "currency" in update_data and update_data["currency"] != tx.currency
    # A move of the date restamps the account amount too, but it does not
    # invalidate a typed conversion: that figure is about the amount, and the
    # dialog sends it back unchanged when only the date moved (#444).
    account_inputs_changed = money_inputs_changed or (
        "date" in update_data and update_data["date"] != tx.date
    )
    fx_keys = {"amount_primary", "fx_rate_used"}
    for key, value in update_data.items():
        if key in fx_keys:
            continue
        setattr(tx, key, value)
    account_moved = tx.account_id != previous_account_id
    if account_moved:
        # The old account's figure means nothing in the new one; NULL until a
        # stamp below finds the new account's value.
        tx.amount_account = None

    # Resending the same amount, currency and date changes nothing the stamp
    # is made of: restamping then would move it to whatever rate is stored for
    # the day now, so a rename after a rate sync rewrote the owner's figure
    # (#440). A row that never got a stamp still gets one.
    restamp_fields = {"amount", "currency", "date"}
    needs_restamp = account_inputs_changed or (
        bool(restamp_fields & update_data.keys()) and tx.amount_primary is None
    )

    if has_fx_override:
        if override_amount_primary is None and override_fx_rate is None:
            tx.amount_primary = None
            tx.fx_rate_used = None
            # Clearing the typed conversion drops a typed account amount with
            # it, even when no rate can replace it yet; a bank charge stays
            # unless the charge itself changed.
            typed_account_amount = tx.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
            if typed_account_amount:
                tx.amount_account = None
                tx.amount_account_source = None
            _drop_typed_primary(tx)
            await stamp_primary_amount(
                session, stamp_user_id, tx,
                restamp_account=account_inputs_changed or account_moved or typed_account_amount,
            )
        else:
            _apply_fx_override(
                tx,
                tx.amount,
                override_amount_primary,
                override_fx_rate,
            )
            await _keep_typed_primary(session, tx, stamp_user_id)
            await stamp_account_amount(session, tx, typed_primary=True)
    elif needs_restamp or heals_fx_on_post or account_moved:
        # Posting only heals the reporting stamp; the account amount follows
        # a change of amount, currency, date or account.
        if money_inputs_changed or account_moved:
            _drop_typed_primary(tx)
        if currency_changed:
            # The stamp converted the old currency. With no rate for the new
            # one the stamp below leaves the fields as they are, which counted
            # 1,500 JPY as the old R$ 500 without a warning (#496): start from
            # unconverted, as a new row in that currency does.
            tx.amount_primary = None
            tx.fx_rate_used = None
            if tx.amount_account_source != ACCOUNT_AMOUNT_FROM_BANK:
                tx.amount_account = None
                tx.amount_account_source = None
        await stamp_primary_amount(
            session, stamp_user_id, tx, restamp_account=account_inputs_changed or account_moved
        )
        # A save that resends the same amount keeps what the user typed.
        if await _restore_typed_primary(session, tx, stamp_user_id):
            # The stamp above wrote the derived figure into the account leg
            # when the account is in the owner's currency; the restored one
            # is the row's value there.
            await stamp_account_amount(session, tx, typed_primary=True, recompute=False)

    # Refresh effective_date when the purchase date, account, or the manual
    # bill-cycle override changed. Also re-link bill_id when the override
    # changed so the tx moves into the right cycle (issue #92 manual override),
    # or when the currency of a row filed on a due date changed: that date can
    # hold one bill per currency.
    relink_bill = "effective_bill_date" in update_data or (
        "currency" in update_data and tx.effective_bill_date is not None
    )
    if "date" in update_data or "account_id" in update_data or relink_bill:
        account_for_tx = await session.get(Account, tx.account_id)
        if relink_bill:
            await _resync_bill_link_from_override(session, tx, account_for_tx)
        apply_effective_date(tx, account_for_tx)

    # Cascade changes to paired transfer transaction
    cascade_fields = {"amount", "date", "description", "notes"}
    requested_cascade_fields = cascade_fields & update_data.keys()
    should_cascade_category = apply_to_transfer_pair and "category_id" in update_data
    if tx.transfer_pair_id and (requested_cascade_fields or should_cascade_category):
        paired = await session.execute(
            select(Transaction).where(
                Transaction.transfer_pair_id == tx.transfer_pair_id,
                Transaction.id != tx.id,
            )
        )
        paired_tx = paired.scalar_one_or_none()
        if paired_tx:
            if paired_tx.source == "sync":
                requested_cascade_fields -= {"amount", "date"}
            if should_cascade_category:
                paired_tx.category_id = tx.category_id
            # When the user typed both amounts, neither is a conversion of the
            # other: correcting one leg leaves the amount that actually landed
            # on the other account untouched. Re-converting here would throw
            # away the number the user entered (issue #529).
            keeps_own_amount = tx.transfer_amount_explicit or paired_tx.transfer_amount_explicit
            paired_amount_changed = False
            paired_date_changed = False
            for key in requested_cascade_fields:
                if key == "description" and not description_changed:
                    continue
                if key == "amount" and paired_tx.currency != tx.currency:
                    if keeps_own_amount:
                        continue
                    converted, _ = await fx_convert(
                        session, Decimal(str(tx.amount)),
                        tx.currency, paired_tx.currency, tx.date,
                    )
                    converted = bounded_conversion(converted, "amount")
                    paired_amount_changed = converted != paired_tx.amount
                    paired_tx.amount = converted
                elif key == "amount":
                    paired_amount_changed = update_data[key] != paired_tx.amount
                    paired_tx.amount = update_data[key]
                else:
                    if (
                        key == "description"
                        and update_data[key] != paired_tx.description
                    ):
                        _preserve_original_description(paired_tx)
                        paired_tx.description_is_rule_managed = False
                    if key == "date":
                        paired_date_changed = update_data[key] != paired_tx.date
                    setattr(paired_tx, key, update_data[key])
            if paired_amount_changed or paired_date_changed:
                if paired_amount_changed:
                    _drop_typed_primary(paired_tx)
                paired_user_id = paired_tx.user_id or user_id
                await stamp_primary_amount(
                    session, paired_user_id, paired_tx, restamp_account=True
                )
                if await _restore_typed_primary(session, paired_tx, paired_user_id):
                    await stamp_account_amount(
                        session, paired_tx, typed_primary=True, recompute=False
                    )
            if paired_date_changed:
                paired_account = await session.get(Account, paired_tx.account_id)
                apply_effective_date(paired_tx, paired_account)
            if paired_amount_changed:
                # The other leg's people shares follow its new amount too;
                # typed ones that no longer add up refuse the whole edit,
                # which is only committed at its end.
                paired_before = await notification_service.shares_of(session, paired_tx.id)
                await split_service.follow_amount(session, paired_tx)
                if paired_before:
                    await notification_service.expenses_shared(
                        session, user_id, [paired_tx], before=paired_before
                    )

    if splits_payload is not None:
        before = await notification_service.shares_of(session, tx.id)
        await split_service.replace_splits(session, tx, splits_payload, user_id)
        await session.flush()
        await notification_service.expenses_shared(session, user_id, [tx], before=before)
    elif amount_changed:
        # A new amount without new splits: the people's shares follow it.
        # Typed shares that no longer add up were refused before any write.
        before = await notification_service.shares_of(session, tx.id)
        await split_service.follow_amount(session, tx)
        await session.flush()
        await notification_service.expenses_shared(session, user_id, [tx], before=before)


@dataclass(frozen=True)
class ConversionPreview:
    """The conversion an edit would store; a stamp of None is one only the save
    can resolve. `from_market` is False for a figure somebody typed."""

    stamp: PrimaryStamp
    from_market: bool


async def preview_conversion(
    session: AsyncSession, user_id: uuid.UUID, tx: Transaction, update_data: dict
) -> Optional[ConversionPreview]:
    """What `_apply_update_to_row` would do to the conversion, without writing.

    In the row owner's currency, like the stored one. None when the edit leaves
    the conversion as it is. Raises the ValueError the save would refuse a
    conversion with. Never reaches the rate provider, so a stamp whose rate is
    not from the row's own date is an estimate.
    """
    update_data = await _fx_override_in_owner_currency(session, user_id, tx, update_data)
    amount = update_data.get("amount", tx.amount)
    currency = update_data.get("currency", tx.currency)
    override_primary = update_data.get("amount_primary")
    override_rate = update_data.get("fx_rate_used")
    if override_primary is not None or override_rate is not None:
        typed_row = Transaction()
        _apply_fx_override(typed_row, amount, override_primary, override_rate)
        return ConversionPreview(
            PrimaryStamp(typed_row.amount_primary, typed_row.fx_rate_used, True), False
        )
    if {"amount_primary", "fx_rate_used"} & update_data.keys():
        return ConversionPreview(PrimaryStamp(None, None, False), True)

    def changed(*fields: str) -> bool:
        return any(f in update_data and update_data[f] != getattr(tx, f) for f in fields)

    drops_typed = changed("amount", "currency", "account_id")
    never_stamped = tx.amount_primary is None and bool(
        {"amount", "currency", "date"} & update_data.keys()
    )
    heals_on_post = (
        tx.status == "pending"
        and update_data.get("status") == "posted"
        and (tx.amount_primary is None or tx.fx_rate_used is None or tx.fx_rate_used == 1)
    )
    if not (drops_typed or changed("date") or never_stamped or heals_on_post):
        return None

    owner = await session.get(User, tx.user_id or user_id)
    if owner is None:
        return None
    if same_currency(currency, owner.primary_currency) and same_currency(tx.currency, currency):
        # In the owner's currency before and after: no conversion to show.
        return None
    on_date = update_data.get("date", tx.date)
    try:
        stamp = await resolve_primary_stamp(
            session, owner.primary_currency, amount, currency, on_date, allow_fetch=False
        )
    except MoneyOutOfRange:
        if await has_exact_date_rate(session, currency, owner.primary_currency, on_date):
            raise
        # Only the estimate is too large: the save may fetch a rate that fits.
        stamp = PrimaryStamp(None, None, False)
    typed = None if drops_typed else typed_primary_amount(tx, owner.primary_currency)
    if typed is not None:
        stamp = PrimaryStamp(*typed, True)
    if (
        stamp.rate_is_exact_date
        and stamp.fx_rate_used is not None
        and tx.fx_rate_used is not None
        and stamp.amount_primary == tx.amount_primary
        and stamp.fx_rate_used.quantize(RATE_SCALE) == tx.fx_rate_used.quantize(RATE_SCALE)
    ):
        return None
    return ConversionPreview(stamp, typed is None)


async def preview_transfer_cascade(
    session: AsyncSession, tx: Transaction, update_data: dict, apply_to_transfer_pair: bool
) -> list[str]:
    """The fields `_apply_update_to_row` would change on the other side of a transfer.

    Raises the MoneyOutOfRange the save would refuse the other side's amount with.
    """
    if tx.transfer_pair_id is None:
        return []
    paired_tx = (
        await session.execute(
            select(Transaction).where(
                Transaction.transfer_pair_id == tx.transfer_pair_id,
                Transaction.id != tx.id,
            )
        )
    ).scalar_one_or_none()
    if paired_tx is None:
        return []

    fields = {"date", "description", "notes"} & update_data.keys()
    if apply_to_transfer_pair:
        fields |= {"category_id"} & update_data.keys()
    if update_data.get("description") == tx.description:
        fields.discard("description")
    if paired_tx.source == "sync":
        fields.discard("date")
    cascades = {f for f in fields if update_data[f] != getattr(paired_tx, f)}

    amount = update_data.get("amount")
    # An equal amount on a synced row is dropped before the save cascades it.
    resent_by_sync = tx.source == "sync" and amount == tx.amount
    if amount is not None and paired_tx.source != "sync" and not resent_by_sync:
        currency = update_data.get("currency", tx.currency)
        if currency == paired_tx.currency:
            follows = amount != paired_tx.amount
        elif tx.transfer_amount_explicit or paired_tx.transfer_amount_explicit:
            follows = False
        else:
            on_date = update_data.get("date", tx.date)
            # Without the date's own rate only the save knows the amount.
            follows = True
            if await has_exact_date_rate(session, currency, paired_tx.currency, on_date):
                converted, _ = await fx_convert(
                    session, amount, currency, paired_tx.currency, on_date, allow_fetch=False
                )
                follows = bounded_conversion(converted, "amount") != paired_tx.amount
        if follows:
            cascades.add("amount")
    return sorted(cascades)


# Columns that decide how a transaction moves a balance. Changing any of them
# on a mortgage payment (or its generated principal entry) would leave the
# saved principal/interest breakdown out of step with the ledger.
_LEDGER_FIELDS = ("account_id", "amount", "currency", "date", "type", "status", "is_ignored")

# What the transfer detector reads off a row. An edit that changes none of
# these cannot change what the rules would decide about it, so it does not
# make the row worth reconsidering as a new candidate (#1802).
_TRANSFER_SIGNAL_FIELDS = frozenset(
    {"account_id", "amount", "currency", "date", "type", "description", "payee_id"}
)


async def _has_mortgage_breakdown(
    session: AsyncSession, workspace_id: uuid.UUID, payment_id: uuid.UUID
) -> bool:
    linked = await session.scalar(
        select(MortgagePaymentAllocation.id)
        .where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == workspace_id,
        )
        .limit(1)
    )
    return linked is not None


async def _category_is_ignored(session: AsyncSession, category_id: Optional[uuid.UUID]) -> bool:
    if category_id is None:
        return False
    return bool(await session.scalar(select(Category.is_ignored).where(Category.id == category_id)))


def _ensure_not_split_by_category(tx: Transaction) -> None:
    """A transfer leaves income and expenses as a whole row, which a row
    split across categories cannot do."""
    if tx.has_category_lines:
        raise ValueError("Undo the split across categories before linking it as a transfer")


async def _ensure_not_mortgage_linked(
    session: AsyncSession, workspace_id: uuid.UUID, tx: Transaction
) -> None:
    """A payment with a breakdown already moves its principal to the loan, and
    the principal entry is that movement; neither can become a transfer too."""
    if tx.source == MORTGAGE_PRINCIPAL_SOURCE or await _has_mortgage_breakdown(
        session, workspace_id, tx.id
    ):
        raise ValueError("A mortgage payment with a breakdown cannot also be a transfer")


def _check_category_lines_update(
    tx: Transaction, update_data: dict, lines_payload
) -> None:
    """Validate an edit against the row's category split, in place.

    The editor sends `category_id: null` on every save, including for a split
    row, so that value is dropped rather than read as "uncategorize". A real
    category or a new amount on a split row needs the lines to say what
    happens to the split.
    """
    splitting = lines_payload is not None and bool(lines_payload.lines)
    unsplitting = lines_payload is not None and not lines_payload.lines
    if splitting and update_data.get("category_id") is not None:
        raise ValueError("Choose either a category or a split across categories")
    if splitting and "category_id" in update_data:
        # The split clears this row's category itself. Leaving the null in
        # the update would also reach sibling installments edited in the same
        # request and wipe categories the split never touches.
        update_data.pop("category_id")
    if unsplitting and "category_id" in update_data and update_data["category_id"] is None:
        # Keep the category the split hands back instead of clearing it.
        update_data.pop("category_id")
    if not tx.has_category_lines or unsplitting:
        return
    if "category_id" in update_data:
        if update_data["category_id"] is not None:
            raise ValueError(
                "Undo the split across categories before choosing a single category"
            )
        update_data.pop("category_id")
    if not splitting and "amount" in update_data and update_data["amount"] != tx.amount:
        raise ValueError("Send the category lines along with the new amount")


def _mark_user_edited_hold(row: Transaction, row_update: dict) -> None:
    """Note on a pending synced row that the user changed its category or
    payee, so the bank sync never expires it with that work (issue #1232).
    Recorded at the edit because the final value alone cannot show it: the
    user may clear it, or change it and change it back."""
    if row.source != "sync" or row.status != "pending":
        return
    if not any(
        field in row_update and row_update[field] != getattr(row, field)
        for field in ("category_id", "payee_id")
    ):
        return
    raw = row.raw_data if isinstance(row.raw_data, dict) else {}
    row.raw_data = {**raw, USER_EDITED_KEY: True}


@_rates_with_the_write
async def update_transaction(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: TransactionUpdate,
) -> Optional[Transaction]:
    transaction = await get_transaction(session, transaction_id, workspace_id)
    if not transaction:
        return None

    was_pending = transaction.status == "pending"
    update_data = data.model_dump(exclude_unset=True)
    apply_to_transfer_pair = update_data.pop("apply_to_transfer_pair", False)
    apply_to = update_data.pop("apply_to", "this")
    # What the client was shown belongs to this row only, never to siblings.
    amount_primary_shown = update_data.pop("amount_primary_shown", None)

    # Splits are processed separately after column updates land so the
    # service can validate against the new amount.
    splits_payload = data.splits if "splits" in update_data else None
    update_data.pop("splits", None)
    goal_allocations_payload = (
        data.goal_allocations if "goal_allocations" in update_data else None
    )
    update_data.pop("goal_allocations", None)
    lines_payload = data.category_lines if "category_lines" in update_data else None
    update_data.pop("category_lines", None)
    payback_payload = data.payback if "payback" in update_data else None
    update_data.pop("payback", None)

    # Verify the new account belongs to the workspace before touching the
    # row. When changing the account on one side of a transfer pair,
    # refuse to collide with the paired transaction's account (a transfer
    # must have two distinct accounts).
    new_account = None
    new_account_id = update_data.get("account_id")
    if new_account_id is not None and new_account_id != transaction.account_id:
        account_result = await session.execute(
            select(Account)
            .outerjoin(BankConnection)
            .where(
                Account.id == new_account_id,
                or_(
                    Account.workspace_id == workspace_id,
                    BankConnection.workspace_id == workspace_id,
                ),
            )
        )
        new_account = account_result.scalar_one_or_none()
        if new_account is None:
            raise ValueError("Account not found")

        if transaction.transfer_pair_id:
            paired_result = await session.execute(
                select(Transaction).where(
                    Transaction.transfer_pair_id == transaction.transfer_pair_id,
                    Transaction.id != transaction.id,
                )
            )
            paired_tx = paired_result.scalar_one_or_none()
            if paired_tx and paired_tx.account_id == new_account_id:
                raise ValueError("Cannot move transfer to the same account as its paired transaction")


    if "category_id" in update_data:
        await _ensure_category_in_workspace(session, workspace_id, update_data["category_id"])
    if "payee_id" in update_data:
        await _ensure_payee_in_workspace(session, workspace_id, update_data["payee_id"])

    rows = [transaction]
    if apply_to != "this" and _is_installment(transaction):
        rows = await _get_series_transactions(session, workspace_id, transaction, apply_to)
    affected = await _lock_mutated_transactions(session, workspace_id, rows, new_account_id)
    locked_by_id = {row.id: row for row in affected}
    if transaction_id not in locked_by_id:
        return None
    transaction = locked_by_id[transaction_id]
    rows = [locked_by_id[row.id] for row in rows if row.id in locked_by_id]
    _normalize_flag_update(transaction, update_data)
    _check_category_lines_update(transaction, update_data, lines_payload)
    if new_account_id is not None and transaction.transfer_pair_id:
        if any(
            row.id != transaction.id
            and row.transfer_pair_id == transaction.transfer_pair_id
            and row.account_id == new_account_id
            for row in affected
        ):
            raise ValueError("Cannot move transfer to the same account as its paired transaction")

    # Series scope. "future"/"all" expand the edit to sibling installments;
    # ignored entirely for rows without an installment fingerprint.
    #
    # Scoped edits only repeat the fields that make sense across a series:
    # description, amount, currency (+FX override), category, type, payee,
    # account, and notes. Everything else — date, status, ignore flag,
    # bill-cycle override, splits — stays untouched on sibling installments
    # so editing one parcel's bookkeeping never bleeds into the rest.
    # Account moves ride along so the whole series lands on the new
    # account together (the fingerprint stays coherent across the rows).
    installment_scoped_fields = frozenset(
        {
            "description",
            "amount",
            "currency",
            "amount_primary",
            "fx_rate_used",
            "category_id",
            "type",
            "payee_id",
            "account_id",
            "notes",
        }
    )
    scoped_update = None
    if apply_to != "this" and _is_installment(transaction):
        scoped_update = {
            k: v for k, v in update_data.items() if k in installment_scoped_fields
        }

    # Validate every scoped row before any mutation, including unsplitting.
    # Mortgage principal entries remain owned by their payment breakdown.
    for row in rows:
        row_update = update_data if row.id == transaction.id else scoped_update or {}
        # Here and not while applying: an FX lookup for an earlier row can
        # commit, which would keep half of an edit a later row refuses.
        if row_update.get("currency") is not None:
            row_update["currency"] = check_transaction_currency(
                row_update["currency"], row.currency
            )
        # Every installment the edit reaches, not only the one opened: a
        # sibling with reimbursements linked from it must not shrink below them.
        await reimbursement_service.check_edit(
            session,
            row,
            new_amount=row_update.get("amount"),
            new_type=row_update.get("type"),
            adds_splits=row.id == transaction.id and bool(splits_payload and splits_payload.splits),
        )
        # Shares the edit doesn't replace follow the new amount; typed ones
        # that no longer add up refuse it here, before anything is written.
        if (
            row_update.get("amount") is not None
            and row_update["amount"] != row.amount
            and (row.id != transaction.id or splits_payload is None)
        ):
            await split_service.check_amount(session, row, row_update["amount"])
        await asset_income_service.check_edit(
            session,
            row,
            new_amount=row_update.get("amount"),
            new_type=row_update.get("type"),
            new_currency=row_update.get("currency"),
        )
        if row.source == "sync":
            for field in ("amount", "date"):
                if (
                    field in row_update
                    and row_update[field] != getattr(row, field)
                ):
                    raise ValueError(
                        "Cannot change amount or date on a synchronized transaction"
                    )
        changed = {
            field
            for field in (*_LEDGER_FIELDS, "category_id", "exclude_from_pnl")
            if field in row_update and row_update[field] != getattr(row, field)
        }
        if row.source == MORTGAGE_PRINCIPAL_SOURCE and changed:
            raise ValueError("Edit the mortgage breakdown on its bank payment instead")
        # Balances skip rows in an ignored category, just like ignored rows.
        # Moving either into or out of an ignored category changes the bank
        # side of a mortgage allocation and would desync its loan principal.
        moves_balance = bool(changed & set(_LEDGER_FIELDS)) or (
            "category_id" in changed
            and (
                await _category_is_ignored(session, row.category_id)
                or await _category_is_ignored(session, row_update["category_id"])
            )
        )
        if moves_balance and await _has_mortgage_breakdown(session, workspace_id, row.id):
            raise ValueError("Remove the mortgage breakdown before changing this payment")

    # Without parts in the payload, siblings only receive scoped columns, so a
    # split sibling cannot take a new amount or a single category from them.
    # With parts, every installment in the scope gets the same split.
    for row in rows:
        if (
            lines_payload is None
            and row.id != transaction.id
            and row.has_category_lines
            and scoped_update
        ):
            if scoped_update.get("category_id") is not None or (
                "amount" in scoped_update and scoped_update["amount"] != row.amount
            ):
                raise ValueError(
                    "An installment in this series is split across categories; edit it on its own"
                )

    prepared_rows = []
    for row in rows:
        # The edited transaction itself reflects the full form payload; the
        # sibling installments only receive the whitelisted fields (and keep
        # their own date, status, bill-cycle, and split bookkeeping).
        is_anchor = row.id == transaction.id
        if is_anchor:
            row_update = update_data
            row_splits = splits_payload
        else:
            # Non-anchor rows only exist in the scoped branch above, where
            # scoped_update is always built.
            assert scoped_update is not None
            row_update = scoped_update
            row_splits = None
        prepared_rows.append((row, row_update, row_splits))

    # Which rows this edit makes worth reconsidering as transfer legs. The
    # comparison has to happen here, before the rows below are mutated: an
    # edit that only changes a category, a note or a flag leaves a row
    # exactly as findable (or not) as it already was. Undoing a split
    # across categories counts, because the detector skips a split row.
    # Every installment the edit reaches is judged on the same terms as
    # the one opened.
    unsplitting_rows = lines_payload is not None and not lines_payload.lines
    transfer_candidate_ids = [
        row.id
        for row, row_update, _ in prepared_rows
        if (unsplitting_rows and row.has_category_lines)
        or any(
            field in row_update and row_update[field] != getattr(row, field)
            for field in _TRANSFER_SIGNAL_FIELDS
        )
    ]

    account_cache ={new_account.id: new_account} if new_account is not None else {}
    for row, row_update, _ in prepared_rows:
        reporting_override = row_update.get(
            "reporting_date_override", row.reporting_date_override
        )
        if reporting_override is None:
            continue
        target_account_id = row_update.get("account_id", row.account_id)
        effective_account = account_cache.get(target_account_id)
        if effective_account is None:
            effective_account = await session.get(Account, target_account_id)
            if effective_account is not None:
                account_cache[target_account_id] = effective_account
        if (
            row.source != "sync"
            or effective_account is None
            or effective_account.type == "credit_card"
        ):
            raise ValueError(
                "Reporting date override is only supported for synchronized "
                "non-credit-card transactions"
            )

    # A synced row moved to another account keeps its provider id, but its
    # feed still lists the entry on the account it left: recorded there, it
    # stays out of that account as a deleted one does (#2277).
    leaving = [
        row
        for row, row_update, _ in prepared_rows
        if row_update.get("account_id") not in (None, row.account_id)
    ]
    if leaving:
        await remember_deleted(session, leaving)

    # Undoing a split happens before the column updates, so a category sent
    # in the same request wins over the one the split hands back.
    unsplitting = lines_payload is not None and not lines_payload.lines
    if unsplitting:
        for row in rows:
            await category_line_service.replace_lines(session, row, lines_payload)

    # A rate fetched while the rows are stamped waits for the commit below:
    # committing it mid-edit would store the new amount before a later
    # refusal, and a retry with that amount would no longer move the shares.
    with rates_in_callers_transaction():
        amount_changed = any(
            "amount" in row_update and row_update["amount"] != row.amount
            for row, row_update, _ in prepared_rows
        )
        for row, row_update, row_splits in prepared_rows:
            _mark_user_edited_hold(row, row_update)
            if "payee_id" in row_update and row_update["payee_id"] is None and row.payee_id:
                mark_payee_removed(row)
            await _apply_update_to_row(
                session,
                user_id,
                row,
                row_update,
                apply_to_transfer_pair,
                row_splits,
                amount_primary_shown=amount_primary_shown if row.id == transaction.id else None,
            )

        # Splitting happens after the column updates, against the final amount,
        # on every installment the edit reaches.
        if lines_payload is not None and lines_payload.lines:
            await session.flush()
            for row in rows:
                await category_line_service.replace_lines(session, row, lines_payload)
        elif {"type", "account_id"} & update_data.keys():
            # Every split installment the edit reached, not only the one opened.
            await session.flush()
            for row in rows:
                if row.has_category_lines:
                    await category_line_service.validate_existing_lines(session, row)
        if goal_allocations_payload is not None:
            await goal_allocation_service.replace_transaction_allocations(
                session, workspace_id, user_id, transaction, goal_allocations_payload
            )
        for row in affected:
            try:
                await goal_allocation_service.validate_transaction_allocations(
                    session, workspace_id, row
                )
            except ValueError as error:
                if row.transfer_pair_id and row.id != transaction.id:
                    raise ValueError(
                        f"Pocket assignments on the paired transfer are invalid: {error}"
                    ) from error
                raise

        # A changed parcel amount makes the stored series total stale, whatever
        # the scope was: "this" reprices one parcel, "future"/"all" reprice
        # several. Recompute from the rows themselves so the two always agree.
        if amount_changed and _is_installment(transaction):
            await session.flush()
            await _resync_installment_series_total(session, workspace_id, transaction)

        # A corrected row finds its other leg exactly as a typed one does
        # (#1802): someone who mistyped the amount, the account or the date
        # fixes it here, and nothing paired it before. Only the rows this edit
        # changed are candidates, so the rule holds: two rows the edit left
        # alone are never linked on the strength of another one being edited.
        if transfer_candidate_ids:
            await session.flush()
            await detect_transfer_pairs(
                session, workspace_id, candidate_ids=transfer_candidate_ids
            )

        # A payback is checked against the amount saved above, in the same commit.
        from app.services import settlement_service

        if payback_payload is not None:
            await session.flush()
            await settlement_service.replace_receiver_settlements(
                session, transaction, payback_payload, workspace_id, user_id
            )
        if {"amount", "currency", "type"} & update_data.keys():
            # Every row the edit reached, and the other leg of a transfer, which
            # follows the amount.
            await session.flush()
            reached = list(rows)
            pair_ids = [row.transfer_pair_id for row in rows if row.transfer_pair_id]
            if pair_ids:
                reached += (
                    await session.execute(
                        select(Transaction).where(
                            Transaction.transfer_pair_id.in_(pair_ids),
                            Transaction.id.notin_([row.id for row in rows]),
                        )
                    )
                ).scalars().all()
            for row in reached:
                await settlement_service.check_receiver_settlements(session, row)

    if was_pending and transaction.status == "posted":
        await link_posted_row(session, transaction)

    await session.commit()
    await session.refresh(
        transaction, ["category", "payee_entity", "splits", "goal_allocations", "category_lines"]
    )
    return transaction


async def count_split_rows(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: list[uuid.UUID]
) -> int:
    """How many of `transaction_ids` are split across categories, which a
    bulk categorize leaves as they are."""
    return int(
        await session.scalar(
            select(func.count()).select_from(Transaction).where(
                Transaction.id.in_(transaction_ids),
                Transaction.workspace_id == workspace_id,
                Transaction.has_category_lines.is_(True),
            )
        )
        or 0
    )


async def bulk_update_category(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
    category_id: Optional[uuid.UUID] = None,
    *,
    only_uncategorized: bool = False,
    expected_category_id: Optional[uuid.UUID] = None,
    prelocked_transactions: Optional[list[Transaction]] = None,
    commit: bool = True,
) -> int:
    """Set one category on these transactions.

    `only_uncategorized` is for a category nobody typed (ADR 0076): it writes
    only rows still without a category, not a transfer leg and not ignored, checked in
    the update itself, so a person's choice made meanwhile is never replaced.
    `expected_category_id` restricts the write (checked after locking) to rows
    still carrying that category, so a concurrent recategorization is preserved.
    `prelocked_transactions` lets a caller that already locked accounts and
    transactions in global order (such as `delete_category`) reuse those locks.
    `commit=False` leaves the transaction open for a caller that writes more
    with it.
    """
    await _ensure_category_in_workspace(session, workspace_id, category_id)
    if prelocked_transactions is not None:
        locked = prelocked_transactions
    else:
        transactions = list((await session.scalars(
            select(Transaction).where(
                Transaction.id.in_(transaction_ids), Transaction.workspace_id == workspace_id
            )
        )).all())
        locked = await _lock_mutated_transactions(session, workspace_id, transactions)
    # Principal entries keep no category, and a row split across categories
    # keeps its lines; skip both rather than fail the batch.
    target = [
        Transaction.id.in_(transaction_ids),
        Transaction.workspace_id == workspace_id,
        Transaction.source != MORTGAGE_PRINCIPAL_SOURCE,
        Transaction.has_category_lines.is_(False),
    ]
    if expected_category_id is not None:
        target.append(Transaction.category_id == expected_category_id)
    if only_uncategorized:
        target += [
            Transaction.category_id.is_(None),
            Transaction.transfer_pair_id.is_(None),
            Transaction.is_ignored.is_(False),
        ]
    requested = set((await session.scalars(select(Transaction.id).where(*target))).all())
    linked_query = (
        select(MortgagePaymentAllocation.id)
        .join(Transaction, Transaction.id == MortgagePaymentAllocation.payment_transaction_id)
        .where(*target)
    )
    if await _category_is_ignored(session, category_id):
        linked = await session.scalar(linked_query.limit(1))
    else:
        linked = await session.scalar(
            linked_query.where(
                Transaction.category_id.in_(
                    select(Category.id).where(Category.is_ignored.is_(True))
                )
            ).limit(1)
        )
    if linked is not None:
        raise ValueError("Remove the mortgage breakdown before changing this payment")
    held = (await session.execute(
        select(Transaction).where(
            *target,
            Transaction.source == "sync",
            Transaction.status == "pending",
            Transaction.category_id.is_distinct_from(category_id),
        )
    )).scalars()
    for row in held:
        _mark_user_edited_hold(row, {"category_id": category_id})
    result = await session.execute(
        update(Transaction).where(*target).values(category_id=category_id)
    )
    # Allocation writes take the same row lock first, so the collections
    # reloaded under it are current; rows without a Pocket need no check.
    for transaction in locked:
        if transaction.id in requested and transaction.goal_allocations:
            await goal_allocation_service.validate_transaction_allocations(
                session, workspace_id, transaction
            )
    if commit:
        await session.commit()
    else:
        await session.flush()
    return cast(CursorResult, result).rowcount


_TAG_CHAR_CLASS = r"[\wÀ-ž-]"


def _normalize_tag(tag: str) -> str:
    """Return the tag in canonical `#foo` form."""
    return tag if tag.startswith("#") else f"#{tag}"


def _parse_hashtags(notes: Optional[str]) -> list[str]:
    if not notes:
        return []
    return re.findall(rf"#{_TAG_CHAR_CLASS}+", notes)


def notes_with_tags_added(notes: Optional[str], tags: list[str]) -> Optional[str]:
    """Return `notes` with each tag appended, skipping tags already present."""
    existing = set(_parse_hashtags(notes))
    normalized_tags = [_normalize_tag(t.strip()) for t in tags if t and t.strip()]
    to_add = [t for t in dict.fromkeys(normalized_tags) if t not in existing]
    if not to_add:
        return notes
    new_notes = (notes.rstrip() + " " if notes else "") + " ".join(to_add)
    return new_notes.strip()


def _without_tag(notes: str, tag: str) -> str:
    """Return `notes` without each occurrence of `tag`, in one linear pass.

    The regex matches the tag alone, which opens with a literal `#`, and the
    spaces around it are read off the string, so a long run of spaces is
    scanned once rather than retried at every position. A tag goes with the
    spaces before it, or, opening a line, with the spaces after it, so line
    breaks and other text keep their shape. A tag glued to the text around
    it leaves the spaces on its other side, so `Lunch #work#trip today`
    becomes `Lunch #trip today` without `#work` and `Lunch #work today`
    without `#trip`.
    """
    kept: list[str] = []
    pos = 0
    for match in re.finditer(re.escape(tag) + rf"(?!{_TAG_CHAR_CLASS})", notes):
        start, end = match.span()
        before = start
        while before > pos and notes[before - 1] in " \t":
            before -= 1
        after = end
        while after < len(notes) and notes[after] in " \t":
            after += 1
        opens_line = start == 0 or notes[start - 1] == "\n"
        if before < start and not notes.startswith("#", end):
            kept.append(notes[pos:before])
            pos = end
        elif before < start or not opens_line:
            kept.append(notes[pos:start])
            pos = end
        else:
            kept.append(notes[pos:start])
            pos = after
    kept.append(notes[pos:])
    return "".join(kept)


def notes_with_tags_removed(notes: Optional[str], tags: list[str]) -> Optional[str]:
    """Return `notes` without the given tags, or None when nothing is left."""
    if not notes:
        return notes
    updated = notes
    for tag in [_normalize_tag(t.strip()) for t in tags if t and t.strip()]:
        updated = _without_tag(updated, tag)
    if updated == notes:
        return notes
    return updated.strip() or None


async def bulk_add_tags(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
    tags: list[str],
) -> int:
    """Append the given tags to each transaction's `notes`, skipping tags
    that are already present. Returns the number of rows modified (issue #88)."""
    if not transaction_ids or not tags:
        return 0

    normalized_tags = [_normalize_tag(t.strip()) for t in tags if t and t.strip()]
    if not normalized_tags:
        return 0

    result = await session.execute(
        select(Transaction).where(
            Transaction.id.in_(transaction_ids),
            Transaction.workspace_id == workspace_id,
        )
    )
    touched = 0
    for tx in result.scalars().all():
        new_notes = notes_with_tags_added(tx.notes, normalized_tags)
        if new_notes == tx.notes:
            continue
        tx.notes = new_notes
        touched += 1

    await session.commit()
    return touched


async def bulk_set_flag(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
    is_flagged: bool,
    flag_due_date: Optional[date] = None,
) -> int:
    """Flag or unflag rows of this workspace. Unflagging clears the reminder;
    flagging keeps each row's note and sets the date only when one is given."""
    if not transaction_ids:
        return 0
    values: dict[str, object] = {"is_flagged": is_flagged}
    if not is_flagged:
        values.update(flag_due_date=None, flag_note=None)
    elif flag_due_date is not None:
        values["flag_due_date"] = flag_due_date
    result = cast(
        CursorResult,
        await session.execute(
            update(Transaction)
            .where(
                Transaction.id.in_(transaction_ids),
                Transaction.workspace_id == workspace_id,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        ),
    )
    await session.commit()
    return result.rowcount or 0


async def bulk_remove_tags(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
    tags: list[str],
) -> int:
    if not transaction_ids or not tags:
        return 0

    normalized_tags = [_normalize_tag(t.strip()) for t in tags if t and t.strip()]
    if not normalized_tags:
        return 0

    result = await session.execute(
        select(Transaction).where(
            Transaction.id.in_(transaction_ids),
            Transaction.workspace_id == workspace_id,
        )
    )
    touched = 0
    for tx in result.scalars().all():
        new_notes = notes_with_tags_removed(tx.notes, normalized_tags)
        if new_notes != tx.notes:
            tx.notes = new_notes
            touched += 1

    await session.commit()
    return touched


async def bulk_add_to_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
    group_id: uuid.UUID,
    share_type: str = "equal",
    member_splits: Optional[list[TransactionSplitInput]] = None,
) -> dict[str, int]:
    """Apply the same group-split configuration to every selected transaction.

    Supports `share_type` of "equal" or "percent" only — exact amounts
    can't generalize across transactions of different totals.

    Conservative semantics (issue #156): transactions that are transfers
    or already have splits are skipped — never overwritten — so the
    operation can't destroy prior splitting work.
    """
    if share_type not in ("equal", "percent"):
        raise ValueError(
            "Bulk add-to-group only supports share_type 'equal' or 'percent' — "
            "use the per-transaction dialog for exact amounts"
        )

    if not transaction_ids:
        return {"updated": 0, "skipped": 0}

    # The caller may own the group OR be a linked member of it.
    linked_group_ids = (
        select(GroupMember.group_id)
        .where(GroupMember.linked_user_id == user_id)
        .distinct()
    )
    group_result = await session.execute(
        select(Group).where(
            Group.id == group_id,
            Group.workspace_id == workspace_id,
            or_(Group.user_id == user_id, Group.id.in_(linked_group_ids)),
        )
    )
    group = group_result.scalar_one_or_none()
    if group is None:
        raise ValueError("Group not found")

    members_result = await session.execute(
        select(GroupMember).where(GroupMember.group_id == group_id)
    )
    members = members_result.scalars().all()
    if not members:
        raise ValueError("Group has no members")

    valid_member_ids = {m.id for m in members}

    # If the caller didn't specify, default to all members (the previous
    # behavior). Otherwise honor the subset they chose.
    if not member_splits:
        chosen = [TransactionSplitInput(group_member_id=m.id) for m in members]
    else:
        chosen = list(member_splits)

    if not chosen:
        raise ValueError("At least one member must be selected")

    for entry in chosen:
        if entry.group_member_id not in valid_member_ids:
            raise ValueError("One or more split members not found")

    payload = TransactionSplitsInput(share_type=share_type, splits=chosen)

    # Locked like a single edit, so a split across categories saved in
    # between cannot slip past the check below and end up next to shares.
    txs_result = await session.execute(
        select(Transaction)
        .where(
            Transaction.id.in_(transaction_ids),
            Transaction.workspace_id == workspace_id,
        )
        .order_by(Transaction.id)
        .with_for_update(of=Transaction)
        .options(selectinload(Transaction.splits))
    )
    txs = txs_result.scalars().all()

    updated = 0
    skipped = 0
    shared: list[Transaction] = []
    for tx in txs:
        if tx.transfer_pair_id is not None or tx.splits or tx.has_category_lines:
            skipped += 1
            continue
        await split_service.replace_splits(session, tx, payload, user_id)
        shared.append(tx)
        updated += 1

    # Account for ids that didn't match (wrong user, deleted, etc.)
    skipped += len(set(transaction_ids)) - len(txs)

    await session.flush()
    await notification_service.expenses_shared(session, user_id, shared)
    await session.commit()
    return {"updated": updated, "skipped": skipped}


@_rates_with_the_write
async def post_transaction_today(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Optional[Transaction]:
    """Mark a transaction as posted and stamp it with today's calendar date.

    The one-click "it cleared today" action for a pending manual entry confirms
    the status and moves the purchase date to the workspace's current day. A
    manual transfer counterpart follows the date change. A synchronized
    counterpart only follows the status change because its date and FX values
    remain provider-owned. Calling the action on a synchronized anchor is
    rejected. No other field is touched, and the transaction must belong to
    the given workspace.
    """
    transaction = await get_transaction(session, transaction_id, workspace_id)
    if not transaction:
        return None
    if transaction.source == "sync":
        raise ValueError("Cannot change amount or date on a synchronized transaction")

    today = app_today()
    previous_date = transaction.date
    was_pending = transaction.status == "pending"
    transaction.status = "posted"
    transaction.date = today

    account = await session.get(Account, transaction.account_id)
    apply_effective_date(transaction, account)
    await _restamp_posted_leg(session, transaction, previous_date)

    if transaction.transfer_pair_id:
        paired_result = await session.execute(
            select(Transaction).where(
                Transaction.workspace_id == workspace_id,
                Transaction.transfer_pair_id == transaction.transfer_pair_id,
                Transaction.id != transaction.id,
            )
        )
        paired = paired_result.scalar_one_or_none()
        if paired:
            paired.status = "posted"
            if paired.source != "sync":
                paired_previous_date = paired.date
                paired.date = today
                paired_account = await session.get(Account, paired.account_id)
                apply_effective_date(paired, paired_account)
                await _restamp_posted_leg(session, paired, paired_previous_date)

    if previous_date != today:
        # As an edit of the date does: on its new day it may be a transfer's
        # other leg, which a linked credit can no longer become.
        await detect_transfer_pairs(session, workspace_id, candidate_ids=[transaction.id])
    if was_pending:
        await link_posted_row(session, transaction)

    await session.commit()
    await session.refresh(transaction)
    return transaction


async def _restamp_posted_leg(
    session: AsyncSession, transaction: Transaction, previous_date: date
) -> None:
    """Stamp a leg that was just posted today.

    Posting only moves the date, so a conversion the owner typed stays
    (ADR 0039). A derived primary stamp still follows today's rate, and when
    the date moved the account leg restamps too before any typed figure is
    put back on an owner-currency account.
    """
    date_changed = transaction.date != previous_date
    await stamp_primary_amount(
        session, transaction.user_id, transaction, restamp_account=date_changed
    )
    if await _restore_typed_primary(session, transaction, transaction.user_id):
        await stamp_account_amount(
            session, transaction, typed_primary=True, recompute=False
        )


async def toggle_ignore_transaction(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Optional[Transaction]:
    """Flip the is_ignored flag on a transaction. Acts immediately (no
    other field is touched) so the edit dialog can offer ignore as a
    one-click action alongside delete, instead of bundling it into the
    form's Salvar flow."""
    transaction = await get_transaction(session, transaction_id, workspace_id)
    if not transaction:
        return None
    locked = await _lock_mutated_transactions(session, workspace_id, [transaction])
    transaction = next((row for row in locked if row.id == transaction_id), None)
    if transaction is None:
        return None
    if transaction.source == MORTGAGE_PRINCIPAL_SOURCE:
        raise ValueError("Edit the mortgage breakdown on its bank payment instead")
    if await _has_mortgage_breakdown(session, workspace_id, transaction.id):
        raise ValueError("Remove the mortgage breakdown before changing this payment")
    transaction.is_ignored = not transaction.is_ignored
    await goal_allocation_service.validate_transaction_allocations(session, workspace_id, transaction)
    await session.commit()
    await session.refresh(transaction)
    return transaction


async def mark_transaction_read(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Optional[Transaction]:
    """Clear the "new" marker of one transaction (issue #636).

    Idempotent on purpose: the list calls this when a row is opened, and
    running it twice must not be an error. It touches no ledger field, so
    every guard the edit path has (mortgage breakdowns, provider rows) is
    not needed here.
    """
    # The row lock makes a concurrent delete land on the not-found path
    # instead of failing the UPDATE with StaleDataError. There is no refresh
    # after the commit: the session does not expire on commit, so the object
    # already carries the new is_read, and a refresh could race a delete into
    # ObjectDeletedError.
    return await _set_transaction_read(session, transaction_id, workspace_id, True)


async def mark_transaction_unread(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Optional[Transaction]:
    """Put the "new" marker back on one transaction (issue #2039).

    The way back from opening a row: idempotent like the read call, and
    scoped to the workspace the same way, so a row shared from another
    workspace is not found here either.
    """
    return await _set_transaction_read(session, transaction_id, workspace_id, False)


async def _set_transaction_read(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
    is_read: bool,
) -> Optional[Transaction]:
    transaction = await get_transaction(
        session, transaction_id, workspace_id, for_update=True
    )
    if not transaction:
        return None
    if transaction.is_read != is_read:
        transaction.is_read = is_read
        await session.commit()
    return transaction


async def mark_all_transactions_read(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> int:
    """Mark every unread transaction in the workspace as read; returns how
    many rows changed.

    One UPDATE instead of a row loop: the button is meant for a first sync
    that can land thousands of rows, and the workspace is the boundary, so
    a shared row owned by another workspace keeps its own state.
    """
    result = await session.execute(
        update(Transaction)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.is_read.is_(False),
        )
        .values(is_read=True)
    )
    await session.commit()
    return cast(CursorResult, result).rowcount or 0


async def unlink_recurring_transaction(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Optional[Transaction]:
    """Clear a transaction's link to a recurring bill (issue #116).

    The escape hatch for a wrong auto-link: only the FK is cleared, the
    transaction row is otherwise untouched, and the bill is left as-is (its
    next_occurrence already moved on). Returns the transaction, or None if not
    found / not currently linked."""
    transaction = await get_transaction(session, transaction_id, workspace_id)
    if not transaction or transaction.recurring_transaction_id is None:
        return None
    transaction.recurring_transaction_id = None
    await session.commit()
    await session.refresh(transaction)
    return transaction


async def delete_transaction(
    session: AsyncSession,
    transaction_id: uuid.UUID,
    workspace_id: uuid.UUID,
    apply_to: str = "this",
) -> bool:
    """Delete a transaction. For rows in an installment series, ``apply_to``
    may be "future" (this row + all later installments) or "all" (every row
    in the series); otherwise only the single row is removed. Paired transfer
    legs are cascade-deleted as before. Returns False when not found."""
    transaction = await get_transaction(session, transaction_id, workspace_id)
    if not transaction:
        return False

    # Expand to sibling installments when the caller asked for a scoped
    # delete and the row is part of a series.
    rows: list[Transaction] = [transaction]
    if apply_to != "this" and _is_installment(transaction):
        rows = await _get_series_transactions(session, workspace_id, transaction, apply_to)
    if any(row.source == MORTGAGE_PRINCIPAL_SOURCE for row in rows):
        raise ValueError("Remove the mortgage breakdown on its bank payment instead")

    # Clean up attachment files from storage before ORM cascade deletes DB records
    from app.services.attachment_service import cleanup_attachment_files

    rows = await _lock_mutated_transactions(session, workspace_id, rows)
    await goal_allocation_service.clear_transactions_allocations(session, workspace_id, rows)
    # Recorded before the files go: a failed record rolls the delete back,
    # and the files must still be there then.
    await remember_deleted(session, rows)
    await cleanup_attachment_files(session, [row.id for row in rows])
    for row in rows:
        await session.delete(row)
    await session.commit()
    return True


async def bulk_delete_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_ids: list[uuid.UUID],
) -> int:
    from app.services.attachment_service import cleanup_attachment_files

    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.id.in_(transaction_ids),
            Transaction.workspace_id == workspace_id,
        )
    )
    transactions = list(result.scalars().all())
    if not transactions:
        return 0
    if any(row.source == MORTGAGE_PRINCIPAL_SOURCE for row in transactions):
        raise ValueError("Remove the mortgage breakdown on its bank payment instead")

    rows = await _lock_mutated_transactions(session, workspace_id, transactions)
    valid_ids = {row.id for row in transactions} & {row.id for row in rows}
    all_ids = [row.id for row in rows]
    await goal_allocation_service.clear_transactions_allocations(session, workspace_id, rows)

    # Recorded before the files go: a failed record rolls the delete back,
    # and the files must still be there then.
    await remember_deleted(session, rows)
    # Storage files must go before the rows: the DB cascade removes the
    # attachment records, and after that their storage keys are unreachable.
    await cleanup_attachment_files(session, all_ids)

    await session.execute(
        delete(Transaction).where(Transaction.id.in_(all_ids))
    )
    await session.commit()
    return len(valid_ids)


async def suggest_descriptions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    query: str,
    limit: int = 8,
) -> list[DescriptionSuggestion]:
    """Distinct descriptions in the workspace that contain ``query``.

    Powers the description autocomplete in the transaction form (issue
    #1127). Each suggestion carries the category and payee of the most
    recent transaction with that description, so picking one can prefill
    them. Matching is case-insensitive; descriptions that *start* with the
    query rank before ones that merely contain it, newest first otherwise.
    """
    term = query.strip()
    if len(term) < 2:
        return []
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    filters = (
        Transaction.workspace_id == workspace_id,
        Transaction.source != "opening_balance",
        Transaction.is_ignored.is_(False),
        Transaction.description.ilike(f"%{escaped}%", escape="\\"),
    )
    # Distinct and ranked in SQL *before* the limit, so many recent rows of
    # one description can't push an older prefix match out of the results.
    prefix_rank = func.min(
        case((Transaction.description.ilike(f"{escaped}%", escape="\\"), 0), else_=1)
    )
    # Headroom over `limit` for spellings that differ only by case or
    # surrounding spaces, which collapse into one suggestion below.
    candidates = (
        await session.execute(
            select(Transaction.description)
            .where(*filters)
            .group_by(Transaction.description)
            .order_by(prefix_rank, func.max(Transaction.date).desc(), Transaction.description)
            .limit(limit * 4)
        )
    ).scalars().all()

    chosen: dict[str, str] = {}  # casefolded key -> displayed description
    spellings: dict[str, list[str]] = {}
    for description in candidates:
        key = description.strip().casefold()
        if not key:
            continue
        if key not in chosen:
            if len(chosen) == limit:
                continue
            chosen[key] = description.strip()
        spellings.setdefault(key, []).append(description)
    if not chosen:
        return []

    # Category and payee from the latest use of each chosen description: one
    # row per spelling (ranked in SQL), however often it was used.
    recency = (
        func.row_number()
        .over(
            partition_by=Transaction.description,
            order_by=(Transaction.date.desc(), Transaction.created_at.desc()),
        )
        .label("recency")
    )
    newest = (
        select(
            Transaction.description,
            Transaction.category_id,
            Transaction.payee_id,
            Transaction.date,
            Transaction.created_at,
            recency,
        )
        .where(
            *filters[:3],
            Transaction.description.in_([d for k in chosen for d in spellings[k]]),
        )
        .subquery()
    )
    rows = await session.execute(
        select(newest.c.description, newest.c.category_id, newest.c.payee_id)
        .where(newest.c.recency == 1)
        .order_by(newest.c.date.desc(), newest.c.created_at.desc())
    )
    latest: dict[str, tuple[Optional[uuid.UUID], Optional[uuid.UUID]]] = {}
    for description, category_id, payee_id in rows:
        latest.setdefault(description.strip().casefold(), (category_id, payee_id))

    return [
        DescriptionSuggestion(
            description=display,
            category_id=latest.get(key, (None, None))[0],
            payee_id=latest.get(key, (None, None))[1],
        )
        for key, display in chosen.items()
    ]
