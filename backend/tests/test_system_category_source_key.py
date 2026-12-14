"""Canonical `source_key` identity for default system categories and groups (#466).

Covers stamping at creation, resolving by `source_key` first across rule packs,
plugins, universal rules, plugin reports, and cross-workspace category mapping,
merging pre-existing duplicate system categories without losing references or
corrupting identity, and the idempotent/reversible migration 158 backfill.
"""
from __future__ import annotations

import importlib.util
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete as sa_delete, select, update as sa_update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.models.account import Account
from app.models.budget import Budget
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.recurring_transaction import RecurringTransaction
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.plugins import sync
from app.plugins.manifest import parse_manifest
from app.services import category_service, plugin_report_service
from app.services._query_filters import (
    matching_foreign_category_ids,
    resolve_viewer_category_map,
)
from app.services.category_defaults import (
    DEFAULT_CATEGORIES,
    DEFAULT_GROUPS,
    default_category_key_for_name,
    default_category_source_keys,
)
from app.services.rule_packs import built_in_packs, find_pack_rule
from app.services.rule_service import (
    apply_rules_to_transaction,
    create_default_rules,
    ensure_default_categories,
    resolve_default_category_keys,
)

MIGRATION_158_PATH = (
    Path(__file__).resolve().parent.parent
    / "alembic"
    / "versions"
    / "158_backfill_system_category_source_keys.py"
)


def _load_migration_158():
    spec = importlib.util.spec_from_file_location("migration_158", MIGRATION_158_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_create_default_categories_and_groups_stamp_source_keys(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    await category_service.create_default_categories(
        session, test_user.id, "pt-BR", workspace_id=test_workspace.id
    )

    cats = list(
        (
            await session.execute(
                select(Category).where(Category.workspace_id == test_workspace.id)
            )
        ).scalars().all()
    )
    groups = list(
        (
            await session.execute(
                select(CategoryGroup).where(CategoryGroup.workspace_id == test_workspace.id)
            )
        ).scalars().all()
    )

    assert {c.source_key for c in cats} == set(DEFAULT_CATEGORIES)
    assert all(c.is_system and c.source is None and c.source_hash is None for c in cats)

    assert {g.source_key for g in groups} == set(DEFAULT_GROUPS)
    assert all(g.is_system and g.source is None and g.source_hash is None for g in groups)


@pytest.mark.asyncio
async def test_issue_466_rename_system_categories_before_br_pack_install_creates_no_duplicates(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Exact reproduction from #466: renaming Alimentação and Mercado then installing BR pack."""
    await category_service.create_default_categories(
        session, test_user.id, "pt-BR", workspace_id=test_workspace.id
    )

    listed = (await client.get("/api/categories", headers=auth_headers)).json()
    by_name = {c["name"]: c["id"] for c in listed}
    food_id = by_name["Alimentação"]
    groceries_id = by_name["Mercado"]

    assert (
        await client.patch(
            f"/api/categories/{food_id}",
            json={"name": "Fast Food"},
            headers=auth_headers,
        )
    ).status_code == 200
    assert (
        await client.patch(
            f"/api/categories/{groceries_id}",
            json={"name": "Mercado & Casa"},
            headers=auth_headers,
        )
    ).status_code == 200

    install = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert install.status_code == 200, install.text
    install_body = install.json()
    assert install_body["categories_created"] == 0
    assert install_body["unresolved"] == 0
    assert install_body["installed"] == len(built_in_packs()["BR"].rules)

    # No duplicate "Alimentação" or "Mercado" rows were created.
    after = (await client.get("/api/categories?include_hidden=true", headers=auth_headers)).json()
    names_after = [c["name"] for c in after]
    assert len(after) == len(DEFAULT_CATEGORIES)
    assert "Fast Food" in names_after
    assert "Mercado & Casa" in names_after
    assert "Alimentação" not in names_after
    assert "Mercado" not in names_after

    # Pack rules point at the renamed categories and categorize matching transactions into them.
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Conta",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()

    ifood = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="IFOOD *RESTAURANTE",
        amount=Decimal("55.00"),
        date=date(2026, 11, 10),
        type="debit",
        currency="BRL",
        source="manual",
    )
    market = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="PÃO DE AÇÚCAR 1234",
        amount=Decimal("210.00"),
        date=date(2026, 11, 10),
        type="debit",
        currency="BRL",
        source="manual",
    )
    await apply_rules_to_transaction(session, test_user.id, ifood)
    await apply_rules_to_transaction(session, test_user.id, market)
    assert str(ifood.category_id) == food_id
    assert str(market.category_id) == groceries_id

    # Re-installing is a clean no-op, and removing the pack removes untouched pack rules cleanly.
    reinstall = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert reinstall.status_code == 200
    assert reinstall.json()["installed"] == 0
    assert reinstall.json()["categories_created"] == 0

    removal = (await client.get("/api/rules/packs/BR/removal", headers=auth_headers)).json()
    assert len(removal["remove"]) == len(built_in_packs()["BR"].rules)
    assert removal["keep"] == []
    deleted = await client.delete(
        "/api/rules/packs/BR",
        params={"token": removal["token"]},
        headers=auth_headers,
    )
    assert deleted.status_code == 200


@pytest.mark.asyncio
async def test_renamed_default_group_reused_by_ensure_default_categories_and_data_plugins(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    await category_service.create_default_categories(
        session, test_user.id, "pt-BR", workspace_id=test_workspace.id
    )

    housing_group = (
        await session.execute(
            select(CategoryGroup).where(
                CategoryGroup.workspace_id == test_workspace.id,
                CategoryGroup.source_key == "housing",
            )
        )
    ).scalar_one()
    housing_cat = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == test_workspace.id,
                Category.source_key == "housing",
            )
        )
    ).scalar_one()
    groceries_cat = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == test_workspace.id,
                Category.source_key == "groceries",
            )
        )
    ).scalar_one()

    # Rename both the default group and the default groceries category, and delete housing category.
    assert (
        await client.patch(
            f"/api/category-groups/{housing_group.id}",
            json={"name": "Meu Lar"},
            headers=auth_headers,
        )
    ).status_code == 200
    assert (
        await client.patch(
            f"/api/categories/{groceries_cat.id}",
            json={"name": "Mercado & Casa"},
            headers=auth_headers,
        )
    ).status_code == 200
    assert (
        await client.delete(f"/api/categories/{housing_cat.id}", headers=auth_headers)
    ).status_code == 204

    # Recreating missing default category attaches to the renamed "Meu Lar" group without duplicating it.
    created = await ensure_default_categories(
        session, test_workspace.id, test_user.id, {"housing"}, "pt-BR"
    )
    await session.commit()
    assert created == 1

    groups_after = list(
        (
            await session.execute(
                select(CategoryGroup).where(CategoryGroup.workspace_id == test_workspace.id)
            )
        ).scalars().all()
    )
    assert len(groups_after) == len(DEFAULT_GROUPS)
    recreated = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == test_workspace.id,
                Category.source_key == "housing",
            )
        )
    ).scalar_one()
    assert recreated.group_id == housing_group.id
    assert recreated.source is None and recreated.is_system is True

    # A data plugin targeting default group `housing` and default category `groceries` reuses both renamed rows.
    manifest = parse_manifest(
        {
            "id": "acme/home",
            "name": "Home",
            "description": "Home extras",
            "version": "1.0.0",
            "repository": "https://github.com/acme/securo-home",
            "license": "MIT",
            "min_securo_version": "0.1.0",
            "contributes": {
                "categories": [
                    {"key": "garden", "name": {"en": "Garden", "pt-BR": "Jardim"}, "group": "housing"}
                ],
                "rules": [
                    {
                        "key": "market-rule",
                        "name": "Garden Market",
                        "conditions_op": "and",
                        "conditions": [{"field": "description", "op": "contains", "value": "HORTO"}],
                        "actions": [{"op": "set_category", "value": "groceries"}],
                    }
                ],
            },
        }
    )
    plan = await sync.plan_sync(
        session, test_workspace.id, manifest.id, manifest, lang="pt-BR", create_default_categories=True
    )
    assert plan.default_categories == ()
    await sync.apply_sync(
        session, test_workspace.id, test_user.id, manifest.id, manifest, plan.token,
        lang="pt-BR", create_default_categories=True,
    )
    await session.commit()

    garden = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == test_workspace.id,
                Category.source == manifest.id,
                Category.source_key == "garden",
            )
        )
    ).scalar_one()
    rule = (
        await session.execute(
            select(Rule).where(
                Rule.workspace_id == test_workspace.id,
                Rule.source == manifest.id,
                Rule.source_key == "market-rule",
            )
        )
    ).scalar_one()
    assert garden.group_id == housing_group.id
    assert rule.actions == [{"op": "set_category", "value": str(groceries_cat.id)}]


