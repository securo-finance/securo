"""MCP `propose_update_transaction`: preview, FX derivation, apply gate.

Exercises the handler directly with seeded data (same pattern as
test_mcp_notes_and_category_group_tools.py): the preview never writes, only
an external token with a writing role applies, ids from another workspace are
refused, `clear_fx` cannot be combined with explicit values, and a transfer
edit reaches the other leg.
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# Importing this package registers all tools into mcp_server.registry.REGISTRY.
import mcp_server.tools  # noqa: F401
from app.models.account import Account
from app.models.category import Category
from app.models.fx_rate import FxRate
from app.models.payee import Payee
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

TOOL = "propose_update_transaction"


async def _call(**kwargs):
    return await REGISTRY[TOOL].handler(**kwargs)


async def _fresh(session: AsyncSession, transaction_id) -> Transaction:
    return (
        await session.execute(
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest_asyncio.fixture
async def ctx(test_user) -> CallContext:
    """Internal runtime context (Securo's own agent): can never apply."""
    return CallContext(user_id=test_user.id, conversation_id=uuid.uuid4())


@pytest_asyncio.fixture
async def ext_ctx(test_user) -> CallContext:
    """External MCP token context (Claude Desktop, n8n): may apply."""
    return CallContext(user_id=test_user.id, conversation_id=uuid.uuid4(), external=True)


@pytest_asyncio.fixture
async def viewer_ctx(test_user) -> CallContext:
    """External token held by someone who may only read the workspace."""
    return CallContext(
        user_id=test_user.id, conversation_id=uuid.uuid4(), external=True, role="viewer"
    )


@pytest_asyncio.fixture
async def other_workspace(session: AsyncSession, test_user) -> Workspace:
    """A second workspace for the same user (newer, so it is NOT the default)."""
    ws = Workspace(
        id=uuid.uuid4(),
        name="Outro Espaco",
        kind="personal",
        created_by_user_id=test_user.id,
        default_currency="BRL",
        locale="pt-BR",
    )
    session.add(ws)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=ws.id,
            user_id=test_user.id,
            role="owner",
        )
    )
    await session.commit()
    await session.refresh(ws)
    return ws


@pytest_asyncio.fixture
async def other_account(
    session: AsyncSession, test_user, other_workspace: Workspace
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_workspace.id,
        name="Conta Outro Espaco",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


@pytest_asyncio.fixture
async def other_category(
    session: AsyncSession, test_user, other_workspace: Workspace
) -> Category:
    category = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_workspace.id,
        name="Outro Espaco",
    )
    session.add(category)
    await session.commit()
    await session.refresh(category)
    return category


@pytest_asyncio.fixture
async def clp_transaction(
    session: AsyncSession, test_user, test_workspace, test_account: Account
) -> Transaction:
    """A CLP row imported without its primary amount (the issue's case)."""
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Transfer to Danny Tobar",
        amount=Decimal("671500"),
        currency="CLP",
        date=date(2023, 8, 12),
        effective_date=date(2023, 8, 12),
        type="debit",
        source="manual",
        status="posted",
        amount_primary=None,
        fx_rate_used=None,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)
    return tx


@pytest_asyncio.fixture
async def transfer_pair(
    session: AsyncSession, test_user, test_workspace, test_account: Account
) -> tuple[Transaction, Transaction]:
    """Two BRL legs sharing one transfer pair id."""
    pair_id = uuid.uuid4()
    debit = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="To savings",
        amount=Decimal("100.00"),
        currency="BRL",
        date=date(2024, 3, 1),
        effective_date=date(2024, 3, 1),
        type="debit",
        source="manual",
        status="posted",
        transfer_pair_id=pair_id,
    )
    credit = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="To savings",
        amount=Decimal("100.00"),
        currency="BRL",
        date=date(2024, 3, 1),
        effective_date=date(2024, 3, 1),
        type="credit",
        source="manual",
        status="posted",
        transfer_pair_id=pair_id,
    )
    session.add_all([debit, credit])
    await session.commit()
    await session.refresh(debit)
    await session.refresh(credit)
    return debit, credit


# --- Registry ---------------------------------------------------------------

def test_tool_is_registered_as_a_proposal():
    assert TOOL in REGISTRY
    assert REGISTRY[TOOL].is_proposal
    properties = set(REGISTRY[TOOL].parameters["properties"])
    assert {
        "transaction_id",
        "description",
        "amount",
        "date",
        "type",
        "currency",
        "account_id",
        "category_id",
        "payee_id",
        "notes",
        "amount_primary",
        "fx_rate_used",
        "is_ignored",
        "exclude_from_pnl",
        "status",
        "apply_to_transfer_pair",
        "clear_fx",
        "apply",
    } <= properties


