"""Income & expense statement: net amounts per category, month by month.

Each category group (or ungrouped category) becomes one row holding its net
amount (credits minus debits) for the selected month and the months before
it, so a refund lowers the spending of the category it belongs to instead of
showing up as income. A row lands in the income or the expense section by the
sign of its all-time net, which keeps it in the same place as the user steps
through months. Uncategorized money has no such history to lean on, so it is
split by transaction type into one row per section.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.money import as_stored_amount
from app.models.account import Account
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.transaction import Transaction
from app.schemas.report import (
    CategoryStatementResponse,
    CategoryStatementRow,
    CategoryStatementSection,
)
from app.services._query_filters import (
    counts_as_user_pnl,
    line_amount,
    line_category_id,
    line_primary_or_amount,
    member_shares,
    others_in_stamp,
    reporting_date_col,
    resolve_viewer_category_map,
    viewer_shared_spending_by_category,
    with_category_lines,
)
from app.services import financial_month
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.viewer_currency import ViewerCurrency, viewer_currency
from app.services.reimbursement_netting import reimbursement_offset_parts

UNCATEGORIZED_KEY = "uncategorized"

# {category_id or None: (credits, debits)} as positive magnitudes.
_MonthTotals = dict[Optional[uuid.UUID], tuple[float, float]]


def _sum_values(rows: list[CategoryStatementRow], width: int) -> list[float]:
    return [round(sum(row.values[i] for row in rows), 2) for i in range(width)]


async def _owner_split_offset_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    stamp_expr,
    filters: list,
) -> dict[Optional[uuid.UUID], float]:
    """Per category, the other members' shares of the viewer's own split
    expenses in this workspace, for the viewer to subtract.

    Shares are scaled into the primary amount by the transaction's own
    ratio, so they use the rate stored at import like the totals they come
    off, not today's rate. Each row's part is rounded to cents the way the
    dashboard and budgets round it (:func:`others_in_stamp`).
    """
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit

    viewer_member_ids = (
        select(GroupMember.id)
        .outerjoin(Group, Group.id == GroupMember.group_id)
        .where(
            or_(
                GroupMember.linked_user_id == user_id,
                and_(GroupMember.is_self.is_(True), Group.user_id == user_id),
            )
        )
    )
    columns = (Transaction.id, Transaction.category_id, Transaction.amount, stamp_expr)
    result = await session.execute(
        select(*columns, func.sum(TransactionSplit.share_amount))
        .select_from(TransactionSplit)
        .join(Transaction, TransactionSplit.transaction_id == Transaction.id)
        .join(Account, Transaction.account_id == Account.id)
        .where(
            *filters,
            Transaction.type == "debit",
            Transaction.user_id == user_id,
            TransactionSplit.group_member_id.notin_(viewer_member_ids),
        )
        .group_by(*columns)
    )
    return _sum_by_category(
        (cat_id, others_in_stamp(others, amount, stamp))
        for _id, cat_id, amount, stamp, others in result.all()
    )


def _sum_by_category(parts) -> dict[Optional[uuid.UUID], float]:
    totals: dict[Optional[uuid.UUID], Decimal] = {}
    for cat_id, part in parts:
        totals[cat_id] = totals.get(cat_id, Decimal("0")) + part
    return {cat_id: float(total) for cat_id, total in totals.items()}


async def _settled_credit_offset_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    filters: list,
    viewer: Optional[ViewerCurrency] = None,
) -> dict[Optional[uuid.UUID], float]:
    """Per category, the part of the viewer's credits that a group payback
    already settled, for the viewer to subtract.

    The settled amount comes off the credit at the row's own rate, so it
    matches the total it is subtracted from, and it follows the row's
    category lines, so a credit split across categories keeps the same
    proportions. Only the lines the statement itself counts take part, so a
    credit with one ignored line does not report an offset for it. What the
    credit holds beyond the settled part stays income, as on the dashboard
    and in Income vs Expenses (#493).

    Each credit's settled part is rounded to cents once, the way the
    dashboard rounds it (:func:`others_in_stamp`). The cents that stay
    income are shared out across the credit's lines and each line gives up
    the rest of what it reads, so the lines keep the same cents the
    dashboard keeps, and a credit settled in full keeps none.
    """
    from app.models.group_settlement import GroupSettlement
    from app.services.category_line_service import _distribute

    settled = (
        select(
            GroupSettlement.receiver_transaction_id.label("transaction_id"),
            func.sum(GroupSettlement.amount).label("amount"),
        )
        .group_by(GroupSettlement.receiver_transaction_id)
        .subquery()
    )
    result = await session.execute(
        with_category_lines(
            select(
                Transaction.id,
                line_category_id(),
                Transaction.amount,
                func.coalesce(Transaction.amount_primary, Transaction.amount),
                line_amount(),
                # Each line as the statement sums it, so the offset comes off
                # the same cents the line reads there.
                func.abs(line_primary_or_amount(viewer)),
                settled.c.amount,
            )
            .select_from(Transaction)
            .join(settled, settled.c.transaction_id == Transaction.id)
        )
        .where(
            *filters,
            counts_as_user_pnl(line_category_id()),
            Transaction.type == "credit",
            Transaction.user_id == user_id,
        )
        .order_by(Transaction.id, line_category_id())
    )
    credits: dict[uuid.UUID, list] = {}
    for tx_id, cat_id, amount, stamp, line, reads, part in result.all():
        credits.setdefault(tx_id, []).append((cat_id, amount, stamp, line, reads, part))

    def parts():
        for lines in credits.values():
            _cat, amount, stamp, _line, _reads, part = lines[0]
            full = abs(Decimal(str(amount or 0)))
            if not full:
                continue
            weights = [abs(Decimal(str(line or 0))) for _c, _a, _s, line, _r, _p in lines]
            # An ignored line takes no part, so only the counted lines'
            # share of the settled amount comes off.
            counted = sum(weights, Decimal("0"))
            settled_part = Decimal(str(part or 0))
            if counted != full:
                settled_part = settled_part * counted / full
            total = others_in_stamp(settled_part, amount, stamp)
            if not total or not counted:
                continue
            # Each line gives up what the statement reads for it, less its
            # part of the cents that stay income. Sharing out the settled
            # cents instead would leave one line a residue that rounds to
            # 0.01 of income on a fully settled credit, whether the statement
            # reads the line at its exact share of the stamp or in cents.
            gross = [abs(Decimal(str(reads or 0))) for _c, _a, _s, _l, reads, _p in lines]
            kept = as_stored_amount(sum(gross, Decimal("0"))) - total
            if kept < 0:
                # Settled past the credit: the old cents, clamped by the caller.
                offsets = _distribute(total, weights, allow_zero=True)
            else:
                offsets = [
                    line_gross - line_kept
                    for line_gross, line_kept in zip(
                        gross, _distribute(kept, weights, allow_zero=True)
                    )
                ]
            for (cat_id, *_rest), offset in zip(lines, offsets):
                yield cat_id, offset

    return _sum_by_category(parts())


async def _reimbursement_offset_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    start: date,
    end: date,
    *,
    accounting_mode: str,
    primary_currency: str,
) -> dict[Optional[uuid.UUID], tuple[float, float]]:
    """Per category, the (credits, debits) reimbursement allocations take
    off, each side in its own row's month (see `reimbursement_netting`). A
    negative figure adds: the excess of an anchor paid back more than in
    full."""
    totals: dict[Optional[uuid.UUID], tuple[float, float]] = {}
    for part in await reimbursement_offset_parts(
        session, user_id, start, end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        workspace_id=workspace_id,
    ):
        credits, debits = totals.get(part.category_id, (0.0, 0.0))
        if part.type == "credit":
            credits += float(part.amount)
        else:
            debits += float(part.amount)
        totals[part.category_id] = (credits, debits)
    return totals


async def _member_split_offset_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    stamp_expr,
    filters: list,
) -> dict[Optional[uuid.UUID], float]:
    """Per category, the part of other members' split expenses in this
    workspace that is not the viewer's share, for the viewer to subtract.

    The share is in the transaction's own currency, so what is left of the
    row is scaled into the primary amount by the same ratio as the
    transaction and rounded to cents, as the dashboard does
    (:func:`member_split_rows`).
    """
    shares = member_shares(user_id)
    result = await session.execute(
        select(
            Transaction.category_id,
            Transaction.amount,
            stamp_expr,
            func.abs(Transaction.amount) - shares.c.share,
        )
        .join(shares, shares.c.transaction_id == Transaction.id)
        .join(Account, Transaction.account_id == Account.id)
        .where(
            *filters,
            Transaction.type == "debit",
            Transaction.user_id != user_id,
        )
    )
    return _sum_by_category(
        (cat_id, others_in_stamp(others, amount, stamp))
        for cat_id, amount, stamp, others in result.all()
    )


async def get_category_statement(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date],
    months: int = 3,
    primary_currency: str = "USD",
    account_ids: Optional[list[uuid.UUID]] = None,
) -> CategoryStatementResponse:
    """Build the statement for ``month`` and the ``months - 1`` months before it.

    Posted transactions only, bucketed by the same reporting date as the other
    reports, and never past today. Closed accounts keep their history here,
    as in the other period reports. A split expense counts only the viewer's
    share: the owner keeps the amount less the other members' shares, a
    workspace member in the split keeps their own share, and someone else's
    split from outside the workspace adds the viewer's share. A credit a
    group payback already settled counts only its remainder, as in the
    dashboard and Income vs Expenses. All of that is skipped when the report
    is scoped to some accounts.
    """
    filtered = account_ids is not None
    acct_filter = [Transaction.account_id.in_(account_ids)] if filtered else []
    accounting_mode = await get_credit_card_accounting_mode(session)
    report_date = reporting_date_col(accounting_mode)
    # Another member's rows are stamped in their display currency (ADR 0032).
    viewer = await viewer_currency(session, primary_currency)
    stamp_expr = func.coalesce(viewer.amount(), Transaction.amount)
    today = app_today()

    # Columns are financial months, named by key (ADR 0086); their rows are
    # read over each one's span. `month` None means the current one.
    rule = await financial_month.load_rule(session, workspace_id)
    selected = financial_month.resolve(rule, month, today)
    spans = [
        financial_month.span_of_key(rule, financial_month.shift_key(selected.key, -i))
        for i in range(months)
    ]
    base_filters = [
        Transaction.workspace_id == workspace_id,
        Transaction.source != "opening_balance",
        Transaction.status == "posted",
        report_date <= today,
        *acct_filter,
    ]
    # The statement's own sums go part by part, so a row split across
    # categories lands in each of them; group-split offsets stay whole rows.
    line_amount_expr = func.abs(line_primary_or_amount(viewer))
    line_filters = [*base_filters, counts_as_user_pnl(line_category_id())]
    row_filters = [*base_filters, counts_as_user_pnl(Transaction.category_id)]

    cats_result = await session.execute(
        select(Category, CategoryGroup)
        .outerjoin(CategoryGroup, Category.group_id == CategoryGroup.id)
        .where(Category.workspace_id == workspace_id)
    )
    categories = cats_result.all()
    known_ids = {cat.id for cat, _ in categories}

    per_month: list[_MonthTotals] = []
    for span in spans:
        m_start = span.start
        totals: _MonthTotals = {}
        if m_start > today:
            per_month.append(totals)
            continue
        m_end = span.end + timedelta(days=1)
        result = await session.execute(
            with_category_lines(
                select(
                    line_category_id(),
                    func.sum(case((Transaction.type == "credit", line_amount_expr), else_=0)),
                    func.sum(case((Transaction.type == "debit", line_amount_expr), else_=0)),
                ).select_from(Transaction)
            )
            .join(Account, Transaction.account_id == Account.id)
            .where(*line_filters, report_date >= m_start, report_date < m_end)
            .group_by(line_category_id())
        )
        for cat_id, credits, debits in result.all():
            totals[cat_id] = (float(credits or 0), float(debits or 0))

        if not filtered:
            use_effective_date = accounting_mode == "accrual"
            own_offset = await _owner_split_offset_by_category(
                session, user_id, stamp_expr,
                [*row_filters, report_date >= m_start, report_date < m_end],
            )
            for cat_id, offset in own_offset.items():
                credits, debits = totals.get(cat_id, (0.0, 0.0))
                totals[cat_id] = (credits, max(0.0, debits - offset))
            # A credit already paid back is not income: only its remainder stays.
            # The offset follows the same lines as the totals it comes off, so
            # an ignored line cannot drag a group's net into the expenses.
            settled = await _settled_credit_offset_by_category(
                session, user_id,
                [*base_filters, report_date >= m_start, report_date < m_end],
                viewer,
            )
            for cat_id, offset in settled.items():
                credits, debits = totals.get(cat_id, (0.0, 0.0))
                totals[cat_id] = (max(0.0, credits - offset), debits)
            # Another member's split expense in this workspace is already in
            # the totals at its full amount; keep only the viewer's share.
            member_offset = await _member_split_offset_by_category(
                session, user_id, stamp_expr,
                [*row_filters, report_date >= m_start, report_date < m_end],
            )
            for cat_id, offset in member_offset.items():
                credits, debits = totals.get(cat_id, (0.0, 0.0))
                totals[cat_id] = (credits, max(0.0, debits - offset))
            reimbursed = await _reimbursement_offset_by_category(
                session, user_id, workspace_id, m_start, m_end,
                accounting_mode=accounting_mode, primary_currency=primary_currency,
            )
            for cat_id, (off_credits, off_debits) in reimbursed.items():
                credits, debits = totals.get(cat_id, (0.0, 0.0))
                totals[cat_id] = (max(0.0, credits - off_credits), max(0.0, debits - off_debits))
            shared = await viewer_shared_spending_by_category(
                session, user_id, m_start, m_end,
                use_effective_date=use_effective_date,
                primary_currency=primary_currency,
                exclude_workspace_id=workspace_id,
            )
            shared_cat_map = (
                await resolve_viewer_category_map(session, shared.keys(), workspace_id)
                if shared
                else {}
            )
            for cat_id, share in shared.items():
                mapped_cat = shared_cat_map.get(cat_id) if cat_id is not None else None
                mapped_id = mapped_cat.id if mapped_cat is not None else None
                key = mapped_id if mapped_id in known_ids else None
                credits, debits = totals.get(key, (0.0, 0.0))
                totals[key] = (credits, debits + float(share))
        per_month.append(totals)

    # All-time net per category, up to the end of the selected month, decides
    # which section each row belongs to. It follows the same split rules as
    # the monthly values, so a row sits in the section its numbers point to.
    lifetime_end = selected.end + timedelta(days=1)
    lifetime_result = await session.execute(
        with_category_lines(
            select(
                line_category_id(),
                func.sum(
                    case((Transaction.type == "credit", line_amount_expr), else_=-line_amount_expr)
                ),
            ).select_from(Transaction)
        )
        .join(Account, Transaction.account_id == Account.id)
        .where(
            *line_filters,
            line_category_id().isnot(None),
            report_date < lifetime_end,
        )
        .group_by(line_category_id())
    )
    lifetime_net = {cat_id: float(net or 0) for cat_id, net in lifetime_result.all()}
    if not filtered:
        use_effective_date = accounting_mode == "accrual"
        own_offset = await _owner_split_offset_by_category(
            session, user_id, stamp_expr, [*row_filters, report_date < lifetime_end],
        )
        member_offset = await _member_split_offset_by_category(
            session, user_id, stamp_expr, [*row_filters, report_date < lifetime_end],
        )
        for offsets in (own_offset, member_offset):
            for cat_id, offset in offsets.items():
                if cat_id is not None:
                    lifetime_net[cat_id] = lifetime_net.get(cat_id, 0.0) + float(offset)
        # The section follows the same settled-credit rule as the monthly values.
        settled = await _settled_credit_offset_by_category(
            session, user_id, [*base_filters, report_date < lifetime_end], viewer,
        )
        for cat_id, offset in settled.items():
            if cat_id is not None:
                lifetime_net[cat_id] = lifetime_net.get(cat_id, 0.0) - float(offset)
        reimbursed = await _reimbursement_offset_by_category(
            session, user_id, workspace_id, date.min, lifetime_end,
            accounting_mode=accounting_mode, primary_currency=primary_currency,
        )
        for cat_id, (off_credits, off_debits) in reimbursed.items():
            if cat_id is not None:
                lifetime_net[cat_id] = lifetime_net.get(cat_id, 0.0) - off_credits + off_debits
        shared = await viewer_shared_spending_by_category(
            session, user_id, date.min, lifetime_end,
            use_effective_date=use_effective_date,
            primary_currency=primary_currency,
            exclude_workspace_id=workspace_id,
        )
        lifetime_shared_cat_map = (
            await resolve_viewer_category_map(session, shared.keys(), workspace_id)
            if shared
            else {}
        )
        for cat_id, share in shared.items():
            mapped_cat = lifetime_shared_cat_map.get(cat_id) if cat_id is not None else None
            mapped_id = mapped_cat.id if mapped_cat is not None else None
            if mapped_id in known_ids:
                lifetime_net[mapped_id] = lifetime_net.get(mapped_id, 0.0) - float(share)

    def category_values(cat_id: uuid.UUID) -> list[float]:
        values = []
        for totals in per_month:
            credits, debits = totals.get(cat_id, (0.0, 0.0))
            values.append(round(credits - debits, 2))
        return values

    # Group categories into rows: one per group, one per ungrouped category.
    grouped: dict[uuid.UUID, tuple[CategoryGroup, list[Category]]] = {}
    ungrouped: list[Category] = []
    for cat, group in categories:
        if group is None:
            ungrouped.append(cat)
        else:
            grouped.setdefault(group.id, (group, []))[1].append(cat)

    income_rows: list[CategoryStatementRow] = []
    expense_rows: list[CategoryStatementRow] = []

    def place(row: CategoryStatementRow, cat_ids: list[uuid.UUID]) -> None:
        net = sum(lifetime_net.get(cat_id, 0.0) for cat_id in cat_ids)
        (income_rows if net > 0 else expense_rows).append(row)

    for group, cats in sorted(
        grouped.values(), key=lambda item: (item[0].position, item[0].name.lower())
    ):
        children = []
        for cat in sorted(cats, key=lambda c: c.name.lower()):
            values = category_values(cat.id)
            if any(values):
                children.append(
                    CategoryStatementRow(
                        key=str(cat.id), kind="category", label=cat.name,
                        icon=cat.icon, color=cat.color,
                        category_ids=[str(cat.id)], values=values,
                    )
                )
        if not children:
            continue
        place(
            CategoryStatementRow(
                key=str(group.id), kind="group", label=group.name,
                icon=group.icon, color=group.color,
                category_ids=[str(cat.id) for cat in cats],
                values=_sum_values(children, months),
                children=children,
            ),
            [cat.id for cat in cats],
        )

    for cat in sorted(ungrouped, key=lambda c: c.name.lower()):
        values = category_values(cat.id)
        if any(values):
            place(
                CategoryStatementRow(
                    key=str(cat.id), kind="category", label=cat.name,
                    icon=cat.icon, color=cat.color,
                    category_ids=[str(cat.id)], values=values,
                ),
                [cat.id],
            )

    uncategorized_credits = [round(t.get(None, (0.0, 0.0))[0], 2) for t in per_month]
    # `or 0.0` turns the -0.0 of an empty month back into a plain zero.
    uncategorized_debits = [-round(t.get(None, (0.0, 0.0))[1], 2) or 0.0 for t in per_month]
    if any(uncategorized_credits):
        income_rows.append(
            CategoryStatementRow(
                key=UNCATEGORIZED_KEY, kind="uncategorized", label=None,
                txn_type="credit", values=uncategorized_credits,
            )
        )
    if any(uncategorized_debits):
        expense_rows.append(
            CategoryStatementRow(
                key=UNCATEGORIZED_KEY, kind="uncategorized", label=None,
                txn_type="debit", values=uncategorized_debits,
            )
        )

    return CategoryStatementResponse(
        currency=primary_currency,
        months=[span.key for span in spans],
        income=CategoryStatementSection(
            totals=_sum_values(income_rows, months), rows=income_rows
        ),
        expenses=CategoryStatementSection(
            totals=_sum_values(expense_rows, months), rows=expense_rows
        ),
    )
