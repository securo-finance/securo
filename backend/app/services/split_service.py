"""Materializing transaction splits.

Splits are always written as integer-cent amounts (Numeric(15,2)) in the
transaction's currency. Equal/percent inputs are materialized at write
time and the rounding residual is assigned to the last share(s) so the sum
matches the parent amount exactly.
"""

import uuid
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Optional, cast

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.schemas.transaction_split import (
    ShareType,
    TransactionSplitInput,
    TransactionSplitsInput,
)
from app.services.group_service import _visible_predicate

_CENT = Decimal("0.01")


def _quantize(amount: Decimal) -> Decimal:
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _materialize(
    total: Decimal, payload: TransactionSplitsInput
) -> list[tuple[uuid.UUID, Decimal, Optional[Decimal]]]:
    """Resolve splits into [(member_id, share_amount, share_pct?)] tuples.

    `total` is treated as a positive value — the sign of a transaction
    (debit/credit) is independent of how it's distributed.
    """
    total = _quantize(Decimal(str(total)).copy_abs())
    n = len(payload.splits)
    if n == 0:
        raise ValueError("At least one split is required")

    if payload.share_type == "equal":
        per = (total / n).quantize(_CENT, rounding=ROUND_DOWN)
        # The last shares take the leftover cents, one each, so the sum is
        # exact and no two shares differ by more than a cent.
        extra = int((total - per * n) / _CENT)
        return [
            (s.group_member_id, per + _CENT if i >= n - extra else per, None)
            for i, s in enumerate(payload.splits)
        ]

    if payload.share_type == "exact":
        out: list[tuple[uuid.UUID, Decimal, Optional[Decimal]]] = []
        for s in payload.splits:
            if s.share_amount is None:
                raise ValueError("share_amount is required for share_type='exact'")
            out.append((s.group_member_id, _quantize(s.share_amount), None))
        if sum((a for _, a, _ in out), Decimal("0")) != total:
            raise ValueError("Split amounts must sum to the transaction amount")
        return out

    if payload.share_type == "percent":
        for s in payload.splits:
            if s.share_pct is None:
                raise ValueError("share_pct is required for share_type='percent'")
        pct_sum = sum((s.share_pct or Decimal("0") for s in payload.splits), Decimal("0"))
        if pct_sum != Decimal("100"):
            raise ValueError("Split percentages must sum to 100")

        amounts: list[Decimal] = []
        for i, s in enumerate(payload.splits):
            allotted = sum(amounts, Decimal("0"))
            if i == n - 1:
                # Last share: residual so the sum is exact.
                amounts.append(total - allotted)
            else:
                # Shares rounded up on a few cents can't take more than is
                # left, so the residual never goes negative.
                share = _quantize(total * (s.share_pct or Decimal("0")) / Decimal("100"))
                amounts.append(min(share, total - allotted))
        return [(s.group_member_id, amounts[i], s.share_pct) for i, s in enumerate(payload.splits)]

    raise ValueError(f"Unknown share_type: {payload.share_type}")


async def _validate_members(
    session: AsyncSession,
    member_ids: list[uuid.UUID],
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> uuid.UUID:
    """Ensure all members belong to a single group VISIBLE to `user_id`
    (owner OR linked member). Returns that group's id."""
    # A group is visible if the user owns it or is linked as a member.
    linked_group_ids = (
        select(GroupMember.group_id).where(GroupMember.linked_user_id == user_id).distinct()
    )
    result = await session.execute(
        select(GroupMember, Group)
        .join(Group, GroupMember.group_id == Group.id)
        .where(
            GroupMember.id.in_(member_ids),
            # Same rule the group read paths use: the group lives in this
            # workspace, or the user is linked to it from another one.
            _visible_predicate(workspace_id, user_id),
            or_(Group.user_id == user_id, Group.id.in_(linked_group_ids)),
        )
    )
    rows = result.all()
    if len(rows) != len(set(member_ids)):
        raise ValueError("One or more split members not found")
    group_ids = {g.id for _, g in rows}
    if len(group_ids) != 1:
        raise ValueError("All splits must reference members of the same group")
    return group_ids.pop()


async def replace_splits(
    session: AsyncSession,
    transaction: Transaction,
    payload: Optional[TransactionSplitsInput],
    user_id: uuid.UUID,
) -> None:
    """Replace any existing splits on `transaction` with the given payload.

    Pass `payload=None` to leave splits untouched. Pass an empty
    `TransactionSplitsInput(splits=[])`-equivalent (handled upstream) to
    clear them.
    """
    if payload is None:
        return

    # Always start by clearing existing splits — replace semantics keep
    # the create/update paths trivially consistent.
    await session.execute(
        delete(TransactionSplit).where(TransactionSplit.transaction_id == transaction.id)
    )

    if not payload.splits:
        return

    if transaction.has_category_lines:
        raise ValueError(
            "Undo the split across categories before splitting among people"
        )

    member_ids = [s.group_member_id for s in payload.splits]
    if len(set(member_ids)) != len(member_ids):
        raise ValueError("Each member can appear at most once per transaction")

    await _validate_members(session, member_ids, user_id, transaction.workspace_id)

    for member_id, share_amount, share_pct in _materialize(transaction.amount, payload):
        session.add(
            TransactionSplit(
                transaction_id=transaction.id,
                group_member_id=member_id,
                share_amount=share_amount,
                share_type=payload.share_type,
                share_pct=share_pct,
            )
        )


async def _shares_for_amount(
    session: AsyncSession, transaction: Transaction, amount: Decimal
) -> list[tuple[TransactionSplit, Decimal]]:
    """Each stored people split of `transaction` with its share of `amount`,
    by the split's own rule. Raises ValueError when typed (exact) shares
    don't add up to `amount`."""
    splits = (
        await session.execute(
            select(TransactionSplit)
            .where(TransactionSplit.transaction_id == transaction.id)
            .order_by(TransactionSplit.created_at, TransactionSplit.id)
        )
    ).scalars().all()
    if not splits:
        return []
    share_type = cast(ShareType, splits[0].share_type)
    pcts = [s.share_pct for s in splits]
    if share_type == "percent" and all(p is not None for p in pcts[:-1]):
        # The column keeps two decimals, so 33.333/33.333/33.334 comes back
        # as 33.33 each. Those percentages added up to 100 when they were
        # sent: the last one takes what the rounding lost.
        pcts[-1] = Decimal("100") - sum((p or Decimal("0") for p in pcts[:-1]), Decimal("0"))
    payload = TransactionSplitsInput(
        share_type=share_type,
        splits=[
            TransactionSplitInput(
                group_member_id=s.group_member_id,
                share_amount=s.share_amount,
                share_pct=pct,
            )
            for s, pct in zip(splits, pcts)
        ],
    )
    return [(split, share) for split, (_, share, _) in zip(splits, _materialize(amount, payload))]


async def check_amount(session: AsyncSession, transaction: Transaction, amount: Decimal) -> None:
    """Refuse a new amount the row's typed shares no longer add up to, before
    an edit writes anything."""
    await _shares_for_amount(session, transaction, amount)


async def follow_amount(session: AsyncSession, transaction: Transaction) -> None:
    """Divide a row's people splits again after its amount changed and the
    edit sent no splits of its own.

    Equal and percent shares are worked out again from the new amount, with
    the same members and percentages. Typed (exact) shares can't be guessed:
    `check_amount` refuses an amount they no longer add up to.
    """
    for split, share in await _shares_for_amount(session, transaction, transaction.amount):
        split.share_amount = share
