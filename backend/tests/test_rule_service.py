import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.category import Category
from app.models.payee import Payee
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.rule import (
    RuleAction,
    RuleCondition,
    RuleConditionGroup,
    RuleCreate,
    RuleExportItem,
    RuleExportPayload,
    RuleUpdate,
)
from app.schemas.transaction import TransactionUpdate
from app.services.rule_service import (
    DuplicateRuleError,
    apply_all_rules,
    apply_rules_to_transaction,
    apply_single_rule,
    create_default_rules,
    create_rule,
    delete_rule,
    export_rules,
    get_rule,
    get_rules,
    import_rules,
    preview_rule,
    preview_rules_for_transaction,
    update_rule,
)
from app.services.transaction_service import update_transaction
from app.services.category_service import create_default_categories
from app.services.rule_packs import built_in_packs, install_rule_pack, list_rule_packs


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_rule(session: AsyncSession, test_user, test_workspace, test_categories):
    data = RuleCreate(
        name="My Rule",
        conditions_op="or",
        conditions=[RuleCondition(field="description", op="contains", value="UBER")],
        actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
        priority=10,
    )
    rule = await create_rule(session, test_workspace.id, test_user.id, data)

    assert rule.id is not None
    assert rule.name == "My Rule"
    assert rule.conditions_op == "or"
    assert len(rule.conditions) == 1
    assert len(rule.actions) == 1
    assert rule.is_active is True


@pytest.mark.asyncio
async def test_get_rules(session: AsyncSession, test_user, test_workspace, test_categories):
    for name in ["Rule A", "Rule B"]:
        await create_rule(
            session,
            test_workspace.id, test_user.id,
            RuleCreate(
                name=name,
                conditions=[RuleCondition(field="description", op="contains", value="X")],
                actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
            ),
        )

    rules = await get_rules(session, test_workspace.id)
    assert len(rules) >= 2
    names = {r.name for r in rules}
    assert "Rule A" in names
    assert "Rule B" in names


@pytest.mark.asyncio
async def test_get_rule_by_id(session: AsyncSession, test_user, test_workspace, test_categories):
    created = await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="Lookup Rule",
            conditions=[RuleCondition(field="description", op="contains", value="X")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
        ),
    )
    fetched = await get_rule(session, created.id, test_workspace.id)
    assert fetched is not None
    assert fetched.id == created.id


@pytest.mark.asyncio
async def test_get_rule_not_found(session: AsyncSession, test_user, test_workspace):
    result = await get_rule(session, uuid.uuid4(), test_workspace.id)
    assert result is None


@pytest.mark.asyncio
async def test_update_rule(session: AsyncSession, test_user, test_workspace, test_categories):
    rule = await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="Original",
            conditions=[RuleCondition(field="description", op="contains", value="OLD")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
            priority=5,
        ),
    )
    updated = await update_rule(
        session,
        rule.id,
        test_workspace.id,
        RuleUpdate(name="Updated", priority=20),
    )
    assert updated is not None
    assert updated.name == "Updated"
    assert updated.priority == 20


@pytest.mark.asyncio
async def test_update_rule_not_found(session: AsyncSession, test_user, test_workspace):
    result = await update_rule(
        session,
        uuid.uuid4(),
        test_workspace.id,
        RuleUpdate(name="Nope"),
    )
    assert result is None


@pytest.mark.asyncio
async def test_delete_rule(session: AsyncSession, test_user, test_workspace, test_categories):
    rule = await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="ToDelete",
            conditions=[RuleCondition(field="description", op="contains", value="X")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
        ),
    )
    assert await delete_rule(session, rule.id, test_workspace.id) is True
    assert await get_rule(session, rule.id, test_workspace.id) is None


@pytest.mark.asyncio
async def test_delete_rule_not_found(session: AsyncSession, test_user, test_workspace):
    assert await delete_rule(session, uuid.uuid4(), test_workspace.id) is False


# ---------------------------------------------------------------------------
# DuplicateRuleError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_duplicate_rule_raises(session: AsyncSession, test_user, test_workspace, test_categories):
    data = RuleCreate(
        name="Unique Name",
        conditions=[RuleCondition(field="description", op="contains", value="X")],
        actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
    )
    await create_rule(session, test_workspace.id, test_user.id, data)

    with pytest.raises(DuplicateRuleError):
        await create_rule(session, test_workspace.id, test_user.id, data)


@pytest.mark.asyncio
async def test_update_rule_duplicate_name_raises(session: AsyncSession, test_user, test_workspace, test_categories):
    rule_a = await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="Name A",
            conditions=[RuleCondition(field="description", op="contains", value="X")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
        ),
    )
    await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="Name B",
            conditions=[RuleCondition(field="description", op="contains", value="Y")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
        ),
    )

    with pytest.raises(DuplicateRuleError):
        await update_rule(
            session,
            rule_a.id,
            test_workspace.id,
            RuleUpdate(name="Name B"),
        )


@pytest.mark.asyncio
async def test_create_rule_rejects_unknown_action(session: AsyncSession, test_user, test_workspace):
    with pytest.raises(ValueError, match="Invalid action: unsupported op 'explode'"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Bad Action",
                conditions=[RuleCondition(field="description", op="contains", value="X")],
                actions=[RuleAction(op="explode", value="nope")],
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "op", "expected"),
    [
        (
            "amount",
            "less_than_or_equal",
            "Invalid condition: unsupported op 'less_than_or_equal' for field 'amount'",
        ),
        ("amount", ">", "Invalid condition: unsupported op '>' for field 'amount'"),
        ("foo", "equals", "Invalid condition: unsupported field 'foo'"),
    ],
)
async def test_create_rule_names_the_rejected_condition(
    session: AsyncSession, test_user, test_workspace, field, op, expected
):
    with pytest.raises(ValueError, match=expected):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Bad condition",
                conditions=[RuleCondition(field=field, op=op, value=0)],
                actions=[RuleAction(op="ignore", value=True)],
            ),
        )


@pytest.mark.asyncio
async def test_create_rule_rejects_category_outside_workspace(
    session: AsyncSession, test_user, test_workspace
):
    with pytest.raises(ValueError, match="Category not found"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Wrong Category",
                conditions=[RuleCondition(field="description", op="contains", value="X")],
                actions=[RuleAction(op="set_category", value=str(uuid.uuid4()))],
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("pattern", ["foo|", "a*", "^$"])
async def test_create_rule_rejects_empty_matching_regex(
    session: AsyncSession, test_user, test_workspace, pattern
):
    name = f"Unsafe regex {pattern}"
    error = None
    try:
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name=name,
                conditions=[
                    RuleCondition(field="description", op="regex", value=pattern)
                ],
                actions=[RuleAction(op="append_notes", value="#unsafe")],
            ),
        )
    except ValueError as exc:
        error = str(exc)

    persisted = {rule.name for rule in await get_rules(session, test_workspace.id)}
    assert (error, name in persisted) == (
        "Regular expression must not match an empty string",
        False,
    )


