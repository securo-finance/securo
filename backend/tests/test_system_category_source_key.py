"""Canonical `source_key` identity for default system categories and groups (#466).

Covers stamping at creation, resolving by `source_key` first across rule packs,
plugins, universal rules, plugin reports, and cross-workspace category mapping,
merging pre-existing duplicate system categories without losing references or
identity, and the idempotent/reversible migration 142 backfill.
"""
from __future__ import annotations

import importlib.util
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
    default_category_source_keys,
)
from app.services.rule_packs import built_in_packs, find_pack_rule
from app.services.rule_service import (
    apply_rules_to_transaction,
    create_default_rules,
    ensure_default_categories,
    resolve_default_category_keys,
)

MIGRATION_142_PATH = (
    Path(__file__).resolve().parent.parent
    / "alembic"
    / "versions"
    / "149_backfill_system_category_source_keys.py"
)


def _load_migration_142():
    spec = importlib.util.spec_from_file_location("migration_142", MIGRATION_142_PATH)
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

    # 3. `find_pack_rule` accepts canonical default keys in `category_names`.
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
        category_names={str(groceries.id): "groceries"},
    )
    assert matched is not None and matched[0].code == "BR" and matched[1].key == sample_rule.key

    # 4. Money Map `_investment_move_group` recognizes a renamed default `transfers` category
    #    by `source_key`, without misclassifying a plugin's own `transfers` category.
    from app.services.report_service import _investment_move_group

    assert _investment_move_group("debit", "checking", "Entre Contas", category_source=None, category_source_key="transfers") is None
    assert _investment_move_group("debit", "checking", "Aportes", category_source="acme/inv", category_source_key="transfers") == "investments"


@pytest.mark.asyncio
async def test_merge_existing_duplicate_system_categories_preserves_references_and_canonical_key(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Pre-upgrade duplicate system category merges safely into renamed default and transfers `source_key`."""
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    # Simulate pre-upgrade state: renamed original lost `source_key`, duplicate received it in migration 142.
    renamed_orig = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Fast Food",
        is_system=True,
        source=None,
        source_key=None,
    )
    duplicate = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alimentação",
        is_system=True,
        source=None,
        source_key="food",
    )
    custom_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="My Custom Bucket",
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
    session.add_all([account, renamed_orig, duplicate, custom_cat, transport_cat, groceries_cat, other_system])
    await session.flush()

    txn_orig = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        category_id=renamed_orig.id,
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
    renamed_orig_id = renamed_orig.id
    custom_cat_id = custom_cat.id
    transport_cat_id = transport_cat.id
    groceries_cat_id = groceries_cat.id
    other_system_id = other_system.id
    txn_dup_id = txn_dup.id
    txn_orig_id = txn_orig.id
    budget_dup_id = budget_dup.id
    recurring_dup_id = recurring_dup.id
    rule_dup_id = rule_dup.id

    # Merge duplicate "Alimentação" into renamed "Fast Food".
    resp = await client.delete(
        f"/api/categories/{duplicate_id}",
        params={"transfer_to_category_id": str(renamed_orig_id)},
        headers=auth_headers,
    )
    assert resp.status_code == 204, resp.text

    session.expire_all()
    assert await session.get(Category, duplicate_id) is None
    kept = await session.get(Category, renamed_orig_id)
    assert kept is not None and kept.source_key == "food"
    moved_txn_dup = await session.get(Transaction, txn_dup_id)
    moved_txn_orig = await session.get(Transaction, txn_orig_id)
    moved_budget = await session.get(Budget, budget_dup_id)
    moved_recurring = await session.get(RecurringTransaction, recurring_dup_id)
    moved_rule = await session.get(Rule, rule_dup_id)
    assert moved_txn_dup is not None and moved_txn_dup.category_id == renamed_orig_id
    assert moved_txn_orig is not None and moved_txn_orig.category_id == renamed_orig_id
    assert moved_budget is not None and moved_budget.category_id == renamed_orig_id
    assert moved_recurring is not None and moved_recurring.category_id == renamed_orig_id
    assert moved_rule is not None and moved_rule.actions == [{"op": "set_category", "value": str(renamed_orig_id)}]

    # Installing another pack (US) now reuses "Fast Food" for `food` instead of recreating "Food".
    us_install = await client.post(
        "/api/rules/packs/US/install",
        params={"create_missing_categories": "true"},
        headers=auth_headers,
    )
    assert us_install.status_code == 200, us_install.text
    food_rows = (
        await session.execute(
            select(Category).where(
                Category.workspace_id == workspace_id,
                Category.source_key == "food",
            )
        )
    ).scalars().all()
    assert [c.id for c in food_rows] == [renamed_orig_id]

    # Merging a default system category into a custom category does NOT stamp `source_key` onto the custom category.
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
async def test_migration_142_backfills_system_categories_and_groups_idempotently(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    migration = _load_migration_142()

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
