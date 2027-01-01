# backend/app/services/rule_service.py
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from app.models.account import Account
from app.models.asset import Asset
from app.models.goal import GoalAllocation
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.category_group import CategoryGroup
from app.models.payee import Payee
from app.models.rule import Rule
from app.models.transaction import Transaction, provider_category_text
from app.models.transaction_split import TransactionSplit
from app.models.workspace import Workspace
from app.models.transaction_category_line import TransactionCategoryLine

from app.services.module_service import ModuleId, resolve_modules
from app.schemas.rule import (
    RuleAssetLink,
    RuleCreate,
    RuleExportPayload,
    RuleImportResponse,
    RulePreviewItem,
    RulePreviewLink,
    RuleGroupShare,
    RulePreviewResponse,
    RuleUpdate,
)
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import (
    asset_income_service,
    notification_service,
    rule_asset_links,
    split_service,
)
from app.services.category_defaults import (
    CATEGORY_TO_GROUP,
    DEFAULT_CATEGORIES,
    DEFAULT_GROUPS,
    default_category_source_keys,
    default_group_source_keys,
    localized_name,
    name_variants,
)
from app.services.category_service import get_assignable_category_ids
from app.services.rule_engine import (
    NOTES_MAX_LENGTH,
    apply_rule_actions,
    canonical_uuid_str,
    compile_rule_regex,
    evaluate_conditions,
)


class DuplicateRuleError(Exception):
    """Raised when a rule with the same name already exists for a user."""
    pass


_ALLOWED_CONDITION_FIELDS = {
    "description", "payee", "notes", "amount", "type", "account_id", "payee_id",
    "category_id", "category_group_id", "date", "status", "provider_category",
}
_CATEGORY_CONDITION_FIELDS = {"category_id", "category_group_id"}
_CATEGORY_CONDITION_OPS = {"equals", "not_equals"}
# Status is a closed set, so only equality makes sense and the value must be one
# of the statuses a transaction can carry.
_STATUS_CONDITION_OPS = {"equals", "not_equals"}
_STATUS_CONDITION_VALUES = {"pending", "posted"}
_ALLOWED_CONDITION_OPS = {
    "contains", "not_contains", "equals", "not_equals", "starts_with",
    "ends_with", "regex", "gt", "gte", "lt", "lte",
}
_ALLOWED_ACTION_OPS = {
    "set_category", "set_payee", "set_description", "append_notes", "ignore",
    "hide_from_dashboard",
    "add_to_group", "link_to_asset",
}
# The provider category is free text, so a numeric comparison would read the
# label as 0 and match every row, including those without provider data.
_PROVIDER_CATEGORY_CONDITION_OPS = {
    "contains", "not_contains", "equals", "not_equals", "starts_with",
    "ends_with", "regex",
}


def _rule_item_value(item, key: str):
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _flatten_conditions(conditions: list) -> list:
    """Return every leaf condition, unwrapping one level of AND/OR groups.

    A rule's condition list mixes leaves with groups that hold their own leaves
    (see `rule_engine.evaluate_conditions`). Field/operator checks apply to the
    leaves either way, and the schema caps nesting at one level.
    """
    leaves = []
    for node in conditions or []:
        nested = _rule_item_value(node, "conditions")
        if isinstance(nested, list):
            leaves.extend(nested)
        else:
            leaves.append(node)
    return leaves


async def validate_rule_definition(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    conditions: list,
    actions: list,
    *,
    user_id: uuid.UUID | None = None,
) -> None:
    """Refuse a rule the engine cannot run. `user_id` is the rule's owner,
    who shares the rows an `add_to_group` action adds to its group."""
    for condition in _flatten_conditions(conditions):
        field = _rule_item_value(condition, "field")
        op = _rule_item_value(condition, "op")
        if field not in _ALLOWED_CONDITION_FIELDS:
            raise ValueError(f"Invalid condition: unsupported field {field!r}")
        if op not in _ALLOWED_CONDITION_OPS:
            raise ValueError(
                f"Invalid condition: unsupported op {op!r} for field {field!r}"
            )
        if field == "status":
            if op not in _STATUS_CONDITION_OPS:
                raise ValueError(
                    f"Invalid condition: unsupported op {op!r} for field 'status'; "
                    "status supports only 'equals' and 'not_equals'"
                )
            value = str(_rule_item_value(condition, "value") or "").strip().lower()
            if value not in _STATUS_CONDITION_VALUES:
                raise ValueError(
                    f"Invalid condition: unsupported status value {value!r}; "
                    "use 'pending' or 'posted'"
                )
        if field == "provider_category" and op not in _PROVIDER_CATEGORY_CONDITION_OPS:
            raise ValueError(
                f"Invalid condition: unsupported op {op!r} for field 'provider_category'; "
                "provider_category accepts only contains, not_contains, equals, "
                "not_equals, starts_with, ends_with and regex"
            )
        if field == "category_id":
            if op not in _CATEGORY_CONDITION_OPS:
                raise ValueError(
                    f"Invalid condition: unsupported op {op!r} for field 'category_id'; "
                    "category_id supports only 'equals' and 'not_equals'"
                )
            value = _rule_item_value(condition, "value")
            canonical = canonical_uuid_str(value)
            if canonical is None:
                raise ValueError("Category not found")
            category_id = uuid.UUID(canonical)
            exists_result = await session.execute(
                select(Category.id).where(
                    Category.id == category_id,
                    Category.workspace_id == workspace_id,
                )
            )
            if exists_result.scalar_one_or_none() is None:
                raise ValueError("Category not found")
        elif field == "category_group_id":
            if op not in _CATEGORY_CONDITION_OPS:
                raise ValueError(
                    f"Invalid condition: unsupported op {op!r} for field 'category_group_id'; "
                    "category_group_id supports only 'equals' and 'not_equals'"
                )
            value = _rule_item_value(condition, "value")
            canonical = canonical_uuid_str(value)
            if canonical is None:
                raise ValueError("Category group not found")
            group_id = uuid.UUID(canonical)
            exists_result = await session.execute(
                select(CategoryGroup.id).where(
                    CategoryGroup.id == group_id,
                    CategoryGroup.workspace_id == workspace_id,
                )
            )
            if exists_result.scalar_one_or_none() is None:
                raise ValueError("Category group not found")
        if op == "regex":
            compile_rule_regex(str(_rule_item_value(condition, "value") or ""))

    for action in actions or []:
        op = _rule_item_value(action, "op")
        value = _rule_item_value(action, "value")
        if op not in _ALLOWED_ACTION_OPS:
            raise ValueError(f"Invalid action: unsupported op {op!r}")
        if op == "set_category":
            try:
                category_id = uuid.UUID(str(value))
            except (TypeError, ValueError):
                raise ValueError("Category not found")
            exists_result = await session.execute(
                select(Category.id).where(
                    Category.id == category_id,
                    Category.workspace_id == workspace_id,
                )
            )
            if exists_result.scalar_one_or_none() is None:
                raise ValueError("Category not found")
        elif op == "set_payee":
            try:
                payee_id = uuid.UUID(str(value))
            except (TypeError, ValueError):
                raise ValueError("Payee not found")
            exists_result = await session.execute(
                select(Payee.id).where(
                    Payee.id == payee_id,
                    Payee.workspace_id == workspace_id,
                )
            )
            if exists_result.scalar_one_or_none() is None:
                raise ValueError("Payee not found")
        elif op == "set_description":
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Description cannot be blank")
            if len(value.strip()) > 500:
                raise ValueError("Description cannot exceed 500 characters")
        elif op == "add_to_group":
            share = RuleGroupShare.model_validate(value)
            # A preview or a restore has no owner, so only the shape is checked.
            if user_id is not None:
                await _group_splits(session, workspace_id, user_id, share)
        elif op == "link_to_asset":
            if sum(_rule_item_value(a, "op") == op for a in actions) > 1:
                raise ValueError("A rule can link to a holding only once")
            link = RuleAssetLink.model_validate(value)
            if user_id is not None:
                await _check_asset_link(session, workspace_id, link)


async def _check_asset_link(
    session: AsyncSession, workspace_id: uuid.UUID, link: RuleAssetLink
) -> None:
    """A `link_to_asset` action needs the assets module and a holding of the
    workspace."""
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or ModuleId.ASSETS.value not in resolve_modules(workspace):
        raise ValueError("Assets are not enabled in this workspace")
    exists = await session.scalar(
        select(Asset.id).where(Asset.id == link.asset_id, Asset.workspace_id == workspace_id)
    )
    if exists is None:
        raise ValueError("Asset not found")


async def _group_splits(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, share: RuleGroupShare,
) -> TransactionSplitsInput:
    """The splits an `add_to_group` action writes, checked as the bulk "Add to
    group" checks them; an archived group is refused too, and so is a
    workspace without the Split Groups module, which the bulk route requires."""
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or ModuleId.SPLIT_GROUPS.value not in resolve_modules(workspace):
        raise ValueError("Split groups are not enabled in this workspace")
    linked = select(GroupMember.group_id).where(GroupMember.linked_user_id == user_id)
    member_ids = list((await session.scalars(
        select(GroupMember.id).join(Group, Group.id == GroupMember.group_id).where(
            Group.id == share.group_id,
            Group.workspace_id == workspace_id,
            Group.is_archived.is_(False),
            or_(Group.user_id == user_id, Group.id.in_(linked)),
        )
    )).all())
    if not member_ids:
        raise ValueError("Group not found")
    splits = share.member_splits or [TransactionSplitInput(group_member_id=m) for m in member_ids]
    if any(s.group_member_id not in member_ids for s in splits):
        raise ValueError("One or more split members not found")
    if len({s.group_member_id for s in splits}) != len(splits):
        raise ValueError("Each member can appear at most once per transaction")
    if share.share_type == "percent" and any(s.share_pct is None for s in splits):
        raise ValueError("share_pct is required for share_type='percent'")
    if share.share_type == "percent" and sum(s.share_pct or 0 for s in splits) != 100:
        raise ValueError("Split percentages must sum to 100")
    return TransactionSplitsInput(share_type=share.share_type, splits=splits)


