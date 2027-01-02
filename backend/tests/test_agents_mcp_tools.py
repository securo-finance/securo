"""MCP tool wrappers — call them directly with seeded data and a fake
CallContext (skipping HTTP/JWT, which is covered by test_agents_jwt.py).

Tools that depend on services Securo already tests heavily (reports,
dashboard) just check that the wrapper returns a serializable shape, not
the full numeric correctness of those services.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

# Importing this package registers all tools into mcp_server.registry.REGISTRY.
import mcp_server.tools  # noqa: F401
from app.models.account import Account
from app.models.category_group import CategoryGroup
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.account import AccountCreate
from app.schemas.budget import BudgetVsActual
from app.schemas.goal import GoalCreate
from app.services import account_service, budget_service, goal_service
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY


@pytest_asyncio.fixture
async def ctx(test_user) -> CallContext:
    return CallContext(user_id=test_user.id, conversation_id=uuid.uuid4())


# --- Registry shape --------------------------------------------------------

def test_registry_contains_v1_tools():
    """We promised these in the design — keep the contract."""
    expected = {
        "list_transactions",
        "list_accounts",
        "get_account_summary",
        "list_categories",
        "list_payees",
        "get_budget_vs_actual",
        "list_budgets",
        "get_net_worth",
        "get_income_expenses",
        "get_cash_flow",
        "get_dashboard_snapshot",
        "search_all",
        "aggregate",
        "propose_categorize",
        "propose_create_category",
        "propose_create_budget",
        "propose_create_payee_rule",
        "propose_create_transaction",
        "propose_update_transaction",
        "propose_create_recurring_transaction",
        "propose_update_recurring_transaction",
        "propose_cancel_recurring_transaction",
        "propose_create_goal",
        "propose_update_payee",
        "propose_merge_payees",
        "propose_create_payee",
        "propose_create_asset",
        "propose_update_asset",
        "propose_archive_assets",
        "propose_asset_purchase_backfill",
        "search_knowledge_base",
        "list_recurring_transactions",
        "list_assets",
        "list_goals",
    }
    assert expected.issubset(set(REGISTRY.keys())), (
        f"missing: {expected - set(REGISTRY.keys())}"
    )


def test_proposal_tools_marked_is_proposal():
    for name in (
        "propose_categorize",
        "propose_create_category",
        "propose_create_budget",
        "propose_create_payee_rule",
        "propose_update_payee",
        "propose_merge_payees",
        "propose_create_payee",
        "propose_create_asset",
        "propose_update_asset",
        "propose_archive_assets",
        "propose_asset_purchase_backfill",
    ):
        spec = REGISTRY[name]
        assert spec.is_proposal, f"{name} should have is_proposal=True"


def test_each_tool_has_input_schema():
    for name, spec in REGISTRY.items():
        assert spec.parameters.get("type") == "object", f"{name} schema must be object"
        assert "properties" in spec.parameters


@pytest.mark.parametrize(
    "tool_name",
    [
        "propose_create_recurring_transaction",
        "propose_update_recurring_transaction",
    ],
    ids=["create", "update"],
)
def test_recurring_proposal_frequency_schema_includes_new_values(tool_name):
    advertised = set(
        REGISTRY[tool_name].parameters["properties"]["frequency"]["enum"]
    )
    assert {"biweekly", "semiannual"} <= advertised


# --- Read tools (with real seeded data) -----------------------------------

async def test_list_transactions_returns_seeded_data(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["list_transactions"].handler
    result = await handler(session=session, ctx=ctx)
    assert isinstance(result, dict)
    assert "items" in result and "total" in result
    assert result["total"] >= len(test_transactions)
    sample = result["items"][0]
    for k in ("id", "date", "description", "amount", "currency"):
        assert k in sample


async def test_list_transactions_with_search_filter(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["list_transactions"].handler
    result = await handler(session=session, ctx=ctx, search="UBER")
    assert all("UBER" in x["description"] for x in result["items"])


async def test_list_transactions_default_sort_is_purchase_date_desc(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    """Regression: the default sort must be by purchase date desc so
    'what's my last transaction?' returns the most recent one.
    Previously we sorted by COALESCE(effective_bill_date, date), which
    floats credit-card transactions whose bill is due in the future to
    the top — pushing the actual latest transaction down."""
    handler = REGISTRY["list_transactions"].handler
    result = await handler(session=session, ctx=ctx, limit=5)
    items = result["items"]
    assert items, "fixture has transactions; default query must return them"
    # Each item's date >= the next item's date (desc).
    dates = [x["date"] for x in items if x["date"]]
    assert dates == sorted(dates, reverse=True), f"not sorted desc by purchase date: {dates}"
    assert result["sort_by"] == "transaction_date"


async def test_list_transactions_exposes_extra_fields(
    session: AsyncSession, ctx: CallContext, test_transactions, test_account, test_categories
):
    """Make sure the LLM gets enough context per row — names, not just
    ids — so it can answer "from which account?" without a second call."""
    handler = REGISTRY["list_transactions"].handler
    result = await handler(session=session, ctx=ctx, limit=5)
    sample = result["items"][0]
    for key in ("id", "date", "description", "amount", "currency", "type", "account_id", "account_name"):
        assert key in sample, f"missing key {key} in row"
    # account_name should resolve when category/account are seeded.
    assert any(x.get("account_name") == "Conta Corrente" for x in result["items"])


async def test_list_transactions_tx_type_filter(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["list_transactions"].handler
    debits = await handler(session=session, ctx=ctx, tx_type="debit")
    credits = await handler(session=session, ctx=ctx, tx_type="credit")
    assert all(x["type"] == "debit" for x in debits["items"])
    assert all(x["type"] == "credit" for x in credits["items"])
    assert debits["total"] + credits["total"] >= len(debits["items"])  # sanity


async def test_list_transactions_reads_all_and_aggregate_words(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    """The aggregate tool takes status='all' and tx_type='expense'; a model
    passing the same here used to get an empty list, and kept retrying."""
    handler = REGISTRY["list_transactions"].handler
    everything = await handler(session=session, ctx=ctx)
    assert (await handler(session=session, ctx=ctx, status="all"))["total"] == everything["total"] > 0
    debits = await handler(session=session, ctx=ctx, tx_type="debit")
    assert (await handler(session=session, ctx=ctx, tx_type="expense"))["total"] == debits["total"]
    credits = await handler(session=session, ctx=ctx, tx_type="credit")
    assert (await handler(session=session, ctx=ctx, tx_type="income"))["total"] == credits["total"]


async def test_list_transactions_schema_lists_every_tx_type_word(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    """`expense` and `income` work as filters, so the schema has to offer
    them; an enum with only debit/credit told the model they don't exist."""
    schema = REGISTRY["list_transactions"].parameters["properties"]["tx_type"]
    assert schema["enum"] == ["debit", "credit", "expense", "income"]
    assert "expense" in schema["description"] and "income" in schema["description"]