# --- FX ---------------------------------------------------------------------

async def test_preview_derives_the_rate_and_does_not_write(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        amount_primary=3730.56,
    )

    assert result["kind"] == "update_transaction"
    assert result["target"]["currency"] == "CLP"
    assert result["target"]["amount"] == 671500.0
    assert result["target"]["amount_primary"] is None
    assert result["changes"]["amount_primary"] == 3730.56
    assert result["derived"]["fx_rate_used"] == pytest.approx(
        3730.56 / 671500, abs=1e-10
    )
    assert "applied" not in result

    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount_primary is None
    assert fresh.fx_rate_used is None


async def test_apply_writes_the_primary_amount_and_the_derived_rate(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        amount_primary=3730.56,
        apply=True,
    )

    assert result["applied"] is True, result
    assert result["transaction"]["amount_primary"] == 3730.56

    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount_primary == Decimal("3730.56")
    assert fresh.fx_rate_used is not None
    assert float(fresh.fx_rate_used) == pytest.approx(3730.56 / 671500, abs=1e-10)


async def test_rate_alone_derives_the_primary_amount_in_the_preview(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        fx_rate_used=0.0055555558,
    )

    assert result["derived"]["amount_primary"] == pytest.approx(3730.56, abs=0.01)
    assert result["primary_currency"] == "BRL"
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount_primary is None


async def test_clear_fx_conflicts_with_explicit_values(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        amount_primary=3730.56,
        clear_fx=True,
    )

    assert "clear_fx" in result["error"]
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount_primary is None


async def test_clear_fx_previews_a_restamp(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        clear_fx=True,
    )

    assert result["derived"] == {"amount_primary": "auto", "fx_rate_used": "auto"}
    assert result["changes"]["amount_primary"] is None
    assert result["changes"]["fx_rate_used"] is None


async def test_clear_fx_drops_a_manual_override(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    clp_transaction.amount_primary = Decimal("3730.56")
    clp_transaction.fx_rate_used = Decimal("0.0055555558")
    await session.commit()

    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        clear_fx=True,
        apply=True,
    )

    assert result["applied"] is True, result
    fresh = await _fresh(session, clp_transaction.id)
    # Restamped by the save: the manual pair is gone.
    assert fresh.amount_primary != Decimal("3730.56")


# --- Restamp on an amount change (issue #271) --------------------------------

@pytest_asyncio.fixture
async def usd_row_with_manual_rate(
    session: AsyncSession, test_user, test_workspace, test_account: Account
) -> Transaction:
    """A USD row converted by hand at 5.5, next to a stored market rate of 5.0.

    Changing only its amount makes the save restamp the row from the market
    rate, so the typed rate is replaced (issue #271).
    """
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="BRL",
            date=date(2024, 5, 10),
            rate=Decimal("5.0"),
            source="test",
        )
    )
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Book from abroad",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2024, 5, 10),
        effective_date=date(2024, 5, 10),
        type="debit",
        source="manual",
        status="posted",
        amount_primary=Decimal("330.00"),
        fx_rate_used=Decimal("5.5"),
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)
    return tx


async def test_a_new_amount_previews_the_restamped_conversion(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_manual_rate: Transaction
):
    tx = usd_row_with_manual_rate

    result = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(tx.id), amount=70
    )

    assert result["derived"]["amount_primary"] == pytest.approx(350.0)
    assert result["derived"]["fx_rate_used"] == pytest.approx(5.0)
    assert "manual" in result["derived"]["note"]
    # clear_fx removes the override and saves the market rate, so it must not
    # be offered as a way to keep a manual conversion.
    assert "clear_fx" not in result["derived"]["note"]
    fresh = await _fresh(session, tx.id)
    assert fresh.amount == Decimal("60.00")
    assert fresh.amount_primary == Decimal("330.00")
    assert fresh.fx_rate_used == Decimal("5.5")


async def test_apply_writes_the_conversion_the_preview_showed(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_manual_rate: Transaction
):
    tx = usd_row_with_manual_rate

    preview = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(tx.id), amount=70
    )
    applied = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(tx.id), amount=70, apply=True
    )

    assert applied["applied"] is True, applied
    assert applied["transaction"]["amount_primary"] == preview["derived"]["amount_primary"]
    assert applied["transaction"]["fx_rate_used"] == pytest.approx(
        preview["derived"]["fx_rate_used"]
    )
    fresh = await _fresh(session, tx.id)
    assert fresh.amount == Decimal("70.00")
    assert fresh.amount_primary == Decimal("350.00")
    assert fresh.fx_rate_used == Decimal("5.0")


