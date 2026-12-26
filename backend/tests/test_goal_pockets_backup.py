"""Pockets in backups: the ledger travels with its account, never without it."""

import io
import json
import uuid
import zipfile
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.category import Category
from app.models.goal import Goal, GoalAllocation
from app.services import backup_service
from tests.test_goal_pockets import create_pocket, post_transaction

pytestmark = pytest.mark.asyncio


async def _pocket_with_assignment(client, auth_headers, account) -> tuple[dict, dict]:
    pocket = await create_pocket(client, auth_headers, account, initial="100")
    deposit = await post_transaction(
        client, auth_headers, account, "Deposit", "40", "credit",
        allocations=[(pocket["id"], "40")],
    )
    assert deposit.status_code == 201, deposit.text
    return pocket, deposit.json()


async def _ledger(session, workspace_id) -> list[tuple[str, Decimal]]:
    rows = await session.execute(
        select(GoalAllocation.source, GoalAllocation.amount)
        .where(GoalAllocation.workspace_id == workspace_id)
        .order_by(GoalAllocation.amount)
    )
    return [(source, amount) for source, amount in rows.all()]


async def test_the_backup_keeps_the_pocket_ledger(client, auth_headers, test_account):
    pocket, deposit = await _pocket_with_assignment(client, auth_headers, test_account)

    resp = await client.get("/api/export/backup", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        rows = json.loads(archive.read("goal_allocations.json"))
    assert sorted((row["source"], row["transaction_id"], row["amount"]) for row in rows) == [
        ("opening", None, "100.00"),
        ("transaction", deposit["id"], "40.00"),
    ]
    assert {row["goal_id"] for row in rows} == {pocket["id"]}


async def test_a_new_workspace_restore_brings_the_pocket_and_its_ledger(
    client, auth_headers, session, test_account
):
    await _pocket_with_assignment(client, auth_headers, test_account)
    export = await client.get("/api/export/backup?content=data", headers=auth_headers)
    assert export.status_code == 200, export.text

    restored = await client.post(
        "/api/backups/restore-upload",
        files={"file": ("backup.zip", export.content, "application/zip")},
        data={"content": "data", "mode": "new_workspace"},
        headers=auth_headers,
    )
    assert restored.status_code == 200, restored.text
    workspace_id = uuid.UUID(restored.json()["workspace_id"])

    pocket = await session.scalar(
        select(Goal).where(Goal.workspace_id == workspace_id, Goal.tracking_type == "pocket")
    )
    assert pocket is not None and pocket.account_id is not None
    assert await _ledger(session, workspace_id) == [
        ("transaction", Decimal("40.00")),
        ("opening", Decimal("100.00")),
    ]


async def test_a_configuration_restore_leaves_existing_pockets_alone(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    pocket, _ = await _pocket_with_assignment(client, auth_headers, test_account)
    workspace_id = test_workspace.id
    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.both
    )

    result = await backup_service.restore_backup_bytes(
        session,
        data=archive,
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.configuration,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    session.expire_all()
    assert await session.get(Goal, uuid.UUID(pocket["id"])) is not None
    pockets = await session.scalar(
        select(func.count()).select_from(Goal).where(
            Goal.workspace_id == workspace_id, Goal.tracking_type == "pocket"
        )
    )
    assert pockets == 1
    assert await _ledger(session, workspace_id) == [
        ("transaction", Decimal("40.00")),
        ("opening", Decimal("100.00")),
    ]
    assert any("pocket" in warning for warning in result.warnings)


async def test_restoring_a_backup_from_before_pockets_replaces_them_with_the_accounts(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    await _pocket_with_assignment(client, auth_headers, test_account)
    workspace_id = test_workspace.id
    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    # An archive written before Pockets existed has no ledger file.
    legacy = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as source, zipfile.ZipFile(legacy, "w") as target:
        for item in source.infolist():
            if item.filename == "goal_allocations.json":
                continue
            data = source.read(item.filename)
            if item.filename == "goals.json":
                data = json.dumps(
                    [row for row in json.loads(data) if row["tracking_type"] != "pocket"]
                ).encode()
            target.writestr(item, data)

    await backup_service.restore_backup_bytes(
        session,
        data=legacy.getvalue(),
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    session.expire_all()
    assert await _ledger(session, workspace_id) == []
    orphaned = await session.scalar(
        select(func.count()).select_from(Goal).where(
            Goal.workspace_id == workspace_id,
            Goal.tracking_type == "pocket",
            Goal.account_id.is_(None),
        )
    )
    assert orphaned == 0


async def test_data_restore_without_goals_file_deletes_pockets_and_keeps_other_goals(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    await _pocket_with_assignment(client, auth_headers, test_account)
    workspace_id = test_workspace.id
    manual_goal = Goal(
        user_id=test_user.id,
        workspace_id=workspace_id,
        name="Manual goal to keep",
        target_amount=Decimal("500"),
        current_amount=Decimal("125"),
        currency=test_account.currency,
        tracking_type="manual",
    )
    session.add(manual_goal)
    await session.commit()
    manual_goal_id = manual_goal.id

    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    stripped = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as source, zipfile.ZipFile(stripped, "w") as target:
        for item in source.infolist():
            if item.filename in {"goals.json", "goal_allocations.json"}:
                continue
            target.writestr(item, source.read(item.filename))

    await backup_service.restore_backup_bytes(
        session,
        data=stripped.getvalue(),
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    session.expire_all()
    assert await _ledger(session, workspace_id) == []
    pockets = await session.scalar(
        select(func.count()).select_from(Goal).where(
            Goal.workspace_id == workspace_id,
            Goal.tracking_type == "pocket",
        )
    )
    assert pockets == 0
    kept = await session.get(Goal, manual_goal_id)
    assert kept is not None
    assert kept.name == "Manual goal to keep"


async def test_configuration_restore_rejects_ignoring_category_used_by_pocket_assignment(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    user_id = test_user.id
    workspace_id = test_workspace.id
    category = Category(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Archived bucket",
        is_ignored=True,
    )
    session.add(category)
    await session.commit()
    category_id = category.id

    # Snapshot configuration while the category is ignored.
    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.configuration
    )

    # Make the category active and assign one of its transactions to a Pocket.
    activate = await client.patch(
        f"/api/categories/{category_id}",
        headers=auth_headers,
        json={"is_ignored": False},
    )
    assert activate.status_code == 200, activate.text
    pocket = await create_pocket(client, auth_headers, test_account)
    deposit = await post_transaction(
        client,
        auth_headers,
        test_account,
        "Pocketed deposit",
        "75",
        "credit",
        category_id=category_id,
        allocations=[(pocket["id"], "75")],
    )
    assert deposit.status_code == 201, deposit.text
    tx_id = deposit.json()["id"]

    # Restoring the older configuration would make the category ignored again
    # while the live transaction keeps its Pocket assignment: must be refused.
    with pytest.raises(HTTPException) as exc_info:
        await backup_service.restore_backup_bytes(
            session,
            data=archive,
            target_user_id=user_id,
            current_workspace=test_workspace,
            content=backup_service.BackupContent.configuration,
            mode=backup_service.BackupRestoreMode.current_workspace,
            confirmation="RESTORE",
        )
    assert exc_info.value.status_code == 400
    assert "Remove pocket assignments before ignoring this category" in exc_info.value.detail

    # Everything rolled back intact.
    session.expire_all()
    restored_cat = await session.get(Category, category_id)
    assert restored_cat is not None and restored_cat.is_ignored is False
    tx_resp = await client.get(f"/api/transactions/{tx_id}", headers=auth_headers)
    assert tx_resp.json()["category_id"] == str(category_id)
    assert Decimal(tx_resp.json()["goal_allocations"][0]["amount"]) == 75

    # Once the Pocket assignment is removed, the same configuration restore succeeds.
    clear = await client.patch(
        f"/api/transactions/{tx_id}",
        headers=auth_headers,
        json={"goal_allocations": []},
    )
    assert clear.status_code == 200, clear.text
    workspace_obj = await session.get(type(test_workspace), workspace_id)
    assert workspace_obj is not None
    await backup_service.restore_backup_bytes(
        session,
        data=archive,
        target_user_id=user_id,
        current_workspace=workspace_obj,
        content=backup_service.BackupContent.configuration,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )
    session.expire_all()
    restored_cat = await session.get(Category, category_id)
    assert restored_cat is not None and restored_cat.is_ignored is True


async def test_format_1_0_data_restore_deletes_pockets_and_keeps_other_goals(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    await _pocket_with_assignment(client, auth_headers, test_account)
    workspace_id = test_workspace.id
    manual_goal = Goal(
        user_id=test_user.id,
        workspace_id=workspace_id,
        name="Pre-pocket manual goal",
        target_amount=Decimal("800"),
        current_amount=Decimal("200"),
        currency=test_account.currency,
        tracking_type="manual",
    )
    session.add(manual_goal)
    await session.commit()
    manual_goal_id = manual_goal.id

    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    legacy_v1 = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as source, zipfile.ZipFile(
        legacy_v1, "w"
    ) as target:
        for item in source.infolist():
            if item.filename in {"goals.json", "goal_allocations.json"}:
                continue
            raw = source.read(item.filename)
            if item.filename == "metadata.json":
                meta = json.loads(raw)
                meta["format_version"] = "1.0"
                counts = meta.get("counts")
                if isinstance(counts, dict):
                    counts.pop("goals", None)
                    counts.pop("goal_allocations", None)
                raw = json.dumps(meta).encode()
            target.writestr(item, raw)

    await backup_service.restore_backup_bytes(
        session,
        data=legacy_v1.getvalue(),
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    session.expire_all()
    assert await _ledger(session, workspace_id) == []
    pockets = await session.scalar(
        select(func.count()).select_from(Goal).where(
            Goal.workspace_id == workspace_id,
            Goal.tracking_type == "pocket",
        )
    )
    assert pockets == 0
    kept = await session.get(Goal, manual_goal_id)
    assert kept is not None
    assert kept.name == "Pre-pocket manual goal"


async def test_configuration_restore_rejects_ignoring_category_used_in_pocket_split_line(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    user_id = test_user.id
    workspace_id = test_workspace.id
    ignored_cat = Category(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Split ignored bucket",
        is_ignored=True,
    )
    other_cat = Category(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Split other bucket",
        is_ignored=False,
    )
    session.add_all([ignored_cat, other_cat])
    await session.commit()
    ignored_cat_id = ignored_cat.id
    other_cat_id = other_cat.id

    # Snapshot configuration while `ignored_cat` is ignored.
    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.configuration
    )

    # Activate `ignored_cat` and create a split-category transaction assigned to a Pocket.
    activate = await client.patch(
        f"/api/categories/{ignored_cat_id}",
        headers=auth_headers,
        json={"is_ignored": False},
    )
    assert activate.status_code == 200, activate.text
    pocket = await create_pocket(client, auth_headers, test_account)
    tx_resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": str(test_account.id),
            "description": "Split pocket deposit",
            "amount": "100.00",
            "date": "2026-01-15",
            "type": "credit",
            "currency": test_account.currency,
            "status": "posted",
            "category_lines": {
                "share_type": "exact",
                "lines": [
                    {"category_id": str(ignored_cat_id), "amount": "60.00"},
                    {"category_id": str(other_cat_id), "amount": "40.00"},
                ],
            },
            "goal_allocations": [{"goal_id": pocket["id"], "amount": "50.00"}],
        },
    )
    assert tx_resp.status_code == 201, tx_resp.text
    tx_id = tx_resp.json()["id"]

    # Restoring the older configuration must refuse ignoring a category used
    # by a split-category transaction carrying a Pocket assignment.
    with pytest.raises(HTTPException) as exc_info:
        await backup_service.restore_backup_bytes(
            session,
            data=archive,
            target_user_id=user_id,
            current_workspace=test_workspace,
            content=backup_service.BackupContent.configuration,
            mode=backup_service.BackupRestoreMode.current_workspace,
            confirmation="RESTORE",
        )
    assert exc_info.value.status_code == 400
    assert "Remove pocket assignments before ignoring this category" in exc_info.value.detail

    # Removing only the Pocket assignment still leaves the split line in place,
    # so restoring `is_ignored=True` must still be rejected.
    clear_alloc = await client.patch(
        f"/api/transactions/{tx_id}",
        headers=auth_headers,
        json={"goal_allocations": []},
    )
    assert clear_alloc.status_code == 200, clear_alloc.text
    workspace_obj = await session.get(type(test_workspace), workspace_id)
    assert workspace_obj is not None
    with pytest.raises(HTTPException) as split_exc:
        await backup_service.restore_backup_bytes(
            session,
            data=archive,
            target_user_id=user_id,
            current_workspace=workspace_obj,
            content=backup_service.BackupContent.configuration,
            mode=backup_service.BackupRestoreMode.current_workspace,
            confirmation="RESTORE",
        )
    assert split_exc.value.status_code == 400
    assert "split across categories" in split_exc.value.detail

    # Once the split line no longer references the category, restore succeeds.
    unsplit = await client.patch(
        f"/api/transactions/{tx_id}",
        headers=auth_headers,
        json={
            "category_lines": {"share_type": "exact", "lines": []},
            "category_id": str(other_cat_id),
        },
    )
    assert unsplit.status_code == 200, unsplit.text
    workspace_obj = await session.get(type(test_workspace), workspace_id)
    assert workspace_obj is not None
    await backup_service.restore_backup_bytes(
        session,
        data=archive,
        target_user_id=user_id,
        current_workspace=workspace_obj,
        content=backup_service.BackupContent.configuration,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )
    session.expire_all()
    restored_cat = await session.get(Category, ignored_cat_id)
    assert restored_cat is not None and restored_cat.is_ignored is True
