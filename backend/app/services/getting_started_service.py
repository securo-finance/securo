"""What a workspace already has, for the first steps on the dashboard.

Every answer is read from the workspace's own rows, never stored: an account
added from the accounts page, a statement imported or a budget created from
anywhere ticks its step the same way. The dashboard decides which steps to
show (modules, role, providers); this only counts.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.budget import Budget
from app.models.goal import Goal
from app.models.transaction import Transaction
from app.models.workspace import WorkspaceMember
from app.models.workspace_invitation import WorkspaceInvitation


@dataclass(frozen=True)
class GettingStartedProgress:
    #: More than the wallet every new workspace starts with, an opening
    #: balance on it, or a bank connection.
    accounts: bool
    transactions: bool
    bank_connection: bool
    budget: bool
    goal: bool
    #: Someone else is a member, or has an invitation waiting.
    shared: bool


async def _exists(session: AsyncSession, stmt) -> bool:
    return (await session.execute(stmt.limit(1))).first() is not None


async def get_progress(session: AsyncSession, workspace_id: uuid.UUID) -> GettingStartedProgress:
    open_accounts = (
        await session.execute(
            select(func.count(Account.id)).where(
                Account.workspace_id == workspace_id, Account.is_closed.is_(False)
            )
        )
    ).scalar_one()
    funded_account = await _exists(
        session,
        select(Account.id).where(
            Account.workspace_id == workspace_id,
            Account.is_closed.is_(False),
            Account.balance != Decimal("0"),
        ),
    )
    bank_connection = await _exists(
        session, select(BankConnection.id).where(BankConnection.workspace_id == workspace_id)
    )
    now = datetime.now(timezone.utc)
    members = (
        await session.execute(
            select(func.count(WorkspaceMember.id)).where(WorkspaceMember.workspace_id == workspace_id)
        )
    ).scalar_one()
    pending_invitation = await _exists(
        session,
        select(WorkspaceInvitation.id).where(
            WorkspaceInvitation.workspace_id == workspace_id,
            WorkspaceInvitation.accepted_at.is_(None),
            WorkspaceInvitation.revoked_at.is_(None),
            WorkspaceInvitation.expires_at > now,
        ),
    )
    return GettingStartedProgress(
        accounts=open_accounts > 1 or funded_account or bank_connection,
        transactions=await _exists(
            session, select(Transaction.id).where(Transaction.workspace_id == workspace_id)
        ),
        bank_connection=bank_connection,
        budget=await _exists(session, select(Budget.id).where(Budget.workspace_id == workspace_id)),
        goal=await _exists(session, select(Goal.id).where(Goal.workspace_id == workspace_id)),
        shared=members > 1 or pending_invitation,
    )
