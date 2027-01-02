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

    result = await backup_service.restore_backup_bytes(
        session,
        data=legacy_v1.getvalue(),
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    assert (
        "Deleted 1 existing pocket(s) because this backup replaced accounts without pocket history."
        in result.warnings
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


def _tamper_zip(archive: bytes, mutator) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as source, zipfile.ZipFile(out, "w") as target:
        files = {item.filename: source.read(item.filename) for item in source.infolist()}
        mutator(files)
        for name, raw in files.items():
            target.writestr(name, raw)
    return out.getvalue()


async def test_restore_rejects_tampered_pocket_ledger_invariants(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    """Restoring a tampered pocket ledger must fail before commit with exact errors."""
    from app.models.account import Account
    from app.models.mortgage_payment_allocation import MORTGAGE_PRINCIPAL_SOURCE

    user_id = test_user.id
    workspace_id = test_workspace.id
    account_id = str(test_account.id)
    other_account = Account(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Other Checking",
        type="checking",
        balance=Decimal("500"),
        currency=test_account.currency,
    )
    session.add(other_account)
    await session.commit()
    other_account_id = str(other_account.id)

    pocket, deposit = await _pocket_with_assignment(client, auth_headers, test_account)
    withdrawal = await post_transaction(
        client,
        auth_headers,
        test_account,
        "Withdrawal",
        "25",
        "debit",
        allocations=[(pocket["id"], "25")],
    )
    assert withdrawal.status_code == 201, withdrawal.text
    withdrawal_id = withdrawal.json()["id"]

    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.both
    )
    expected_live_ledger = await _ledger(session, workspace_id)

    def _mutate_json(files, filename, fn):
        rows = json.loads(files[filename])
        fn(rows)
        files[filename] = json.dumps(rows).encode()

    def wrong_account(files):
        def mutate(txs):
            for tx in txs:
                if tx["id"] == deposit["id"]:
                    tx["account_id"] = other_account_id

        _mutate_json(files, "transactions.json", mutate)

    def currency_mismatch_tx(files):
        def mutate(txs):
            for tx in txs:
                if tx["id"] == deposit["id"]:
                    tx["currency"] = "EUR"

        _mutate_json(files, "transactions.json", mutate)

    def currency_mismatch_goal(files):
        def mutate(goals):
            for g in goals:
                if g["id"] == pocket["id"]:
                    g["currency"] = "EUR"

        _mutate_json(files, "goals.json", mutate)

    def exceeds_transaction_amount(files):
        def mutate(allocs):
            for row in allocs:
                if row["transaction_id"] == deposit["id"]:
                    row["amount"] = "45.00"

        _mutate_json(files, "goal_allocations.json", mutate)

    def credit_with_negative_alloc(files):
        def mutate(allocs):
            for row in allocs:
                if row["transaction_id"] == deposit["id"]:
                    row["amount"] = "-10.00"

        _mutate_json(files, "goal_allocations.json", mutate)

    def debit_with_positive_alloc(files):
        def mutate(allocs):
            for row in allocs:
                if row["transaction_id"] == withdrawal_id:
                    row["amount"] = "10.00"

        _mutate_json(files, "goal_allocations.json", mutate)

    def pending_transaction(files):
        def mutate(txs):
            for tx in txs:
                if tx["id"] == deposit["id"]:
                    tx["status"] = "pending"

        _mutate_json(files, "transactions.json", mutate)

    def ignored_transaction(files):
        def mutate(txs):
            for tx in txs:
                if tx["id"] == deposit["id"]:
                    tx["is_ignored"] = True

        _mutate_json(files, "transactions.json", mutate)

    def mortgage_principal_tx(files):
        def mutate(txs):
            for tx in txs:
                if tx["id"] == deposit["id"]:
                    tx["source"] = MORTGAGE_PRINCIPAL_SOURCE

        _mutate_json(files, "transactions.json", mutate)

    def negative_pocket_balance(files):
        def mutate(allocs):
            allocs.append(
                {
                    "id": str(uuid.uuid4()),
                    "workspace_id": str(workspace_id),
                    "goal_id": pocket["id"],
                    "transaction_id": None,
                    "user_id": str(user_id),
                    "amount": "-500.00",
                    "source": "adjustment",
                    "created_at": "2026-01-15T00:00:00+00:00",
                    "updated_at": "2026-01-15T00:00:00+00:00",
                }
            )

        _mutate_json(files, "goal_allocations.json", mutate)

    def duplicate_opening(files):
        def mutate(allocs):
            opening = next(row for row in allocs if row["source"] == "opening")
            allocs.append({**opening, "id": str(uuid.uuid4())})

        _mutate_json(files, "goal_allocations.json", mutate)

    def tx_source_without_tx_id(files):
        def mutate(allocs):
            for row in allocs:
                if row["transaction_id"] == deposit["id"]:
                    row["transaction_id"] = None

        _mutate_json(files, "goal_allocations.json", mutate)

    def adjustment_with_tx_id(files):
        def mutate(allocs):
            allocs.append(
                {
                    "id": str(uuid.uuid4()),
                    "workspace_id": str(workspace_id),
                    "goal_id": pocket["id"],
                    "transaction_id": deposit["id"],
                    "user_id": str(user_id),
                    "amount": "5.00",
                    "source": "adjustment",
                    "created_at": "2026-01-15T00:00:00+00:00",
                    "updated_at": "2026-01-15T00:00:00+00:00",
                }
            )

        _mutate_json(files, "goal_allocations.json", mutate)

    def credit_card_pocket(files):
        def mutate(accs):
            for acc in accs:
                if acc["id"] == account_id:
                    acc["type"] = "credit_card"

        _mutate_json(files, "accounts.json", mutate)

    def non_positive_target(files):
        def mutate(goals):
            for g in goals:
                if g["id"] == pocket["id"]:
                    g["target_amount"] = "0.00"

        _mutate_json(files, "goals.json", mutate)

    def sub_cent_allocation(files):
        def mutate(allocs):
            for row in allocs:
                if row["transaction_id"] == deposit["id"]:
                    row["amount"] = "10.005"

        _mutate_json(files, "goal_allocations.json", mutate)

    def zero_allocation(files):
        def mutate(allocs):
            for row in allocs:
                if row["transaction_id"] == deposit["id"]:
                    row["amount"] = "0.00"

        _mutate_json(files, "goal_allocations.json", mutate)

    def unsupported_source(files):
        def mutate(allocs):
            for row in allocs:
                if row["source"] == "opening":
                    row["source"] = "magic"

        _mutate_json(files, "goal_allocations.json", mutate)

    def duplicate_goal_tx_pair(files):
        def mutate(allocs):
            tx_row = next(row for row in allocs if row["transaction_id"] == deposit["id"])
            allocs.append({**tx_row, "id": str(uuid.uuid4()), "amount": "1.00"})

        _mutate_json(files, "goal_allocations.json", mutate)

    cases = [
        (wrong_account, "Pocket and transaction must use the same account"),
        (currency_mismatch_tx, "Pocket and transaction must use the same currency"),
        (currency_mismatch_goal, "A pocket always uses its account currency"),
        (exceeds_transaction_amount, "Pocket assignments exceed the transaction amount"),
        (credit_with_negative_alloc, "Pocket assignments no longer match the transaction type"),
        (debit_with_positive_alloc, "Pocket assignments no longer match the transaction type"),
        (pending_transaction, "Only posted transactions can be assigned to pockets"),
        (ignored_transaction, "Ignored transactions cannot be assigned to pockets"),
        (mortgage_principal_tx, "Mortgage principal entries cannot be assigned to pockets"),
        (negative_pocket_balance, "Adjustment would make the pocket balance negative"),
        (duplicate_opening, "A pocket can have at most one opening allocation"),
        (tx_source_without_tx_id, "has no restorable transaction"),
        (adjustment_with_tx_id, "Only transaction pocket allocations can reference a transaction"),
        (credit_card_pocket, "Pockets are not supported on credit card accounts"),
        (non_positive_target, "Target amount must be greater than zero for pocket goals"),
        (sub_cent_allocation, "Pocket allocations can have at most two decimal places"),
        (zero_allocation, "amount must not be zero"),
        (unsupported_source, "Unsupported pocket allocation source"),
        (duplicate_goal_tx_pair, "A transaction can assign each pocket only once"),
    ]

    for mutator, expected_msg in cases:
        tampered = _tamper_zip(archive, mutator)
        workspace_obj = await session.get(type(test_workspace), workspace_id)
        assert workspace_obj is not None
        with pytest.raises(HTTPException) as exc_info:
            await backup_service.restore_backup_bytes(
                session,
                data=tampered,
                target_user_id=user_id,
                current_workspace=workspace_obj,
                content=backup_service.BackupContent.both,
                mode=backup_service.BackupRestoreMode.current_workspace,
                confirmation="RESTORE",
            )
        assert exc_info.value.status_code == 400
        assert expected_msg in exc_info.value.detail, (
            f"{mutator.__name__}: expected {expected_msg!r} in {exc_info.value.detail!r}"
        )

    # Every rejected restore rolled back cleanly without altering the live ledger.
    session.expire_all()
    assert await _ledger(session, workspace_id) == expected_live_ledger


async def test_round_trip_backup_and_restore_preserves_all_legal_pocket_edge_states(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    """Underfunded, paused, archived, closed-account, system-adjusted, opening_balance,
    and out-of-order running-negative rows must all round-trip cleanly."""
    from datetime import date, datetime, timezone

    from app.models.account import Account
    from app.models.transaction import Transaction

    user_id = test_user.id
    workspace_id = test_workspace.id

    # 1. Underfunded account (reserved > balance), assigned opening_balance tx,
    #    paused pocket, archived pocket, multiple adjustments + user_id=None.
    underfunded_acc = Account(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Underfunded Checking",
        type="checking",
        balance=Decimal("50.00"),
        currency="USD",
    )
    # 2. Closed account with a pocket + history.
    closed_acc = Account(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Closed Savings",
        type="savings",
        balance=Decimal("0.00"),
        currency="USD",
        is_closed=True,
        closed_at=datetime(2026, 1, 10, tzinfo=timezone.utc),
    )
    session.add_all([underfunded_acc, closed_acc])
    await session.flush()

    opening_tx = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=underfunded_acc.id,
        description="Opening balance",
        amount=Decimal("200.00"),
        date=date(2026, 1, 1),
        type="credit",
        currency="USD",
        status="posted",
        source="opening_balance",
    )
    session.add(opening_tx)
    await session.flush()

    paused_pocket = Goal(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Paused Pocket",
        target_amount=Decimal("500.00"),
        current_amount=Decimal("0.00"),
        currency="USD",
        tracking_type="pocket",
        account_id=underfunded_acc.id,
        status="paused",
    )
    archived_pocket = Goal(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Archived Pocket",
        target_amount=Decimal("300.00"),
        current_amount=Decimal("0.00"),
        currency="USD",
        tracking_type="pocket",
        account_id=underfunded_acc.id,
        status="archived",
    )
    closed_pocket = Goal(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Closed Account Pocket",
        target_amount=Decimal("100.00"),
        current_amount=Decimal("0.00"),
        currency="USD",
        tracking_type="pocket",
        account_id=closed_acc.id,
        status="active",
    )
    session.add_all([paused_pocket, archived_pocket, closed_pocket])
    await session.flush()

    # Multiple adjustments (including user_id=None) + assigned opening_balance tx.
    # Total reserved on underfunded_acc: 120 + 60 + 25 = 205 > balance 50.
    session.add_all(
        [
            GoalAllocation(
                workspace_id=workspace_id,
                goal_id=paused_pocket.id,
                transaction_id=opening_tx.id,
                user_id=user_id,
                amount=Decimal("120.00"),
                source="transaction",
            ),
            GoalAllocation(
                workspace_id=workspace_id,
                goal_id=paused_pocket.id,
                transaction_id=None,
                user_id=None,
                amount=Decimal("-80.00"),
                source="adjustment",
            ),
            GoalAllocation(
                workspace_id=workspace_id,
                goal_id=paused_pocket.id,
                transaction_id=None,
                user_id=user_id,
                amount=Decimal("140.00"),
                source="adjustment",
            ),
            GoalAllocation(
                workspace_id=workspace_id,
                goal_id=archived_pocket.id,
                transaction_id=None,
                user_id=user_id,
                amount=Decimal("25.00"),
                source="opening",
            ),
            GoalAllocation(
                workspace_id=workspace_id,
                goal_id=closed_pocket.id,
                transaction_id=None,
                user_id=None,
                amount=Decimal("40.00"),
                source="opening",
            ),
        ]
    )
    await session.commit()
    paused_pocket_id = str(paused_pocket.id)

    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.both
    )

    # Reorder goal_allocations.json so the negative adjustment (-80.00) appears
    # FIRST for paused_pocket, making its running sum dip below 0 mid-stream
    # (-80 -> +40 -> +180 >= 0).
    def put_negative_first(files):
        allocs = json.loads(files["goal_allocations.json"])
        allocs.sort(
            key=lambda row: (
                0
                if row["goal_id"] == paused_pocket_id and Decimal(row["amount"]) < 0
                else 1
            )
        )
        files["goal_allocations.json"] = json.dumps(allocs).encode()

    reordered = _tamper_zip(archive, put_negative_first)

    result = await backup_service.restore_backup_bytes(
        session,
        data=reordered,
        target_user_id=user_id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.both,
        mode=backup_service.BackupRestoreMode.new_workspace,
    )

    session.expire_all()
    restored_ws = result.workspace_id
    restored_goals = {
        g.name: g
        for g in (
            await session.scalars(
                select(Goal).where(Goal.workspace_id == restored_ws, Goal.tracking_type == "pocket")
            )
        ).all()
    }
    assert set(restored_goals) == {
        "Paused Pocket",
        "Archived Pocket",
        "Closed Account Pocket",
    }
    assert restored_goals["Paused Pocket"].status == "paused"
    assert restored_goals["Archived Pocket"].status == "archived"

    restored_closed = await session.get(Account, restored_goals["Closed Account Pocket"].account_id)
    assert restored_closed is not None and restored_closed.is_closed is True

    restored_allocs = list(
        (
            await session.scalars(
                select(GoalAllocation).where(GoalAllocation.workspace_id == restored_ws)
            )
        ).all()
    )
    assert len(restored_allocs) == 5
    assert any(a.user_id is None for a in restored_allocs)
    paused_sum = sum(
        (a.amount for a in restored_allocs if a.goal_id == restored_goals["Paused Pocket"].id),
        Decimal("0"),
    )
    assert paused_sum == Decimal("180.00")


async def test_partial_archive_with_goal_allocations_without_accounts_preserves_live_ledger(
    client, auth_headers, session, test_user, test_workspace, test_account
):
    """A partial archive containing goal_allocations.json without accounts.json must skip
    the allocations with a warning and leave live pocket history untouched."""
    await _pocket_with_assignment(client, auth_headers, test_account)
    workspace_id = test_workspace.id
    archive = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.data
    )
    without_accounts = _tamper_zip(
        archive,
        lambda files: (
            files.pop("accounts.json", None),
            files.pop("transactions.json", None),
        ),
    )

    result = await backup_service.restore_backup_bytes(
        session,
        data=without_accounts,
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.data,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    assert (
        "Skipped 2 pocket allocation(s): pocket allocations are restored only together with their accounts."
        in result.warnings
    )
    session.expire_all()
    assert await _ledger(session, workspace_id) == [
        ("transaction", Decimal("40.00")),
        ("opening", Decimal("100.00")),
    ]
