"""Answering the splits a refresh suggested (ADR 0103).

Listing works out, for each pending suggestion, what the holding would show
with the split; nothing is stored. Accepting records an ordinary split in the
ledger through ``asset_transaction_service.add_transaction``, so every rule
that guards a hand-recorded split applies to it too.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.schemas.asset import AssetRead, AssetTransactionCreate
from app.schemas.asset_split_suggestion import AssetSplitSuggestionAccept, AssetSplitSuggestionRead
from app.services import asset_split_detection, asset_transaction_service

ALREADY_ANSWERED = "This split suggestion was already answered."


class AlreadyAnswered(Exception):
    """The suggestion was accepted or dismissed since the caller read it."""


def _figures(ledger: list[AssetTransaction], suggestion: AssetSplitSuggestion) -> dict[str, Optional[float]]:
    """Units and average price without and with the split, nothing stored."""
    split = AssetTransaction(
        kind="split",
        quantity=Decimal("0"),
        price=Decimal("0"),
        fee=Decimal("0"),
        date=suggestion.date,
        old_units=suggestion.old_units,
        new_units=suggestion.new_units,
        legacy_quantity_precision=False,
        created_at=datetime.now(timezone.utc),
    )
    before = asset_transaction_service._recompute(ledger)
    after = asset_transaction_service._recompute([*ledger, split])

    def number(value: Optional[Decimal]) -> Optional[float]:
        return None if value is None else float(value)

    return {
        "units_before": number(before["units"]),
        "units_after": number(after["units"]),
        "average_price_before": number(before["average_price"]),
        "average_price_after": number(after["average_price"]),
    }


async def list_pending(session: AsyncSession, workspace_id: uuid.UUID) -> list[AssetSplitSuggestionRead]:
    """The workspace's pending suggestions whose holding still takes splits,
    still has the ticker the jump was seen on and still held units then."""
    rows = (
        await session.execute(
            select(AssetSplitSuggestion)
            .join(Asset, Asset.id == AssetSplitSuggestion.asset_id)
            .where(
                AssetSplitSuggestion.workspace_id == workspace_id,
                AssetSplitSuggestion.status == "pending",
                Asset.workspace_id == workspace_id,
                Asset.ticker == AssetSplitSuggestion.ticker,
                Asset.valuation_method == "market_price",
                Asset.connection_id.is_(None),
            )
            .order_by(AssetSplitSuggestion.date.desc(), AssetSplitSuggestion.id)
        )
    ).scalars().all()
    ledgers: dict[uuid.UUID, list[AssetTransaction]] = {}
    if rows:
        txs = await session.execute(
            select(AssetTransaction).where(AssetTransaction.asset_id.in_({row.asset_id for row in rows}))
        )
        for tx in txs.scalars():
            ledgers.setdefault(tx.asset_id, []).append(tx)
    return [
        AssetSplitSuggestionRead(
            id=row.id,
            asset_id=row.asset_id,
            date=row.date,
            old_units=row.old_units,
            new_units=row.new_units,
            source=row.source,
            price_before=float(row.price_before),
            price_after=float(row.price_after),
            **_figures(ledgers.get(row.asset_id, []), row),
        )
        for row in rows
        if not asset_transaction_service.nothing_held_before(ledgers.get(row.asset_id, []), row.date)
    ]


async def _get(
    session: AsyncSession, workspace_id: uuid.UUID, suggestion_id: uuid.UUID, *, lock: bool = False
) -> AssetSplitSuggestion:
    statement = select(AssetSplitSuggestion).where(
        AssetSplitSuggestion.id == suggestion_id, AssetSplitSuggestion.workspace_id == workspace_id
    )
    if lock:
        # The row as stored now, once the lock is ours.
        statement = statement.with_for_update().execution_options(populate_existing=True)
    suggestion = (await session.execute(statement)).scalar_one_or_none()
    if suggestion is None:
        raise LookupError("Split suggestion not found")
    return suggestion


async def accept(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    data: AssetSplitSuggestionAccept,
) -> AssetRead:
    """Record the split, as suggested or as edited, and mark it accepted.

    Raises ``LookupError`` for a suggestion that is not this workspace's or
    whose holding changed ticker, ``AlreadyAnswered`` when it is not pending
    any more, and whatever ``add_transaction`` refuses (an HTTPException).
    """
    suggestion = await _get(session, workspace_id, suggestion_id)
    # The holding first, then the suggestion: the order a refresh locks them in.
    asset = await asset_transaction_service._lock_asset(session, suggestion.asset_id, workspace_id)
    suggestion = await _get(session, workspace_id, suggestion_id, lock=True)
    if asset is None or asset.ticker != suggestion.ticker:
        raise LookupError("Split suggestion not found")
    if suggestion.status != "pending":
        raise AlreadyAnswered(ALREADY_ANSWERED)

    asset_split_detection.mark_accepted(suggestion)
    split_on = data.date or suggestion.date
    old_units = data.old_units or suggestion.old_units
    new_units = data.new_units or suggestion.new_units
    split = AssetTransactionCreate(kind="split", date=split_on, old_units=old_units, new_units=new_units)
    try:
        # A ratio out of range is refused by add_transaction, right after.
        if asset_transaction_service.split_ratio_in_range(old_units, new_units):
            await asset_split_detection.rescale_old_prices(
                session, asset, suggestion, split_on, Decimal(new_units) / Decimal(old_units)
            )
        read = await asset_transaction_service.add_transaction(
            session, asset.id, workspace_id, split, answers=suggestion
        )
    except Exception:
        # A rule refused the split: nothing was recorded, so it stays pending.
        await session.rollback()
        raise
    if read is None:
        raise LookupError("Split suggestion not found")
    return read


async def dismiss(session: AsyncSession, workspace_id: uuid.UUID, suggestion_id: uuid.UUID) -> None:
    """Dismiss it for good: the same jump is not suggested again. Dismissing
    twice is fine; an accepted one raises ``AlreadyAnswered``."""
    suggestion = await _get(session, workspace_id, suggestion_id)
    # The holding first, as in `accept`: a refresh holds it from reading the
    # suggestion to withdrawing it, and would delete one dismissed meanwhile.
    await asset_transaction_service._lock_asset(session, suggestion.asset_id, workspace_id)
    suggestion = await _get(session, workspace_id, suggestion_id, lock=True)
    if suggestion.status == "dismissed":
        return
    if suggestion.status != "pending":
        raise AlreadyAnswered(ALREADY_ANSWERED)
    suggestion.status = "dismissed"
    suggestion.resolved_at = datetime.now(timezone.utc)
    await session.commit()
