"""Coverage-focused tests for settlement_service.

Targets _validate_transaction (valid + missing), list_settlements,
account_id + transaction_id conflict, linking an existing transaction,
update_settlement (not found / permission / member+transaction revalidation),
and delete_settlement (success / not found / permission).
"""
import uuid
from datetime import date
from decimal import Decimal

import bcrypt as _bcrypt
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.group_settlement import (
    GroupSettlementCreate,
    GroupSettlementUpdate,
)
from app.schemas.transaction import TransactionPaybackInput, TransactionPaybackPayer, TransactionRead, TransactionUpdate
from app.services.transaction_service import get_transactions, update_transaction
from app.services import (
    group_service,
    settlement_service,
    transaction_service,
    workspace_service,
)


async def _setup_group(session, user_id, workspace_id):
    group = await group_service.create_group(
        session, workspace_id, user_id, GroupCreate(name=f"S-{uuid.uuid4().hex[:6]}")
    )
    a = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Alice", is_self=True)
    )
    b = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Bob")
    )
    c = await group_service.create_member(
        session, group.id, workspace_id, GroupMemberCreate(name="Carol")
    )
    return group, a, b, c


async def _make_account(session, user_id, workspace_id):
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


async def _make_transaction(session, user_id, workspace_id, account_id):
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        description="Existing",
        amount=Decimal("5.00"),
        currency="USD",
        date=date.today(),
        type="debit",
        source="manual",
    )
    session.add(tx)
    await session.flush()
    return tx


@pytest.mark.asyncio
async def test_list_settlements(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("10.00"), currency="USD", date=date.today(),
        ),
    )
    listed = await settlement_service.list_settlements(
        session, group.id, test_workspace.id, test_user.id
    )
    assert listed is not None
    assert len(listed) == 1


@pytest.mark.asyncio
async def test_list_settlements_group_not_visible(session: AsyncSession, test_user, test_workspace):
    result = await settlement_service.list_settlements(
        session, uuid.uuid4(), test_workspace.id, test_user.id
    )
    assert result is None


@pytest.mark.asyncio
async def test_create_settlement_links_existing_transaction(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    tx = await _make_transaction(session, test_user.id, test_workspace.id, account.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
            transaction_id=tx.id,
        ),
    )
    assert s is not None
    assert s.transaction_id == tx.id