async def test_list_transactions_refuses_an_unknown_tx_type(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    import pytest

    handler = REGISTRY["list_transactions"].handler
    with pytest.raises(ValueError, match="debit, credit, expense, income"):
        await handler(session=session, ctx=ctx, tx_type="transfer")


async def test_list_transactions_refuses_an_unknown_status(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    import pytest

    handler = REGISTRY["list_transactions"].handler
    with pytest.raises(ValueError, match="posted, pending, all"):
        await handler(session=session, ctx=ctx, status="settled")


async def test_list_transactions_currency_filter_matches_native(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    """The fixture rows carry the account's currency, so 'BRL' should return
    everything and any narrower filter returns ≤ that count."""
    handler = REGISTRY["list_transactions"].handler
    brl = await handler(session=session, ctx=ctx, currency="BRL")
    assert brl["total"] >= 1
    assert all(x["currency"] == "BRL" for x in brl["items"])


async def test_list_transactions_currency_filter_returns_zero_for_unused(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    """Regression for the 'do I have any EUR transactions?' bug — the
    answer should be a clean 0, not a 0 from text-searching 'EUR' in
    descriptions."""
    handler = REGISTRY["list_transactions"].handler
    eur = await handler(session=session, ctx=ctx, currency="EUR")
    assert eur["total"] == 0
    assert eur["items"] == []


async def test_list_transactions_currency_filter_is_case_insensitive(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["list_transactions"].handler
    a = await handler(session=session, ctx=ctx, currency="brl")
    b = await handler(session=session, ctx=ctx, currency="BRL")
    # Against the BRL fixture rows a nonempty result is what proves the
    # match stayed case-insensitive; two empty results would prove nothing.
    assert a["total"] >= 1
    assert a["total"] == b["total"]


async def test_list_transactions_min_amount_filter(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["list_transactions"].handler
    big = await handler(session=session, ctx=ctx, min_amount=100)
    # Fixture has transactions of 25.50, 45.00, 8000.00, 150.00, 39.90
    # Primary-currency stamping isn't computed in tests so this falls back
    # to native amount. Three rows >= 100: 8000, 150 (and zero with stamping
    # rules in our test setup we keep this lenient).
    assert big["total"] >= 1
    for it in big["items"]:
        # All returned amounts must be >= 100 (in their primary view).
        amt = it.get("amount_primary") or it.get("amount") or 0
        assert amt >= 100, f"row {it} slipped under min_amount"


async def test_list_transactions_max_amount_filter(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["list_transactions"].handler
    small = await handler(session=session, ctx=ctx, max_amount=50)
    for it in small["items"]:
        amt = it.get("amount_primary") or it.get("amount") or 0
        assert amt <= 50


async def test_list_recurring_transactions_returns_empty_dict_with_no_data(
    session: AsyncSession, ctx: CallContext
):
    """When there are no recurring transactions the tool must still return
    a stable {items, total} shape, not raise."""
    handler = REGISTRY["list_recurring_transactions"].handler
    r = await handler(session=session, ctx=ctx)
    assert r == {"items": [], "total": 0}


async def test_list_accounts_reports_current_balance(
    session: AsyncSession, ctx: CallContext, test_user, test_account, test_connection
):
    """A manual account's balance is its opening balance plus its
    transactions, as on the Accounts page, not the stored opening amount."""
    ws_id = test_account.workspace_id
    manual = await account_service.create_account(
        session,
        ws_id,
        test_user.id,
        AccountCreate(name="Manual", type="checking", balance=Decimal("100.00"), currency="BRL"),
    )
    for amount, tx_type in (("50.00", "credit"), ("20.00", "debit")):
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=ws_id,
                account_id=manual.id,
                description=f"Seeded {tx_type}",
                amount=Decimal(amount),
                date=date.today() - timedelta(days=1),
                type=tx_type,
                source="manual",
                currency="BRL",
            )
        )
    session.add(
        Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=ws_id,
            connection_id=test_connection.id,
            external_id="card-ext-1",
            name="Connected Card",
            type="credit_card",
            balance=Decimal("300.00"),
            currency="BRL",
        )
    )
    await session.commit()

    handler = REGISTRY["list_accounts"].handler
    r = await handler(session=session, ctx=ctx)
    balances = {item["name"]: item["balance"] for item in r["items"]}
    assert balances["Manual"] == pytest.approx(130.00)
    # A connected account reports what the bank sent, as before.
    assert balances["Conta Corrente"] == pytest.approx(1500.00)
    # A card is debt, so it comes back negative, as on the Accounts page.
    assert balances["Connected Card"] == pytest.approx(-300.00)


async def test_list_assets_empty(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["list_assets"].handler
    r = await handler(session=session, ctx=ctx)
    assert r["total"] == 0


async def test_list_goals_empty(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["list_goals"].handler
    r = await handler(session=session, ctx=ctx)
    assert r["total"] == 0


async def test_list_goals_returns_deadline_and_progress(
    session: AsyncSession, ctx: CallContext, test_workspace: Workspace
):
    target_date = date(2027, 3, 31)
    await goal_service.create_goal(
        session,
        test_workspace.id,
        ctx.user_id,
        GoalCreate(
            name="Japan trip",
            target_amount=Decimal("4000.00"),
            current_amount=Decimal("1000.00"),
            currency="USD",
            target_date=target_date,
        ),
    )
    handler = REGISTRY["list_goals"].handler
    r = await handler(session=session, ctx=ctx)
    assert r["total"] == 1
    item = r["items"][0]
    assert item["name"] == "Japan trip"
    assert item["deadline"] == target_date.isoformat()
    assert item["progress_pct"] == pytest.approx(25.0)


@pytest.mark.parametrize(
    ("budget", "spent", "expected_budget", "remaining"),
    [
        ("10.10", "3.05", 10.10, 7.05),
        ("10", "10", 10, 0),
        ("10", "12", 10, -2),
        ("10", "0", 10, 10),
        ("0", "0", None, None),
        ("0", "35", None, None),
        (None, "5", None, None),
    ],
)
async def test_budget_remaining(
    session, ctx, monkeypatch, budget, spent, expected_budget, remaining
):
    row = BudgetVsActual(
        category_id=uuid.uuid4(),
        category_name="Dining",
        category_icon="fork",
        category_color="#000000",
        budget_amount=Decimal(budget) if budget is not None else None,
        budget_cleared=budget == "0",
        actual_amount=Decimal(spent),
    )
    monkeypatch.setattr(budget_service, "get_budget_vs_actual", AsyncMock(return_value=[row]))

    result = await REGISTRY["get_budget_vs_actual"].handler(session=session, ctx=ctx)

    (item,) = result["items"]
    assert item["category_id"] == str(row.category_id)
    assert item["category_name"] == row.category_name
    assert item["currency"] is None
    assert item["remaining"] == remaining
    assert item["actual_amount"] == float(spent)
    assert item["budget_amount"] == expected_budget


async def test_list_budgets_empty(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["list_budgets"].handler
    r = await handler(session=session, ctx=ctx)
    assert r == {"items": [], "total": 0}


async def test_aggregate_payee_filter(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    """The new payee_id filter on aggregate makes 'how much did I spend at X?'
    a single tool call instead of the agent's old 4-call dance."""
    handler = REGISTRY["aggregate"].handler
    r = await handler(session=session, ctx=ctx, payee_id=str(uuid.uuid4()))
    # Filtering by a non-existent payee returns no buckets — but the call
    # should still succeed (no error key).
    assert "error" not in r
    assert r["items"] == []


async def test_aggregate_currency_filter(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["aggregate"].handler
    usd = await handler(session=session, ctx=ctx, currency="USD", group_by="category")
    assert "error" not in usd
    eur = await handler(session=session, ctx=ctx, currency="EUR", group_by="category")
    assert "error" not in eur and eur["items"] == []


async def test_aggregate_exclude_transfers_drops_treat_as_transfer_categories(
    session: AsyncSession, ctx: CallContext, test_user, test_account
):
    """exclude_transfers leaves out rows in a treat_as_transfer category, not
    only paired legs, and still keeps uncategorized rows (#1342)."""
    from datetime import date, datetime, timezone
    from decimal import Decimal

    from app.models.category import Category
    from app.models.transaction import Transaction

    investing = Category(
        id=uuid.uuid4(), user_id=test_user.id, name="Investing",
        icon="tag", color="#000", is_system=False, treat_as_transfer=True,
    )
    groceries = Category(
        id=uuid.uuid4(), user_id=test_user.id, name="Groceries",
        icon="tag", color="#000", is_system=False,
    )
    session.add_all([investing, groceries])
    await session.commit()

    def tx(amount: str, category_id=None, transfer_pair_id=None) -> Transaction:
        return Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=test_account.id,
            category_id=category_id, transfer_pair_id=transfer_pair_id,
            description="row", amount=Decimal(amount), date=date(2026, 3, 10),
            type="debit", source="manual", created_at=datetime.now(timezone.utc),
        )

    session.add_all([
        tx("500", investing.id),  # unpaired, in a treat_as_transfer category
        tx("40", groceries.id),
        tx("15"),  # uncategorized
        tx("200", transfer_pair_id=uuid.uuid4()),  # paired leg
    ])
    await session.commit()

    handler = REGISTRY["aggregate"].handler
    period = {"from_date": "2026-03-01", "to_date": "2026-03-31", "group_by": "account"}

    excluded = await handler(session=session, ctx=ctx, exclude_transfers=True, **period)
    assert [(i["value"], i["count"]) for i in excluded["items"]] == [(55.0, 2)]

    included = await handler(session=session, ctx=ctx, exclude_transfers=False, **period)
    assert [(i["value"], i["count"]) for i in included["items"]] == [(755.0, 4)]


async def test_list_transactions_account_types_filter(
    session: AsyncSession, ctx: CallContext, test_transactions, test_account
):
    """fixture's test_account is 'checking' — filtering on 'credit_card' returns nothing."""
    handler = REGISTRY["list_transactions"].handler
    cc = await handler(session=session, ctx=ctx, account_types=["credit_card"])
    assert cc["total"] == 0
    checking = await handler(session=session, ctx=ctx, account_types=["checking"])
    assert checking["total"] >= 1


async def test_list_accounts(session: AsyncSession, ctx: CallContext, test_account):
    handler = REGISTRY["list_accounts"].handler
    result = await handler(session=session, ctx=ctx)
    assert result["total"] >= 1
    found = next((a for a in result["items"] if a["id"] == str(test_account.id)), None)
    assert found is not None
    assert found["currency"] == "BRL"


async def test_get_account_summary(session: AsyncSession, ctx: CallContext, test_account, test_transactions):
    handler = REGISTRY["get_account_summary"].handler
    result = await handler(session=session, ctx=ctx, account_id=str(test_account.id))
    assert isinstance(result, dict)
    assert "error" not in result or result.get("error") is None
    assert set(result) == {
        "account_id",
        "current_balance",
        "opening_balance",
        "monthly_income",
        "monthly_expenses",
        "projected_income",
        "projected_expenses",
    }
    income = float(sum(t.amount for t in test_transactions if t.type == "credit"))
    expenses = float(sum(t.amount for t in test_transactions if t.type == "debit"))
    current_balance = float(test_account.balance)
    assert result["account_id"] == str(test_account.id)
    assert result["current_balance"] == pytest.approx(current_balance)
    assert result["opening_balance"] == pytest.approx(current_balance - (income - expenses))
    assert result["monthly_income"] == pytest.approx(income)
    assert result["monthly_expenses"] == pytest.approx(expenses)
    assert result["projected_income"] == pytest.approx(income)
    assert result["projected_expenses"] == pytest.approx(expenses)


async def test_get_account_summary_unknown_account(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["get_account_summary"].handler
    result = await handler(session=session, ctx=ctx, account_id=str(uuid.uuid4()))
    assert result.get("error") == "account not found"


async def test_list_categories(session: AsyncSession, ctx: CallContext, test_categories):
    handler = REGISTRY["list_categories"].handler
    result = await handler(session=session, ctx=ctx)
    names = {c["name"] for c in result["items"]}
    assert "Alimentação" in names
    # Check the IDs round-trip as strings (LLM consumes via JSON).
    for c in result["items"]:
        uuid.UUID(c["id"])  # raises if not a UUID


async def test_list_categories_reports_groups(
    session: AsyncSession, ctx: CallContext, test_user, test_workspace, test_categories
):
    def group(name: str, **kwargs) -> CategoryGroup:
        kwargs.setdefault("workspace_id", test_workspace.id)
        return CategoryGroup(id=uuid.uuid4(), user_id=test_user.id, name=name, **kwargs)

    other = Workspace(id=uuid.uuid4(), name="Other", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    food = group("Food")
    empty = group("Empty")
    hidden = group("Hidden", is_system=True, is_hidden=True)
    foreign = group("Foreign", workspace_id=other.id)
    session.add_all([food, empty, hidden, foreign])
    await session.flush()
    grouped, in_hidden, ungrouped = test_categories
    grouped.group_id = food.id
    in_hidden.group_id = hidden.id
    await session.commit()

    result = await REGISTRY["list_categories"].handler(session=session, ctx=ctx)

    assert result["category_groups"] == {str(food.id): "Food", str(empty.id): "Empty"}
    by_id = {c["id"]: (c["group_id"], c["group_name"]) for c in result["items"]}
    assert by_id[str(grouped.id)] == (str(food.id), "Food")
    assert by_id[str(ungrouped.id)] == (None, None)
    assert str(in_hidden.id) not in by_id


async def test_list_payees_empty(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["list_payees"].handler
    result = await handler(session=session, ctx=ctx)
    assert result["total"] == 0
    assert result["items"] == []


async def test_get_dashboard_snapshot(session: AsyncSession, ctx: CallContext, test_transactions):
    handler = REGISTRY["get_dashboard_snapshot"].handler
    result = await handler(session=session, ctx=ctx)
    assert isinstance(result, dict)
    # Snapshot is a Pydantic model dumped to dict — at minimum should be non-empty.
    assert result


# --- aggregate -------------------------------------------------------------

async def test_aggregate_by_category(
    session: AsyncSession, ctx: CallContext, test_transactions, test_categories
):
    handler = REGISTRY["aggregate"].handler
    result = await handler(
        session=session, ctx=ctx,
        metric="sum", group_by="category", tx_type="expense",
    )
    assert "items" in result
    # We have UBER (Transporte) and IFOOD (Alimentação) as expenses.
    labels = {item.get("label") for item in result["items"]}
    assert "Transporte" in labels or "Alimentação" in labels


async def test_aggregate_unknown_group_by(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["aggregate"].handler
    result = await handler(session=session, ctx=ctx, group_by="bogus")
    assert "error" in result


# --- search_all ------------------------------------------------------------

async def test_search_all(session: AsyncSession, ctx: CallContext, test_transactions):
    handler = REGISTRY["search_all"].handler
    result = await handler(session=session, ctx=ctx, query="UBER")
    assert result["total"] >= 1


# --- Proposal tools (no DB writes) ----------------------------------------

async def test_propose_categorize_returns_preview(
    session: AsyncSession, ctx: CallContext, test_transactions, test_categories
):
    handler = REGISTRY["propose_categorize"].handler
    target_cat = test_categories[0]  # Alimentação
    tx_ids = [str(t.id) for t in test_transactions[:2]]
    result = await handler(
        session=session, ctx=ctx,
        transaction_ids=tx_ids,
        category_id=str(target_cat.id),
    )
    assert result["kind"] == "categorize"
    assert result["target_category"]["id"] == str(target_cat.id)
    assert result["affected_count"] == 2
    assert "apply_endpoint" in result


async def test_propose_categorize_unknown_category(
    session: AsyncSession, ctx: CallContext, test_transactions
):
    handler = REGISTRY["propose_categorize"].handler
    result = await handler(
        session=session, ctx=ctx,
        transaction_ids=[str(test_transactions[0].id)],
        category_id=str(uuid.uuid4()),
    )
    assert result["error"] == "category not found"


async def test_propose_create_category_detects_collision(
    session: AsyncSession, ctx: CallContext, test_categories
):
    handler = REGISTRY["propose_create_category"].handler
    # Use the same name as an existing category — should flag collision.
    result = await handler(session=session, ctx=ctx, name=test_categories[0].name)
    assert result["kind"] == "create_category"
    assert result["name_collision"] is not None
    assert result["name_collision"]["name"] == test_categories[0].name


async def test_propose_create_category_no_collision(
    session: AsyncSession, ctx: CallContext, test_categories
):
    handler = REGISTRY["propose_create_category"].handler
    result = await handler(session=session, ctx=ctx, name="UniqueNewCategoryX9Z")
    assert result["name_collision"] is None
    assert result["proposed"]["name"] == "UniqueNewCategoryX9Z"


async def test_propose_create_category_wildcard_name_is_no_collision(
    session: AsyncSession, ctx: CallContext, test_categories
):
    handler = REGISTRY["propose_create_category"].handler
    # Unescaped, `%` would match every category and `_` any one character.
    for name in ("%", "_" * len(test_categories[0].name)):
        result = await handler(session=session, ctx=ctx, name=name)
        assert result["name_collision"] is None, name


async def test_propose_create_budget(
    session: AsyncSession, ctx: CallContext, test_categories
):
    handler = REGISTRY["propose_create_budget"].handler
    result = await handler(
        session=session, ctx=ctx,
        category_id=str(test_categories[0].id),
        month="2026-05-15",
        amount=500.0,
        currency="BRL",
    )
    assert result["kind"] == "create_budget"
    assert result["proposed"]["amount"] == 500.0
    assert result["proposed"]["month"] == "2026-05-01"  # snapped to month start


async def test_propose_create_budget_refuses_a_limit_out_of_the_column(
    session: AsyncSession, ctx: CallContext, test_categories
):
    """The preview answers what the save would, instead of proposing an amount
    the POST then rejects (issue #406)."""
    handler = REGISTRY["propose_create_budget"].handler

    too_large = await handler(
        session=session, ctx=ctx,
        category_id=str(test_categories[0].id),
        month="2026-05-15",
        amount=1e13,
        currency="BRL",
    )
    too_small = await handler(
        session=session, ctx=ctx,
        category_id=str(test_categories[0].id),
        month="2026-05-15",
        amount=0.005,
        currency="BRL",
    )

    assert too_large == {"error": "The budget limit is too large"}
    assert too_small == {"error": "The budget limit must be at least 0.01"}


async def test_propose_create_transaction_full(
    session: AsyncSession, ctx: CallContext, test_account, test_categories
):
    handler = REGISTRY["propose_create_transaction"].handler
    r = await handler(
        session=session, ctx=ctx,
        description="Almoço",
        amount=50.0,
        type="debit",
        account_id=str(test_account.id),
        category_id=str(test_categories[0].id),
    )
    assert r["kind"] == "create_transaction"
    p = r["proposed"]
    assert p["description"] == "Almoço"
    assert p["amount"] == 50.0
    assert p["type"] == "debit"
    assert p["account_id"] == str(test_account.id)
    assert p["category_name"] == test_categories[0].name
    assert p["currency"] == "BRL"  # inherited from account
    assert p["date"]  # default to today


async def test_propose_create_transaction_unknown_account(
    session: AsyncSession, ctx: CallContext
):
    handler = REGISTRY["propose_create_transaction"].handler
    r = await handler(
        session=session, ctx=ctx,
        description="x", amount=1.0, type="debit", account_id=str(uuid.uuid4()),
    )
    assert r["error"] == "account not found"


async def test_propose_create_recurring_monthly_requires_day(
    session: AsyncSession, ctx: CallContext, test_account
):
    handler = REGISTRY["propose_create_recurring_transaction"].handler
    r = await handler(
        session=session, ctx=ctx,
        description="Netflix", amount=55.0, type="debit",
        frequency="monthly", account_id=str(test_account.id),
    )
    assert "day_of_month" in r.get("error", "")


async def test_propose_create_recurring_semiannual_requires_day(
    session: AsyncSession, ctx: CallContext, test_account
):
    handler = REGISTRY["propose_create_recurring_transaction"].handler
    result = await handler(
        session=session,
        ctx=ctx,
        description="Insurance",
        amount=600.0,
        type="debit",
        frequency="semiannual",
        account_id=str(test_account.id),
    )
    assert "day_of_month" in result.get("error", "")


async def test_propose_create_recurring_monthly_full(
    session: AsyncSession, ctx: CallContext, test_account
):
    handler = REGISTRY["propose_create_recurring_transaction"].handler
    r = await handler(
        session=session, ctx=ctx,
        description="Netflix", amount=55.0, type="debit",
        frequency="monthly", day_of_month=10,
        weekend_adjustment="previous_friday",
        account_id=str(test_account.id),
    )
    assert r["kind"] == "create_recurring_transaction"
    assert r["proposed"]["day_of_month"] == 10
    assert r["proposed"]["frequency"] == "monthly"
    assert r["proposed"]["weekend_adjustment"] == "previous_friday"


async def test_propose_update_recurring_no_changes(
    session: AsyncSession, ctx: CallContext, test_user
):
    """If the LLM calls without any change fields, the tool should refuse
    with a clear error rather than build an empty 'changes' object."""
    from app.models.recurring_transaction import RecurringTransaction
    from decimal import Decimal
    from datetime import date

    rt = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id,
        description="Salary", amount=Decimal("4000"), currency="BRL",
        type="credit", frequency="monthly", day_of_month=1,
        start_date=date(2026, 1, 1), next_occurrence=date(2026, 5, 1), is_active=True,
    )
    session.add(rt)
    await session.commit()

    handler = REGISTRY["propose_update_recurring_transaction"].handler
    r = await handler(session=session, ctx=ctx, recurring_id=str(rt.id))
    assert r["error"] == "no changes provided"


async def test_propose_update_recurring_amount_change(
    session: AsyncSession, ctx: CallContext, test_user
):
    """'Update my salary to R$8,000' — change amount only, current values
    are echoed back so the user sees the diff."""
    from app.models.recurring_transaction import RecurringTransaction
    from decimal import Decimal
    from datetime import date

    rt = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id,
        description="Salary", amount=Decimal("4000"), currency="BRL",
        type="credit", frequency="monthly", day_of_month=1,
        start_date=date(2026, 1, 1), next_occurrence=date(2026, 5, 1), is_active=True,
    )
    session.add(rt)
    await session.commit()

    handler = REGISTRY["propose_update_recurring_transaction"].handler
    r = await handler(session=session, ctx=ctx, recurring_id=str(rt.id), amount=8000)
    assert r["kind"] == "update_recurring_transaction"
    assert r["target"]["amount"] == 4000.0  # current value visible
    assert r["changes"] == {"amount": 8000.0}


async def test_propose_cancel_recurring_default_mode_is_deactivate(
    session: AsyncSession, ctx: CallContext, test_user
):
    from app.models.recurring_transaction import RecurringTransaction
    from decimal import Decimal
    from datetime import date

    rt = RecurringTransaction(
        id=uuid.uuid4(), user_id=test_user.id,
        description="Spotify", amount=Decimal("23.90"), currency="BRL",
        type="debit", frequency="monthly", day_of_month=15,
        start_date=date(2026, 1, 1), next_occurrence=date(2026, 5, 15), is_active=True,
    )
    session.add(rt)
    await session.commit()

    handler = REGISTRY["propose_cancel_recurring_transaction"].handler
    r = await handler(session=session, ctx=ctx, recurring_id=str(rt.id))
    assert r["mode"] == "deactivate"
    assert r["target"]["description"] == "Spotify"


async def test_propose_create_goal(session: AsyncSession, ctx: CallContext):
    handler = REGISTRY["propose_create_goal"].handler
    r = await handler(
        session=session, ctx=ctx,
        name="Viagem para o Japão", target_amount=10000, deadline="2026-12-31",
    )
    assert r["kind"] == "create_goal"
    assert r["proposed"]["target_amount"] == 10000.0
    assert r["proposed"]["deadline"] == "2026-12-31"
    assert r["proposed"]["initial_amount"] == 0.0


async def test_propose_create_payee_rule_unknown_category(
    session: AsyncSession, ctx: CallContext
):
    handler = REGISTRY["propose_create_payee_rule"].handler
    result = await handler(
        session=session, ctx=ctx,
        match_pattern="UBER",
        category_id=str(uuid.uuid4()),
    )
    assert result["error"] == "category not found"


# --- search_knowledge_base ------------------------------------------------

async def test_search_knowledge_base_requires_agent_id(
    session: AsyncSession, test_user
):
    """Without agent_id in context, the tool refuses (covers a misconfigured caller)."""
    handler = REGISTRY["search_knowledge_base"].handler
    bare_ctx = CallContext(user_id=test_user.id)  # no agent_id
    result = await handler(session=session, ctx=bare_ctx, query="anything")
    assert "error" in result
    assert "agent_id" in result["error"]


# --- _can_apply gate -------------------------------------------------------
# Authorization-critical: writes must only happen when the caller is external
# AND set apply=True. Internal callers never write through propose_* tools.

def test_can_apply_truth_table(test_user):
    from mcp_server.tools.proposals import _can_apply

    internal = CallContext(user_id=test_user.id, external=False)
    external = CallContext(user_id=test_user.id, external=True)

    assert _can_apply(internal, apply=False) is False
    assert _can_apply(internal, apply=True) is False  # internal+apply still blocked
    assert _can_apply(external, apply=False) is False
    assert _can_apply(external, apply=True) is True


async def test_propose_categorize_internal_apply_does_not_write(
    session: AsyncSession, test_user, test_transactions, test_categories
):
    """Internal callers (Securo's own runtime) must never mutate, even if
    apply=True is somehow passed through."""
    from sqlalchemy import select
    from app.models.transaction import Transaction

    handler = REGISTRY["propose_categorize"].handler
    internal_ctx = CallContext(user_id=test_user.id, external=False)
    tx = test_transactions[3]  # uncategorized PIX RECEBIDO
    target = test_categories[0]
    assert tx.category_id is None

    result = await handler(
        session=session, ctx=internal_ctx,
        transaction_ids=[str(tx.id)],
        category_id=str(target.id),
        apply=True,
    )
    assert "applied" not in result  # preview only

    refreshed = (await session.execute(
        select(Transaction).where(Transaction.id == tx.id)
    )).scalar_one()
    assert refreshed.category_id is None


async def test_propose_categorize_external_no_apply_returns_preview(
    session: AsyncSession, test_user, test_transactions, test_categories
):
    """External caller without apply=True still gets a preview, no write."""
    from sqlalchemy import select
    from app.models.transaction import Transaction

    handler = REGISTRY["propose_categorize"].handler
    external_ctx = CallContext(user_id=test_user.id, external=True)
    tx = test_transactions[3]
    target = test_categories[0]

    result = await handler(
        session=session, ctx=external_ctx,
        transaction_ids=[str(tx.id)],
        category_id=str(target.id),
        apply=False,
    )
    assert "applied" not in result

    refreshed = (await session.execute(
        select(Transaction).where(Transaction.id == tx.id)
    )).scalar_one()
    assert refreshed.category_id is None


async def test_propose_categorize_external_apply_writes(
    session: AsyncSession, test_user, test_transactions, test_categories
):
    """External caller with apply=True commits the change."""
    from sqlalchemy import select
    from app.models.transaction import Transaction

    handler = REGISTRY["propose_categorize"].handler
    external_ctx = CallContext(user_id=test_user.id, external=True)
    tx = test_transactions[3]
    target = test_categories[0]

    result = await handler(
        session=session, ctx=external_ctx,
        transaction_ids=[str(tx.id)],
        category_id=str(target.id),
        apply=True,
    )
    assert result.get("applied") is True
    assert result.get("updated_count") == 1

    refreshed = (await session.execute(
        select(Transaction).where(Transaction.id == tx.id)
    )).scalar_one()
    assert refreshed.category_id == target.id


# --- Apply mode for the remaining propose_* tools --------------------------
# One happy-path test per tool to catch regressions in the per-service write
# wiring. The _can_apply gate is shared across all of them and is already
# exercised by test_can_apply_truth_table + the propose_categorize trio.

def test_every_propose_tool_advertises_apply_parameter():
    """Schema contract: every propose_* tool must expose `apply` in its
    JSON Schema so external clients can opt into write mode."""
    for name, spec in REGISTRY.items():
        if not name.startswith("propose_"):
            continue
        assert "apply" in spec.parameters["properties"], (
            f"{name} is missing the `apply` parameter"
        )
        assert spec.parameters["properties"]["apply"]["type"] == "boolean"
        assert spec.parameters["properties"]["apply"].get("default") is False


async def test_propose_create_category_external_apply_writes(
    session: AsyncSession, test_user
):
    from sqlalchemy import select
    from app.models.category import Category

    handler = REGISTRY["propose_create_category"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        name="Doações", icon="heart", color="#EF4444",
        apply=True,
    )
    assert result.get("applied") is True
    new_id = uuid.UUID(result["id"])

    row = (await session.execute(
        select(Category).where(Category.id == new_id, Category.user_id == test_user.id)
    )).scalar_one()
    assert row.name == "Doações"
    assert row.icon == "heart"


async def test_propose_create_category_external_apply_blocks_collision(
    session: AsyncSession, test_user, test_categories
):
    """When the name collides with an existing category, apply must NOT
    create a duplicate — the preview already flagged it."""
    from sqlalchemy import select, func
    from app.models.category import Category

    handler = REGISTRY["propose_create_category"].handler
    ctx = CallContext(user_id=test_user.id, external=True)
    existing = test_categories[0]

    before = (await session.execute(
        select(func.count()).select_from(Category).where(Category.user_id == test_user.id)
    )).scalar_one()

    result = await handler(
        session=session, ctx=ctx,
        name=existing.name,
        apply=True,
    )
    assert "applied" not in result
    assert "error" in result

    after = (await session.execute(
        select(func.count()).select_from(Category).where(Category.user_id == test_user.id)
    )).scalar_one()
    assert after == before


async def test_propose_create_budget_external_apply_writes(
    session: AsyncSession, test_user, test_categories
):
    from datetime import date
    from sqlalchemy import select
    from app.models.budget import Budget

    handler = REGISTRY["propose_create_budget"].handler
    ctx = CallContext(user_id=test_user.id, external=True)
    cat = test_categories[0]

    result = await handler(
        session=session, ctx=ctx,
        category_id=str(cat.id),
        month=date.today().replace(day=1).isoformat(),
        amount=500.0,
        apply=True,
    )
    assert result.get("applied") is True

    row = (await session.execute(
        select(Budget).where(Budget.id == uuid.UUID(result["id"]))
    )).scalar_one()
    assert row.category_id == cat.id
    assert float(row.amount) == 500.0


async def test_propose_create_transaction_external_apply_writes(
    session: AsyncSession, test_user, test_account, test_categories
):
    from sqlalchemy import select
    from app.models.transaction import Transaction

    handler = REGISTRY["propose_create_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        description="Sushi delivery",
        amount=78.50,
        type="debit",
        account_id=str(test_account.id),
        category_id=str(test_categories[0].id),
        apply=True,
    )
    assert result.get("applied") is True

    row = (await session.execute(
        select(Transaction).where(Transaction.id == uuid.UUID(result["id"]))
    )).scalar_one()
    assert row.description == "Sushi delivery"
    assert float(row.amount) == 78.50
    assert row.account_id == test_account.id


async def test_propose_create_recurring_transaction_external_apply_writes(
    session: AsyncSession, test_user, test_account
):
    from sqlalchemy import select
    from app.models.recurring_transaction import RecurringTransaction

    handler = REGISTRY["propose_create_recurring_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        description="Netflix",
        amount=55.90,
        type="debit",
        frequency="monthly",
        day_of_month=10,
        account_id=str(test_account.id),
        weekend_adjustment="next_monday",
        apply=True,
    )
    assert result.get("applied") is True

    row = (await session.execute(
        select(RecurringTransaction).where(
            RecurringTransaction.id == uuid.UUID(result["id"])
        )
    )).scalar_one()
    assert row.description == "Netflix"
    assert row.frequency == "monthly"
    assert row.day_of_month == 10
    assert row.weekend_adjustment == "next_monday"


async def test_propose_update_recurring_transaction_external_apply_writes(
    session: AsyncSession, test_user, test_account
):
    """Seed a recurring tx directly, then drive an update via apply=True."""
    from datetime import date
    from decimal import Decimal
    from app.models.recurring_transaction import RecurringTransaction

    rt = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=test_account.id,
        description="Spotify",
        amount=Decimal("21.90"),
        currency="BRL",
        type="debit",
        frequency="monthly",
        day_of_month=15,
        start_date=date.today(),
        next_occurrence=date.today(),
        is_active=True,
    )
    session.add(rt)
    await session.commit()

    handler = REGISTRY["propose_update_recurring_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        recurring_id=str(rt.id),
        amount=27.90,
        weekend_adjustment="previous_friday",
        apply=True,
    )
    assert result.get("applied") is True

    await session.refresh(rt)
    assert float(rt.amount) == 27.90
    assert rt.weekend_adjustment == "previous_friday"


async def test_propose_cancel_recurring_transaction_deactivate_apply(
    session: AsyncSession, test_user, test_account
):
    """The default (and recommended) cancel mode flips is_active to False
    rather than deleting the row."""
    from datetime import date
    from decimal import Decimal
    from app.models.recurring_transaction import RecurringTransaction

    rt = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=test_account.id,
        description="Old subscription",
        amount=Decimal("10.00"),
        currency="BRL",
        type="debit",
        frequency="monthly",
        day_of_month=1,
        start_date=date.today(),
        next_occurrence=date.today(),
        is_active=True,
    )
    session.add(rt)
    await session.commit()

    handler = REGISTRY["propose_cancel_recurring_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        recurring_id=str(rt.id),
        mode="deactivate",
        apply=True,
    )
    assert result.get("applied") is True
    assert result.get("is_active") is False

    await session.refresh(rt)
    assert rt.is_active is False


async def test_propose_cancel_recurring_transaction_delete_apply(
    session: AsyncSession, test_user, test_account
):
    """The 'delete' mode removes the row entirely."""
    from datetime import date
    from decimal import Decimal
    from sqlalchemy import select
    from app.models.recurring_transaction import RecurringTransaction

    rt = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        account_id=test_account.id,
        description="Throwaway",
        amount=Decimal("5.00"),
        currency="BRL",
        type="debit",
        frequency="monthly",
        day_of_month=1,
        start_date=date.today(),
        next_occurrence=date.today(),
        is_active=True,
    )
    session.add(rt)
    await session.commit()
    rt_id = rt.id

    handler = REGISTRY["propose_cancel_recurring_transaction"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        recurring_id=str(rt_id),
        mode="delete",
        apply=True,
    )
    assert result.get("applied") is True
    assert result.get("deleted") is True

    gone = (await session.execute(
        select(RecurringTransaction).where(RecurringTransaction.id == rt_id)
    )).scalar_one_or_none()
    assert gone is None


async def test_propose_create_goal_external_apply_writes(
    session: AsyncSession, test_user
):
    from sqlalchemy import select
    from app.models.goal import Goal

    handler = REGISTRY["propose_create_goal"].handler
    ctx = CallContext(user_id=test_user.id, external=True)

    result = await handler(
        session=session, ctx=ctx,
        name="Travel fund",
        target_amount=10000.0,
        currency="BRL",
        apply=True,
    )
    assert result.get("applied") is True

    row = (await session.execute(
        select(Goal).where(Goal.id == uuid.UUID(result["id"]))
    )).scalar_one()
    assert row.name == "Travel fund"
    assert float(row.target_amount) == 10000.0


async def test_propose_create_payee_rule_external_apply_writes(
    session: AsyncSession, test_user, test_categories
):
    """The rule wrapper translates (match_pattern, category_id) into the
    conditions/actions shape RuleCreate expects."""
    from sqlalchemy import select
    from app.models.rule import Rule

    handler = REGISTRY["propose_create_payee_rule"].handler
    ctx = CallContext(user_id=test_user.id, external=True)
    cat = test_categories[0]

    result = await handler(
        session=session, ctx=ctx,
        match_pattern="UBER",
        category_id=str(cat.id),
        apply=True,
    )
    assert result.get("applied") is True

    row = (await session.execute(
        select(Rule).where(Rule.id == uuid.UUID(result["id"]))
    )).scalar_one()
    assert any(c.get("value") == "UBER" for c in row.conditions)
    assert any(a.get("value") == str(cat.id) for a in row.actions)


# --- Manual Asset MCP Proposal Tools (#1260) -------------------------------


async def test_propose_create_asset_manual_and_growth_and_refusals(
    session: AsyncSession, test_user, test_workspace
):
    from sqlalchemy import select
    from app.models.asset import Asset
    from app.models.asset_group import AssetGroup
    from app.models.asset_value import AssetValue
    from app.models.workspace import Workspace

    other_ws = Workspace(id=uuid.uuid4(), name="OtherAsset", kind="personal", default_currency="USD", locale="en")
    session.add(other_ws)
    await session.flush()
    other_group = AssetGroup(id=uuid.uuid4(), user_id=test_user.id, workspace_id=other_ws.id, name="ForeignWallet")
    my_group = AssetGroup(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="RealEstate")
    session.add_all([other_group, my_group])
    await session.commit()

    handler = REGISTRY["propose_create_asset"].handler
    ext_ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)

    # market_price refused
    assert "market_price" in (
        await handler(
            session=session, ctx=ext_ctx, name="AAPL", type="stock", valuation_method="market_price"
        )
    )["error"]

    # cross-workspace group refused
    assert "group not found" in (
        await handler(
            session=session, ctx=ext_ctx, name="Flat", type="real_estate", group_id=str(other_group.id)
        )
    )["error"]

    # growth_rule requires growth fields
    assert "growth_type" in (
        await handler(
            session=session, ctx=ext_ctx, name="CDB", type="investment", valuation_method="growth_rule"
        )
    )["error"]

    # out-of-range units rejected before building a create preview
    oversized_units = await handler(
        session=session,
        ctx=ext_ctx,
        name="Huge Holding",
        type="valuable",
        currency="BRL",
        units=1_000_000_000.0,
    )
    assert "error" in oversized_units
    assert "units" in oversized_units["error"]
    assert "kind" not in oversized_units

    # valid create preview without apply writes neither asset nor initial snapshot
    preview = await handler(
        session=session,
        ctx=ext_ctx,
        name="Apartment",
        type="real_estate",
        currency="BRL",
        current_value=500000.0,
        units=1.0,
        purchase_date="2025-01-15",
        purchase_price=450000.0,
        group_id=str(my_group.id),
    )
    assert "error" not in preview
    assert preview.get("applied") is None
    assert preview["kind"] == "create_asset"
    assert preview["proposed"]["units"] == 1.0
    assert (
        await session.execute(select(Asset).where(Asset.workspace_id == test_workspace.id))
    ).scalars().all() == []
    assert (
        await session.execute(select(AssetValue).where(AssetValue.workspace_id == test_workspace.id))
    ).scalars().all() == []

    # manual create apply writes the asset and initial snapshot
    created = await handler(
        session=session,
        ctx=ext_ctx,
        name="Apartment",
        type="real_estate",
        currency="BRL",
        current_value=500000.0,
        units=1.0,
        purchase_date="2025-01-15",
        purchase_price=450000.0,
        group_id=str(my_group.id),
        apply=True,
    )
    assert created.get("applied") is True
    assert created["kind"] == "create_asset"
    asset_row = (await session.execute(select(Asset).where(Asset.id == uuid.UUID(created["id"])))).scalar_one()
    assert asset_row.name == "Apartment"
    assert asset_row.units == Decimal("1.000000")
    assert asset_row.group_id == my_group.id
    assert asset_row.purchase_price == Decimal("450000.00")
    created_values = (
        await session.execute(select(AssetValue).where(AssetValue.asset_id == asset_row.id))
    ).scalars().all()
    assert len(created_values) == 1
    assert created_values[0].amount == Decimal("500000.000000")

    # growth_rule apply + name_collision check
    growth = await handler(
        session=session,
        ctx=ext_ctx,
        name="apartment",
        type="investment",
        currency="BRL",
        valuation_method="growth_rule",
        purchase_price=10000.0,
        purchase_date="2026-01-01",
        growth_type="percentage",
        growth_rate=1.0,
        growth_frequency="monthly",
        apply=True,
    )
    assert growth.get("applied") is True
    assert growth["name_collision"]["name"] == "Apartment"


async def test_propose_update_and_archive_assets_and_refusals(
    session: AsyncSession, test_user, test_workspace
):
    from app.models.asset import Asset
    from app.models.asset_group import AssetGroup
    from app.models.asset_transaction import AssetTransaction

    group = AssetGroup(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Wallet")
    manual_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Gold Coin",
        type="valuable",
        currency="BRL",
        valuation_method="manual",
        purchase_price=Decimal("1000.00"),
        purchase_date=date(2025, 1, 1),
        group_id=group.id,
        source="manual",
    )
    market_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Apple",
        type="stock",
        currency="USD",
        valuation_method="market_price",
        ticker="AAPL",
        source="manual",
    )
    synced_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Synced CDB",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
    )
    ledger_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ledger Fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        source="manual",
    )
    session.add_all([group, manual_asset, market_asset, synced_asset, ledger_asset])
    await session.flush()
    session.add(
        AssetTransaction(
            id=uuid.uuid4(),
            asset_id=ledger_asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("10"),
            price=Decimal("100"),
            fee=Decimal("0"),
            date=date(2025, 1, 1),
            source="manual",
        )
    )
    await session.commit()

    ext_ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)
    update_h = REGISTRY["propose_update_asset"].handler
    archive_h = REGISTRY["propose_archive_assets"].handler

    # Refusals on update
    assert "market-priced" in (await update_h(session=session, ctx=ext_ctx, asset_id=str(market_asset.id), name="X"))["error"]
    assert "synced" in (await update_h(session=session, ctx=ext_ctx, asset_id=str(synced_asset.id), name="X"))["error"]
    assert "ledger-backed" in (await update_h(session=session, ctx=ext_ctx, asset_id=str(ledger_asset.id), name="X"))["error"]

    # Out-of-range sell_price is rejected with bounded_money before building a preview
    from app.core.money import MAX_MONEY_AMOUNT

    too_large_sell = await update_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_asset.id),
        sell_price=10_000_000_000_000.0,
        apply=False,
    )
    assert "error" in too_large_sell
    assert str(MAX_MONEY_AMOUNT) in too_large_sell["error"]
    assert "kind" not in too_large_sell

    too_large_units = await update_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_asset.id),
        units=1_000_000_000.0,
        apply=False,
    )
    assert "error" in too_large_units
    assert "units" in too_large_units["error"]
    assert "kind" not in too_large_units

    zero_sell = await update_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_asset.id),
        sell_price=0.0,
        apply=False,
    )
    assert zero_sell.get("error") is None
    assert zero_sell["kind"] == "update_asset"
    assert zero_sell["changes"]["sell_price"] == 0.0

    # Update name and ungroup (group_id="")
    updated = await update_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_asset.id),
        name="Silver Coin",
        group_id="",
        apply=True,
    )
    assert updated.get("applied") is True
    await session.refresh(manual_asset)
    assert manual_asset.name == "Silver Coin"
    assert manual_asset.group_id is None

    # Archive refuses market/synced/ledger
    assert "market-priced" in (
        await archive_h(session=session, ctx=ext_ctx, asset_ids=[str(manual_asset.id), str(market_asset.id)])
    )["error"]
    assert "synced" in (
        await archive_h(session=session, ctx=ext_ctx, asset_ids=[str(synced_asset.id)])
    )["error"]
    assert "ledger-backed" in (
        await archive_h(session=session, ctx=ext_ctx, asset_ids=[str(ledger_asset.id)])
    )["error"]

    # Archive manual asset + missing_ids handling
    missing_id = str(uuid.uuid4())
    archived = await archive_h(
        session=session,
        ctx=ext_ctx,
        asset_ids=[str(manual_asset.id), missing_id],
        is_archived=True,
        apply=True,
    )
    assert archived.get("applied") is True
    assert archived["updated_count"] == 1
    assert archived["asset_ids"] == [str(manual_asset.id)]
    assert archived["missing_ids"] == [missing_id]
    await session.refresh(manual_asset)
    assert manual_asset.is_archived is True

    # Preview and unauthorized apply still refuse when nothing needs changing,
    # while an authorized direct apply=True retry reaches the locked service and
    # returns applied=True with updated_count=0.
    noop_preview = await archive_h(
        session=session,
        ctx=ext_ctx,
        asset_ids=[str(manual_asset.id)],
        is_archived=True,
        apply=False,
    )
    assert "already have that archive state" in noop_preview["error"]

    in_app_ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=False)
    unauth_retry = await archive_h(
        session=session,
        ctx=in_app_ctx,
        asset_ids=[str(manual_asset.id)],
        is_archived=True,
        apply=True,
    )
    assert "already have that archive state" in unauth_retry["error"]

    from unittest.mock import patch
    from app.services import asset_service

    with patch(
        "app.services.asset_service.set_assets_archived",
        wraps=asset_service.set_assets_archived,
    ) as spy_archive:
        retry_archived = await archive_h(
            session=session,
            ctx=ext_ctx,
            asset_ids=[str(manual_asset.id)],
            is_archived=True,
            apply=True,
        )
    assert retry_archived.get("error") is None
    assert retry_archived.get("applied") is True
    assert retry_archived["updated_count"] == 0
    assert retry_archived["asset_ids"] == [str(manual_asset.id)]
    spy_archive.assert_awaited_once()

    # Preview keeps `affected` as only assets needing change, while `asset_ids`
    # carries every matched asset ID so browser Apply matches direct apply.
    second_manual = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Gold Watch",
        type="valuable",
        currency="USD",
        valuation_method="manual",
        source="manual",
        is_archived=False,
    )
    session.add(second_manual)
    await session.commit()

    mixed_preview = await archive_h(
        session=session,
        ctx=ext_ctx,
        asset_ids=[str(manual_asset.id), str(second_manual.id)],
        is_archived=True,
        apply=False,
    )
    assert mixed_preview.get("error") is None
    assert mixed_preview["affected_count"] == 1
    assert [a["id"] for a in mixed_preview["affected"]] == [str(second_manual.id)]
    assert mixed_preview["asset_ids"] == [str(manual_asset.id), str(second_manual.id)]


