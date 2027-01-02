"""Backups carry every table that holds money, and refuse to run when one is missing.

A backup that silently drops category splits or mortgage breakdowns restores a
workspace whose totals no longer match the original, so these tests compare the
money before and after a round trip instead of only counting rows.
"""

import io
import json
import uuid
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.account_reserved_balance import AccountReservedBalance
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.services.asset_income_service import paid_on_value
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.budget import Budget
from app.models.category import Category
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.recurring_transaction import RecurringTransaction
from app.models.recurring_transaction_category_line import RecurringTransactionCategoryLine
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.user import User
from app.models.workspace import Workspace
from app.services import backup_service

pytestmark = pytest.mark.asyncio


async def _seed_money(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    categories: list[Category],
) -> None:
    """A split purchase, a split recurring bill, a mortgage payment and a reserved balance."""
    food, transport, _ = categories
    home = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Home",
        type="real_estate",
        currency="USD",
        valuation_method="manual",
    )
    session.add(home)
    await session.flush()
    checking = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0"),
        currency="USD",
    )
    loan = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Mortgage",
        type="loan",
        balance=Decimal("48802.47"),
        currency="USD",
        secured_asset_id=home.id,
    )
    session.add_all([checking, loan])
    await session.flush()
    opening = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=loan.id,
        description="Opening balance",
        amount=Decimal("48802.47"),
        currency="USD",
        date=date(2026, 1, 1),
        effective_date=date(2026, 1, 1),
        type="debit",
        source="opening_balance",
        status="posted",
    )
    payment = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=checking.id,
        description="Mortgage payment",
        amount=Decimal("232.83"),
        currency="USD",
        date=date(2026, 6, 2),
        effective_date=date(2026, 6, 2),
        type="debit",
        source="manual",
        status="posted",
    )
    recurring = RecurringTransaction(
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=checking.id,
        description="Groceries and bus pass",
        amount=Decimal("90.00"),
        currency="USD",
        type="debit",
        frequency="monthly",
        start_date=date(2026, 1, 1),
        next_occurrence=date(2026, 12, 1),
        has_category_lines=True,
    )
    reserved = AccountReservedBalance(
        workspace_id=workspace.id,
        account_id=checking.id,
        external_id="cofrinho-1",
        name="Emergency fund",
        currency="USD",
        amount=Decimal("1250.40"),
    )
    card = AccountCard(
        workspace_id=workspace.id,
        account_id=checking.id,
        masked_number="4242",
        label="Additional card",
    )
    dividend = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=checking.id,
        description="Rent from Home",
        amount=Decimal("80.00"),
        currency="USD",
        date=date(2026, 6, 5),
        effective_date=date(2026, 6, 5),
        type="credit",
        source="manual",
        status="posted",
    )
    session.add_all([opening, payment, recurring, reserved, card, dividend])
    await session.flush()
    # A payout linked to a credit, and one entered on the holding (#2457).
    session.add_all(
        [
            AssetIncome(
                workspace_id=workspace.id,
                asset_id=home.id,
                income_type="other",
                currency="USD",
                amount=Decimal("100.00"),
                tax_withheld=Decimal("20.00"),
                # Paid on the credit's date, read through it.
                date=None,
                cash_transaction_id=dividend.id,
                cash_amount=Decimal("80.00"),
                cash_basis="net",
            ),
            AssetIncome(
                workspace_id=workspace.id,
                asset_id=home.id,
                income_type="other",
                # Recorded before the asset's currency changed: the restore
                # must keep the row's own currency, not take the asset's.
                currency="EUR",
                amount=Decimal("55.55"),
                tax_withheld=Decimal("0"),
                date=date(2026, 5, 5),
                ex_date=date(2026, 5, 1),
            ),
        ]
    )
    session.add_all(
        [
            RecurringTransactionCategoryLine(
                workspace_id=workspace.id,
                recurring_transaction_id=recurring.id,
                category_id=food.id,
                amount=Decimal("60.00"),
                position=0,
            ),
            RecurringTransactionCategoryLine(
                workspace_id=workspace.id,
                recurring_transaction_id=recurring.id,
                category_id=transport.id,
                amount=Decimal("30.00"),
                position=1,
            ),
        ]
    )
    await session.commit()

    split = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": str(checking.id),
            "description": "Warehouse",
            "amount": 150.01,
            "date": "2026-10-10",
            "type": "debit",
            "currency": "USD",
            "category_lines": {
                "share_type": "exact",
                "lines": [
                    {"category_id": str(food.id), "amount": 100.01},
                    {"category_id": str(transport.id), "amount": 50},
                ],
            },
        },
    )
    assert split.status_code == 201, split.text

    breakdown = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": str(loan.id),
                    "principal_amount": 167.76,
                    "interest_amount": 65.07,
                }
            ]
        },
    )
    assert breakdown.status_code == 200, breakdown.text