async def test_an_explicit_conversion_is_not_overridden_by_the_preview(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_manual_rate: Transaction
):
    """A row edited with `fx_rate_used` keeps that rate, and the preview says so."""
    tx = usd_row_with_manual_rate

    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(tx.id),
        amount=70,
        fx_rate_used=5.5,
    )

    assert result["derived"]["amount_primary"] == pytest.approx(385.0)
    assert "note" not in result["derived"]


async def test_a_same_currency_amount_change_shows_no_conversion(
    session: AsyncSession, ext_ctx: CallContext, transfer_pair
):
    """A BRL row already in the primary currency has no conversion to show."""
    debit, _ = transfer_pair

    result = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(debit.id), amount=150
    )

    assert "derived" not in result


async def test_a_currency_change_into_the_primary_currency_previews_the_1to1_stamp(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_manual_rate: Transaction
):
    """A USD row changed to the primary currency is stamped 60 at 1, not kept at 330."""
    tx = usd_row_with_manual_rate

    result = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(tx.id), currency="BRL"
    )

    assert result["derived"]["amount_primary"] == pytest.approx(60.0)
    assert result["derived"]["fx_rate_used"] == pytest.approx(1.0)
    assert "primary currency" in result["derived"]["note"]


async def _seed_usd_row(
    session: AsyncSession,
    test_user,
    test_workspace,
    test_account: Account,
    *,
    rate_on: date | None,
) -> Transaction:
    """A USD row dated 2024-05-10, with a stored rate only on ``rate_on``."""
    if rate_on is not None:
        session.add(
            FxRate(
                base_currency="USD",
                quote_currency="BRL",
                date=rate_on,
                rate=Decimal("5.0"),
                source="test",
            )
        )
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Book from abroad",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2024, 5, 10),
        effective_date=date(2024, 5, 10),
        type="debit",
        source="manual",
        status="posted",
        amount_primary=Decimal("330.00"),
        fx_rate_used=Decimal("5.5"),
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)
    return tx


@pytest_asyncio.fixture
async def usd_row_without_an_exact_rate(
    session: AsyncSession, test_user, test_workspace, test_account: Account
) -> Transaction:
    """A USD row with no rate for its own date, so the save will resolve one."""
    return await _seed_usd_row(
        session, test_user, test_workspace, test_account, rate_on=None
    )


@pytest_asyncio.fixture
async def usd_row_with_a_closest_rate(
    session: AsyncSession, test_user, test_workspace, test_account: Account
) -> Transaction:
    """A USD row whose only stored rate is from the day before."""
    return await _seed_usd_row(
        session, test_user, test_workspace, test_account, rate_on=date(2024, 5, 9)
    )


async def test_a_closest_date_rate_is_previewed_as_an_estimate(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_a_closest_rate: Transaction
):
    """A prior-day rate is shown, but the save may fetch the exact-date one."""
    tx = usd_row_with_a_closest_rate

    result = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(tx.id), amount=70
    )

    assert result["derived"]["amount_primary"] == pytest.approx(350.0)
    assert result["derived"]["fx_rate_used"] == pytest.approx(5.0)
    assert "estimated" in result["derived"]["note"]
    assert result["derived"]["estimated"] is True


async def test_no_stored_rate_previews_the_automatic_resolution(
    session: AsyncSession, ext_ctx: CallContext, usd_row_without_an_exact_rate: Transaction
):
    """With no stored rate the preview says the save resolves it, not that the row keeps it."""
    tx = usd_row_without_an_exact_rate

    result = await _call(
        session=session, ctx=ext_ctx, transaction_id=str(tx.id), amount=70
    )

    assert result["derived"]["amount_primary"] == "auto"
    assert result["derived"]["fx_rate_used"] == "auto"
    assert "automatically" in result["derived"]["note"]


# --- The apply gate ---------------------------------------------------------

async def test_internal_context_never_applies(
    session: AsyncSession, ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ctx,
        transaction_id=str(clp_transaction.id),
        description="Edited",
        apply=True,
    )

    assert "applied" not in result
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.description == "Transfer to Danny Tobar"


async def test_external_viewer_never_applies(
    session: AsyncSession, viewer_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=viewer_ctx,
        transaction_id=str(clp_transaction.id),
        description="Edited",
        apply=True,
    )

    assert "applied" not in result
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.description == "Transfer to Danny Tobar"