@pytest.mark.asyncio
async def test_create_rule_rejects_malformed_regex(
    session: AsyncSession, test_user, test_workspace
):
    name = "Malformed regex"
    error = None
    try:
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name=name,
                conditions=[RuleCondition(field="description", op="regex", value="[")],
                actions=[RuleAction(op="append_notes", value="#malformed")],
            ),
        )
    except ValueError as exc:
        error = str(exc)

    persisted = {rule.name for rule in await get_rules(session, test_workspace.id)}
    assert (error, name in persisted) == ("Invalid regular expression", False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pattern",
    ["foo|bar", "^NETFLIX", "PIX.*RECEBIDO", r"\bFOO\b", "foo.*", ".+", "^.+$"],
)
async def test_create_rule_accepts_safe_regex(
    session: AsyncSession, test_user, test_workspace, pattern
):
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name=f"Safe regex {pattern}",
            conditions=[RuleCondition(field="description", op="regex", value=pattern)],
            actions=[RuleAction(op="append_notes", value="#safe")],
        ),
    )



@pytest.mark.asyncio
async def test_create_rule_rejects_empty_matching_regex_in_condition_group(
    session: AsyncSession, test_user, test_workspace
):
    name = "Unsafe grouped regex"
    error = None
    try:
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name=name,
                conditions_op="or",
                conditions=[
                    RuleCondition(
                        field="description", op="contains", value="SAFE"
                    ),
                    RuleConditionGroup(
                        op="or",
                        conditions=[
                            RuleCondition(
                                field="description", op="regex", value="foo|"
                            ),
                            RuleCondition(
                                field="description", op="contains", value="OTHER"
                            ),
                        ],
                    ),
                ],
                actions=[RuleAction(op="append_notes", value="#grouped")],
            ),
        )
    except ValueError as exc:
        error = str(exc)

    persisted = {rule.name for rule in await get_rules(session, test_workspace.id)}
    assert (error, name in persisted) == (
        "Regular expression must not match an empty string",
        False,
    )


@pytest.mark.asyncio
async def test_update_rule_rejects_payee_outside_workspace(
    session: AsyncSession, test_user, test_workspace
):
    payee = Payee(user_id=test_user.id, workspace_id=uuid.uuid4(), name="Foreign")
    session.add(payee)
    await session.commit()

    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Safe",
            conditions=[RuleCondition(field="description", op="contains", value="X")],
            actions=[RuleAction(op="append_notes", value="#safe")],
        ),
    )

    with pytest.raises(ValueError, match="Payee not found"):
        await update_rule(
            session,
            rule.id,
            test_workspace.id,
            RuleUpdate(actions=[RuleAction(op="set_payee", value=str(payee.id))]),
        )


@pytest.mark.asyncio
async def test_import_rules_skips_invalid_rules(
    session: AsyncSession, test_user, test_workspace
):
    category = Category(
        user_id=test_user.id,
        workspace_id=uuid.uuid4(),
        name="Foreign",
        icon="x",
        color="#000000",
    )
    session.add(category)
    await session.commit()

    payload = RuleExportPayload(
        rules=[
            RuleExportItem(
                name="Foreign category",
                conditions=[RuleCondition(field="description", op="contains", value="X")],
                actions=[RuleAction(op="set_category", value=str(category.id))],
            ),
            RuleExportItem(
                name="Invalid condition",
                conditions=[RuleCondition(field="description", op="invalid", value="X")],
                actions=[RuleAction(op="append_notes", value="#bad")],
            ),
            RuleExportItem(
                name="Valid",
                conditions=[RuleCondition(field="description", op="contains", value="X")],
                actions=[RuleAction(op="append_notes", value="#valid")],
            ),
        ]
    )

    result = await import_rules(
        session, test_workspace.id, test_user.id, payload, overwrite=True
    )

    assert result.imported == 1
    assert result.skipped == 2



@pytest.mark.asyncio
async def test_import_rules_skips_unsafe_and_malformed_regexes(
    session: AsyncSession, test_user, test_workspace
):
    payload = RuleExportPayload(
        rules=[
            RuleExportItem(
                name="Unsafe regex import",
                conditions=[
                    RuleCondition(field="description", op="regex", value="foo|")
                ],
                actions=[RuleAction(op="append_notes", value="#unsafe")],
            ),
            RuleExportItem(
                name="Malformed regex import",
                conditions=[RuleCondition(field="description", op="regex", value="[")],
                actions=[RuleAction(op="append_notes", value="#malformed")],
            ),
            RuleExportItem(
                name="Safe regex import",
                conditions=[
                    RuleCondition(field="description", op="regex", value="foo|bar")
                ],
                actions=[RuleAction(op="append_notes", value="#safe")],
            ),
        ]
    )

    result = await import_rules(
        session, test_workspace.id, test_user.id, payload, overwrite=True
    )
    persisted = {
        rule.name: rule.conditions[0]["value"]
        for rule in await get_rules(session, test_workspace.id)
    }

    assert (
        result.imported,
        result.skipped,
        persisted,
    ) == (
        1,
        2,
        {"Safe regex import": "foo|bar"},
    )

@pytest.mark.asyncio
async def test_set_description_validation_and_export_compatibility(
    session: AsyncSession, test_user, test_workspace
):
    condition = RuleCondition(field="payee", op="contains", value="IFOOD.COM")

    with pytest.raises(ValueError, match="blank"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Blank description",
                conditions=[condition],
                actions=[RuleAction(op="set_description", value="   ")],
            ),
        )

    with pytest.raises(ValueError, match="500"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Long description",
                conditions=[condition],
                actions=[RuleAction(op="set_description", value="x" * 501)],
            ),
        )

    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Normalize iFood",
            conditions=[condition],
            actions=[RuleAction(op="set_description", value="iFood")],
        ),
    )
    payload = await export_rules(session, test_workspace.id)
    assert payload.version == 1
    exported = next(item for item in payload.rules if item.name == rule.name)
    # The list can hold groups now, so narrow before reading a leaf's field.
    exported_condition = exported.conditions[0]
    assert isinstance(exported_condition, RuleCondition)
    assert exported_condition.field == "payee"
    assert exported.actions[0].op == "set_description"