async def _money(session: AsyncSession, workspace_id: uuid.UUID) -> dict:
    """Everything that adds up to money in a workspace, keyed by names, not ids."""
    session.expire_all()
    accounts = {
        a.id: a.name
        for a in (
            await session.execute(select(Account).where(Account.workspace_id == workspace_id))
        ).scalars()
    }
    categories = {
        c.id: c.name
        for c in (
            await session.execute(select(Category).where(Category.workspace_id == workspace_id))
        ).scalars()
    }
    transactions = {
        t.id: t
        for t in (
            await session.execute(
                select(Transaction).where(Transaction.workspace_id == workspace_id)
            )
        ).scalars()
    }
    balances: dict[str, Decimal] = {}
    for t in transactions.values():
        signed = t.amount if t.type == "credit" else -t.amount
        name = accounts[t.account_id]
        balances[name] = balances.get(name, Decimal("0")) + signed

    lines = sorted(
        (transactions[line.transaction_id].description, categories[line.category_id], line.amount)
        for line in (
            await session.execute(
                select(TransactionCategoryLine).where(
                    TransactionCategoryLine.workspace_id == workspace_id
                )
            )
        ).scalars()
    )
    recurring = {
        r.id: r.description
        for r in (
            await session.execute(
                select(RecurringTransaction).where(
                    RecurringTransaction.workspace_id == workspace_id
                )
            )
        ).scalars()
    }
    recurring_lines = sorted(
        (recurring[line.recurring_transaction_id], categories[line.category_id], line.amount)
        for line in (
            await session.execute(
                select(RecurringTransactionCategoryLine).where(
                    RecurringTransactionCategoryLine.workspace_id == workspace_id
                )
            )
        ).scalars()
    )
    allocations = []
    for row in (
        await session.execute(
            select(MortgagePaymentAllocation).where(
                MortgagePaymentAllocation.workspace_id == workspace_id
            )
        )
    ).scalars():
        principal_entry = transactions.get(row.loan_transaction_id)
        allocations.append(
            (
                transactions[row.payment_transaction_id].description,
                accounts[row.loan_account_id],
                row.principal_amount,
                row.interest_amount,
                principal_entry.amount if principal_entry else None,
                principal_entry.source if principal_entry else None,
            )
        )
    reserved = sorted(
        (accounts[row.account_id], row.external_id, row.name, row.currency, row.amount)
        for row in (
            await session.execute(
                select(AccountReservedBalance).where(
                    AccountReservedBalance.workspace_id == workspace_id
                )
            )
        ).scalars()
    )
    cards = sorted(
        (accounts[row.account_id], row.masked_number, row.label)
        for row in (
            await session.execute(
                select(AccountCard).where(AccountCard.workspace_id == workspace_id)
            )
        ).scalars()
    )
    assets = {
        a.id: a.name
        for a in (
            await session.execute(select(Asset).where(Asset.workspace_id == workspace_id))
        ).scalars()
    }
    incomes = sorted(
        (
            assets[row.asset_id],
            row.income_type,
            row.currency,
            row.amount,
            row.tax_withheld,
            paid_on_value(row, transactions.get(row.cash_transaction_id)),
            row.ex_date,
            transactions[row.cash_transaction_id].description if row.cash_transaction_id else "",
            row.cash_amount or Decimal("0"),
            row.cash_basis,
        )
        for row in (
            await session.execute(select(AssetIncome).where(AssetIncome.workspace_id == workspace_id))
        ).scalars()
    )
    return {
        "incomes": incomes,
        "balances": balances,
        "reserved": reserved,
        "cards": cards,
        "lines": lines,
        "recurring_lines": recurring_lines,
        "allocations": sorted(allocations),
    }


