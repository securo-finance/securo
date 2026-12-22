import io
import uuid
import zipfile
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_class import AssetClass
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.asset import AssetCreate, AssetUpdate
from app.schemas.asset_class import AssetClassCreate
from app.services import asset_class_service, asset_service, backup_service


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
async def test_explicit_unclassification_on_create_is_manual(
    session: AsyncSession, test_user: User, test_workspace
):
    explicit = await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="Explicitly unclassified",
            type="fund",
            currency="BRL",
            asset_class_id=None,
        ),
    )
    omitted = await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(name="Not yet classified", type="fund", currency="BRL"),
    )

    assert explicit.asset_class_id is None
    assert explicit.asset_class_source == "manual"
    assert omitted.asset_class_id is None
    assert omitted.asset_class_source is None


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


@pytest.mark.asyncio
async def test_class_rollup_keeps_an_explicit_zero_valuation(
    session: AsyncSession, test_user: User, test_workspace
):
    zero_class = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Written off"),
    )
    await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="Worthless",
            type="investment",
            currency="BRL",
            purchase_price=Decimal("100"),
            current_value=Decimal("0"),
            asset_class_id=zero_class.id,
        ),
    )

    allocation = await asset_class_service.get_classes(session, test_workspace.id, "BRL")
    row = next(item for item in allocation.classes if item.id == zero_class.id)
    assert row.asset_count == 1
    assert row.current_value_primary == 0
    assert row.actual_percentage == 0


@pytest.mark.asyncio
async def test_class_rollup_uses_the_latest_market_quote(
    session: AsyncSession, test_user: User, test_workspace
):
    equities = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Equities"),
    )
    stock = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Quoted stock",
        type="investment",
        currency="BRL",
        valuation_method="market_price",
        units=Decimal("10"),
        last_price=Decimal("50"),
        purchase_price=Decimal("300"),
        asset_class_id=equities.id,
        asset_class_source="manual",
    )
    session.add(stock)
    await session.flush()
    session.add(
        AssetValue(
            asset_id=stock.id,
            workspace_id=test_workspace.id,
            amount=Decimal("300"),
            date=date.today() - timedelta(days=3),
            source="sync",
        )
    )
    await session.commit()

    allocation = await asset_class_service.get_classes(session, test_workspace.id, "BRL")
    row = next(item for item in allocation.classes if item.id == equities.id)
    assert row.asset_count == 1
    assert row.current_value_primary == 500.0
    assert allocation.total_value_primary == 500.0


@pytest.mark.asyncio
async def test_classes_can_be_reordered(client, auth_headers):
    first = await client.post(
        "/api/asset-classes", headers=auth_headers, json={"name": "First"}
    )
    second = await client.post(
        "/api/asset-classes", headers=auth_headers, json={"name": "Second"}
    )
    assert first.status_code == 201
    assert second.status_code == 201

    response = await client.put(
        "/api/asset-classes/order",
        headers=auth_headers,
        json={"class_ids": [second.json()["id"], first.json()["id"]]},
    )
    assert response.status_code == 204

    listed = await client.get("/api/asset-classes", headers=auth_headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["classes"]] == [
        second.json()["id"],
        first.json()["id"],
    ]


@pytest.mark.asyncio
async def test_current_workspace_restore_replaces_an_assigned_class(
    session: AsyncSession, test_user: User, test_workspace
):
    item = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Replace me"),
    )
    holding = await asset_service.create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="Assigned holding",
            type="fund",
            currency="BRL",
            asset_class_id=item.id,
        ),
    )
    data = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    replacement = await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Live replacement"),
    )
    await asset_service.update_asset(
        session,
        holding.id,
        test_workspace.id,
        test_user.id,
        AssetUpdate(name="Changed after backup", asset_class_id=replacement.id),
    )

    await backup_service.restore_backup_bytes(
        session,
        data=data,
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    classes = list(
        (
            await session.execute(
                select(AssetClass).where(
                    AssetClass.workspace_id == test_workspace.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert [row.name for row in classes] == ["Replace me"]
    holding = (
        await session.execute(
            select(Asset).where(
                Asset.workspace_id == test_workspace.id,
                Asset.name == "Assigned holding",
            )
        )
    ).scalar_one()
    assert holding.asset_class_id == classes[0].id


@pytest.mark.asyncio
async def test_a_release_without_asset_classes_refuses_their_backup(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """Format 1.3 does not know `asset_classes`: a 1.3 release restoring this
    backup would drop the classes and every assignment and report success."""
    await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Equities"),
    )
    data = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    monkeypatch.setattr(backup_service, "FORMAT_VERSION", "1.3")

    with pytest.raises(HTTPException) as refused:
        await backup_service.restore_backup_bytes(
            session,
            data=data,
            target_user_id=test_user.id,
            current_workspace=test_workspace,
            content=backup_service.BackupContent.data,
            mode=backup_service.BackupRestoreMode.current_workspace,
            confirmation="RESTORE",
        )

    assert refused.value.status_code == 400
    assert "newer Securo" in str(refused.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [-1, 2_147_483_648])
async def test_a_position_the_column_cannot_hold_is_refused(client, auth_headers, position):
    created = await client.post(
        "/api/asset-classes", headers=auth_headers, json={"name": "Equities"}
    )
    assert created.status_code == 201

    response = await client.patch(
        f"/api/asset-classes/{created.json()['id']}",
        headers=auth_headers,
        json={"position": position},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_restoring_classes_without_assets_keeps_the_assignments(
    session: AsyncSession, test_user: User, test_workspace
):
    """An archive trimmed of `assets.json` replaces the classes and keeps the
    live assets: those in an archived class stay in it, those in a class the
    archive does not have become unclassified, as when that class is deleted."""
    workspace_id = test_workspace.id

    async def new_class(name: str) -> uuid.UUID:
        item = await asset_class_service.create_class(
            session, test_workspace.id, test_user.id, AssetClassCreate(name=name)
        )
        return item.id

    async def new_asset(name: str, **fields) -> uuid.UUID:
        asset = await asset_service.create_asset(
            session,
            test_workspace.id,
            test_user.id,
            AssetCreate(name=name, type="fund", currency="BRL", **fields),
        )
        return asset.id

    archived_id = await new_class("Archived class")
    kept = await new_asset("Kept", asset_class_id=archived_id)
    opted_out = await new_asset("Opted out", asset_class_id=None)
    untouched = await new_asset("Untouched")
    full = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    trimmed = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(full)) as source,
        zipfile.ZipFile(trimmed, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            if info.filename != "assets.json":
                target.writestr(info, source.read(info.filename))
    newer_id = await new_class("Newer than the backup")
    orphaned = await new_asset("Orphaned", asset_class_id=newer_id)

    await backup_service.restore_backup_bytes(
        session,
        data=trimmed.getvalue(),
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    session.expire_all()
    rows = await session.execute(
        select(Asset.id, Asset.asset_class_id, Asset.asset_class_source).where(
            Asset.workspace_id == workspace_id
        )
    )
    assert {row.id: (row.asset_class_id, row.asset_class_source) for row in rows} == {
        kept: (archived_id, "manual"),
        opted_out: (None, "manual"),
        untouched: (None, None),
        orphaned: (None, None),
    }
    names = await session.scalars(
        select(AssetClass.name).where(AssetClass.workspace_id == workspace_id)
    )
    assert list(names) == ["Archived class"]