@pytest.mark.asyncio
async def test_create_settlement_invalid_transaction(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    with pytest.raises(ValueError, match="Linked transaction not found"):
        await settlement_service.create_settlement(
            session, group.id, test_workspace.id, test_user.id,
            GroupSettlementCreate(
                from_member_id=a.id, to_member_id=b.id,
                amount=Decimal("5.00"), currency="USD", date=date.today(),
                transaction_id=uuid.uuid4(),
            ),
        )


@pytest.mark.asyncio
async def test_create_settlement_account_and_transaction_conflict(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    tx = await _make_transaction(session, test_user.id, test_workspace.id, account.id)

    with pytest.raises(ValueError, match="either account_id"):
        await settlement_service.create_settlement(
            session, group.id, test_workspace.id, test_user.id,
            GroupSettlementCreate(
                from_member_id=a.id, to_member_id=b.id,
                amount=Decimal("5.00"), currency="USD", date=date.today(),
                account_id=account.id, transaction_id=tx.id,
            ),
        )


@pytest.mark.asyncio
async def test_create_settlement_bad_account(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    with pytest.raises(ValueError, match="Account not found"):
        await settlement_service.create_settlement(
            session, group.id, test_workspace.id, test_user.id,
            GroupSettlementCreate(
                from_member_id=a.id, to_member_id=b.id,
                amount=Decimal("5.00"), currency="USD", date=date.today(),
                account_id=uuid.uuid4(),
            ),
        )


@pytest.mark.asyncio
async def test_create_settlement_with_account_creates_payment_tx(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("25.00"), currency="USD", date=date.today(),
            account_id=account.id, description="Custom desc",
        ),
    )
    assert s is not None
    assert s.transaction_id is not None
    tx = await session.get(Transaction, s.transaction_id)
    assert tx is not None
    assert tx.type == "debit"
    assert tx.source == "settlement"
    assert tx.amount == Decimal("25.00")
    assert tx.description == "Custom desc"


@pytest.mark.asyncio
async def test_create_settlement_receiver_self_member_owner_fallback(session: AsyncSession, test_user, test_workspace):
    """to_member is the owner's self-member with no linked user -> receiver
    credit falls back to group.user_id and lands on the owner's account."""
    owner_account = await _make_account(session, test_user.id, test_workspace.id)
    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="SelfRx")
    )
    owner_self = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Me", is_self=True)
    )
    friend = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Friend")
    )
    assert owner_self is not None

    assert friend is not None
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=friend.id, to_member_id=owner_self.id,
            amount=Decimal("8.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None

    assert s.receiver_transaction_id is not None
    rx = await session.get(Transaction, s.receiver_transaction_id)
    assert rx is not None
    assert rx.account_id == owner_account.id
    assert rx.type == "credit"


async def _settle_to_me(session, user_id, workspace_id, group, payer, me, amount, tx_id, currency="USD"):
    return await settlement_service.create_settlement(
        session, group.id, workspace_id, user_id,
        GroupSettlementCreate(
            from_member_id=payer.id, to_member_id=me.id, amount=Decimal(amount),
            currency=currency, date=date.today(), receiver_transaction_id=tx_id,
        ),
    )


@pytest.mark.asyncio
async def test_create_settlement_links_the_receivers_real_credit(
    session: AsyncSession, test_user, test_workspace
):
    """No synthetic credit, and deleting the settlement leaves the real one."""
    group, me, bob, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    received = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    received.type = "credit"

    s = await _settle_to_me(session, test_user.id, test_workspace.id, group, bob, me, "5.00", received.id)

    assert s is not None and s.receiver_transaction_id == received.id
    credits = await session.execute(select(Transaction.id).where(Transaction.type == "credit"))
    assert credits.scalars().all() == [received.id]
    rows, _, _ = await get_transactions(session, test_workspace.id, test_user.id, transaction_ids=[received.id])
    settled_by = TransactionRead.model_validate(rows[0]).settled_by
    assert [(x.id, x.group_id, x.from_member_id) for x in settled_by] == [(s.id, group.id, bob.id)]
    assert await settlement_service.delete_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id
    )
    assert await session.get(Transaction, received.id) is not None


@pytest.mark.asyncio
async def test_a_payback_is_saved_with_its_transaction(
    session: AsyncSession, test_user, test_workspace
):
    """Replaced as a whole against the amount being saved, and left as it was
    when the replacement doesn't fit."""
    group, me, bob, carol = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    received = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    received.type = "credit"
    await session.commit()
    # Plain ids: a rollback below expires the ORM objects.
    group_id, me_id, bob_id, carol_id, tx_id = group.id, me.id, bob.id, carol.id, received.id
    workspace_id, user_id = test_workspace.id, test_user.id

    async def save(payers, amount=None):
        payback = TransactionPaybackInput(
            group_id=group_id, to_member_id=me_id,
            payers=[TransactionPaybackPayer(member_id=m, amount=Decimal(a)) for m, a in payers],
        )
        update = TransactionUpdate.model_validate(
            {"payback": payback, **({"amount": Decimal(amount)} if amount else {})}
        )
        await update_transaction(session, tx_id, workspace_id, user_id, update)

    async def linked():
        rows = await session.execute(
            select(GroupSettlement.from_member_id, GroupSettlement.amount)
            .where(GroupSettlement.receiver_transaction_id == tx_id)
        )
        return sorted((m, str(a)) for m, a in rows.all())

    await save([(bob_id, "5.00")])
    assert await linked() == [(bob_id, "5.00")]
    # The new amount and the new payback are checked together.
    await save([(bob_id, "4.00"), (carol_id, "4.00")], amount="8.00")
    assert await linked() == sorted([(bob_id, "4.00"), (carol_id, "4.00")])
    # The first payer fits and the second doesn't: nothing is kept.
    with pytest.raises(ValueError, match="exceed its amount"):
        await save([(bob_id, "5.00"), (carol_id, "4.00")])
    await session.rollback()
    assert await linked() == sorted([(bob_id, "4.00"), (carol_id, "4.00")])
    # An empty payback removes it; the transaction stays.
    await save([])
    assert await linked() == []
    assert await session.get(Transaction, tx_id) is not None


