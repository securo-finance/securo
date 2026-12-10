"""Propose-mutations.

In Securo's own runtime these tools NEVER write to the DB. They return a
structured proposal that the agent surfaces to the user. The user confirms
in the UI, which calls the existing Securo write endpoint to do the real
change. Keeps MCP safe and gives the user a chance to review.

When called via an *external* token (Claude Desktop, n8n, custom clients
— `ctx.external` is true), there is no Apply button to render. In that
case the tools accept an extra `apply: true` flag: first call returns
the preview as usual; a follow-up call with `apply=true` performs the
write directly. Internal callers never set `apply`, so behavior is
unchanged for Securo's own UI.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast

from pydantic import ValidationError
from pydantic_core import PydanticCustomError
from sqlalchemy import String, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.currency import (
    check_transaction_currency,
    clean_currency_input,
    normalize_currency_code,
    parse_supported_currency,
    same_currency,
)
from app.core.money import (
    MAX_FX_RATE,
    MAX_MONEY_AMOUNT,
    MoneyOutOfRange,
    bounded_fx_rate,
    bounded_money,
)
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.budget import Budget
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.goal import Goal
from app.models.group import Group, GroupMember
from app.models.invoice_schedule import InvoiceSchedule
from app.models.payee import Payee
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.fiscal.registry import TaxIdKind, normalise_and_validate
from app.schemas.budget import (
    BudgetCreate,
    BudgetUpdate,
    validate_budget_amount,
)
from app.schemas.category import CategoryCreate
from app.schemas.category_group import CategoryGroupCreate
from app.schemas.goal import GoalCreate, GoalUpdate
from app.schemas.payee import PayeeCreate, PayeeUpdate, TaxIdInput
from app.schemas.recurring_transaction import (
    RecurringTransactionCreate,
    RecurringTransactionUpdate,
    WeekendAdjustment,
)
from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
from app.schemas.transaction import TransactionCreate, TransactionType, TransactionUpdate
from app.schemas.transaction_category_line import TransactionCategoryLinesInput
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import (
    budget_service,
    category_group_service,
    category_line_service,
    category_service,
    fx_rate_service,
    goal_service,
    payee_service,
    recurring_transaction_service,
    rule_service,
    transaction_service,
)
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import (
    like_literal,
    num,
    parse_date,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)

# The notes column's own length, so a direct call cannot store more than the schema allows.
NOTES_MAX_LENGTH: int = cast(int, cast(String, Transaction.__table__.c.notes.type).length)


# Repeated in EVERY propose_* tool description. The LLM reads these when
# deciding when to use a tool AND when describing the result to the user.
# The strong "REQUIRES USER CONFIRMATION" framing prevents the model from
# saying "Pronto! Criei…" / "Done! I added…" — the action is NOT executed
# by the tool call; it only takes effect when the user clicks Apply (or
# the caller re-invokes with apply=true on the external transport).
_PROPOSAL_PREFACE = (
    "[PROPOSAL — PREVIEW ONLY, NOT EXECUTED. The user MUST confirm before "
    "the change happens. In Securo's UI an Apply button + diff card render "
    "automatically — do not duplicate the details in your reply. When you "
    "are running through an external MCP client (no Apply button in chat), "
    "pass apply=true on a follow-up call AFTER the user explicitly "
    "confirms in the conversation. Never set apply=true on the first call. "
    "Describe results as 'I prepared a proposal…' / 'Here's a preview…' — "
    "NEVER as 'I created' / 'Done' / 'Ready' unless the response includes "
    "applied=true.] "
)

# Apply flag, attached to every propose_* tool's parameters. Default false.
_APPLY_FIELD = {
    "type": "boolean",
    "default": False,
    "description": (
        "External clients only. When true (and the call is authenticated "
        "with an external MCP token), executes the change instead of "
        "returning a preview. Ignored by Securo's internal runtime."
    ),
}


# A split across categories, as `TransactionCategoryLinesInput` takes it.
_CATEGORY_LINES_FIELD: dict[str, Any] = {
    "type": "object",
    "description": "Optional: divide the amount across categories instead of one `category_id`.",
    "properties": {
        "share_type": {"type": "string", "enum": ["exact", "percent"]},
        "lines": {
            "type": "array",
            "minItems": 2,
            "items": {
                "type": "object",
                "properties": {
                    "category_id": {"type": "string", "format": "uuid"},
                    "amount": {"type": "number", "description": "Required for share_type='exact'"},
                    "share_pct": {"type": "number", "description": "Required for share_type='percent'"},
                },
                "required": ["category_id"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["share_type", "lines"],
    "additionalProperties": False,
}


async def _check_category_lines(
    session: AsyncSession,
    ws_id,
    amount: float,
    category_lines: dict[str, Any],
    *,
    tx_type: str,
    account: Account,
) -> dict[str, Any]:
    """Validate a `category_lines` argument with the same math a save runs,
    so a preview never promises a split the API would refuse. Returns
    `{payload, preview}` or `{error}`."""
    try:
        # Pydantic parses the ids and amounts; its ValidationError is a
        # ValueError, reported back like any other bad split.
        payload = TransactionCategoryLinesInput.model_validate(category_lines)
        resolved = category_line_service.materialize(Decimal(str(amount)), payload)
    except (ValueError, TypeError, KeyError) as exc:
        return {"error": f"invalid category_lines: {exc}"}
    line_cats = {
        c.id: c
        for c in (
            await session.execute(
                select(Category).where(
                    Category.id.in_([cid for cid, _, _, _ in resolved]),
                    Category.workspace_id == ws_id,
                )
            )
        ).scalars()
    }
    if len(line_cats) != len({cid for cid, _, _, _ in resolved}):
        return {"error": "category not found"}
    # The same eligibility the save checks, so a preview never offers a
    # split that Apply would then refuse.
    if any(c.is_ignored or c.is_hidden for c in line_cats.values()):
        return {"error": "an ignored or hidden category cannot hold part of a transaction"}
    if (
        tx_type == "credit"
        and account.type == "credit_card"
        and any(c.treat_as_transfer for c in line_cats.values())
    ):
        return {"error": "a credit on a credit card cannot have a part in a transfer category"}
    return {
        "payload": payload,
        "preview": [
            {
                "category_id": str(cid),
                "category_name": line_cats[cid].name,
                "amount": float(part),
                "share_pct": float(pct) if pct is not None else None,
            }
            for cid, part, pct, _ in resolved
        ],
    }


def _can_apply(ctx: CallContext, apply: bool) -> bool:
    """Gate: writes only happen when the caller is external, set apply, and
    holds a role that can write in the workspace."""
    return bool(apply) and ctx.external and ctx.can_write


@tool(
    name="propose_categorize",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for re-categorizing one or more transactions. "
        "Returns a summary of what would change and the resolved category. "
        "A transaction split across several categories is never "
        "re-categorized: it is listed with `is_category_split: true` and "
        "left as is (`skipped_split_count`). Tell the user, and change its "
        "parts in the app instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "minItems": 1,
            },
            "category_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_ids", "category_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_categorize(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_ids: list[str],
    category_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cat_id = parse_uuid(category_id)
    cat = (
        await session.execute(
            select(Category).where(Category.id == cat_id, Category.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if cat is None:
        return {"error": "category not found"}

    tx_ids = parse_uuid_list(transaction_ids) or []
    txs = (
        (
            await session.execute(
                select(Transaction).where(
                    Transaction.id.in_(tx_ids), Transaction.workspace_id == ws_id
                )
            )
        )
        .scalars()
        .all()
    )

    affected = [
        {
            "id": str(t.id),
            "description": t.description,
            "amount": num(t.amount),
            "currency": t.currency,
            "current_category_id": str(t.category_id) if t.category_id else None,
            "is_category_split": bool(t.has_category_lines),
        }
        for t in txs
    ]
    preview = {
        "kind": "categorize",
        "target_category": {"id": str(cat.id), "name": cat.name},
        "affected_count": len(affected),
        "affected": affected,
        "skipped_split_count": sum(1 for a in affected if a["is_category_split"]),
        "missing_ids": [str(t) for t in tx_ids if str(t) not in {a["id"] for a in affected}],
        "apply_endpoint": "POST /api/transactions/categorize",
    }

    if _can_apply(ctx, apply):
        if not affected:
            return {**preview, "error": "no matching transactions to update"}
        tx_uuids = [u for a in affected if (u := parse_uuid(a["id"])) is not None]
        updated = await transaction_service.bulk_update_category(
            session, ws_id, tx_uuids, cat.id
        )
        return {**preview, "applied": True, "updated_count": updated}

    return preview


@tool(
    name="propose_update_transaction_notes",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for editing one transaction's notes and tags. Tags "
        "are hashtags inside the notes (e.g. #trip). `notes` replaces the "
        "free text; `add_tags` and `remove_tags` are applied after it, and a "
        "tag already present is not added twice. Only the notes change: "
        "amount, date, account and category are never touched. Returns the "
        "current notes alongside the result so the user can compare."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {"type": "string", "format": "uuid"},
            "notes": {
                "type": "string",
                "maxLength": NOTES_MAX_LENGTH,
                "description": "Replaces the whole notes text; an empty string clears it",
            },
            "add_tags": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "description": "Tags to add, with or without the leading #",
            },
            "remove_tags": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "description": "Tags to remove, with or without the leading #",
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_update_transaction_notes(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    notes: str | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    if notes is None and not add_tags and not remove_tags:
        return {"error": "no changes provided"}
    ws_id = await resolve_workspace_id(session, ctx)
    tx = (
        await session.execute(
            select(Transaction).where(
                Transaction.id == parse_uuid(transaction_id),
                Transaction.workspace_id == ws_id,
            )
        )
    ).scalar_one_or_none()
    if tx is None:
        return {"error": "transaction not found"}

    new_notes = tx.notes if notes is None else (notes.strip() or None)
    if remove_tags:
        new_notes = transaction_service.notes_with_tags_removed(new_notes, remove_tags)
    if add_tags:
        new_notes = transaction_service.notes_with_tags_added(new_notes, add_tags)
    if new_notes is not None and len(new_notes) > NOTES_MAX_LENGTH:
        return {"error": f"notes must be {NOTES_MAX_LENGTH} characters or fewer"}
    if new_notes == tx.notes:
        return {"error": "the notes already read like that; nothing to change"}

    preview = {
        "kind": "update_transaction_notes",
        "target": {
            "id": str(tx.id),
            "description": tx.description,
            "date": tx.date.isoformat() if tx.date else None,
            "amount": num(tx.amount),
            "currency": tx.currency,
            "notes": tx.notes,
        },
        "changes": {"notes": new_notes},
        # Notes follow a transfer to its other leg, the same as an edit in
        # the UI, so the preview says so instead of surprising the user.
        "transfer_pair_id": str(tx.transfer_pair_id) if tx.transfer_pair_id else None,
        "apply_endpoint": f"PATCH /api/transactions/{tx.id}",
    }

    if _can_apply(ctx, apply):
        try:
            updated = await transaction_service.update_transaction(
                session, tx.id, ws_id, ctx.user_id, TransactionUpdate(notes=new_notes)
            )
        except ValueError as exc:
            return {**preview, "error": str(exc)}
        if updated is None:
            return {**preview, "error": "transaction not found"}
        return {**preview, "applied": True, "id": str(updated.id)}

    return preview


@tool(
    name="propose_create_category",
    description=_PROPOSAL_PREFACE
    + (
        "Preview the creation of a new category. Returns the proposed shape "
        "and any name collision detected."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 100},
            "group_id": {"type": "string", "format": "uuid"},
            "icon": {"type": "string"},
            "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
            "apply": _APPLY_FIELD,
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "categories"],
)
async def propose_create_category(
    *,
    session: AsyncSession,
    ctx: CallContext,
    name: str,
    group_id: str | None = None,
    icon: str | None = None,
    color: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    existing = (
        await session.execute(
            select(Category.id, Category.name).where(
                Category.workspace_id == ws_id,
                Category.name.ilike(like_literal(name.strip()), escape="\\"),
            )
        )
    ).first()
    preview = {
        "kind": "create_category",
        "proposed": {
            "name": name.strip(),
            "group_id": str(parse_uuid(group_id)) if group_id else None,
            "icon": icon or "circle-help",
            "color": color or "#6B7280",
        },
        "name_collision": {"id": str(existing.id), "name": existing.name} if existing else None,
        "apply_endpoint": "POST /api/categories",
    }

    if _can_apply(ctx, apply):
        if existing:
            return {**preview, "error": f"category named {existing.name!r} already exists"}
        created = await category_service.create_category(
            session,
            ws_id,
            ctx.user_id,
            CategoryCreate(
                name=preview["proposed"]["name"],
                group_id=parse_uuid(group_id) if group_id else None,
                icon=preview["proposed"]["icon"],
                color=preview["proposed"]["color"],
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


@tool(
    name="propose_create_category_group",
    description=_PROPOSAL_PREFACE
    + (
        "Preview the creation of a new category group (e.g. 'Pets', to hold "
        "'Food', 'Vet' and 'Insurance'). Returns the proposed shape and any "
        "name collision detected. Once applied, pass the returned id as "
        "`group_id` to propose_create_category."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 100},
            "icon": {"type": "string"},
            "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
            "apply": _APPLY_FIELD,
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "categories"],
)
async def propose_create_category_group(
    *,
    session: AsyncSession,
    ctx: CallContext,
    name: str,
    icon: str | None = None,
    color: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    existing = (
        await session.execute(
            select(CategoryGroup.id, CategoryGroup.name).where(
                CategoryGroup.workspace_id == ws_id,
                CategoryGroup.name.ilike(like_literal(name.strip()), escape="\\"),
            )
        )
    ).first()
    preview = {
        "kind": "create_category_group",
        "proposed": {
            "name": name.strip(),
            "icon": icon or "folder",
            "color": color or "#6B7280",
        },
        "name_collision": {"id": str(existing.id), "name": existing.name} if existing else None,
        "apply_endpoint": "POST /api/category-groups",
    }

    if _can_apply(ctx, apply):
        if existing:
            return {**preview, "error": f"category group named {existing.name!r} already exists"}
        created = await category_group_service.create_group(
            session,
            ws_id,
            ctx.user_id,
            CategoryGroupCreate(
                name=preview["proposed"]["name"],
                icon=preview["proposed"]["icon"],
                color=preview["proposed"]["color"],
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


def _budget_amount_refusal(amount: Decimal, *, allow_zero: bool = False) -> str | None:
    """The message the budget schema would answer, so a preview never proposes
    an amount the save rejects (issue #406)."""
    try:
        validate_budget_amount(amount, allow_zero=allow_zero)
    except PydanticCustomError as exc:
        return str(exc)
    return None


@tool(
    name="propose_create_budget",
    description=_PROPOSAL_PREFACE
    + (
        "Preview a budget creation for a category and month. Returns the "
        "proposal plus any existing budget for the same category/month. "
        "STRICT: if the user mentions a category that does NOT match an "
        "existing one (call list_categories first to verify), do not "
        "silently substitute a different category — instead, ask the user "
        "to confirm an alternative or call propose_create_category first "
        "to add the missing one."
    ),
    parameters={
        "type": "object",
        "properties": {
            "category_id": {"type": "string", "format": "uuid"},
            "month": {"type": "string", "format": "date"},
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "currency": {"type": "string"},
            "is_recurring": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["category_id", "month", "amount"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "budgets"],
)
async def propose_create_budget(
    *,
    session: AsyncSession,
    ctx: CallContext,
    category_id: str,
    month: str,
    amount: float,
    currency: str | None = None,
    is_recurring: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cat_id = parse_uuid(category_id)
    target_month = (parse_date(month) or app_today()).replace(day=1)
    new_amount = Decimal(str(amount))
    refusal = _budget_amount_refusal(new_amount)
    if refusal:
        return {"error": refusal}

    cat = (
        await session.execute(
            select(Category).where(Category.id == cat_id, Category.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if cat is None:
        return {"error": "category not found"}

    preview = {
        "kind": "create_budget",
        "proposed": {
            "category_id": str(cat.id),
            "category_name": cat.name,
            "month": target_month.isoformat(),
            "amount": float(new_amount),
            "currency": currency,
            "is_recurring": is_recurring,
        },
        "apply_endpoint": "POST /api/budgets",
    }

    if _can_apply(ctx, apply):
        created = await budget_service.create_budget(
            session,
            ws_id,
            ctx.user_id,
            BudgetCreate(
                category_id=cat.id,
                amount=new_amount,
                month=target_month,
                is_recurring=is_recurring,
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


@tool(
    name="propose_update_budget",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for changing the amount of an existing budget "
        "(e.g. 'raise my groceries budget to R$1,500'). Call list_budgets "
        "first to find the budget_id. For a recurring budget the new amount "
        "covers every month that budget applies to, the same as editing it "
        "on the budgets page. Returns the current amount alongside the new "
        "one so the user can compare."
    ),
    parameters={
        "type": "object",
        "properties": {
            "budget_id": {"type": "string", "format": "uuid"},
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "apply": _APPLY_FIELD,
        },
        "required": ["budget_id", "amount"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "budgets"],
)
async def propose_update_budget(
    *,
    session: AsyncSession,
    ctx: CallContext,
    budget_id: str,
    amount: float,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    row = await _budget_with_category_name(session, ws_id, budget_id)
    if row is None:
        return {"error": "budget not found"}
    budget, category_name = row

    if amount <= 0:
        return {"error": "amount must be greater than zero"}
    new_amount = Decimal(str(amount))
    refusal = _budget_amount_refusal(new_amount)
    if refusal:
        return {"error": refusal}
    # The new amount is in the proposer's currency, as the save stamps it;
    # the stored limit is compared in that currency too, at its month's rate.
    currency = await budget_service._primary_currency(session, ctx.user_id)
    current = await budget_service.amount_in_currency(
        session, budget.amount, budget.currency, currency, budget.month
    )
    if new_amount == current.quantize(Decimal("0.01")):
        return {"error": "the budget already has that amount; nothing to change"}

    preview = {
        "kind": "update_budget",
        "target": _budget_target(budget, category_name),
        "changes": {"amount": float(new_amount), "currency": currency},
        "apply_endpoint": f"PATCH /api/budgets/{budget.id}",
    }

    if _can_apply(ctx, apply):
        updated = await budget_service.update_budget(
            session, budget.id, ws_id, BudgetUpdate(amount=new_amount), ctx.user_id
        )
        if updated is None:
            return {**preview, "error": "budget not found"}
        return {**preview, "applied": True, "id": str(updated.id)}

    return preview


@tool(
    name="propose_delete_budget",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for deleting a budget (e.g. 'drop the budget for "
        "streaming'). Call list_budgets first to find the budget_id. "
        "Deleting a recurring budget removes it from every month it covers; "
        "the category and its transactions are untouched."
    ),
    parameters={
        "type": "object",
        "properties": {
            "budget_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["budget_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "budgets"],
)
async def propose_delete_budget(
    *,
    session: AsyncSession,
    ctx: CallContext,
    budget_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    row = await _budget_with_category_name(session, ws_id, budget_id)
    if row is None:
        return {"error": "budget not found"}
    budget, category_name = row

    preview = {
        "kind": "delete_budget",
        "target": _budget_target(budget, category_name),
        "apply_endpoint": f"DELETE /api/budgets/{budget.id}",
    }

    if _can_apply(ctx, apply):
        ok = await budget_service.delete_budget(session, budget.id, ws_id)
        if not ok:
            return {**preview, "error": "budget not found"}
        return {**preview, "applied": True, "deleted": True}

    return preview


async def _budget_with_category_name(
    session: AsyncSession, ws_id: uuid.UUID, budget_id: str
) -> tuple[Budget, str | None] | None:
    row = (
        await session.execute(
            select(Budget, Category.name)
            .outerjoin(Category, Category.id == Budget.category_id)
            .where(Budget.id == parse_uuid(budget_id), Budget.workspace_id == ws_id)
        )
    ).first()
    if row is None:
        return None
    return row[0], row[1]


def _budget_target(budget: Budget, category_name: str | None) -> dict[str, Any]:
    return {
        "id": str(budget.id),
        "category_id": str(budget.category_id),
        "category_name": category_name,
        "month": budget.month.isoformat(),
        "amount": num(budget.amount),
        "currency": budget.currency,
        "is_recurring": bool(budget.is_recurring),
    }


@tool(
    name="propose_create_transaction",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for adding a one-off transaction (e.g. 'add a "
        "R$50 lunch today'). Validates the account/category exist; "
        "leaves currency to the account's default when not provided.\n\n"
        "Group splits: pass `group_id` + `splits` to attach a Splitwise-"
        "style breakdown. `splits.share_type='equal'` divides the amount "
        "evenly across the listed `member_ids` — perfect for 'crie no "
        "grupo dos Amigos e divida igualmente'. Use `'exact'` with a "
        "`share_amount` per member, or `'percent'` with `share_pct` per "
        "member, for custom shares. All members must belong to the same "
        "group as `group_id`. Call `list_groups` first to fetch IDs.\n\n"
        "Category split: pass `category_lines` (instead of `category_id`) "
        "to divide the amount across several categories, e.g. a receipt "
        "of 200 as 120 groceries + 80 household. Two or more lines; "
        "`share_type='exact'` with an `amount` per line adding up to "
        "`amount`, or `'percent'` with `share_pct` adding up to 100. Cannot "
        "be combined with `group_id`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "description": {"type": "string", "minLength": 1, "maxLength": 500},
            "amount": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": float(MAX_MONEY_AMOUNT),
                "description": "Absolute value, always positive — direction comes from `type`",
            },
            "type": {
                "type": "string",
                "enum": ["debit", "credit"],
                "description": "debit = expense, credit = income",
            },
            "account_id": {"type": "string", "format": "uuid"},
            "category_id": {"type": "string", "format": "uuid"},
            "date": {"type": "string", "format": "date", "description": "Defaults to today"},
            "currency": {"type": "string", "description": "Defaults to the account's currency"},
            "notes": {"type": "string"},
            "group_id": {
                "type": "string",
                "format": "uuid",
                "description": "Optional: attach to an expense-sharing group",
            },
            "splits": {
                "type": "object",
                "description": "Required when `group_id` is set. Defines how the amount is split among group members.",
                "properties": {
                    "share_type": {"type": "string", "enum": ["equal", "exact", "percent"]},
                    "members": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "member_id": {"type": "string", "format": "uuid"},
                                "share_amount": {
                                    "type": "number",
                                    "description": "Required for share_type='exact' (sum must equal `amount`)",
                                },
                                "share_pct": {
                                    "type": "number",
                                    "description": "Required for share_type='percent' (must sum to 100)",
                                },
                            },
                            "required": ["member_id"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["share_type", "members"],
                "additionalProperties": False,
            },
            "category_lines": _CATEGORY_LINES_FIELD,
            "apply": _APPLY_FIELD,
        },
        "required": ["description", "amount", "type", "account_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_create_transaction(
    *,
    session: AsyncSession,
    ctx: CallContext,
    description: str,
    amount: float,
    type: TransactionType,
    account_id: str,
    category_id: str | None = None,
    date: str | None = None,
    currency: str | None = None,
    notes: str | None = None,
    group_id: str | None = None,
    splits: dict[str, Any] | None = None,
    category_lines: dict[str, Any] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    if type not in ("debit", "credit"):
        return {"error": "type must be 'debit' or 'credit'"}
    ws_id = await resolve_workspace_id(session, ctx)
    acc_id = parse_uuid(account_id)
    acc = (
        await session.execute(
            select(Account).where(Account.id == acc_id, Account.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if acc is None:
        return {"error": "account not found"}

    cat = None
    if category_id:
        cat = (
            await session.execute(
                select(Category).where(
                    Category.id == parse_uuid(category_id), Category.workspace_id == ws_id
                )
            )
        ).scalar_one_or_none()
        if cat is None:
            return {"error": "category not found"}

    # Validate group + splits (if any) so the preview is honest.
    splits_preview: list[dict[str, Any]] | None = None
    group_name: str | None = None
    if group_id or splits:
        if not (group_id and splits):
            return {"error": "group_id and splits must be provided together"}
        gid = parse_uuid(group_id)
        # Group ownership stays user-scoped (Splitwise authorship check) —
        # the user_id column on `groups` represents the owner, not a
        # tenant filter.
        group = (
            await session.execute(
                select(Group).where(Group.id == gid, Group.user_id == ctx.user_id)
            )
        ).scalar_one_or_none()
        if group is None:
            return {"error": "group not found"}
        group_name = group.name

        share_type = splits.get("share_type")
        if share_type not in ("equal", "exact", "percent"):
            return {"error": f"invalid share_type: {share_type!r}"}
        members_in = splits.get("members") or []
        if not members_in:
            return {"error": "splits.members must not be empty"}
        member_ids = [parse_uuid(m["member_id"]) for m in members_in]
        rows = (
            (
                await session.execute(
                    select(GroupMember).where(
                        GroupMember.id.in_(member_ids), GroupMember.group_id == gid
                    )
                )
            )
            .scalars()
            .all()
        )
        if len(rows) != len(set(member_ids)):
            return {"error": "one or more members do not belong to the given group"}
        name_by_id = {m.id: m.name for m in rows}

        # Materialize a preview for the UI/LLM. The actual write happens
        # via POST /api/transactions which re-runs the same math.
        n = len(members_in)
        amt = float(amount)
        if share_type == "equal":
            per = round(amt / n, 2)
            residual = round(amt - per * (n - 1), 2)
            splits_preview = [
                {
                    "member_id": str(m["member_id"]),
                    "member_name": name_by_id.get(parse_uuid(m["member_id"]), "?"),
                    "share_amount": (residual if i == n - 1 else per),
                }
                for i, m in enumerate(members_in)
            ]
        elif share_type == "exact":
            total = round(sum((float(m.get("share_amount") or 0) for m in members_in), 0.0), 2)
            if abs(total - amt) > 0.01:
                return {"error": f"exact share amounts sum to {total}, expected {amt}"}
            splits_preview = [
                {
                    "member_id": str(m["member_id"]),
                    "member_name": name_by_id.get(parse_uuid(m["member_id"]), "?"),
                    "share_amount": float(m.get("share_amount") or 0),
                }
                for m in members_in
            ]
        else:  # percent
            pct_sum = round(sum((float(m.get("share_pct") or 0) for m in members_in), 0.0), 2)
            if abs(pct_sum - 100.0) > 0.01:
                return {"error": f"percent shares sum to {pct_sum}, expected 100"}
            running = 0.0
            splits_preview = []
            for i, m in enumerate(members_in):
                if i == n - 1:
                    share = round(amt - running, 2)
                else:
                    share = round(amt * float(m.get("share_pct") or 0) / 100.0, 2)
                    running += share
                splits_preview.append(
                    {
                        "member_id": str(m["member_id"]),
                        "member_name": name_by_id.get(parse_uuid(m["member_id"]), "?"),
                        "share_amount": share,
                        "share_pct": float(m.get("share_pct") or 0),
                    }
                )

    # Category split: validated with the same math the save runs, so the
    # preview never promises a split the API would refuse.
    lines_payload: TransactionCategoryLinesInput | None = None
    lines_preview: list[dict[str, Any]] | None = None
    if category_lines:
        if category_id:
            return {"error": "pass either category_id or category_lines, not both"}
        if group_id or splits:
            return {"error": "a category split cannot be combined with a group split"}
        checked = await _check_category_lines(
            session, ws_id, amount, category_lines, tx_type=type, account=acc
        )
        if "error" in checked:
            return checked
        lines_payload, lines_preview = checked["payload"], checked["preview"]

    target_date = parse_date(date) or _today()
    proposed: dict[str, Any] = {
        "description": description.strip(),
        "amount": float(amount),
        "currency": (currency or acc.currency or "USD").upper(),
        "type": type,
        "date": target_date.isoformat(),
        "account_id": str(acc.id),
        "account_name": acc.name,
        "category_id": str(cat.id) if cat else None,
        "category_name": cat.name if cat else None,
        "notes": (notes or None),
    }
    if lines_preview is not None and lines_payload is not None:
        proposed["category_lines"] = {
            "share_type": lines_payload.share_type,
            "lines": lines_preview,
        }
    if splits_preview is not None:
        assert splits is not None
        proposed["group_id"] = group_id
        proposed["group_name"] = group_name
        proposed["splits"] = {
            "share_type": splits["share_type"],
            "items": splits_preview,
        }
    preview = {
        "kind": "create_transaction",
        "proposed": proposed,
        "apply_endpoint": "POST /api/transactions",
    }

    if _can_apply(ctx, apply):
        # Re-shape splits for the service. The propose tool used `member_id`
        # but TransactionSplitInput uses `group_member_id`.
        splits_payload: TransactionSplitsInput | None = None
        if splits is not None:
            splits_payload = TransactionSplitsInput(
                share_type=splits["share_type"],
                splits=[
                    TransactionSplitInput(
                        group_member_id=mid,
                        share_amount=Decimal(str(m["share_amount"]))
                        if m.get("share_amount") is not None
                        else None,
                        share_pct=Decimal(str(m["share_pct"]))
                        if m.get("share_pct") is not None
                        else None,
                    )
                    for m in splits["members"]
                    if (mid := parse_uuid(m["member_id"])) is not None
                ],
            )
        try:
            created = await transaction_service.create_transaction(
                session,
                ws_id,
                ctx.user_id,
                TransactionCreate(
                    description=proposed["description"],
                    amount=Decimal(str(amount)),
                    date=target_date,
                    type=type,
                    account_id=acc.id,
                    category_id=cat.id if cat else None,
                    currency=proposed["currency"],
                    notes=notes,
                    splits=splits_payload,
                    category_lines=lines_payload,
                ),
            )
        except ValueError as exc:
            return {**preview, "error": str(exc)}
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


@tool(
    name="propose_create_recurring_transaction",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for adding a recurring transaction / subscription "
        "(e.g. 'Netflix R$55 every month on the 10th'). Frequency is one "
        "of weekly/biweekly/monthly/quarterly/semiannual/yearly. For monthly, "
        "quarterly, or semiannual use day_of_month (1-31). Pass "
        "`category_lines` instead of `category_id` for a bill split across "
        "categories (e.g. rent + condo fee + property tax in one payment); "
        "every occurrence then starts with that split. Same shape as in "
        "propose_create_transaction."
    ),
    parameters={
        "type": "object",
        "properties": {
            "description": {"type": "string", "minLength": 1, "maxLength": 500},
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "type": {"type": "string", "enum": ["debit", "credit"]},
            "frequency": {"type": "string", "enum": ["weekly", "biweekly", "monthly", "quarterly", "semiannual", "yearly"]},
            "weekend_adjustment": {
                "type": "string",
                "enum": ["none", "previous_friday", "next_monday"],
                "default": "none",
            },
            "day_of_month": {"type": "integer", "minimum": 1, "maximum": 31, "description": "Required for monthly, quarterly, or semiannual"},
            "start_date": {"type": "string", "format": "date", "description": "Defaults to today"},
            "end_date": {"type": "string", "format": "date"},
            "account_id": {"type": "string", "format": "uuid"},
            "category_id": {"type": "string", "format": "uuid"},
            "currency": {"type": "string"},
            "category_lines": _CATEGORY_LINES_FIELD,
            "apply": _APPLY_FIELD,
        },
        "required": ["description", "amount", "type", "frequency", "account_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "recurring"],
)
async def propose_create_recurring_transaction(
    *,
    session: AsyncSession,
    ctx: CallContext,
    description: str,
    amount: float,
    type: TransactionType,
    frequency: str,
    account_id: str,
    weekend_adjustment: WeekendAdjustment = "none",
    day_of_month: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    category_id: str | None = None,
    currency: str | None = None,
    category_lines: dict[str, Any] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    if type not in ("debit", "credit"):
        return {"error": "type must be 'debit' or 'credit'"}
    if frequency in ("monthly", "quarterly", "semiannual") and not day_of_month:
        return {"error": "day_of_month is required for monthly, quarterly, or semiannual frequency"}
    ws_id = await resolve_workspace_id(session, ctx)
    acc = (
        await session.execute(
            select(Account).where(
                Account.id == parse_uuid(account_id), Account.workspace_id == ws_id
            )
        )
    ).scalar_one_or_none()
    if acc is None:
        return {"error": "account not found"}
    cat = None
    if category_id:
        cat = (
            await session.execute(
                select(Category).where(
                    Category.id == parse_uuid(category_id), Category.workspace_id == ws_id
                )
            )
        ).scalar_one_or_none()
        if cat is None:
            return {"error": "category not found"}

    lines_payload: TransactionCategoryLinesInput | None = None
    lines_preview: list[dict[str, Any]] | None = None
    if category_lines:
        if category_id:
            return {"error": "pass either category_id or category_lines, not both"}
        checked = await _check_category_lines(
            session, ws_id, amount, category_lines, tx_type=type, account=acc
        )
        if "error" in checked:
            return checked
        lines_payload, lines_preview = checked["payload"], checked["preview"]

    target_start = parse_date(start_date) or _today()
    target_end = parse_date(end_date) if end_date else None
    # The account's currency only when none was sent: an empty or unsupported
    # code gets the same error as POST /api/recurring-transactions.
    try:
        cleaned = clean_currency_input(
            acc.currency if currency is None else currency, allow_null=False
        )
        resolved_currency = check_transaction_currency(str(cleaned), acc.currency)
    except ValueError as exc:
        return {"error": str(exc)}
    preview = {
        "kind": "create_recurring_transaction",
        "proposed": {
            "description": description.strip(),
            "amount": float(amount),
            "currency": resolved_currency,
            "type": type,
            "frequency": frequency,
            "weekend_adjustment": weekend_adjustment,
            "day_of_month": int(day_of_month) if day_of_month else None,
            "start_date": target_start.isoformat(),
            "end_date": target_end.isoformat() if target_end else None,
            "account_id": str(acc.id),
            "account_name": acc.name,
            "category_id": str(cat.id) if cat else None,
            "category_name": cat.name if cat else None,
            "category_lines": (
                {"share_type": lines_payload.share_type, "lines": lines_preview}
                if lines_payload is not None
                else None
            ),
        },
        "apply_endpoint": "POST /api/recurring-transactions",
    }

    if _can_apply(ctx, apply):
        created = await recurring_transaction_service.create_recurring_transaction(
            session,
            ws_id,
            ctx.user_id,
            RecurringTransactionCreate(
                description=description.strip(),
                amount=Decimal(str(amount)),
                currency=resolved_currency,
                type=type,
                frequency=frequency,
                weekend_adjustment=weekend_adjustment,
                day_of_month=int(day_of_month) if day_of_month else None,
                start_date=target_start,
                end_date=target_end,
                account_id=acc.id,
                category_id=cat.id if cat else None,
                category_lines=lines_payload,
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


@tool(
    name="propose_update_recurring_transaction",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for editing an existing recurring transaction "
        "(e.g. 'update my salary to R$8,000', 'change Netflix to R$60'). "
        "Pass the recurring_id and only the fields you want to change. "
        "Returns the current values alongside the proposed changes so the "
        "user can compare before confirming."
    ),
    parameters={
        "type": "object",
        "properties": {
            "recurring_id": {"type": "string", "format": "uuid"},
            "description": {"type": "string", "minLength": 1, "maxLength": 500},
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "frequency": {"type": "string", "enum": ["weekly", "biweekly", "monthly", "quarterly", "semiannual", "yearly"]},
            "weekend_adjustment": {
                "type": "string",
                "enum": ["none", "previous_friday", "next_monday"],
            },
            "day_of_month": {"type": "integer", "minimum": 1, "maximum": 31},
            "end_date": {"type": "string", "format": "date"},
            "category_id": {"type": "string", "format": "uuid"},
            "is_active": {"type": "boolean"},
            "apply": _APPLY_FIELD,
        },
        "required": ["recurring_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "recurring"],
)
async def propose_update_recurring_transaction(
    *,
    session: AsyncSession,
    ctx: CallContext,
    recurring_id: str,
    description: str | None = None,
    amount: float | None = None,
    frequency: str | None = None,
    weekend_adjustment: str | None = None,
    day_of_month: int | None = None,
    end_date: str | None = None,
    category_id: str | None = None,
    is_active: bool | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rid = parse_uuid(recurring_id)
    rt = (
        await session.execute(
            select(RecurringTransaction).where(
                RecurringTransaction.id == rid, RecurringTransaction.workspace_id == ws_id
            )
        )
    ).scalar_one_or_none()
    if rt is None:
        return {"error": "recurring transaction not found"}

    cat = None
    if category_id:
        cat = (
            await session.execute(
                select(Category).where(
                    Category.id == parse_uuid(category_id), Category.workspace_id == ws_id
                )
            )
        ).scalar_one_or_none()
        if cat is None:
            return {"error": "category not found"}

    changes: dict[str, Any] = {}
    if description is not None:
        changes["description"] = description.strip()
    if amount is not None:
        changes["amount"] = float(amount)
    if frequency is not None:
        changes["frequency"] = frequency
    if weekend_adjustment is not None:
        changes["weekend_adjustment"] = weekend_adjustment
    if day_of_month is not None:
        changes["day_of_month"] = int(day_of_month)
    if end_date is not None:
        parsed_end = parse_date(end_date)
        changes["end_date"] = parsed_end.isoformat() if parsed_end else None
    if cat is not None:
        changes["category_id"] = str(cat.id)
    if is_active is not None:
        changes["is_active"] = bool(is_active)

    if not changes:
        return {"error": "no changes provided"}

    preview = {
        "kind": "update_recurring_transaction",
        "target": {
            "id": str(rt.id),
            "description": rt.description,
            "amount": num(rt.amount),
            "currency": rt.currency,
            "frequency": rt.frequency,
            "weekend_adjustment": rt.weekend_adjustment,
            "day_of_month": rt.day_of_month,
            "is_active": bool(getattr(rt, "is_active", True)),
        },
        "changes": changes,
        "apply_endpoint": f"PATCH /api/recurring-transactions/{rt.id}",
    }

    if _can_apply(ctx, apply):
        update_data: dict[str, Any] = {}
        if "description" in changes:
            update_data["description"] = changes["description"]
        if "amount" in changes:
            update_data["amount"] = Decimal(str(changes["amount"]))
        if "frequency" in changes:
            update_data["frequency"] = changes["frequency"]
        if "weekend_adjustment" in changes:
            update_data["weekend_adjustment"] = changes["weekend_adjustment"]
        if "day_of_month" in changes:
            update_data["day_of_month"] = changes["day_of_month"]
        if "end_date" in changes:
            update_data["end_date"] = (
                parse_date(changes["end_date"]) if changes["end_date"] else None
            )
        if "category_id" in changes:
            update_data["category_id"] = parse_uuid(changes["category_id"])
        if "is_active" in changes:
            update_data["is_active"] = changes["is_active"]
        updated = await recurring_transaction_service.update_recurring_transaction(
            session, rt.id, ws_id, RecurringTransactionUpdate(**update_data)
        )
        if updated is None:
            return {**preview, "error": "recurring transaction not found"}
        return {**preview, "applied": True, "id": str(updated.id)}

    return preview


@tool(
    name="propose_cancel_recurring_transaction",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for cancelling a recurring transaction (e.g. "
        "'cancel that subscription'). Two modes: 'deactivate' keeps the "
        "history but stops future occurrences (recommended); 'delete' "
        "removes it entirely."
    ),
    parameters={
        "type": "object",
        "properties": {
            "recurring_id": {"type": "string", "format": "uuid"},
            "mode": {"type": "string", "enum": ["deactivate", "delete"], "default": "deactivate"},
            "apply": _APPLY_FIELD,
        },
        "required": ["recurring_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "recurring"],
)
async def propose_cancel_recurring_transaction(
    *,
    session: AsyncSession,
    ctx: CallContext,
    recurring_id: str,
    mode: str = "deactivate",
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rt = (
        await session.execute(
            select(RecurringTransaction).where(
                RecurringTransaction.id == parse_uuid(recurring_id),
                RecurringTransaction.workspace_id == ws_id,
            )
        )
    ).scalar_one_or_none()
    if rt is None:
        return {"error": "recurring transaction not found"}

    if mode == "delete":
        endpoint = f"DELETE /api/recurring-transactions/{rt.id}"
    else:
        endpoint = f"PATCH /api/recurring-transactions/{rt.id}  body={{is_active: false}}"

    preview = {
        "kind": "cancel_recurring_transaction",
        "mode": mode,
        "target": {
            "id": str(rt.id),
            "description": rt.description,
            "amount": num(rt.amount),
            "currency": rt.currency,
            "frequency": rt.frequency,
            "is_active": bool(getattr(rt, "is_active", True)),
        },
        "apply_endpoint": endpoint,
    }

    if _can_apply(ctx, apply):
        if mode == "delete":
            ok = await recurring_transaction_service.delete_recurring_transaction(
                session, rt.id, ws_id
            )
            if not ok:
                return {**preview, "error": "recurring transaction not found"}
            return {**preview, "applied": True, "deleted": True}
        # deactivate path
        updated = await recurring_transaction_service.update_recurring_transaction(
            session, rt.id, ws_id, RecurringTransactionUpdate(is_active=False)
        )
        if updated is None:
            return {**preview, "error": "recurring transaction not found"}
        return {**preview, "applied": True, "id": str(updated.id), "is_active": False}

    return preview


@tool(
    name="propose_create_routine",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for a routine: work YOU (this agent) will do on your own, on a "
        "schedule, with no one watching, then report to the user (ADR 0070). Use it when "
        "the user asks for something recurring ('every Monday check my budgets', 'each "
        "morning look for uncategorized transactions', 'once a week search the web for "
        "cheaper alternatives to my subscriptions'). `instructions` run later, alone: "
        "write them so they make sense without this chat, say what to check, with what "
        "goal, and when it is worth telling the user. `schedule` is structured, in the "
        "workspace's timezone: {frequency: 'hourly', every: N} (1 to 24 hours), "
        "{frequency: 'daily', time: 'HH:MM'}, {frequency: 'weekly', weekdays: ['mon'..'sun'] "
        "(e.g. ['fri'] for Fridays, ['mon','tue','wed','thu','fri'] for weekdays), time: 'HH:MM'}, "
        "{frequency: 'monthly', day: 1..31, time: 'HH:MM'} "
        "or {frequency: 'once', at: 'YYYY-MM-DDTHH:MM'}. Ask the user when the time is "
        "unclear. `notify`: 'new' (report only when there is news; the default) or 'always' "
        "(every run reports: reminders, summaries). A one-off defaults to 'always'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 120},
            "instructions": {"type": "string", "minLength": 1, "maxLength": 4000},
            "schedule": {
                "type": "object",
                "properties": {
                    "frequency": {"type": "string", "enum": ["hourly", "daily", "weekly", "monthly", "once"]},
                    "every": {"type": "integer", "minimum": 1, "maximum": 24},
                    "time": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
                    "weekdays": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]},
                    },
                    "day": {"type": "integer", "minimum": 1, "maximum": 31},
                    "at": {"type": "string"},
                },
                "required": ["frequency"],
            },
            "notify": {"type": "string", "enum": ["new", "always"]},
            "apply": _APPLY_FIELD,
        },
        "required": ["name", "instructions", "schedule"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "routines"],
)
async def propose_create_routine(
    *,
    session: AsyncSession,
    ctx: CallContext,
    name: str,
    instructions: str,
    schedule: dict[str, Any],
    notify: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    from datetime import datetime, timezone

    from app.agents.services import routine_schedule, routine_service
    from app.core.app_clock import workspace_timezone
    from app.models.workspace import Workspace

    ws_id = await resolve_workspace_id(session, ctx)
    tz_name = workspace_timezone(
        await session.scalar(select(Workspace.timezone).where(Workspace.id == ws_id))
    ).key
    now = datetime.now(timezone.utc)
    try:
        rule = routine_schedule.normalize(schedule, tz=tz_name, now=now)
    except routine_schedule.ScheduleError as exc:
        # Said back so the model can fix the fields, with the time it is.
        local = now.astimezone(workspace_timezone(tz_name)).strftime("%Y-%m-%d %H:%M")
        return {"error": f"{exc}. It is now {local} in {tz_name}."}
    first = routine_schedule.next_run(rule, tz=tz_name, after=now)
    preview = {
        "kind": "create_routine",
        "proposed": {
            "agent_id": str(ctx.agent_id) if ctx.agent_id else None,
            "name": name.strip(),
            "instructions": instructions.strip(),
            "schedule": rule,
            "notify": notify or ("always" if rule.get("frequency") == "once" else "new"),
            "timezone": tz_name,
            "first_run": first.isoformat() if first else None,
        },
        "apply_endpoint": "POST /api/agents/routines",
    }
    if _can_apply(ctx, apply) and ctx.agent_id is None:
        # A routine is one of Securo's own agents' work: an outside client
        # has none to give it.
        return {
            **preview,
            "error": "A routine belongs to one of Securo's agents: set it up in that agent's Routines tab.",
        }
    if _can_apply(ctx, apply) and ctx.agent_id is not None:
        try:
            routine = await routine_service.create(
                session, ws_id, ctx.user_id, agent_id=ctx.agent_id, name=name, instructions=instructions,
                schedule=rule, notify=notify,
            )
        except routine_service.RoutineError as exc:
            return {**preview, "error": str(exc)}
        return {**preview, "applied": True, "id": str(routine.id)}
    return preview


async def _routine_target(session: AsyncSession, ctx: CallContext, routine_id: str):
    import uuid as _uuid

    from app.agents.services import routine_service

    ws_id = await resolve_workspace_id(session, ctx)
    try:
        routine = await routine_service.get(session, ws_id, _uuid.UUID(routine_id))
    except ValueError:
        return ws_id, None
    return ws_id, routine


def _routine_shown(routine: Any) -> dict[str, Any]:
    return {
        "id": str(routine.id), "name": routine.name, "instructions": routine.instructions,
        "schedule": routine.schedule, "notify": routine.notify, "active": routine.active,
    }


@tool(
    name="propose_update_routine",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for changing a routine (ADR 0070): pause it (active=false), switch it back "
        "on, rename it, rewrite its instructions, change when it runs or when it reports. Find its "
        "id with list_routines first. `schedule` takes the same shape as in propose_create_routine; "
        "pass only what changes."
    ),
    parameters={
        "type": "object",
        "properties": {
            "routine_id": {"type": "string", "format": "uuid"},
            "name": {"type": "string", "minLength": 1, "maxLength": 120},
            "instructions": {"type": "string", "minLength": 1, "maxLength": 4000},
            "schedule": {"type": "object"},
            "notify": {"type": "string", "enum": ["new", "always"]},
            "active": {"type": "boolean"},
            "apply": _APPLY_FIELD,
        },
        "required": ["routine_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "routines"],
)
async def propose_update_routine(
    *,
    session: AsyncSession,
    ctx: CallContext,
    routine_id: str,
    name: str | None = None,
    instructions: str | None = None,
    schedule: dict[str, Any] | None = None,
    notify: str | None = None,
    active: bool | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    from datetime import datetime, timezone

    from app.agents.services import routine_schedule, routine_service
    from app.core.app_clock import workspace_timezone
    from app.models.workspace import Workspace

    ws_id, routine = await _routine_target(session, ctx, routine_id)
    if routine is None:
        return {"error": "no such routine; list them with list_routines"}
    changes: dict[str, Any] = {}
    if name is not None:
        changes["name"] = name.strip()
    if instructions is not None:
        changes["instructions"] = instructions.strip()
    if notify is not None:
        changes["notify"] = notify
    if active is not None:
        changes["active"] = active
    if schedule is not None:
        tz_name = workspace_timezone(
            await session.scalar(select(Workspace.timezone).where(Workspace.id == ws_id))
        ).key
        now = datetime.now(timezone.utc)
        try:
            changes["schedule"] = routine_schedule.normalize(schedule, tz=tz_name, now=now)
        except routine_schedule.ScheduleError as exc:
            local = now.astimezone(workspace_timezone(tz_name)).strftime("%Y-%m-%d %H:%M")
            return {"error": f"{exc}. It is now {local} in {tz_name}."}
    if not changes:
        return {"error": "nothing to change"}
    preview = {
        "kind": "update_routine",
        "target": _routine_shown(routine),
        "changes": changes,
        "apply_endpoint": f"PATCH /api/agents/routines/{routine.id}",
    }
    if _can_apply(ctx, apply):
        if routine.user_id != ctx.user_id and ctx.role not in ("owner", "manager"):
            return {**preview, "error": "only who set it up, or the owner, changes it"}
        if "instructions" in changes or "schedule" in changes:
            routine.user_id = ctx.user_id
        try:
            await routine_service.update_routine(session, routine, **changes)
        except routine_service.RoutineError as exc:
            return {**preview, "error": str(exc)}
        return {**preview, "applied": True}
    return preview


@tool(
    name="propose_delete_routine",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for removing a routine (ADR 0070); its past reports go with it. To stop it "
        "for a while, propose_update_routine with active=false instead. Find its id with list_routines."
    ),
    parameters={
        "type": "object",
        "properties": {"routine_id": {"type": "string", "format": "uuid"}, "apply": _APPLY_FIELD},
        "required": ["routine_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "routines"],
)
async def propose_delete_routine(
    *, session: AsyncSession, ctx: CallContext, routine_id: str, apply: bool = False
) -> dict[str, Any]:
    from app.agents.services import routine_service

    _, routine = await _routine_target(session, ctx, routine_id)
    if routine is None:
        return {"error": "no such routine; list them with list_routines"}
    preview = {
        "kind": "delete_routine",
        "target": _routine_shown(routine),
        "apply_endpoint": f"DELETE /api/agents/routines/{routine.id}",
    }
    if _can_apply(ctx, apply):
        if routine.user_id != ctx.user_id and ctx.role not in ("owner", "manager"):
            return {**preview, "error": "only who set it up, or the owner, removes it"}
        await routine_service.delete(session, routine)
        return {**preview, "applied": True}
    return preview


@tool(
    name="propose_run_routine",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for running a routine once, now, outside its schedule (ADR 0070), when "
        "the user asks to run it ('run it now'). It runs in the background: its report arrives as "
        "a notification and with read_routine_report a minute or so later. Never say a routine "
        "ran, or what it found, before reading its report. Find its id with list_routines."
    ),
    parameters={
        "type": "object",
        "properties": {"routine_id": {"type": "string", "format": "uuid"}, "apply": _APPLY_FIELD},
        "required": ["routine_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "routines"],
)
async def propose_run_routine(
    *, session: AsyncSession, ctx: CallContext, routine_id: str, apply: bool = False
) -> dict[str, Any]:
    from app.agents.api.routines import dispatch
    from app.agents.services import routine_service

    _, routine = await _routine_target(session, ctx, routine_id)
    if routine is None:
        return {"error": "no such routine; list them with list_routines"}
    preview = {
        "kind": "run_routine",
        "target": _routine_shown(routine),
        "apply_endpoint": f"POST /api/agents/routines/{routine.id}/run",
    }
    if _can_apply(ctx, apply):
        if routine.user_id != ctx.user_id and ctx.role not in ("owner", "manager"):
            return {**preview, "error": "only who set it up, or the owner, runs it"}
        try:
            run = await routine_service.run_now(session, routine)
        except routine_service.RoutineError as exc:
            return {**preview, "error": str(exc)}
        dispatch(routine.workspace_id, run.id)
        return {**preview, "applied": True, "run_id": str(run.id)}
    return preview


@tool(
    name="propose_create_goal",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for creating a savings/financial goal (e.g. "
        "'set a R$10k goal for travel')."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "target_amount": {"type": "number", "exclusiveMinimum": 0},
            "currency": {"type": "string", "description": "Defaults to user's primary currency"},
            "deadline": {"type": "string", "format": "date"},
            "initial_amount": {
                "type": "number",
                "minimum": 0,
                "description": "How much you've already saved",
            },
            "icon": {"type": "string"},
            "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
            "apply": _APPLY_FIELD,
        },
        "required": ["name", "target_amount"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "goals"],
)
async def propose_create_goal(
    *,
    session: AsyncSession,
    ctx: CallContext,
    name: str,
    target_amount: float,
    currency: str | None = None,
    deadline: str | None = None,
    initial_amount: float | None = None,
    icon: str | None = None,
    color: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    try:
        resolved_currency = parse_supported_currency("BRL" if currency is None else currency)
    except ValueError as exc:
        return {"error": str(exc)}
    resolved_deadline = parse_date(deadline) if deadline else None
    resolved_initial = float(initial_amount) if initial_amount is not None else 0.0
    preview = {
        "kind": "create_goal",
        "proposed": {
            "name": name.strip(),
            "target_amount": float(target_amount),
            "currency": resolved_currency,
            "deadline": resolved_deadline.isoformat() if resolved_deadline else None,
            "initial_amount": resolved_initial,
            "icon": icon or "target",
            "color": color or "#3B82F6",
        },
        "apply_endpoint": "POST /api/goals",
    }

    if _can_apply(ctx, apply):
        ws_id = await resolve_workspace_id(session, ctx)
        created = await goal_service.create_goal(
            session,
            ws_id,
            ctx.user_id,
            GoalCreate(
                name=name.strip(),
                target_amount=Decimal(str(target_amount)),
                current_amount=Decimal(str(resolved_initial)),
                currency=resolved_currency,
                target_date=resolved_deadline,
                icon=icon or "target",
                color=color or "#3B82F6",
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


_GOAL_STATUSES = ["active", "completed", "paused", "archived"]


@tool(
    name="propose_update_goal",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for editing an existing goal (e.g. 'I have saved "
        "R$3,000 for the trip now', 'move the deadline to December', "
        "'pause my car goal'). Call list_goals first to find the goal_id, "
        "then pass only the fields that change. `current_amount` is the "
        "progress of a manual goal; a goal that tracks an account, asset or "
        "net worth computes its progress itself, so it is refused there. "
        "`status` pauses, archives, completes or reactivates the goal. "
        "Returns the current values alongside the changes so the user can "
        "compare."
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal_id": {"type": "string", "format": "uuid"},
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "target_amount": {"type": "number", "exclusiveMinimum": 0},
            "current_amount": {
                "type": "number",
                "minimum": 0,
                "description": "How much is saved so far (manual goals only)",
            },
            "target_date": {
                "type": "string",
                "format": "date",
                "description": "New deadline (YYYY-MM-DD); an empty string removes it",
            },
            "status": {"type": "string", "enum": _GOAL_STATUSES},
            "apply": _APPLY_FIELD,
        },
        "required": ["goal_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "goals"],
)
async def propose_update_goal(
    *,
    session: AsyncSession,
    ctx: CallContext,
    goal_id: str,
    name: str | None = None,
    target_amount: float | None = None,
    current_amount: float | None = None,
    target_date: str | None = None,
    status: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    goal = (
        await session.execute(
            select(Goal).where(Goal.id == parse_uuid(goal_id), Goal.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if goal is None:
        return {"error": "goal not found"}

    requested: dict[str, Any] = {}
    if name is not None:
        if not name.strip():
            return {"error": "name cannot be empty"}
        requested["name"] = name.strip()
    if target_amount is not None:
        if target_amount <= 0:
            return {"error": "target_amount must be greater than zero"}
        requested["target_amount"] = Decimal(str(target_amount))
    if current_amount is not None:
        if goal.tracking_type != "manual":
            return {
                "error": (
                    f"this goal tracks its {goal.tracking_type.replace('_', ' ')}, "
                    "so its progress cannot be set by hand"
                )
            }
        if current_amount < 0:
            return {"error": "current_amount cannot be negative"}
        requested["current_amount"] = Decimal(str(current_amount))
    if target_date is not None:
        try:
            requested["target_date"] = parse_date(target_date)
        except ValueError:
            return {"error": f"invalid target_date {target_date!r}; use YYYY-MM-DD"}
    if status is not None:
        requested["status"] = status
    if not requested:
        return {"error": "no changes provided"}

    # Only what differs from the goal as stored goes into the proposal.
    update_data = {k: v for k, v in requested.items() if getattr(goal, k) != v}
    if not update_data:
        return {"error": "the goal already reads like that; nothing to change"}
    try:
        update = GoalUpdate(**update_data)
    except ValidationError as exc:
        return {"error": "; ".join(str(e["msg"]) for e in exc.errors())}

    changes: dict[str, Any] = {}
    for key, value in update.model_dump(exclude_unset=True).items():
        if isinstance(value, Decimal):
            changes[key] = float(value)
        elif key == "target_date":
            changes[key] = value.isoformat() if value else None
        else:
            changes[key] = value

    preview = {
        "kind": "update_goal",
        "target": {
            "id": str(goal.id),
            "name": goal.name,
            "target_amount": num(goal.target_amount),
            "current_amount": num(goal.current_amount),
            "currency": goal.currency,
            "target_date": goal.target_date.isoformat() if goal.target_date else None,
            "status": goal.status,
            "tracking_type": goal.tracking_type,
        },
        "changes": changes,
        "apply_endpoint": f"PATCH /api/goals/{goal.id}",
    }

    if _can_apply(ctx, apply):
        try:
            updated = await goal_service.update_goal(session, goal.id, ws_id, ctx.user_id, update)
        except ValueError as exc:
            return {**preview, "error": str(exc)}
        if updated is None:
            return {**preview, "error": "goal not found"}
        return {**preview, "applied": True, "id": str(updated.id)}

    return preview


def _today():
    from datetime import date as _d

    return _d.today()


@tool(
    name="propose_create_payee_rule",
    description=_PROPOSAL_PREFACE
    + (
        "Preview a rule that auto-categorizes future transactions matching "
        "a description pattern. Returns the proposed rule shape."
    ),
    parameters={
        "type": "object",
        "properties": {
            "match_pattern": {
                "type": "string",
                "description": "Substring to match in transaction description (case-insensitive)",
            },
            "category_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["match_pattern", "category_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "rules"],
)
async def propose_create_payee_rule(
    *,
    session: AsyncSession,
    ctx: CallContext,
    match_pattern: str,
    category_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cat_id = parse_uuid(category_id)
    cat = (
        await session.execute(
            select(Category).where(Category.id == cat_id, Category.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if cat is None:
        return {"error": "category not found"}

    preview = {
        "kind": "create_payee_rule",
        "proposed": {
            "match_pattern": match_pattern,
            "category_id": str(cat.id),
            "category_name": cat.name,
        },
        "apply_endpoint": "POST /api/rules",
    }

    if _can_apply(ctx, apply):
        created = await rule_service.create_rule(
            session,
            ws_id,
            ctx.user_id,
            RuleCreate(
                name=f"Auto-categorize: {match_pattern}",
                conditions_op="and",
                conditions=[RuleCondition(field="description", op="contains", value=match_pattern)],
                actions=[RuleAction(op="set_category", value=str(cat.id))],
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


def _payee_snapshot(payee) -> dict[str, Any]:
    """The fields a payee update can touch, small enough for an LLM."""
    return {
        "id": str(payee.id),
        "name": payee.name,
        "type": payee.type,
        "source": payee.source,
        "is_favorite": bool(payee.is_favorite),
        "notes": payee.notes,
        "email": payee.email,
        "phone": payee.phone,
        "address": payee.address,
        "website": payee.website,
        "tax_ids": [{"kind": row.kind, "value": row.value} for row in payee.tax_ids],
    }


def _normalise_tax_ids(
    tax_ids: list[dict[str, Any]],
) -> tuple[list[dict[str, str]] | None, str | None]:
    """Validate the incoming document set without writing it.

    The service repeats this on apply. Doing it here means a preview shows
    the reason a document would be refused instead of pretending the whole
    change is ready and failing halfway through.
    """
    normalised: list[dict[str, str]] = []
    seen: set[TaxIdKind] = set()
    for item in tax_ids:
        raw_kind = item.get("kind")
        try:
            kind = TaxIdKind(raw_kind)
        except (TypeError, ValueError):
            return None, f"unknown_tax_id_kind:{raw_kind}"
        if kind in seen:
            return None, f"duplicate_tax_id:{kind.value}"
        seen.add(kind)
        value, error = normalise_and_validate(kind, str(item.get("value") or ""))
        if error == "empty":
            # An emptied field means "remove this document", not "store
            # nothing"; mirrors payee_service._apply_tax_ids.
            continue
        if error:
            return None, f"invalid_tax_id:{kind.value}:{error}"
        normalised.append({"kind": kind.value, "value": value})
    return normalised, None


@tool(
    name="propose_create_payee",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for adding a payee (counterparty) that does not "
        "exist yet. Returns any payee that already uses the same name, "
        "because the workspace refuses duplicates. `tax_ids` are validated "
        "on preview, so an invalid document is refused before anything is "
        "written."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "type": {"type": "string", "enum": ["person", "company"]},
            "notes": {"type": "string", "maxLength": 1000},
            "email": {"type": "string", "maxLength": 255},
            "phone": {"type": "string", "maxLength": 50},
            "address": {"type": "string", "maxLength": 500},
            "website": {"type": "string", "maxLength": 255},
            "tax_ids": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": [kind.value for kind in TaxIdKind],
                        },
                        "value": {"type": "string", "maxLength": 120},
                    },
                    "required": ["kind", "value"],
                    "additionalProperties": False,
                },
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "payees"],
)
async def propose_create_payee(
    *,
    session: AsyncSession,
    ctx: CallContext,
    name: str,
    type: Literal["person", "company"] | None = None,
    notes: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    address: str | None = None,
    website: str | None = None,
    tax_ids: list[dict[str, Any]] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cleaned = name.strip()
    if not cleaned:
        return {"error": "payee name cannot be empty"}

    proposed: dict[str, Any] = {"name": cleaned}
    for field, value in (
        ("type", type),
        ("notes", notes),
        ("email", email),
        ("phone", phone),
        ("address", address),
        ("website", website),
    ):
        if value is not None:
            proposed[field] = value

    normalised_tax_ids: list[dict[str, str]] = []
    if tax_ids is not None:
        normalised, error = _normalise_tax_ids(tax_ids)
        if error:
            # With the kind, the chat shows the person why it was refused.
            return {"kind": "create_payee", "error": error}
        if normalised is not None:
            normalised_tax_ids = normalised
            proposed["tax_ids"] = normalised

    # Same reason as propose_update_payee: the dispatcher does not enforce
    # the advertised schema, so validate before showing a preview.
    try:
        create_data = PayeeCreate(
            name=cleaned,
            type=type,
            notes=notes,
            email=email,
            phone=phone,
            address=address,
            website=website,
            tax_ids=[TaxIdInput(**item) for item in normalised_tax_ids],
        )
    except ValueError as exc:
        return {"error": str(exc)}

    existing = await payee_service.find_payee_by_name(session, ws_id, cleaned)
    preview = {
        "kind": "create_payee",
        "proposed": proposed,
        "existing": _payee_snapshot(existing) if existing is not None else None,
        "apply_endpoint": "POST /api/payees",
    }
    if existing is not None:
        # The service refuses this on apply; surface it in the preview so the
        # caller learns before anything is written.
        return {**preview, "applied": False, "error": "duplicate_payee_name"}

    if _can_apply(ctx, apply):
        try:
            created = await payee_service.create_payee(
                session, ws_id, ctx.user_id, create_data
            )
        except ValueError as exc:
            return {**preview, "applied": False, "error": str(exc)}
        fresh = await payee_service.get_payee(session, created.id, ws_id)
        return {
            **preview,
            "applied": True,
            "payee": _payee_snapshot(fresh or created),
        }

    return preview


@tool(
    name="propose_update_payee",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for editing one payee (counterparty), including "
        "its fiscal documents. Pass the payee_id and only the fields to "
        "change. `tax_ids` replaces the whole document set, so send every "
        "document the payee should keep. Returns the current values next "
        "to the proposed ones."
    ),
    parameters={
        "type": "object",
        "properties": {
            "payee_id": {"type": "string", "format": "uuid"},
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "type": {"type": "string", "enum": ["person", "company"]},
            "notes": {"type": "string", "maxLength": 1000},
            "email": {"type": "string", "maxLength": 255},
            "phone": {"type": "string", "maxLength": 50},
            "address": {"type": "string", "maxLength": 500},
            "website": {"type": "string", "maxLength": 255},
            "is_favorite": {"type": "boolean"},
            "tax_ids": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": [kind.value for kind in TaxIdKind],
                        },
                        "value": {"type": "string", "maxLength": 120},
                    },
                    "required": ["kind", "value"],
                    "additionalProperties": False,
                },
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["payee_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "payees"],
)
async def propose_update_payee(
    *,
    session: AsyncSession,
    ctx: CallContext,
    payee_id: str,
    name: str | None = None,
    type: str | None = None,
    notes: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    address: str | None = None,
    website: str | None = None,
    is_favorite: bool | None = None,
    tax_ids: list[dict[str, Any]] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    pid = parse_uuid(payee_id)
    payee = await payee_service.get_payee(session, pid, ws_id) if pid else None
    if payee is None:
        return {"error": "payee not found"}

    changes: dict[str, Any] = {}
    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            return {"error": "payee name cannot be empty"}
        clash = await payee_service.find_payee_by_name(session, ws_id, cleaned)
        if clash is not None and clash.id != payee.id:
            # With the kind, the chat shows the person why it was refused.
            return {
                "kind": "update_payee",
                "error": "duplicate_payee_name",
                "existing": _payee_snapshot(clash),
            }
        changes["name"] = cleaned
    if type is not None:
        changes["type"] = type
    if notes is not None:
        changes["notes"] = notes
    if email is not None:
        changes["email"] = email
    if phone is not None:
        changes["phone"] = phone
    if address is not None:
        changes["address"] = address
    if website is not None:
        changes["website"] = website
    if is_favorite is not None:
        # Left as sent: PayeeUpdate turns "true"/"false" into a bool and
        # rejects anything else, so bool("false") cannot come out true.
        changes["is_favorite"] = is_favorite

    normalised_tax_ids: list[dict[str, str]] | None = None
    if tax_ids is not None:
        normalised_tax_ids, error = _normalise_tax_ids(tax_ids)
        if error:
            return {"kind": "update_payee", "error": error}
        changes["tax_ids"] = normalised_tax_ids

    if not changes:
        return {"error": "no changes provided"}

    # The MCP dispatcher passes arguments straight to the handler, so an
    # external client can send a value the advertised schema forbids. Build
    # the update here: a preview must not describe a change the apply path
    # will refuse.
    update_data: dict[str, Any] = dict(changes)
    if normalised_tax_ids is not None:
        update_data["tax_ids"] = [TaxIdInput(**item) for item in normalised_tax_ids]
    try:
        validated_update = PayeeUpdate(**update_data)
    except ValueError as exc:
        return {"error": str(exc)}

    # The preview shows the value the apply path will write, not the one
    # the client sent.
    if validated_update.is_favorite is not None:
        changes["is_favorite"] = validated_update.is_favorite

    preview = {
        "kind": "update_payee",
        "target": _payee_snapshot(payee),
        "changes": changes,
        "apply_endpoint": f"PATCH /api/payees/{payee.id}",
    }

    if _can_apply(ctx, apply):
        try:
            updated = await payee_service.update_payee(
                session, payee.id, ws_id, validated_update
            )
        except ValueError as exc:
            return {**preview, "applied": False, "error": str(exc)}
        if updated is None:
            return {**preview, "applied": False, "error": "payee not found"}
        fresh = await payee_service.get_payee(session, updated.id, ws_id)
        return {
            **preview,
            "applied": True,
            "payee": _payee_snapshot(fresh or updated),
        }

    return preview


@tool(
    name="propose_merge_payees",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for merging one or more payees into another. The "
        "target keeps the history: transactions, invoices and fiscal "
        "documents move to it. A document whose kind the target already "
        "holds is dropped, because one payee carries one document per "
        "kind; the target's value stays and the first source in source_ids "
        "wins a shared kind. A source with a live recurring invoice "
        "schedule is refused, because the agreement is about the future; "
        "an ended one moves with its invoices. Use this for a duplicate "
        "counterparty, never for a rename: a rename is propose_update_payee."
    ),
    parameters={
        "type": "object",
        "properties": {
            "source_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "minItems": 1,
            },
            "target_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["source_ids", "target_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "payees"],
)
async def propose_merge_payees(
    *,
    session: AsyncSession,
    ctx: CallContext,
    source_ids: list[str],
    target_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    tid = parse_uuid(target_id)
    target = await payee_service.get_payee(session, tid, ws_id) if tid else None
    if target is None:
        return {"error": "target payee not found"}

    parsed_sources = list(dict.fromkeys(parse_uuid_list(source_ids) or []))
    if not parsed_sources:
        return {"error": "source_ids is required"}
    if tid in parsed_sources:
        return {"error": "target payee cannot also be a source"}

    sources: list[dict[str, Any]] = []
    transactions_to_reassign = 0
    live_schedules = 0
    documents_deleted: list[dict[str, str]] = []
    # merge_payees moves a source's documents onto the target unless the
    # target already holds that kind, so the preview has to walk the sources
    # in the same order to know which rows are actually lost: the target's
    # kinds are claimed first, then each source's in turn.
    held_kinds = {row.kind for row in target.tax_ids}
    for source_id in parsed_sources:
        source = await payee_service.get_payee(session, source_id, ws_id)
        if source is None:
            return {"error": f"source payee {source_id} not found"}
        count = int(
            await session.scalar(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.payee_id == source_id)
            )
            or 0
        )
        # Only a live agreement blocks the merge. An ended one is history
        # and moves to the target with the invoices it issued.
        live_schedule_count = int(
            await session.scalar(
                select(func.count())
                .select_from(InvoiceSchedule)
                .where(InvoiceSchedule.payee_id == source_id)
                .where(InvoiceSchedule.status != "ended")
            )
            or 0
        )
        transactions_to_reassign += count
        live_schedules += live_schedule_count
        source_tax_ids = [
            {"kind": row.kind, "value": row.value} for row in source.tax_ids
        ]
        # Only a document whose kind is already taken is lost: the row goes
        # down with the source instead of moving to the target. Listing
        # those rows is the only place the caller sees that a value is
        # about to disappear; the rest survive on the target.
        for document in source_tax_ids:
            if document["kind"] in held_kinds:
                documents_deleted.append(document)
            else:
                held_kinds.add(document["kind"])
        sources.append(
            {
                "id": str(source.id),
                "name": source.name,
                "transaction_count": count,
                "live_schedule_count": live_schedule_count,
                "tax_ids": source_tax_ids,
            }
        )

    preview = {
        "kind": "merge_payees",
        "target": {
            "id": str(target.id),
            "name": target.name,
            "transaction_count": int(
                await session.scalar(
                    select(func.count())
                    .select_from(Transaction)
                    .where(Transaction.payee_id == target.id)
                )
                or 0
            ),
            "tax_ids": [
                {"kind": row.kind, "value": row.value} for row in target.tax_ids
            ],
        },
        "sources": sources,
        "transactions_to_reassign": transactions_to_reassign,
        "documents_deleted": documents_deleted,
        "apply_endpoint": "POST /api/payees/merge",
    }

    if live_schedules:
        # The service refuses this on apply; the preview says so first so
        # the caller does not present a merge that cannot land.
        return {
            **preview,
            "applied": False,
            "error": f"payee_has_schedules:{live_schedules}",
        }

    if _can_apply(ctx, apply):
        try:
            reassigned = await payee_service.merge_payees(
                session, ws_id, target.id, parsed_sources
            )
        except ValueError as exc:
            return {**preview, "applied": False, "error": str(exc)}
        return {
            **preview,
            "applied": True,
            "transactions_reassigned": reassigned,
        }

    return preview


# --- propose_update_transaction ---------------------------------------------

_DESCRIPTION_MAX_LENGTH: int = cast(
    int, cast(String, Transaction.__table__.c.description.type).length
)


def _json_scalar(value: Any) -> Any:
    """JSON-safe form of a column value, for a preview or a snapshot."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


async def _transaction_snapshot(
    session: AsyncSession, tx: Transaction
) -> dict[str, Any]:
    """The row as the caller needs to see it next to the proposed change."""
    account = await session.get(Account, tx.account_id) if tx.account_id else None
    owner = await session.get(User, tx.user_id) if tx.user_id else None
    return {
        "id": str(tx.id),
        "date": tx.date.isoformat() if tx.date else None,
        "description": tx.description,
        "amount": num(tx.amount),
        "currency": tx.currency,
        "amount_primary": num(tx.amount_primary),
        # The stored conversion is in the display currency of the row's owner,
        # who in a shared workspace may not be the caller.
        "primary_currency": owner.primary_currency if owner else None,
        "fx_rate_used": num(tx.fx_rate_used),
        "type": tx.type,
        "status": tx.status,
        "account_id": str(tx.account_id) if tx.account_id else None,
        "account_name": account.name if account else None,
        "category_id": str(tx.category_id) if tx.category_id else None,
        "category_name": tx.category.name if tx.category else None,
        "payee_id": str(tx.payee_id) if tx.payee_id else None,
        "payee_name": tx.payee_entity.name if tx.payee_entity else None,
        "notes": tx.notes,
        "is_ignored": bool(tx.is_ignored),
        "exclude_from_pnl": bool(tx.exclude_from_pnl),
        "transfer_pair_id": str(tx.transfer_pair_id) if tx.transfer_pair_id else None,
    }


@tool(
    name="propose_update_transaction",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for editing one transaction (description, amount, "
        "date, type, currency, account, category, payee, notes, ignored, "
        "excluded from P&L, status). Pass only the fields to change; every "
        "other field stays as it is, except the FX conversion: changing "
        "`amount`, `currency` or `date` restamps the row from the market "
        "rate for its date, which replaces a manual rate, and the preview "
        "shows the resulting `amount_primary` and `fx_rate_used`. "
        "Foreign-currency rows: set "
        "`amount_primary` (the value in the primary currency) or "
        "`fx_rate_used`, and the other side is derived the same way the save "
        "derives it. `clear_fx=true` removes a manual FX override and lets "
        "Securo restamp the row from the current rate; it cannot be combined "
        "with `amount_primary` or `fx_rate_used`. On a transfer, amount, "
        "date, description and notes follow the other leg automatically, and "
        "`apply_to_transfer_pair=true` sends the category too. Returns the "
        "current row next to the proposed values, with the derived FX "
        "counterpart when relevant. Splits and category splits are not "
        "edited here."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {"type": "string", "format": "uuid"},
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": _DESCRIPTION_MAX_LENGTH,
            },
            "amount": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": float(MAX_MONEY_AMOUNT),
                "description": "Absolute value, always positive — direction comes from `type`",
            },
            "date": {"type": "string", "format": "date"},
            "type": {
                "type": "string",
                "enum": ["debit", "credit"],
                "description": "debit = expense, credit = income",
            },
            "currency": {"type": "string", "minLength": 3, "maxLength": 3},
            "account_id": {"type": "string", "format": "uuid"},
            "category_id": {"type": "string", "format": "uuid"},
            "payee_id": {"type": "string", "format": "uuid"},
            "notes": {
                "type": "string",
                "maxLength": NOTES_MAX_LENGTH,
                "description": "Replaces the whole notes text; an empty string clears it",
            },
            "amount_primary": {
                "type": "number",
                "minimum": 0,
                "maximum": float(MAX_MONEY_AMOUNT),
                "description": (
                    "Value in the primary currency. Setting it alone derives "
                    "fx_rate_used = amount_primary / amount. 0 is valid when "
                    "the conversion rounds to 0.00 (0.01 BRL at 0.2 is 0.00 USD)."
                ),
            },
            "fx_rate_used": {
                "type": "number",
                "minimum": 0,
                "maximum": float(MAX_FX_RATE),
                "description": (
                    "Rate from the transaction currency to the primary "
                    "currency. Setting it alone derives "
                    "amount_primary = amount * fx_rate_used. 0 is valid only "
                    "next to the amount_primary it was rounded from (a "
                    "conversion of 0.00, or one under 5e-11 of amount)."
                ),
            },
            "is_ignored": {"type": "boolean"},
            "exclude_from_pnl": {"type": "boolean"},
            "status": {
                "type": "string",
                "enum": ["posted", "pending"],
                "description": "posted = settled, pending = not yet settled",
            },
            "apply_to_transfer_pair": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Also send the category to the other leg of a transfer "
                    "pair. Amount, date, description and notes already follow "
                    "it whenever they change."
                ),
            },
            "clear_fx": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Remove the manual FX override and let Securo restamp the "
                    "primary amount. Cannot be combined with amount_primary "
                    "or fx_rate_used."
                ),
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_update_transaction(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    description: str | None = None,
    amount: float | None = None,
    date: str | None = None,
    type: str | None = None,
    currency: str | None = None,
    account_id: str | None = None,
    category_id: str | None = None,
    payee_id: str | None = None,
    notes: str | None = None,
    amount_primary: float | None = None,
    fx_rate_used: float | None = None,
    is_ignored: bool | None = None,
    exclude_from_pnl: bool | None = None,
    status: str | None = None,
    apply_to_transfer_pair: bool = False,
    clear_fx: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    try:
        tx_id = parse_uuid(transaction_id)
    except (TypeError, ValueError):
        return {"error": "invalid transaction_id"}
    if tx_id is None:
        return {"error": "invalid transaction_id"}
    tx = await transaction_service.get_transaction(session, tx_id, ws_id)
    if tx is None:
        return {"error": "transaction not found"}

    if clear_fx and (amount_primary is not None or fx_rate_used is not None):
        return {
            "error": "clear_fx cannot be combined with amount_primary or fx_rate_used"
        }

    changes: dict[str, Any] = {}
    # The names behind the ids in `changes`, for the person reading the card.
    new_names: dict[str, str] = {}
    if description is not None:
        cleaned = description.strip()
        if not cleaned:
            return {"error": "description cannot be empty"}
        if len(cleaned) > _DESCRIPTION_MAX_LENGTH:
            return {
                "error": (
                    f"description must be {_DESCRIPTION_MAX_LENGTH} "
                    "characters or fewer"
                )
            }
        changes["description"] = cleaned
    if amount is not None:
        # The same bound the PATCH applies: a value the column would round to
        # zero or refuse used to slip through the preview and come back from
        # the database as raw SQL text (issue #270).
        try:
            changes["amount"] = bounded_money(Decimal(str(amount)))
        except ValueError as exc:
            return {"error": str(exc)}
    if date is not None:
        try:
            parsed_date = parse_date(date)
        except (TypeError, ValueError):
            return {"error": "invalid date"}
        if parsed_date is None:
            return {"error": "date cannot be empty"}
        changes["date"] = parsed_date
    if type is not None:
        if type not in ("debit", "credit"):
            return {"error": "type must be 'debit' or 'credit'"}
        changes["type"] = type
    if currency is not None:
        code = normalize_currency_code(currency.strip())
        if not code or len(code) != 3:
            return {"error": "currency must be a 3-letter code"}
        changes["currency"] = code
    if account_id is not None:
        try:
            parsed_account = parse_uuid(account_id)
        except (TypeError, ValueError):
            return {"error": "invalid account_id"}
        if parsed_account is None:
            return {"error": "account_id cannot be empty"}
        account_name = (
            await session.execute(
                select(Account.name)
                .outerjoin(BankConnection)
                .where(
                    Account.id == parsed_account,
                    or_(
                        Account.workspace_id == ws_id,
                        BankConnection.workspace_id == ws_id,
                    ),
                )
            )
        ).scalar_one_or_none()
        if account_name is None:
            return {"error": "account not found"}
        changes["account_id"] = parsed_account
        new_names["account"] = account_name
    if category_id is not None:
        try:
            parsed_category = parse_uuid(category_id)
        except (TypeError, ValueError):
            return {"error": "invalid category_id"}
        if parsed_category is None:
            return {"error": "category_id cannot be empty"}
        category_name = (
            await session.execute(
                select(Category.name).where(
                    Category.id == parsed_category,
                    Category.workspace_id == ws_id,
                )
            )
        ).scalar_one_or_none()
        if category_name is None:
            return {"error": "category not found"}
        changes["category_id"] = parsed_category
        new_names["category"] = category_name
    if payee_id is not None:
        try:
            parsed_payee = parse_uuid(payee_id)
        except (TypeError, ValueError):
            return {"error": "invalid payee_id"}
        if parsed_payee is None:
            return {"error": "payee_id cannot be empty"}
        payee_name = (
            await session.execute(
                select(Payee.name).where(
                    Payee.id == parsed_payee,
                    Payee.workspace_id == ws_id,
                )
            )
        ).scalar_one_or_none()
        if payee_name is None:
            return {"error": "payee not found"}
        changes["payee_id"] = parsed_payee
        new_names["payee"] = payee_name
    if notes is not None:
        new_notes = notes.strip() or None
        if new_notes is not None and len(new_notes) > NOTES_MAX_LENGTH:
            return {"error": f"notes must be {NOTES_MAX_LENGTH} characters or fewer"}
        changes["notes"] = new_notes
    if amount_primary is not None:
        try:
            changes["amount_primary"] = bounded_money(
                Decimal(str(amount_primary)), "amount_primary", allow_zero=True
            )
        except ValueError as exc:
            return {"error": str(exc)}
    if fx_rate_used is not None:
        try:
            changes["fx_rate_used"] = bounded_fx_rate(
                Decimal(str(fx_rate_used)), "fx_rate_used", allow_zero=True
            )
        except ValueError as exc:
            return {"error": str(exc)}
    if is_ignored is not None:
        changes["is_ignored"] = bool(is_ignored)
    if exclude_from_pnl is not None:
        changes["exclude_from_pnl"] = bool(exclude_from_pnl)
    if status is not None:
        if status not in ("posted", "pending"):
            return {"error": "status must be 'posted' or 'pending'"}
        changes["status"] = status
    if apply_to_transfer_pair:
        changes["apply_to_transfer_pair"] = True
    if clear_fx:
        changes["amount_primary"] = None
        changes["fx_rate_used"] = None

    if not changes:
        return {"error": "no changes provided"}

    user = await session.get(User, ctx.user_id)
    target = await _transaction_snapshot(session, tx)
    preview: dict[str, Any] = {
        "kind": "update_transaction",
        "target": target,
        "changes": {key: _json_scalar(value) for key, value in changes.items()},
        **(
            {
                "change_labels": {
                    f"{field}_id": {"before": target[f"{field}_name"], "after": name}
                    for field, name in new_names.items()
                }
            }
            if new_names
            else {}
        ),
        "primary_currency": user.primary_currency if user else None,
        "apply_endpoint": f"PATCH /api/transactions/{tx.id}",
    }

    # The save derives the other side of an FX override, so the preview
    # computes it with the same math, against the amount the row will have.
    new_amount = changes.get("amount", tx.amount)
    if amount_primary is not None and fx_rate_used is not None:
        preview["derived"] = {
            "amount_primary": float(amount_primary),
            "fx_rate_used": float(fx_rate_used),
        }
    elif amount_primary is not None:
        rate = (
            Decimal(str(amount_primary)) / Decimal(str(new_amount))
            if new_amount
            else Decimal("1")
        )
        preview["derived"] = {"fx_rate_used": num(rate)}
    elif fx_rate_used is not None:
        primary = (
            Decimal(str(new_amount)) * Decimal(str(fx_rate_used))
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        preview["derived"] = {"amount_primary": num(primary)}
    elif clear_fx:
        preview["derived"] = {"amount_primary": "auto", "fx_rate_used": "auto"}
    elif {"amount", "currency", "date"} & set(changes):
        # Changing the amount, the currency or the date makes the save restamp
        # the row from the market rate for its date, which replaces a rate the
        # user typed. The preview has to show that conversion, and say when it
        # is only an estimate, instead of claiming every other field stays as
        # it is (issue #271).
        target_currency = changes.get("currency", tx.currency)
        amount = changes.get("amount", tx.amount)
        if user is not None and amount is not None:
            if same_currency(target_currency, user.primary_currency):
                # A row moving into the primary currency is stamped 1:1. One
                # already there has no conversion to show at all.
                if not same_currency(tx.currency, user.primary_currency):
                    preview["derived"] = {
                        "amount_primary": num(amount),
                        "fx_rate_used": num(Decimal("1")),
                        "note": (
                            "the row is now in the primary currency, so the "
                            "stored conversion becomes the amount at 1:1"
                        ),
                    }
            else:
                try:
                    stamp = await fx_rate_service.resolve_primary_stamp(
                        session,
                        user.primary_currency,
                        amount,
                        target_currency,
                        changes.get("date", tx.date),
                        # The preview never reaches the provider. It shows the
                        # rate stored for the date, or the closest stored one as
                        # an estimate, and says which.
                        allow_fetch=False,
                    )
                except MoneyOutOfRange as exc:
                    # The conversion at the stored rate overflows the column
                    # (issue #1795): surface the limit in the preview rather
                    # than failing the tool call.
                    preview["derived"] = {
                        "amount_primary": None,
                        "fx_rate_used": None,
                        "note": str(exc),
                    }
                else:
                    if stamp.amount_primary is None:
                        # No stored rate at all: the save resolves one, and the
                        # preview cannot know which, so it must not imply the row
                        # keeps its current conversion.
                        preview["derived"] = {
                            "amount_primary": "auto",
                            "fx_rate_used": "auto",
                            "note": (
                                "no market rate stored for this date: the save "
                                "resolves the rate automatically, so the preview "
                                "cannot show the exact conversion"
                            ),
                        }
                    else:
                        derived: dict[str, Any] = {
                            "amount_primary": num(stamp.amount_primary),
                            "fx_rate_used": num(stamp.fx_rate_used),
                        }
                        notes: list[str] = []
                        if not stamp.rate_is_exact_date:
                            derived["estimated"] = True
                            notes.append(
                                "estimated from the closest stored market rate; "
                                "the save uses the market rate for the row's date, "
                                "which may differ"
                            )
                        if (
                            tx.fx_rate_used is not None
                            and tx.fx_rate_used != stamp.fx_rate_used
                        ):
                            notes.append(
                                "the stored fx_rate_used is replaced by the market "
                                "rate for the row's date; pass amount_primary or "
                                "fx_rate_used to keep a manual conversion"
                            )
                        if notes:
                            derived["note"] = " ".join(notes)
                        preview["derived"] = derived

    if tx.transfer_pair_id:
        cascaded_fields = {"amount", "date", "description", "notes"} & set(changes)
        if apply_to_transfer_pair and "category_id" in changes:
            cascaded_fields.add("category_id")
        cascaded = sorted(cascaded_fields)
        preview["transfer_pair"] = {
            "id": str(tx.transfer_pair_id),
            "cascades": cascaded,
        }

    if not _can_apply(ctx, apply):
        return preview

    try:
        updated = await transaction_service.update_transaction(
            session, tx.id, ws_id, ctx.user_id, TransactionUpdate(**changes)
        )
    except ValueError as exc:
        return {**preview, "applied": False, "error": str(exc)}
    if updated is None:
        return {**preview, "applied": False, "error": "transaction not found"}

    fresh = await transaction_service.get_transaction(session, updated.id, ws_id)
    return {
        **preview,
        "applied": True,
        "transaction": await _transaction_snapshot(session, fresh or updated),
    }
