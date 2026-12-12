"""Card refunds the bank names: tie them to the purchase they return.

A card credit the provider calls a refund (``card_credit_kind == "refund"``,
ADR 0083) is money back on an earlier purchase, not income. When a sync
brings one in, the refund is linked as a reimbursement (ADR 0033) to the
purchase it returns, so reports count only the net. The purchase has to be
certain, because a wrong link moves money to another category and month: an
earlier purchase on the same account, still free, of the same amount and
currency, from the same merchant, and not known to be from another card of
the account. Two such purchases, a partial refund, or a refund already
linked are left for the person. The refund's category is never touched.
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal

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


def _merchant(tx: Transaction) -> str:
    """The merchant as the bank wrote it: a person or a rule may have renamed
    one of the two rows."""
    text = tx.original_description or tx.description or ""
    return _INSTALMENT.sub("", text.strip()).casefold()


def _returns(refund: Transaction, purchase: Transaction) -> bool:
    """Whether ``refund`` gives back exactly ``purchase``, as far as the bank says."""
    merchant = _merchant(refund)
    endings = (refund.card_masked_number, purchase.card_masked_number)
    return (
        bool(merchant)
        and _merchant(purchase) == merchant
        and purchase.account_id == refund.account_id
        and purchase.currency == refund.currency
        and Decimal(purchase.amount) == Decimal(refund.amount)
        # One account can hold several cards. An ending the bank left out
        # says nothing.
        and (None in endings or endings[0] == endings[1])
    )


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
        matches = [p for p in purchases if _returns(refund, p)]
        if len(matches) == 1 and await _link(session, matches[0], refund):
            linked += 1
    await session.flush()
    return linked


async def _link(session: AsyncSession, anchor: Transaction, refund: Transaction) -> bool:
    """Link ``refund`` in full to ``anchor``, or nothing when a rule refuses."""
    # A person can save a link on this purchase while the sync runs. Their
    # insert holds a key lock on the row, so this waits for it to commit and
    # the check below then sees it, instead of replacing it.
    locked = await session.scalar(
        select(Transaction)
        .where(Transaction.id == anchor.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # Deleted, moved to another account or edited meanwhile.
    if locked is None or not _returns(refund, locked):
        return False
    if await reimbursement_service.is_linked(session, anchor.id):
        return False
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
