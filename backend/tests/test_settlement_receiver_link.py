"""The member being paid links the credit that really arrived to a settlement
someone else recorded, replacing the one the settlement wrote for them (#2207)."""
import uuid
from datetime import date
from decimal import Decimal

import bcrypt as _bcrypt
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_jwt_strategy
from app.models.account import Account
from app.models.group import GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.group_settlement import GroupSettlementCreate, GroupSettlementUpdate
from app.services import group_service, settlement_service, workspace_service

pytestmark = pytest.mark.asyncio


async def _user(session: AsyncSession, email: str):
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password=_bcrypt.hashpw(b"x", _bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
        preferences={"currency_display": "USD"},
    )
    session.add(user)
    await session.flush()
    workspace = await workspace_service.create_personal_workspace_for_user(
        session, user, commit=True
    )
    return user, workspace


async def _headers(user: User, workspace) -> dict:
    token = await get_jwt_strategy().write_token(user)
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": str(workspace.id)}


async def _account(session, user_id, workspace_id) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name=f"Acc-{uuid.uuid4().hex[:4]}",
        type="checking",
        balance=Decimal("0"),
        currency="USD",
    )
    session.add(account)
    await session.flush()
    return account


async def _credit(session, user_id, workspace_id, account_id, amount="50.00", currency="USD"):
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        description="PIX from Alice",
        amount=Decimal(amount),
        currency=currency,
        date=date.today(),
        type="credit",
        source="sync",
    )
    session.add(tx)
    await session.commit()
    return tx


async def _member(session, group_id, workspace_id, **fields) -> GroupMember:
    member = await group_service.create_member(
        session, group_id, workspace_id, GroupMemberCreate(**fields)
    )
    assert member is not None
    return member


async def _settle(session, group_id, workspace_id, user_id, **fields) -> GroupSettlement:
    settlement = await settlement_service.create_settlement(
        session, group_id, workspace_id, user_id,
        GroupSettlementCreate(currency="USD", date=date.today(), **fields),
    )
    assert settlement is not None
    return settlement


@pytest.fixture
async def world(session: AsyncSession, test_user, test_workspace):
    """Alice (test_user) owns the group and pays Bob, who keeps his own
    workspace and already has the real credit synced there."""
    bob, bob_ws = await _user(session, "bob-2207@example.com")
    alice_account = await _account(session, test_user.id, test_workspace.id)
    bob_account = await _account(session, bob.id, bob_ws.id)
    real_credit = await _credit(session, bob.id, bob_ws.id, bob_account.id)

    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Trip")
    )
    alice = await _member(session, group.id, test_workspace.id, name="Alice", is_self=True)
    bob_member = await _member(session, group.id, test_workspace.id, name="Bob", linked_user_id=bob.id)
    # Alice records it and pays from her account; Bob gets a written credit.
    settlement = await _settle(
        session, group.id, test_workspace.id, test_user.id,
        from_member_id=alice.id, to_member_id=bob_member.id,
        amount=Decimal("50.00"), account_id=alice_account.id,
    )
    synthetic = await session.get(Transaction, settlement.receiver_transaction_id)
    assert synthetic is not None and synthetic.source == "settlement"
    assert synthetic.account_id == bob_account.id
    # Plain ids: the tests expire the session to read what the request wrote.
    return {
        "alice_id": test_user.id,
        "alice_ws_id": test_workspace.id,
        "bob_id": bob.id,
        "bob_ws_id": bob_ws.id,
        "bob_headers": await _headers(bob, bob_ws),
        "bob_account_id": bob_account.id,
        "group_id": group.id,
        "settlement_id": settlement.id,
        "from_member_id": alice.id,
        "to_member_id": bob_member.id,
        "payer_tx_id": settlement.transaction_id,
        "synthetic_id": synthetic.id,
        "real_credit_id": real_credit.id,
    }


def _url(w, settlement_id=None) -> str:
    return (
        f"/api/groups/{w['group_id']}/settlements/"
        f"{settlement_id or w['settlement_id']}/receiver-transaction"
    )


async def _balance(client, headers, account_id) -> Decimal:
    response = await client.get(f"/api/accounts/{account_id}", headers=headers)
    assert response.status_code == 200, response.text
    return Decimal(str(response.json()["current_balance"]))


