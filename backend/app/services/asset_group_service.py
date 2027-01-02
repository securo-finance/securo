import uuid
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.asset import ASSET_PRICE_DECIMALS, Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue, reported_values
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.schemas.asset_group import AssetGroupCreate, AssetGroupRead, AssetGroupUpdate
from app.services.fx_rate_service import convert_or_none
from app.services.ordering import place_in_order


async def ensure_group_in_workspace(
    session: AsyncSession, group_id: Optional[uuid.UUID], workspace_id: uuid.UUID
) -> None:
    """Reject a wallet outside the workspace, while allowing ungrouped assets."""
    if group_id is None:
        return
    group = await session.get(AssetGroup, group_id)
    if group is None or group.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")


async def _latest_value_amount(session: AsyncSession, asset_id: uuid.UUID) -> Optional[Decimal]:
    """Return the AssetValue.amount the asset is worth today, or None.

    A valuation dated after today has not happened yet: left out, as the
    asset list and the dashboard leave it out (#646).
    """
    row = await session.execute(
        select(AssetValue.amount)
        .where(AssetValue.asset_id == asset_id, AssetValue.date <= app_today(), reported_values())
        .order_by(AssetValue.date.desc(), AssetValue.id.desc())
        .limit(1)
    )
    return row.scalar_one_or_none()


def _group_to_read(
    group: AssetGroup,
    asset_count: int,
    current_value: Decimal,
    current_value_primary: Decimal,
    institution_name: Optional[str] = None,
) -> AssetGroupRead:
    return AssetGroupRead(
        id=group.id,
        user_id=group.user_id,
        name=group.name,
        icon=group.icon,
        color=group.color,
        position=group.position,
        source=group.source,
        connection_id=group.connection_id,
        institution_name=institution_name,
        asset_count=asset_count,
        # Decimal → round to 2dp → float at the API boundary. Precision is
        # preserved inside the sum; the float conversion is only for the
        # JSON response shape and is bounded to 2 decimals.
        current_value=float(current_value.quantize(Decimal("0.01"))),
        current_value_primary=float(current_value_primary.quantize(Decimal("0.01"))),
    )


async def _rollup(
    session: AsyncSession, group: AssetGroup, primary_currency: str
) -> tuple[int, Decimal, Decimal]:
    """Compute (asset_count, current_value, current_value_primary) for a group.

    Mirrors the filters used by dashboard net worth so wallet headers
    agree with the top-level total: excludes archived assets AND sold
    assets (sale date today or earlier; a sale dated later still counts,
    as on the dashboard). Primary-currency totals use the
    same `fx_rate_service.convert` the dashboard does — no crude
    ratio tricks — so BRL/USD/EUR wallets all sum consistently.

    Aggregates in Decimal end-to-end to avoid float drift on portfolios
    with many small-value holdings (e.g. crypto) or when Pluggy
    publishes AssetValue amounts at 6-decimal precision.
    """
    # Local import: asset_service imports this module.
    from app.services.asset_service import held_on

    assets = await session.execute(
        select(Asset).where(
            Asset.group_id == group.id,
            Asset.workspace_id == group.workspace_id,
            Asset.is_archived == False,
            held_on(),
        )
    )
    asset_list = list(assets.scalars().all())
    asset_count = len(asset_list)
    current_value = Decimal("0")
    current_value_primary = Decimal("0")

    for asset in asset_list:
        latest = await _latest_value_amount(session, asset.id)
        if latest is None:
            # Fall back to purchase_price if no value history yet — same
            # logic _compute_current_value uses on the asset read path.
            latest = asset.purchase_price
        if latest is None:
            continue

        current_value += latest
        if asset.currency == primary_currency:
            current_value_primary += latest
        else:
            converted, _ = await convert_or_none(
                session, latest, asset.currency, primary_currency,
                decimals=ASSET_PRICE_DECIMALS,
            )
            if converted is not None:
                current_value_primary += converted
    return asset_count, current_value, current_value_primary


async def _institution_name_for(
    session: AsyncSession, group: AssetGroup
) -> Optional[str]:
    """Fetch the bank/broker institution name for a synced wallet.

    Prefers the wallet's own institution (issue #345), falling back to the
    connection's label. Returns None for manual wallets (no connection) or
    if the connection was deleted — callers render the subtitle
    conditionally on this.
    """
    if group.institution is not None:
        return group.institution.name
    if group.connection_id is None:
        return None
    row = await session.execute(
        select(BankConnection.institution_name).where(BankConnection.id == group.connection_id)
    )
    return row.scalar_one_or_none()