async def test_propose_asset_purchase_backfill_and_refusals(
    session: AsyncSession, test_user, test_workspace
):
    from sqlalchemy import select
    from app.models.asset import Asset
    from app.models.asset_transaction import AssetTransaction
    from app.models.asset_value import AssetValue
    from app.models.fx_rate import FxRate

    manual_usd = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Watch",
        type="valuable",
        currency="USD",
        valuation_method="manual",
        source="manual",
    )
    market_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="MSFT",
        type="stock",
        currency="USD",
        valuation_method="market_price",
        ticker="MSFT",
        source="manual",
    )
    synced_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Synced",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
    )
    ledger_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ledger",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="manual",
    )
    session.add_all([manual_usd, market_asset, synced_asset, ledger_asset])
    await session.flush()
    session.add(
        AssetTransaction(
            id=uuid.uuid4(),
            asset_id=ledger_asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("1"),
            price=Decimal("50"),
            fee=Decimal("0"),
            date=date(2025, 2, 1),
            source="manual",
        )
    )
    session.add(
        FxRate(base_currency="USD", quote_currency="BRL", date=date(2025, 3, 1), rate=Decimal("5.000000"), source="test")
    )
    await session.commit()

    ext_ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)
    backfill_h = REGISTRY["propose_asset_purchase_backfill"].handler

    # Explicit refusals: market-priced, ledger-backed, synced
    assert "market-priced" in (
        await backfill_h(session=session, ctx=ext_ctx, asset_id=str(market_asset.id), purchase_price=100.0)
    )["error"]
    assert "ledger-backed" in (
        await backfill_h(session=session, ctx=ext_ctx, asset_id=str(ledger_asset.id), purchase_price=100.0)
    )["error"]
    assert "synced" in (
        await backfill_h(session=session, ctx=ext_ctx, asset_id=str(synced_asset.id), purchase_price=100.0)
    )["error"]

    # Duplicate value dates refused
    dup = await backfill_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_usd.id),
        values=[{"date": "2025-03-01", "amount": 1000.0}, {"date": "2025-03-01", "amount": 1100.0}],
    )
    assert "duplicate value date" in dup["error"]

    # Out-of-range purchase_price is rejected before building a backfill preview
    from app.core.money import MAX_MONEY_AMOUNT

    too_large_preview = await backfill_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_usd.id),
        purchase_price=10_000_000_000_000.0,
        apply=False,
    )
    assert "error" in too_large_preview
    assert str(MAX_MONEY_AMOUNT) in too_large_preview["error"]
    assert "kind" not in too_large_preview

    # 1. Dry-run preview (apply omitted / False) must leave DB untouched
    valid_backfill_kwargs = dict(
        asset_id=str(manual_usd.id),
        purchase_date="2025-03-01",
        purchase_price=2000.0,
        values=[
            {"date": "2025-03-01", "amount": 2000.0},
            {"date": "2025-06-01", "amount": 2300.0},
        ],
    )
    preview = await backfill_h(session=session, ctx=ext_ctx, **valid_backfill_kwargs)
    assert preview.get("applied") is not True
    assert preview["kind"] == "asset_purchase_backfill"
    await session.refresh(manual_usd)
    assert manual_usd.purchase_date is None
    assert manual_usd.purchase_price is None
    assert (
        await session.execute(select(AssetValue).where(AssetValue.asset_id == manual_usd.id))
    ).scalars().all() == []

    # 2. Viewer role with apply=True must be denied (no DB writes)
    viewer_ctx = CallContext(
        user_id=test_user.id, workspace_id=test_workspace.id, external=True, role="viewer"
    )
    viewer_res = await backfill_h(
        session=session, ctx=viewer_ctx, **valid_backfill_kwargs, apply=True
    )
    assert viewer_res.get("applied") is not True
    await session.refresh(manual_usd)
    assert manual_usd.purchase_date is None
    assert manual_usd.purchase_price is None
    assert (
        await session.execute(select(AssetValue).where(AssetValue.asset_id == manual_usd.id))
    ).scalars().all() == []

    # 3. Writer with apply=True commits metadata + snapshots
    applied = await backfill_h(
        session=session, ctx=ext_ctx, **valid_backfill_kwargs, apply=True
    )
    assert applied.get("applied") is True
    assert applied["values_created"] == 2

    await session.refresh(manual_usd)
    assert manual_usd.purchase_date == date(2025, 3, 1)
    assert manual_usd.purchase_price == Decimal("2000.00")
    assert manual_usd.purchase_price_primary == Decimal("10000.00")

    vals = (
        await session.execute(
            select(AssetValue).where(AssetValue.asset_id == manual_usd.id).order_by(AssetValue.date)
        )
    ).scalars().all()
    assert len(vals) == 2
    assert all(v.workspace_id == test_workspace.id and v.source == "manual" for v in vals)
    assert [(v.date, v.amount) for v in vals] == [
        (date(2025, 3, 1), Decimal("2000.000000")),
        (date(2025, 6, 1), Decimal("2300.000000")),
    ]

    # 4. Retrying the exact same backfill is idempotent (skips stored (date, amount))
    retry = await backfill_h(
        session=session, ctx=ext_ctx, **valid_backfill_kwargs, apply=True
    )
    assert retry.get("applied") is True
    assert retry["values_created"] == 0
    assert len(
        (
            await session.execute(select(AssetValue).where(AssetValue.asset_id == manual_usd.id))
        ).scalars().all()
    ) == 2

    # 5. Distinct 6th-decimal amount on an existing date is preserved, then deduped on retry
    distinct_res = await backfill_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_usd.id),
        values=[{"date": "2025-03-01", "amount": 2000.000001}],
        apply=True,
    )
    assert distinct_res.get("applied") is True
    assert distinct_res["values_created"] == 1
    distinct_retry = await backfill_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(manual_usd.id),
        values=[{"date": "2025-03-01", "amount": 2000.000001}],
        apply=True,
    )
    assert distinct_retry.get("applied") is True
    assert distinct_retry["values_created"] == 0
    stored_vals = (
        await session.execute(
            select(AssetValue)
            .where(AssetValue.asset_id == manual_usd.id, AssetValue.date == date(2025, 3, 1))
            .order_by(AssetValue.amount)
        )
    ).scalars().all()
    assert [v.amount for v in stored_vals] == [
        Decimal("2000.000000"),
        Decimal("2000.000001"),
    ]