# ─── Universal rules (work for any language/country) ───
# Category values here use internal keys (e.g. "transport") that get resolved to the
# user's actual category name at creation time.
UNIVERSAL_RULES = [
    {"name": "Streaming (Netflix, Spotify, Disney+)", "conditions_op": "or", "conditions": [
        {"field": "description", "op": "starts_with", "value": "NETFLIX"},
        {"field": "description", "op": "starts_with", "value": "SPOTIFY"},
        {"field": "description", "op": "starts_with", "value": "DISNEY"},
    ], "actions": [{"op": "set_category", "value": "subscriptions"}], "priority": 10},

    {"name": "Uber", "conditions_op": "or", "conditions": [
        {"field": "description", "op": "starts_with", "value": "UBER"},
    ], "actions": [{"op": "set_category", "value": "transport"}], "priority": 10},

    {"name": "Amazon", "conditions_op": "or", "conditions": [
        {"field": "description", "op": "starts_with", "value": "AMAZON"},
    ], "actions": [{"op": "set_category", "value": "shopping"}], "priority": 10},

    {"name": "Apple / Google Subscriptions", "conditions_op": "or", "conditions": [
        {"field": "description", "op": "contains", "value": "APPLE.COM/BILL"},
        {"field": "description", "op": "starts_with", "value": "GOOGLE *"},
    ], "actions": [{"op": "set_category", "value": "subscriptions"}], "priority": 10},

    {"name": "Salary / Payroll", "conditions_op": "and", "conditions": [
        {"field": "description", "op": "regex", "value": "SALARY|PAYROLL|DIRECT DEPOSIT"},
    ], "actions": [{"op": "set_category", "value": "salary"}], "priority": 10},

    # Investment movements (aplicação/resgate, CDBs, Tesouro, funds). The target
    # category is flagged `treat_as_transfer=true` so reports exclude these
    # from income/expense — the "other side" of the movement is the Asset
    # (holding) that grew or shrank, not a real gain or cost.
    # Patterns are PT-first since Pluggy (our primary connector) is Brazilian;
    # they're harmless no-ops against English descriptions.
    {"name": "Investimentos (Aplicação / Resgate)", "conditions_op": "or", "conditions": [
        {"field": "description", "op": "regex",
         "value": r"APLICACAO|APLICAÇÃO|RESGATE|DEB FUNDO|CREDITO FUNDO|CRÉDITO FUNDO|COMPRA CDB|VENDA CDB|TESOURO DIRETO|RENDA FIXA|\bCDB\b|\bLCA\b|\bLCI\b|DEBENTURE|FUNDO DE INVESTIMENTO"},
    ], "actions": [{"op": "set_category", "value": "investments"}], "priority": 20},
]

# ─── Country-specific rule packs: see app.services.rule_packs ───

# Map currency code -> default rule pack country
CURRENCY_TO_PACK = {
    "BRL": "BR",
    "USD": "US",
    "EUR": "EU",
    "GBP": "GB",
}


