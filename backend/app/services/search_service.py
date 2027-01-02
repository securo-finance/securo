"""Global search across the user's financial entities.

Implements lightweight case-insensitive ILIKE matching across transactions,
accounts, payees, categories, goals and assets. Designed to power the
command palette (Cmd/Ctrl+K) on the frontend. Kept intentionally simple —
no full-text indexes required — but fast enough for tens of thousands of
rows thanks to per-entity LIMITs and trigger-word scoping.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Optional

from sqlalchemy import or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.shared_scope import in_bound_workspace, invited_group_member_ids
from app.models.account import Account, account_shown_name
from app.models.asset import Asset
from app.models.category import Category
from app.models.goal import Goal
from app.models.payee import Payee
from app.models.transaction import Transaction


EntityType = Literal[
    "transaction",
    "account",
    "payee",
    "category",
    "goal",
    "asset",
    "fiscal_document",
]


@dataclass
class SearchHit:
    type: EntityType
    id: str
    label: str
    subtitle: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    date: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    meta: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "id": self.id,
            "label": self.label,
            "subtitle": self.subtitle,
            "amount": float(self.amount) if self.amount is not None else None,
            "currency": self.currency,
            "date": self.date,
            "icon": self.icon,
            "color": self.color,
            "meta": self.meta or {},
        }


def _like(term: str) -> str:
    # Escape SQL LIKE wildcards the user typed, then wrap.
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def search_all(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    query: str,
    per_type_limit: int = 5,
) -> list[dict[str, Any]]:
    """Search across all entity types in the current workspace.

    Returns a flat list of hits ordered by entity type, newest first within
    each group. Matching is case-insensitive ILIKE on the most useful string
    columns per model.

    Transaction search additionally pulls in cross-workspace rows the
    caller participates in via group splits (the Splitwise projection
    — "concert" finds the parent that someone else paid for but is on
    the caller's settlement ledger).
    """
    term = (query or "").strip()
    if len(term) < 1:
        return []

    pattern = _like(term)
    hits: list[SearchHit] = []

    # -- Transactions -------------------------------------------------------
    from app.models.transaction_split import TransactionSplit

    # Same projection the statement uses (#1305): the viewer's shares from
    # another workspace, minus the rows they created (native in their own
    # workspace, never "shared").
    viewer_member_ids = invited_group_member_ids(user_id)
    shared_tx_ids = (
        select(TransactionSplit.transaction_id)
        .join(Transaction, Transaction.id == TransactionSplit.transaction_id)
        .where(
            TransactionSplit.group_member_id.in_(viewer_member_ids),
            Transaction.workspace_id != workspace_id,
            Transaction.user_id != user_id,
            in_bound_workspace(Transaction.workspace_id),
        )
        .distinct()
    )
    matches = or_(
        Transaction.description.ilike(pattern, escape="\\"),
        Transaction.payee.ilike(pattern, escape="\\"),
        Transaction.notes.ilike(pattern, escape="\\"),
    )
    # Two arms instead of one OR (#2100): as an OR the scope hid the
    # workspace_id index and every search read the whole table. This
    # workspace's rows come through that index, the shares by primary key;
    # the arms never overlap, since the second leaves out this workspace.
    # Each arm keeps only its newest hits before the union is cut.
    newest = (Transaction.date.desc(), Transaction.created_at.desc())
    arms = [
        select(Transaction.id, Transaction.date, Transaction.created_at)
        .where(Transaction.workspace_id == workspace_id, matches)
        .order_by(*newest)
        .limit(per_type_limit),
        select(Transaction.id, Transaction.date, Transaction.created_at)
        .where(
            Transaction.workspace_id != workspace_id,
            Transaction.id.in_(shared_tx_ids),
            matches,
        )
        .order_by(*newest)
        .limit(per_type_limit),
    ]
    hit_rows = union_all(*(arm.subquery().select() for arm in arms)).subquery()
    hit_ids = (
        select(hit_rows.c.id)
        .order_by(hit_rows.c.date.desc(), hit_rows.c.created_at.desc())
        .limit(per_type_limit)
        .subquery()
    )
    tx_result = await session.execute(
        select(Transaction)
        .join(hit_ids, hit_ids.c.id == Transaction.id)
        .order_by(*newest)
    )
    for tx in tx_result.scalars().all():
        hits.append(
            SearchHit(
                type="transaction",
                id=str(tx.id),
                label=tx.description,
                subtitle=tx.payee,
                amount=tx.amount,
                currency=tx.currency,
                date=tx.date.isoformat() if tx.date else None,
                meta={
                    "account_id": str(tx.account_id),
                    "category_id": str(tx.category_id) if tx.category_id else None,
                    # Split across categories: no category of its own.
                    "has_category_lines": bool(tx.has_category_lines),
                    "tx_type": tx.type,
                    "source": tx.source,
                },
            )
        )

    # -- Accounts -----------------------------------------------------------
    acc_result = await session.execute(
        select(Account)
        .where(
            Account.workspace_id == workspace_id,
            or_(
                Account.name.ilike(pattern, escape="\\"),
                Account.display_name.ilike(pattern, escape="\\"),
            ),
        )
        .order_by(Account.is_closed.asc(), account_shown_name().asc())
        .limit(per_type_limit)
    )
    for acc in acc_result.scalars().all():
        hits.append(
            SearchHit(
                type="account",
                id=str(acc.id),
                label=acc.shown_name,
                subtitle=acc.type,
                amount=acc.balance,
                currency=acc.currency,
                meta={"is_closed": acc.is_closed},
            )
        )

    # -- Payees -------------------------------------------------------------
    payee_result = await session.execute(
        select(Payee)
        .where(
            Payee.workspace_id == workspace_id,
            or_(
                Payee.name.ilike(pattern, escape="\\"),
                Payee.notes.ilike(pattern, escape="\\"),
            ),
        )
        .order_by(Payee.is_favorite.desc(), Payee.name.asc())
        .limit(per_type_limit)
    )
    for payee in payee_result.scalars().all():
        hits.append(
            SearchHit(
                type="payee",
                id=str(payee.id),
                label=payee.name,
                subtitle=payee.type,
                meta={"is_favorite": payee.is_favorite},
            )
        )

    # -- Categories ---------------------------------------------------------
    cat_result = await session.execute(
        select(Category)
        .where(
            Category.workspace_id == workspace_id,
            Category.name.ilike(pattern, escape="\\"),
        )
        .order_by(Category.name.asc())
        .limit(per_type_limit)
    )
    for cat in cat_result.scalars().all():
        hits.append(
            SearchHit(
                type="category",
                id=str(cat.id),
                label=cat.name,
                icon=cat.icon,
                color=cat.color,
            )
        )

    # -- Goals --------------------------------------------------------------
    goal_result = await session.execute(
        select(Goal)
        .where(
            Goal.workspace_id == workspace_id,
            Goal.name.ilike(pattern, escape="\\"),
        )
        .order_by(Goal.position.asc(), Goal.name.asc())
        .limit(per_type_limit)
    )
    for goal in goal_result.scalars().all():
        hits.append(
            SearchHit(
                type="goal",
                id=str(goal.id),
                label=goal.name,
                subtitle=goal.status,
                amount=goal.target_amount,
                currency=goal.currency,
                icon=goal.icon,
                color=goal.color,
            )
        )

    # -- Assets -------------------------------------------------------------
    asset_result = await session.execute(
        select(Asset)
        .where(
            Asset.workspace_id == workspace_id,
            or_(
                Asset.name.ilike(pattern, escape="\\"),
                Asset.display_name.ilike(pattern, escape="\\"),
            ),
        )
        .order_by(Asset.is_archived.asc(), Asset.position.asc(), Asset.name.asc())
        .limit(per_type_limit)
    )
    for asset in asset_result.scalars().all():
        hits.append(
            SearchHit(
                type="asset",
                id=str(asset.id),
                label=asset.display_label,
                subtitle=asset.type,
                currency=asset.currency,
                meta={"is_archived": asset.is_archived},
            )
        )

    return [hit.to_dict() for hit in hits]
