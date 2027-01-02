"""How reimbursement allocations change user-level P&L (ADR 0033).

An allocation moves money out of two totals at once. The counterpart's
allocated part leaves its own period, category and direction: the friend's
payback is not income. The same amount comes off the anchor, in the anchor's
period, category and direction: only the user's share of the dinner is an
expense. Once an anchor is paid back more than in full, the excess counts in
the opposite direction, still in the anchor's category: being paid 150 back
for a 100 gift is 50 of income, not -50 of spending.

Like the group-split offsets in `_query_filters`, this works on the side of
the full-row totals: callers sum rows as usual and subtract the parts
returned here. A part's `amount` is positive when it comes off its
direction's total and negative when it adds to it.

An allocation only counts while both of its rows count toward user P&L, and
neither is split among people (that rule nets the row already). A
counterpart a sync shrank below its allocations has them scaled down to fit,
so a payback never takes off more than it brought in.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Iterable, Optional

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.app_clock import app_today
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction

if TYPE_CHECKING:
    from app.services.viewer_currency import ViewerCurrency

_ZERO = Decimal("0")
_CENT = Decimal("0.01")
_NOISE = Decimal("1e-12")
_OPPOSITE = {"debit": "credit", "credit": "debit"}


@dataclass(frozen=True)
class NettingPart:
    transaction_id: uuid.UUID
    # The row's reporting date, or the caller's period label for it.
    label: Any
    category_id: Optional[uuid.UUID]
    # The direction whose total the part comes off.
    type: str
    amount: Decimal
    # The type of the row the part belongs to. It differs from `type` for
    # the excess of an anchor paid back more than in full.
    row_type: str = ""


def _counted_ids(selected_account_ids: Optional[list[uuid.UUID]] = None):
    """Rows an allocation may net: they count toward user P&L and are not
    split among people. Never correlated, so it can sit inside a query over
    `transactions`."""
    from app.models.transaction_split import TransactionSplit
    from app.services._query_filters import counts_as_user_pnl_row

    # Selection overrides exclusions only on the picked accounts. An ordinary
    # account outside the view can still hold the other end of a live link.
    counted = counts_as_user_pnl_row()
    if selected_account_ids:
        counted = or_(counted, counts_as_user_pnl_row(selected_account_ids))
    return (
        select(Transaction.id)
        .where(
            counted,
            # A row stored with another type counts in no direction's total,
            # so there is nothing to take it off.
            Transaction.type.in_(tuple(_OPPOSITE)),
            ~exists().where(TransactionSplit.transaction_id == Transaction.id),
        )
        .correlate(None)
    )


def _live_allocations(workspace_id: Optional[uuid.UUID], selected_account_ids: Optional[list[uuid.UUID]] = None):
    """Filters for the allocations that count, see `_counted_ids`."""
    counted = _counted_ids(selected_account_ids)
    filters = [
        ReimbursementAllocation.anchor_id.in_(counted),
        ReimbursementAllocation.counterpart_id.in_(counted),
    ]
    if workspace_id is not None:
        filters.append(ReimbursementAllocation.workspace_id == workspace_id)
    return filters


def on_a_live_link(workspace_id: Optional[uuid.UUID] = None):
    """SQL filter: the row is on either side of an allocation that counts."""
    live = _live_allocations(workspace_id)
    return or_(
        Transaction.id.in_(select(ReimbursementAllocation.anchor_id).where(*live).correlate(None)),
        Transaction.id.in_(select(ReimbursementAllocation.counterpart_id).where(*live).correlate(None)),
    )


def _magnitude(tx: Transaction) -> Decimal:
    return abs(Decimal(str(tx.amount or 0)))


async def _effective_amounts(
    session: AsyncSession,
    allocations: list[ReimbursementAllocation],
) -> dict[uuid.UUID, Decimal]:
    """Each allocation's amount, scaled down when its counterpart's
    allocations add up to more than the counterpart (a sync shrank it)."""
    from app.services.reimbursement_service import allocated_from

    counterpart_ids = {a.counterpart_id for a in allocations}
    totals = await allocated_from(session, counterpart_ids)
    rows = await session.execute(
        select(Transaction.id, Transaction.amount).where(Transaction.id.in_(counterpart_ids))
    )
    full = {tx_id: abs(Decimal(str(amount or 0))) for tx_id, amount in rows.all()}
    out: dict[uuid.UUID, Decimal] = {}
    for allocation in allocations:
        amount = Decimal(str(allocation.amount))
        total = totals.get(allocation.counterpart_id, _ZERO)
        cap = full.get(allocation.counterpart_id, _ZERO)
        if total > cap and total:
            amount = amount * cap / total
        out[allocation.id] = amount
    return out


def _counted_cents(tx: Transaction, full: Decimal) -> list[Decimal]:
    """What the totals read of `tx`, worth `full`, for each of its parts that
    count (`user_pnl_parts`), in whole cents."""
    from app.services._query_filters import category_counts_as_pnl, line_cents

    if not tx.has_category_lines or not tx.category_lines:
        return [full.quantize(_CENT, rounding=ROUND_HALF_UP)]
    cents = line_cents(full, [Decimal(str(line.amount)) for line in tx.category_lines])
    return [part for line, part in zip(tx.category_lines, cents) if category_counts_as_pnl(line.category)]


def _spread(
    tx: Transaction, label: Any, type_: str, amount: Decimal, full: Optional[Decimal] = None
) -> list[NettingPart]:
    """`amount` over the parts of `tx` that count, in proportion and in
    whole cents that add up to `amount` rounded half up.

    Split unrounded (5.00 over three equal lines is 1.666... each), every
    view rounded on its own: the Statement per category came to 3.99 where
    the dashboard, rounding the month, showed 4.00. A row taken off whole
    (`amount` is all it counts of `full`) gives each part the very cents the
    totals read for it, so it leaves none behind in either direction.
    """
    from app.services._query_filters import category_counts_as_pnl, taken_by_line, user_pnl_parts

    parts = user_pnl_parts(tx)
    weights = [ratio for _, _, ratio in parts]
    if tx.has_category_lines and tx.category_lines:
        # The amounts, not the ratios: those are cut at 28 digits, and half a
        # cent would fall short of rounding up (0.14 over 0.01 and 0.27).
        weights = [
            Decimal(str(line.amount)) for line in tx.category_lines
            if category_counts_as_pnl(line.category)
        ] if parts else []
    if not amount or not sum(weights, _ZERO):
        return []
    sign = -1 if amount < 0 else 1
    cents = abs(amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    read = _counted_cents(tx, full) if full is not None else []
    shares = taken_by_line(read, cents, weights)
    return [
        NettingPart(tx.id, label, category_id, type_, sign * share, tx.type)
        for (category_id, _, _), share in zip(parts, shares)
        if share
    ]


async def _in_primary(
    session: AsyncSession,
    tx: Transaction,
    amount: Decimal,
    primary_currency: Optional[str],
    rates: dict,
    stamp: Optional[Decimal],
) -> Optional[Decimal]:
    """`amount`, in `tx`'s currency, at the rate the row's own totals use:
    `stamp` is the row's `amount_primary` read in the viewer's currency.

    Left unrounded: the caller rounds each refund once and splits its cents
    over the allocations. Cents per allocation would take 25.03 twice off a
    USD 10.00 refund at 50.05 split 5 + 5, a cent more than the refund.
    """
    from app.services._query_filters import _others_share_in_primary

    row = (tx.id, tx.category_id, tx.type, tx.currency, tx.amount, stamp, tx.date, amount)
    return await _others_share_in_primary(
        session, row, primary_currency, rates, in_cents=False
    )


async def _stamps_in_viewer_currency(
    session: AsyncSession,
    transactions: Iterable[Transaction],
    primary_currency: Optional[str],
) -> dict[uuid.UUID, Optional[Decimal]]:
    """Each row's `amount_primary` read in `primary_currency`, the viewer's
    (`viewer_currency`): a row another member saved is stamped in theirs.
    Without `primary_currency` the stamps come back as stored."""
    rows = list(transactions)
    if primary_currency is None:
        return {
            tx.id: None if tx.amount_primary is None else Decimal(str(tx.amount_primary))
            for tx in rows
        }
    from app.services.viewer_currency import viewer_currency

    viewer = await viewer_currency(session, primary_currency)
    await viewer.load_stamps(session, (tx.user_id for tx in rows))
    return {
        tx.id: await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        for tx in rows
    }


async def _stamp_currencies(
    session: AsyncSession, transactions: Iterable[Transaction]
) -> dict[uuid.UUID, str]:
    """The currency each row's `amount_primary` is stamped in: its owner's
    display currency (#269). A row with no owner left is not listed."""
    from app.models.user import User
    from app.services.viewer_currency import _code

    rows = list(transactions)
    owners = {tx.user_id for tx in rows if tx.user_id is not None}
    if not owners:
        return {}
    result = await session.execute(
        select(User.id, User.preferences).where(User.id.in_(owners))
    )
    currency = {
        user_id: _code((prefs or {}).get("currency_display"))
        for user_id, prefs in result.all()
    }
    return {tx.id: currency[tx.user_id] for tx in rows if tx.user_id in currency}


async def _stamp_read_in(
    session: AsyncSession,
    readers: dict[str, "ViewerCurrency"],
    currency: Optional[str],
    tx: Transaction,
) -> Optional[Decimal]:
    """`tx`'s `amount_primary` read in `currency` (`viewer_currency`), as
    stored when `currency` is unknown. `readers` keeps one per currency."""
    if currency is None:
        return None if tx.amount_primary is None else Decimal(str(tx.amount_primary))
    if currency not in readers:
        from app.services.viewer_currency import viewer_currency

        readers[currency] = await viewer_currency(session, currency)
    return await readers[currency].convert(
        session, tx.user_id, tx.amount_primary, tx.date,
        currency=tx.currency, amount=tx.amount,
    )


async def live_allocations_for(
    session: AsyncSession,
    transaction_ids: Iterable[uuid.UUID],
    workspace_id: uuid.UUID,
    *,
    selected_account_ids: Optional[list[uuid.UUID]] = None,
) -> list[tuple[ReimbursementAllocation, Decimal]]:
    """The allocations that count and touch any of these rows, each with its
    amount in the counterpart's currency (scaled down when a sync shrank the
    counterpart below its allocations, see `_effective_amounts`)."""
    ids = list(transaction_ids)
    if not ids:
        return []
    result = await session.execute(
        select(ReimbursementAllocation).where(
            *_live_allocations(workspace_id, selected_account_ids),
            or_(
                ReimbursementAllocation.anchor_id.in_(ids),
                ReimbursementAllocation.counterpart_id.in_(ids),
            ),
        )
    )
    allocations = list(result.scalars().all())
    effective = await _effective_amounts(session, allocations)
    return [(allocation, effective[allocation.id]) for allocation in allocations]


async def reimbursement_offset_parts(
    session: AsyncSession,
    user_id: uuid.UUID,
    start: date,
    end: date,
    *,
    use_effective_date: bool = False,
    primary_currency: Optional[str] = None,
    workspace_id: Optional[uuid.UUID] = None,
    end_inclusive: bool = False,
    label_expr=None,
    extra_filters: Iterable = (),
    cutoff: Optional[date] = None,
    date_expr=None,
    selected_account_ids: Optional[list[uuid.UUID]] = None,
) -> list[NettingPart]:
    """The parts to take off the user's posted P&L between `start` and `end`.

    Each side lands in its own row's period: a counterpart's part on the
    counterpart's reporting date, an anchor's on the anchor's. Rows are
    picked like the totals they come off (posted, dated up to today, never an
    opening balance, every member's rows in the workspace), so the parts come
    off the same totals. Without `primary_currency` amounts stay in each
    row's own currency; with it they are converted at the rate stored on
    the counterpart, and an allocation with no rate at all is left out.
    `date_expr` replaces the reporting date for a view that places rows on
    another date (the calendar's bank dates), in the range and the label.
    """
    from app.services._query_filters import reporting_date_col

    date_col = (
        date_expr
        if date_expr is not None
        else reporting_date_col("accrual" if use_effective_date else "cash")
    )
    label = label_expr if label_expr is not None else date_col
    filters = [
        Transaction.source != "opening_balance",
        Transaction.status == "posted",
        date_col >= start,
        date_col <= end if end_inclusive else date_col < end,
        # Posted rows up to `cutoff`, today unless the report counts further.
        date_col <= (cutoff if cutoff is not None else app_today()),
        *extra_filters,
    ]
    # Links belong to the workspace, and the totals they come off count every
    # member's rows, so the workspace is the scope. The user only narrows it
    # when no workspace is given.
    filters.append(
        Transaction.workspace_id == workspace_id
        if workspace_id is not None
        else Transaction.user_id == user_id
    )
    live = _live_allocations(workspace_id, selected_account_ids)

    async def side_rows(column) -> dict[uuid.UUID, tuple[Transaction, Any]]:
        linked = select(column).where(*live).correlate(None)
        result = await session.execute(
            select(Transaction, label)
            .options(selectinload(Transaction.category))
            .where(Transaction.id.in_(linked), *filters)
        )
        return {tx.id: (tx, row_label) for tx, row_label in result.all()}

    anchors = await side_rows(ReimbursementAllocation.anchor_id)
    counterparts = await side_rows(ReimbursementAllocation.counterpart_id)
    if not anchors and not counterparts:
        return []

    result = await session.execute(
        select(ReimbursementAllocation).where(
            *live,
            or_(
                ReimbursementAllocation.anchor_id.in_(list(anchors)),
                ReimbursementAllocation.counterpart_id.in_(list(counterparts)),
            ),
        )
    )
    allocations = list(result.scalars().all())
    effective = await _effective_amounts(session, allocations)

    # Every row on either end, with its category loaded: a row's counted share
    # (the ratios of the parts that count toward P&L) is below 1 when part of
    # it sits in an ignored or transfer-like category.
    from app.services._query_filters import user_pnl_parts

    loaded = {tx_id: tx for tx_id, (tx, _) in {**anchors, **counterparts}.items()}
    missing = (
        {a.anchor_id for a in allocations} | {a.counterpart_id for a in allocations}
    ) - set(loaded)
    if missing:
        rows = await session.execute(
            select(Transaction)
            .options(selectinload(Transaction.category))
            .where(Transaction.id.in_(missing))
        )
        loaded.update({tx.id: tx for tx in rows.scalars().all()})
    counted_share = {
        tx_id: sum((ratio for _, _, ratio in user_pnl_parts(tx)), _ZERO)
        for tx_id, tx in loaded.items()
    }

    # A row is stamped in its owner's display currency (#269), which in a
    # shared workspace can differ from the viewer's: read each stamp the way
    # the totals these parts come off read it.
    stamps = await _stamps_in_viewer_currency(session, loaded.values(), primary_currency)

    # Converted at the counterpart's rate on both sides, so the two parts of an
    # allocation are the same figure, and no more than either row counts: each
    # side gives up only its counted share, never more than it has.
    rates: dict = {}
    converted: dict[uuid.UUID, Decimal] = {}
    for allocation in allocations:
        value = await _in_primary(
            session, loaded[allocation.counterpart_id], effective[allocation.id],
            primary_currency, rates, stamps[allocation.counterpart_id],
        )
        if value is not None:
            converted[allocation.id] = value * min(
                counted_share[allocation.anchor_id], counted_share[allocation.counterpart_id]
            )

    # Each refund is rounded once and its cents split over its allocations, so
    # the anchors give up the same cents the refund does: a USD 10.00 refund
    # at 50.05 over two dinners is 25.02 + 25.03, not 25.03 twice.
    from app.services.category_line_service import _distribute

    by_refund: dict[uuid.UUID, list[ReimbursementAllocation]] = {}
    for allocation in allocations:
        if allocation.id in converted:
            by_refund.setdefault(allocation.counterpart_id, []).append(allocation)
    worth = {
        tx_id: (
            abs(stamp)
            if primary_currency is not None and (stamp := stamps[tx_id]) is not None
            else _magnitude(tx)
        )
        for tx_id, tx in loaded.items()
    }
    for refund_id, group in by_refund.items():
        # The query has no order, and a tied remainder goes to the later
        # allocation: sort so the same allocation gets the cent every time.
        group.sort(key=lambda a: str(a.id))
        weights = [abs(converted[a.id]) for a in group]
        total = sum((converted[a.id] for a in group), _ZERO)
        if not total or not sum(weights, _ZERO):
            continue
        sign = -1 if total < 0 else 1
        cents = abs(total).quantize(_CENT, rounding=ROUND_HALF_UP)
        counts = worth[refund_id] * counted_share[refund_id]
        if abs(abs(total) - counts) < _NOISE:
            # All it counts: the cents its lines read, which can be one off
            # the rounded sum when a line between them does not count.
            cents = sum(_counted_cents(loaded[refund_id], worth[refund_id]), _ZERO)
        for allocation, share in zip(group, _distribute(cents, weights, allow_zero=True)):
            converted[allocation.id] = sign * share

    parts: list[NettingPart] = []
    for tx_id, (tx, row_label) in counterparts.items():
        total = sum(
            (converted[a.id] for a in allocations if a.counterpart_id == tx_id and a.id in converted),
            _ZERO,
        )
        parts.extend(_spread(tx, row_label, tx.type, total, worth[tx_id]))
    for tx_id, (tx, row_label) in anchors.items():
        total = sum(
            (converted[a.id] for a in allocations if a.anchor_id == tx_id and a.id in converted),
            _ZERO,
        )
        # What the anchor counts, not its whole amount: the excess beyond it
        # flips to the other direction. Rounded once here, so the two halves
        # add up to the whole cents `total` holds: 5.005 rounded on each side
        # would move 5.02 against a refund of 5.01.
        reduced = min(total, sum(_counted_cents(tx, worth[tx_id]), _ZERO))
        parts.extend(_spread(tx, row_label, tx.type, reduced, worth[tx_id]))
        parts.extend(_spread(tx, row_label, _OPPOSITE[tx.type], -(total - reduced)))
    return parts


async def reimbursement_share_fractions(
    session: AsyncSession,
    transactions: Iterable[Transaction],
    *,
    selected_account_ids: Optional[list[uuid.UUID]] = None,
    clamp: bool = False,
    in_primary: bool = False,
    primary_currency: Optional[str] = None,
) -> dict[uuid.UUID, Decimal]:
    """Map forecast rows that are a side of an allocation to the fraction of
    them that still counts, for rows the posted parts above never see
    (pending or future-dated ones).

    Signed by default: an anchor paid back more than in full gets a negative
    fraction, its excess, which is what a balance curve needs (its delta is
    the row's amount times the fraction). The P&L forecast puts a row's
    share in the row's own direction, where a negative share would read as a
    negative expense, so it asks for `clamp`: the share stops at zero, and
    the excess of a pending or future anchor is not projected as income the
    way the posted path counts it. The fraction is in the row's own
    currency, at the rates stored on the rows.

    The P&L forecast multiplies a share into `amount_primary`, and the posted
    path takes the counterpart's part off at the counterpart's own primary
    value, which differs from the anchor's when the two were booked at
    different rates. `in_primary` measures an anchor's share the same way
    (its primary amount less what the counterparts' parts are worth in
    primary), and keeps the native share for a row or link with no primary
    amount. A row another member saved is stamped in their display currency
    (#269). With `primary_currency`, the viewer's, both rows' stamps are read
    in it (`viewer_currency`), as the posted path and the projections that
    multiply the share into the row read them; without it the counterpart's
    stamp is read in the anchor owner's. The same mode measures against what
    counts toward P&L, as the posted path does: a consumer multiplies the
    share into the row's counted amount, so each allocation takes off its
    value times the smaller of the two rows' counted shares, and each row's
    denominator is its counted amount (rows need their category loaded for
    that). A balance curve works in the account's currency on whole rows and
    leaves the mode off.
    """
    from app.services.reimbursement_service import _convert

    rows = {tx.id: tx for tx in transactions}
    if not rows:
        return {}
    result = await session.execute(
        select(ReimbursementAllocation).where(
            *_live_allocations(None, selected_account_ids),
            or_(
                ReimbursementAllocation.anchor_id.in_(list(rows)),
                ReimbursementAllocation.counterpart_id.in_(list(rows)),
            ),
        )
    )
    allocations = list(result.scalars().all())
    if not allocations:
        return {}
    effective = await _effective_amounts(session, allocations)
    others = (
        {a.anchor_id for a in allocations} | {a.counterpart_id for a in allocations}
    ) - set(rows)
    every = dict(rows)
    if others:
        loaded = await session.execute(
            select(Transaction)
            .options(selectinload(Transaction.category))
            .where(Transaction.id.in_(others))
        )
        every.update({tx.id: tx for tx in loaded.scalars().all()})
    if in_primary:
        from app.services._query_filters import user_pnl_parts

        counted = {
            tx_id: sum((ratio for _, _, ratio in user_pnl_parts(tx)), _ZERO)
            for tx_id, tx in every.items()
        }
        stamped_in = (
            {} if primary_currency else await _stamp_currencies(session, every.values())
        )
    else:
        counted = {tx_id: Decimal("1") for tx_id in every}
        stamped_in = {}
    readers: dict[str, "ViewerCurrency"] = {}
    # Each anchor's own stamp, in the currency its counterparts are read in.
    anchor_stamps: dict[uuid.UUID, Optional[Decimal]] = {}

    taken: dict[uuid.UUID, Decimal] = {}
    in_primary_value: dict[uuid.UUID, Decimal] = {}
    primary_usable: dict[uuid.UUID, bool] = {}
    for allocation in allocations:
        # Only what counts on both rows moves, as on the posted path.
        eligible = min(counted[allocation.anchor_id], counted[allocation.counterpart_id])
        amount = effective[allocation.id] * eligible
        if allocation.counterpart_id in rows:
            taken[allocation.counterpart_id] = taken.get(allocation.counterpart_id, _ZERO) + amount
        if allocation.anchor_id in rows:
            counterpart, anchor = every[allocation.counterpart_id], every[allocation.anchor_id]
            value = _convert(amount, counterpart, anchor)
            if value is not None:
                taken[allocation.anchor_id] = taken.get(allocation.anchor_id, _ZERO) + value
            if in_primary:
                if anchor.id not in anchor_stamps:
                    anchor_stamps[anchor.id] = await _stamp_read_in(
                        session, readers, primary_currency, anchor
                    )
                stamp = await _stamp_read_in(
                    session, readers, primary_currency or stamped_in.get(anchor.id), counterpart
                )
                usable = (
                    anchor_stamps[anchor.id] is not None
                    and stamp is not None
                    and bool(_magnitude(counterpart))
                )
                primary_usable[anchor.id] = primary_usable.get(anchor.id, True) and usable
                if stamp is not None and usable:
                    in_primary_value[anchor.id] = in_primary_value.get(anchor.id, _ZERO) + (
                        amount * abs(stamp) / _magnitude(counterpart)
                    )

    fractions: dict[uuid.UUID, Decimal] = {}
    for tx_id, amount in taken.items():
        full = _magnitude(rows[tx_id])
        anchor_primary = anchor_stamps.get(tx_id)
        if in_primary and primary_usable.get(tx_id) and anchor_primary is not None and anchor_primary:
            amount, full = in_primary_value[tx_id], abs(anchor_primary)
        full *= counted[tx_id]
        if full:
            share = 1 - amount / full
            fractions[tx_id] = max(share, _ZERO) if clamp else share
    return fractions


async def excess_rows(
    session: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    direction: str,
    start: date,
    end: date,
    *,
    accounting_mode: str = "cash",
    primary_currency: Optional[str] = None,
    category_ids: Optional[set[uuid.UUID]] = None,
) -> set[uuid.UUID]:
    """The posted rows paid back more than in full whose excess counts in the
    "income" or "expense" total. `primary_currency` values both sides as the
    cards do: a row can have an excess there and none in its own currency."""
    wanted = "credit" if direction == "income" else "debit"
    return {
        part.transaction_id
        for part in await reimbursement_offset_parts(
            session, user_id, start, end,
            use_effective_date=accounting_mode == "accrual",
            primary_currency=primary_currency,
            workspace_id=workspace_id,
            end_inclusive=True,
        )
        if part.type == wanted
        and part.type != part.row_type
        and (category_ids is None or part.category_id in category_ids)
    }


async def tag_reimbursed_parts(
    session: AsyncSession,
    transactions: Iterable[Transaction],
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    direction: str,
    *,
    accounting_mode: str = "cash",
    primary_currency: Optional[str] = None,
    category_ids: Optional[set[uuid.UUID]] = None,
    selected_account_ids: Optional[list[uuid.UUID]] = None,
) -> None:
    """Fill `reimbursed_part` and `reimbursed_part_primary` on the rows of an
    "income" or "expense" list: what reimbursements take off each one in that
    total, so the rows add up to the card or budget the list opened from.

    Posted rows take the parts those totals take (`reimbursement_offset_parts`),
    pending and future ones the share their projections leave them. With
    `category_ids`, only what comes off those categories. A row listed for its
    excess (`excess_rows`) has it as its matched part, and
    `reimbursement_excess` set.
    """
    from app.services._query_filters import pnl_direction, reporting_date_value

    linked = {
        tx.id: tx
        for tx in transactions
        if tx.workspace_id == workspace_id and tx.reimbursement_role is not None
    }
    if not linked:
        return
    today = app_today()
    dates = {tx.id: reporting_date_value(tx, accounting_mode) for tx in linked.values()}
    posted = {
        tx.id: tx for tx in linked.values() if tx.status == "posted" and dates[tx.id] <= today
    }

    async def posted_parts(
        currency: Optional[str],
    ) -> tuple[dict[uuid.UUID, Decimal], dict[uuid.UUID, Decimal]]:
        """What comes off each row, and the excess of those listed for it."""
        off: dict[uuid.UUID, Decimal] = {}
        excess: dict[uuid.UUID, Decimal] = {}
        for part in await reimbursement_offset_parts(
            session, user_id, min(dates[i] for i in posted), max(dates[i] for i in posted),
            use_effective_date=accounting_mode == "accrual",
            primary_currency=currency,
            selected_account_ids=selected_account_ids,
            workspace_id=workspace_id,
            end_inclusive=True,
            extra_filters=(Transaction.id.in_(list(posted)),),
        ):
            if category_ids is not None and part.category_id not in category_ids:
                continue
            tx = posted[part.transaction_id]
            categories = {line.category_id: line.category for line in tx.category_lines or ()}
            own = pnl_direction(tx.type, categories.get(part.category_id, tx.category))
            if part.type == part.row_type:
                if own == direction:
                    off[tx.id] = off.get(tx.id, _ZERO) + part.amount
            elif part.type == ("credit" if direction == "income" else "debit"):
                excess[tx.id] = excess.get(tx.id, _ZERO) - part.amount
        return off, excess

    if posted:
        native_parts = await posted_parts(None)
        primary_parts = await posted_parts(primary_currency) if primary_currency else ({}, {})
        shown = await _stamps_in_viewer_currency(session, posted.values(), primary_currency)

        def worth(tx: Transaction, index: int) -> tuple[Decimal, Optional[Decimal]]:
            """The part in the row's currency and in primary. An allocation is
            in its counterpart's currency, so a stamped row reads its own
            currency back from the primary part, at the row's own rate.

            The parts are in the viewer's currency and `amount_primary` in
            its owner's (#269): the primary part goes back to the owner's,
            the currency of the row's other stamps, which the list converts
            with the row. Left unrounded, so the list's conversion lands on
            the viewer's cents again: BRL 20.01 is USD 4.002, not 4.00."""
            primary = primary_parts[index].get(tx.id)
            read = shown.get(tx.id)
            if primary is not None and tx.amount_primary and read:
                stamp = abs(Decimal(str(tx.amount_primary)))
                rate = _magnitude(tx) / abs(read)
                native = (primary * rate).quantize(_CENT, rounding=ROUND_HALF_UP)
                if abs(read) != stamp:
                    primary = primary * stamp / abs(read)
                return native, primary
            return native_parts[index].get(tx.id, _ZERO), primary

        for tx_id in native_parts[0].keys() | primary_parts[0].keys():
            tx = posted[tx_id]
            tx.reimbursed_part, tx.reimbursed_part_primary = worth(tx, 0)
        # The cards count in primary, so what exceeds there is what is listed.
        for tx_id in (primary_parts if primary_currency else native_parts)[1]:
            tx = posted[tx_id]
            # A credit paid back beyond itself is in its own total too, where
            # nothing is left of it: the excess takes its place.
            tx.reimbursed_part = tx.reimbursed_part_primary = None
            tx.matched_amount, tx.matched_amount_primary = worth(tx, 1)
            tx.reimbursement_excess = True

    ahead = [tx for tx in linked.values() if tx.id not in posted]
    fractions = await reimbursement_share_fractions(
        session, ahead, clamp=True, in_primary=True, primary_currency=primary_currency,
        selected_account_ids=selected_account_ids,
    )
    for tx in ahead:
        if tx.id not in fractions:
            continue
        taken = 1 - fractions[tx.id]
        part = tx.matched_amount if tx.matched_amount is not None else _magnitude(tx)
        tx.reimbursed_part = (part * taken).quantize(_CENT, rounding=ROUND_HALF_UP)
        in_primary = (
            tx.matched_amount_primary if tx.matched_amount is not None else tx.amount_primary
        )
        if in_primary is not None:
            tx.reimbursed_part_primary = (
                abs(Decimal(str(in_primary))) * taken
            ).quantize(_CENT, rounding=ROUND_HALF_UP)