async def test_every_workspace_table_is_backed_up_or_excluded():
    assert backup_service.uncovered_workspace_tables() == set()


async def test_export_refuses_a_partial_archive(client: AsyncClient, auth_headers, monkeypatch):
    excluded = dict(backup_service.EXCLUDED_WORKSPACE_TABLES)
    excluded.pop("ui_layouts")
    monkeypatch.setattr(backup_service, "EXCLUDED_WORKSPACE_TABLES", excluded)

    plain = await client.get("/api/export/backup", headers=auth_headers)
    protected = await client.post("/api/export/backup", json={}, headers=auth_headers)

    for response in (plain, protected):
        assert response.status_code == 500
        assert "ui_layouts" in response.json()["detail"]


async def test_round_trip_into_a_new_workspace_keeps_every_amount(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_categories,
):
    await _seed_money(client, auth_headers, session, test_user, test_workspace, test_categories)
    ws_id = test_workspace.id
    before = await _money(session, ws_id)
    await session.refresh(test_workspace)
    assert len(before["lines"]) == 2
    assert len(before["recurring_lines"]) == 2
    assert before["allocations"][0][4] == Decimal("167.76")
    assert before["allocations"][0][5] == MORTGAGE_PRINCIPAL_SOURCE
    assert before["cards"] == [("Checking", "4242", "Additional card")]
    assert len(before["incomes"]) == 2
    # The linked payout reads its date from the credit, before and after.
    assert ("Home", "other", "USD", Decimal("100.00"), Decimal("20.00"), date(2026, 6, 5)) in [
        row[:6] for row in before["incomes"]
    ]
    assert before["reserved"] == [("Checking", "cofrinho-1", "Emergency fund", "USD", Decimal("1250.40"))]

    archive = await client.get("/api/export/backup", headers=auth_headers)
    assert archive.status_code == 200
    restored = await client.post(
        "/api/backups/restore-upload",
        files={"file": ("backup.zip", archive.content, "application/zip")},
        data={"content": "both", "mode": "new_workspace"},
        headers=auth_headers,
    )
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["restored_counts"]["transaction_category_lines"] == 2
    assert body["restored_counts"]["recurring_transaction_category_lines"] == 2
    assert body["restored_counts"]["mortgage_payment_allocations"] == 1

    after = await _money(session, uuid.UUID(body["workspace_id"]))
    assert after == before


