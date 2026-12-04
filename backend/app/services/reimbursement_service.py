"""Reimbursements and refunds: a part of one transaction paying back another.

The anchor is the original row, the counterpart a row in the other direction
that pays part of it back (friends paying back a dinner, a refund for
returned clothes). Both rows stay as the bank reports them; user-level P&L
counts only the net (see `reimbursement_netting`, ADR 0033).

This module is the only writer of `reimbursement_allocations`, and it keeps
these invariants:

- an anchor and its counterparts have opposite directions and share a
  workspace,
- a row is never both an anchor and a counterpart, so links do not chain,
- the allocations out of a counterpart add up to at most its amount (an
  anchor has no cap: being paid back more than in full is allowed),
- neither side is a row P&L already leaves out or nets another way
  (transfers, ignored rows, settlements, group splits, ...).
"""

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Literal, Optional

from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.currency import same_currency
from app.models.category import Category
from app.models.mortgage_payment_allocation import MORTGAGE_PRINCIPAL_SOURCE
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.schemas.reimbursement import (
    ReimbursementAllocationInput,
    ReimbursementAllocationRead,
    ReimbursementLinkedTransaction,
    TransactionReimbursementsRead,
)

_CENT = Decimal("0.01")
_ZERO = Decimal("0")
# How far either side of a row the picker suggests rows without a search.
SUGGESTION_DAYS = 30

# Rows that are bookkeeping rather than spending or earning.
_UNLINKABLE_SOURCES = frozenset({"opening_balance", "settlement", MORTGAGE_PRINCIPAL_SOURCE})


def _quantize(amount: Decimal) -> Decimal:
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _magnitude(tx: Transaction) -> Decimal:
    return abs(Decimal(str(tx.amount or 0)))


async def link_block_reason(session: AsyncSession, tx: Transaction) -> Optional[str]:
    """Why `tx` cannot take part in a reimbursement link, or None when it can."""
    if tx.transfer_pair_id is not None:
        return "A transfer cannot be linked as a reimbursement"
    if tx.is_ignored or tx.exclude_from_pnl:
        return "A transaction left out of reports cannot be linked as a reimbursement"
    if tx.source in _UNLINKABLE_SOURCES:
        return "This transaction cannot be linked as a reimbursement"
    if not _magnitude(tx):
        return "A transaction with no amount cannot be linked as a reimbursement"
    if tx.category_id is not None:
        category = await session.get(Category, tx.category_id)
        if category is not None and (category.is_ignored or category.treat_as_transfer):
            return "A transaction in an ignored or transfer category cannot be linked as a reimbursement"
    has_group_split = await session.scalar(
        select(TransactionSplit.id).where(TransactionSplit.transaction_id == tx.id).limit(1)
    )
    if has_group_split is not None:
        return "A transaction split among people cannot be linked as a reimbursement"
    return None


async def is_linked(session: AsyncSession, transaction_id: uuid.UUID) -> bool:
    """Whether the row is on either side of an allocation."""
    found = await session.scalar(
        select(ReimbursementAllocation.id)
        .where(
            or_(
                ReimbursementAllocation.anchor_id == transaction_id,
                ReimbursementAllocation.counterpart_id == transaction_id,
            )
        )
        .limit(1)
    )
    return found is not None


async def allocated_from(
    session: AsyncSession,
    counterpart_ids: Iterable[uuid.UUID],
    *,
    excluding_anchor_id: Optional[uuid.UUID] = None,
) -> dict[uuid.UUID, Decimal]:
    """The total allocated out of each counterpart, in its own currency."""
    ids = list(set(counterpart_ids))
    if not ids:
        return {}
    stmt = (
        select(ReimbursementAllocation.counterpart_id, func.sum(ReimbursementAllocation.amount))
        .where(ReimbursementAllocation.counterpart_id.in_(ids))
        .group_by(ReimbursementAllocation.counterpart_id)
    )
    if excluding_anchor_id is not None:
        stmt = stmt.where(ReimbursementAllocation.anchor_id != excluding_anchor_id)
    result = await session.execute(stmt)
    return {cid: Decimal(str(total or 0)) for cid, total in result.all()}