@pytest.mark.asyncio
async def test_plugin_category_with_colliding_source_key_does_not_hijack_default_resolution(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    plugin_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Plugin Custom Bucket",
        is_system=False,
        source="acme/other-plugin",
        source_key="groceries",
    )
    session.add(plugin_cat)
    await session.commit()

    by_key = default_category_source_keys(
        [(plugin_cat.id, plugin_cat.source, plugin_cat.source_key, plugin_cat.is_system, plugin_cat.is_hidden)]
    )
    assert by_key == {}
    assert resolve_default_category_keys({plugin_cat.name: str(plugin_cat.id)}, categories_by_source_key=by_key) == {}

    created = await ensure_default_categories(
        session, test_workspace.id, test_user.id, {"groceries"}, "en"
    )
    await session.commit()
    assert created == 1
    default_groceries = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == test_workspace.id,
                Category.source.is_(None),
                Category.source_key == "groceries",
            )
        )
    ).scalar_one()
    assert default_groceries.id != plugin_cat.id
    assert default_groceries.is_system is True


@pytest.mark.asyncio
async def test_ensure_default_categories_and_create_default_rules_respect_source_key(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    await category_service.create_default_categories(
        session, test_user.id, "pt-BR", workspace_id=test_workspace.id
    )
    cats = {
        c.source_key: c
        for c in (
            await session.execute(
                select(Category).where(Category.workspace_id == test_workspace.id)
            )
        ).scalars().all()
    }
    cats["transport"].name = "Mobilidade"
    cats["subscriptions"].name = "Serviços Recorrentes"
    await session.commit()

    assert (
        await ensure_default_categories(
            session, test_workspace.id, test_user.id, {"transport", "subscriptions"}, "pt-BR"
        )
        == 0
    )

    rules = await create_default_rules(
        session, test_user.id, "pt-BR", workspace_id=test_workspace.id
    )
    by_name = {r.name: r for r in rules}
    assert by_name["Uber"].actions == [{"op": "set_category", "value": str(cats["transport"].id)}]
    assert by_name["Streaming (Netflix, Spotify, Disney+)"].actions == [
        {"op": "set_category", "value": str(cats["subscriptions"].id)}
    ]


@pytest.mark.asyncio
async def test_plugin_report_cross_workspace_mapping_and_find_pack_rule_respect_source_key(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    await category_service.create_default_categories(
        session, test_user.id, "pt-BR", workspace_id=test_workspace.id
    )
    groceries = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == test_workspace.id,
                Category.source_key == "groceries",
            )
        )
    ).scalar_one()
    groceries.name = "Mercado & Casa"
    await session.commit()

    # 1. Plugin report `_category_ids` resolves renamed default category by `source_key`.
    manifest = parse_manifest(
        {
            "id": "acme/spending",
            "name": "Spending",
            "description": "Report",
            "version": "1.0.0",
            "repository": "https://github.com/acme/securo-spending",
            "license": "MIT",
            "min_securo_version": "0.1.0",
            "contributes": {
                "reports": [
                    {
                        "key": "groceries-trend",
                        "name": {"en": "Groceries"},
                        "group_by": "month",
                        "categories": ["groceries"],
                    }
                ]
            },
        }
    )
    found_ids = await plugin_report_service._category_ids(
        session, test_workspace.id, manifest, ["groceries"]
    )
    assert found_ids == {groceries.id}

    # 2. Cross-workspace mapping maps foreign "Groceries" <-> viewer's renamed "Mercado & Casa".
    other_ws = Workspace(
        id=uuid.uuid4(),
        name="Partner",
        kind="personal",
        created_by_user_id=test_user.id,
        default_currency="USD",
        locale="en",
    )
    session.add(other_ws)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(), workspace_id=other_ws.id, user_id=test_user.id, role="owner"
        )
    )
    foreign_groceries = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_ws.id,
        name="Groceries",
        is_system=True,
        source_key="groceries",
    )
    session.add(foreign_groceries)
    await session.commit()

    mapped = await resolve_viewer_category_map(session, [foreign_groceries.id], test_workspace.id)
    mapped_groceries = mapped[foreign_groceries.id]
    assert mapped_groceries is not None
    assert mapped_groceries.id == groceries.id

    inverse = await matching_foreign_category_ids(
        session, [groceries.id], test_workspace.id, candidate_foreign_cat_ids=[foreign_groceries.id]
    )
    assert inverse == {foreign_groceries.id}

    # 3. `find_pack_rule` resolves renamed defaults via `category_source_keys`
    #    independently of display names, and never treats a custom category whose
    #    display name happens to equal a default key (e.g. "groceries") as a default.
    br_pack = built_in_packs()["BR"]
    sample_rule = next(
        r for r in br_pack.rules if any(a.op == "set_category" and a.value == "groceries" for a in r.actions)
    )
    template = sample_rule.template()
    actions = [
        {**a, "value": str(groceries.id)} if a["op"] == "set_category" else a
        for a in template["actions"]
    ]
    matched = find_pack_rule(
        name=sample_rule.name,
        conditions_op=sample_rule.conditions_op,
        conditions=template["conditions"],
        actions=actions,
        priority=sample_rule.priority,
        category_names={str(groceries.id): groceries.name},
        category_source_keys={str(groceries.id): "groceries"},
    )
    assert matched is not None and matched[0].code == "BR" and matched[1].key == sample_rule.key

    # Negative regression: custom category whose display name is literally "groceries"
    # must NOT match, both when `category_source_keys` is omitted (migration 107 path)
    # and when `category_source_keys` explicitly marks it as unkeyed (`None`).
    custom_named_id = str(uuid.uuid4())
    custom_actions = [
        {**a, "value": custom_named_id} if a["op"] == "set_category" else a
        for a in template["actions"]
    ]
    assert (
        find_pack_rule(
            name=sample_rule.name,
            conditions_op=sample_rule.conditions_op,
            conditions=template["conditions"],
            actions=custom_actions,
            priority=sample_rule.priority,
            category_names={custom_named_id: "groceries"},
        )
        is None
    )
    assert (
        find_pack_rule(
            name=sample_rule.name,
            conditions_op=sample_rule.conditions_op,
            conditions=template["conditions"],
            actions=custom_actions,
            priority=sample_rule.priority,
            category_names={custom_named_id: "groceries"},
            category_source_keys={custom_named_id: None},
        )
        is None
    )

    # Negative regression: keyed `food` default renamed to "Mercado" must NOT match a `groceries` rule.
    assert (
        find_pack_rule(
            name=sample_rule.name,
            conditions_op=sample_rule.conditions_op,
            conditions=template["conditions"],
            actions=custom_actions,
            priority=sample_rule.priority,
            category_names={custom_named_id: "Mercado"},
            category_source_keys={custom_named_id: "food"},
        )
        is None
    )

    # Legacy unkeyed default with a localized default display name still matches (migration 107 contract).
    legacy_match = find_pack_rule(
        name=sample_rule.name,
        conditions_op=sample_rule.conditions_op,
        conditions=template["conditions"],
        actions=custom_actions,
        priority=sample_rule.priority,
        category_names={custom_named_id: "Mercado"},
    )
    assert legacy_match is not None and legacy_match[0].code == "BR" and legacy_match[1].key == sample_rule.key

    # 4. Money Map `_investment_move_group` recognizes a renamed default `transfers` category
    #    by `source_key`, without misclassifying a plugin's own `transfers` category or
    #    another keyed default renamed to "Transferências".
    from app.services.report_service import _investment_move_group

    assert _investment_move_group("debit", "checking", "Entre Contas", category_source=None, category_source_key="transfers") is None
    assert _investment_move_group("debit", "checking", "Aportes", category_source="acme/inv", category_source_key="transfers") == "investments"
    assert _investment_move_group("debit", "checking", "Transferências", category_source=None, category_source_key="investments") == "investments"
    assert _investment_move_group("debit", "checking", "Transferências", category_source=None, category_source_key=None) is None