@pytest.mark.asyncio
async def test_a_payback_cannot_replace_a_settlements_own_credit(
    session: AsyncSession, test_user, test_workspace
):
    """The mirror credit a settlement created is managed from that settlement."""
    await _make_account(session, test_user.id, test_workspace.id)
    group, me, bob, _c = await _setup_group(session, test_user.id, test_workspace.id)
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=bob.id, to_member_id=me.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
        ),
    )
    assert s is not None and s.receiver_transaction_id is not None
    mirror_id, settlement_id = s.receiver_transaction_id, s.id

    with pytest.raises(ValueError, match="created by a settlement"):
        await update_transaction(
            session, mirror_id, test_workspace.id, test_user.id,
            TransactionUpdate(payback=TransactionPaybackInput()),
        )
    await session.rollback()
    assert await session.get(GroupSettlement, settlement_id) is not None


@pytest.mark.asyncio
async def test_a_credit_and_its_settlements_stay_consistent_when_edited(
    session: AsyncSession, test_user, test_workspace
):
    """Neither the credit nor a settlement on it can be edited past the other."""
    group, me, bob, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    received = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    received.type = "credit"
    s = await _settle_to_me(session, test_user.id, test_workspace.id, group, bob, me, "5.00", received.id)
    assert s is not None
    tx_id, settlement_id, group_id, me_id = received.id, s.id, group.id, me.id
    workspace_id, user_id = test_workspace.id, test_user.id

    with pytest.raises(ValueError, match="pays back group debts"):
        await update_transaction(session, tx_id, workspace_id, user_id, TransactionUpdate(amount=Decimal("4.00")))
    await session.rollback()
    with pytest.raises(ValueError, match="pays back group debts"):
        await settlement_service.update_settlement(
            session, group_id, settlement_id, workspace_id, user_id,
            GroupSettlementUpdate(amount=Decimal("6.00")),
        )
    await session.rollback()
    kept = await session.get(GroupSettlement, settlement_id)
    assert kept is not None and kept.amount == Decimal("5.00")
    # Resending the same receiver is not a change.
    await settlement_service.update_settlement(
        session, group_id, settlement_id, workspace_id, user_id,
        GroupSettlementUpdate(to_member_id=me_id, amount=Decimal("4.00")),
    )


@pytest.mark.asyncio
async def test_every_installment_an_edit_reaches_stays_covered(
    session: AsyncSession, test_user, test_workspace
):
    """Clearing the opened installment's payback doesn't skip its siblings."""
    group, me, bob, carol = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    series_id = uuid.uuid4()
    rows = []
    for number, payer in ((1, bob), (2, carol)):
        row = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
        row.type = "credit"
        row.installment_series_id = series_id
        row.installment_number, row.total_installments = number, 2
        row.installment_purchase_date = date.today()
        await _settle_to_me(session, test_user.id, test_workspace.id, group, payer, me, "4.00", row.id)
        rows.append(row.id)

    with pytest.raises(ValueError, match="pays back group debts"):
        await update_transaction(
            session, rows[0], test_workspace.id, test_user.id,
            TransactionUpdate(amount=Decimal("3.00"), apply_to="all", payback=TransactionPaybackInput()),
        )


@pytest.mark.asyncio
async def test_a_transfer_leg_that_settles_debts_stays_covered(
    session: AsyncSession, test_user, test_workspace
):
    """Editing one leg of a transfer moves the other; that leg is checked too."""
    group, me, bob, _c = await _setup_group(session, test_user.id, test_workspace.id)
    sent_from = await _make_account(session, test_user.id, test_workspace.id)
    received_in = await _make_account(session, test_user.id, test_workspace.id)
    debit = await _make_transaction(session, test_user.id, test_workspace.id, sent_from.id)
    credit = await _make_transaction(session, test_user.id, test_workspace.id, received_in.id)
    credit.type = "credit"
    debit.transfer_pair_id = credit.transfer_pair_id = uuid.uuid4()
    await _settle_to_me(session, test_user.id, test_workspace.id, group, bob, me, "5.00", credit.id)
    debit_id, workspace_id, user_id = debit.id, test_workspace.id, test_user.id

    with pytest.raises(ValueError, match="pays back group debts"):
        await update_transaction(
            session, debit_id, workspace_id, user_id, TransactionUpdate(amount=Decimal("4.00"))
        )


