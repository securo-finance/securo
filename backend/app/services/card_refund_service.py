"""Card refunds the bank names: tie them to the purchase they return.

A card credit the provider calls a refund (``card_credit_kind == "refund"``,
ADR 0083) is money back on an earlier purchase, not income. When a sync
brings one in and the same card has exactly one earlier purchase of the
same amount, still free, the refund is linked to it as a reimbursement
(ADR 0033), so reports count only the net. Among several purchases of that
amount, the one from the same merchant wins; a tie the merchant does not
settle, a partial refund, or a refund already linked is left for the
person. The refund's category is never touched.
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import CARD_REFUND, Transaction
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services import reimbursement_service

#: How far back a refund looks for the purchase it returns.
LOOKBACK_DAYS = 180

# "STORE*NAME 2/5" is the same merchant as "STORE*NAME".
_INSTALMENT = re.compile(r"\s+\d{1,2}\s*/\s*\d{1,2}\s*$")


def _merchant(description: Optional[str]) -> str:
    return _INSTALMENT.sub("", (description or "").strip()).casefold()


async def link_card_refunds(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    candidate_ids: list[uuid.UUID],
) -> int:
    """Link the bank-named card refunds among ``candidate_ids`` to their purchase.

    Returns the number of refunds linked to a purchase.
    """
    if not candidate_ids:
        return 0
    in_allocation = exists().where(
        (ReimbursementAllocation.anchor_id == Transaction.id)
        | (ReimbursementAllocation.counterpart_id == Transaction.id)
    )
    refunds = (
        await session.scalars(
            select(Transaction)
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.id.in_(candidate_ids),
                Transaction.type == "credit",
                Transaction.card_credit_kind == CARD_REFUND,
                Transaction.is_ignored.is_(False),
                Transaction.transfer_pair_id.is_(None),
                Account.type == "credit_card",
                ~in_allocation,
            )
            .order_by(Transaction.date, Transaction.id)
        )
    ).all()

    linked = 0
    for refund in refunds:
        purchases = list(
            (
                await session.scalars(
                    select(Transaction).where(
                        Transaction.workspace_id == workspace_id,
                        Transaction.account_id == refund.account_id,
                        Transaction.type == "debit",
                        Transaction.is_ignored.is_(False),
                        Transaction.transfer_pair_id.is_(None),
                        Transaction.date <= refund.date,
                        Transaction.date >= refund.date - timedelta(days=LOOKBACK_DAYS),
                        ~in_allocation,
                    )
                )
            ).all()
        )
        merchant = _merchant(refund.description)
        same_amount = [p for p in purchases if Decimal(p.amount) == Decimal(refund.amount)]
        if len(same_amount) > 1:
            same_amount = [p for p in same_amount if _merchant(p.description) == merchant]
        if len(same_amount) == 1 and await _link(session, same_amount[0], refund):
            linked += 1
    await session.flush()
    return linked


async def _link(session: AsyncSession, anchor: Transaction, refund: Transaction) -> bool:
    """Link ``refund`` in full to ``anchor``, or nothing when a rule refuses."""
    if await reimbursement_service.link_block_reason(session, anchor):
        return False
    if await reimbursement_service.link_block_reason(session, refund):
        return False
    try:
        await reimbursement_service.replace_allocations(
            session,
            anchor,
            [ReimbursementAllocationInput(counterpart_id=refund.id, amount=Decimal(refund.amount))],
        )
    except ValueError:
        return False
    return True