async def test_apply_saves_every_supported_field(
    session: AsyncSession,
    ext_ctx: CallContext,
    test_user,
    test_workspace,
    clp_transaction: Transaction,
    test_categories,
):
    category = test_categories[0]
    category_id = category.id
    category_name = category.name
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        description="Corrected description",
        amount=500.0,
        date="2023-09-01",
        type="credit",
        currency="brl",
        category_id=str(category_id),
        notes="fixed by hand",
        is_ignored=True,
        exclude_from_pnl=True,
        status="pending",
        apply=True,
    )

    assert result["applied"] is True, result
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.description == "Corrected description"
    assert fresh.amount == Decimal("500.00")
    assert fresh.date == date(2023, 9, 1)
    assert fresh.type == "credit"
    assert fresh.currency == "BRL"
    assert fresh.category_id == category_id
    assert fresh.notes == "fixed by hand"
    assert fresh.is_ignored is True
    assert fresh.exclude_from_pnl is True
    assert fresh.status == "pending"
    assert result["transaction"]["category_name"] == category_name


# --- Scoping and validation -------------------------------------------------

async def test_transaction_in_another_workspace_is_not_found(
    session: AsyncSession,
    ext_ctx: CallContext,
    test_user,
    other_workspace: Workspace,
    other_account: Account,
):
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_workspace.id,
        account_id=other_account.id,
        description="Elsewhere",
        amount=Decimal("10.00"),
        currency="BRL",
        date=date(2024, 1, 1),
        effective_date=date(2024, 1, 1),
        type="debit",
        source="manual",
        status="posted",
    )
    session.add(tx)
    await session.commit()

    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(tx.id),
        description="Should not land",
        apply=True,
    )

    assert result["error"] == "transaction not found"
    fresh = await _fresh(session, tx.id)
    assert fresh.description == "Elsewhere"


async def test_account_from_another_workspace_is_refused(
    session: AsyncSession,
    ext_ctx: CallContext,
    clp_transaction: Transaction,
    other_account: Account,
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        account_id=str(other_account.id),
    )

    assert result["error"] == "account not found"


async def test_category_from_another_workspace_is_refused(
    session: AsyncSession,
    ext_ctx: CallContext,
    clp_transaction: Transaction,
    other_category: Category,
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        category_id=str(other_category.id),
    )

    assert result["error"] == "category not found"


async def test_update_without_changes_is_refused(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
    )

    assert result["error"] == "no changes provided"


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"description": "   "}, "description cannot be empty"),
        ({"amount": 0}, "amount must be greater than zero"),
        ({"amount": -5}, "amount must be greater than zero"),
        # The column rounds to cents and holds 13 digits (issue #270).
        ({"amount": 0.001}, "amount must be at least 0.01"),
        ({"amount": 1e15}, "amount must be at most 9999999999999.99"),
        ({"amount_primary": 1e15}, "amount_primary must be at most 9999999999999.99"),
        ({"fx_rate_used": 1e12}, "fx_rate_used must be at most 9999999999.9999999999"),
        ({"date": "not-a-date"}, "invalid date"),
        ({"type": "transfer"}, "type must be 'debit' or 'credit'"),
        ({"currency": "AB"}, "currency must be a 3-letter code"),
        # 0.00 is a real conversion (issue #330); a negative one is not.
        ({"amount_primary": -1}, "amount_primary must be greater than zero"),
        ({"fx_rate_used": -1}, "fx_rate_used must be greater than zero"),
        ({"status": "done"}, "status must be 'posted' or 'pending'"),
        ({"account_id": "not-a-uuid"}, "invalid account_id"),
        ({"notes": "x" * 1001}, "notes must be 1000 characters or fewer"),
    ],
)
async def test_invalid_values_are_refused_before_the_preview(
    session: AsyncSession,
    ext_ctx: CallContext,
    clp_transaction: Transaction,
    kwargs,
    expected,
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        **kwargs,
    )

    assert result["error"] == expected


def test_the_published_schema_allows_a_zero_conversion():
    """The handler takes back a conversion of 0.00 and the rate rounded from
    it (issue #330), so the schema a client validates against says so too."""
    properties = REGISTRY[TOOL].parameters["properties"]
    for field in ("amount_primary", "fx_rate_used"):
        assert properties[field]["minimum"] == 0
        assert "exclusiveMinimum" not in properties[field]


async def test_a_rate_rounded_to_zero_is_taken_back_with_its_pair(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    clp_transaction.amount = Decimal("9999999999999.99")
    await session.commit()

    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        amount_primary=0.01,
        fx_rate_used=0,
        apply=True,
    )

    assert result.get("applied") is True, result
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount_primary == Decimal("0.01")
    assert fresh.fx_rate_used == 0


async def test_a_zero_rate_next_to_a_real_conversion_is_refused(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        amount_primary=3730.56,
        fx_rate_used=0,
        apply=True,
    )

    assert result["error"] == "fx_rate_used must be greater than zero"
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount_primary is None