@pytest.mark.asyncio
async def test_settled_by_shows_only_on_the_viewers_own_transactions(
    session: AsyncSession, test_user, test_workspace
):
    group, me, bob, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    received = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    received.type = "credit"
    await _settle_to_me(session, test_user.id, test_workspace.id, group, bob, me, "5.00", received.id)

    # Another member of the workspace lists the same row without its paybacks.
    rows, _, _ = await get_transactions(session, test_workspace.id, uuid.uuid4(), transaction_ids=[received.id])
    assert TransactionRead.model_validate(rows[0]).settled_by == []


@pytest.mark.asyncio
async def test_one_credit_settles_several_debts_up_to_its_amount(
    session: AsyncSession, test_user, test_workspace
):
    group, me, bob, carol = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    received = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    received.type = "credit"

    await _settle_to_me(session, test_user.id, test_workspace.id, group, bob, me, "3.00", received.id)
    await _settle_to_me(session, test_user.id, test_workspace.id, group, carol, me, "2.00", received.id)
    with pytest.raises(ValueError, match="exceed its amount"):
        await _settle_to_me(session, test_user.id, test_workspace.id, group, bob, me, "0.01", received.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["debit", "other currency", "not the receiver"])
async def test_create_settlement_rejects_a_receiver_transaction_that_does_not_fit(
    session: AsyncSession, test_user, test_workspace, case
):
    group, me, bob, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    tx = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    tx.type = "debit" if case == "debit" else "credit"
    payer, receiver = (me, bob) if case == "not the receiver" else (bob, me)

    with pytest.raises(ValueError):
        await _settle_to_me(
            session, test_user.id, test_workspace.id, group, payer, receiver, "5.00", tx.id,
            currency="EUR" if case == "other currency" else "USD",
        )


@pytest.mark.asyncio
async def test_create_settlement_group_not_visible(session: AsyncSession, test_user, test_workspace):
    """A different workspace can't see the group -> create returns None."""
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    result = await settlement_service.create_settlement(
        session, group.id, uuid.uuid4(), test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("1.00"), currency="USD", date=date.today(),
        ),
    )
    assert result is None


@pytest.mark.asyncio
async def test_update_settlement_change_only_from_member(session: AsyncSession, test_user, test_workspace):
    """Changing only from_member_id triggers the single-member validation
    branch (covers the member_check append for from)."""
    group, a, b, c = await _setup_group(session, test_user.id, test_workspace.id)
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("10.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None
    updated = await settlement_service.update_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id,
        GroupSettlementUpdate(from_member_id=c.id),
    )

    assert updated is not None
    assert updated.from_member_id == c.id


@pytest.mark.asyncio
async def test_update_settlement_not_found(session: AsyncSession, test_user, test_workspace):
    group, _a, _b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    result = await settlement_service.update_settlement(
        session, group.id, uuid.uuid4(), test_workspace.id, test_user.id,
        GroupSettlementUpdate(amount=Decimal("1.00")),
    )
    assert result is None


@pytest.mark.asyncio
async def test_update_settlement_group_not_visible(session: AsyncSession, test_user, test_workspace):
    result = await settlement_service.update_settlement(
        session, uuid.uuid4(), uuid.uuid4(), test_workspace.id, test_user.id,
        GroupSettlementUpdate(amount=Decimal("1.00")),
    )
    assert result is None


@pytest.mark.asyncio
async def test_update_settlement_revalidates_members_and_transaction(session: AsyncSession, test_user, test_workspace):
    group, a, b, c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    tx = await _make_transaction(session, test_user.id, test_workspace.id, account.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("10.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None
    # Change to_member to Carol and link the transaction.
    updated = await settlement_service.update_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id,
        GroupSettlementUpdate(to_member_id=c.id, transaction_id=tx.id),
    )

    assert updated is not None
    assert updated.to_member_id == c.id
    assert updated.transaction_id == tx.id


@pytest.mark.asyncio
async def test_update_settlement_invalid_member(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("10.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None
    with pytest.raises(ValueError, match="must belong to the group"):
        await settlement_service.update_settlement(
            session, group.id, s.id, test_workspace.id, test_user.id,
            GroupSettlementUpdate(to_member_id=uuid.uuid4()),
        )


@pytest.mark.asyncio
async def test_delete_settlement(session: AsyncSession, test_user, test_workspace):
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("10.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None
    assert await settlement_service.delete_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id
    ) is True
    # Now gone.
    assert await settlement_service.delete_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id
    ) is False


@pytest.mark.asyncio
async def test_delete_settlement_removes_the_transactions_it_created(
    session: AsyncSession, test_user, test_workspace
):
    """The payer's debit and the receiver's credit were written by the
    settlement, so deleting it must not leave them moving both balances."""
    account = await _make_account(session, test_user.id, test_workspace.id)
    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Undo")
    )
    me = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Me", is_self=True)
    )
    friend = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Friend")
    )
    assert me is not None and friend is not None

    paid = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=me.id, to_member_id=friend.id,
            amount=Decimal("40.00"), currency="USD", date=date.today(),
            account_id=account.id,
        ),
    )
    received = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=friend.id, to_member_id=me.id,
            amount=Decimal("15.00"), currency="USD", date=date.today(),
        ),
    )
    assert paid is not None and paid.transaction_id is not None
    assert received is not None and received.receiver_transaction_id is not None
    debit_id = paid.transaction_id
    credit_id = received.receiver_transaction_id

    for settlement in (paid, received):
        assert await settlement_service.delete_settlement(
            session, group.id, settlement.id, test_workspace.id, test_user.id
        ) is True

    assert await session.get(Transaction, debit_id) is None
    assert await session.get(Transaction, credit_id) is None