async def test_round_trip_keeps_split_suggestions_and_how_they_were_answered(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """A dismissed suggestion must stay dismissed, or the same jump comes back."""
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Lyxor",
        type="stock", currency="EUR", valuation_method="market_price", ticker="LYP5.DE",
        units=Decimal("1.63"), position=0,
    )
    session.add(asset)
    await session.flush()
    asset_id = asset.id
    answered_at = datetime(2026, 11, 3, 9, 30, tzinfo=timezone.utc)
    split = AssetTransaction(
        asset_id=asset.id, workspace_id=test_workspace.id, kind="split", quantity=Decimal("0"),
        price=Decimal("0"), fee=Decimal("0"), date=date(2026, 8, 1), old_units=2, new_units=3, source="manual",
    )
    session.add(split)
    await session.flush()
    split_id = split.id
    undo = {
        "status": "pending", "resolved_at": None, "split": ["2026-08-01", "1.5"], "last_price": None,
        "prices": [["2026-08-01", "497.92", "331.946667"]],
    }
    for day, old, new, source, status, resolved in [
        (date(2026, 10, 27), 1, 100, "estimated", "pending", None),
        (date(2026, 9, 1), 1, 10, "listed", "dismissed", answered_at),
        (date(2026, 8, 1), 2, 3, "listed", "accepted", answered_at),
    ]:
        session.add(
            AssetSplitSuggestion(
                workspace_id=test_workspace.id, asset_id=asset.id, ticker="LYP5.DE", date=day,
                old_units=old, new_units=new, source=source, status=status,
                price_before=Decimal("497.92"), price_after=Decimal("5.000000"), resolved_at=resolved,
                split_id=split_id if status == "accepted" else None, undo=undo if status == "accepted" else None,
            )
        )
    await session.commit()

    archive = await client.get("/api/export/backup", headers=auth_headers)
    assert archive.status_code == 200
    restored_id = await _restore_into_a_new_workspace(client, auth_headers, archive.content)

    session.expire_all()
    rows = (
        await session.execute(
            select(AssetSplitSuggestion, Asset)
            .join(Asset, Asset.id == AssetSplitSuggestion.asset_id)
            .where(AssetSplitSuggestion.workspace_id == restored_id)
            .order_by(AssetSplitSuggestion.date)
        )
    ).all()
    assert [
        (a.name, s.date, s.old_units, s.new_units, s.source, s.status, s.price_before, s.price_after, s.ticker,
         s.resolved_at is not None)
        for s, a in rows
    ] == [
        ("Lyxor", date(2026, 8, 1), 2, 3, "listed", "accepted", Decimal("497.92"), Decimal("5"), "LYP5.DE", True),
        ("Lyxor", date(2026, 9, 1), 1, 10, "listed", "dismissed", Decimal("497.92"), Decimal("5"), "LYP5.DE", True),
        ("Lyxor", date(2026, 10, 27), 1, 100, "estimated", "pending", Decimal("497.92"), Decimal("5"), "LYP5.DE", False),
    ]
    assert all(a.workspace_id == restored_id and a.id != asset_id for _, a in rows)
    # The answered one points at the restored split, and can still be taken back.
    restored_split = await session.scalar(
        select(AssetTransaction.id).where(AssetTransaction.workspace_id == restored_id)
    )
    assert restored_split not in (None, split_id)
    assert [(s.split_id, s.undo) for s, _ in rows] == [(restored_split, undo), (None, None), (None, None)]