async def test_an_amount_past_the_column_is_refused_without_sql_text(
    session: AsyncSession, ext_ctx: CallContext, clp_transaction: Transaction
):
    """`1e15` used to pass the preview and fail at apply with asyncpg's own
    message, which then went to the external client (issue #270)."""
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(clp_transaction.id),
        amount=1e15,
        apply=True,
    )

    assert set(result) == {"error"}, result
    assert "asyncpg" not in result["error"]
    assert "NumericValueOutOfRange" not in result["error"]
    fresh = await _fresh(session, clp_transaction.id)
    assert fresh.amount == Decimal("671500")


# --- Transfers --------------------------------------------------------------

async def test_preview_names_the_fields_that_follow_the_pair(
    session: AsyncSession,
    ext_ctx: CallContext,
    transfer_pair: tuple[Transaction, Transaction],
    test_categories,
):
    debit, _credit = transfer_pair
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(debit.id),
        amount=120.0,
        description="Moved to savings",
        category_id=str(test_categories[0].id),
        apply_to_transfer_pair=True,
    )

    assert result["transfer_pair"]["cascades"] == [
        "amount",
        "category_id",
        "description",
    ]


async def test_apply_cascades_amount_and_description_to_the_pair(
    session: AsyncSession,
    ext_ctx: CallContext,
    transfer_pair: tuple[Transaction, Transaction],
):
    debit, credit = transfer_pair
    result = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(debit.id),
        amount=120.0,
        description="Moved to savings",
        apply=True,
    )

    assert result["applied"] is True, result
    fresh_pair = await _fresh(session, credit.id)
    assert fresh_pair.amount == Decimal("120.00")
    assert fresh_pair.description == "Moved to savings"


async def test_apply_sends_the_category_to_the_pair_only_when_asked(
    session: AsyncSession,
    ext_ctx: CallContext,
    transfer_pair: tuple[Transaction, Transaction],
    test_categories,
):
    debit, credit = transfer_pair
    category = test_categories[0]

    without = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(debit.id),
        category_id=str(category.id),
        apply=True,
    )
    assert without["applied"] is True, without
    fresh_pair = await _fresh(session, credit.id)
    assert fresh_pair.category_id is None

    with_category = await _call(
        session=session,
        ctx=ext_ctx,
        transaction_id=str(debit.id),
        category_id=str(category.id),
        apply_to_transfer_pair=True,
        apply=True,
    )
    assert with_category["applied"] is True, with_category
    fresh_pair = await _fresh(session, credit.id)
    assert fresh_pair.category_id == category.id


async def test_the_preview_names_the_new_account_category_and_payee(
    session: AsyncSession,
    ctx: CallContext,
    test_user,
    test_workspace,
    test_account: Account,
    clp_transaction: Transaction,
):
    """The card shows before and after, and an id means nothing to a person."""
    savings = Account(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Savings",
        type="savings", balance=Decimal("0"), currency="BRL",
    )
    travel = Category(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Travel",
        icon="plane", color="#000000",
    )
    hotel = Payee(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Hotel", source="manual"
    )
    session.add_all([savings, travel, hotel])
    await session.commit()

    result = await _call(
        session=session,
        ctx=ctx,
        transaction_id=str(clp_transaction.id),
        account_id=str(savings.id),
        category_id=str(travel.id),
        payee_id=str(hotel.id),
    )

    target = result["target"]
    assert result["change_labels"] == {
        "account_id": {"before": test_account.name, "after": "Savings"},
        "category_id": {"before": target["category_name"], "after": "Travel"},
        "payee_id": {"before": target["payee_name"], "after": "Hotel"},
    }


# --- The preview says what the save does --------------------------------------

CONVERSION = ("amount_primary", "fx_rate_used")
PAIR_FIELDS = ("amount", "date", "description", "notes", "category_id")


async def _preview_and_save(session: AsyncSession, ctx: CallContext, tx: Transaction, **edit):
    """The preview, and the conversion it shows next to the one the save stored."""
    tx_id = tx.id
    preview = await _call(session=session, ctx=ctx, transaction_id=str(tx_id), **edit)
    applied = await _call(
        session=session, ctx=ctx, transaction_id=str(tx_id), apply=True, **edit
    )
    assert applied.get("applied") is True, applied
    # A conversion the preview leaves out is one it says stays as it is.
    shown = {**preview["target"], **preview.get("derived", {})}
    fresh = await _fresh(session, tx_id)
    return (
        preview,
        {key: shown[key] for key in CONVERSION},
        {key: float(getattr(fresh, key)) for key in CONVERSION},
    )