@pytest.mark.asyncio
async def test_delete_settlement_keeps_a_transaction_it_did_not_create(
    session: AsyncSession, test_user, test_workspace
):
    """A linked existing row was there before the settlement and stays."""
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    existing = await _make_transaction(session, test_user.id, test_workspace.id, account.id)

    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
            transaction_id=existing.id,
        ),
    )
    assert s is not None
    assert await settlement_service.delete_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id
    ) is True

    assert await session.get(Transaction, existing.id) is not None


@pytest.mark.asyncio
async def test_delete_settlement_keeps_a_debit_another_settlement_links(
    session: AsyncSession, test_user, test_workspace
):
    """A debit that a second settlement also links stays with that one."""
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    first = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
            account_id=account.id,
        ),
    )
    assert first is not None and first.transaction_id is not None
    debit_id = first.transaction_id
    second = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
            transaction_id=debit_id,
        ),
    )
    assert second is not None

    assert await settlement_service.delete_settlement(
        session, group.id, first.id, test_workspace.id, test_user.id
    ) is True

    assert await session.get(Transaction, debit_id) is not None
    await session.refresh(second)
    assert second.transaction_id == debit_id


@pytest.mark.asyncio
async def test_delete_settlement_only_removes_rows_in_the_current_workspace(
    session: AsyncSession, test_user, test_workspace
):
    """A linked payer records a payment from their own account to the
    owner. Each side's delete removes only the row in its own workspace."""
    hashed = _bcrypt.hashpw(b"x", _bcrypt.gensalt()).decode()
    payer_user = User(
        id=uuid.uuid4(),
        email=f"payer-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password=hashed,
        is_active=True,
        is_verified=True,
        preferences={"currency_display": "USD"},
    )
    session.add(payer_user)
    await session.flush()
    payer_ws = await workspace_service.create_personal_workspace_for_user(
        session, payer_user, commit=True
    )
    payer_account = await _make_account(session, payer_user.id, payer_ws.id)
    await _make_account(session, test_user.id, test_workspace.id)

    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Shared")
    )
    me = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Me", is_self=True)
    )
    payer = await group_service.create_member(
        session, group.id, test_workspace.id,
        GroupMemberCreate(name="Payer", linked_user_id=payer_user.id),
    )
    assert me is not None and payer is not None

    settlements = []
    for _ in range(2):
        s = await settlement_service.create_settlement(
            session, group.id, payer_ws.id, payer_user.id,
            GroupSettlementCreate(
                from_member_id=payer.id, to_member_id=me.id,
                amount=Decimal("8.00"), currency="USD", date=date.today(),
                account_id=payer_account.id,
            ),
        )
        assert s is not None
        assert s.transaction_id is not None
        assert s.receiver_transaction_id is not None
        settlements.append((s.id, s.transaction_id, s.receiver_transaction_id))

    # The owner deletes the first one from their workspace.
    s_id, debit_id, credit_id = settlements[0]
    assert await settlement_service.delete_settlement(
        session, group.id, s_id, test_workspace.id, test_user.id
    ) is True
    assert await session.get(Transaction, debit_id) is not None
    assert await session.get(Transaction, credit_id) is None

    # The payer deletes the second one from theirs.
    s_id, debit_id, credit_id = settlements[1]
    assert await settlement_service.delete_settlement(
        session, group.id, s_id, payer_ws.id, payer_user.id
    ) is True
    assert await session.get(Transaction, debit_id) is None
    assert await session.get(Transaction, credit_id) is not None