# ---------------------------------------------------------------------------
# apply_rules_to_transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_rules_to_transaction(session: AsyncSession, test_user, test_workspace, test_categories):
    # Create a rule matching UBER
    await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="UBER Rule",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="starts_with", value="UBER")],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
            priority=10,
        ),
    )

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="RuleAcc",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="UBER TRIP",
        amount=Decimal("25.50"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    await apply_rules_to_transaction(session, test_user.id, txn)

    assert txn.category_id == test_categories[1].id


@pytest.mark.asyncio
async def test_apply_rules_no_match(session: AsyncSession, test_user, test_workspace, test_categories):
    await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="IFOOD Only",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="starts_with", value="IFOOD")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
        ),
    )

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="NoMatch",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="RANDOM MERCHANT",
        amount=Decimal("10"),
        date=date(2025, 3, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    await apply_rules_to_transaction(session, test_user.id, txn)
    assert txn.category_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", ["to_transaction", "single_rule", "all_rules"])
async def test_apply_rules_skips_a_payee_deleted_after_the_rule_was_saved(
    session: AsyncSession, test_user, test_workspace, apply,
):
    """The rule keeps the deleted payee's id. Writing it would fail the
    flush, so the payee action is dropped and the rest of the rule still
    runs (#1018)."""
    from app.services.payee_service import delete_payee

    payee = Payee(user_id=test_user.id, name="Gone")
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, name="StaleAcc",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add_all([payee, account])
    await session.commit()
    rule = await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="Stale payee",
            conditions=[RuleCondition(field="description", op="contains", value="UBER")],
            actions=[
                RuleAction(op="set_payee", value=str(payee.id)),
                RuleAction(op="append_notes", value="#ride"),
            ],
            apply_to_existing=False,
        ),
    )
    assert await delete_payee(session, payee.id, test_workspace.id) is True

    txn = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        description="UBER TRIP", amount=Decimal("25.50"), date=date(2025, 3, 1),
        type="debit", source="manual", created_at=datetime.now(timezone.utc),
    )
    session.add(txn)
    await session.commit()

    if apply == "to_transaction":
        await apply_rules_to_transaction(session, test_user.id, txn)
    elif apply == "single_rule":
        await apply_single_rule(session, test_workspace.id, rule)
    else:
        await apply_all_rules(session, test_workspace.id)

    assert txn.payee_id is None
    assert txn.notes == "#ride"


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", ["to_transaction", "single_rule", "all_rules", "preview"])
@pytest.mark.parametrize("source", ["transfer", "sync"])
async def test_rules_never_ignore_a_transfer_leg_but_still_categorize_it(
    session: AsyncSession, test_user, test_workspace, test_account, test_categories,
    apply, source,
):
    """Ignoring one leg of a transfer, directly or through an ignored
    category, takes it out of its account's balance while the other leg stays
    (#1276). Rules skip those two actions on any paired row and keep the rest."""
    ignored_category, safe_category = test_categories[:2]
    ignored_category.is_ignored = True
    await session.commit()

    unsafe_rule = await create_rule(
        session, test_workspace.id, test_user.id,
        RuleCreate(
            name="Hide card payments",
            conditions=[RuleCondition(field="description", op="contains", value="CARD PAYMENT")],
            actions=[
                RuleAction(op="ignore", value=True),
                RuleAction(op="set_category", value=str(ignored_category.id)),
                RuleAction(op="append_notes", value="#card"),
            ],
            priority=10,
            apply_to_existing=False,
        ),
    )
    safe_rule = await create_rule(
        session, test_workspace.id, test_user.id,
        RuleCreate(
            name="Categorize card payments",
            conditions=[RuleCondition(field="description", op="contains", value="CARD PAYMENT")],
            actions=[RuleAction(op="set_category", value=str(safe_category.id))],
            priority=20,
            apply_to_existing=False,
        ),
    )
    leg, ordinary = [
        Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=test_account.id, description="CARD PAYMENT",
            amount=Decimal("25.50"), date=date(2025, 3, 1), type="debit",
            source=source if paired else "manual",
            transfer_pair_id=uuid.uuid4() if paired else None, is_ignored=False,
        )
        for paired in (True, False)
    ]
    session.add_all([leg, ordinary])
    await session.commit()

    if apply == "to_transaction":
        for txn in (leg, ordinary):
            await apply_rules_to_transaction(session, test_user.id, txn)
    elif apply == "single_rule":
        await apply_single_rule(session, test_workspace.id, unsafe_rule)
        await apply_single_rule(session, test_workspace.id, safe_rule)
    elif apply == "all_rules":
        await apply_all_rules(session, test_workspace.id)
    else:
        leg, ordinary = [
            await preview_rules_for_transaction(session, test_user.id, txn)
            for txn in (leg, ordinary)
        ]

    assert leg.is_ignored is False
    assert leg.category_id == safe_category.id
    assert ordinary.is_ignored is True
    assert ordinary.category_id == ignored_category.id
    assert leg.notes == ordinary.notes == "#card"


# ---------------------------------------------------------------------------
# apply_all_rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_all_rules(session: AsyncSession, test_user, test_workspace, test_categories):
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="AllRules",
        type="checking",
        balance=Decimal("5000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    # Create transactions
    txn1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="UBER RIDE",
        amount=Decimal("30"),
        date=date(2025, 3, 5),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    txn2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="IFOOD RESTAURANTE",
        amount=Decimal("45"),
        date=date(2025, 3, 6),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn1, txn2])
    await session.commit()

    # Create rules
    await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="UBER apply-all",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="starts_with", value="UBER")],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
            priority=10,
        ),
    )
    await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="IFOOD apply-all",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="starts_with", value="IFOOD")],
            actions=[RuleAction(op="set_category", value=str(test_categories[0].id))],
            priority=10,
        ),
    )

    count = await apply_all_rules(session, test_workspace.id)
    assert count >= 2

    await session.refresh(txn1)
    await session.refresh(txn2)
    assert txn1.category_id == test_categories[1].id  # transport
    assert txn2.category_id == test_categories[0].id  # food


@pytest.mark.asyncio
async def test_apply_all_rules_replaces_edited_normalization_idempotently(
    session: AsyncSession, test_user, test_workspace
):
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Normalization",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="D01-123 AMZNPrime DE changing-token",
        amount=Decimal("19.90"),
        date=date(2026, 1, 10),
        type="debit",
        source="sync",
    )
    session.add(transaction)
    await session.commit()
    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Editable normalization",
            conditions=[
                RuleCondition(
                    field="description", op="contains", value="AMZNPrime DE"
                )
            ],
            actions=[
                RuleAction(op="set_description", value="Amazon Prime"),
                RuleAction(op="append_notes", value="#subscription"),
            ],
            apply_to_existing=False,
        ),
    )

    assert await apply_all_rules(session, test_workspace.id) == 1
    await session.refresh(transaction)
    assert transaction.description == "Amazon Prime"
    assert transaction.original_description == "D01-123 AMZNPrime DE changing-token"
    assert transaction.description_is_rule_managed is True
    assert transaction.notes == "#subscription"

    await update_rule(
        session,
        rule.id,
        test_workspace.id,
        RuleUpdate(
            actions=[
                RuleAction(op="set_description", value="Prime"),
                RuleAction(op="append_notes", value="#subscription"),
            ]
        ),
    )
    assert await apply_all_rules(session, test_workspace.id) == 1
    await session.refresh(transaction)
    assert transaction.description == "Prime"
    assert transaction.original_description == "D01-123 AMZNPrime DE changing-token"
    assert transaction.description_is_rule_managed is True
    assert transaction.notes == "#subscription"
    await apply_all_rules(session, test_workspace.id)
    await session.refresh(transaction)
    assert transaction.description == "Prime"
    assert transaction.original_description == "D01-123 AMZNPrime DE changing-token"
    assert transaction.description_is_rule_managed is True
    assert transaction.notes == "#subscription"

    assert await delete_rule(
        session, rule.id, test_workspace.id
    ) is True
    assert await apply_all_rules(session, test_workspace.id) == 1
    await session.refresh(transaction)
    assert transaction.description == "D01-123 AMZNPrime DE changing-token"
    assert transaction.original_description == "D01-123 AMZNPrime DE changing-token"
    assert transaction.description_is_rule_managed is False