@pytest_asyncio.fixture
async def usd_row_with_typed_conversion(
    session: AsyncSession, test_user, test_workspace, test_account: Account
) -> Transaction:
    """US$ 100 the user converted to R$ 610, with the market at 5.0, then 5.2."""
    session.add_all(
        FxRate(
            base_currency="USD", quote_currency="BRL", date=day, rate=rate, source="test"
        )
        for day, rate in (
            (date(2024, 5, 10), Decimal("5.0")),
            (date(2024, 5, 11), Decimal("5.2")),
        )
    )
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Hotel",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2024, 5, 10),
        effective_date=date(2024, 5, 10),
        type="debit",
        source="manual",
        status="posted",
        amount_primary=Decimal("610.00"),
        fx_rate_used=Decimal("6.1"),
        amount_primary_typed=Decimal("610.00"),
        amount_primary_typed_currency="BRL",
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)
    return tx


async def test_moving_the_account_previews_the_typed_conversion_it_drops(
    session: AsyncSession,
    ext_ctx: CallContext,
    test_user,
    test_workspace,
    usd_row_with_typed_conversion: Transaction,
):
    savings = Account(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Savings",
        type="savings", balance=Decimal("0"), currency="BRL",
    )
    session.add(savings)
    await session.commit()

    preview, shown, saved = await _preview_and_save(
        session, ext_ctx, usd_row_with_typed_conversion, account_id=str(savings.id)
    )

    assert shown == saved == {"amount_primary": 500.0, "fx_rate_used": 5.0}
    assert "replaced by the market rate" in preview["derived"]["note"]


@pytest.mark.parametrize(
    "edit",
    [{"date": "2024-05-11"}, {"amount": 100}, {"currency": "USD", "date": "2024-05-10"}],
    ids=["date only", "same amount", "same currency and date"],
)
async def test_an_edit_that_keeps_the_typed_conversion_previews_none(
    session: AsyncSession,
    ext_ctx: CallContext,
    usd_row_with_typed_conversion: Transaction,
    edit: dict,
):
    preview, shown, saved = await _preview_and_save(
        session, ext_ctx, usd_row_with_typed_conversion, **edit
    )

    assert "derived" not in preview
    assert shown == saved == {"amount_primary": 610.0, "fx_rate_used": 6.1}


async def test_the_same_amount_keeps_a_stored_market_conversion(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_manual_rate: Transaction
):
    """Without a typed copy too: only a changed value restamps the row."""
    preview, shown, saved = await _preview_and_save(
        session, ext_ctx, usd_row_with_manual_rate, amount=60
    )

    assert "derived" not in preview
    assert shown == saved == {"amount_primary": 330.0, "fx_rate_used": 5.5}


async def test_a_new_date_previews_the_rate_of_a_row_nobody_converted_by_hand(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_typed_conversion: Transaction
):
    tx = usd_row_with_typed_conversion
    tx.amount_primary, tx.fx_rate_used = Decimal("500.00"), Decimal("5.0")
    tx.amount_primary_typed = tx.amount_primary_typed_currency = None
    await session.commit()

    _, shown, saved = await _preview_and_save(session, ext_ctx, tx, date="2024-05-11")

    assert shown == saved == {"amount_primary": 520.0, "fx_rate_used": 5.2}


async def test_posting_a_pending_row_previews_the_conversion_it_gets(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_typed_conversion: Transaction
):
    tx = usd_row_with_typed_conversion
    tx.status = "pending"
    tx.amount_primary, tx.fx_rate_used = Decimal("100.00"), Decimal("1")
    tx.amount_primary_typed = tx.amount_primary_typed_currency = None
    await session.commit()

    _, shown, saved = await _preview_and_save(session, ext_ctx, tx, status="posted")

    assert shown == saved == {"amount_primary": 500.0, "fx_rate_used": 5.0}


async def _cascades_and_changed(session: AsyncSession, ctx: CallContext, tx, paired, **edit):
    """The fields the preview says reach the other side, and those that did."""
    tx_id, paired_id = tx.id, paired.id
    before = {field: getattr(paired, field) for field in PAIR_FIELDS}
    preview = await _call(session=session, ctx=ctx, transaction_id=str(tx_id), **edit)
    applied = await _call(
        session=session, ctx=ctx, transaction_id=str(tx_id), apply=True, **edit
    )
    assert applied.get("applied") is True, applied
    fresh = await _fresh(session, paired_id)
    changed = sorted(f for f in PAIR_FIELDS if getattr(fresh, f) != before[f])
    return preview["transfer_pair"]["cascades"], changed