@pytest.mark.asyncio
async def test_merge_existing_duplicate_system_categories_preserves_references_and_canonical_key(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Merging a verified duplicate default preserves references and transfers `source_key`."""
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    # Simulate pre-upgrade duplicate of the SAME default (`food`): migration 158 claimed
    # one copy (`duplicate`) and left the second localized copy (`unkeyed_orig`) unstamped.
    unkeyed_orig = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alimentação",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=False,
    )
    duplicate = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Food & Dining",
        is_system=True,
        source=None,
        source_key="food",
        treat_as_transfer=False,
    )
    custom_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Transport",
        is_system=False,
        source=None,
        source_key=None,
    )
    transport_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Transporte",
        is_system=True,
        source=None,
        source_key="transport",
    )
    groceries_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Mercado",
        is_system=True,
        source=None,
        source_key="groceries",
    )
    other_system = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Lazer",
        is_system=True,
        source=None,
        source_key="leisure",
    )
    session.add_all([account, unkeyed_orig, duplicate, custom_cat, transport_cat, groceries_cat, other_system])
    await session.flush()

    txn_orig = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        category_id=unkeyed_orig.id,
        description="Burger",
        amount=Decimal("40.00"),
        date=date(2026, 11, 1),
        type="debit",
        currency="BRL",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    txn_dup = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        category_id=duplicate.id,
        description="iFood",
        amount=Decimal("60.00"),
        date=date(2026, 11, 2),
        type="debit",
        currency="BRL",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    budget_dup = Budget(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        category_id=duplicate.id,
        amount=Decimal("500.00"),
        currency="BRL",
        month=date(2026, 11, 1),
    )
    recurring_dup = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        category_id=duplicate.id,
        description="Meal plan",
        amount=Decimal("100.00"),
        type="debit",
        frequency="monthly",
        start_date=date(2026, 11, 1),
        next_occurrence=date(2026, 12, 1),
    )
    rule_dup = Rule(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="iFood",
        conditions_op="or",
        conditions=[{"field": "description", "op": "contains", "value": "IFOOD"}],
        actions=[{"op": "set_category", "value": str(duplicate.id)}],
        is_active=True,
    )
    session.add_all([txn_orig, txn_dup, budget_dup, recurring_dup, rule_dup])
    await session.commit()

    workspace_id = test_workspace.id
    duplicate_id = duplicate.id
    unkeyed_orig_id = unkeyed_orig.id
    custom_cat_id = custom_cat.id
    transport_cat_id = transport_cat.id
    groceries_cat_id = groceries_cat.id
    other_system_id = other_system.id
    txn_dup_id = txn_dup.id
    txn_orig_id = txn_orig.id
    budget_dup_id = budget_dup.id
    recurring_dup_id = recurring_dup.id
    rule_dup_id = rule_dup.id

    # Merge verified duplicate "Food & Dining" (`food`) into unkeyed "Alimentação" (same `food` default).
    resp = await client.delete(
        f"/api/categories/{duplicate_id}",
        params={"transfer_to_category_id": str(unkeyed_orig_id)},
        headers=auth_headers,
    )
    assert resp.status_code == 204, resp.text

    session.expire_all()
    assert await session.get(Category, duplicate_id) is None
    kept = await session.get(Category, unkeyed_orig_id)
    assert kept is not None and kept.source_key == "food"
    moved_txn_dup = await session.get(Transaction, txn_dup_id)
    moved_txn_orig = await session.get(Transaction, txn_orig_id)
    moved_budget = await session.get(Budget, budget_dup_id)
    moved_recurring = await session.get(RecurringTransaction, recurring_dup_id)
    moved_rule = await session.get(Rule, rule_dup_id)
    assert moved_txn_dup is not None and moved_txn_dup.category_id == unkeyed_orig_id
    assert moved_txn_orig is not None and moved_txn_orig.category_id == unkeyed_orig_id
    assert moved_budget is not None and moved_budget.category_id == unkeyed_orig_id
    assert moved_recurring is not None and moved_recurring.category_id == unkeyed_orig_id
    assert moved_rule is not None and moved_rule.actions == [{"op": "set_category", "value": str(unkeyed_orig_id)}]

    # Renaming the surviving row to "Fast Food" and installing the US pack reuses it with zero duplicates.
    assert (
        await client.patch(
            f"/api/categories/{unkeyed_orig_id}",
            json={"name": "Fast Food"},
            headers=auth_headers,
        )
    ).status_code == 200
    us_install = await client.post(
        "/api/rules/packs/US/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert us_install.status_code == 200, us_install.text
    all_cats_after_us = (
        await session.execute(
            select(Category).where(Category.workspace_id == workspace_id)
        )
    ).scalars().all()
    food_rows = [
        c
        for c in all_cats_after_us
        if c.source_key == "food" or default_category_key_for_name(c.name) == "food"
    ]
    assert [c.id for c in food_rows] == [unkeyed_orig_id]

    us_pack = built_in_packs()["US"]
    us_food_rule_keys = {
        r.key
        for r in us_pack.rules
        if any(a.op == "set_category" and a.value == "food" for a in r.actions)
    }
    assert us_food_rule_keys
    installed_us_food_rules = (
        await session.execute(
            select(Rule).where(
                Rule.workspace_id == workspace_id,
                Rule.source == us_pack.source,
                Rule.source_key.in_(us_food_rule_keys),
            )
        )
    ).scalars().all()
    assert len(installed_us_food_rules) == len(us_food_rule_keys)
    for rule in installed_us_food_rules:
        target_ids = {a["value"] for a in rule.actions if a.get("op") == "set_category"}
        assert target_ids == {str(unkeyed_orig_id)}

    # Merging a default system category into a custom category (even with matching name) does NOT stamp `source_key`.
    assert (
        await client.delete(
            f"/api/categories/{transport_cat_id}",
            params={"transfer_to_category_id": str(custom_cat_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_custom = await session.get(Category, custom_cat_id)
    assert kept_custom is not None and kept_custom.source_key is None

    # Merging a default system category into another already-stamped default preserves the destination's own key.
    assert (
        await client.delete(
            f"/api/categories/{other_system_id}",
            params={"transfer_to_category_id": str(groceries_cat_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_groceries = await session.get(Category, groceries_cat_id)
    assert kept_groceries is not None and kept_groceries.source_key == "groceries"


@pytest.mark.asyncio
async def test_merge_mismatched_or_unverified_default_never_corrupts_source_key(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Ordinary reference transfer must never stamp a default `source_key` onto an unverified or mismatched row."""
    food_group = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alimentação",
        is_system=True,
        source=None,
        source_key="food",
    )
    session.add(food_group)
    await session.flush()

    # Unkeyed renamed `food` default (`treat_as_transfer=False`)
    fast_food = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=food_group.id,
        name="Fast Food",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=False,
    )
    # Keyed `transfers` default (`treat_as_transfer=True`)
    transfers = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Transferências",
        is_system=True,
        source=None,
        source_key="transfers",
        treat_as_transfer=True,
    )
    # Keyed `groceries` default (same group and `treat_as_transfer=False` as `fast_food`, different default!)
    groceries = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=food_group.id,
        name="Mercado",
        is_system=True,
        source=None,
        source_key="groceries",
        treat_as_transfer=False,
    )
    # Unkeyed `investments` default (`treat_as_transfer=True`, same transfer flag as `transfers`, different default!)
    unkeyed_investments = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Investimentos",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=True,
    )
    # Unkeyed row named "Transfers" whose `treat_as_transfer` was turned off (semantic mismatch!)
    non_transfer_named_transfers = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Transfers",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=False,
    )
    session.add_all([
        fast_food,
        transfers,
        groceries,
        unkeyed_investments,
        non_transfer_named_transfers,
    ])
    await session.commit()

    fast_food_id = fast_food.id
    transfers_id = transfers.id
    groceries_id = groceries.id
    unkeyed_investments_id = unkeyed_investments.id
    non_transfer_named_transfers_id = non_transfer_named_transfers.id
    food_group_id = food_group.id
    user_id = test_user.id
    workspace_id = test_workspace.id

    # 1. Merging `transfers` (`treat_as_transfer=True`) into unkeyed `Fast Food` (`treat_as_transfer=False`)
    #    must NOT stamp `source_key="transfers"` onto `Fast Food`.
    assert (
        await client.delete(
            f"/api/categories/{transfers_id}",
            params={"transfer_to_category_id": str(fast_food_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_fast_food = await session.get(Category, fast_food_id)
    assert kept_fast_food is not None
    assert kept_fast_food.source_key is None
    assert kept_fast_food.treat_as_transfer is False

    # 2. Merging `groceries` (same group & same `treat_as_transfer=False`) into unkeyed `Fast Food`
    #    must NOT stamp `source_key="groceries"` onto `Fast Food`.
    assert (
        await client.delete(
            f"/api/categories/{groceries_id}",
            params={"transfer_to_category_id": str(fast_food_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_fast_food = await session.get(Category, fast_food_id)
    assert kept_fast_food is not None and kept_fast_food.source_key is None

    # 3. Merging `food` into unkeyed `Fast Food` (unverified renamed destination) moves references
    #    without silently stamping `source_key="food"`.
    food_row = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        group_id=food_group_id,
        name="Alimentação",
        is_system=True,
        source=None,
        source_key="food",
        treat_as_transfer=False,
    )
    session.add(food_row)
    await session.commit()
    food_row_id = food_row.id
    assert (
        await client.delete(
            f"/api/categories/{food_row_id}",
            params={"transfer_to_category_id": str(fast_food_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_fast_food = await session.get(Category, fast_food_id)
    assert kept_fast_food is not None and kept_fast_food.source_key is None

    # 4. Merging `transfers` (sole holder) into unkeyed `Investimentos` (same `treat_as_transfer=True`,
    #    different default) must NOT stamp `source_key="transfers"` onto `Investimentos`.
    second_transfers = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name="Transferências",
        is_system=True,
        source=None,
        source_key="transfers",
        treat_as_transfer=True,
    )
    session.add(second_transfers)
    await session.commit()
    second_transfers_id = second_transfers.id
    assert (
        await client.delete(
            f"/api/categories/{second_transfers_id}",
            params={"transfer_to_category_id": str(unkeyed_investments_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_inv = await session.get(Category, unkeyed_investments_id)
    assert kept_inv is not None and kept_inv.source_key is None

    # 5. Merging `transfers` (sole holder) into unkeyed "Transfers" with `treat_as_transfer=False`
    #    must NOT stamp `source_key="transfers"` onto a non-transfer category.
    third_transfers = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name="Transferências",
        is_system=True,
        source=None,
        source_key="transfers",
        treat_as_transfer=True,
    )
    session.add(third_transfers)
    await session.commit()
    third_transfers_id = third_transfers.id
    assert (
        await client.delete(
            f"/api/categories/{third_transfers_id}",
            params={"transfer_to_category_id": str(non_transfer_named_transfers_id)},
            headers=auth_headers,
        )
    ).status_code == 204
    session.expire_all()
    kept_non_transfer = await session.get(Category, non_transfer_named_transfers_id)
    assert kept_non_transfer is not None and kept_non_transfer.source_key is None

    # 6. Installing BR pack with `create_missing_categories=True` must NEVER route `transfers`
    #    (cash-withdrawal) rules onto `Fast Food`; instead it creates a proper `transfers` row
    #    (or resolves a valid one), leaving `Fast Food` uncorrupted.
    # Remove the non-transfer "Transfers" row first so we isolate `Fast Food` cleanly.
    assert (
        await client.delete(f"/api/categories/{non_transfer_named_transfers_id}", headers=auth_headers)
    ).status_code == 204

    br_install = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert br_install.status_code == 200, br_install.text

    br_pack = built_in_packs()["BR"]
    transfer_rule_keys = {
        r.key
        for r in br_pack.rules
        if any(a.op == "set_category" and a.value == "transfers" for a in r.actions)
    }
    assert transfer_rule_keys
    installed_transfer_rules = (
        await session.execute(
            select(Rule).where(
                Rule.workspace_id == workspace_id,
                Rule.source == br_pack.source,
                Rule.source_key.in_(transfer_rule_keys),
            )
        )
    ).scalars().all()
    assert len(installed_transfer_rules) == len(transfer_rule_keys)
    for rule in installed_transfer_rules:
        target_ids = {a["value"] for a in rule.actions if a.get("op") == "set_category"}
        assert target_ids
        assert str(fast_food_id) not in target_ids
        for tid in target_ids:
            target_cat = await session.get(Category, uuid.UUID(tid))
            assert target_cat is not None
            assert target_cat.source_key == "transfers"
            assert target_cat.treat_as_transfer is True


@pytest.mark.asyncio
async def test_keyed_default_renamed_to_another_defaults_name_does_not_hijack_key(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Renaming a keyed default to a deleted default's name (e.g. `food` -> `Mercado`) must never hijack that key."""
    user_id = test_user.id
    workspace_id = test_workspace.id
    await category_service.create_default_categories(
        session, user_id, "pt-BR", workspace_id=workspace_id
    )

    by_key = {
        c.source_key: c
        for c in (
            await session.execute(
                select(Category).where(Category.workspace_id == workspace_id)
            )
        ).scalars().all()
    }
    food_id = by_key["food"].id
    groceries_id = by_key["groceries"].id
    transport_id = by_key["transport"].id
    housing_cat_id = by_key["housing"].id

    groups_by_key = {
        g.source_key: g
        for g in (
            await session.execute(
                select(CategoryGroup).where(CategoryGroup.workspace_id == workspace_id)
            )
        ).scalars().all()
    }
    food_group_id = groups_by_key["food"].id
    housing_group_id = groups_by_key["housing"].id

    # Delete `groceries` and rename keyed `food` to "Mercado" (groceries' pt-BR name).
    assert (await client.delete(f"/api/categories/{groceries_id}", headers=auth_headers)).status_code == 204
    assert (
        await client.patch(
            f"/api/categories/{food_id}",
            json={"name": "Mercado"},
            headers=auth_headers,
        )
    ).status_code == 200

    # 1. Direct resolver never maps keyed `food` (renamed "Mercado") onto `groceries`,
    #    while an unkeyed legacy row named "Mercado" still resolves to `groceries`.
    resolved_direct = resolve_default_category_keys(
        {"Mercado": str(food_id)},
        categories_by_source_key={"food": str(food_id)},
    )
    assert resolved_direct == {"food": str(food_id)}
    legacy_groceries_id = str(uuid.uuid4())
    assert resolve_default_category_keys(
        {"Mercado": legacy_groceries_id},
        categories_by_source_key={"food": str(food_id)},
    ) == {"food": str(food_id), "groceries": legacy_groceries_id}

    # 2. Plugin report `_category_ids` for `["groceries"]` does NOT match keyed `food` named "Mercado".
    report_manifest = parse_manifest(
        {
            "id": "acme/grocery-check",
            "name": "Grocery Check",
            "description": "Report",
            "version": "1.0.0",
            "repository": "https://github.com/acme/securo-grocery-check",
            "license": "MIT",
            "min_securo_version": "0.1.0",
            "contributes": {
                "reports": [
                    {
                        "key": "groceries-trend",
                        "name": {"en": "Groceries"},
                        "group_by": "month",
                        "categories": ["groceries"],
                    }
                ]
            },
        }
    )
    assert (
        await plugin_report_service._category_ids(
            session, workspace_id, report_manifest, ["groceries"]
        )
        == set()
    )
    assert (
        await plugin_report_service._category_ids(
            session, workspace_id, report_manifest, ["food"]
        )
        == {food_id}
    )

    # 3. BR pack install WITHOUT category creation leaves `groceries` rules unresolved rather than
    #    mis-routing them to keyed `food` ("Mercado"), while routing `food` rules to `food`.
    br_pack = built_in_packs()["BR"]
    grocery_rule_keys = {
        r.key
        for r in br_pack.rules
        if any(a.op == "set_category" and a.value == "groceries" for a in r.actions)
    }
    food_rule_keys = {
        r.key
        for r in br_pack.rules
        if any(a.op == "set_category" and a.value == "food" for a in r.actions)
    }
    assert grocery_rule_keys and food_rule_keys

    install_no_create = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "false"},
        headers=auth_headers,
    )
    assert install_no_create.status_code == 200, install_no_create.text
    assert install_no_create.json()["unresolved"] == len(grocery_rule_keys)
    assert install_no_create.json()["categories_created"] == 0

    food_rules_installed = (
        await session.execute(
            select(Rule).where(
                Rule.workspace_id == workspace_id,
                Rule.source == br_pack.source,
                Rule.source_key.in_(food_rule_keys),
            )
        )
    ).scalars().all()
    assert len(food_rules_installed) == len(food_rule_keys)
    assert all(
        r.actions == [{"op": "set_category", "value": str(food_id)}]
        for r in food_rules_installed
    )

    # 4. BR pack install WITH category creation creates a proper `groceries` default row and routes
    #    `groceries` rules to it (not to `food`).
    install_create = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert install_create.status_code == 200, install_create.text
    assert install_create.json()["categories_created"] == 1
    assert install_create.json()["unresolved"] == 0

    session.expire_all()
    new_groceries = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == workspace_id,
                Category.source.is_(None),
                Category.source_key == "groceries",
            )
        )
    ).scalar_one()
    assert new_groceries.id != food_id
    grocery_rules_installed = (
        await session.execute(
            select(Rule).where(
                Rule.workspace_id == workspace_id,
                Rule.source == br_pack.source,
                Rule.source_key.in_(grocery_rule_keys),
            )
        )
    ).scalars().all()
    assert len(grocery_rules_installed) == len(grocery_rule_keys)
    assert all(
        r.actions == [{"op": "set_category", "value": str(new_groceries.id)}]
        for r in grocery_rules_installed
    )

    # Remove the BR pack cleanly so `transport` and `housing` have no rules holding them.
    removal = (await client.get("/api/rules/packs/BR/removal", headers=auth_headers)).json()
    assert (
        await client.delete(
            "/api/rules/packs/BR",
            params={"token": removal["token"]},
            headers=auth_headers,
        )
    ).status_code == 200

    # 5. `create_default_rules` also refuses to route `transport` universal rules onto keyed `food`
    #    renamed to "Transporte".
    assert (await client.delete(f"/api/categories/{transport_id}", headers=auth_headers)).status_code == 204
    assert (
        await client.patch(
            f"/api/categories/{food_id}",
            json={"name": "Transporte"},
            headers=auth_headers,
        )
    ).status_code == 200
    default_rules = await create_default_rules(
        session, user_id, "pt-BR", workspace_id=workspace_id
    )
    assert "Uber" not in {r.name for r in default_rules}

    # 6. Same protection for groups: deleting `housing` category + group and renaming keyed `food`
    #    group to "Moradia" must not hijack `housing` in `sync` or `ensure_default_categories`.
    assert (await client.delete(f"/api/categories/{housing_cat_id}", headers=auth_headers)).status_code == 204
    assert (await client.delete(f"/api/category-groups/{housing_group_id}", headers=auth_headers)).status_code == 204
    assert (
        await client.patch(
            f"/api/category-groups/{food_group_id}",
            json={"name": "Moradia"},
            headers=auth_headers,
        )
    ).status_code == 200

    plugin_manifest = parse_manifest(
        {
            "id": "acme/housing-check",
            "name": "Housing Check",
            "description": "Group check",
            "version": "1.0.0",
            "repository": "https://github.com/acme/securo-housing-check",
            "license": "MIT",
            "min_securo_version": "0.1.0",
            "contributes": {
                "categories": [
                    {"key": "garden", "name": {"en": "Garden", "pt-BR": "Jardim"}, "group": "housing"}
                ]
            },
        }
    )
    plan = await sync.plan_sync(
        session, workspace_id, plugin_manifest.id, plugin_manifest, lang="pt-BR"
    )
    await sync.apply_sync(
        session, workspace_id, user_id, plugin_manifest.id, plugin_manifest, plan.token, lang="pt-BR"
    )
    await session.commit()
    garden = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == workspace_id,
                Category.source == plugin_manifest.id,
                Category.source_key == "garden",
            )
        )
    ).scalar_one()
    assert garden.group_id is None

    created = await ensure_default_categories(
        session, workspace_id, user_id, {"housing"}, "pt-BR"
    )
    await session.commit()
    assert created == 1
    recreated_housing_cat = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == workspace_id,
                Category.source.is_(None),
                Category.source_key == "housing",
            )
        )
    ).scalar_one()
    recreated_housing_group = (
        await session.execute(
            select(CategoryGroup).where(
                CategoryGroup.workspace_id == workspace_id,
                CategoryGroup.source.is_(None),
                CategoryGroup.source_key == "housing",
            )
        )
    ).scalar_one()
    assert recreated_housing_group.id != food_group_id
    assert recreated_housing_cat.group_id == recreated_housing_group.id


@pytest.mark.asyncio
async def test_pre_upgrade_renamed_default_migration_158_and_rule_pack_install(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Documents conservative behavior for a default renamed *before* migration 158.

    Revision 157 stored no immutable key on default categories (name, icon, color,
    and group are all user-editable), so migration 158 stamps only rows whose names
    still match a canonical default name/alias and deliberately leaves pre-upgrade
    renamed rows with `source_key=None` rather than guessing ambiguously.
    """
    migration = _load_migration_158()
    user_id = test_user.id
    workspace_id = test_workspace.id

    # Seed defaults then strip `source_key` to simulate a revision-157 database.
    await category_service.create_default_categories(
        session, user_id, "pt-BR", workspace_id=workspace_id
    )
    cats = list(
        (
            await session.execute(
                select(Category).where(Category.workspace_id == workspace_id)
            )
        ).scalars().all()
    )
    groups = list(
        (
            await session.execute(
                select(CategoryGroup).where(CategoryGroup.workspace_id == workspace_id)
            )
        ).scalars().all()
    )
    renamed_food_id: uuid.UUID | None = None
    groceries_id: uuid.UUID | None = None
    for cat in cats:
        if cat.source_key == "food":
            cat.name = "Fast Food"
            renamed_food_id = cat.id
        elif cat.source_key == "groceries":
            groceries_id = cat.id
        cat.source_key = None
    for grp in groups:
        grp.source_key = None
    await session.commit()
    assert renamed_food_id is not None and groceries_id is not None

    # Run migration 158 backfill on the pre-upgrade workspace.
    cats_updated, groups_updated = await session.run_sync(migration.backfill_system_source_keys)
    await session.commit()
    assert cats_updated == len(DEFAULT_CATEGORIES) - 1
    assert groups_updated == len(DEFAULT_GROUPS)

    session.expire_all()
    pre_renamed = await session.get(Category, renamed_food_id)
    stamped_groceries = await session.get(Category, groceries_id)
    assert pre_renamed is not None and pre_renamed.source_key is None
    assert stamped_groceries is not None and stamped_groceries.source_key == "groceries"

    # A default renamed *after* migration 158 keeps its stamped key.
    assert (
        await client.patch(
            f"/api/categories/{groceries_id}",
            json={"name": "Supermercado Local"},
            headers=auth_headers,
        )
    ).status_code == 200

    br_pack = built_in_packs()["BR"]
    food_rule_keys = {
        r.key
        for r in br_pack.rules
        if any(a.op == "set_category" and a.value == "food" for a in r.actions)
    }
    grocery_rule_keys = {
        r.key
        for r in br_pack.rules
        if any(a.op == "set_category" and a.value == "groceries" for a in r.actions)
    }

    # Installing BR pack without creating missing categories resolves every stamped default
    # (including post-upgrade renamed `groceries`), creates zero duplicates, and leaves only
    # the unidentifiable pre-upgrade renamed `food` rules unresolved.
    no_create = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "false"},
        headers=auth_headers,
    )
    assert no_create.status_code == 200, no_create.text
    assert no_create.json()["categories_created"] == 0
    assert no_create.json()["unresolved"] == len(food_rule_keys)

    grocery_rules = (
        await session.execute(
            select(Rule).where(
                Rule.workspace_id == workspace_id,
                Rule.source == br_pack.source,
                Rule.source_key.in_(grocery_rule_keys),
            )
        )
    ).scalars().all()
    assert len(grocery_rules) == len(grocery_rule_keys)
    assert all(
        r.actions == [{"op": "set_category", "value": str(groceries_id)}]
        for r in grocery_rules
    )

    # Installing with `create_missing_categories=true` creates only the single missing `food`
    # default (`source_key="food"`), leaving pre-upgrade "Fast Food" untouched.
    with_create = await client.post(
        "/api/rules/packs/BR/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert with_create.status_code == 200, with_create.text
    assert with_create.json()["categories_created"] == 1
    assert with_create.json()["unresolved"] == 0
    assert with_create.json()["installed"] == len(food_rule_keys)

    session.expire_all()
    pre_renamed_after = await session.get(Category, renamed_food_id)
    assert pre_renamed_after is not None and pre_renamed_after.source_key is None
    new_food = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == workspace_id,
                Category.source.is_(None),
                Category.source_key == "food",
            )
        )
    ).scalar_one()
    assert new_food.id != renamed_food_id


@pytest.mark.asyncio
async def test_migration_158_backfills_system_categories_and_groups_idempotently(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    migration = _load_migration_158()

    # Groups: localized name, alias, already-stamped, non-system, plugin-owned.
    g_pt = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Moradia", is_system=True, source=None, source_key=None,
    )
    g_alias = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Comida y Cena", is_system=True, source=None, source_key=None,
    )
    g_custom = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transport", is_system=False, source=None, source_key=None,
    )
    g_plugin = CategoryGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Housing", is_system=False, source="acme/home", source_key="home",
    )

    # Categories: localized, English, unrecognized renamed, custom non-system, plugin-owned,
    # duplicate visible+hidden system rows, and already-claimed key.
    c_pt = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Alimentação", is_system=True, source=None, source_key=None,
    )
    c_en = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Groceries", is_system=True, source=None, source_key=None,
    )
    c_renamed = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Fast Food", is_system=True, source=None, source_key=None,
    )
    c_custom = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Shopping", is_system=False, source=None, source_key=None,
    )
    c_plugin = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Pets", is_system=False, source="acme/home", source_key="pets",
    )
    c_dup_hidden = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transporte", is_system=True, is_hidden=True, source=None, source_key=None,
    )
    c_dup_visible = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Transporte", is_system=True, is_hidden=False, source=None, source_key=None,
    )
    c_already_claimed = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Saúde Plus", is_system=True, source=None, source_key="health",
    )
    c_unstamped_dup_of_claimed = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Saúde", is_system=True, source=None, source_key=None,
    )

    session.add_all([
        g_pt, g_alias, g_custom, g_plugin,
        c_pt, c_en, c_renamed, c_custom, c_plugin,
        c_dup_hidden, c_dup_visible, c_already_claimed, c_unstamped_dup_of_claimed,
    ])
    await session.commit()

    group_ids = {
        "pt": g_pt.id,
        "alias": g_alias.id,
        "custom": g_custom.id,
        "plugin": g_plugin.id,
    }
    cat_ids = {
        "pt": c_pt.id,
        "en": c_en.id,
        "renamed": c_renamed.id,
        "custom": c_custom.id,
        "plugin": c_plugin.id,
        "dup_hidden": c_dup_hidden.id,
        "dup_visible": c_dup_visible.id,
        "already_claimed": c_already_claimed.id,
        "unstamped_dup_of_claimed": c_unstamped_dup_of_claimed.id,
    }

    async def _group_key(gid: uuid.UUID) -> str | None:
        row = await session.get(CategoryGroup, gid)
        assert row is not None
        return row.source_key

    async def _cat_key(cid: uuid.UUID) -> str | None:
        row = await session.get(Category, cid)
        assert row is not None
        return row.source_key

    # First run stamps matching system categories & groups (and never double-stamps a workspace key).
    cats_updated, groups_updated = await session.run_sync(migration.backfill_system_source_keys)
    await session.commit()
    assert (cats_updated, groups_updated) == (3, 2)

    session.expire_all()
    assert await _group_key(group_ids["pt"]) == "housing"
    assert await _group_key(group_ids["alias"]) == "food"
    assert await _group_key(group_ids["custom"]) is None
    assert await _group_key(group_ids["plugin"]) == "home"

    assert await _cat_key(cat_ids["pt"]) == "food"
    assert await _cat_key(cat_ids["en"]) == "groceries"
    assert await _cat_key(cat_ids["renamed"]) is None
    assert await _cat_key(cat_ids["custom"]) is None
    assert await _cat_key(cat_ids["plugin"]) == "pets"
    assert await _cat_key(cat_ids["dup_visible"]) == "transport"
    assert await _cat_key(cat_ids["dup_hidden"]) is None
    assert await _cat_key(cat_ids["already_claimed"]) == "health"
    assert await _cat_key(cat_ids["unstamped_dup_of_claimed"]) is None

    # Second run is a clean idempotent no-op.
    assert await session.run_sync(migration.backfill_system_source_keys) == (0, 0)

    # Downgrade clears only system defaults (`source IS NULL`), preserving plugin rows.
    await session.run_sync(migration.clear_system_source_keys)
    await session.commit()
    session.expire_all()
    assert await _cat_key(cat_ids["pt"]) is None
    assert await _group_key(group_ids["pt"]) is None
    assert await _cat_key(cat_ids["plugin"]) == "pets"
    assert await _group_key(group_ids["plugin"]) == "home"


@pytest.mark.asyncio
async def test_delete_category_merge_locks_source_for_update_before_holder_check(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    """Merging a duplicate default locks and refreshes the category rows before checking other holders."""
    source = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Food & Dining",
        is_system=True,
        source=None,
        source_key="food",
        treat_as_transfer=False,
    )
    dest = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alimentação",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=False,
    )
    session.add_all([source, dest])
    await session.commit()

    workspace_id = test_workspace.id
    source_id = source.id
    dest_id = dest.id

    recorded_selects: list[tuple[str, set[object], bool]] = []
    real_execute = session.execute
    real_scalar = session.scalar

    def _record_select(statement: object) -> None:
        if isinstance(statement, Select):
            compiled = statement.compile(dialect=postgresql.dialect())
            bound_values: set[object] = set()
            for value in compiled.params.values():
                if isinstance(value, (list, tuple, set)):
                    bound_values.update(value)
                else:
                    bound_values.add(value)
            populate_existing = bool(
                statement.get_execution_options().get("populate_existing", False)
            )
            recorded_selects.append((str(compiled), bound_values, populate_existing))

    async def recording_execute(statement, *args, **kwargs):
        _record_select(statement)
        return await real_execute(statement, *args, **kwargs)

    async def recording_scalar(statement, *args, **kwargs):
        _record_select(statement)
        return await real_scalar(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", recording_execute)
    monkeypatch.setattr(session, "scalar", recording_scalar)

    deleted = await category_service.delete_category(
        session,
        source_id,
        workspace_id,
        transfer_to_id=dest_id,
    )
    assert deleted is True

    lock_indices = [
        idx
        for idx, (sql, params, populate_existing) in enumerate(recorded_selects)
        if "FROM categories" in sql
        and "ORDER BY categories.id" in sql
        and sql.rstrip().endswith("FOR UPDATE")
        and populate_existing is True
        and source_id in params
        and dest_id in params
    ]
    other_holder_indices = [
        idx
        for idx, (sql, _params, _populate_existing) in enumerate(recorded_selects)
        if "FROM categories" in sql
        and "categories.source IS NULL" in sql
        and "categories.source_key =" in sql
        and "categories.id !=" in sql
    ]
    assert lock_indices, f"Expected a FOR UPDATE + populate_existing lock query; saw: {recorded_selects}"
    assert other_holder_indices, f"Expected an other_holder query; saw: {recorded_selects}"
    assert lock_indices[0] < other_holder_indices[0]

    session.expire_all()
    assert await session.get(Category, source_id) is None
    kept = await session.get(Category, dest_id)
    assert kept is not None and kept.source_key == "food"


@pytest.mark.asyncio
async def test_delete_category_merge_rejects_deleted_stale_source_without_stamping_destination(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    """If the source row disappears concurrently after the initial read, fail with CategoryTransferError."""
    source = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Food & Dining",
        is_system=True,
        source=None,
        source_key="food",
        treat_as_transfer=False,
    )
    dest = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alimentação",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=False,
    )
    session.add_all([source, dest])
    await session.commit()

    workspace_id = test_workspace.id
    user_id = test_user.id
    source_id = source.id
    dest_id = dest.id

    # Simulate a concurrent merge deleting `source` in the database right after
    # the initial unlocked read, leaving a stale ORM instance in memory.
    real_get_category = category_service.get_category

    async def get_category_then_concurrent_delete(s: AsyncSession, cat_id: uuid.UUID, ws_id: uuid.UUID):
        loaded = await real_get_category(s, cat_id, ws_id)
        if cat_id == source_id and loaded is not None:
            await s.execute(
                sa_delete(Category)
                .where(Category.id == source_id)
                .execution_options(synchronize_session=False)
            )
            await s.commit()
        return loaded

    with monkeypatch.context() as scoped:
        scoped.setattr(category_service, "get_category", get_category_then_concurrent_delete)
        with pytest.raises(category_service.CategoryTransferError):
            await category_service.delete_category(
                session,
                source_id,
                workspace_id,
                transfer_to_id=dest_id,
            )

    session.expire_all()
    reloaded_dest = await session.get(Category, dest_id)
    assert reloaded_dest is not None
    assert reloaded_dest.source_key is None

    # Also verify `populate_existing=True` refreshes a stale ORM source whose
    # `source_key` was cleared concurrently after the initial read.
    source2 = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name="Groceries",
        is_system=True,
        source=None,
        source_key="groceries",
        treat_as_transfer=False,
    )
    dest2 = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name="Mercado",
        is_system=True,
        source=None,
        source_key=None,
        treat_as_transfer=False,
    )
    session.add_all([source2, dest2])
    await session.commit()

    source2_id = source2.id
    dest2_id = dest2.id

    async def get_category_then_clear_source_key(s: AsyncSession, cat_id: uuid.UUID, ws_id: uuid.UUID):
        loaded = await real_get_category(s, cat_id, ws_id)
        if cat_id == source2_id and loaded is not None:
            await s.execute(
                sa_update(Category)
                .where(Category.id == source2_id)
                .values(source_key=None)
                .execution_options(synchronize_session=False)
            )
            await s.commit()
        return loaded

    with monkeypatch.context() as scoped:
        scoped.setattr(category_service, "get_category", get_category_then_clear_source_key)
        deleted = await category_service.delete_category(
            session,
            source2_id,
            workspace_id,
            transfer_to_id=dest2_id,
        )
        assert deleted is True

    session.expire_all()
    assert await session.get(Category, source2_id) is None
    reloaded_dest2 = await session.get(Category, dest2_id)
    assert reloaded_dest2 is not None
    assert reloaded_dest2.source_key is None


@pytest.mark.asyncio
async def test_migration_158_is_self_contained_and_frozen_against_runtime_taxonomy_changes(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    """Revision 158 must not import runtime app code and must keep its frozen name lookup."""
    import ast

    from app.services import category_defaults

    tree = ast.parse(MIGRATION_158_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app."), f"runtime import in migration: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith("app."), f"runtime import in migration: {node.module}"

    # The snapshot is frozen at revision 158: pin its exact content, so dropping
    # or changing a name there fails here.
    import hashlib
    import json

    migration = _load_migration_158()
    for lookup, size, digest in (
        (
            migration._CATEGORY_KEY_BY_NAME,
            278,
            "26d7374eda1f3576f5e6dba7181107af94849314854ffd5132a641a23d6bd673",
        ),
        (
            migration._GROUP_KEY_BY_NAME,
            104,
            "fd35920896a29a65281d50d45446d16137ab49e3005609ba7f939a0cd646b4d4",
        ),
    ):
        blob = json.dumps(sorted(lookup.items()), ensure_ascii=False).encode("utf-8")
        assert (len(lookup), hashlib.sha256(blob).hexdigest()) == (size, digest)

    # Names added later (a new locale) only grow the runtime lookup. Every
    # frozen name must still resolve to the same key at runtime.
    assert migration._CATEGORY_KEY_BY_NAME.items() <= category_defaults.VARIANT_TO_DEFAULT_KEY.items()
    assert (
        migration._GROUP_KEY_BY_NAME.items()
        <= category_defaults.GROUP_VARIANT_TO_DEFAULT_KEY.items()
    )

    # Dropping an alias at runtime must not affect replaying revision 158.
    alias_group = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Comida y Cena",
        is_system=True,
        source=None,
        source_key=None,
    )
    session.add(alias_group)
    await session.commit()
    alias_group_id = alias_group.id

    with monkeypatch.context() as scoped:
        scoped.delitem(
            category_defaults.GROUP_VARIANT_TO_DEFAULT_KEY,
            category_defaults.normalize_category_name("Comida y Cena"),
        )
        assert category_defaults.default_group_key_for_name("Comida y Cena") is None
        _, groups_updated = await session.run_sync(migration.backfill_system_source_keys)
        assert groups_updated == 1

    session.expire_all()
    reloaded = await session.get(CategoryGroup, alias_group_id)
    assert reloaded is not None
    assert reloaded.source_key == "food"