async def test_propose_create_and_update_asset_accept_negative_growth_rate(
    session: AsyncSession, test_user, test_workspace
):
    """Depreciating growth-rule assets (e.g. vehicles at -10%/yr) must be allowed."""
    from app.models.asset import Asset

    ext_ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)
    create_h = REGISTRY["propose_create_asset"].handler
    update_h = REGISTRY["propose_update_asset"].handler

    created = await create_h(
        session=session,
        ctx=ext_ctx,
        name="Family Car",
        type="vehicle",
        currency="USD",
        valuation_method="growth_rule",
        purchase_date="2026-01-01",
        purchase_price=30000.0,
        growth_type="percentage",
        growth_rate=-10.0,
        growth_frequency="yearly",
        apply=True,
    )
    assert created.get("applied") is True, created
    assert created["proposed"]["growth_rate"] == -10.0
    asset_id = uuid.UUID(created["id"])

    asset = await session.get(Asset, asset_id)
    assert asset is not None
    assert asset.growth_rate == Decimal("-10.0")

    updated = await update_h(
        session=session,
        ctx=ext_ctx,
        asset_id=str(asset_id),
        growth_rate=-12.5,
        apply=True,
    )
    assert updated.get("applied") is True, updated
    assert updated["changes"]["growth_rate"] == -12.5
    await session.refresh(asset)
    assert asset.growth_rate == Decimal("-12.5")

    # Non-negative monetary fields still reject negatives
    bad_price = await create_h(
        session=session,
        ctx=ext_ctx,
        name="Bad Car",
        type="vehicle",
        purchase_price=-500.0,
    )
    assert "cannot be negative" in bad_price["error"]