async def test_round_trip_into_the_current_workspace_keeps_every_amount(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_categories,
):
    await _seed_money(client, auth_headers, session, test_user, test_workspace, test_categories)
    ws_id = test_workspace.id
    user_id = test_user.id
    before = await _money(session, ws_id)
    await session.refresh(test_workspace)

    data = await backup_service.build_backup_zip(session, test_workspace)
    await backup_service.restore_backup_bytes(
        session,
        data=data,
        target_user_id=user_id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.both,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    assert await _money(session, ws_id) == before


@pytest.mark.parametrize("currency,marked", [("ILA", False), ("ILS", True), ("ILS", False)])
async def test_restore_keeps_tase_prices_and_history_in_shekels(
    session, test_user, test_workspace, currency, marked,
):
    asset_id = str(uuid.uuid4())
    old = currency == "ILA"
    holding = {
        "id": asset_id, "name": "Teva", "type": "stock", "ticker": "TEVA.TA",
        "currency": currency, "last_price": "6540" if old else "65.40",
        "units": "10", "growth_type": "percentage", "growth_rate": "2",
    }
    if not old:
        holding["legacy_agorot_imports"] = marked
    child = {"asset_id": asset_id, "date": "2026-01-15"}
    archive = backup_service.build_backup_archive({
        "metadata.json": {
            "format_version": backup_service.FORMAT_VERSION, "content": "data",
            "workspace_id": str(test_workspace.id), "workspace_name": test_workspace.name,
            "entity_counts": {"assets": 1, "asset_values": 1, "asset_transactions": 1},
        },
        "assets.json": [holding],
        "asset_values.json": [{
            **child, "amount": "65400" if old else "654", "price": holding["last_price"],
        }],
        "asset_transactions.json": [{
            **child, "kind": "buy", "quantity": "10", "price": "6000" if old else "60",
            "fee": "50" if old else "0.50",
            **({"source_currency": "ILA", "source_price": "6000"} if marked else {}),
        }],
    })
    result = await backup_service.restore_backup_bytes(
        session, data=archive, target_user_id=test_user.id, current_workspace=test_workspace,
        content=backup_service.BackupContent.data, mode=backup_service.BackupRestoreMode.new_workspace,
    )
    asset = (await session.scalars(select(Asset).where(Asset.workspace_id == result.workspace_id))).one()
    trade = (await session.scalars(select(AssetTransaction).where(AssetTransaction.asset_id == asset.id))).one()
    value = (await session.scalars(select(AssetValue).where(AssetValue.asset_id == asset.id))).one()
    assert (asset.currency, asset.legacy_agorot_imports, asset.last_price) == (
        "ILS", old or marked, Decimal("65.40"),
    )
    assert (asset.units, asset.growth_rate) == (10, 2)
    assert (value.amount, value.price) == (654, Decimal("65.40"))
    assert (trade.quantity, trade.price, trade.fee) == (10, 60, Decimal("0.50"))
    assert (trade.source_currency, trade.source_price) == (
        ("ILA", 6000) if old or marked else (None, None)
    )


async def test_configuration_restore_keeps_the_splits_of_existing_transactions(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_categories,
):
    await _seed_money(client, auth_headers, session, test_user, test_workspace, test_categories)
    ws_id = test_workspace.id
    user_id = test_user.id
    before = await _money(session, ws_id)
    await session.refresh(test_workspace)

    data = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.configuration
    )
    await backup_service.restore_backup_bytes(
        session,
        data=data,
        target_user_id=user_id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.configuration,
        mode=backup_service.BackupRestoreMode.current_workspace,
        confirmation="RESTORE",
    )

    assert await _money(session, ws_id) == before


async def test_configuration_restore_refuses_to_orphan_a_split(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_categories,
):
    await _seed_money(client, auth_headers, session, test_user, test_workspace, test_categories)
    ws_id = test_workspace.id
    user_id = test_user.id
    data = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.configuration
    )

    # A category created after the backup, used by a split the backup cannot know.
    food_id = test_categories[0].id
    newer = Category(user_id=user_id, workspace_id=ws_id, name="Newer")
    session.add(newer)
    await session.commit()
    checking_id = await session.scalar(
        select(Account.id).where(Account.workspace_id == ws_id, Account.name == "Checking")
    )
    split = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": str(checking_id),
            "description": "Later split",
            "amount": 20,
            "date": "2026-10-12",
            "type": "debit",
            "currency": "USD",
            "category_lines": {
                "share_type": "exact",
                "lines": [
                    {"category_id": str(food_id), "amount": 10},
                    {"category_id": str(newer.id), "amount": 10},
                ],
            },
        },
    )
    assert split.status_code == 201, split.text
    before = await _money(session, ws_id)
    await session.refresh(test_workspace)

    with pytest.raises(Exception) as refused:
        await backup_service.restore_backup_bytes(
            session,
            data=data,
            target_user_id=user_id,
            current_workspace=test_workspace,
            content=backup_service.BackupContent.configuration,
            mode=backup_service.BackupRestoreMode.current_workspace,
            confirmation="RESTORE",
        )
    assert "split uses a category" in str(getattr(refused.value, "detail", refused.value))
    assert await _money(session, ws_id) == before