@pytest.mark.asyncio
async def test_apply_all_rules_preserves_manually_edited_import_description(
    session: AsyncSession, test_user, test_workspace
):
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Imported",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="BANK RAW DESCRIPTION",
        original_description="BANK RAW DESCRIPTION",
        amount=Decimal("12.34"),
        date=date(2026, 1, 11),
        type="debit",
        source="csv",
        payee="IFOOD.COM RESTAURANTES",
    )
    session.add(transaction)
    await session.commit()

    updated = await update_transaction(
        session,
        transaction.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Manually edited merchant"),
    )
    assert updated is not None
    assert updated.description_is_rule_managed is False

    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Stable payee normalization",
            conditions=[
                RuleCondition(field="payee", op="contains", value="IFOOD.COM")
            ],
            actions=[
                RuleAction(op="set_description", value="iFood"),
                RuleAction(op="append_notes", value="#delivery"),
            ],
            apply_to_existing=False,
        ),
    )

    assert await apply_all_rules(session, test_workspace.id) == 1
    await session.refresh(transaction)
    assert transaction.description == "Manually edited merchant"
    assert transaction.original_description == "BANK RAW DESCRIPTION"
    assert transaction.description_is_rule_managed is False
    assert transaction.notes == "#delivery"


@pytest.mark.asyncio
async def test_apply_all_rules_preserves_edited_legacy_synced_description(
    session: AsyncSession, test_user, test_workspace
):
    """A synced row from before original_description existed keeps its edit.

    The edit backfills the bank text, which is what lets the rules tell the
    user's wording apart from the provider's.
    """
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Synced",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="PAG*LOJA 123",
        original_description=None,
        amount=Decimal("80.00"),
        date=date(2026, 1, 12),
        type="debit",
        source="sync",
        payee="LOJA EXEMPLO",
    )
    session.add(transaction)
    await session.commit()

    updated = await update_transaction(
        session,
        transaction.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Birthday gift"),
    )
    assert updated is not None
    assert updated.original_description == "PAG*LOJA 123"

    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Loja normalization",
            conditions=[
                RuleCondition(field="payee", op="contains", value="LOJA EXEMPLO")
            ],
            actions=[
                RuleAction(op="set_description", value="Loja Exemplo"),
                RuleAction(op="append_notes", value="#shopping"),
            ],
            apply_to_existing=False,
        ),
    )

    assert await apply_all_rules(session, test_workspace.id) == 1
    await session.refresh(transaction)
    assert transaction.description == "Birthday gift"
    assert transaction.original_description == "PAG*LOJA 123"
    assert transaction.description_is_rule_managed is False
    assert transaction.notes == "#shopping"


@pytest.mark.asyncio
async def test_apply_single_rule_preserves_manually_edited_import_description(
    session: AsyncSession, test_user, test_workspace
):
    """Re-saving a normalization rule must not undo the user's own wording.

    `apply_all_rules` already protects a hand-edited description; the same must
    hold for the far more common path of editing one rule and re-applying it.
    """
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Imported",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="D01-123 AMZNPrime DE changing-token",
        original_description="D01-123 AMZNPrime DE changing-token",
        amount=Decimal("19.90"),
        date=date(2026, 1, 10),
        type="debit",
        source="csv",
    )
    session.add(transaction)
    await session.commit()

    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Amazon Prime normalization",
            conditions=[
                RuleCondition(field="description", op="contains", value="AMZNPrime")
            ],
            actions=[
                RuleAction(op="set_description", value="Amazon Prime"),
                RuleAction(op="append_notes", value="#subscription"),
            ],
            apply_to_existing=False,
        ),
    )

    assert await apply_single_rule(session, test_workspace.id, rule) == 1
    await session.refresh(transaction)
    assert transaction.description == "Amazon Prime"
    assert transaction.description_is_rule_managed is True

    updated = await update_transaction(
        session,
        transaction.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Amazon Prime (family)"),
    )
    assert updated is not None
    assert updated.description_is_rule_managed is False

    # Clear the notes so the re-application has something left to do: the rule
    # must still match and still run its other actions, and only the typed
    # description is off limits.
    transaction.notes = None
    await session.commit()

    assert await apply_single_rule(session, test_workspace.id, rule) == 1
    await session.refresh(transaction)
    assert transaction.description == "Amazon Prime (family)"
    assert transaction.original_description == "D01-123 AMZNPrime DE changing-token"
    assert transaction.description_is_rule_managed is False
    assert transaction.notes == "#subscription"


@pytest.mark.asyncio
async def test_apply_single_rule_prefers_current_description_then_falls_back_to_original(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Rule chain",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="D01-123 AMZNPrime DE changing-token",
        amount=Decimal("19.90"),
        date=date(2026, 1, 10),
        type="debit",
        source="sync",
    )
    session.add(transaction)
    await session.commit()

    normalizer = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Normalize Amazon",
            conditions=[
                RuleCondition(
                    field="description", op="contains", value="AMZNPrime DE"
                )
            ],
            actions=[
                RuleAction(op="set_description", value="Amazon Prime")
            ],
            apply_to_existing=False,
            priority=10,
        ),
    )
    assert await apply_single_rule(
        session, test_workspace.id, normalizer
    ) == 1
    assert transaction.description == "Amazon Prime"
    assert (
        transaction.original_description
        == "D01-123 AMZNPrime DE changing-token"
    )

    dependent = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Categorize normalized Amazon",
            conditions=[
                RuleCondition(
                    field="description", op="equals", value="Amazon Prime"
                )
            ],
            actions=[
                RuleAction(
                    op="set_category", value=str(test_categories[0].id)
                )
            ],
            apply_to_existing=False,
            priority=20,
        ),
    )
    assert await apply_single_rule(
        session, test_workspace.id, dependent
    ) == 1
    assert transaction.category_id == test_categories[0].id
    assert await apply_single_rule(
        session, test_workspace.id, dependent
    ) == 0
    negative = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Current-state negative match",
            conditions=[
                RuleCondition(
                    field="description",
                    op="not_contains",
                    value="AMZNPrime DE",
                )
            ],
            actions=[RuleAction(op="append_notes", value="#normalized")],
            apply_to_existing=False,
            priority=30,
        ),
    )
    assert await apply_single_rule(
        session, test_workspace.id, negative
    ) == 1
    assert transaction.notes == "#normalized"
    assert await apply_single_rule(
        session, test_workspace.id, negative
    ) == 0

    normalizer = await update_rule(
        session,
        normalizer.id,
        test_workspace.id,
        RuleUpdate(
            actions=[
                RuleAction(op="set_description", value="Prime"),
                RuleAction(
                    op="set_category", value=str(test_categories[1].id)
                ),
            ]
        ),
    )
    assert normalizer is not None
    assert await apply_single_rule(
        session, test_workspace.id, normalizer
    ) == 1
    assert transaction.description == "Prime"
    assert (
        transaction.original_description
        == "D01-123 AMZNPrime DE changing-token"
    )
    assert transaction.category_id == test_categories[0].id
    assert await apply_single_rule(
        session, test_workspace.id, normalizer
    ) == 0
    assert transaction.category_id == test_categories[0].id


