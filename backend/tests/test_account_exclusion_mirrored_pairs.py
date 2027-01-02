"""F3 preservation contrast: mirrored transfer-like legs across the flag boundary.

The accepted design pairs on the selected population. Implicit selection is
the included-only population; an explicit included selector must produce the
same one-sided investment flow. Selecting both accounts must still cancel the
two legs. This test records observed behavior and does not propose a new
pairing algorithm.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.services.report_service import get_income_expenses_report

WHEN = date(2026, 11, 10)


async def _account(session, user, workspace, name: str, *, flagged: bool) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name=name, type="checking", balance=Decimal("0.00"),
        currency="BRL", exclude_from_reports=flagged,
    )
    session.add(account)
    await session.flush()
    return account


async def _leg(session, user, workspace, account, category, amount, txn_type) -> None:
    session.add(Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        account_id=account.id, category_id=category.id,
        description="Synthetic mirrored movement",
        amount=Decimal(amount), amount_primary=Decimal(amount),
        currency="BRL", date=WHEN, effective_date=WHEN,
        type=txn_type, source="manual", status="posted",
        created_at=datetime.now(timezone.utc),
    ))


async def _report(session, user, workspace, account_ids=None):
    return await get_income_expenses_report(
        session, workspace.id, user.id, interval="monthly",
        start_date=WHEN.replace(day=1), end_date=WHEN.replace(day=30),
        currency="BRL", account_ids=account_ids,
    )


def _investments(report) -> list[float]:
    return [
        item.value for item in report.composition
        if item.group == "investments"
    ]


async def test_implicit_equals_explicit_included_and_both_accounts_cancel(
    session, test_user, test_workspace
):
    category = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Synthetic investment movement", icon="chart", color="#0EA5E9",
        treat_as_transfer=True,
    )
    session.add(category)
    await session.flush()
    included = await _account(session, test_user, test_workspace, "Included movement account", flagged=False)
    flagged = await _account(session, test_user, test_workspace, "Flagged movement account", flagged=True)
    # Equal and opposite legs on different accounts, same category and date.
    await _leg(session, test_user, test_workspace, included, category, "1000.00", "debit")
    await _leg(session, test_user, test_workspace, flagged, category, "1000.00", "credit")
    await session.commit()

    implicit = await _report(session, test_user, test_workspace)
    explicit_included = await _report(session, test_user, test_workspace, [included.id])
    explicit_both = await _report(session, test_user, test_workspace, [included.id, flagged.id])

    # Implicit participation removed the flagged credit, so the included debit
    # remains one-sided; the exact explicit included selector has that same
    # one-sided population and must produce the same flow.
    assert _investments(implicit) == pytest.approx([1000.0])
    assert _investments(explicit_included) == pytest.approx(_investments(implicit))
    # Selecting both accounts restores the pair, which must cancel.
    assert _investments(explicit_both) == []