async def replace_allocations(
    session: AsyncSession,
    anchor: Transaction,
    allocations: list[ReimbursementAllocationInput],
) -> None:
    """Replace every allocation of `anchor` with `allocations`.

    An empty list unlinks the anchor. Raises ValueError when an invariant
    would break; nothing is written in that case.
    """
    if not allocations:
        await _clear_anchor(session, anchor.id)
        return

    reason = await link_block_reason(session, anchor)
    if reason:
        raise ValueError(reason)
    is_counterpart = await session.scalar(
        select(ReimbursementAllocation.id)
        .where(ReimbursementAllocation.counterpart_id == anchor.id)
        .limit(1)
    )
    if is_counterpart is not None:
        raise ValueError("A reimbursement cannot have reimbursements of its own")

    counterpart_ids = [item.counterpart_id for item in allocations]
    if len(set(counterpart_ids)) != len(counterpart_ids):
        raise ValueError("Each reimbursement can appear only once")
    if anchor.id in counterpart_ids:
        raise ValueError("A transaction cannot reimburse itself")

    # Locked in id order so two saves for different anchors take the same
    # counterpart one after the other: the second then reads the committed
    # total and fails the cap, instead of both passing it on a stale read.
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.id.in_(counterpart_ids),
            Transaction.workspace_id == anchor.workspace_id,
        )
        .order_by(Transaction.id)
        .with_for_update()
        # A counterpart this request already loaded keeps its old amount
        # otherwise, and the cap below must see the locked row's current one.
        .execution_options(populate_existing=True)
    )
    counterparts = {tx.id: tx for tx in result.scalars().all()}
    if len(counterparts) != len(counterpart_ids):
        raise ValueError("Transaction not found")

    counterpart_anchors = await session.execute(
        select(ReimbursementAllocation.anchor_id)
        .where(ReimbursementAllocation.anchor_id.in_(counterpart_ids))
        .limit(1)
    )
    if counterpart_anchors.first() is not None:
        raise ValueError("A transaction with reimbursements of its own cannot be a reimbursement")

    already = await allocated_from(session, counterpart_ids, excluding_anchor_id=anchor.id)
    resolved: list[tuple[uuid.UUID, Decimal]] = []
    for item in allocations:
        counterpart = counterparts[item.counterpart_id]
        if counterpart.type == anchor.type:
            raise ValueError("A reimbursement must go in the opposite direction")
        reason = await link_block_reason(session, counterpart)
        if reason:
            raise ValueError(reason)
        amount = _quantize(Decimal(str(item.amount)))
        if amount <= 0:
            raise ValueError("Each reimbursement amount must be positive")
        if already.get(counterpart.id, _ZERO) + amount > _magnitude(counterpart):
            raise ValueError("A reimbursement cannot be allocated beyond its amount")
        resolved.append((counterpart.id, amount))

    await _clear_anchor(session, anchor.id)
    for counterpart_id, amount in resolved:
        session.add(
            ReimbursementAllocation(
                workspace_id=anchor.workspace_id,
                anchor_id=anchor.id,
                counterpart_id=counterpart_id,
                amount=amount,
            )
        )
    await session.flush()


async def _clear_anchor(session: AsyncSession, anchor_id: uuid.UUID) -> None:
    await session.execute(
        delete(ReimbursementAllocation).where(ReimbursementAllocation.anchor_id == anchor_id)
    )
    await session.flush()


