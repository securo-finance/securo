import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_class import AssetClass
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.asset import AssetCreate, AssetUpdate
from app.schemas.asset_class import AssetClassCreate
from app.services import asset_class_service, asset_service


@pytest.mark.asyncio
async def test_targets_cannot_exceed_one_hundred(
    session: AsyncSession, test_user: User, test_workspace
):
    await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Fixed income", target_percentage=Decimal("60")),
    )
    with pytest.raises(HTTPException) as exc:
        await asset_class_service.create_class(
            session,
            test_workspace.id,
            test_user.id,
            AssetClassCreate(name="Equities", target_percentage=Decimal("41")),
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_asset_keeps_wallet_and_class_independently(
    session: AsyncSession, test_user: User, test_workspace
):
    asset_class = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Equities", target_percentage=Decimal("50")),
    )
    asset = await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="ETF",
            type="etf",
            currency="BRL",
            asset_class_id=asset_class.id,
        ),
    )
    assert asset.asset_class_id == asset_class.id
    assert asset.asset_class_source == "manual"

    explicit_none = await asset_service.update_asset(
        session,
        asset.id,
        test_workspace.id,
        test_user.id,
        AssetUpdate(asset_class_id=None),
    )
    assert explicit_none is not None
    assert explicit_none.asset_class_id is None
    assert explicit_none.asset_class_source == "manual"


@pytest.mark.asyncio
async def test_deleting_a_class_leaves_its_assets_unclassified(
    session: AsyncSession, test_user: User, test_workspace
):
    asset_class = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Funds"),
    )
    asset = await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="Fund",
            type="fund",
            currency="BRL",
            asset_class_id=asset_class.id,
        ),
    )
    assert await asset_class_service.delete_class(
        session, asset_class.id, test_workspace.id
    )
    session.expire_all()
    stored = await session.get(Asset, asset.id)
    assert stored is not None
    assert stored.asset_class_id is None
    assert stored.asset_class_source is None


@pytest.mark.asyncio
async def test_assignment_rejects_a_class_from_another_workspace(
    session: AsyncSession, test_user: User, test_workspace
):
    other = Workspace(
        id=uuid.uuid4(),
        name="Other",
        kind="personal",
        created_by_user_id=test_user.id,
        default_currency="BRL",
    )
    session.add(other)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"
        )
    )
    theirs = AssetClass(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other.id,
        name="Theirs",
    )
    session.add(theirs)
    await session.commit()

    with pytest.raises(HTTPException) as exc:
        await asset_service.create_asset(
            session,
            test_workspace.id,
            test_user.id,
            AssetCreate(
                name="Leak",
                type="fund",
                currency="BRL",
                asset_class_id=theirs.id,
            ),
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_class_rollup_reports_actual_allocation(
    session: AsyncSession, test_user: User, test_workspace
):
    equities = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Equities", target_percentage=Decimal("70")),
    )
    cash = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Cash", target_percentage=Decimal("30")),
    )
    for name, asset_class, amount in (
        ("Stock", equities, "700"),
        ("Cash", cash, "300"),
    ):
        asset = Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name=name,
            type="investment",
            currency="BRL",
            valuation_method="manual",
            purchase_price=Decimal(amount),
            asset_class_id=asset_class.id,
            asset_class_source="manual",
        )
        session.add(asset)
    unclassified = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Unclassified",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        purchase_price=Decimal("100"),
    )
    session.add(unclassified)
    await session.commit()

    allocation = await asset_class_service.get_classes(session, test_workspace.id, "BRL")
    by_name = {row.name: row for row in allocation.classes}
    assert by_name["Equities"].asset_count == 1
    assert by_name["Equities"].actual_percentage == pytest.approx(700 / 1100 * 100, abs=0.01)
    assert by_name["Cash"].actual_percentage == pytest.approx(300 / 1100 * 100, abs=0.01)
    assert allocation.total_value_primary == pytest.approx(1100.0)
    assert allocation.unclassified_value_primary == pytest.approx(100.0)
    assert allocation.unclassified_percentage == pytest.approx(100 / 1100 * 100, abs=0.01)
