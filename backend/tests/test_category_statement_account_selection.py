"""Category statement: an explicit account selection overrides the preference.

The statement is a line-based P&L report. A flagged account stays out of the
implicit rollup, but selecting it explicitly must return its category parts,
including both halves of a split. These tests are RED against the integrated
pre-correction candidate for the explicit flagged case.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.services.category_statement_service import get_category_statement


def _account(session: AsyncSession, user_id, name, flagged=False) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        name=name,
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
        exclude_from_reports=flagged,
    )
    session.add(account)
    return account


def _txn(user_id, account, amount, day, category_id=None, lines=None) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        account_id=account.id,
        category_id=category_id,
        description="Statement row",
        amount=Decimal(amount),
        date=day,
        type="debit",
        source="manual",
        has_category_lines=bool(lines),
    )
    if lines:
        tx.category_lines = [
            TransactionCategoryLine(
                id=uuid.uuid4(),
                category_id=category_id_,
                amount=Decimal(line_amount),
                share_type="exact",
                position=position,
            )
            for position, (category_id_, line_amount) in enumerate(lines)
        ]
    return tx


@pytest.mark.asyncio
async def test_explicit_flagged_statement_includes_split_parts(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    food, other = test_categories[0], test_categories[1]
    included = _account(session, test_user.id, "Included")
    flagged = _account(session, test_user.id, "Flagged", flagged=True)
    session.add_all([included, flagged])
    await session.flush()
    session.add(_txn(test_user.id, included, "100", date(2025, 2, 10), food.id))
    session.add(
        _txn(
            test_user.id,
            flagged,
            "100",
            date(2025, 2, 11),
            lines=[(food.id, "60"), (other.id, "40")],
        )
    )
    await session.commit()

    async def statement(**kwargs):
        return await get_category_statement(
            session,
            test_workspace.id,
            test_user.id,
            date(2025, 2, 1),
            months=1,
            primary_currency="BRL",
            **kwargs,
        )

    implicit = await statement()
    assert implicit.expenses.totals == [-100.0]

    # Positive controls: explicit included selection, explicit empty, and an
    # unknown selection keep their current meanings.
    explicit_included = await statement(account_ids=[included.id])
    assert explicit_included.expenses.totals == [-100.0]
    assert {row.key: row.values for row in explicit_included.expenses.rows} == {
        str(food.id): [-100.0]
    }
    empty = await statement(account_ids=[])
    assert empty.expenses.totals == [0.0]
    assert empty.expenses.rows == []
    unknown = await statement(account_ids=[uuid.uuid4()])
    assert unknown.expenses.totals == [0.0]
    assert unknown.expenses.rows == []

    explicit_flagged = await statement(account_ids=[flagged.id])
    # RED against pre-correction: ([0.0], {}) because the implicit preference
    # is applied even though the account was selected explicitly.
    assert (
        explicit_flagged.expenses.totals,
        {row.key: row.values for row in explicit_flagged.expenses.rows},
    ) == ([-100.0], {str(food.id): [-60.0], str(other.id): [-40.0]})