@pytest.mark.asyncio
async def test_delete_settlement_keeps_a_debit_paired_as_a_transfer(
    session: AsyncSession, test_user, test_workspace
):
    """A debit the user has since paired as a transfer stays, pair intact."""
    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    other_account = await _make_account(session, test_user.id, test_workspace.id)
    incoming = await _make_transaction(
        session, test_user.id, test_workspace.id, other_account.id
    )
    incoming.type = "credit"
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
            account_id=account.id,
        ),
    )
    assert s is not None and s.transaction_id is not None
    debit_id = s.transaction_id
    await transaction_service.link_existing_as_transfer(
        session, test_workspace.id, [debit_id, incoming.id]
    )
    await session.commit()

    assert await settlement_service.delete_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id
    ) is True

    debit = await session.get(Transaction, debit_id)
    assert debit is not None and debit.transfer_pair_id is not None


@pytest.mark.asyncio
async def test_delete_settlement_group_not_visible(session: AsyncSession, test_user, test_workspace):
    assert await settlement_service.delete_settlement(
        session, uuid.uuid4(), uuid.uuid4(), test_workspace.id, test_user.id
    ) is False


@pytest.mark.asyncio
async def test_settlement_permission_for_linked_member(session: AsyncSession, test_user, test_workspace):
    """A linked non-owner member may only settle when they are the payer."""
    hashed = _bcrypt.hashpw(b"x", _bcrypt.gensalt()).decode()
    payer_user = User(
        id=uuid.uuid4(),
        email="payer@example.com",
        hashed_password=hashed,
        is_active=True,
        is_verified=True,
        preferences={"currency_display": "USD"},
    )
    session.add(payer_user)
    await session.flush()
    payer_ws = await workspace_service.create_personal_workspace_for_user(
        session, payer_user, commit=True
    )

    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Perm")
    )
    me = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Me", is_self=True)
    )
    payer = await group_service.create_member(
        session, group.id, test_workspace.id,
        GroupMemberCreate(name="Payer", linked_user_id=payer_user.id),
    )

    assert me is not None

    assert payer is not None

    # The linked payer can record a payment where they are the from_member.
    s = await settlement_service.create_settlement(
        session, group.id, payer_ws.id, payer_user.id,
        GroupSettlementCreate(
            from_member_id=payer.id, to_member_id=me.id,
            amount=Decimal("3.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None

    # But NOT one where someone else is the from_member.
    with pytest.raises(PermissionError, match="you are the payer"):
        await settlement_service.create_settlement(
            session, group.id, payer_ws.id, payer_user.id,
            GroupSettlementCreate(
                from_member_id=me.id, to_member_id=payer.id,
                amount=Decimal("3.00"), currency="USD", date=date.today(),
            ),
        )


@pytest.mark.asyncio
async def test_update_settlement_permission_denied(session: AsyncSession, test_user, test_workspace):
    """A linked member can't edit a settlement they don't own."""
    hashed = _bcrypt.hashpw(b"x", _bcrypt.gensalt()).decode()
    intruder = User(
        id=uuid.uuid4(),
        email="intruder@example.com",
        hashed_password=hashed,
        is_active=True,
        is_verified=True,
        preferences={"currency_display": "USD"},
    )
    session.add(intruder)
    await session.flush()
    intruder_ws = await workspace_service.create_personal_workspace_for_user(
        session, intruder, commit=True
    )

    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Owned")
    )
    a = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="Owner", is_self=True)
    )
    b = await group_service.create_member(
        session, group.id, test_workspace.id,
        GroupMemberCreate(name="Intruder", linked_user_id=intruder.id),
    )

    assert a is not None

    assert b is not None
    # Owner creates a settlement from a -> b.
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("10.00"), currency="USD", date=date.today(),
        ),
    )

    assert s is not None
    # Intruder (linked to b, not the from_member) can't edit it.
    with pytest.raises(PermissionError, match="settlements you created"):
        await settlement_service.update_settlement(
            session, group.id, s.id, intruder_ws.id, intruder.id,
            GroupSettlementUpdate(amount=Decimal("99.00")),
        )
    # Nor delete it.
    with pytest.raises(PermissionError, match="settlements you created"):
        await settlement_service.delete_settlement(
            session, group.id, s.id, intruder_ws.id, intruder.id
        )


