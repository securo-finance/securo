"""The transactions a settlement creates are described in the language of the
person whose books they land in, not always in Portuguese ("Acerto")."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.group_settlement import GroupSettlementCreate
from app.services import group_service, settlement_service


async def _speaks(session, user, language):
    user.preferences = {**(user.preferences or {}), "language": language}
    await session.flush()


async def _checking(session, user_id, workspace_id):
    account = Account(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id,
        name=f"Acc-{uuid.uuid4().hex[:4]}", type="checking",
        balance=Decimal("0"), currency="USD",
    )
    session.add(account)
    await session.flush()
    return account


async def _group(session, user_id, workspace_id):
    group = await group_service.create_group(
        session, workspace_id, user_id, GroupCreate(name="Haus")
    )
    me = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Me", is_self=True)
    )
    friend = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Friend")
    )
    return group, me, friend


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "label"),
    [("de", "Ausgleich"), ("pt-BR", "Acerto"), ("en", "Settlement"), ("ja", "Settlement")],
)
async def test_payment_described_in_the_payers_language(
    session: AsyncSession, test_user, test_workspace, language, label
):
    await _speaks(session, test_user, language)
    group, me, friend = await _group(session, test_user.id, test_workspace.id)
    account = await _checking(session, test_user.id, test_workspace.id)

    settlement = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=me.id, to_member_id=friend.id, amount=Decimal("10.00"),
            currency="USD", date=date(2026, 12, 1), account_id=account.id,
        ),
    )

    assert settlement is not None
    tx = await session.get(Transaction, settlement.transaction_id)
    assert tx is not None
    assert tx.description == f"{label} · Haus · Friend"


@pytest.mark.asyncio
async def test_receiver_credit_described_in_the_receivers_language(
    session: AsyncSession, test_user, test_workspace
):
    await _speaks(session, test_user, "de")
    group, me, friend = await _group(session, test_user.id, test_workspace.id)
    await _checking(session, test_user.id, test_workspace.id)

    settlement = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=friend.id, to_member_id=me.id, amount=Decimal("10.00"),
            currency="USD", date=date(2026, 12, 1),
        ),
    )

    assert settlement is not None
    tx = await session.get(Transaction, settlement.receiver_transaction_id)
    assert tx is not None
    assert tx.description == "Ausgleich · Haus · Friend"


@pytest.mark.asyncio
async def test_a_given_description_is_kept(session: AsyncSession, test_user, test_workspace):
    await _speaks(session, test_user, "de")
    group, me, friend = await _group(session, test_user.id, test_workspace.id)
    account = await _checking(session, test_user.id, test_workspace.id)

    settlement = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=me.id, to_member_id=friend.id, amount=Decimal("10.00"),
            currency="USD", date=date(2026, 12, 1), account_id=account.id,
            description="Nebenkosten Dezember",
        ),
    )

    assert settlement is not None
    tx = await session.get(Transaction, settlement.transaction_id)
    assert tx is not None
    assert tx.description == "Nebenkosten Dezember"