async def test_asset_update_date_validation_and_atomic_rest_routes(
    client,
    auth_headers,
    viewer_auth_headers,
    session: AsyncSession,
    test_user,
    test_workspace,
):
    """Service-level date validation rejects purchase_date > sell_date, and
    atomic archive/backfill REST endpoints enforce write gates and rollback."""
    from sqlalchemy import select
    from app.models.asset import Asset
    from app.models.asset_value import AssetValue


    manual_a = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Gold Coin",
        type="valuable",
        currency="USD",
        valuation_method="manual",
        source="manual",
        purchase_date=date(2025, 1, 10),
        sell_date=date(2025, 6, 10),
    )
    market_b = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="AAPL",
        type="stock",
        currency="USD",
        valuation_method="market_price",
        ticker="AAPL",
        source="manual",
    )
    session.add_all([manual_a, market_b])
    await session.commit()

    # Partial PATCH moving purchase_date past stored sell_date is rejected (422)
    bad_patch = await client.patch(
        f"/api/assets/{manual_a.id}",
        headers=auth_headers,
        json={"purchase_date": "2025-07-01"},
    )
    assert bad_patch.status_code == 422
    assert "purchase_date cannot be after sell_date" in bad_patch.json()["detail"]
    await session.refresh(manual_a)
    assert manual_a.purchase_date == date(2025, 1, 10)

    # Unrelated rename on an asset with pre-existing inverted legacy dates is still allowed
    legacy = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Legacy Inverted",
        type="valuable",
        currency="USD",
        valuation_method="manual",
        source="manual",
        purchase_date=date(2025, 7, 1),
        sell_date=date(2025, 6, 1),
    )
    session.add(legacy)
    await session.commit()
    rename_legacy = await client.patch(
        f"/api/assets/{legacy.id}",
        headers=auth_headers,
        json={"name": "Legacy Renamed"},
    )
    assert rename_legacy.status_code == 200
    assert rename_legacy.json()["name"] == "Legacy Renamed"

    # Full edit-form PATCH resending the same unchanged inverted legacy dates also succeeds
    full_form_legacy = await client.patch(
        f"/api/assets/{legacy.id}",
        headers=auth_headers,
        json={
            "name": "Legacy Full Form",
            "purchase_date": "2025-07-01",
            "sell_date": "2025-06-01",
        },
    )
    assert full_form_legacy.status_code == 200
    assert full_form_legacy.json()["name"] == "Legacy Full Form"

    # Actually changing either date while leaving the pair inverted is still rejected (422)
    changed_purchase_legacy = await client.patch(
        f"/api/assets/{legacy.id}",
        headers=auth_headers,
        json={"purchase_date": "2025-07-02", "sell_date": "2025-06-01"},
    )
    assert changed_purchase_legacy.status_code == 422
    assert "purchase_date cannot be after sell_date" in changed_purchase_legacy.json()["detail"]

    changed_sell_legacy = await client.patch(
        f"/api/assets/{legacy.id}",
        headers=auth_headers,
        json={"purchase_date": "2025-07-01", "sell_date": "2025-05-31"},
    )
    assert changed_sell_legacy.status_code == 422
    assert "purchase_date cannot be after sell_date" in changed_sell_legacy.json()["detail"]

    # Snapshot amount exceeding asset_values.amount column ceiling returns 422
    from app.core.money import MAX_MONEY_AMOUNT, max_asset_value
    from app.services import asset_service

    too_big_snapshot = max_asset_value() + Decimal("0.0000004")
    overflow_backfill = await client.post(
        f"/api/assets/{manual_a.id}/backfill",
        headers=auth_headers,
        json={"values": [{"date": "2025-02-01", "amount": str(too_big_snapshot)}]},
    )
    assert overflow_backfill.status_code == 422
    assert str(max_asset_value()) in str(overflow_backfill.json()["detail"])

    # Direct service apply enforces the same pre-rounding ceiling as REST
    with pytest.raises(ValueError, match=str(max_asset_value())):
        await asset_service.backfill_asset_purchase_history(
            session,
            manual_a.id,
            test_workspace.id,
            test_user.id,
            values=[(date(2025, 2, 1), too_big_snapshot)],
        )
    await session.rollback()

    # Same-currency purchase_price exceeding Numeric(15, 2) ceiling returns 422 (not 500)
    too_big_price = MAX_MONEY_AMOUNT + Decimal("0.01")
    overflow_price_backfill = await client.post(
        f"/api/assets/{manual_a.id}/backfill",
        headers=auth_headers,
        json={"purchase_price": str(too_big_price)},
    )
    assert overflow_price_backfill.status_code == 422
    assert str(MAX_MONEY_AMOUNT) in str(overflow_price_backfill.json()["detail"])
    await session.refresh(manual_a)
    assert manual_a.purchase_price is None

    # Zero purchase_price remains accepted (allow_zero=True)
    zero_price_backfill = await client.post(
        f"/api/assets/{manual_a.id}/backfill",
        headers=auth_headers,
        json={"purchase_price": "0"},
    )
    assert zero_price_backfill.status_code == 200
    await session.refresh(manual_a)
    assert manual_a.purchase_price == Decimal("0.00")
    manual_a.purchase_price = None
    await session.commit()

    # Atomic archive: protected asset in batch rejects entire batch (manual_a unchanged)
    bad_archive = await client.post(
        "/api/assets/archive",
        headers=auth_headers,
        json={"asset_ids": [str(manual_a.id), str(market_b.id)], "is_archived": True},
    )
    assert bad_archive.status_code == 422
    await session.refresh(manual_a)
    await session.refresh(market_b)
    assert manual_a.is_archived is False
    assert market_b.is_archived is False

    # Viewer forbidden on both new write routes
    assert (
        await client.post(
            "/api/assets/archive",
            headers=viewer_auth_headers,
            json={"asset_ids": [str(manual_a.id)], "is_archived": True},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/assets/{manual_a.id}/backfill",
            headers=viewer_auth_headers,
            json={"purchase_price": 500},
        )
    ).status_code == 403

    # Atomic backfill: invalid value entry rolls back purchase_price too
    bad_backfill = await client.post(
        f"/api/assets/{manual_a.id}/backfill",
        headers=auth_headers,
        json={
            "purchase_price": 999,
            "values": [
                {"date": "2025-02-01", "amount": 1000},
                {"date": "2025-02-01", "amount": 1100},
            ],
        },
    )
    assert bad_backfill.status_code == 422
    await session.refresh(manual_a)
    assert manual_a.purchase_price is None
    assert (
        await session.execute(select(AssetValue).where(AssetValue.asset_id == manual_a.id))
    ).scalars().all() == []

    # Valid atomic backfill + idempotent retry
    ok_backfill = await client.post(
        f"/api/assets/{manual_a.id}/backfill",
        headers=auth_headers,
        json={
            "purchase_price": 1000,
            "values": [{"date": "2025-02-01", "amount": "1000.001000"}],
        },
    )
    assert ok_backfill.status_code == 200
    assert ok_backfill.json()["values_created"] == 1

    retry_backfill = await client.post(
        f"/api/assets/{manual_a.id}/backfill",
        headers=auth_headers,
        json={
            "purchase_price": 1000,
            "values": [{"date": "2025-02-01", "amount": "1000.001000"}],
        },
    )
    assert retry_backfill.status_code == 200
    assert retry_backfill.json()["values_created"] == 0

    # Valid atomic archive
    ok_archive = await client.post(
        "/api/assets/archive",
        headers=auth_headers,
        json={"asset_ids": [str(manual_a.id)], "is_archived": True},
    )
    assert ok_archive.status_code == 200
    assert ok_archive.json() == {"updated_count": 1, "missing_ids": []}
    await session.refresh(manual_a)
    assert manual_a.is_archived is True

    # Already-archived existing target is a successful 0-change no-op (no missing_ids)
    noop_archive = await client.post(
        "/api/assets/archive",
        headers=auth_headers,
        json={"asset_ids": [str(manual_a.id)], "is_archived": True},
    )
    assert noop_archive.status_code == 200
    assert noop_archive.json() == {"updated_count": 0, "missing_ids": []}

    # Missing/deleted target is reported separately in missing_ids
    deleted_id = str(uuid.uuid4())
    missing_archive = await client.post(
        "/api/assets/archive",
        headers=auth_headers,
        json={"asset_ids": [deleted_id], "is_archived": True},
    )
    assert missing_archive.status_code == 200
    assert missing_archive.json() == {"updated_count": 0, "missing_ids": [deleted_id]}

    # Partial missing reports missing_ids while updating surviving targets
    partial_archive = await client.post(
        "/api/assets/archive",
        headers=auth_headers,
        json={"asset_ids": [str(manual_a.id), deleted_id], "is_archived": False},
    )
    assert partial_archive.status_code == 200
    assert partial_archive.json() == {"updated_count": 1, "missing_ids": [deleted_id]}
    await session.refresh(manual_a)
    assert manual_a.is_archived is False