@pytest.mark.asyncio
async def test_delete_settlement_keeps_a_debit_that_carries_splits(
    session: AsyncSession, test_user, test_workspace
):
    """Group splits on the debit are the user's allocations, so the row stays."""
    from sqlalchemy import select

    from app.models.transaction_split import TransactionSplit

    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    s = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("30.00"), currency="USD", date=date.today(),
            account_id=account.id,
        ),
    )
    assert s is not None and s.transaction_id is not None
    debit_id = s.transaction_id
    session.add(TransactionSplit(
        transaction_id=debit_id, workspace_id=test_workspace.id,
        group_member_id=b.id, share_amount=Decimal("30.00"),
    ))
    await session.commit()

    assert await settlement_service.delete_settlement(
        session, group.id, s.id, test_workspace.id, test_user.id
    ) is True

    assert await session.get(Transaction, debit_id) is not None
    splits = await session.execute(
        select(TransactionSplit).where(TransactionSplit.transaction_id == debit_id)
    )
    assert len(splits.scalars().all()) == 1


@pytest.mark.asyncio
async def test_delete_settlement_cleans_up_attachment_files(
    session: AsyncSession, test_user, test_workspace
):
    """Stored files of the deleted rows are removed; a kept row's are not."""
    from unittest.mock import AsyncMock, patch

    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    existing = await _make_transaction(session, test_user.id, test_workspace.id, account.id)
    created = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("12.00"), currency="USD", date=date.today(),
            account_id=account.id,
        ),
    )
    linked = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("5.00"), currency="USD", date=date.today(),
            transaction_id=existing.id,
        ),
    )
    assert created is not None and created.transaction_id is not None
    assert linked is not None

    from app.models.transaction_attachment import TransactionAttachment

    session.add(TransactionAttachment(
        transaction_id=created.transaction_id, user_id=test_user.id,
        workspace_id=test_workspace.id, filename="r.pdf",
        storage_key=f"{test_workspace.id}/r.pdf", content_type="application/pdf", size=1,
    ))
    await session.commit()

    remove = AsyncMock()
    with patch("app.services.attachment_service.delete_storage_files", remove):
        assert await settlement_service.delete_settlement(
            session, group.id, created.id, test_workspace.id, test_user.id
        ) is True
        remove.assert_awaited_once_with([f"{test_workspace.id}/r.pdf"])

        remove.reset_mock()
        assert await settlement_service.delete_settlement(
            session, group.id, linked.id, test_workspace.id, test_user.id
        ) is True
        remove.assert_awaited_once_with([])


@pytest.mark.asyncio
async def test_delete_settlement_keeps_attachment_files_when_the_commit_fails(
    session: AsyncSession, test_user, test_workspace
):
    """Files go only once the rows' deletion committed: a rollback keeps the
    rows and the attachments pointing at their files."""
    from unittest.mock import AsyncMock, patch

    from app.models.transaction_attachment import TransactionAttachment

    group, a, b, _c = await _setup_group(session, test_user.id, test_workspace.id)
    account = await _make_account(session, test_user.id, test_workspace.id)
    created = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        GroupSettlementCreate(
            from_member_id=a.id, to_member_id=b.id,
            amount=Decimal("12.00"), currency="USD", date=date.today(),
            account_id=account.id,
        ),
    )
    assert created is not None and created.transaction_id is not None
    session.add(TransactionAttachment(
        transaction_id=created.transaction_id, user_id=test_user.id,
        workspace_id=test_workspace.id, filename="r.pdf",
        storage_key=f"{test_workspace.id}/r.pdf", content_type="application/pdf", size=1,
    ))
    await session.commit()

    with (
        patch("app.services.attachment_service.get_storage_provider") as provider,
        patch.object(session, "commit", AsyncMock(side_effect=RuntimeError("commit failed"))),
    ):
        provider.return_value.delete = AsyncMock()
        with pytest.raises(RuntimeError):
            await settlement_service.delete_settlement(
                session, group.id, created.id, test_workspace.id, test_user.id
            )
    provider.return_value.delete.assert_not_awaited()