def resolve_default_category_keys(
    categories_by_name: Mapping[str, str],
    *,
    categories_by_source_key: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Map default-category internal keys (e.g. 'transport') to the user's actual
    category UUID.

    Prefers canonical `source_key` matches (so renamed default categories keep
    their identity across rule-pack and plugin installs, issue #466), then
    falls back to matching any language variant or alias of the default name
    for legacy rows without `source_key`. Rows already identified by
    `categories_by_source_key` are never matched under another default key by
    display name; callers should also build `categories_by_name` from unkeyed
    rows (`source_key is None`) only.
    """
    key_to_id: dict[str, str] = {}
    keyed_ids = (
        set(categories_by_source_key.values())
        if categories_by_source_key
        else set()
    )
    for internal_key, data in DEFAULT_CATEGORIES.items():
        if categories_by_source_key and internal_key in categories_by_source_key:
            key_to_id[internal_key] = categories_by_source_key[internal_key]
            continue
        for value in (*data["names"].values(), *data.get("aliases", ())):
            cat_id = categories_by_name.get(value)
            if cat_id and cat_id not in keyed_ids:
                key_to_id[internal_key] = cat_id
                break
    return key_to_id


def _build_rules_from_templates(
    templates: list[dict], key_to_category_id: dict[str, str]
) -> tuple[list[dict], int]:
    """Convert rule templates (with internal keys) to rules with resolved category UUIDs.

    Returns (resolved_rules, unresolved_count) — unresolved is how many
    templates were dropped because their `set_category` target category
    doesn't exist for this user. Callers use it to distinguish "pack
    already installed" (every rule skipped because the name already
    exists) from "pack can't be installed" (rules skipped because the
    user has no matching category).
    """
    resolved: list[dict] = []
    unresolved = 0
    for rule_data in templates:
        actions = []
        dropped_for_missing_category = False
        for action in rule_data["actions"]:
            if action["op"] == "set_category":
                cat_id = key_to_category_id.get(action["value"])
                if not cat_id:
                    dropped_for_missing_category = True
                    continue
                actions.append({"op": "set_category", "value": cat_id})
            else:
                actions.append(action)
        if not actions:
            if dropped_for_missing_category:
                unresolved += 1
            continue
        resolved.append({**rule_data, "actions": actions})
    return resolved, unresolved


async def create_default_rules(
    session: AsyncSession,
    user_id: uuid.UUID,
    lang: str = "pt-BR",
    workspace_id: Optional[uuid.UUID] = None,
    *,
    commit: bool = True,
) -> list[Rule]:
    """Create universal default categorization rules for a new user.

    `lang` is accepted for backwards compatibility but no longer affects
    category resolution — categories are matched by internal key across all
    language variants. ``commit=False`` leaves the rules in the caller's
    transaction, flushed.
    """
    # Scope category resolution to the target workspace so rules in a
    # newly-created workspace point at THAT workspace's categories
    # rather than the user's first workspace.
    cat_query = select(Category)
    if workspace_id is not None:
        cat_query = cat_query.where(Category.workspace_id == workspace_id)
    else:
        cat_query = cat_query.where(Category.user_id == user_id)
    result = await session.execute(cat_query)
    cat_rows = list(result.scalars().all())
    categories = {cat.name: str(cat.id) for cat in cat_rows if cat.source_key is None}
    by_source_key = default_category_source_keys(
        (cat.id, cat.source, cat.source_key, cat.is_system, cat.is_hidden)
        for cat in cat_rows
    )
    key_to_id = resolve_default_category_keys(
        categories, categories_by_source_key=by_source_key
    )

    resolved, _unresolved = _build_rules_from_templates(UNIVERSAL_RULES, key_to_id)

    rules = []
    for rule_data in resolved:
        rule = Rule(
            user_id=user_id,
            workspace_id=workspace_id,
            name=rule_data["name"],
            conditions_op=rule_data["conditions_op"],
            conditions=rule_data["conditions"],
            actions=rule_data["actions"],
            priority=rule_data["priority"],
            is_active=True,
        )
        session.add(rule)
        rules.append(rule)

    if commit:
        await session.commit()
    else:
        await session.flush()
    return rules


async def ensure_default_categories(
    session: AsyncSession,
    workspace_id: Optional[uuid.UUID],
    user_id: uuid.UUID,
    internal_keys: set[str],
    lang: str,
) -> int:
    """Create any default categories from `internal_keys` that the user is missing.

    Idempotent — categories are matched across language variants, so a
    user with English defaults won't get Portuguese duplicates if `lang`
    happens to be pt-BR. Returns the count of newly-created categories.
    Flushes but doesn't commit: it runs inside the caller's transaction.
    """
    from app.models.category_group import CategoryGroup

    existing_cats = list(
        (
            await session.execute(
                select(Category).where(
                    Category.workspace_id == workspace_id
                    if workspace_id is not None
                    else Category.user_id == user_id
                )
            )
        ).scalars().all()
    )
    existing_cat_names = {c.name for c in existing_cats if c.source_key is None}
    existing_cat_keys = default_category_source_keys(
        (c.id, c.source, c.source_key, c.is_system, c.is_hidden) for c in existing_cats
    )

    missing_keys = [
        key
        for key in internal_keys
        if (data := DEFAULT_CATEGORIES.get(key))
        and key not in existing_cat_keys
        and not (name_variants(data) & existing_cat_names)
    ]
    if not missing_keys:
        return 0

    existing_groups = list(
        (
            await session.execute(
                select(CategoryGroup).where(
                    CategoryGroup.workspace_id == workspace_id
                    if workspace_id is not None
                    else CategoryGroup.user_id == user_id
                )
            )
        ).scalars().all()
    )
    existing_groups_by_id = {g.id: g for g in existing_groups}
    existing_group_keys = default_group_source_keys(
        (g.id, g.source, g.source_key, g.is_system, g.is_hidden) for g in existing_groups
    )

    needed_group_keys = {
        gk for gk in (CATEGORY_TO_GROUP.get(k) for k in missing_keys) if gk
    }
    groups_by_key: dict[str, CategoryGroup] = {}
    for gkey in needed_group_keys:
        gdata = DEFAULT_GROUPS.get(gkey)
        if not gdata:
            continue
        stamped_id = existing_group_keys.get(gkey)
        match = (
            existing_groups_by_id.get(stamped_id)
            if stamped_id is not None
            else next(
                (
                    g
                    for g in existing_groups
                    if g.source_key is None and g.name in name_variants(gdata)
                ),
                None,
            )
        )
        if match:
            groups_by_key[gkey] = match
            continue
        group = CategoryGroup(
            user_id=user_id,
            workspace_id=workspace_id,
            name=localized_name(gdata, lang),
            icon=gdata["icon"],
            color=gdata["color"],
            position=gdata["position"],
            is_system=True,
            source_key=gkey,
        )
        session.add(group)
        groups_by_key[gkey] = group
    await session.flush()

    for key in missing_keys:
        data = DEFAULT_CATEGORIES[key]
        target_group = groups_by_key.get(CATEGORY_TO_GROUP.get(key))
        cat = Category(
            user_id=user_id,
            workspace_id=workspace_id,
            name=localized_name(data, lang),
            icon=data["icon"],
            color=data["color"],
            is_system=True,
            source_key=key,
            group_id=target_group.id if target_group else None,
            treat_as_transfer=data.get("treat_as_transfer", False),
            is_income=CATEGORY_TO_GROUP.get(key) == "income",
        )
        session.add(cat)
    await session.flush()
    return len(missing_keys)


async def get_rules(session: AsyncSession, workspace_id: uuid.UUID) -> list[Rule]:
    result = await session.execute(
        select(Rule)
        .where(Rule.workspace_id == workspace_id)
        .order_by(Rule.priority, Rule.id)
    )
    return list(result.scalars().all())


async def list_provider_categories(
    session: AsyncSession, workspace_id: uuid.UUID
) -> list[str]:
    """Distinct provider categories the workspace's transactions already carry.

    The `provider_category` condition compares against the exact label the
    provider sent (often an English name such as "Groceries"), so the rule
    editor offers these values instead of letting people guess a translation
    (#280). Values arrive in different cases across providers, so they are
    ordered case-insensitively.

    The JSON value is read as JSON, not as text, and turned into a suggestion
    by `provider_category_text`, the same function behind
    `Transaction.provider_category`: the editor offers exactly what a rule can
    match, including a numeric code in its text form, and nothing the engine
    treats as no label (#353).

    There is deliberately no `DISTINCT`: `raw_data` is a `JSON` column, so the
    bare value is typed `json`, and PostgreSQL has no equality operator for it
    — `SELECT DISTINCT raw_data -> 'category'` fails at planning on every
    PostgreSQL instance (#375). The set below de-duplicates instead, after the
    values that are no label are dropped.
    """
    value = Transaction.raw_data["category"]
    result = await session.execute(
        select(value).where(
            Transaction.workspace_id == workspace_id,
            Transaction.raw_data.is_not(None),
        )
    )
    return sorted(
        {
            text
            for raw in result.scalars()
            if (text := provider_category_text(raw)) is not None
        },
        key=str.casefold,
    )


def _normalize_category_condition_uuids(conditions: list[dict]) -> list[dict]:
    """Canonicalize UUID strings on category/group conditions for consistent storage and lookup."""
    normalized: list[dict] = []
    for node in conditions or []:
        nested = node.get("conditions") if isinstance(node, dict) else None
        if isinstance(nested, list):
            normalized.append({
                **node,
                "conditions": _normalize_category_condition_uuids(nested),
            })
            continue
        if isinstance(node, dict) and node.get("field") in _CATEGORY_CONDITION_FIELDS:
            canonical = canonical_uuid_str(node.get("value"))
            if canonical is not None:
                normalized.append({**node, "value": canonical})
                continue
        normalized.append(node)
    return normalized


def _export_conditions(
    conditions: list,
    category_names: dict[str, str],
    group_names: dict[str, str],
) -> list[dict]:
    """Rewrite category/group condition UUIDs to names for portable export."""
    exported: list[dict] = []
    for node in conditions or []:
        nested = node.get("conditions") if isinstance(node, dict) else None
        if isinstance(nested, list):
            exported.append({
                **node,
                "conditions": _export_conditions(nested, category_names, group_names),
            })
            continue
        if isinstance(node, dict):
            field_name = node.get("field")
            canonical_val = canonical_uuid_str(node.get("value")) or str(node.get("value"))
            if field_name == "category_id" and canonical_val in category_names:
                exported.append({**node, "value": category_names[canonical_val]})
                continue
            if field_name == "category_group_id" and canonical_val in group_names:
                exported.append({**node, "value": group_names[canonical_val]})
                continue
        exported.append(node)
    return exported


def _import_conditions(
    conditions: list[dict],
    categories_by_name: dict[str, str],
    category_ids: set[str],
    groups_by_name: dict[str, str],
    group_ids: set[str],
) -> tuple[list[dict], bool]:
    """Resolve exported category/group names (or workspace UUIDs) back to IDs."""
    resolved: list[dict] = []
    for node in conditions or []:
        nested = node.get("conditions") if isinstance(node, dict) else None
        if isinstance(nested, list):
            nested_resolved, missing = _import_conditions(
                nested, categories_by_name, category_ids, groups_by_name, group_ids
            )
            if missing:
                return [], True
            resolved.append({**node, "conditions": nested_resolved})
            continue
        item = dict(node)
        field_name = item.get("field")
        raw_val = str(item.get("value"))
        canonical_val = canonical_uuid_str(raw_val)
        if field_name == "category_id":
            cat_id = categories_by_name.get(raw_val) or (
                canonical_val if canonical_val and canonical_val in category_ids else None
            )
            if not cat_id:
                return [], True
            item["value"] = cat_id
        elif field_name == "category_group_id":
            grp_id = groups_by_name.get(raw_val) or (
                canonical_val if canonical_val and canonical_val in group_ids else None
            )
            if not grp_id:
                return [], True
            item["value"] = grp_id
        resolved.append(item)
    return resolved, False


async def export_rules(session: AsyncSession, workspace_id: uuid.UUID) -> RuleExportPayload:
    """Return a portable JSON export of rules for a workspace.

    Category actions and category/category-group conditions are serialized by
    name rather than UUID so the file can be imported into another
    instance/workspace that has equivalent names but different database IDs.
    """
    rules = await get_rules(session, workspace_id)
    category_result = await session.execute(
        select(Category).where(Category.workspace_id == workspace_id)
    )
    category_names = {str(cat.id): cat.name for cat in category_result.scalars().all()}
    group_result = await session.execute(
        select(CategoryGroup).where(CategoryGroup.workspace_id == workspace_id)
    )
    group_names = {str(grp.id): grp.name for grp in group_result.scalars().all()}

    exported_rules = []
    for rule in rules:
        actions = []
        for action in rule.actions or []:
            if action.get("op") == "set_category":
                category_name = category_names.get(str(action.get("value")))
                if not category_name:
                    continue
                actions.append({**action, "value": category_name})
            else:
                actions.append(action)
        exported_rules.append({
            "name": rule.name,
            "conditions_op": rule.conditions_op,
            "conditions": _export_conditions(rule.conditions or [], category_names, group_names),
            "actions": actions,
            "priority": rule.priority,
            "is_active": rule.is_active,
        })
    return RuleExportPayload(rules=exported_rules)


async def import_rules(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: RuleExportPayload,
    overwrite: bool = False,
) -> RuleImportResponse:
    """Import a portable rules payload into a workspace.

    Existing rules are only replaced when the caller explicitly passes
    `overwrite=True`. Rules whose category or category-group references cannot
    be matched are skipped.
    """
    existing = await get_rules(session, workspace_id)
    if existing and not overwrite:
        raise DuplicateRuleError("Import would overwrite existing rules")

    category_result = await session.execute(
        select(Category).where(Category.workspace_id == workspace_id)
    )
    workspace_categories = list(category_result.scalars().all())
    categories_by_name = {cat.name: str(cat.id) for cat in workspace_categories}
    category_ids = {str(cat.id) for cat in workspace_categories}

    group_result = await session.execute(
        select(CategoryGroup).where(CategoryGroup.workspace_id == workspace_id)
    )
    workspace_groups = list(group_result.scalars().all())
    groups_by_name = {grp.name: str(grp.id) for grp in workspace_groups}
    group_ids = {str(grp.id) for grp in workspace_groups}

    imported = 0
    skipped = 0
    rules_to_create: list[Rule] = []
    seen_names: set[str] = set()

    for incoming in payload.rules:
        if incoming.name in seen_names:
            skipped += 1
            continue
        seen_names.add(incoming.name)
        resolved_conditions, missing_condition_ref = _import_conditions(
            [condition.model_dump() for condition in incoming.conditions],
            categories_by_name,
            category_ids,
            groups_by_name,
            group_ids,
        )
        if missing_condition_ref:
            skipped += 1
            continue
        resolved_actions = []
        missing_required_reference = False
        for action in incoming.actions:
            action_data = action.model_dump()
            if action_data["op"] == "set_category":
                category_id = categories_by_name.get(str(action_data["value"]))
                if not category_id:
                    missing_required_reference = True
                    break
                action_data["value"] = category_id
            resolved_actions.append(action_data)
        if missing_required_reference:
            skipped += 1
            continue
        try:
            await validate_rule_definition(
                session,
                workspace_id,
                resolved_conditions,
                resolved_actions,
                user_id=user_id,
            )
        except ValueError:
            skipped += 1
            continue
        rules_to_create.append(Rule(
            user_id=user_id,
            workspace_id=workspace_id,
            name=incoming.name,
            conditions_op=incoming.conditions_op,
            conditions=resolved_conditions,
            actions=resolved_actions,
            priority=incoming.priority,
            is_active=incoming.is_active,
        ))

    overwritten = 0
    if overwrite and existing and rules_to_create:
        overwritten = len(existing)
        await session.execute(delete(Rule).where(Rule.workspace_id == workspace_id))

    for rule in rules_to_create:
        session.add(rule)
        imported += 1

    await session.commit()
    return RuleImportResponse(imported=imported, skipped=skipped, overwritten=overwritten)


async def get_rule(session: AsyncSession, rule_id: uuid.UUID, workspace_id: uuid.UUID) -> Optional[Rule]:
    result = await session.execute(
        select(Rule).where(Rule.id == rule_id, Rule.workspace_id == workspace_id)
    )
    return result.scalar_one_or_none()


async def create_rule(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: RuleCreate,
    *,
    commit: bool = True,
) -> Rule:
    existing_names = await existing_rule_names(session, workspace_id)
    if data.name in existing_names:
        raise DuplicateRuleError(f"A rule named '{data.name}' already exists")

    await validate_rule_definition(
        session, workspace_id, data.conditions, data.actions, user_id=user_id
    )

    rule = Rule(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        conditions_op=data.conditions_op,
        conditions=_normalize_category_condition_uuids([c.model_dump() for c in data.conditions]),
        actions=[a.model_dump() for a in data.actions],
        priority=data.priority,
        is_active=data.is_active,
    )
    session.add(rule)
    if commit:
        await session.commit()
        await session.refresh(rule)
    else:
        await session.flush()
    return rule


async def update_rule(
    session: AsyncSession,
    rule_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: RuleUpdate,
    *,
    editor_id: uuid.UUID | None = None,
    commit: bool = True,
) -> Optional[Rule]:
    """Save changes to a rule. `editor_id` is whoever makes them: an "Add to
    group" action they add or change must be one they could save themselves,
    as well as one the rule's owner, who shares the rows, can run."""
    rule = await get_rule(session, rule_id, workspace_id)
    if not rule:
        return None

    update_data = data.model_dump(
        exclude_unset=True,
        exclude={"apply_to_existing", "overwrite_existing_categories"},
    )

    if "name" in update_data and update_data["name"] != rule.name:
        existing_names = await existing_rule_names(session, workspace_id)
        if update_data["name"] in existing_names:
            raise DuplicateRuleError(f"A rule named '{update_data['name']}' already exists")

    if data.conditions is not None:
        update_data["conditions"] = _normalize_category_condition_uuids(
            [c.model_dump() for c in data.conditions]
        )
    if data.actions is not None:
        update_data["actions"] = [a.model_dump() for a in data.actions]

    # Only what this edit puts to work is checked: a rule whose category or
    # holding is gone can still be renamed or switched off.
    if (
        update_data.get("conditions", rule.conditions) != rule.conditions
        or update_data.get("actions", rule.actions) != rule.actions
        or (update_data.get("is_active") and not rule.is_active)
    ):
        await validate_rule_definition(
            session,
            workspace_id,
            update_data.get("conditions", rule.conditions or []),
            update_data.get("actions", rule.actions or []),
            user_id=rule.user_id,
        )
    new_share = _group_action(update_data.get("actions"))
    if editor_id is not None and editor_id != rule.user_id and new_share is not None:
        old_share = _group_action(rule.actions)
        if old_share is None or _rule_item_value(old_share, "value") != _rule_item_value(new_share, "value"):
            share = RuleGroupShare.model_validate(_rule_item_value(new_share, "value"))
            await _group_splits(session, workspace_id, editor_id, share)

    for key, value in update_data.items():
        setattr(rule, key, value)

    if commit:
        await session.commit()
        await session.refresh(rule)
    else:
        await session.flush()
    return rule


async def delete_rule(session: AsyncSession, rule_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    rule = await get_rule(session, rule_id, workspace_id)
    if not rule:
        return False
    await session.delete(rule)
    await session.commit()
    return True


async def existing_rule_names(
    session: AsyncSession, workspace_id: uuid.UUID
) -> set[str]:
    """Get the set of existing rule names in a workspace."""
    result = await session.execute(
        select(Rule.name).where(Rule.workspace_id == workspace_id)
    )
    return {row[0] for row in result.all()}


# Exactly the columns `_rule_preview` copies. Anything reading a column that is
# not here off a transaction loaded with `load_only(*_PREVIEW_COLUMNS)` would
# trigger a lazy refresh — which raises under async — so the two lists move
# together. `raw_data` joins this list only for conditions that read the
# provider category, since the payload dwarfs the rest of the row.
_PREVIEW_COLUMNS = (
    Transaction.user_id,
    Transaction.workspace_id,
    Transaction.account_id,
    Transaction.category_id,
    Transaction.description,
    Transaction.original_description,
    Transaction.description_is_rule_managed,
    Transaction.amount,
    Transaction.currency,
    Transaction.date,
    Transaction.type,
    Transaction.source,
    Transaction.status,
    Transaction.payee,
    Transaction.payee_id,
    Transaction.notes,
    Transaction.is_ignored,
    Transaction.hide_from_dashboard,
    Transaction.has_category_lines,
    Transaction.transfer_pair_id,
)


def _rule_preview(transaction: Transaction, *, include_raw_data: bool = True) -> Transaction:
    """Build a detached transaction-shaped object for side-effect-free rule evaluation."""
    return Transaction(
        id=transaction.id,
        user_id=transaction.user_id,
        workspace_id=transaction.workspace_id,
        account_id=transaction.account_id,
        category_id=transaction.category_id,
        description=transaction.description,
        original_description=transaction.original_description,
        description_is_rule_managed=bool(transaction.description_is_rule_managed),
        amount=transaction.amount,
        currency=transaction.currency,
        date=transaction.date,
        type=transaction.type,
        source=transaction.source,
        status=transaction.status,
        payee=transaction.payee,
        payee_id=transaction.payee_id,
        notes=transaction.notes,
        is_ignored=transaction.is_ignored,
        hide_from_dashboard=transaction.hide_from_dashboard,
        has_category_lines=bool(transaction.has_category_lines),
        transfer_pair_id=transaction.transfer_pair_id,
        raw_data=transaction.raw_data if include_raw_data else None,
    )


def _has_manual_description(transaction: Transaction) -> bool:
    """True when the displayed description is the user's own text.

    An imported row whose description drifted from its raw provenance without a
    rule having done it was edited by hand. Rules may still run every other
    matching action on it, but they must not replace that text.
    """
    return (
        not transaction.description_is_rule_managed
        and transaction.original_description is not None
        and transaction.description != transaction.original_description
    )


async def preview_rules_for_transaction(
    session: AsyncSession,
    user_id: uuid.UUID,
    transaction: Transaction,
    skip_category_rules: bool = False,
    *,
    skip_description: bool = False,
    skip_payee: bool = False,
    seed_category_id: uuid.UUID | None = None,
    split_category_ids: Collection[uuid.UUID] | None = None,
    workspace_rules: "WorkspaceRules | None" = None,
) -> Transaction:
    """Apply active rules to a detached preview and return it without persistence."""
    preview = _rule_preview(transaction)
    await apply_rules_to_transaction(
        session,
        user_id,
        preview,
        skip_category_rules=skip_category_rules,
        skip_description=skip_description,
        skip_payee=skip_payee,
        seed_category_id=seed_category_id,
        split_category_ids=split_category_ids,
        workspace_rules=workspace_rules,
    )
    return preview


def description_is_manual(transaction: Transaction) -> bool:
    """Whether the row's description must survive a rule pass.

    Read it before a sync merges the provider's text into the row: a user who
    renamed a placeholder to exactly what the bank later sends would otherwise
    look like provider text. A row with no provenance is kept as it is, the
    same way the sync merge treats it.
    """
    return not transaction.description_is_rule_managed and (
        transaction.original_description is None
        or transaction.description != transaction.original_description
    )


async def read_description_is_manual(
    session: AsyncSession, transaction: Transaction,
) -> bool:
    """Lock a settling row, re-read its description and say if it is the user's.

    Call it before the sync merges the provider's text: a rename the user
    saved after the sync loaded the row would otherwise look like provider
    text, so the merge would write over it and a rule could rename it.
    """
    # Write the sync's own changes first, since a refresh would drop them.
    await session.flush()
    await session.refresh(
        transaction,
        ["description", "original_description", "description_is_rule_managed"],
        with_for_update=True,
    )
    return description_is_manual(transaction)


async def apply_rules_to_settled_transaction(
    session: AsyncSession,
    user_id: uuid.UUID,
    transaction: Transaction,
    *,
    manual_description: bool,
    synced_payee_id: uuid.UUID | None = None,
) -> None:
    """Run the rules again on a row whose pending entry just posted.

    A pending entry often carries placeholder text and no counterparty, so
    the rules that ran on it matched nothing; the posted entry brings the real
    description and payee. What the row already holds wins: the rules fill an
    empty category or payee, append their notes and may ignore the row, and
    they replace the description only when the user did not write it
    (`manual_description`, from `description_is_manual` before the merge).
    The rules run with those fields pinned, so a later rule never acts on a
    value the row will not keep. A row the user ignored is left alone.
    `synced_payee_id` is a payee the sync itself linked to a row that had
    none: the rules may replace it, and it stays when none does.
    """
    if transaction.is_ignored:
        return
    # Write the sync's own changes first, since a refresh would drop them,
    # then read what the rules check under a row lock: a category, split,
    # payee or note the user saved since the sync loaded the row is kept.
    await session.flush()
    await session.refresh(
        transaction,
        [
            "notes",
            "category_id",
            "has_category_lines",
            "payee_id",
            "is_ignored",
            "hide_from_dashboard",
        ],
        with_for_update=True,
    )
    if transaction.is_ignored:
        return
    preview = await preview_rules_for_transaction(
        session,
        user_id,
        transaction,
        skip_category_rules=transaction.has_category_lines,
        skip_description=manual_description,
        skip_payee=(
            transaction.payee_id is not None
            and transaction.payee_id != synced_payee_id
        ),
    )
    transaction.category_id = preview.category_id
    transaction.payee_id = preview.payee_id
    transaction.description = preview.description
    transaction.original_description = preview.original_description
    transaction.description_is_rule_managed = preview.description_is_rule_managed
    # The preview started from the row's notes, so its notes keep the user's.
    transaction.notes = preview.notes
    transaction.is_ignored = preview.is_ignored
    transaction.hide_from_dashboard = preview.hide_from_dashboard
    # It posted, so a rule may now add it to a group or link it to a
    # holding: after the sync's transfer detection, with the rows that just
    # arrived.
    carry_deferred_actions(preview, transaction)
    session.info.setdefault(_DEFERRED_SHARES, []).append(transaction)


def carry_deferred_actions(source: Transaction, target: Transaction) -> None:
    """Hand what a rules pass on `source` (a preview of `target`) kept for
    after transfer detection, the group share and the holding links, to the
    row that is written."""
    setattr(target, "_sharing_rule", getattr(source, "_sharing_rule", None))
    setattr(
        target,
        rule_asset_links.PENDING_LINKS,
        getattr(source, rule_asset_links.PENDING_LINKS, None),
    )


def rule_payee_ids(rules: Iterable[Rule]) -> set[uuid.UUID]:
    """Ids of the payees the rules' `set_payee` actions name."""
    payee_ids: set[uuid.UUID] = set()
    for rule in rules:
        for action in rule.actions or []:
            if _rule_item_value(action, "op") != "set_payee":
                continue
            try:
                payee_ids.add(uuid.UUID(str(_rule_item_value(action, "value"))))
            except ValueError:
                continue
    return payee_ids


async def get_existing_rule_payee_ids(
    session: AsyncSession, rules: Iterable[Rule],
) -> set[uuid.UUID]:
    """The payees the rules' `set_payee` actions name that still exist.

    A rule keeps the payee id in a JSON action with no foreign key behind it,
    so it can outlive the payee. Writing that id fails the flush and takes the
    whole import or sync batch with it.
    """
    payee_ids = rule_payee_ids(rules)
    if not payee_ids:
        return set()
    result = await session.execute(select(Payee.id).where(Payee.id.in_(payee_ids)))
    return set(result.scalars().all())


async def get_transfer_unsafe_category_ids(
    session: AsyncSession,
    workspace_id: uuid.UUID | None,
    transactions: Iterable[Transaction],
) -> set[uuid.UUID]:
    """Ignored categories a rule must not put a transfer leg in.

    An ignored category drops the row from its account's balance, so filing
    only one leg there unbalances the transfer. Empty when none of
    `transactions` is a transfer leg, which spares the query on the common path.
    """
    if workspace_id is None or not any(
        tx.transfer_pair_id is not None for tx in transactions
    ):
        return set()
    result = await session.execute(
        select(Category.id).where(
            Category.workspace_id == workspace_id, Category.is_ignored.is_(True)
        )
    )
    return set(result.scalars().all())


def _conditions_use_fields(conditions: list, fields: set[str]) -> bool:
    return any(
        _rule_item_value(leaf, "field") in fields
        for leaf in _flatten_conditions(conditions or [])
    )


def _rules_use_condition_fields(rules: Iterable[Rule], fields: set[str]) -> bool:
    return any(_conditions_use_fields(rule.conditions or [], fields) for rule in rules)


async def _get_category_group_map(
    session: AsyncSession,
    workspace_id: uuid.UUID | None,
    *,
    needed: bool,
) -> dict[uuid.UUID, uuid.UUID | None]:
    """Preload `category_id -> group_id` once so `category_group_id` conditions
    never trigger lazy loads in async SQLAlchemy."""
    if not needed or workspace_id is None:
        return {}
    result = await session.execute(
        select(Category.id, Category.group_id).where(Category.workspace_id == workspace_id)
    )
    return {row.id: row.group_id for row in result}


async def _get_split_category_ids(
    session: AsyncSession,
    workspace_id: uuid.UUID | None,
    transactions: Iterable[Transaction],
    *,
    needed: bool,
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Preload category-line category UUIDs for split transactions only when a
    rule actually evaluates a category or category-group condition."""
    if not needed:
        return {}
    split_tx_ids = [
        tx.id for tx in transactions
        if getattr(tx, "has_category_lines", False) and getattr(tx, "id", None) is not None
    ]
    if not split_tx_ids:
        return {}
    stmt = select(
        TransactionCategoryLine.transaction_id,
        TransactionCategoryLine.category_id,
    ).where(TransactionCategoryLine.transaction_id.in_(split_tx_ids))
    if workspace_id is not None:
        stmt = stmt.where(TransactionCategoryLine.workspace_id == workspace_id)
    result = await session.execute(stmt)
    by_tx: dict[uuid.UUID, list[uuid.UUID]] = {}
    for tx_id, cat_id in result:
        by_tx.setdefault(tx_id, []).append(cat_id)
    return by_tx


@dataclass(frozen=True)
class WorkspaceRules:
    """What every rule pass in one workspace reads, loaded once for a batch.

    A batch (an import) runs the rules on each of its rows, and the rules,
    the payees they name and the categories they may file under do not
    change between rows; asking for them again per row was most of an
    import's queries (#1919).
    """

    workspace_id: uuid.UUID
    rules: tuple[Rule, ...]
    existing_payee_ids: frozenset[uuid.UUID]
    assignable_category_ids: frozenset[uuid.UUID]
    category_group_map: Mapping[uuid.UUID, uuid.UUID | None] = field(default_factory=dict)


async def load_workspace_rules(
    session: AsyncSession, workspace_id: uuid.UUID
) -> WorkspaceRules:
    """The active rules of a workspace and what they check, for a batch."""
    result = await session.execute(
        select(Rule)
        .where(Rule.workspace_id == workspace_id, Rule.is_active == True)
        .order_by(Rule.priority, Rule.id)
    )
    rules = tuple(result.scalars().all())
    return WorkspaceRules(
        workspace_id=workspace_id,
        rules=rules,
        existing_payee_ids=frozenset(await get_existing_rule_payee_ids(session, rules)),
        assignable_category_ids=frozenset(
            await get_assignable_category_ids(session, workspace_id)
        ),
        category_group_map=await _get_category_group_map(
            session,
            workspace_id,
            needed=_rules_use_condition_fields(rules, {"category_group_id"}),
        ),
    )


async def apply_rules_to_transaction(
    session: AsyncSession, user_id: uuid.UUID, transaction: Transaction,
    skip_category_rules: bool = False,
    *,
    skip_description: bool = False,
    skip_payee: bool = False,
    seed_category_id: uuid.UUID | None = None,
    split_category_ids: Collection[uuid.UUID] | None = None,
    workspace_rules: WorkspaceRules | None = None,
) -> None:
    """Apply all active rules to a transaction, modifying it in-place. Commits nothing.

    `user_id` is kept for backwards-compatibility with sync/import callers that
    haven't been migrated to pass workspace_id directly; rules are scoped by
    workspace via the transaction's own workspace_id when available, falling
    back to the legacy user filter so historical rows still match.

    `workspace_rules`, from `load_workspace_rules` for the transaction's own
    workspace, spares a batch the same lookups on every row.

    The first matching rule that adds the row to a group is kept on it for
    `share_by_rule`, which the caller runs once the row is settled: flushed,
    with any split it brings already in place. The link actions of the
    matching rules are kept the same way, for `settle_rows_by_rule`.
    """
    workspace_id = getattr(transaction, "workspace_id", None)
    if workspace_rules is not None and workspace_rules.workspace_id == workspace_id:
        rules = workspace_rules.rules
        existing_payees = workspace_rules.existing_payee_ids
        assignable_categories = workspace_rules.assignable_category_ids
        category_group_map = workspace_rules.category_group_map
    else:
        rule_filter = Rule.user_id == user_id
        if workspace_id is not None:
            rule_filter = Rule.workspace_id == workspace_id
        result = await session.execute(
            select(Rule)
            .where(rule_filter, Rule.is_active == True)
            .order_by(Rule.priority, Rule.id)
        )
        rules = result.scalars().all()
        existing_payees = await get_existing_rule_payee_ids(session, rules)
        # None means "do not filter": a transaction with no workspace at hand
        # has no category list to check against.
        assignable_categories = (
            await get_assignable_category_ids(session, workspace_id)
            if workspace_id is not None
            else None
        )
        category_group_map = await _get_category_group_map(
            session,
            workspace_id,
            needed=_rules_use_condition_fields(rules, {"category_group_id"}),
        )

    if split_category_ids is not None:
        tx_split_categories: Collection[uuid.UUID] | None = split_category_ids
    else:
        split_cats = await _get_split_category_ids(
            session,
            workspace_id,
            [transaction],
            needed=_rules_use_condition_fields(rules, _CATEGORY_CONDITION_FIELDS),
        )
        tx_split_categories = split_cats.get(transaction.id) if transaction.id else None

    # A row split across categories is categorized: its lines hold the
    # categories and its own category_id stays null. When `seed_category_id`
    # is supplied (e.g. a CSV fallback category), expose it to category
    # conditions during this pass while keeping `category_set=False` so a
    # matching `set_category` rule still wins; if no rule assigns a category,
    # restore `transaction.category_id` to None so downstream fallbacks (such
    # as a split recurring bill before CSV fallback) run in their normal order.
    used_seed = (
        seed_category_id is not None
        and transaction.category_id is None
        and not transaction.has_category_lines
        and not tx_split_categories
    )
    if used_seed:
        transaction.category_id = seed_category_id
    category_set = (
        (transaction.category_id is not None and not used_seed)
        or transaction.has_category_lines
        or bool(tx_split_categories)
        or skip_category_rules
    )
    transfer_unsafe_categories = await get_transfer_unsafe_category_ids(
        session, getattr(transaction, "workspace_id", None), [transaction]
    )

    sharing_rule = None
    rule_assigned_category = False
    setattr(transaction, rule_asset_links.PENDING_LINKS, None)
    try:
        for rule in rules:
            conditions = rule.conditions or []
            actions = rule.actions or []
            if evaluate_conditions(
                rule.conditions_op,
                conditions,
                transaction,
                category_group_map=category_group_map,
                split_category_ids=tx_split_categories,
            ):
                rule_asset_links.keep_pending(transaction, _link_action(actions))
                was_set = category_set
                category_set = apply_rule_actions(
                    actions,
                    transaction,
                    category_set,
                    skip_description=skip_description,
                    skip_payee=skip_payee,
                    assignable_category_ids=assignable_categories,
                    existing_payee_ids=existing_payees,
                    ignored_category_ids=transfer_unsafe_categories,
                )
                if not was_set and category_set:
                    rule_assigned_category = True
                if sharing_rule is None and _group_action(actions) is not None:
                    sharing_rule = rule
    finally:
        if used_seed and not rule_assigned_category:
            transaction.category_id = None
    setattr(transaction, "_sharing_rule", sharing_rule)


def _group_action(actions: list | None):
    """A rule's `add_to_group` action, or None."""
    return next((a for a in actions or [] if _rule_item_value(a, "op") == "add_to_group"), None)


def _link_action(actions: list | None) -> RuleAssetLink | None:
    """A rule's `link_to_asset` action, or None; also when its stored value
    does not read, so the rule's other actions and the batch go on."""
    action = next((a for a in actions or [] if _rule_item_value(a, "op") == "link_to_asset"), None)
    if action is None:
        return None
    try:
        return RuleAssetLink.model_validate(_rule_item_value(action, "value"))
    except ValueError:
        return None


async def keep_sharing_rule(session: AsyncSession, transaction: Transaction) -> None:
    """For a row the rules pass skips because its category was chosen by
    hand: keep the first matching rule that adds it to a group, for
    `share_by_rule`, and the matching rules' link actions, for
    `rule_asset_links.link_rows`, and leave the row itself as it was entered."""
    rules = (await session.scalars(
        select(Rule)
        .where(Rule.workspace_id == transaction.workspace_id, Rule.is_active == True)
        .order_by(Rule.priority, Rule.id)
    )).all()
    category_group_map = await _get_category_group_map(
        session,
        transaction.workspace_id,
        needed=_rules_use_condition_fields(rules, {"category_group_id"}),
    )
    matching = [
        rule for rule in rules
        if (
            _group_action(rule.actions) is not None
            or _link_action(rule.actions) is not None
        )
        and evaluate_conditions(
            rule.conditions_op, rule.conditions or [], transaction,
            category_group_map=category_group_map,
        )
    ]
    setattr(transaction, "_sharing_rule", next(
        (rule for rule in matching if _group_action(rule.actions) is not None), None
    ))
    setattr(transaction, rule_asset_links.PENDING_LINKS, None)
    for rule in matching:
        rule_asset_links.keep_pending(transaction, _link_action(rule.actions))


async def link_posted_row(session: AsyncSession, transaction: Transaction) -> None:
    """Link a credit the user just confirmed as posted: rules leave a pending
    one alone until then (`rule_asset_links`). The rules run on a copy, from
    the text it arrived with, as a re-apply reads it, then on the row as it is
    now; only their links are kept, tried in that order."""
    if transaction.type != "credit":
        return
    arrived = _rule_preview(transaction)
    if arrived.description_is_rule_managed and arrived.original_description is not None:
        arrived.description = arrived.original_description
    links: list[RuleAssetLink] = []
    for copy in (arrived, _rule_preview(transaction)):
        await apply_rules_to_transaction(session, transaction.user_id, copy)
        links += rule_asset_links.pending(copy)
    setattr(transaction, rule_asset_links.PENDING_LINKS, links)
    await rule_asset_links.link_rows(session, [transaction])


async def share_by_rule(
    session: AsyncSession,
    transaction: Transaction,
    rule: Rule | None = None,
    *,
    tell: bool = True,
) -> bool:
    """Add a row to the group of `rule`'s `add_to_group` action, by default
    the rule the last rule pass matched on the row.

    The split is the bulk "Add to group" one, made by the rule's owner; the
    row's author still paid. As in bulk, only an expense not yet shared, not
    a transfer leg and not split across categories; and only a posted one,
    since the bank may still change or drop a pending row, and a sync keeps a
    shared one. The group sits in JSON with no foreign key, so a rule can
    outlive it: then nothing is shared and the other actions stand.
    `tell=False` leaves telling the group to a caller sharing many rows.
    """
    if rule is None:
        rule = getattr(transaction, "_sharing_rule", None)
    action = _group_action(rule.actions) if rule is not None else None
    if (
        rule is None
        or action is None
        or transaction.type != "debit"
        or transaction.status != "posted"
        or transaction.transfer_pair_id is not None
        or transaction.has_category_lines
    ):
        return False
    # Locked like the bulk action, so a share, a split across categories or a
    # new amount saved in between waits and is then seen below. The row is
    # read again, not trusted as loaded: transfer detection writes the pair
    # with an UPDATE it does not see, and another request may have changed it.
    # This session's own changes are written first, so the refresh keeps them.
    await session.flush()
    await session.refresh(
        transaction,
        ["amount", "currency", "type", "status", "transfer_pair_id", "has_category_lines"],
        with_for_update=True,
    )
    if (
        transaction.type != "debit"
        or transaction.status != "posted"
        or transaction.transfer_pair_id is not None
        or transaction.has_category_lines
    ) or await session.scalar(
        select(TransactionSplit.id).where(TransactionSplit.transaction_id == transaction.id)
    ) is not None:
        return False
    try:
        share = RuleGroupShare.model_validate(_rule_item_value(action, "value"))
        payload = await _group_splits(session, transaction.workspace_id, rule.user_id, share)
        await split_service.replace_splits(session, transaction, payload, rule.user_id)
    except ValueError:
        return False
    if tell:
        await notification_service.expenses_shared(session, rule.user_id, [transaction])
    return True


# Rows a sync settled while reading, kept on the session until the sync
# shares its rows after transfer detection.
_DEFERRED_SHARES = "rule_service.deferred_shares"


async def settle_rows_by_rule(session: AsyncSession, rows: Iterable[Transaction]) -> None:
    """Run what a rules pass kept for after transfer detection, on each row
    and on the settled rows waiting on the session: `share_by_rule` with
    the rule it kept, then one notification per rule owner for what was
    shared, as `apply_all_rules` sends, instead of one per row; and the
    holding links of its matching rules (`rule_asset_links.link_rows`)."""
    shared: dict[uuid.UUID, list[Transaction]] = {}
    settled = [*rows, *session.info.pop(_DEFERRED_SHARES, [])]
    for tx in settled:
        rule = getattr(tx, "_sharing_rule", None)
        if rule is not None and await share_by_rule(session, tx, rule, tell=False):
            shared.setdefault(rule.user_id, []).append(tx)
    for user_id, txs in shared.items():
        await notification_service.expenses_shared(session, user_id, txs)
    await rule_asset_links.link_rows(session, settled)


def _rule_effect_state(tx: Transaction) -> tuple:
    """Everything rule actions can write, for a before/after comparison.

    Mirrors the tuple `apply_single_rule` compares, so a preview counts a
    transaction as changed exactly when saving the rule would change it.
    """
    return (
        tx.category_id,
        tx.payee_id,
        tx.description,
        tx.original_description,
        tx.description_is_rule_managed,
        tx.notes,
        tx.is_ignored,
        tx.hide_from_dashboard,
    )


async def preview_rule(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    conditions_op: str,
    conditions: list,
    actions: list,
    is_active: bool = True,
    apply_to_existing: bool = True,
    overwrite_existing_categories: bool = False,
    limit: int = 20,
    offset: int = 0,
    user_id: uuid.UUID | None = None,
    link_assets: bool = True,
) -> RulePreviewResponse:
    """Report which existing transactions an unsaved rule would match.

    Read-only counterpart of `apply_single_rule`: same transaction scope, same
    engine, same overwrite semantics — so the table the editor shows is exactly
    what saving the rule would produce. Returns the full match/change counts
    plus one window of the matches — `limit` of them from `offset`, newest
    first — so a rule matching thousands of rows can be paged through rather
    than judged by its first screenful. Every match is evaluated whatever the
    window is, which is what keeps the counts exact.

    That means honouring the two gates the save path applies before any rule
    touches history: `apply_single_rule` does nothing for an inactive rule, and
    the create/update endpoints only call it when `apply_to_existing` is set.
    With either off, the matches are still listed — they are what the
    conditions select, which is worth seeing — but nothing is reported as
    changing, because saving would change nothing.

    `link_assets=False` leaves a link action out, for a caller that may not
    read the holdings.
    """
    will_apply = is_active and apply_to_existing
    await validate_rule_definition(session, workspace_id, conditions, actions or [])

    needs_raw_data = any(
        _rule_item_value(leaf, "field") == "provider_category"
        for leaf in _flatten_conditions(conditions or [])
    )
    # Every transaction is evaluated in Python, so only the columns the engine
    # reads and `_rule_preview` copies are worth fetching. Provider payloads in
    # `raw_data` dwarf the rest of the row, so it comes along only when a
    # condition can see it.
    preview_columns = (
        (*_PREVIEW_COLUMNS, Transaction.raw_data)
        if needs_raw_data
        else _PREVIEW_COLUMNS
    )
    result = await session.execute(
        select(Transaction)
        .options(load_only(*preview_columns))
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.source != "opening_balance",
        )
        # `id` breaks date ties, so the match list is in the same order for
        # every window: without a total order two rows sharing a date could
        # swap between requests and be shown twice, or skipped, while paging.
        .order_by(Transaction.date.desc(), Transaction.id.desc())
    )
    transactions = result.scalars().all()

    category_rows = (
        await session.execute(
            select(Category.id, Category.name, Category.group_id).where(
                Category.workspace_id == workspace_id
            )
        )
    ).all()
    category_names = {row.id: row.name for row in category_rows}
    category_group_map = {row.id: row.group_id for row in category_rows}
    split_cats = await _get_split_category_ids(
        session,
        workspace_id,
        transactions,
        needed=_conditions_use_fields(conditions or [], _CATEGORY_CONDITION_FIELDS),
    )

    action_dicts = [
        action if isinstance(action, dict) else action.model_dump() for action in actions or []
    ]

    # The save path skips `set_category` at an unavailable target, so a preview that
    # did not would promise a move that saving never makes.
    assignable_categories = await get_assignable_category_ids(session, workspace_id)
    transfer_unsafe_categories = await get_transfer_unsafe_category_ids(
        session, workspace_id, transactions
    )

    matched = 0
    changed = 0
    shared = 0
    sample: list[RulePreviewItem] = []
    # An "Add to group" action shares nothing when its group is gone or
    # archived, and then the preview promises nothing either. `user_id` is
    # whoever would save the rule, the one the share is checked for.
    group_action = _group_action(action_dicts) if will_apply else None
    can_share = group_action is not None
    if can_share and user_id is not None:
        try:
            share = RuleGroupShare.model_validate(_rule_item_value(group_action, "value"))
            await _group_splits(session, workspace_id, user_id, share)
        except ValueError:
            can_share = False
    # A "Link to holding" action, checked as saving would run it: only with
    # the assets module, against the workspace's holdings as they are now.
    link_context = None
    link = _link_action(action_dicts) if will_apply and link_assets else None
    if link is not None:
        link_context = await rule_asset_links.load_context(session, workspace_id, preview=True)
    linked = 0
    # The rows the action would leave because they are shared already.
    already_shared = set(
        await session.scalars(
            select(TransactionSplit.transaction_id)
            .join(Transaction, Transaction.id == TransactionSplit.transaction_id)
            .where(Transaction.workspace_id == workspace_id)
        )
    ) if can_share else set()

    for tx in transactions:
        tx_split_categories = split_cats.get(tx.id)
        matches = evaluate_conditions(
            conditions_op,
            conditions or [],
            tx,
            category_group_map=category_group_map,
            split_category_ids=tx_split_categories,
        )
        # A rule that renamed this row before should still recognise it, so a
        # miss is retried against the original text — same as apply_single_rule.
        if not matches and tx.original_description is not None:
            original_target = _rule_preview(tx, include_raw_data=needs_raw_data)
            original_target.description = tx.original_description
            matches = evaluate_conditions(
                conditions_op,
                conditions or [],
                original_target,
                category_group_map=category_group_map,
                split_category_ids=tx_split_categories,
            )
        if not matches:
            continue
        matched += 1
        # An untouched copy when nothing is applied, so `new_category_*` below
        # simply mirrors what the transaction already has.
        draft = _rule_preview(tx, include_raw_data=needs_raw_data)
        will_change = will_share = False
        link_read: RulePreviewLink | None = None
        link_skip: str | None = None
        if will_apply:
            before = _rule_effect_state(draft)
            apply_rule_actions(
                action_dicts,
                draft,
                # Overwriting never undoes a split across categories.
                category_already_set=tx.has_category_lines
                or (tx.category_id is not None and not overwrite_existing_categories),
                skip_description=_has_manual_description(tx),
                assignable_category_ids=assignable_categories,
                ignored_category_ids=transfer_unsafe_categories,
            )
            will_share = (
                can_share
                and tx.type == "debit"
                and tx.status == "posted"
                and tx.transfer_pair_id is None
                and not tx.has_category_lines
                and tx.id not in already_shared
            )
            shared += will_share
            # Only a credit is ever linked: on any other row the action has
            # nothing to say. The draft carries what the rule's other actions
            # did (an `ignore` makes the credit one no link takes).
            if link and link_context and tx.type == "credit":
                asset, link_skip = rule_asset_links.plan(draft, link, link_context)
                if asset is not None:
                    try:
                        gross, tax = await asset_income_service.whole_credit_figures(
                            session, tx, asset.currency, link.withholding_rate,
                            link.cash_basis,
                        )
                    except ValueError:
                        link_skip = rule_asset_links.SKIP_NOT_ELIGIBLE
                    else:
                        link_read = RulePreviewLink(
                            asset_id=asset.id,
                            asset_name=asset.name,
                            ticker=asset.ticker,
                            asset_type=asset.type,
                            isin=asset.isin,
                            income_type=link.income_type,
                            currency=asset.currency,
                            gross=None if gross is None else float(gross),
                            tax_withheld=None if tax is None else float(tax),
                        )
                        linked += 1
            # Saving counts a row it only shares or links as changed, and so
            # does this.
            will_change = (
                will_share or link_read is not None or _rule_effect_state(draft) != before
            )
            if will_change:
                changed += 1
        # `matched` has just counted this row, so `matched - 1` is its index
        # in the match list the window is cut from.
        if offset <= matched - 1 < offset + limit:
            sample.append(
                RulePreviewItem(
                    id=tx.id,
                    date=tx.date,
                    description=tx.description,
                    amount=tx.amount,
                    currency=tx.currency,
                    type=tx.type,
                    current_category_id=tx.category_id,
                    current_category_name=category_names.get(tx.category_id),
                    current_has_category_lines=bool(tx.has_category_lines),
                    new_category_id=draft.category_id,
                    new_category_name=category_names.get(draft.category_id),
                    will_change=will_change,
                    will_share=will_share,
                    link=link_read,
                    link_skip=link_skip,
                )
            )

    return RulePreviewResponse(
        matched=matched,
        will_change=changed,
        will_share=shared,
        will_link=linked,
        will_apply=will_apply,
        sample=sample,
        offset=offset,
    )


class _RetryRuleUpdate(Exception):
    """Signal that a concurrent account or allocation change requires retrying."""


async def _transactions_for_rule_update(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[list[Transaction], set[uuid.UUID]]:
    # Use the same account-before-transaction order as Pocket writes and sync.
    # Credit cards cannot hold Pockets; skipping them matches sync's account
    # locks so a rule run cannot lock a card before a checking account while
    # sync holds the checking account and updates the card.
    locked_account_ids = set(
        (
            await session.scalars(
                select(Account.id)
                .where(Account.workspace_id == workspace_id, Account.type != "credit_card")
                .order_by(Account.id)
                .with_for_update(key_share=True)
            )
        ).all()
    )
    query = (
        select(Transaction)
        .where(Transaction.workspace_id == workspace_id, Transaction.source != "opening_balance")
        .options(selectinload(Transaction.goal_allocations))
        .order_by(Transaction.id)
        .execution_options(populate_existing=True)
    )
    # Every pocket write takes an account lock first, so while these are held
    # no assignment can appear on those accounts. Without one now, no rule
    # change can invalidate an assignment on a locked account and the rows need
    # no lock of their own; rows on unlocked accounts (e.g. a card converted to
    # checking mid-run) are rechecked after flush before commit.
    has_assignments = await session.scalar(
        select(GoalAllocation.id)
        .where(
            GoalAllocation.workspace_id == workspace_id,
            GoalAllocation.transaction_id.is_not(None),
        )
        .limit(1)
    )
    if has_assignments is not None:
        query = query.with_for_update(of=Transaction)
    transactions = list((await session.scalars(query)).all())
    # If an account was converted from credit_card to a pocket-capable type and
    # assigned between our account lock query and transaction load, retry from
    # a fresh savepoint so that account is locked in ID order before transactions.
    if any(
        tx.goal_allocations and tx.account_id not in locked_account_ids
        for tx in transactions
    ):
        raise _RetryRuleUpdate()
    return transactions, locked_account_ids


async def _ensure_no_new_unlocked_assignments(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transactions: list[Transaction],
    locked_account_ids: set[uuid.UUID],
    modified_ids: set[uuid.UUID],
) -> None:
    """Recheck modified rows from unlocked accounts after flushing rule writes.

    Flushing ``UPDATE transactions`` acquires row locks on every modified
    transaction, waiting for any in-flight allocation write to commit first and
    blocking subsequent allocation writes until we commit. If a card was
    converted to a pocket-capable account and one of its modified rows gained an
    assignment mid-run, retry from a fresh savepoint so the account is locked in
    order before validating or clearing its allocations.
    """
    if not modified_ids:
        return
    unlocked_modified_ids = [
        tx.id
        for tx in transactions
        if tx.id in modified_ids and tx.account_id not in locked_account_ids
    ]
    if not unlocked_modified_ids:
        return
    await session.flush()
    batch_size = 5000
    for start in range(0, len(unlocked_modified_ids), batch_size):
        batch = unlocked_modified_ids[start : start + batch_size]
        stale = await session.scalar(
            select(GoalAllocation.id)
            .where(
                GoalAllocation.workspace_id == workspace_id,
                GoalAllocation.transaction_id.in_(batch),
            )
            .limit(1)
        )
        if stale is not None:
            raise _RetryRuleUpdate()


async def _has_invalid_pocket_assignments(
    session: AsyncSession, workspace_id: uuid.UUID, transaction: Transaction
) -> bool:
    if not transaction.goal_allocations:
        return False
    from app.services import goal_allocation_service

    try:
        await goal_allocation_service.validate_transaction_allocations(
            session, workspace_id, transaction
        )
    except ValueError:
        return True
    return False


async def _clear_pocket_assignments(
    session: AsyncSession, workspace_id: uuid.UUID, transactions: list[Transaction]
) -> None:
    """Clear together, so a deposit can go along with the spending it funded."""
    from app.services import goal_allocation_service

    await goal_allocation_service.clear_transactions_allocations(
        session, workspace_id, transactions
    )


async def _apply_single_rule_once(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    rule: Rule,
    overwrite_existing_categories: bool,
    attempt: int,
) -> tuple[set[uuid.UUID], list[Transaction]]:
    if attempt > 0:
        await session.refresh(rule)
        if not rule.is_active:
            return set(), []

    transactions, locked_account_ids = await _transactions_for_rule_update(
        session, workspace_id
    )
    invalid_assignments: list[Transaction] = []
    conditions = rule.conditions or []
    actions = rule.actions or []

    assignable_categories = await get_assignable_category_ids(session, workspace_id)
    existing_payees = await get_existing_rule_payee_ids(session, [rule])
    category_group_map = await _get_category_group_map(
        session,
        workspace_id,
        needed=_conditions_use_fields(conditions, {"category_group_id"}),
    )
    split_cats = await _get_split_category_ids(
        session,
        workspace_id,
        transactions,
        needed=_conditions_use_fields(conditions, _CATEGORY_CONDITION_FIELDS),
    )
    transfer_unsafe_categories = await get_transfer_unsafe_category_ids(
        session, workspace_id, transactions
    )
    changed: set[uuid.UUID] = set()
    modified_ids: set[uuid.UUID] = set()
    to_link: list[Transaction] = []
    shared: list[Transaction] = []
    for tx in transactions:
        tx_split_categories = split_cats.get(tx.id)
        matches = evaluate_conditions(
            rule.conditions_op,
            conditions,
            tx,
            category_group_map=category_group_map,
            split_category_ids=tx_split_categories,
        )
        if not matches and tx.original_description is not None:
            original_target = _rule_preview(tx)
            original_target.description = tx.original_description
            matches = evaluate_conditions(
                rule.conditions_op,
                conditions,
                original_target,
                category_group_map=category_group_map,
                split_category_ids=tx_split_categories,
            )
        if not matches:
            continue

        setattr(tx, rule_asset_links.PENDING_LINKS, None)
        rule_asset_links.keep_pending(tx, _link_action(actions))
        to_link.append(tx)
        before = (
            tx.category_id,
            tx.payee_id,
            tx.description,
            tx.original_description,
            tx.description_is_rule_managed,
            tx.notes,
            tx.is_ignored,
            tx.hide_from_dashboard,
        )
        apply_rule_actions(
            actions,
            tx,
            # Overwriting never undoes a split across categories.
            category_already_set=tx.has_category_lines
            or (tx.category_id is not None and not overwrite_existing_categories),
            skip_description=_has_manual_description(tx),
            assignable_category_ids=assignable_categories,
            existing_payee_ids=existing_payees,
            ignored_category_ids=transfer_unsafe_categories,
        )
        if await _has_invalid_pocket_assignments(session, workspace_id, tx):
            invalid_assignments.append(tx)
        after = (
            tx.category_id,
            tx.payee_id,
            tx.description,
            tx.original_description,
            tx.description_is_rule_managed,
            tx.notes,
            tx.is_ignored,
            tx.hide_from_dashboard,
        )
        if before != after:
            modified_ids.add(tx.id)
        if await share_by_rule(session, tx, rule, tell=False):
            shared.append(tx)
            changed.add(tx.id)
        elif before != after:
            changed.add(tx.id)

    await _clear_pocket_assignments(session, workspace_id, invalid_assignments)
    await _ensure_no_new_unlocked_assignments(
        session, workspace_id, transactions, locked_account_ids, modified_ids
    )
    changed |= await rule_asset_links.link_rows(session, to_link)
    return changed, shared


async def apply_single_rule(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    rule: Rule,
    overwrite_existing_categories: bool = False,
    *,
    commit: bool = True,
) -> int:
    """Apply one rule to existing workspace transactions and count modifications.

    Used after rule creation or editing so it can affect history without the
    destructive reset performed by `apply_all_rules`. Existing categories are
    protected unless the caller opts into replacement; other actions still
    apply. Conditions first inspect the current transaction state so rules can
    depend on earlier normalization. If that does not match, the preserved
    imported description is tried as a fallback so edited normalization rules
    can still find transactions they previously changed. A description the user
    typed themselves is left alone, exactly as `apply_all_rules` leaves it.
    """
    if not rule.is_active:
        return 0

    changed: set[uuid.UUID] = set()
    shared: list[Transaction] = []
    for attempt in range(3):
        try:
            async with session.begin_nested():
                changed, shared = await _apply_single_rule_once(
                    session,
                    workspace_id,
                    rule,
                    overwrite_existing_categories,
                    attempt,
                )
            break
        except _RetryRuleUpdate:
            if attempt == 2:
                raise ValueError("Transaction account changed; retry this operation")
    if shared:
        await notification_service.expenses_shared(session, rule.user_id, shared)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return len(changed)


async def _apply_all_rules_once(
    session: AsyncSession, workspace_id: uuid.UUID, *, link_assets: bool
) -> tuple[int, dict[uuid.UUID, list[Transaction]]]:
    transactions, locked_account_ids = await _transactions_for_rule_update(
        session, workspace_id
    )
    invalid_assignments: list[Transaction] = []

    rules_result = await session.execute(
        select(Rule)
        .where(Rule.workspace_id == workspace_id, Rule.is_active == True)
        .order_by(Rule.priority, Rule.id)
    )
    rules = rules_result.scalars().all()

    assignable_categories = await get_assignable_category_ids(session, workspace_id)
    existing_payees = await get_existing_rule_payee_ids(session, rules)
    category_group_map = await _get_category_group_map(
        session,
        workspace_id,
        needed=_rules_use_condition_fields(rules, {"category_group_id"}),
    )
    split_cats = await _get_split_category_ids(
        session,
        workspace_id,
        transactions,
        needed=_rules_use_condition_fields(rules, _CATEGORY_CONDITION_FIELDS),
    )
    transfer_unsafe_categories = await get_transfer_unsafe_category_ids(
        session, workspace_id, transactions
    )
    count = 0
    modified_ids: set[uuid.UUID] = set()
    shared: dict[uuid.UUID, list[Transaction]] = {}
    for tx in transactions:
        preserve_manual_description = _has_manual_description(tx)
        before = (
            tx.category_id,
            tx.payee_id,
            tx.description,
            tx.original_description,
            tx.description_is_rule_managed,
            tx.notes,
            tx.is_ignored,
            tx.hide_from_dashboard,
        )
        if tx.description_is_rule_managed:
            if tx.original_description is not None:
                tx.description = tx.original_description
            tx.description_is_rule_managed = False
        matched = False
        notes_reset = False
        # A split row keeps its lines through a re-apply.
        category_set = tx.has_category_lines
        sharing_rule = None
        setattr(tx, rule_asset_links.PENDING_LINKS, None)
        tx_split_categories = split_cats.get(tx.id)
        for rule in rules:
            conditions = rule.conditions or []
            actions = rule.actions or []
            if evaluate_conditions(
                rule.conditions_op,
                conditions,
                tx,
                category_group_map=category_group_map,
                split_category_ids=tx_split_categories,
            ):
                if link_assets:
                    rule_asset_links.keep_pending(tx, _link_action(actions))
                if not matched:
                    # Only clear an existing category when the matching rule
                    # intends to re-categorize; otherwise a rule matching on
                    # `category_id`/`category_group_id` to append notes or set a
                    # payee would wipe the very category that triggered it.
                    if not tx.has_category_lines and any(
                        _rule_item_value(action, "op") == "set_category"
                        for action in actions
                    ):
                        tx.category_id = None
                    matched = True
                if not notes_reset and any(
                    action.get("op") == "append_notes"
                    and 0 < len(str(action.get("value") or "").strip()) <= NOTES_MAX_LENGTH
                    for action in actions
                ):
                    tx.notes = None
                    notes_reset = True
                category_set = apply_rule_actions(
                    actions,
                    tx,
                    category_set,
                    skip_description=preserve_manual_description,
                    assignable_category_ids=assignable_categories,
                    existing_payee_ids=existing_payees,
                    ignored_category_ids=transfer_unsafe_categories,
                )
                if sharing_rule is None and _group_action(actions) is not None:
                    sharing_rule = rule
        if sharing_rule is not None and await share_by_rule(session, tx, sharing_rule, tell=False):
            shared.setdefault(sharing_rule.user_id, []).append(tx)

        if await _has_invalid_pocket_assignments(session, workspace_id, tx):
            invalid_assignments.append(tx)
        after = (
            tx.category_id,
            tx.payee_id,
            tx.description,
            tx.original_description,
            tx.description_is_rule_managed,
            tx.notes,
            tx.is_ignored,
            tx.hide_from_dashboard,
        )
        if before != after:
            modified_ids.add(tx.id)
        if matched or before != after:
            count += 1

    await _clear_pocket_assignments(session, workspace_id, invalid_assignments)
    await _ensure_no_new_unlocked_assignments(
        session, workspace_id, transactions, locked_account_ids, modified_ids
    )
    # Every row linked was counted already: a rule matched it.
    await rule_asset_links.link_rows(session, transactions)
    return count, shared


async def apply_all_rules(
    session: AsyncSession, workspace_id: uuid.UUID, *, link_assets: bool = True
) -> int:
    """Reset rule-managed fields and reapply active rules in priority order.

    Notes are rebuilt only when a matching rule appends note text.
    A share among people is never reset; a matching row not shared yet is added.
    Neither is a link to a holding: a credit with none yet is linked, unless
    `link_assets` is off (a caller that may not write the holdings).
    """
    count = 0
    shared: dict[uuid.UUID, list[Transaction]] = {}
    for attempt in range(3):
        try:
            async with session.begin_nested():
                count, shared = await _apply_all_rules_once(
                    session, workspace_id, link_assets=link_assets
                )
            break
        except _RetryRuleUpdate:
            if attempt == 2:
                raise ValueError("Transaction account changed; retry this operation")
    for user_id, txs in shared.items():
        await notification_service.expenses_shared(session, user_id, txs)
    await session.commit()
    return count