async def test_a_side_from_the_bank_keeps_its_amount_and_date(
    session: AsyncSession, ext_ctx: CallContext, transfer_pair
):
    debit, credit = transfer_pair
    credit.source = "sync"
    await session.commit()

    cascades, changed = await _cascades_and_changed(
        session, ext_ctx, debit, credit, amount=120, date="2024-03-02", notes="Rent"
    )

    assert cascades == changed == ["notes"]


@pytest.mark.parametrize("typed_both", [True, False])
async def test_two_typed_amounts_in_different_currencies_stay_apart(
    session: AsyncSession, ext_ctx: CallContext, transfer_pair, typed_both: bool
):
    debit, credit = transfer_pair
    session.add(
        FxRate(
            base_currency="USD", quote_currency="BRL", date=date(2024, 3, 1),
            rate=Decimal("5.0"), source="test",
        )
    )
    credit.currency, credit.amount = "USD", Decimal("19.00")
    debit.transfer_amount_explicit = credit.transfer_amount_explicit = typed_both
    await session.commit()

    cascades, changed = await _cascades_and_changed(
        session, ext_ctx, debit, credit, amount=120, notes="Trip"
    )

    assert cascades == changed == (["notes"] if typed_both else ["amount", "notes"])


async def test_values_the_other_side_already_has_are_not_announced(
    session: AsyncSession, ext_ctx: CallContext, transfer_pair
):
    debit, credit = transfer_pair

    cascades, changed = await _cascades_and_changed(
        session, ext_ctx, debit, credit,
        amount=100, date="2024-03-01", description="To savings", notes="Rent",
    )

    assert cascades == changed == ["notes"]


@pytest_asyncio.fixture
async def eur_editor_ctx(session: AsyncSession, test_workspace) -> CallContext:
    """Another member of the workspace, who displays euros (US$ 1 = EUR 0.90)."""
    editor = User(
        id=uuid.uuid4(),
        email="editor-eur@example.com",
        hashed_password="x",
        preferences={"currency_display": "EUR"},
    )
    session.add(editor)
    await session.flush()
    session.add_all(
        [
            WorkspaceMember(
                id=uuid.uuid4(), workspace_id=test_workspace.id, user_id=editor.id, role="editor"
            ),
            FxRate(
                base_currency="USD", quote_currency="EUR", date=date(2024, 5, 10),
                rate=Decimal("0.9"), source="test",
            ),
        ]
    )
    await session.commit()
    return CallContext(
        user_id=editor.id,
        conversation_id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        external=True,
    )


@pytest.mark.parametrize(
    ("edit", "stored"),
    [
        # Restamped at the owner's market rate.
        ({"amount": 70}, {"amount_primary": 350.0, "fx_rate_used": 5.0}),
        # EUR 67.50 is R$ 375; what the save receives stays as it was sent.
        ({"amount_primary": 67.5}, {"amount_primary": 375.0, "fx_rate_used": 6.25}),
        ({"fx_rate_used": 1.08}, {"amount_primary": 360.0, "fx_rate_used": 6.0}),
        # The stored figure sent back is not a new conversion.
        ({"amount_primary": 330}, {"amount_primary": 330.0, "fx_rate_used": 5.5}),
    ],
    ids=["new amount", "typed value", "typed rate", "stored value sent back"],
)
async def test_another_member_previews_the_conversion_in_the_owners_currency(
    session: AsyncSession,
    eur_editor_ctx: CallContext,
    usd_row_with_manual_rate: Transaction,
    edit: dict,
    stored: dict,
):
    preview, shown, saved = await _preview_and_save(
        session, eur_editor_ctx, usd_row_with_manual_rate, **edit
    )

    assert preview["primary_currency"] == "BRL"
    assert preview["changes"] == edit
    assert shown == saved == stored


async def test_a_conversion_the_save_would_refuse_is_previewed_as_refused(
    session: AsyncSession, eur_editor_ctx: CallContext, clp_transaction: Transaction
):
    """Nothing stored links the editor's euros to the owner's reais."""
    edit = {"transaction_id": str(clp_transaction.id), "amount_primary": 600}
    preview = await _call(session=session, ctx=eur_editor_ctx, **edit)
    applied = await _call(session=session, ctx=eur_editor_ctx, apply=True, **edit)

    assert preview["derived"]["amount_primary"] is None
    assert preview["derived"]["note"] == applied["error"]
    assert "No exchange rate between EUR and BRL" in applied["error"]


@pytest_asyncio.fixture
async def brl_to_usd_transfer(session: AsyncSession, transfer_pair):
    """R$ 100.02 that became US$ 50.01, with US$ 1 = R$ 2 stored for the day."""
    debit, credit = transfer_pair
    session.add(
        FxRate(
            base_currency="USD", quote_currency="BRL", date=date(2024, 3, 1),
            rate=Decimal("2"), source="test",
        )
    )
    debit.amount = Decimal("100.02")
    credit.currency, credit.amount = "USD", Decimal("50.01")
    await session.commit()
    return debit, credit


