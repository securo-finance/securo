import uuid
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import ASSET_PRICE_DECIMALS, Asset
from app.models.asset_class import AssetClass
from app.models.asset_value import AssetValue
from app.models.workspace import Workspace
from app.schemas.asset_class import (
    AssetClassAllocationRead,
    AssetClassCreate,
    AssetClassRead,
    AssetClassUpdate,
)
from app.services.asset_service import held_on
from app.services.fx_rate_service import convert_or_none
from app.services.ordering import place_in_order

_CENT = Decimal("0.01")


async def ensure_class_in_workspace(
    session: AsyncSession, class_id: Optional[uuid.UUID], workspace_id: uuid.UUID
) -> None:
    if class_id is None:
        return
    asset_class = await session.get(AssetClass, class_id)
    if asset_class is None or asset_class.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Asset class not found"
        )


async def _validate_total(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    target: Optional[Decimal],
    exclude_id: Optional[uuid.UUID] = None,
) -> None:
    if target is None:
        return
    query = select(func.coalesce(func.sum(AssetClass.target_percentage), 0)).where(
        AssetClass.workspace_id == workspace_id
    )
    if exclude_id is not None:
        query = query.where(AssetClass.id != exclude_id)
    current = Decimal((await session.scalar(query)) or 0)
    if current + target > Decimal("100"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Asset class targets cannot exceed 100%",
        )


def _to_read(
    asset_class: AssetClass,
    count: int,
    value: Decimal,
    total: Decimal,
) -> AssetClassRead:
    actual = (value / total * 100) if total > 0 else Decimal("0")
    return AssetClassRead(
        id=asset_class.id,
        user_id=asset_class.user_id,
        name=asset_class.name,
        icon=asset_class.icon,
        color=asset_class.color,
        target_percentage=asset_class.target_percentage,
        position=asset_class.position,
        source=asset_class.source,
        asset_count=count,
        current_value_primary=float(value.quantize(_CENT)),
        actual_percentage=float(actual.quantize(_CENT)),
    )


async def _latest_value(session: AsyncSession, asset: Asset) -> Decimal:
    amount = await session.scalar(
        select(AssetValue.amount)
        .where(AssetValue.asset_id == asset.id, AssetValue.date <= app_today())
        .order_by(AssetValue.date.desc(), AssetValue.id.desc())
        .limit(1)
    )
    if amount is not None:
        return Decimal(amount)
    return Decimal(asset.purchase_price or 0)


async def get_classes(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    primary_currency: str,
) -> AssetClassAllocationRead:
    result = await session.execute(
        select(AssetClass)
        .where(AssetClass.workspace_id == workspace_id)
        .order_by(AssetClass.position, AssetClass.name, AssetClass.id)
    )
    classes = list(result.scalars().all())
    assets = list(
        (
            await session.execute(
                select(Asset).where(
                    Asset.workspace_id == workspace_id,
                    Asset.is_archived == False,
                    held_on(),
                )
            )
        )
        .scalars()
        .all()
    )
    counts: dict[uuid.UUID, int] = {}
    values: dict[uuid.UUID, Decimal] = {}
    unclassified = Decimal("0")
    total = Decimal("0")
    for asset in assets:
        amount = await _latest_value(session, asset)
        if asset.currency != primary_currency:
            converted, _ = await convert_or_none(
                session,
                amount,
                asset.currency,
                primary_currency,
                decimals=ASSET_PRICE_DECIMALS,
            )
            if converted is None:
                continue
            amount = converted
        total += amount
        if not asset.asset_class_id:
            unclassified += amount
            continue
        counts[asset.asset_class_id] = counts.get(asset.asset_class_id, 0) + 1
        values[asset.asset_class_id] = (
            values.get(asset.asset_class_id, Decimal("0")) + amount
        )
    return AssetClassAllocationRead(
        classes=[
            _to_read(item, counts.get(item.id, 0), values.get(item.id, Decimal("0")), total)
            for item in classes
        ],
        total_value_primary=float(total.quantize(_CENT)),
        unclassified_value_primary=float(unclassified.quantize(_CENT)),
        unclassified_percentage=float(
            ((unclassified / total * 100) if total > 0 else Decimal("0")).quantize(_CENT)
        ),
    )


async def create_class(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetClassCreate,
) -> AssetClassRead:
    # Target totals span rows, so two concurrent creates must validate against
    # the same workspace order. The workspace row is the stable lock parent.
    await session.scalar(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
    )
    await _validate_total(session, workspace_id, data.target_percentage)
    next_position = int(
        (
            await session.scalar(
                select(func.coalesce(func.max(AssetClass.position), -1) + 1).where(
                    AssetClass.workspace_id == workspace_id
                )
            )
        )
        or 0
    )
    item = AssetClass(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        icon=data.icon,
        color=data.color,
        target_percentage=data.target_percentage,
        position=next_position,
    )
    session.add(item)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An asset class with that name already exists",
        ) from exc
    await session.refresh(item)
    return _to_read(item, 0, Decimal("0"), Decimal("0"))


async def update_class(
    session: AsyncSession,
    class_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AssetClassUpdate,
    primary_currency: str,
) -> Optional[AssetClassRead]:
    item = await session.get(AssetClass, class_id)
    if item is None or item.workspace_id != workspace_id:
        return None
    changes = data.model_dump(exclude_unset=True)
    if "target_percentage" in changes:
        await session.scalar(
            select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
        )
        await _validate_total(
            session, workspace_id, changes["target_percentage"], exclude_id=item.id
        )
    for key, value in changes.items():
        setattr(item, key, value)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An asset class with that name already exists",
        ) from exc
    allocation = await get_classes(session, workspace_id, primary_currency)
    return next(
        (row for row in allocation.classes if row.id == item.id),
        None,
    )


async def delete_class(
    session: AsyncSession, class_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    item = await session.get(AssetClass, class_id)
    if item is None or item.workspace_id != workspace_id:
        return False
    await session.execute(
        update(Asset)
        .where(
            Asset.workspace_id == workspace_id,
            Asset.asset_class_id == class_id,
        )
        .values(asset_class_id=None, asset_class_source=None)
    )
    await session.delete(item)
    await session.commit()
    return True


async def reorder_classes(
    session: AsyncSession, workspace_id: uuid.UUID, class_ids: list[uuid.UUID]
) -> bool:
    rows = list(
        (
            await session.execute(
                select(AssetClass).where(AssetClass.workspace_id == workspace_id)
            )
        )
        .scalars()
        .all()
    )
    ordered = place_in_order(rows, class_ids)
    if ordered is None or {item.id for item in rows} != set(class_ids):
        return False
    for position, item in enumerate(ordered):
        item.position = position
    await session.commit()
    return True