@pytest.mark.asyncio
async def test_apply_all_rules_preserves_manual_categories(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    """Manually categorized transactions that don't match any rule must keep their category."""
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="ManualCat",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    manual_cat = test_categories[0]
    rule_cat = test_categories[1]

    # txn_manual: manually categorized, does NOT match any rule
    txn_manual = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="PADARIA DO JOAO",
        amount=Decimal("15"),
        date=date(2025, 4, 1),
        type="debit",
        source="manual",
        category_id=manual_cat.id,
        notes="my manual note",
        created_at=datetime.now(timezone.utc),
    )
    # txn_rule: uncategorized, matches a rule
    txn_rule = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="UBER TRIP",
        amount=Decimal("25"),
        date=date(2025, 4, 2),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    # txn_uncategorized: no category, no rule match — should stay uncategorized
    txn_uncategorized = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="RANDOM STORE",
        amount=Decimal("50"),
        date=date(2025, 4, 3),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([txn_manual, txn_rule, txn_uncategorized])
    await session.commit()

    # Only one rule: matches UBER
    await create_rule(
        session,
        test_workspace.id, test_user.id,
        RuleCreate(
            name="UBER preserve-test",
            conditions_op="or",
            conditions=[RuleCondition(field="description", op="starts_with", value="UBER")],
            actions=[RuleAction(op="set_category", value=str(rule_cat.id))],
            priority=10,
        ),
    )

    count = await apply_all_rules(session, test_workspace.id)

    await session.refresh(txn_manual)
    await session.refresh(txn_rule)
    await session.refresh(txn_uncategorized)

    # Manual category and notes must be preserved
    assert txn_manual.category_id == manual_cat.id
    assert txn_manual.notes == "my manual note"

    # Rule-matched transaction gets categorized
    assert txn_rule.category_id == rule_cat.id

    # Unmatched, uncategorized transaction stays uncategorized
    assert txn_uncategorized.category_id is None

    # Only 1 transaction was affected by rules
    assert count == 1


# ---------------------------------------------------------------------------
# create_default_rules / install_rule_pack / get_installed_packs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_default_rules(session: AsyncSession, test_user, test_workspace):
    # Need default categories first so rule templates can resolve
    await create_default_categories(session, test_user.id, lang="pt-BR")

    rules = await create_default_rules(session, test_user.id, lang="pt-BR")
    assert len(rules) >= 3  # at least Streaming, Uber, Amazon, etc.

    names = {r.name for r in rules}
    assert "Uber" in names
    assert "Amazon" in names


@pytest.mark.asyncio
async def test_install_rule_pack_br(session: AsyncSession, test_user, test_workspace):
    await create_default_categories(session, test_user.id, lang="pt-BR")

    result = await install_rule_pack(session, test_workspace.id, test_user.id, "BR", lang="pt-BR")
    assert len(result.rules) > 0
    assert result.unresolved == 0

    names = {r.name for r in result.rules}
    assert "iFood / Rappi" in names


@pytest.mark.asyncio
async def test_install_rule_pack_skips_duplicates(session: AsyncSession, test_user, test_workspace):
    await create_default_categories(session, test_user.id, lang="pt-BR")

    first = await install_rule_pack(session, test_workspace.id, test_user.id, "BR", lang="pt-BR")
    second = await install_rule_pack(session, test_workspace.id, test_user.id, "BR", lang="pt-BR")

    assert len(first.rules) > 0
    # All rules already installed — distinct from "couldn't install" because
    # nothing was unresolvable.
    assert len(second.rules) == 0
    assert second.unresolved == 0


@pytest.mark.asyncio
async def test_install_rule_pack_works_across_languages(session: AsyncSession, test_user, test_workspace):
    # Regression for #154: user registers in English, switches UI to pt-BR,
    # then installs the BR pack. Categories ("Transport") and template
    # language ("pt-BR" → "Transporte") would mismatch — install should
    # still resolve the category by internal key.
    await create_default_categories(session, test_user.id, lang="en")

    result = await install_rule_pack(session, test_workspace.id, test_user.id, "BR", lang="pt-BR")

    # Every BR rule's set_category action should have resolved to a real
    # English category UUID, so the pack installs in full.
    assert len(result.rules) == len(built_in_packs()["BR"].rules)
    assert result.unresolved == 0


@pytest.mark.asyncio
async def test_install_rule_pack_reports_unresolved_when_categories_missing(
    session: AsyncSession, test_user, test_workspace
):
    # User in a degenerate state with no default categories — every pack
    # rule's set_category target is missing, so the install can't actually
    # write any rules. The result must surface this so the frontend can
    # tell the user "missing categories" instead of the misleading
    # "pack already installed" toast.
    result = await install_rule_pack(session, test_workspace.id, test_user.id, "BR", lang="pt-BR")

    assert len(result.rules) == 0
    assert result.unresolved == len(built_in_packs()["BR"].rules)


@pytest.mark.asyncio
async def test_install_rule_pack_creates_missing_categories_when_opted_in(
    session: AsyncSession, test_user, test_workspace
):
    # Same degenerate user, but they tick the "create missing categories"
    # checkbox in the modal. Pack must seed the categories it needs and
    # then install the full rule set.
    result = await install_rule_pack(
        session,
        test_workspace.id,
        test_user.id,
        "BR",
        lang="pt-BR",
        create_missing_categories=True,
    )

    assert len(result.rules) == len(built_in_packs()["BR"].rules)
    assert result.unresolved == 0
    assert result.categories_created > 0


@pytest.mark.asyncio
async def test_install_rule_pack_unknown_returns_empty(session: AsyncSession, test_user, test_workspace):
    result = await install_rule_pack(session, test_workspace.id, test_user.id, "ZZ")
    assert result.rules == []
    assert result.unresolved == 0


@pytest.mark.asyncio
async def test_list_rule_packs_reports_installed(session: AsyncSession, test_user, test_workspace):
    workspace_id = test_workspace.id
    await create_default_categories(session, test_user.id, lang="pt-BR")

    def installed(statuses):
        return next(s.installed for s in statuses if s.pack.code == "BR")

    assert installed(await list_rule_packs(session, workspace_id)) is False
    await install_rule_pack(session, workspace_id, test_user.id, "BR", lang="pt-BR")
    assert installed(await list_rule_packs(session, workspace_id)) is True


# ---------------------------------------------------------------------------
# Status condition
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["equals", "not_equals"])
@pytest.mark.parametrize("value", ["pending", "posted"])
async def test_create_rule_accepts_status_condition(
    session: AsyncSession, test_user, test_workspace, op, value
):
    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name=f"Status {op} {value}",
            conditions=[RuleCondition(field="status", op=op, value=value)],
            actions=[RuleAction(op="ignore", value=True)],
        ),
    )
    assert rule.conditions == [{"field": "status", "op": op, "value": value}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("contains", "pending", "Invalid condition: unsupported op 'contains' for field 'status'"),
        ("regex", "pend", "Invalid condition: unsupported op 'regex' for field 'status'"),
        ("gt", "pending", "Invalid condition: unsupported op 'gt' for field 'status'"),
        ("equals", "reserved", "Invalid condition: unsupported status value 'reserved'"),
    ],
)
async def test_create_rule_rejects_invalid_status_condition(
    session: AsyncSession, test_user, test_workspace, op, value, expected
):
    with pytest.raises(ValueError, match=expected):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Bad status",
                conditions=[RuleCondition(field="status", op=op, value=value)],
                actions=[RuleAction(op="ignore", value=True)],
            ),
        )