async def test_receiver_links_real_credit_and_the_payment_counts_once(
    client: AsyncClient, session: AsyncSession, world
):
    w = world
    headers = w["bob_headers"]
    # Before linking, Bob's account counts the payment twice.
    assert await _balance(client, headers, w["bob_account_id"]) == Decimal("100.00")

    response = await client.put(
        _url(w), json={"transaction_id": str(w["real_credit_id"])}, headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["receiver_transaction_id"] == str(w["real_credit_id"])
    # The settlement and Alice's side are as they were.
    assert body["transaction_id"] == str(w["payer_tx_id"])
    assert Decimal(str(body["amount"])) == Decimal("50.00")
    session.expire_all()
    assert await session.get(Transaction, w["synthetic_id"]) is None
    assert await session.get(Transaction, w["payer_tx_id"]) is not None
    assert await _balance(client, headers, w["bob_account_id"]) == Decimal("50.00")


async def test_payer_cannot_link_the_receivers_side(
    client: AsyncClient, session: AsyncSession, world, auth_headers
):
    w = world
    alice_credit = await _credit(
        session, w["alice_id"], w["alice_ws_id"],
        (await _account(session, w["alice_id"], w["alice_ws_id"])).id,
    )
    response = await client.put(
        _url(w), json={"transaction_id": str(alice_credit.id)}, headers=auth_headers
    )
    assert response.status_code == 403
    session.expire_all()
    settlement = await session.get(GroupSettlement, w["settlement_id"])
    assert settlement is not None
    assert settlement.receiver_transaction_id == w["synthetic_id"]


async def test_receiver_cannot_link_someone_elses_credit(
    client: AsyncClient, session: AsyncSession, world
):
    w = world
    alice_credit = await _credit(
        session, w["alice_id"], w["alice_ws_id"],
        (await _account(session, w["alice_id"], w["alice_ws_id"])).id,
    )
    response = await client.put(
        _url(w), json={"transaction_id": str(alice_credit.id)},
        headers=w["bob_headers"],
    )
    assert response.status_code == 400
    session.expire_all()
    assert await session.get(Transaction, w["synthetic_id"]) is not None


@pytest.mark.parametrize(
    ("amount", "currency"),
    [("49.99", "USD"), ("50.00", "EUR")],
    ids=["short-of-the-settlement", "other-currency"],
)
async def test_receiver_cannot_link_a_credit_that_does_not_cover_it(
    client: AsyncClient, session: AsyncSession, world, amount, currency
):
    w = world
    credit = await _credit(
        session, w["bob_id"], w["bob_ws_id"], w["bob_account_id"], amount=amount, currency=currency
    )
    response = await client.put(
        _url(w), json={"transaction_id": str(credit.id)},
        headers=w["bob_headers"],
    )
    assert response.status_code == 400
    session.expire_all()
    assert await session.get(Transaction, w["synthetic_id"]) is not None


async def test_receiver_cannot_link_a_credit_already_covering_another_settlement(
    client: AsyncClient, session: AsyncSession, world
):
    w = world
    headers = w["bob_headers"]
    first = await client.put(_url(w), json={"transaction_id": str(w["real_credit_id"])}, headers=headers)
    assert first.status_code == 200, first.text
    second = await _settle(
        session, w["group_id"], w["alice_ws_id"], w["alice_id"],
        from_member_id=w["from_member_id"], to_member_id=w["to_member_id"],
        amount=Decimal("10.00"),
    )
    response = await client.put(
        _url(w, second.id),
        json={"transaction_id": str(w["real_credit_id"])}, headers=headers,
    )
    assert response.status_code == 400
    assert "exceed" in response.json()["detail"]


async def test_receiver_cannot_link_a_credit_on_a_closed_account(
    client: AsyncClient, session: AsyncSession, world
):
    w = world
    closed = await _account(session, w["bob_id"], w["bob_ws_id"])
    credit = await _credit(session, w["bob_id"], w["bob_ws_id"], closed.id)
    closed.is_closed = True
    await session.commit()
    response = await client.put(
        _url(w), json={"transaction_id": str(credit.id)},
        headers=w["bob_headers"],
    )
    assert response.status_code == 400
    assert "closed" in response.json()["detail"]


async def test_receiver_cannot_link_another_settlements_mirror_credit(
    client: AsyncClient, session: AsyncSession, world
):
    w = world
    other = await _settle(
        session, w["group_id"], w["alice_ws_id"], w["alice_id"],
        from_member_id=w["from_member_id"], to_member_id=w["to_member_id"],
        amount=Decimal("80.00"),
    )
    response = await client.put(
        _url(w), json={"transaction_id": str(other.receiver_transaction_id)},
        headers=w["bob_headers"],
    )
    assert response.status_code == 400


async def test_a_mirror_credit_the_receiver_split_is_kept_but_let_go(
    client: AsyncClient, session: AsyncSession, world
):
    """The settlement stops pointing at it, so the payment is not counted
    against the group twice; the receiver's own allocations are not lost."""
    w = world
    split_member = await _member(session, w["group_id"], w["alice_ws_id"], name="Carol")
    session.add(
        TransactionSplit(
            transaction_id=w["synthetic_id"],
            group_member_id=split_member.id,
            share_amount=Decimal("50.00"),
            share_type="equal",
        )
    )
    await session.commit()

    response = await client.put(
        _url(w), json={"transaction_id": str(w["real_credit_id"])},
        headers=w["bob_headers"],
    )

    assert response.status_code == 200, response.text
    session.expire_all()
    assert await session.get(Transaction, w["synthetic_id"]) is not None
    linked = (
        await session.execute(
            select(GroupSettlement.id).where(GroupSettlement.receiver_transaction_id == w["synthetic_id"])
        )
    ).first()
    assert linked is None


async def test_a_previous_real_credit_is_only_unlinked(
    client: AsyncClient, session: AsyncSession, world
):
    w = world
    headers = w["bob_headers"]
    first = await client.put(_url(w), json={"transaction_id": str(w["real_credit_id"])}, headers=headers)
    assert first.status_code == 200, first.text
    other_credit = await _credit(session, w["bob_id"], w["bob_ws_id"], w["bob_account_id"])

    response = await client.put(_url(w), json={"transaction_id": str(other_credit.id)}, headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["receiver_transaction_id"] == str(other_credit.id)
    session.expire_all()
    assert await session.get(Transaction, w["real_credit_id"]) is not None


async def test_owner_receiving_through_unlinked_self_member_can_link(
    client: AsyncClient, session: AsyncSession, test_user, test_workspace, auth_headers
):
    """The owner's own member is often left unlinked; the owner is the one paid."""
    account = await _account(session, test_user.id, test_workspace.id)
    real = await _credit(session, test_user.id, test_workspace.id, account.id)
    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Flat")
    )
    me = await _member(session, group.id, test_workspace.id, name="Me", is_self=True)
    dan = await _member(session, group.id, test_workspace.id, name="Dan")
    s = await _settle(
        session, group.id, test_workspace.id, test_user.id,
        from_member_id=dan.id, to_member_id=me.id, amount=Decimal("50.00"),
    )
    synthetic_id = s.receiver_transaction_id
    assert synthetic_id is not None

    response = await client.put(
        f"/api/groups/{group.id}/settlements/{s.id}/receiver-transaction",
        json={"transaction_id": str(real.id)}, headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    session.expire_all()
    assert await session.get(Transaction, synthetic_id) is None


async def test_a_linked_credit_shows_its_payback_in_the_receivers_workspace(
    client: AsyncClient, session: AsyncSession, world
):
    """The settlement stays in Alice's workspace, yet Bob's list still says
    the credit is taken, so it is not offered for another payback."""
    from app.schemas.transaction import TransactionRead
    from app.services.transaction_service import get_transactions

    w = world
    response = await client.put(
        _url(w), json={"transaction_id": str(w["real_credit_id"])}, headers=w["bob_headers"]
    )
    assert response.status_code == 200, response.text
    session.expire_all()
    settlement = await session.get(GroupSettlement, w["settlement_id"])
    assert settlement is not None and settlement.workspace_id == w["alice_ws_id"]

    rows, _, _ = await get_transactions(
        session, w["bob_ws_id"], w["bob_id"], transaction_ids=[w["real_credit_id"]]
    )
    settled_by = TransactionRead.model_validate(rows[0]).settled_by
    assert [(s.id, s.amount) for s in settled_by] == [(w["settlement_id"], Decimal("50.00"))]


async def test_a_new_settlement_cannot_take_another_settlements_mirror_credit(
    session: AsyncSession, world
):
    """Lowering a settlement leaves its written credit at the old amount; that
    spare room must not let a new settlement claim the row as its own."""
    w = world
    first = await _settle(
        session, w["group_id"], w["alice_ws_id"], w["alice_id"],
        from_member_id=w["to_member_id"], to_member_id=w["from_member_id"],
        amount=Decimal("50.00"),
    )
    mirror = await session.get(Transaction, first.receiver_transaction_id)
    assert mirror is not None and mirror.source == "settlement"
    await settlement_service.update_settlement(
        session, w["group_id"], first.id, w["alice_ws_id"], w["alice_id"],
        GroupSettlementUpdate(amount=Decimal("20.00")),
    )

    with pytest.raises(ValueError, match="created by a settlement"):
        await _settle(
            session, w["group_id"], w["alice_ws_id"], w["alice_id"],
            from_member_id=w["to_member_id"], to_member_id=w["from_member_id"],
            amount=Decimal("30.00"), receiver_transaction_id=mirror.id,
        )