async def test_asset_write_locks_refresh_stale_identity_map_rows(
    session: AsyncSession,
    test_user,
    test_workspace,
):
    """Locked selects must pass populate_existing=True so concurrent changes
    committed after an earlier load in the same session cannot bypass guards."""
    from sqlalchemy import select, update as sa_update
    from app.models.asset import Asset
    from app.schemas.asset import AssetUpdate
    from app.services import asset_service

    asset_id = uuid.uuid4()
    ws_id = test_workspace.id
    uid = test_user.id
    asset = Asset(
        id=asset_id,
        user_id=uid,
        workspace_id=ws_id,
        name="Locked Asset",
        type="valuable",
        currency="USD",
        valuation_method="manual",
        source="manual",
        purchase_date=date(2025, 1, 10),
        sell_date=date(2025, 12, 31),
    )
    session.add(asset)
    await session.commit()

    # Load into the session identity map (stale sell_date = 2025-12-31 in memory)
    loaded = (
        await session.execute(select(Asset).where(Asset.id == asset_id))
    ).scalar_one()
    assert loaded.sell_date == date(2025, 12, 31)

    # Simulate another writer moving sell_date earlier without updating ORM identity map
    await session.execute(
        sa_update(Asset)
        .where(Asset.id == asset_id)
        .values(sell_date=date(2025, 3, 1))
        .execution_options(synchronize_session=False)
    )
    assert loaded.sell_date == date(2025, 12, 31)

    with pytest.raises(ValueError, match="purchase_date cannot be after sell_date"):
        await asset_service.update_asset(
            session,
            asset_id,
            ws_id,
            uid,
            AssetUpdate(purchase_date=date(2025, 4, 1)),
        )
    await session.rollback()

    # Re-apply the out-of-band update and verify backfill_asset_purchase_history refreshes too
    loaded = (
        await session.execute(select(Asset).where(Asset.id == asset_id))
    ).scalar_one()
    assert loaded.sell_date == date(2025, 12, 31)
    await session.execute(
        sa_update(Asset)
        .where(Asset.id == asset_id)
        .values(sell_date=date(2025, 3, 1))
        .execution_options(synchronize_session=False)
    )
    with pytest.raises(ValueError, match="purchase_date cannot be after sell_date"):
        await asset_service.backfill_asset_purchase_history(
            session,
            asset_id,
            ws_id,
            uid,
            purchase_date=date(2025, 4, 1),
        )