@pytest.mark.asyncio
async def test_status_rule_applies_to_pending_transaction_only(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Pending card holds",
            conditions=[RuleCondition(field="status", op="equals", value="pending")],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
        ),
    )

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="StatusAcc",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    pending, posted = (
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=account.id,
            description="CARD PURCHASE",
            amount=Decimal("12.00"),
            date=date(2025, 3, 1),
            type="debit",
            source="manual",
            status=status,
            created_at=datetime.now(timezone.utc),
        )
        for status in ("pending", "posted")
    )
    session.add_all([pending, posted])
    await session.commit()

    await apply_rules_to_transaction(session, test_user.id, pending)
    await apply_rules_to_transaction(session, test_user.id, posted)

    assert (pending.category_id, posted.category_id) == (test_categories[1].id, None)


@pytest.mark.asyncio
async def test_provider_category_rule_applies_to_raw_data_category(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Provider category",
            conditions=[
                RuleCondition(
                    field="provider_category", op="equals", value="Eating out"
                )
            ],
            actions=[RuleAction(op="set_category", value=str(test_categories[1].id))],
        ),
    )

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="ProviderCategoryAcc",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    transaction = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=account.id,
        description="RESTAURANT",
        amount=Decimal("45.00"),
        date=date(2025, 3, 1),
        type="debit",
        source="sync",
        raw_data={"category": "Eating out"},
        created_at=datetime.now(timezone.utc),
    )
    session.add(transaction)
    await session.commit()

    await apply_rules_to_transaction(session, test_user.id, transaction)

    assert transaction.category_id == test_categories[1].id


@pytest.mark.asyncio
async def test_preview_rule_matches_provider_category(
    session: AsyncSession, test_user, test_workspace
):
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="ProviderCategoryPreviewAcc",
        type="checking",
        balance=Decimal("1000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()

    transaction = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="RESTAURANT",
        amount=Decimal("45.00"),
        date=date(2025, 3, 1),
        type="debit",
        source="sync",
        raw_data={"category": "Provider Preview Probe"},
        created_at=datetime.now(timezone.utc),
    )
    session.add(transaction)
    await session.commit()
    transaction_id = transaction.id
    workspace_id = test_workspace.id
    # The preview request runs in its own session; expire so load_only must
    # fetch raw_data for real instead of reusing this identity-mapped row.
    session.expire_all()

    preview = await preview_rule(
        session,
        workspace_id,
        "and",
        [
            {
                "field": "provider_category",
                "op": "equals",
                "value": "Provider Preview Probe",
            }
        ],
        [],
    )

    assert preview.matched == 1
    assert preview.sample[0].id == transaction_id


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["gt", "gte", "lt", "lte"])
async def test_create_rule_rejects_numeric_op_on_provider_category(
    session: AsyncSession, test_user, test_workspace, op
):
    with pytest.raises(
        ValueError,
        match=f"unsupported op '{op}' for field 'provider_category'",
    ):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name=f"Provider category {op}",
                conditions=[RuleCondition(field="provider_category", op=op, value=0)],
                actions=[RuleAction(op="ignore", value=True)],
            ),
        )


# ---------------------------------------------------------------------------
# category_id and category_group_id conditions (#926)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("field_name", ["category_id", "category_group_id"])
@pytest.mark.parametrize("op", ["contains", "not_contains", "starts_with", "regex", "gt"])
async def test_create_rule_rejects_unsupported_ops_on_category_conditions(
    session: AsyncSession, test_user, test_workspace, field_name, op
):
    with pytest.raises(
        ValueError,
        match=f"unsupported op '{op}' for field '{field_name}'",
    ):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name=f"Invalid {field_name} {op}",
                conditions=[RuleCondition(field=field_name, op=op, value=str(uuid.uuid4()))],
                actions=[RuleAction(op="append_notes", value="#tag")],
            ),
        )


@pytest.mark.asyncio
async def test_create_rule_rejects_unknown_or_foreign_category_and_group_conditions(
    session: AsyncSession, test_user, test_workspace
):
    from app.models.category_group import CategoryGroup
    from app.models.workspace import Workspace

    other_ws = Workspace(id=uuid.uuid4(), name="Foreign WS", created_by_user_id=test_user.id)
    foreign_group = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_ws.id,
        name="Foreign Group",
        icon="folder",
        color="#111111",
        position=0,
    )
    foreign_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_ws.id,
        group_id=foreign_group.id,
        name="Foreign Cat",
        icon="tag",
        color="#222222",
    )
    session.add_all([other_ws, foreign_group, foreign_cat])
    await session.commit()

    with pytest.raises(ValueError, match="Category not found"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Foreign cat cond",
                conditions=[
                    RuleCondition(field="category_id", op="equals", value=str(foreign_cat.id))
                ],
                actions=[RuleAction(op="append_notes", value="#x")],
            ),
        )

    with pytest.raises(ValueError, match="Category group not found"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            RuleCreate(
                name="Foreign group cond",
                conditions=[
                    RuleCondition(
                        field="category_group_id", op="equals", value=str(foreign_group.id)
                    )
                ],
                actions=[RuleAction(op="append_notes", value="#x")],
            ),
        )


