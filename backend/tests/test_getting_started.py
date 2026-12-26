"""The first steps on the dashboard, read from the workspace's own rows."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.budget import Budget
from app.models.goal import Goal
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.models.workspace_invitation import WorkspaceInvitation

URL = "/api/dashboard/getting-started"


def _wallet(user: User, workspace: Workspace, **overrides) -> Account:
    values = dict(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Wallet",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    values.update(overrides)
    return Account(**values)


@pytest.mark.asyncio
async def test_a_new_workspace_has_taken_no_step(client, session, test_user, test_workspace, auth_headers):
    # What every sign-up path seeds: one empty wallet.
    session.add(_wallet(test_user, test_workspace))
    await session.commit()

    response = await client.get(URL, headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {
        "accounts": False,
        "transactions": False,
        "bank_connection": False,
        "budget": False,
        "goal": False,
        "shared": False,
    }


@pytest.mark.asyncio
async def test_a_second_account_or_an_opening_balance_counts(client, session, test_user, test_workspace, auth_headers):
    session.add(_wallet(test_user, test_workspace))
    await session.commit()
    assert (await client.get(URL, headers=auth_headers)).json()["accounts"] is False

    session.add(_wallet(test_user, test_workspace, name="Savings"))
    await session.commit()
    assert (await client.get(URL, headers=auth_headers)).json()["accounts"] is True


@pytest.mark.asyncio
async def test_an_opening_balance_on_the_wallet_counts(client, session, test_user, test_workspace, auth_headers):
    session.add(_wallet(test_user, test_workspace, balance=Decimal("120.00")))
    await session.commit()

    assert (await client.get(URL, headers=auth_headers)).json()["accounts"] is True


@pytest.mark.asyncio
async def test_a_closed_second_account_does_not_count(client, session, test_user, test_workspace, auth_headers):
    session.add(_wallet(test_user, test_workspace))
    session.add(_wallet(test_user, test_workspace, name="Old card", is_closed=True))
    await session.commit()

    assert (await client.get(URL, headers=auth_headers)).json()["accounts"] is False


@pytest.mark.asyncio
async def test_transactions_budget_goal_and_connection(
    client, session, test_user, test_workspace, test_transactions, test_categories, auth_headers
):
    session.add(
        Budget(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            category_id=test_categories[0].id,
            amount=Decimal("500"),
            month=date(2026, 1, 1),
        )
    )
    session.add(
        Goal(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Trip",
            target_amount=Decimal("3000"),
            currency="BRL",
        )
    )
    await session.commit()

    body = (await client.get(URL, headers=auth_headers)).json()

    # test_transactions comes with a connected account.
    assert body["transactions"] is True
    assert body["bank_connection"] is True
    assert body["accounts"] is True
    assert body["budget"] is True
    assert body["goal"] is True


@pytest.mark.asyncio
async def test_a_waiting_invitation_or_another_member_shares_the_workspace(
    client, session, test_user, test_workspace, auth_headers
):
    now = datetime.now(timezone.utc)
    expired = WorkspaceInvitation(
        workspace_id=test_workspace.id,
        email="late@example.com",
        role="viewer",
        token_hash="a" * 64,
        expires_at=now - timedelta(days=1),
    )
    revoked = WorkspaceInvitation(
        workspace_id=test_workspace.id,
        email="no@example.com",
        role="viewer",
        token_hash="b" * 64,
        expires_at=now + timedelta(days=7),
        revoked_at=now,
    )
    session.add_all([expired, revoked])
    await session.commit()
    assert (await client.get(URL, headers=auth_headers)).json()["shared"] is False

    session.add(
        WorkspaceInvitation(
            workspace_id=test_workspace.id,
            email="partner@example.com",
            role="editor",
            token_hash="c" * 64,
            expires_at=now + timedelta(days=7),
        )
    )
    await session.commit()
    assert (await client.get(URL, headers=auth_headers)).json()["shared"] is True


@pytest.mark.asyncio
async def test_another_member_counts(client, session, test_user, test_workspace, auth_headers):
    other = User(
        id=uuid.uuid4(), email="other@example.com", hashed_password="x", is_active=True, is_verified=True
    )
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=test_workspace.id, user_id=other.id, role="viewer"))
    await session.commit()

    assert (await client.get(URL, headers=auth_headers)).json()["shared"] is True


@pytest.mark.asyncio
async def test_rows_in_another_workspace_do_not_count(client, session, test_user, test_workspace, auth_headers):
    elsewhere = Workspace(
        id=uuid.uuid4(), name="Elsewhere", kind="personal", created_by_user_id=test_user.id, default_currency="BRL"
    )
    session.add(elsewhere)
    await session.flush()
    session.add(_wallet(test_user, test_workspace))
    second = _wallet(test_user, elsewhere, name="Other")
    session.add_all([_wallet(test_user, elsewhere), second])
    await session.flush()
    session.add(
        Transaction(
            user_id=test_user.id,
            workspace_id=elsewhere.id,
            account_id=second.id,
            description="Coffee",
            amount=Decimal("4.50"),
            date=date(2026, 1, 2),
            type="debit",
            source="manual",
            currency="BRL",
        )
    )
    await session.commit()

    body = (await client.get(URL, headers=auth_headers)).json()
    assert body["accounts"] is False
    assert body["transactions"] is False


@pytest.mark.asyncio
async def test_a_viewer_reads_it_too(client, viewer_auth_headers):
    assert (await client.get(URL, headers=viewer_auth_headers)).status_code == 200


@pytest.mark.asyncio
async def test_a_closed_account_with_a_balance_does_not_count(client, session, test_user, test_workspace, auth_headers):
    session.add(_wallet(test_user, test_workspace, balance=Decimal("80.00"), is_closed=True))
    await session.commit()

    assert (await client.get(URL, headers=auth_headers)).json()["accounts"] is False