async def test_asset_backfill_and_patch_uncached_fx_overflow_is_atomic(
    client,
    auth_headers,
    session: AsyncSession,
    test_user,
    test_workspace,
):
    """Pre-warming FX rates before locking/mutating ensures an uncached
    sync_rates() commit cannot persist half of a rejected backfill or
    date-only PATCH when primary-currency conversion overflows."""
    from unittest.mock import patch

    from sqlalchemy import select
    from app.models.asset import Asset
    from app.models.asset_value import AssetValue
    from app.models.fx_rate import FxRate

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    asset_id = uuid.uuid4()
    asset = Asset(
        id=asset_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="USD Foreign Holding",
        type="valuable",
        currency="USD",
        valuation_method="manual",
        source="manual",
        purchase_date=date(2020, 1, 1),
        purchase_price=Decimal("100.00"),
    )
    session.add(asset)
    await session.commit()

    synced_dates: list[date] = []

    async def fake_sync_rates(db: AsyncSession, target: date) -> int:
        # Mirror real fx_rate_service.sync_rates(): upsert FX rate and commit
        # the shared session.
        synced_dates.append(target)
        db.add(
            FxRate(
                base_currency="USD",
                quote_currency="BRL",
                date=target,
                rate=Decimal("5.0000000000"),
                source="test",
            )
        )
        await db.commit()
        return 1

    with patch("app.services.fx_rate_service.sync_rates", side_effect=fake_sync_rates):
        # 1. Backfill with uncached FX date and overflowing conversion (3e12 * 5 > 1e13)
        bad_backfill = await client.post(
            f"/api/assets/{asset_id}/backfill",
            headers=auth_headers,
            json={
                "purchase_date": "2021-06-01",
                "purchase_price": "3000000000000",
                "values": [{"date": "2021-06-01", "amount": "500"}],
            },
        )
        assert bad_backfill.status_code == 422, bad_backfill.text
        assert date(2021, 6, 1) in synced_dates

        session.expire_all()
        stored = await session.get(Asset, asset_id)
        assert stored is not None
        assert stored.purchase_date == date(2020, 1, 1)
        assert stored.purchase_price == Decimal("100.00")
        assert stored.purchase_price_primary is None
        assert (
            await session.execute(select(AssetValue).where(AssetValue.asset_id == asset_id))
        ).scalars().all() == []

        # 2. Date-only PATCH on an asset whose existing purchase_price overflows BRL
        stored.purchase_price = Decimal("3000000000000.00")
        await session.commit()

        bad_patch = await client.patch(
            f"/api/assets/{asset_id}",
            headers=auth_headers,
            json={"purchase_date": "2021-07-01"},
        )
        assert bad_patch.status_code == 422, bad_patch.text
        assert date(2021, 7, 1) in synced_dates

        session.expire_all()
        stored = await session.get(Asset, asset_id)
        assert stored is not None
        assert stored.purchase_date == date(2020, 1, 1)
        assert stored.purchase_price == Decimal("3000000000000.00")
        assert stored.purchase_price_primary is None

        # 3. Control: valid foreign-currency backfill with uncached FX date succeeds
        ok_backfill = await client.post(
            f"/api/assets/{asset_id}/backfill",
            headers=auth_headers,
            json={
                "purchase_date": "2021-08-01",
                "purchase_price": "1000",
                "values": [{"date": "2021-08-01", "amount": "1200"}],
            },
        )
        assert ok_backfill.status_code == 200, ok_backfill.text
        assert date(2021, 8, 1) in synced_dates

        session.expire_all()
        stored = await session.get(Asset, asset_id)
        assert stored is not None
        assert stored.purchase_date == date(2021, 8, 1)
        assert stored.purchase_price == Decimal("1000.00")
        assert stored.purchase_price_primary == Decimal("5000.00")
        vals = (
            await session.execute(select(AssetValue).where(AssetValue.asset_id == asset_id))
        ).scalars().all()
        assert len(vals) == 1
        assert vals[0].amount == Decimal("1200.000000")


