"""The person being paid back picks the account the settlement credit lands
on, instead of the first checking/savings account found (#1143)."""

import uuid
from datetime import date
from decimal import Decimal

import bcrypt as _bcrypt
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.group_settlement import GroupSettlementCreate
from app.services import group_service, settlement_service, workspace_service


def _account(user_id, workspace_id, name, **extra):
    return Account(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id, name=name,
        type=extra.pop("type", "checking"), balance=Decimal("0"), currency="USD", **extra,
    )


async def _group_paying_me_back(session, user_id, workspace_id):
    """A group in the workspace where its owner is the self-member being paid."""
    group = await group_service.create_group(
        session, workspace_id, user_id, GroupCreate(name=f"G-{uuid.uuid4().hex[:6]}")
    )
    me = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Me", is_self=True)
    )
    friend = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Friend")
    )
    assert me is not None and friend is not None
    return group, me, friend


async def _other_user(session, email):
    user = User(
        id=uuid.uuid4(), email=email,
        hashed_password=_bcrypt.hashpw(b"x", _bcrypt.gensalt()).decode(),
        is_active=True, is_superuser=False, is_verified=True,
        preferences={"currency_display": "USD"},
    )
    session.add(user)
    await session.flush()
    workspace = await workspace_service.create_personal_workspace_for_user(
        session, user, commit=True
    )
    return user, workspace


def _payload(friend, me, **extra):
    return GroupSettlementCreate(
        from_member_id=friend.id, to_member_id=me.id, amount=Decimal("1234.56"),
        currency="USD", date=date(2026, 12, 1), **extra,
    )


async def _settlement_count(session) -> int:
    return await session.scalar(select(func.count()).select_from(GroupSettlement))


@pytest.mark.asyncio
async def test_receiver_credit_lands_on_the_account_they_pick(
    session: AsyncSession, test_user, test_workspace
):
    default = _account(test_user.id, test_workspace.id, "AAA Wallet")
    picked = _account(test_user.id, test_workspace.id, "ZZZ Bank", type="savings")
    session.add_all([default, picked])
    await session.flush()
    group, me, friend = await _group_paying_me_back(session, test_user.id, test_workspace.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        _payload(friend, me, receiver_account_id=picked.id),
    )

    assert s is not None
    tx = await session.get(Transaction, s.receiver_transaction_id)
    assert tx is not None
    assert tx.account_id == picked.id
    assert tx.workspace_id == test_workspace.id
    assert tx.user_id == test_user.id
    assert tx.type == "credit"
    assert tx.source == "settlement"
    assert tx.amount == Decimal("1234.56")
    assert tx.currency == "USD"
    assert tx.date == date(2026, 12, 1)
    # Nothing is debited on the payer's side: the friend has no account here.
    assert s.transaction_id is None


@pytest.mark.asyncio
async def test_a_picked_credit_card_books_the_credit_on_its_bill(
    session: AsyncSession, test_user, test_workspace
):
    card = _account(
        test_user.id, test_workspace.id, "Card", type="credit_card",
        statement_close_day=25, payment_due_day=10,
    )
    session.add(card)
    await session.flush()
    group, me, friend = await _group_paying_me_back(session, test_user.id, test_workspace.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        _payload(friend, me, receiver_account_id=card.id),
    )

    assert s is not None
    tx = await session.get(Transaction, s.receiver_transaction_id)
    assert tx is not None
    assert tx.date == date(2026, 12, 1)
    assert tx.effective_date == date(2027, 1, 10)


@pytest.mark.asyncio
async def test_receiver_account_through_the_api(
    client, auth_headers, session: AsyncSession, test_user, test_workspace
):
    picked = _account(test_user.id, test_workspace.id, "ZZZ Bank")
    session.add_all([_account(test_user.id, test_workspace.id, "AAA Wallet"), picked])
    await session.flush()
    group, me, friend = await _group_paying_me_back(session, test_user.id, test_workspace.id)
    await session.commit()

    response = await client.post(
        f"/api/groups/{group.id}/settlements",
        headers=auth_headers,
        json={
            "from_member_id": str(friend.id), "to_member_id": str(me.id),
            "amount": "10.05", "currency": "USD", "date": "2026-12-01",
            "receiver_account_id": str(picked.id),
        },
    )

    assert response.status_code == 201, response.text
    tx = await session.get(Transaction, uuid.UUID(response.json()["receiver_transaction_id"]))
    assert tx is not None
    assert tx.account_id == picked.id
    assert tx.amount == Decimal("10.05")