async def cap_counterpart_allocations(
    session: AsyncSession,
    tx: Transaction,
    *,
    old_currency: Optional[str] = None,
) -> None:
    """Re-cap allocations out of ``tx`` when settlement lowers its amount below
    what was allocated against the pending hold, or drop them when settlement
    changes ``tx``'s currency (ADR 0033, ADR 0058).

    When ``tx`` settles at 0.00, any allocation touching ``tx`` (anchor or
    counterpart) is removed because a zero-amount row cannot participate in a
    reimbursement link. When ``tx``'s currency changes, counterpart allocations
    are removed because ``ReimbursementAllocation.amount`` is denominated in the
    counterpart's currency and the old-currency figure cannot be reused in the
    new currency. Otherwise counterpart allocations are scaled down
    proportionally in whole cents, deleting any row that rounds to zero so
    ``amount > 0`` always holds.
    """
    cap = _quantize(_magnitude(tx))
    if cap <= _ZERO:
        allocations = list(
            (
                await session.execute(
                    select(ReimbursementAllocation)
                    .where(
                        or_(
                            ReimbursementAllocation.anchor_id == tx.id,
                            ReimbursementAllocation.counterpart_id == tx.id,
                        )
                    )
                    .order_by(ReimbursementAllocation.created_at, ReimbursementAllocation.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if allocations:
            for allocation in allocations:
                await session.delete(allocation)
            await session.flush()
        return

    allocations = list(
        (
            await session.execute(
                select(ReimbursementAllocation)
                .where(ReimbursementAllocation.counterpart_id == tx.id)
                .order_by(ReimbursementAllocation.created_at, ReimbursementAllocation.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not allocations:
        return
    if old_currency is not None and not same_currency(tx.currency, old_currency):
        for allocation in allocations:
            await session.delete(allocation)
        await session.flush()
        return
    weights = [Decimal(str(a.amount)).copy_abs() for a in allocations]
    if sum(weights, _ZERO) <= cap:
        return
    from app.services import category_line_service

    scaled = category_line_service._distribute(cap, weights, allow_zero=True)
    for allocation, amount in zip(allocations, scaled):
        if amount <= _ZERO:
            await session.delete(allocation)
        else:
            allocation.amount = amount
    await session.flush()


async def unlink_same_direction_allocations(
    session: AsyncSession,
    tx_ids: Iterable[uuid.UUID],
    *,
    skip_tx_ids: Iterable[uuid.UUID] = (),
) -> None:
    """Drop reimbursement allocations whose anchor and counterpart ended up
    with the same direction after settlement flipped one side without the other.

    Allocations touching any ID in ``skip_tx_ids`` (such as superseded holds
    queued for deferred transfer to a destination posting) are left intact so a
    following retry pass can validate them against their final destination.
    """
    ids = list(set(tx_ids))
    if not ids:
        return
    skip_ids = set(skip_tx_ids)
    await session.flush()
    allocations = list(
        (
            await session.execute(
                select(ReimbursementAllocation)
                .where(
                    or_(
                        ReimbursementAllocation.anchor_id.in_(ids),
                        ReimbursementAllocation.counterpart_id.in_(ids),
                    )
                )
                .order_by(ReimbursementAllocation.created_at, ReimbursementAllocation.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not allocations:
        return
    involved_ids = {a.anchor_id for a in allocations} | {a.counterpart_id for a in allocations}
    type_by_id = {
        row.id: row.type
        for row in (
            await session.execute(
                select(Transaction.id, Transaction.type).where(Transaction.id.in_(involved_ids))
            )
        ).all()
    }
    removed = False
    for allocation in allocations:
        if skip_ids and (
            allocation.anchor_id in skip_ids or allocation.counterpart_id in skip_ids
        ):
            continue
        anchor_type = type_by_id.get(allocation.anchor_id)
        counterpart_type = type_by_id.get(allocation.counterpart_id)
        if anchor_type is None or counterpart_type is None or anchor_type == counterpart_type:
            await session.delete(allocation)
            removed = True
    if removed:
        await session.flush()


async def cap_counterpart_allocations_for_ids(
    session: AsyncSession,
    tx_ids: Iterable[uuid.UUID],
) -> None:
    """Re-cap counterpart allocations for a batch of transactions once all
    same-direction settlement links have been removed."""
    ids = list(dict.fromkeys(tx_ids))
    if not ids:
        return
    rows = list(
        (
            await session.execute(
                select(Transaction)
                .where(Transaction.id.in_(ids))
                .order_by(Transaction.id)
            )
        )
        .scalars()
        .all()
    )
    for tx in rows:
        await cap_counterpart_allocations(session, tx)


@dataclass(frozen=True)
class TransferAllocationsResult:
    """Outcome of moving reimbursement links from a superseded hold to a posted row."""

    moved_counterpart: bool = False
    has_skipped: bool = False


async def transfer_allocations(
    session: AsyncSession,
    source: Transaction,
    target: Transaction,
    *,
    defer_cap: bool = False,
    defer_direction_check: Optional[bool] = None,
) -> TransferAllocationsResult:
    """Move eligible reimbursement allocations from ``source`` to ``target``
    when a late-linked pending hold reconciles into an already-posted row.

    Keeps every ADR 0033 invariant intact (no self-link, no duplicate pair, no
    chaining, opposite directions, and ``target`` must be linkable) and caps
    counterpart allocations against ``target``'s settled amount.

    When ``defer_cap`` is True (during a multi-row sync loop where another leg
    may still flip direction later in the same batch), capping is deferred to
    the caller so post-loop ``unlink_same_direction_allocations`` runs strictly
    before ``cap_counterpart_allocations_for_ids``. ``defer_direction_check``
    defaults to ``defer_cap``; post-loop retries pass ``defer_cap=True,
    defer_direction_check=False`` so direction validation runs immediately while
    batch capping still runs once at the end.
    """
    if defer_direction_check is None:
        defer_direction_check = defer_cap
    if source.id == target.id:
        return TransferAllocationsResult()
    source_allocs = list(
        (
            await session.execute(
                select(ReimbursementAllocation)
                .where(
                    or_(
                        ReimbursementAllocation.anchor_id == source.id,
                        ReimbursementAllocation.counterpart_id == source.id,
                    )
                )
                .order_by(ReimbursementAllocation.created_at, ReimbursementAllocation.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not source_allocs:
        return TransferAllocationsResult()
    if await link_block_reason(session, target) is not None:
        return TransferAllocationsResult(moved_counterpart=False, has_skipped=True)
    target_allocs = list(
        (
            await session.execute(
                select(ReimbursementAllocation)
                .where(
                    or_(
                        ReimbursementAllocation.anchor_id == target.id,
                        ReimbursementAllocation.counterpart_id == target.id,
                    )
                )
                .order_by(ReimbursementAllocation.created_at, ReimbursementAllocation.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    other_type_by_id: dict[uuid.UUID, str] = {}
    if not defer_direction_check:
        other_ids = {
            a.counterpart_id if a.anchor_id == source.id else a.anchor_id
            for a in source_allocs
        } | {
            a.counterpart_id if a.anchor_id == target.id else a.anchor_id
            for a in target_allocs
        }
        if other_ids:
            other_type_by_id = {
                row.id: row.type
                for row in (
                    await session.execute(
                        select(Transaction.id, Transaction.type).where(
                            Transaction.id.in_(other_ids)
                        )
                    )
                ).all()
            }
        valid_target_allocs: list[ReimbursementAllocation] = []
        for allocation in target_allocs:
            other_id = (
                allocation.counterpart_id
                if allocation.anchor_id == target.id
                else allocation.anchor_id
            )
            other_type = other_type_by_id.get(other_id)
            if other_type is None or other_type == target.type:
                await session.delete(allocation)
            else:
                valid_target_allocs.append(allocation)
        target_allocs = valid_target_allocs

    target_is_anchor = any(a.anchor_id == target.id for a in target_allocs)
    target_is_counterpart = any(a.counterpart_id == target.id for a in target_allocs)
    existing_pairs = {(a.anchor_id, a.counterpart_id) for a in target_allocs}
    currency_matches = same_currency(source.currency, target.currency)

    moved_counterpart = False
    has_skipped = False
    for allocation in source_allocs:
        if not defer_direction_check:
            other_id = (
                allocation.counterpart_id
                if allocation.anchor_id == source.id
                else allocation.anchor_id
            )
            other_type = other_type_by_id.get(other_id)
            if other_type is None or other_type == target.type:
                await session.delete(allocation)
                continue
        if allocation.anchor_id == source.id:
            if (
                allocation.counterpart_id == target.id
                or (target.id, allocation.counterpart_id) in existing_pairs
            ):
                continue
            if target_is_counterpart:
                has_skipped = True
                continue
            allocation.anchor_id = target.id
            existing_pairs.add((target.id, allocation.counterpart_id))
            target_is_anchor = True
        else:
            if not currency_matches:
                # `amount` is denominated in `source.currency` (ADR 0033); drop
                # it instead of reinterpreting it in `target.currency`.
                await session.delete(allocation)
                continue
            if (
                allocation.anchor_id == target.id
                or (allocation.anchor_id, target.id) in existing_pairs
            ):
                continue
            if target_is_anchor:
                has_skipped = True
                continue
            allocation.counterpart_id = target.id
            existing_pairs.add((allocation.anchor_id, target.id))
            target_is_counterpart = True
            moved_counterpart = True

    await session.flush()
    if moved_counterpart and not defer_cap:
        await cap_counterpart_allocations(session, target)
    return TransferAllocationsResult(
        moved_counterpart=moved_counterpart,
        has_skipped=has_skipped,
    )


async def check_edit(
    session: AsyncSession,
    tx: Transaction,
    *,
    new_amount: Optional[Decimal] = None,
    new_type: Optional[str] = None,
    adds_splits: bool = False,
) -> None:
    """Refuse a manual edit that would break the row's links.

    A sync is not refused (the bank's amount wins); reports scale an
    over-allocated counterpart down to fit instead.
    """
    flips = new_type is not None and new_type != tx.type
    if (flips or adds_splits) and await is_linked(session, tx.id):
        if flips:
            raise ValueError("Unlink the reimbursements before changing the direction")
        raise ValueError("Unlink the reimbursements before splitting among people")
    if new_amount is None:
        return
    total = (await allocated_from(session, [tx.id])).get(tx.id, _ZERO)
    if total > abs(Decimal(str(new_amount))):
        raise ValueError("The amount cannot be less than what is allocated out of it")


def _convert(amount: Decimal, source: Transaction, target: Transaction) -> Optional[Decimal]:
    """`amount`, in `source`'s currency, in `target`'s currency at the rates
    stored on the two rows, or None without one."""
    if source.currency.upper() == target.currency.upper():
        return amount
    source_full, target_full = _magnitude(source), _magnitude(target)
    if (
        source.amount_primary is None
        or target.amount_primary is None
        or not source_full
        or not target_full
    ):
        return None
    primary = amount * abs(Decimal(str(source.amount_primary))) / source_full
    target_primary = abs(Decimal(str(target.amount_primary)))
    if not target_primary:
        return None
    return primary * target_full / target_primary


def _linked(tx: Transaction, unallocated: Decimal) -> ReimbursementLinkedTransaction:
    return ReimbursementLinkedTransaction(
        id=tx.id,
        account_id=tx.account_id,
        description=tx.description,
        date=tx.date,
        amount=tx.amount,
        currency=tx.currency,
        type=tx.type,
        unallocated=unallocated,
    )


async def get_reimbursements(
    session: AsyncSession, tx: Transaction
) -> TransactionReimbursementsRead:
    """`tx`'s links from its own side, with what is left of each row."""
    result = await session.execute(
        select(ReimbursementAllocation)
        .where(
            ReimbursementAllocation.workspace_id == tx.workspace_id,
            or_(
                ReimbursementAllocation.anchor_id == tx.id,
                ReimbursementAllocation.counterpart_id == tx.id,
            ),
        )
        .order_by(ReimbursementAllocation.created_at, ReimbursementAllocation.id)
    )
    allocations = list(result.scalars().all())
    other_ids = {
        a.counterpart_id if a.anchor_id == tx.id else a.anchor_id for a in allocations
    }
    others: dict[uuid.UUID, Transaction] = {}
    if other_ids:
        rows = await session.execute(select(Transaction).where(Transaction.id.in_(other_ids)))
        others = {row.id: row for row in rows.scalars().all()}

    counterpart_ids = [a.counterpart_id for a in allocations if a.anchor_id == tx.id]
    totals = await allocated_from(session, [*counterpart_ids, tx.id])

    def remaining(row: Transaction) -> Decimal:
        return _magnitude(row) - totals.get(row.id, _ZERO)

    counterparts: list[ReimbursementAllocationRead] = []
    anchors: list[ReimbursementAllocationRead] = []
    paid_back: Optional[Decimal] = _ZERO
    for allocation in allocations:
        if allocation.anchor_id == tx.id:
            other = others[allocation.counterpart_id]
            counterparts.append(_read(allocation, _linked(other, remaining(other))))
            if paid_back is not None:
                converted = _convert(Decimal(str(allocation.amount)), other, tx)
                paid_back = None if converted is None else paid_back + converted
        else:
            other = others[allocation.anchor_id]
            anchors.append(_read(allocation, _linked(other, remaining(other))))

    own_remaining = remaining(tx)
    net_amount = None
    if counterparts and paid_back is not None:
        net_amount = _quantize(_magnitude(tx) - paid_back)
    return TransactionReimbursementsRead(
        transaction_id=tx.id,
        counterparts=counterparts,
        anchors=anchors,
        unallocated=own_remaining if anchors else _magnitude(tx),
        over_allocated=bool(anchors) and own_remaining < 0,
        net_amount=net_amount,
    )


def _read(
    allocation: ReimbursementAllocation, other: ReimbursementLinkedTransaction
) -> ReimbursementAllocationRead:
    return ReimbursementAllocationRead(
        id=allocation.id,
        anchor_id=allocation.anchor_id,
        counterpart_id=allocation.counterpart_id,
        amount=allocation.amount,
        created_at=allocation.created_at,
        transaction=other,
    )


async def find_candidates(
    session: AsyncSession,
    tx: Transaction,
    *,
    looking_for: Literal["counterparts", "anchors"],
    search: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    limit: int = 20,
) -> list[ReimbursementLinkedTransaction]:
    """Rows that could be linked to `tx`, nearest in date first.

    `counterparts` are rows that could pay `tx` back, `anchors` rows `tx`
    could pay back. Either way they go in the other direction, sit in the
    same workspace, pass `link_block_reason` and are not already on the side
    that would make a chain. A counterpart with nothing left to allocate is
    left out, unless it is already linked to `tx`. Without a search or a
    date range the window is `SUGGESTION_DAYS` around `tx`.
    """
    from app.models.payee import Payee

    if search is None and from_date is None and to_date is None:
        from_date = tx.date - timedelta(days=SUGGESTION_DAYS)
        to_date = tx.date + timedelta(days=SUGGESTION_DAYS)

    is_anchor = exists().where(ReimbursementAllocation.anchor_id == Transaction.id)
    is_counterpart = exists().where(ReimbursementAllocation.counterpart_id == Transaction.id)
    blocked_category = exists().where(
        Category.id == Transaction.category_id,
        or_(Category.is_ignored.is_(True), Category.treat_as_transfer.is_(True)),
    )
    stmt = (
        select(Transaction)
        .outerjoin(Payee, Transaction.payee_id == Payee.id)
        .where(
            Transaction.workspace_id == tx.workspace_id,
            Transaction.id != tx.id,
            Transaction.type != tx.type,
            Transaction.transfer_pair_id.is_(None),
            Transaction.is_ignored.is_(False),
            Transaction.exclude_from_pnl.is_(False),
            Transaction.source.not_in(_UNLINKABLE_SOURCES),
            Transaction.amount != 0,
            ~blocked_category,
            ~exists().where(TransactionSplit.transaction_id == Transaction.id),
            ~(is_counterpart if looking_for == "anchors" else is_anchor),
        )
    )
    if from_date is not None:
        stmt = stmt.where(Transaction.date >= from_date)
    if to_date is not None:
        stmt = stmt.where(Transaction.date <= to_date)
    if search:
        term = f"%{search}%"
        stmt = stmt.where(
            or_(
                Transaction.description.ilike(term),
                Transaction.payee.ilike(term),
                Transaction.notes.ilike(term),
                Payee.name.ilike(term),
            )
        )
    if looking_for == "counterparts":
        # A counterpart with nothing left drops out in SQL, before the limit,
        # unless this anchor already has it. Otherwise the nearest rows could
        # all be used up and crowd out ones that can still be linked.
        paid = aliased(Transaction)
        used_up = (
            select(ReimbursementAllocation.counterpart_id)
            .join(paid, paid.id == ReimbursementAllocation.counterpart_id)
            .group_by(ReimbursementAllocation.counterpart_id, paid.amount)
            .having(func.sum(ReimbursementAllocation.amount) >= func.abs(paid.amount))
        )
        linked_here = select(ReimbursementAllocation.counterpart_id).where(
            ReimbursementAllocation.anchor_id == tx.id
        )
        stmt = stmt.where(or_(Transaction.id.not_in(used_up), Transaction.id.in_(linked_here)))

    # Nearest first without a date-difference expression, which SQLite and
    # PostgreSQL spell differently: the `limit` nearest on each side of the
    # row hold the `limit` nearest overall.
    later = stmt.where(Transaction.date >= tx.date).order_by(Transaction.date, Transaction.id).limit(limit)
    earlier = stmt.where(Transaction.date < tx.date).order_by(Transaction.date.desc(), Transaction.id).limit(limit)
    rows = sorted(
        [*(await session.execute(later)).scalars(), *(await session.execute(earlier)).scalars()],
        key=lambda row: (abs((row.date - tx.date).days), str(row.id)),
    )[:limit]
    totals = await allocated_from(session, [row.id for row in rows])
    return [
        _linked(row, _magnitude(row) - totals.get(row.id, _ZERO) if looking_for == "counterparts" else _magnitude(row))
        for row in rows
    ]


async def annotate(session: AsyncSession, transactions: Iterable[Transaction]) -> None:
    """Fill each row's `reimbursement_*` fields for a list, in two queries."""
    rows = {tx.id: tx for tx in transactions}
    if not rows:
        return
    result = await session.execute(
        select(ReimbursementAllocation).where(
            or_(
                ReimbursementAllocation.anchor_id.in_(list(rows)),
                ReimbursementAllocation.counterpart_id.in_(list(rows)),
            )
        )
    )
    allocations = list(result.scalars().all())
    if not allocations:
        return
    payers = {a.counterpart_id for a in allocations if a.anchor_id in rows} - set(rows)
    every = dict(rows)
    if payers:
        loaded = await session.execute(select(Transaction).where(Transaction.id.in_(payers)))
        every.update({tx.id: tx for tx in loaded.scalars().all()})

    paid_back: dict[uuid.UUID, Optional[Decimal]] = {}
    allocated: dict[uuid.UUID, Decimal] = {}
    for allocation in allocations:
        amount = Decimal(str(allocation.amount))
        if allocation.counterpart_id in rows:
            allocated[allocation.counterpart_id] = (
                allocated.get(allocation.counterpart_id, _ZERO) + amount
            )
        if allocation.anchor_id in rows:
            so_far = paid_back.get(allocation.anchor_id, _ZERO)
            converted = _convert(amount, every[allocation.counterpart_id], rows[allocation.anchor_id])
            paid_back[allocation.anchor_id] = (
                None if so_far is None or converted is None else so_far + converted
            )

    for tx_id, total in paid_back.items():
        tx = rows[tx_id]
        tx.reimbursement_role = "anchor"
        tx.reimbursement_net = None if total is None else _quantize(_magnitude(tx) - total)
    for tx_id, total in allocated.items():
        tx = rows[tx_id]
        tx.reimbursement_role = "counterpart"
        tx.reimbursement_unallocated = _magnitude(tx) - total