@pytest.mark.asyncio
async def test_category_and_category_group_conditions_preview_and_apply(
    session: AsyncSession, test_user, test_workspace
):
    from app.models.category_group import CategoryGroup
    from app.models.transaction_category_line import TransactionCategoryLine

    housing_group = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Housing",
        icon="home",
        color="#336699",
        position=0,
    )
    food_group = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Food",
        icon="utensils",
        color="#339966",
        position=1,
    )
    rent_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=housing_group.id,
        name="Rent",
        icon="home",
        color="#336699",
    )
    utilities_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=housing_group.id,
        name="Utilities",
        icon="zap",
        color="#336699",
    )
    groceries_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=food_group.id,
        name="Groceries",
        icon="shopping-cart",
        color="#339966",
    )
    ungrouped_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=None,
        name="Misc Ungrouped",
        icon="tag",
        color="#999999",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("1000"),
        currency="USD",
    )
    session.add_all(
        [housing_group, food_group, rent_cat, utilities_cat, groceries_cat, ungrouped_cat, account]
    )
    await session.flush()

    tx_rent = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Monthly rent",
        amount=Decimal("1500.00"),
        date=date(2026, 4, 1),
        effective_date=date(2026, 4, 1),
        type="debit",
        source="manual",
        category_id=rent_cat.id,
        created_at=datetime.now(timezone.utc),
    )
    tx_utils = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Electric bill",
        amount=Decimal("120.00"),
        date=date(2026, 4, 2),
        effective_date=date(2026, 4, 2),
        type="debit",
        source="manual",
        category_id=utilities_cat.id,
        created_at=datetime.now(timezone.utc),
    )
    tx_groceries = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Market",
        amount=Decimal("80.00"),
        date=date(2026, 4, 3),
        effective_date=date(2026, 4, 3),
        type="debit",
        source="manual",
        category_id=groceries_cat.id,
        created_at=datetime.now(timezone.utc),
    )
    tx_ungrouped = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Misc",
        amount=Decimal("20.00"),
        date=date(2026, 4, 4),
        effective_date=date(2026, 4, 4),
        type="debit",
        source="manual",
        category_id=ungrouped_cat.id,
        created_at=datetime.now(timezone.utc),
    )
    tx_uncategorized = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Unknown",
        amount=Decimal("10.00"),
        date=date(2026, 4, 5),
        effective_date=date(2026, 4, 5),
        type="debit",
        source="manual",
        category_id=None,
        created_at=datetime.now(timezone.utc),
    )
    tx_split = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Mixed store",
        amount=Decimal("200.00"),
        date=date(2026, 4, 6),
        effective_date=date(2026, 4, 6),
        type="debit",
        source="manual",
        category_id=None,
        has_category_lines=True,
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([tx_rent, tx_utils, tx_groceries, tx_ungrouped, tx_uncategorized, tx_split])
    await session.flush()
    session.add_all([
        TransactionCategoryLine(
            transaction_id=tx_split.id,
            workspace_id=test_workspace.id,
            category_id=rent_cat.id,
            share_type="exact",
            amount=Decimal("100.00"),
            position=0,
        ),
        TransactionCategoryLine(
            transaction_id=tx_split.id,
            workspace_id=test_workspace.id,
            category_id=groceries_cat.id,
            share_type="exact",
            amount=Decimal("100.00"),
            position=1,
        ),
    ])
    ws_id = test_workspace.id
    user_id = test_user.id
    housing_group_id = housing_group.id
    rent_cat_id = rent_cat.id
    utilities_cat_id = utilities_cat.id
    tx_rent_id = tx_rent.id
    tx_utils_id = tx_utils.id
    tx_split_id = tx_split.id

    await session.commit()
    session.expire_all()

    # Preview by category_group_id = Housing matches tx_rent, tx_utils, and tx_split.
    preview = await preview_rule(
        session,
        ws_id,
        "and",
        [{"field": "category_group_id", "op": "equals", "value": str(housing_group_id)}],
        [{"op": "append_notes", "value": "#housing"}],
    )
    assert preview.matched == 3
    assert preview.will_change == 3
    assert {item.id for item in preview.sample} == {tx_rent_id, tx_utils_id, tx_split_id}

    # Apply a category_id rule and a category_group_id rule via apply_single_rule & apply_all_rules.
    rule_rent = await create_rule(
        session,
        ws_id,
        user_id,
        RuleCreate(
            name="Tag rent",
            conditions=[RuleCondition(field="category_id", op="equals", value=str(rent_cat_id))],
            actions=[RuleAction(op="append_notes", value="#rent")],
            priority=1,
        ),
    )
    rule_group = await create_rule(
        session,
        ws_id,
        user_id,
        RuleCreate(
            name="Tag housing",
            conditions=[
                RuleCondition(
                    field="category_group_id", op="equals", value=str(housing_group_id)
                )
            ],
            actions=[RuleAction(op="append_notes", value="#housing")],
            priority=2,
        ),
    )

    assert await apply_single_rule(session, ws_id, rule_rent) == 2
    assert await apply_single_rule(session, ws_id, rule_group) == 3

    await session.refresh(tx_rent)
    await session.refresh(tx_utils)
    await session.refresh(tx_groceries)
    await session.refresh(tx_ungrouped)
    await session.refresh(tx_uncategorized)
    await session.refresh(tx_split)

    assert tx_rent.notes == "#rent #housing"
    assert tx_utils.notes == "#housing"
    assert tx_split.notes == "#rent #housing"
    assert tx_groceries.notes is None
    assert tx_ungrouped.notes is None
    assert tx_uncategorized.notes is None

    # Reapplying all rules must NOT wipe tx_rent's category_id when matching rules
    # have no set_category action.
    await apply_all_rules(session, ws_id)
    await session.refresh(tx_rent)
    await session.refresh(tx_utils)
    assert tx_rent.category_id == rent_cat_id
    assert tx_rent.notes == "#rent #housing"
    assert tx_utils.category_id == utilities_cat_id
    assert tx_utils.notes == "#housing"


@pytest.mark.asyncio
async def test_chained_rules_match_category_group_set_by_earlier_rule(
    session: AsyncSession, test_user, test_workspace
):
    from app.models.category_group import CategoryGroup

    housing_group = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Housing Chain",
        icon="home",
        color="#336699",
        position=0,
    )
    rent_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=housing_group.id,
        name="Rent Chain",
        icon="home",
        color="#336699",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("1000"),
        currency="USD",
    )
    session.add_all([housing_group, rent_cat, account])
    await session.commit()

    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Categorize landlord",
            conditions=[RuleCondition(field="description", op="contains", value="LANDLORD")],
            actions=[RuleAction(op="set_category", value=str(rent_cat.id))],
            priority=1,
        ),
    )
    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Tag housing group",
            conditions=[
                RuleCondition(
                    field="category_group_id", op="equals", value=str(housing_group.id)
                )
            ],
            actions=[RuleAction(op="append_notes", value="#fixed")],
            priority=2,
        ),
    )

    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="LANDLORD LLC",
        amount=Decimal("1500.00"),
        date=date(2026, 4, 1),
        effective_date=date(2026, 4, 1),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    await apply_rules_to_transaction(session, test_user.id, tx)
    assert tx.category_id == rent_cat.id
    assert tx.notes == "#fixed"


@pytest.mark.asyncio
async def test_export_and_import_rules_map_category_and_group_conditions_by_name(
    session: AsyncSession, test_user, test_workspace
):
    from app.models.category_group import CategoryGroup
    from app.models.workspace import Workspace

    group_a = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Housing Export",
        icon="home",
        color="#336699",
        position=0,
    )
    cat_a = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=group_a.id,
        name="Rent Export",
        icon="home",
        color="#336699",
    )
    target_ws = Workspace(id=uuid.uuid4(), name="Target WS", created_by_user_id=test_user.id)
    group_b = CategoryGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=target_ws.id,
        name="Housing Export",
        icon="home",
        color="#336699",
        position=0,
    )
    cat_b = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=target_ws.id,
        group_id=group_b.id,
        name="Rent Export",
        icon="home",
        color="#336699",
    )
    session.add_all([group_a, cat_a, target_ws, group_b, cat_b])
    await session.commit()

    await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        RuleCreate(
            name="Portable category rule",
            conditions_op="and",
            conditions=[
                RuleCondition(
                    field="category_id", op="equals", value=f" {str(cat_a.id).upper()} "
                ),
                RuleConditionGroup(
                    op="or",
                    conditions=[
                        RuleCondition(
                            field="category_group_id",
                            op="equals",
                            value=str(group_a.id).upper(),
                        )
                    ],
                ),
            ],
            actions=[RuleAction(op="append_notes", value="#portable")],
        ),
    )

    exported = await export_rules(session, test_workspace.id)
    exported_rule = next(r for r in exported.rules if r.name == "Portable category rule")
    first_cond = exported_rule.conditions[0]
    second_cond = exported_rule.conditions[1]
    assert isinstance(first_cond, RuleCondition)
    assert first_cond.value == "Rent Export"
    assert isinstance(second_cond, RuleConditionGroup)
    assert second_cond.conditions[0].value == "Housing Export"

    imported = await import_rules(session, target_ws.id, test_user.id, exported)
    assert imported.imported == 1
    assert imported.skipped == 0

    target_rules = await get_rules(session, target_ws.id)
    assert len(target_rules) == 1
    assert target_rules[0].conditions[0]["value"] == str(cat_b.id)
    assert target_rules[0].conditions[1]["conditions"][0]["value"] == str(group_b.id)


