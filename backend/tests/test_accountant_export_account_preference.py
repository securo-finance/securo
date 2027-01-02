"""Accountant bundle: ledger rows stay whole, the P&L follows the preference.

transactions.csv is a ledger: it keeps the flagged account's rows. The
aggregated profit-and-loss.csv is a rollup: it applies the implicit exclusion.
RED against the integrated pre-correction candidate for the P&L figures.
"""

import csv
import io
import uuid
import zipfile
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.core.workspace_context import WorkspaceContext
from app.models.account import Account
from app.models.transaction import Transaction
from app.models.workspace import WorkspaceMember
from app.services.accountant_export_service import (
    PROFIT_AND_LOSS_FILE,
    TRANSACTIONS_FILE,
    build_accountant_export,
)


def _debit(user_id, workspace_id, account, amount, category_id, day):
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        category_id=category_id,
        description="Same-category debit",
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency="BRL",
        date=day,
        effective_date=day,
        type="debit",
        source="manual",
        status="posted",
        created_at=datetime.now(timezone.utc),
    )


def _read_csv(data: bytes, name: str) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        text = archive.read(name).decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text), delimiter=";"))


@pytest.mark.asyncio
async def test_accountant_bundle_ledger_keeps_rows_and_pnl_omits_flagged(
    session, test_user, test_workspace, test_categories
):
    food = test_categories[0]
    member = await session.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == test_workspace.id,
            WorkspaceMember.user_id == test_user.id,
        )
    )
    ctx = WorkspaceContext(workspace=test_workspace, member=member, user=test_user)
    included = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Included", type="checking", balance=Decimal("0"), currency="BRL",
    )
    flagged = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Flagged", type="checking", balance=Decimal("0"), currency="BRL",
        exclude_from_reports=True,
    )
    session.add_all([included, flagged])
    await session.flush()
    day = app_today()
    session.add_all(
        [
            _debit(test_user.id, test_workspace.id, included, "30.00", food.id, day),
            _debit(test_user.id, test_workspace.id, flagged, "70.00", food.id, day),
        ]
    )
    await session.commit()

    archive = await build_accountant_export(session, ctx, day, day)

    ledger = _read_csv(archive, TRANSACTIONS_FILE)
    assert ledger[0][1] == "Account"
    ledger_amounts = {row[1]: (row[2], row[4]) for row in ledger[1:]}
    assert ledger_amounts == {
        "Flagged": ("-70,00", food.name),
        "Included": ("-30,00", food.name),
    }

    pnl = _read_csv(archive, PROFIT_AND_LOSS_FILE)
    by_key = {(row[0], row[1]): row[2] for row in pnl[1:]}
    # RED against pre-correction: expense reads 100,00 and result -100,00.
    assert by_key[("expense", food.name)] == "30,00"
    assert by_key[("result", "")] == "-30,00"

    # Positive control: unflagging changes the P&L to the full books without
    # rewriting either ledger row.
    flagged.exclude_from_reports = False
    await session.commit()
    restored = await build_accountant_export(session, ctx, day, day)
    restored_pnl = _read_csv(restored, PROFIT_AND_LOSS_FILE)
    restored_by_key = {(row[0], row[1]): row[2] for row in restored_pnl[1:]}
    assert restored_by_key[("expense", food.name)] == "100,00"
    assert restored_by_key[("result", "")] == "-100,00"
    restored_ledger = _read_csv(restored, TRANSACTIONS_FILE)
    assert {row[1]: row[2] for row in restored_ledger[1:]} == {
        "Flagged": "-70,00",
        "Included": "-30,00",
    }