async def test_the_other_side_is_previewed_with_the_rounding_of_the_save(
    session: AsyncSession, ext_ctx: CallContext, brl_to_usd_transfer
):
    """R$ 100.01 is US$ 50.005, which the transfer stores as 50.00."""
    debit, credit = brl_to_usd_transfer

    cascades, changed = await _cascades_and_changed(
        session, ext_ctx, debit, credit, amount=100.01
    )

    assert cascades == changed == ["amount"]


async def test_another_side_too_large_to_store_is_previewed_as_refused(
    session: AsyncSession, ext_ctx: CallContext, test_user, brl_to_usd_transfer
):
    """US$ 6 trillion fits the edited side, and its R$ 12 trillion do not."""
    _, credit = brl_to_usd_transfer
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()

    edit = {"transaction_id": str(credit.id), "amount": 6_000_000_000_000}
    preview = await _call(session=session, ctx=ext_ctx, **edit)
    applied = await _call(session=session, ctx=ext_ctx, apply=True, **edit)

    assert applied["applied"] is False
    assert preview["error"] == applied["error"] == "amount must be at most 9999999999999.99"


async def test_an_estimate_over_the_limit_is_left_for_the_save_to_resolve(
    session: AsyncSession,
    ext_ctx: CallContext,
    usd_row_with_typed_conversion: Transaction,
    monkeypatch,
):
    """The closest stored rate overflows; the day's own, fetched on save, fits."""
    tx = usd_row_with_typed_conversion
    tx_id = tx.id
    tx.date = tx.effective_date = date(2024, 5, 12)
    await session.commit()
    edit = {"transaction_id": str(tx_id), "amount": 2_000_000_000_000}

    preview = await _call(session=session, ctx=ext_ctx, **edit)

    assert preview["derived"]["amount_primary"] == "auto"
    assert "error" not in preview

    async def fetch(session: AsyncSession, target: date) -> int:
        session.add(
            FxRate(
                base_currency="USD", quote_currency="BRL", date=target,
                rate=Decimal("4"), source="test",
            )
        )
        await session.flush()
        return 1

    async def may_fetch(*_args) -> bool:
        return True

    monkeypatch.setattr("app.services.fx_rate_service.sync_rates", fetch)
    monkeypatch.setattr("app.services.fx_rate_service._may_fetch", may_fetch)
    applied = await _call(session=session, ctx=ext_ctx, apply=True, **edit)

    assert applied["applied"] is True, applied
    assert (await _fresh(session, tx_id)).amount_primary == Decimal("8000000000000.00")


async def test_a_day_rate_over_the_limit_is_still_previewed_as_refused(
    session: AsyncSession, ext_ctx: CallContext, usd_row_with_typed_conversion: Transaction
):
    edit = {
        "transaction_id": str(usd_row_with_typed_conversion.id),
        "amount": 2_000_000_000_000,
    }
    preview = await _call(session=session, ctx=ext_ctx, **edit)
    applied = await _call(session=session, ctx=ext_ctx, apply=True, **edit)

    assert preview["derived"]["amount_primary"] is None
    assert applied["applied"] is False
    assert preview["derived"]["note"] == applied["error"]


async def test_a_rate_of_zero_alone_is_refused_like_the_save_does(
    session: AsyncSession,
    ctx: CallContext,
    client,
    auth_headers,
    usd_row_with_typed_conversion: Transaction,
):
    tx_id = str(usd_row_with_typed_conversion.id)

    preview = await _call(session=session, ctx=ctx, transaction_id=tx_id, fx_rate_used=0)
    saved = await client.patch(
        f"/api/transactions/{tx_id}", json={"fx_rate_used": 0}, headers=auth_headers
    )

    assert saved.status_code == 422
    assert preview == {"error": "fx_rate_used must be greater than zero"}


async def test_accounts_are_named_as_the_app_shows_them(
    session: AsyncSession,
    ctx: CallContext,
    test_user,
    test_workspace,
    test_account: Account,
    clp_transaction: Transaction,
):
    test_account.name, test_account.display_name = "Checking", "Household"
    business = Account(
        user_id=test_user.id, workspace_id=test_workspace.id, name="Checking",
        display_name="Business", type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add(business)
    await session.commit()

    result = await _call(
        session=session, ctx=ctx,
        transaction_id=str(clp_transaction.id), account_id=str(business.id),
    )

    assert result["change_labels"] == {
        "account_id": {"before": "Household", "after": "Business"}
    }
    assert result["changes"] == {"account_id": str(business.id)}