# ---------------------------------------------------------------------------
# linked_card_id conditions (#2696)
# ---------------------------------------------------------------------------


async def _card_account(session: AsyncSession, user, workspace, *finals: str):
    account = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Shared credit line",
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    cards = [
        AccountCard(workspace_id=workspace.id, account_id=account.id, masked_number=final)
        for final in finals
    ]
    session.add_all(cards)
    await session.commit()
    return account, cards


def _card_transaction(user, account, final: str | None) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description="MARKET",
        amount=Decimal("45.00"),
        currency="BRL",
        date=date(2026, 3, 1),
        type="debit",
        source="sync",
        card_masked_number=final,
        created_at=datetime.now(timezone.utc),
    )


def _card_rule(card_id, category_id, *, op: str = "equals") -> RuleCreate:
    return RuleCreate(
        name="Supplementary card",
        conditions=[RuleCondition(field="linked_card_id", op=op, value=str(card_id))],
        actions=[RuleAction(op="set_category", value=str(category_id))],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["contains", "starts_with", "regex", "gt"])
async def test_create_rule_rejects_unsupported_ops_on_linked_card(
    session: AsyncSession, test_user, test_workspace, test_categories, op
):
    _, (card,) = await _card_account(session, test_user, test_workspace, "4242")
    with pytest.raises(ValueError, match=f"unsupported op '{op}' for field 'linked_card_id'"):
        await create_rule(
            session,
            test_workspace.id,
            test_user.id,
            _card_rule(card.id, test_categories[1].id, op=op),
        )


@pytest.mark.asyncio
async def test_create_rule_rejects_a_card_of_another_workspace(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    foreign = Workspace(id=uuid.uuid4(), name="Other", created_by_user_id=test_user.id)
    session.add(foreign)
    await session.flush()
    _, (foreign_card,) = await _card_account(session, test_user, foreign, "4242")

    for value in (foreign_card.id, "4242"):
        with pytest.raises(ValueError, match="Linked card not found"):
            await create_rule(
                session,
                test_workspace.id,
                test_user.id,
                _card_rule(value, test_categories[1].id),
            )


@pytest.mark.asyncio
async def test_linked_card_id_is_stored_in_canonical_form(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    _, (card,) = await _card_account(session, test_user, test_workspace, "4242")
    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        _card_rule(card.id.hex.upper(), test_categories[1].id),
    )
    assert rule.conditions[0]["value"] == str(card.id)

    conditions = [RuleCondition(field="linked_card_id", op="equals", value=str(card.id).upper())]
    updated = await update_rule(
        session, rule.id, test_workspace.id, RuleUpdate(conditions=conditions)
    )
    assert updated is not None
    assert updated.conditions[0]["value"] == str(card.id)


@pytest.mark.asyncio
async def test_linked_card_rule_applies_to_new_and_existing_transactions(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    account, (main, extra) = await _card_account(
        session, test_user, test_workspace, "4242", "1881"
    )
    # A second account whose card happens to end in the same digits.
    other_account, _ = await _card_account(session, test_user, test_workspace, "1881")
    category_id = test_categories[1].id
    rule = await create_rule(
        session, test_workspace.id, test_user.id, _card_rule(extra.id, category_id)
    )

    rows = {
        "extra": _card_transaction(test_user, account, "1881"),
        "main": _card_transaction(test_user, account, "4242"),
        "no card": _card_transaction(test_user, account, None),
        "other account": _card_transaction(test_user, other_account, "1881"),
    }

    def categorized():
        return {name for name, tx in rows.items() if tx.category_id == category_id}

    for tx in rows.values():
        await apply_rules_to_transaction(session, test_user.id, tx)
    assert categorized() == {"extra"}

    for tx in rows.values():
        tx.category_id = None
    session.add_all(rows.values())
    await session.commit()
    extra_id = rows["extra"].id

    assert await apply_single_rule(session, test_workspace.id, rule) == 1
    assert categorized() == {"extra"}

    rows["extra"].category_id = None
    await session.commit()
    await apply_all_rules(session, test_workspace.id)
    assert categorized() == {"extra"}

    workspace_id = test_workspace.id
    conditions = list(rule.conditions)
    # Read the rows again, so the preview has to load the card itself.
    session.expire_all()
    preview = await preview_rule(session, workspace_id, "and", conditions, [])
    assert [item.id for item in preview.sample] == [extra_id]


@pytest.mark.asyncio
async def test_linked_card_rule_sees_the_card_through_a_detached_preview(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    """A pending row that posts is re-evaluated on a copy of itself."""
    account, (card,) = await _card_account(session, test_user, test_workspace, "4242")
    await create_rule(
        session, test_workspace.id, test_user.id, _card_rule(card.id, test_categories[1].id)
    )

    preview = await preview_rules_for_transaction(
        session, test_user.id, _card_transaction(test_user, account, "4242")
    )
    assert preview.category_id == test_categories[1].id


@pytest.mark.asyncio
async def test_rule_whose_linked_card_is_gone_can_be_renamed_but_matches_nothing(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    account, (card, _) = await _card_account(
        session, test_user, test_workspace, "4242", "1881"
    )
    rule = await create_rule(
        session,
        test_workspace.id,
        test_user.id,
        _card_rule(card.id, test_categories[1].id, op="not_equals"),
    )
    await session.delete(card)
    session.add(_card_transaction(test_user, account, "1881"))
    await session.commit()

    assert await apply_single_rule(session, test_workspace.id, rule) == 0
    renamed = await update_rule(session, rule.id, test_workspace.id, RuleUpdate(name="Old card"))
    assert renamed is not None and renamed.name == "Old card"


@pytest.mark.asyncio
async def test_import_skips_a_linked_card_rule_from_another_workspace(
    session: AsyncSession, test_user, test_workspace, test_categories
):
    payload = RuleExportPayload(
        rules=[
            RuleExportItem(
                name="Foreign card",
                conditions=[
                    RuleCondition(field="linked_card_id", op="equals", value=str(uuid.uuid4()))
                ],
                actions=[RuleAction(op="append_notes", value="#x")],
            )
        ]
    )
    result = await import_rules(session, test_workspace.id, test_user.id, payload, overwrite=True)
    assert (result.imported, result.skipped) == (0, 1)