def _patch_archive(
    data: bytes, *, format_version: str, entity: str | None = None, rows: list | None = None
) -> bytes:
    """Rewrite an exported archive's version and, optionally, one entity file."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                payload = source.read(name)
                if name == "metadata.json":
                    metadata = json.loads(payload)
                    metadata["format_version"] = format_version
                    payload = json.dumps(metadata).encode()
                elif entity is not None and name == f"{entity}.json" and rows is not None:
                    payload = json.dumps(rows).encode()
                target.writestr(name, payload)
    return output.getvalue()


async def _restore_into_a_new_workspace(
    client: AsyncClient, auth_headers, data: bytes
) -> uuid.UUID:
    restored = await client.post(
        "/api/backups/restore-upload",
        files={"file": ("backup.zip", data, "application/zip")},
        data={"content": "both", "mode": "new_workspace"},
        headers=auth_headers,
    )
    assert restored.status_code == 200, restored.text
    return uuid.UUID(restored.json()["workspace_id"])


async def _budget_rows(
    session: AsyncSession, workspace_id: uuid.UUID
) -> list[tuple[Decimal, str | None]]:
    session.expire_all()
    rows = (
        await session.execute(select(Budget).where(Budget.workspace_id == workspace_id))
    ).scalars()
    return sorted((row.amount, row.currency) for row in rows)


async def test_older_backup_gives_a_budget_its_owner_display_currency(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_categories,
):
    """A backup written before 1.2 carries 'BRL' on every limit.

    Restored into a workspace whose owner reads money in USD, that stale label
    turned 1,800 into R$ 1,800 converted instead of $ 1,800 and moved the
    budget's percentage with it. The restore has to stamp the owner's currency,
    the same rule migration 125 applied to the rows already in the database.
    """
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    budget = Budget(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        category_id=test_categories[0].id,
        amount=Decimal("1800"),
        month=date(2026, 1, 1),
        currency="BRL",
    )
    session.add(budget)
    await session.commit()

    archive = await client.get("/api/export/backup", headers=auth_headers)
    assert archive.status_code == 200
    legacy = _patch_archive(archive.content, format_version="1.1")

    restored_workspace_id = await _restore_into_a_new_workspace(client, auth_headers, legacy)

    assert await _budget_rows(session, restored_workspace_id) == [(Decimal("1800.00"), "USD")]


async def test_round_trip_keeps_the_currency_a_budget_was_typed_in(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    test_categories,
):
    """From format 1.2 on, the archive already says how each limit was typed."""
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    budget = Budget(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        category_id=test_categories[0].id,
        amount=Decimal("900"),
        month=date(2026, 2, 1),
        currency="EUR",
    )
    session.add(budget)
    await session.commit()

    archive = await client.get("/api/export/backup", headers=auth_headers)
    assert archive.status_code == 200
    assert backup_service.FORMAT_VERSION == "1.6"

    restored_workspace_id = await _restore_into_a_new_workspace(
        client, auth_headers, archive.content
    )

    assert await _budget_rows(session, restored_workspace_id) == [(Decimal("900.00"), "EUR")]


async def test_a_backup_from_a_newer_release_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    """A newer format can hold tables this release does not know: restoring
    it would leave them out and still report success."""
    archive = await client.get("/api/export/backup", headers=auth_headers)
    assert archive.status_code == 200
    newer = _patch_archive(archive.content, format_version="99.0")

    restored = await client.post(
        "/api/backups/restore-upload",
        files={"file": ("backup.zip", newer, "application/zip")},
        data={"content": "both", "mode": "new_workspace"},
        headers=auth_headers,
    )

    assert restored.status_code == 400
    assert "newer Securo" in restored.json()["detail"]