# --- Account report preference -------------------------------------------


async def test_mcp_list_accounts_surfaces_flag_and_reports_inherit(
    session: AsyncSession, ctx: CallContext, test_user, test_workspace
):
    """list_accounts carries the flag; get_net_worth inherits service
    enforcement (same totals as the service, excluded account dropped)."""
    from datetime import date, datetime, timezone
    from decimal import Decimal

    from app.models.account import Account
    from app.models.transaction import Transaction
    from app.services.report_service import get_net_worth_report

    mirror = Account(
        id=uuid.uuid4(), user_id=test_user.id, name="MCP Mirror",
        type="checking", balance=Decimal("5000"), currency="BRL",
        exclude_from_reports=True,
    )
    checking = Account(
        id=uuid.uuid4(), user_id=test_user.id, name="MCP Checking",
        type="checking", balance=Decimal("1000"), currency="BRL",
    )
    session.add_all([mirror, checking])
    await session.commit()
    for acc, amount in ((mirror, "5000"), (checking, "1000")):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=test_user.id, account_id=acc.id,
            description="opening", amount=Decimal(amount), date=date.today(),
            type="credit", source="opening_balance", currency="BRL",
            status="posted", created_at=datetime.now(timezone.utc),
        ))
    await session.commit()

    # The account projection surfaces the flag.
    list_accounts = REGISTRY["list_accounts"].handler
    listed = await list_accounts(session=session, ctx=ctx)
    items = {i["name"]: i for i in listed["items"]}
    assert items["MCP Mirror"]["exclude_from_reports"] is True
    assert items["MCP Checking"]["exclude_from_reports"] is False

    # Report tools inherit the default participation rule.
    get_net_worth = REGISTRY["get_net_worth"].handler
    mcp_out = await get_net_worth(session=session, ctx=ctx, months=1, interval="monthly")
    svc = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=1, interval="monthly"
    )
    assert mcp_out["summary"]["primary_value"] == svc.summary.primary_value
    # 1000 only: the 5000 mirror stays out of the MCP total too.
    assert mcp_out["summary"]["primary_value"] == 1000.0
