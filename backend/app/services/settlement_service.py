import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.schemas.group_settlement import (
    GroupSettlementCreate,
    GroupSettlementUpdate,
)
from app.schemas.transaction import TransactionPaybackInput
from app.services import notification_service
from app.services.workspace_status_service import in_active_workspace, require_not_suspended


async def _ensure_group_visible(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[Group]:
    """Visible when the group lives in the current workspace OR the
    caller is linked as a cross-workspace member — for read endpoints."""
    from app.services.group_service import get_group_visible

    return await get_group_visible(session, group_id, workspace_id, user_id)


async def _ensure_group_writable(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[Group]:
    """The visible group, refused when its own workspace is suspended: a
    linked member reaches it from another workspace, whose gate passes."""
    group = await _ensure_group_visible(session, group_id, workspace_id, user_id)
    if group is not None:
        await require_not_suspended(session, group.workspace_id)
    return group


async def _user_member_id(
    session: AsyncSession, group_id: uuid.UUID, user_id: uuid.UUID
) -> Optional[uuid.UUID]:
    """If the user is a linked member of this group, return that member
    id. Owners may not have a linked member (they can still act via
    the owner check), so this can return None for them."""
    result = await session.execute(
        select(GroupMember.id).where(
            GroupMember.group_id == group_id,
            GroupMember.linked_user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def _can_settle_from(
    session: AsyncSession,
    group: Group,
    user_id: uuid.UUID,
    from_member_id: uuid.UUID,
) -> bool:
    """Permission check for creating/editing a settlement:
    - Group owner can do anything.
    - Linked member can only act when they are the `from_member`
      (i.e., they're recording a payment they themselves made)."""
    if group.user_id == user_id:
        return True
    linked = await _user_member_id(session, group.id, user_id)
    return linked is not None and linked == from_member_id


async def _create_payment_transaction(
    session: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    amount,
    currency: str,
    when,
    description: str,
) -> Transaction:
    """Create a debit transaction on the user's account representing a
    settlement payment. Validates that the account belongs to the
    current workspace."""
    account_result = await session.execute(
        select(Account).where(
            Account.id == account_id,
            Account.workspace_id == workspace_id,
        )
    )
    account = account_result.scalar_one_or_none()
    if account is None:
        raise ValueError("Account not found")

    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        description=description,
        amount=amount,
        currency=currency,
        date=when,
        type="debit",
        # `settlement` is a special source that excludes the row from
        # spending reports — the underlying expense is already counted
        # via the share that produced the debt; this is the payback,
        # not a new expense.
        source="settlement",
        created_at=datetime.now(timezone.utc),
    )
    session.add(tx)
    await session.flush()
    # Stamp primary-currency amount so dashboard / report aggregations
    # that prefer amount_primary include this row.
    from app.services.fx_rate_service import stamp_primary_amount

    await stamp_primary_amount(session, user_id, tx)
    return tx


async def _pick_default_account_for_user(
    session: AsyncSession,
    user_id: uuid.UUID,
    preferred_workspace_id: Optional[uuid.UUID] = None,
) -> Optional[Account]:
    """Return the user's first non-archived checking/savings account
    across any workspace they belong to. Used as the auto-target for
    receiver-side settlement credits — the receiver may sit in a
    different workspace than where the settlement was recorded.

    Accounts in `preferred_workspace_id` (the group's workspace) come
    first, so a user with several workspaces is credited where the group
    lives rather than wherever the alphabetically first account is (#1143).
    """
    from app.models.workspace import Workspace, WorkspaceMember

    # Resolve the workspaces the user can write to: the ones they are a
    # member of and the ones they manage without a member row. Pick the
    # first account the user owns in any of them; ties broken by name. A
    # shared workspace also holds other members' accounts, which must never
    # receive this user's credit.
    # Archived workspaces are hidden from the user, so a credit there
    # would be lost to them.
    member_workspaces = (
        select(WorkspaceMember.workspace_id)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(WorkspaceMember.user_id == user_id, Workspace.is_archived.is_(False))
    )
    managed_workspaces = select(Workspace.id).where(
        Workspace.managed_by_user_id == user_id, Workspace.is_archived.is_(False)
    )
    result = await session.execute(
        select(Account)
        .where(
            Account.user_id == user_id,
            or_(
                Account.workspace_id.in_(member_workspaces),
                Account.workspace_id.in_(managed_workspaces),
            ),
            in_active_workspace(Account.workspace_id),
            Account.is_closed.is_(False),
            Account.type.in_(("checking", "savings")),
        )
        .order_by(
            case((Account.workspace_id == preferred_workspace_id, 0), else_=1),
            Account.name,
        )
    )
    return result.scalars().first()


async def _picked_receiver_account(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Account:
    """The account the receiver chose: their own, open, in the workspace
    they are recording from. A shared workspace also holds other members'
    accounts, which never receive this user's credit."""
    account = await session.scalar(
        select(Account).where(
            Account.id == account_id,
            Account.workspace_id == workspace_id,
            Account.user_id == user_id,
            Account.is_closed.is_(False),
        )
    )
    if account is None:
        raise ValueError("Account not found")
    return account


async def _create_receiver_credit(
    session: AsyncSession,
    receiver_user_id: uuid.UUID,
    amount,
    currency: str,
    when,
    description: str,
    preferred_workspace_id: Optional[uuid.UUID] = None,
    account: Optional[Account] = None,
) -> Optional[Transaction]:
    """Mirror a settlement credit on the receiver's side.

    Lands on `account` when the receiver picked one; otherwise on their
    first checking/savings account, preferring the group's workspace.
    Returns None silently when the receiver has no suitable account — they
    can do it manually or the next time they reconcile from their bank sync.
    """
    if account is None:
        account = await _pick_default_account_for_user(
            session, receiver_user_id, preferred_workspace_id
        )
    if account is None:
        return None
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=receiver_user_id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description=description,
        amount=amount,
        currency=currency,
        date=when,
        type="credit",
        # Settlement credits ARE counted in P/L (income), unlike the
        # payer's debit which is excluded. See counts_as_pnl().
        source="settlement",
        created_at=datetime.now(timezone.utc),
    )
    # A picked credit card books the credit on the bill it falls in.
    from app.services.credit_card_service import apply_effective_date

    apply_effective_date(tx, account)
    session.add(tx)
    await session.flush()
    from app.services.fx_rate_service import stamp_primary_amount

    await stamp_primary_amount(session, receiver_user_id, tx)
    return tx


async def _validate_members_in_group(
    session: AsyncSession, group_id: uuid.UUID, member_ids: list[uuid.UUID]
) -> None:
    result = await session.execute(
        select(GroupMember.id).where(
            GroupMember.group_id == group_id, GroupMember.id.in_(member_ids)
        )
    )
    found = {row[0] for row in result.all()}
    if found != set(member_ids):
        raise ValueError("Settlement members must belong to the group")


async def _validate_transaction(
    session: AsyncSession,
    transaction_id: Optional[uuid.UUID],
    workspace_id: uuid.UUID,
) -> None:
    if transaction_id is None:
        return
    result = await session.execute(
        select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.workspace_id == workspace_id,
        )
    )
    if result.scalar_one_or_none() is None:
        raise ValueError("Linked transaction not found")


async def _validate_receiver_transaction(
    session: AsyncSession,
    transaction_id: Optional[uuid.UUID],
    currency: str,
    amount: Decimal,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Transaction:
    """The caller's own credit, in the settlement's currency. One transfer can
    pay back several debts, so settlements may share it up to its amount."""
    tx = await session.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.workspace_id == workspace_id,
            Transaction.user_id == user_id,
            Transaction.type == "credit",
            Transaction.currency == currency,
        ).with_for_update()
    )
    if tx is None:
        raise ValueError("Linked transaction must be your own credit in the settlement's currency")
    if tx.source == "settlement":
        # Another settlement's mirror credit is that settlement's own row.
        raise ValueError("This credit was created by a settlement; link the one your bank shows")
    linked = await session.scalar(
        select(func.coalesce(func.sum(GroupSettlement.amount), 0)).where(
            GroupSettlement.receiver_transaction_id == tx.id
        )
    )
    if Decimal(str(linked)) + amount > tx.amount:
        raise ValueError("Settlements linked to this transaction would exceed its amount")
    return tx


def _receiver_user_id(
    group: Group, linked_user_id: Optional[uuid.UUID], is_self: bool
) -> Optional[uuid.UUID]:
    """The Securo user a settlement pays. linked_user_id wins; the owner's
    self-member is often left unlinked, and then it is the group's owner."""
    if linked_user_id is None and is_self:
        return group.user_id
    return linked_user_id


async def _created_by_settlement(
    session: AsyncSession,
    tx_id: uuid.UUID,
    settlement_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Optional[Transaction]:
    """The row, locked, when this settlement wrote it and nothing else holds
    it: only then can it go when the settlement lets go of it. Only rows in
    the current workspace are removed, as delete_transaction does. A linked
    existing transaction, a row another settlement also points at, a
    transfer leg and a row that carries group splits (user-entered
    allocations) are left alone."""
    # Lock the row so a concurrent transfer pairing either lands
    # before this check (and is seen) or waits for the delete.
    tx = (
        await session.execute(
            select(Transaction)
            .where(Transaction.id == tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if (
        tx is None
        or tx.source != "settlement"
        or tx.workspace_id != workspace_id
        or tx.transfer_pair_id is not None
    ):
        return None
    has_splits = await session.execute(
        select(TransactionSplit.id).where(TransactionSplit.transaction_id == tx_id).limit(1)
    )
    if has_splits.first() is not None:
        return None
    other = await session.execute(
        select(GroupSettlement.id).where(
            GroupSettlement.id != settlement_id,
            or_(
                GroupSettlement.transaction_id == tx_id,
                GroupSettlement.receiver_transaction_id == tx_id,
            ),
        )
    )
    if other.first() is not None:
        return None
    return tx


async def _delete_created(session: AsyncSession, created: list[Transaction]) -> list[str]:
    """Delete the rows and return their attachments' storage keys: the
    caller removes the files after its commit, so a rollback keeps both."""
    if not created:
        return []
    from app.services.attachment_service import attachment_storage_keys

    keys = await attachment_storage_keys(session, [tx.id for tx in created])
    for tx in created:
        await session.delete(tx)
    return keys


async def _remove_files(keys: list[str]) -> None:
    from app.services import attachment_service

    await attachment_service.delete_storage_files(keys)


async def list_settlements(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[list[GroupSettlement]]:
    if not await _ensure_group_visible(session, group_id, workspace_id, user_id):
        return None
    result = await session.execute(
        select(GroupSettlement)
        .where(GroupSettlement.group_id == group_id)
        .order_by(GroupSettlement.date.desc(), GroupSettlement.created_at.desc())
    )
    return list(result.scalars().all())


#: The word that opens the description of a transaction a settlement creates,
#: in the language of the person whose books it lands in. Any other language
#: reads the English word.
_SETTLEMENT_LABELS = {
    "pt": "Acerto",
    "de": "Ausgleich",
    "es": "Liquidación",
    "fr": "Règlement",
}


async def _settlement_label(session: AsyncSession, user_id: uuid.UUID) -> str:
    preferences = await session.scalar(select(User.preferences).where(User.id == user_id))
    language = str((preferences or {}).get("language") or "").lower()
    return _SETTLEMENT_LABELS.get(language.split("-")[0], "Settlement")


async def create_settlement(
    session: AsyncSession,
    group_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: GroupSettlementCreate,
    *,
    commit: bool = True,
) -> Optional[GroupSettlement]:
    group = await _ensure_group_writable(session, group_id, workspace_id, user_id)
    if not group:
        return None

    if not await _can_settle_from(session, group, user_id, data.from_member_id):
        # Linked members may only record payments they themselves made.
        raise PermissionError(
            "You can only record settlements where you are the payer"
        )

    await _validate_members_in_group(
        session, group_id, [data.from_member_id, data.to_member_id]
    )
    await _validate_transaction(session, data.transaction_id, workspace_id)

    payload = data.model_dump()
    account_id = payload.pop("account_id", None)
    receiver_account_id = payload.pop("receiver_account_id", None)
    description = payload.pop("description", None)

    # Resolve member metadata once — we need names for descriptions
    # and the to_member's linked_user_id for the receiver-side credit.
    members_q = await session.execute(
        select(
            GroupMember.id,
            GroupMember.name,
            GroupMember.linked_user_id,
            GroupMember.is_self,
        ).where(GroupMember.id.in_([data.from_member_id, data.to_member_id]))
    )
    member_meta = {row.id: row for row in members_q.all()}
    from_name = member_meta[data.from_member_id].name if data.from_member_id in member_meta else "—"
    to_meta = member_meta.get(data.to_member_id)
    to_name = to_meta.name if to_meta else "—"
    receiver_user_id = (
        _receiver_user_id(group, to_meta.linked_user_id, to_meta.is_self)
        if to_meta is not None
        else None
    )

    receiver_account = None
    if receiver_account_id is not None:
        if data.receiver_transaction_id is not None:
            raise ValueError(
                "Pass either receiver_account_id (to create a credit) or "
                "receiver_transaction_id (to link an existing one), not both"
            )
        if receiver_user_id != user_id:
            raise ValueError("Only the receiver can choose the account to credit")
        receiver_account = await _picked_receiver_account(
            session, receiver_account_id, workspace_id, user_id
        )

    receiver_tx_id = data.receiver_transaction_id
    if receiver_tx_id is not None:
        if receiver_user_id != user_id:
            raise ValueError("Only the receiver can link their incoming transaction")
        await _validate_receiver_transaction(
            session, receiver_tx_id, data.currency, data.amount, workspace_id, user_id
        )

    # Optional integration with the real account ledger: create a debit
    # transaction on the payer's account and link it via transaction_id.
    if account_id is not None:
        if payload.get("transaction_id") is not None:
            raise ValueError(
                "Pass either account_id (to create a transaction) or "
                "transaction_id (to link an existing one), not both"
            )
        auto_desc = description or (
            f"{await _settlement_label(session, user_id)} · {group.name} · {to_name}"
        )
        tx = await _create_payment_transaction(
            session,
            user_id,
            workspace_id,
            account_id,
            data.amount,
            data.currency,
            data.date,
            auto_desc,
        )
        payload["transaction_id"] = tx.id

    # Receiver-side mirror credit: when the receiver maps to a Securo
    # user and has a checking/savings account, record the cash-in side
    # so their books reflect the actual money received. Not when the
    # receiver linked the transaction that really arrived.
    if receiver_tx_id is None and receiver_user_id is not None:
        receiver_desc = description or (
            f"{await _settlement_label(session, receiver_user_id)} · {group.name} · {from_name}"
        )
        receiver_tx = await _create_receiver_credit(
            session,
            receiver_user_id,
            data.amount,
            data.currency,
            data.date,
            receiver_desc,
            preferred_workspace_id=group.workspace_id,
            account=receiver_account,
        )
        if receiver_tx is not None:
            receiver_tx_id = receiver_tx.id
    payload["receiver_transaction_id"] = receiver_tx_id

    settlement = GroupSettlement(
        group_id=group_id, workspace_id=workspace_id, **payload
    )
    session.add(settlement)
    await session.flush()
    await notification_service.settlement_recorded(session, user_id, settlement)
    if not commit:
        return settlement
    await session.commit()
    await session.refresh(settlement)
    return settlement


async def replace_receiver_settlements(
    session: AsyncSession,
    transaction: Transaction,
    payback: TransactionPaybackInput,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Replace the settlements a credit pays back, within the transaction's
    own save, so a failed replacement leaves the previous one in place."""
    if transaction.source == "settlement":
        # A settlement's own mirror credit belongs to that settlement, which
        # may have been recorded by another member.
        raise ValueError("This credit was created by a settlement; change it from the group")
    if transaction.user_id != user_id:
        raise ValueError("Only the transaction's owner can record its payback")
    # The rows being replaced can sit in a group of another workspace, which a
    # linked member reaches from here. A suspended workspace is never written
    # to (ADR 0052), and deleting is writing: checked before the delete, which
    # otherwise ran even for a payback that names no payer. Two workspaces are
    # in play: the one the settlement was recorded from, and the one that owns
    # its group, which can be the suspended one.
    replaced_in = {
        workspace
        for row in (
            await session.execute(
                select(GroupSettlement.workspace_id, Group.workspace_id)
                .select_from(GroupSettlement)
                .join(Group, Group.id == GroupSettlement.group_id)
                .where(GroupSettlement.receiver_transaction_id == transaction.id)
            )
        ).all()
        for workspace in row
    }
    for settled_workspace_id in replaced_in:
        await require_not_suspended(session, settled_workspace_id)
    await session.execute(
        delete(GroupSettlement).where(GroupSettlement.receiver_transaction_id == transaction.id)
    )
    for payer in payback.payers:
        if payback.group_id is None or payback.to_member_id is None:
            raise ValueError("A payback needs its group and the member being paid")
        settlement = await create_settlement(
            session, payback.group_id, workspace_id, user_id,
            GroupSettlementCreate(
                from_member_id=payer.member_id, to_member_id=payback.to_member_id,
                amount=payer.amount, currency=transaction.currency, date=transaction.date,
                receiver_transaction_id=transaction.id,
            ),
            commit=False,
        )
        if settlement is None:
            raise ValueError("Group not found")


async def check_receiver_settlements(session: AsyncSession, transaction: Transaction) -> None:
    """A credit that settles debts stays a credit in their currency, and
    can't drop below what they add up to."""
    rows = (
        await session.execute(
            select(GroupSettlement.amount, GroupSettlement.currency).where(
                GroupSettlement.receiver_transaction_id == transaction.id
            )
        )
    ).all()
    if rows and (
        transaction.type != "credit"
        or any(currency != transaction.currency for _, currency in rows)
        or sum(amount for amount, _ in rows) > transaction.amount
    ):
        raise ValueError("This transaction pays back group debts; change its payback too")


async def _lock_settlement_after_credits(
    session: AsyncSession,
    group_id: uuid.UUID,
    settlement_id: uuid.UUID,
    credit_ids: tuple[Optional[uuid.UUID], ...] = (),
) -> Optional[GroupSettlement]:
    """The settlement, locked after the credits it points at.

    Saving a credit locks the credit and then the settlements that point at
    it (replace_receiver_settlements), so every path that locks both takes
    them in that order: the credits first, in id order, then the settlement.
    The settlement is read once without a lock to learn its credit; if a
    concurrent link moved it before the lock, the caller is told to retry."""
    where = (GroupSettlement.id == settlement_id, GroupSettlement.group_id == group_id)
    current = await session.scalar(select(GroupSettlement.receiver_transaction_id).where(*where))
    ids = sorted({i for i in (current, *credit_ids) if i is not None})
    if ids:
        await session.execute(
            select(Transaction.id).where(Transaction.id.in_(ids)).order_by(Transaction.id).with_for_update()
        )
    settlement = await session.scalar(
        select(GroupSettlement).where(*where).with_for_update().execution_options(populate_existing=True)
    )
    if settlement is not None and settlement.receiver_transaction_id != current:
        raise ValueError("This settlement changed while saving; try again")
    return settlement


async def update_settlement(
    session: AsyncSession,
    group_id: uuid.UUID,
    settlement_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: GroupSettlementUpdate,
) -> Optional[GroupSettlement]:
    group = await _ensure_group_writable(session, group_id, workspace_id, user_id)
    if not group:
        return None

    # Locked, as linking a receiver's credit locks it: an edit then sees the
    # credit a link just set, and a link checks the amount an edit leaves.
    settlement = await _lock_settlement_after_credits(session, group_id, settlement_id)
    if not settlement:
        return None

    # The row can sit in the workspace that recorded it (the payer's), not in
    # the group's, and a mutation writes into both (ADR 0052).
    if settlement.workspace_id != group.workspace_id:
        await require_not_suspended(session, settlement.workspace_id)

    # Caller must currently own the settlement (linked member of the
    # original from_member, or the group owner).
    if not await _can_settle_from(session, group, user_id, settlement.from_member_id):
        raise PermissionError("You can only edit settlements you created")

    update_data = data.model_dump(exclude_unset=True)

    new_from = update_data.get("from_member_id", settlement.from_member_id)
    new_to = update_data.get("to_member_id", settlement.to_member_id)
    if new_from == new_to:
        raise ValueError("from_member_id and to_member_id must differ")

    member_check: list[uuid.UUID] = []
    if "from_member_id" in update_data:
        member_check.append(update_data["from_member_id"])
    if "to_member_id" in update_data:
        member_check.append(update_data["to_member_id"])
    if member_check:
        await _validate_members_in_group(session, group_id, member_check)

    if "transaction_id" in update_data:
        await _validate_transaction(session, update_data["transaction_id"], workspace_id)

    # A transaction that really arrived must still cover what settles it; its
    # row was locked above, before the settlement's.
    receiver_tx = None
    if settlement.receiver_transaction_id is not None and {"amount", "currency", "to_member_id"} & update_data.keys():
        receiver_tx = await session.get(Transaction, settlement.receiver_transaction_id, populate_existing=True)
        if receiver_tx is not None and receiver_tx.source == "settlement":
            receiver_tx = None
        if receiver_tx is not None and update_data.get("to_member_id", settlement.to_member_id) != settlement.to_member_id:
            raise ValueError("Unlink the incoming transaction before changing who is paid")

    told = ("from_member_id", "to_member_id", "amount", "currency")
    changed = any(key in update_data and update_data[key] != getattr(settlement, key) for key in told)
    for key, value in update_data.items():
        setattr(settlement, key, value)

    if receiver_tx is not None:
        await session.flush()
        await check_receiver_settlements(session, receiver_tx)

    if changed:
        await notification_service.settlement_recorded(session, user_id, settlement, edited=True)
    await session.commit()
    await session.refresh(settlement)
    return settlement


async def delete_settlement(
    session: AsyncSession,
    group_id: uuid.UUID,
    settlement_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    group = await _ensure_group_writable(session, group_id, workspace_id, user_id)
    if not group:
        return False
    result = await session.execute(
        select(GroupSettlement).where(
            GroupSettlement.id == settlement_id,
            GroupSettlement.group_id == group_id,
        )
    )
    settlement = result.scalar_one_or_none()
    if not settlement:
        return False
    # The row can sit in the workspace that recorded it (the payer's), not in
    # the group's, and a deletion writes into both (ADR 0052).
    if settlement.workspace_id != group.workspace_id:
        await require_not_suspended(session, settlement.workspace_id)
    if not await _can_settle_from(session, group, user_id, settlement.from_member_id):
        raise PermissionError("You can only delete settlements you created")
    # Pocket assignments on these rows are checked under the shared lock
    # order: accounts first, then the rows in id order, then the settlement.
    from app.services import goal_allocation_service
    from app.services.goal_service import _lock_pocket_account

    tx_ids = sorted(
        {tx_id for tx_id in (settlement.transaction_id, settlement.receiver_transaction_id) if tx_id},
        key=str,
    )
    account_ids = set(
        (
            await session.scalars(
                select(Transaction.account_id).where(
                    Transaction.id.in_(tx_ids), Transaction.workspace_id == workspace_id
                )
            )
        ).all()
    )
    # Credit cards cannot hold Pockets; skipping them matches sync_connection
    # and _lock_mutated_transactions so deleting a settlement spanning a synced
    # card and a checking account cannot AB-BA deadlock with a card sync.
    pocket_eligible_ids = (
        set(
            (
                await session.scalars(
                    select(Account.id).where(
                        Account.id.in_(account_ids),
                        Account.workspace_id == workspace_id,
                        Account.type != "credit_card",
                    )
                )
            ).all()
        )
        if account_ids
        else set()
    )
    for account_id in sorted(pocket_eligible_ids, key=str):
        await _lock_pocket_account(session, workspace_id, account_id)
    # Both rows it may delete, then the settlement, in the order linking and
    # a credit's save lock them.
    settlement = await _lock_settlement_after_credits(
        session, group_id, settlement_id, (settlement.transaction_id,)
    )
    if not settlement:
        return False
    # The payer's debit (when made from `account_id`) and the receiver's
    # credit were written by this settlement, so they go with it: left
    # behind, they keep moving the account balance for a payment the group
    # no longer records.
    created: list[Transaction] = []
    seen: set[uuid.UUID] = set()
    for tx_id in (settlement.transaction_id, settlement.receiver_transaction_id):
        if tx_id is None or tx_id in seen:
            continue
        seen.add(tx_id)
        tx = await _created_by_settlement(session, tx_id, settlement.id, workspace_id)
        if tx is not None:
            if tx.account_id not in account_ids:
                raise ValueError("Transaction account changed; retry this operation")
            created.append(tx)
    await goal_allocation_service.clear_transactions_allocations(session, workspace_id, created)
    await session.delete(settlement)
    keys = await _delete_created(session, created)
    await session.commit()
    await _remove_files(keys)
    return True


async def link_receiver_transaction(
    session: AsyncSession,
    group_id: uuid.UUID,
    settlement_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    transaction_id: uuid.UUID,
) -> Optional[GroupSettlement]:
    """Point a settlement at the credit that really reached the member being
    paid, who may not be the one who recorded it (#2207).

    The settlement's amount, its payer side and the group balance stay as
    they are. The credit the settlement wrote for the receiver goes, under
    the rules a deleted settlement follows; one that also carries the
    receiver's own work (splits, a transfer pair, another settlement) is only
    let go of, so the payment is counted once either way.
    """
    group = await _ensure_group_writable(session, group_id, workspace_id, user_id)
    if not group:
        return None
    # Locked, so an edit of its amount waits and the credit is checked
    # against the amount that stays; the new credit and the one it replaces
    # are locked first, the order a credit's own save uses.
    settlement = await _lock_settlement_after_credits(
        session, group_id, settlement_id, (transaction_id,)
    )
    if settlement is None:
        return None
    # The row can sit in the workspace that recorded it (the payer's), not in
    # the group's, and linking writes into both (ADR 0052).
    if settlement.workspace_id != group.workspace_id:
        await require_not_suspended(session, settlement.workspace_id)

    to_member = await session.get(GroupMember, settlement.to_member_id)
    receiver_user_id = (
        _receiver_user_id(group, to_member.linked_user_id, to_member.is_self)
        if to_member is not None
        else None
    )
    if receiver_user_id != user_id:
        raise PermissionError("Only the receiver can link their incoming transaction")

    previous_id = settlement.receiver_transaction_id
    if previous_id == transaction_id:
        return settlement

    tx = await _validate_receiver_transaction(
        session, transaction_id, settlement.currency, settlement.amount, workspace_id, user_id
    )
    account = await session.get(Account, tx.account_id)
    if account is None or account.is_closed:
        raise ValueError("The transaction's account is closed")

    created: list[Transaction] = []
    if previous_id is not None:
        previous = await _created_by_settlement(session, previous_id, settlement.id, workspace_id)
        if previous is not None:
            created.append(previous)

    settlement.receiver_transaction_id = tx.id
    await session.flush()
    keys = await _delete_created(session, created)
    await session.commit()
    await _remove_files(keys)
    await session.refresh(settlement)
    return settlement