@pytest.mark.asyncio
async def test_receiver_account_refused_when_the_caller_is_not_the_receiver(
    session: AsyncSession, test_user, test_workspace
):
    """The owner records a payment they made to a linked member: the credit
    is the other person's, so the owner can't steer it to an account."""
    receiver, _ = await _other_user(session, "rx-not-caller@example.com")
    mine = _account(test_user.id, test_workspace.id, "Mine")
    session.add(mine)
    await session.flush()
    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="NotReceiver")
    )
    me = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Me", is_self=True)
    )
    bob = await group_service.create_member(
        session, group.id, test_workspace.id,
        GroupMemberCreate(name="Bob", linked_user_id=receiver.id),
    )
    assert me is not None and bob is not None

    with pytest.raises(ValueError, match="Only the receiver"):
        await settlement_service.create_settlement(
            session, group.id, test_workspace.id, test_user.id,
            GroupSettlementCreate(
                from_member_id=me.id, to_member_id=bob.id, amount=Decimal("5.00"),
                currency="USD", date=date(2026, 12, 1), receiver_account_id=mine.id,
            ),
        )
    assert await _settlement_count(session) == 0


@pytest.mark.asyncio
async def test_receiver_account_refused_with_a_linked_credit(
    session: AsyncSession, test_user, test_workspace
):
    picked = _account(test_user.id, test_workspace.id, "Bank")
    session.add(picked)
    await session.flush()
    group, me, friend = await _group_paying_me_back(session, test_user.id, test_workspace.id)

    with pytest.raises(ValueError, match="not both"):
        await settlement_service.create_settlement(
            session, group.id, test_workspace.id, test_user.id,
            _payload(friend, me, receiver_account_id=picked.id,
                     receiver_transaction_id=uuid.uuid4()),
        )
    assert await _settlement_count(session) == 0


@pytest.mark.asyncio
async def test_receiver_account_must_be_the_receivers_own_open_account_here(
    session: AsyncSession, test_user, test_workspace
):
    """Another member's account in this workspace, the receiver's own account
    in another workspace, a closed account and an unknown id are all refused,
    and nothing is written for any of them."""
    housemate, _ = await _other_user(session, "rx-housemate@example.com")
    await workspace_service.add_member(session, test_workspace.id, housemate.id)
    elsewhere = await workspace_service.create_workspace(
        session, name="Business", creator=test_user, self_membership=True
    )
    theirs = _account(housemate.id, test_workspace.id, "Housemate")
    other_ws = _account(test_user.id, elsewhere.id, "Business")
    closed = _account(test_user.id, test_workspace.id, "Old", is_closed=True)
    session.add_all([theirs, other_ws, closed])
    await session.flush()
    group, me, friend = await _group_paying_me_back(session, test_user.id, test_workspace.id)

    for account_id in (theirs.id, other_ws.id, closed.id, uuid.uuid4()):
        with pytest.raises(ValueError, match="Account not found"):
            await settlement_service.create_settlement(
                session, group.id, test_workspace.id, test_user.id,
                _payload(friend, me, receiver_account_id=account_id),
            )
    assert await _settlement_count(session) == 0
    credits = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.source == "settlement")
    )
    assert credits == 0


@pytest.mark.asyncio
async def test_without_a_pick_the_default_account_still_gets_the_credit(
    session: AsyncSession, test_user, test_workspace
):
    default = _account(test_user.id, test_workspace.id, "AAA Wallet")
    session.add_all([default, _account(test_user.id, test_workspace.id, "ZZZ Bank")])
    await session.flush()
    group, me, friend = await _group_paying_me_back(session, test_user.id, test_workspace.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id, _payload(friend, me)
    )

    assert s is not None
    tx = await session.get(Transaction, s.receiver_transaction_id)
    assert tx is not None
    assert tx.account_id == default.id
