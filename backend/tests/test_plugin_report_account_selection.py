"""Declarative plugin reports must honor explicit account selection.

An implicit report omits a flagged account's money entirely. Selecting that
account explicitly restores its gross amount *and* its owner-share offsets, so
the row is the same net figure the other reports show. RED against the
integrated pre-correction candidate for the implicit total.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.plugins.manifest import parse_manifest
from app.services import plugin_report_service
from tests.test_report_plugins import _manifest


async def _scene(session, test_user, test_workspace):
    included = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Included",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    flagged = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Flagged",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
        exclude_from_reports=True,
    )
    session.add_all([included, flagged])
    await session.flush()

    group = Group(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Shared",
        default_currency="BRL",
    )
    session.add(group)
    await session.flush()
    me = GroupMember(
        id=uuid.uuid4(), workspace_id=test_workspace.id, group_id=group.id,
        name="Me", linked_user_id=test_user.id, is_self=True,
    )
    friend = GroupMember(
        id=uuid.uuid4(), workspace_id=test_workspace.id, group_id=group.id,
        name="Friend",
    )
    session.add_all([me, friend])
    await session.flush()

    for account, amount, owed_back, share in (
        (included, "100.00", "20.00", "80.00"),
        (flagged, "70.00", "15.00", "55.00"),
    ):
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=account.id,
            description=f"{account.name} expense",
            amount=Decimal(amount),
            amount_primary=Decimal(amount),
            currency="BRL",
            date=app_today(),
            type="debit",
            source="manual",
            status="posted",
            created_at=datetime.now(timezone.utc),
        )
        session.add(tx)
        await session.flush()
        session.add_all(
            [
                TransactionSplit(
                    id=uuid.uuid4(), transaction_id=tx.id, workspace_id=test_workspace.id,
                    group_member_id=me.id, share_amount=Decimal(share),
                ),
                TransactionSplit(
                    id=uuid.uuid4(), transaction_id=tx.id, workspace_id=test_workspace.id,
                    group_member_id=friend.id, share_amount=Decimal(owed_back),
                ),
            ]
        )
    await session.commit()
    return included, flagged


@pytest.mark.asyncio
async def test_plugin_report_implicit_and_explicit_accounts(session, test_user, test_workspace):
    included, flagged = await _scene(session, test_user, test_workspace)
    manifest = parse_manifest(
        _manifest(
            {
                "key": "by-account",
                "name": {"en": "By account"},
                "measure": "expenses",
                "group_by": "account",
                "chart": "table",
            }
        )
    )
    report = manifest.contributes.reports[0]

    async def total(account_ids):
        result = await plugin_report_service.run_report(
            session,
            test_workspace.id,
            test_user.id,
            manifest,
            report,
            app_today(),
            app_today(),
            account_ids,
        )
        return float(result.total)

    # RED against pre-correction: 135.00, because the flagged account's gross
    # amount is summed even though it should not participate implicitly.
    assert await total(None) == 80.0

    # Positive controls: explicit selection of both accounts and a foreign
    # selector keep their current meanings.
    assert await total([included.id, flagged.id]) == 135.0
    assert await total([uuid.uuid4()]) == 0.0

    # RED against pre-correction: 0.0, because the gross amount applies the
    # implicit preference even though the account was selected explicitly.
    assert await total([flagged.id]) == 55.0
    assert await total([included.id]) == 80.0

    # Positive control: unflagging makes the implicit total equal "both".
    flagged.exclude_from_reports = False
    await session.commit()
    assert await total(None) == 135.0