async def _primary_currency_for(session: AsyncSession, user_id: uuid.UUID) -> str:
    user = await session.get(User, user_id)
    if user:
        return user.primary_currency
    return get_settings().default_currency


async def get_groups(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> list[AssetGroupRead]:
    result = await session.execute(
        select(AssetGroup)
        .where(AssetGroup.workspace_id == workspace_id)
        .order_by(AssetGroup.position, AssetGroup.name)
    )
    groups = list(result.scalars().all())
    if not groups:
        return []
    primary = await _primary_currency_for(session, user_id)
    reads = []
    for g in groups:
        count, cv, cvp = await _rollup(session, g, primary)
        # Synced wallets are auto-generated by providers. Keep manual wallets
        # visible even when empty, but hide empty synced wallets (connected or
        # orphaned) to avoid duplicate provider placeholders like
        # "MeuPluggy 4 · 0 items" after reconnects/migrations.
        if g.source != "manual" and count == 0:
            continue
        institution = await _institution_name_for(session, g)
        reads.append(_group_to_read(g, count, cv, cvp, institution))
    return reads


async def get_group(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[AssetGroupRead]:
    result = await session.execute(
        select(AssetGroup).where(AssetGroup.id == group_id, AssetGroup.workspace_id == workspace_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        return None
    primary = await _primary_currency_for(session, user_id)
    count, cv, cvp = await _rollup(session, group, primary)
    institution = await _institution_name_for(session, group)
    return _group_to_read(group, count, cv, cvp, institution)


async def _next_position(
    session: AsyncSession, user_id: uuid.UUID, workspace_id: Optional[uuid.UUID]
) -> int:
    # Wallets are ordered per workspace, whoever created them. A sync that
    # names no workspace falls back to the user's own wallets.
    scope = (
        AssetGroup.workspace_id == workspace_id
        if workspace_id is not None
        else AssetGroup.user_id == user_id
    )
    row = await session.execute(
        select(func.coalesce(func.max(AssetGroup.position), -1) + 1).where(scope)
    )
    return int(row.scalar() or 0)


async def create_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetGroupCreate,
) -> AssetGroupRead:
    # Let the caller supply a position, otherwise append to the end so new
    # groups don't fight with existing drag-ordered ones.
    position = data.position
    if position == 0:
        position = await _next_position(session, user_id, workspace_id)
    group = AssetGroup(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        icon=data.icon,
        color=data.color,
        position=position,
        source="manual",
    )
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return _group_to_read(group, 0, Decimal("0"), Decimal("0"), None)


async def update_group(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetGroupUpdate,
) -> Optional[AssetGroupRead]:
    result = await session.execute(
        select(AssetGroup).where(AssetGroup.id == group_id, AssetGroup.workspace_id == workspace_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        return None
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(group, key, value)
    await session.commit()
    await session.refresh(group)
    primary = await _primary_currency_for(session, user_id)
    count, cv, cvp = await _rollup(session, group, primary)
    institution = await _institution_name_for(session, group)
    return _group_to_read(group, count, cv, cvp, institution)


async def reorder_groups(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_ids: list[uuid.UUID],
) -> bool:
    """Reorder the requested wallets while preserving every other wallet's place.

    The API can receive a subset when a Collection filter is active. Replacing
    only that subset's slots lets users rearrange what they see without moving
    hidden wallets unexpectedly. Normalizing all positions also repairs the
    duplicate/default positions left by older data.

    The rows are locked in id order first: the positions are what concurrent
    reorders change, so locking in position order lets two of them take the
    same locks in different orders and deadlock. The slots are then read in
    the database's own order, so names that tie on position keep the order
    the database's collation gives them. Only the locked rows are read back:
    a wallet created after the lock is left where it is, since renumbering it
    would wait on a row lock this reorder doesn't hold.
    """
    locked_ids = (
        await session.execute(
            select(AssetGroup.id)
            .where(AssetGroup.workspace_id == workspace_id)
            .order_by(AssetGroup.id)
            .with_for_update()
        )
    ).scalars().all()
    result = await session.execute(
        select(AssetGroup)
        .where(AssetGroup.workspace_id == workspace_id, AssetGroup.id.in_(locked_ids))
        .order_by(AssetGroup.position, AssetGroup.name, AssetGroup.id)
        .execution_options(populate_existing=True)
    )
    groups = list(result.scalars().all())
    reordered = place_in_order(groups, group_ids)
    if reordered is None:
        return False
    for position, group in enumerate(reordered):
        group.position = position

    await session.commit()
    return True


async def delete_group(session: AsyncSession, group_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    result = await session.execute(
        select(AssetGroup).where(AssetGroup.id == group_id, AssetGroup.workspace_id == workspace_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        return False
    await session.delete(group)
    await session.commit()
    return True


async def ensure_group_for_connection(
    session: AsyncSession,
    user_id: uuid.UUID,
    connection_id: uuid.UUID,
    source: str,
    external_id: Optional[str],
    default_name: str,
    institution_id: Optional[uuid.UUID] = None,
    workspace_id: Optional[uuid.UUID] = None,
) -> AssetGroup:
    """Return (creating if absent) the group that owns a connection's assets.

    Called during sync before holdings are upserted so newly-created
    Assets can attach to the group in the same transaction. Matching
    prefers (user_id, source, external_id) when external_id is set;
    otherwise (user_id, source, connection_id). The name is only applied
    on creation — users are free to rename synced groups later.
    """

    def _align(g: AssetGroup) -> AssetGroup:
        # Re-link if the connection was recreated. Name is preserved. The
        # wallet key is unique per (user, source) across workspaces, so a
        # match from another workspace means the bank moved there — the
        # wallet follows its connection.
        if g.connection_id != connection_id:
            g.connection_id = connection_id
        if workspace_id is not None and g.workspace_id != workspace_id:
            g.workspace_id = workspace_id
        # Backfills groups that predate institution tracking (issue #345).
        if institution_id is not None and g.institution_id != institution_id:
            g.institution_id = institution_id
        return g

    # Prefer matching by external_id (Pluggy item id). Falls back to
    # connection_id which is less stable (connection can be deleted/recreated).
    query = select(AssetGroup).where(
        AssetGroup.user_id == user_id,
        AssetGroup.source == source,
    )
    if external_id:
        query = query.where(AssetGroup.external_id == external_id)
    else:
        query = query.where(AssetGroup.connection_id == connection_id)

    result = await session.execute(query)
    group = result.scalar_one_or_none()
    if group:
        return _align(group)

    position = await _next_position(session, user_id, workspace_id)
    # Disambiguate when the user has multiple connections from the same
    # institution (common with Pluggy sandbox, where every item comes back
    # as "MeuPluggy"). Appends " 2", " 3", etc. until we find a free name.
    # User can rename freely afterwards without affecting sync matching,
    # which keys on external_id, not on name. Clamped so the disambiguating
    # suffix still fits the 100-char name column.
    unique_name = await _unique_default_name(session, user_id, default_name[:95])
    group = AssetGroup(
        user_id=user_id,
        name=unique_name,
        icon="wallet",
        color="#0EA5E9",
        position=position,
        source=source,
        connection_id=connection_id,
        external_id=external_id,
        institution_id=institution_id,
    )
    if workspace_id is not None:
        group.workspace_id = workspace_id
    # A concurrent sync (scheduled + manual) can mint the same key; the
    # savepoint keeps the loser's IntegrityError from poisoning the
    # session — re-select and use the winner's row.
    try:
        async with session.begin_nested():
            session.add(group)
            await session.flush()
    except IntegrityError:
        result = await session.execute(query)
        group = _align(result.scalar_one())
    return group


async def _unique_default_name(
    session: AsyncSession,
    user_id: uuid.UUID,
    base: str,
    exclude_group_id: Optional[uuid.UUID] = None,
) -> str:
    """Return `base` or the first free `base N` for this user.

    A group being renamed in place passes its own id so its current name
    doesn't count as taken.
    """
    query = select(AssetGroup.name).where(AssetGroup.user_id == user_id)
    if exclude_group_id is not None:
        query = query.where(AssetGroup.id != exclude_group_id)
    existing_rows = await session.execute(query)
    taken = {row[0] for row in existing_rows.all()}
    if base not in taken:
        return base
    # Start at 2 — "Nubank" and "Nubank 2" read naturally; "Nubank 1" looks wrong.
    i = 2
    while f"{base} {i}" in taken:
        i += 1
    return f"{base} {i}"
