"""Tests for the payee update and merge MCP proposal tools."""

import uuid
from datetime import date
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401
from app.models.account import Account
from app.models.invoice_schedule import InvoiceSchedule
from app.models.payee import Payee, PayeeTaxId
from app.models.transaction import Transaction
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY


@pytest_asyncio.fixture
async def external_ctx(test_user) -> CallContext:
    return CallContext(
        user_id=test_user.id,
        conversation_id=uuid.uuid4(),
        external=True,
    )


@pytest_asyncio.fixture
async def cpf_payee(session: AsyncSession, test_user, test_workspace) -> dict:
    payee = Payee(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="111.444.777-35",
        source="sync",
    )
    session.add(payee)
    await session.commit()
    await session.refresh(payee)
    return {
        "id": payee.id,
        "name": payee.name,
        "user_id": payee.user_id,
        "workspace_id": payee.workspace_id,
    }


@pytest_asyncio.fixture
async def target_payee(session: AsyncSession, test_user, test_workspace) -> dict:
    payee = Payee(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alex Example",
        source="manual",
    )
    session.add(payee)
    await session.commit()
    await session.refresh(payee)
    return {
        "id": payee.id,
        "name": payee.name,
        "user_id": payee.user_id,
        "workspace_id": payee.workspace_id,
    }


async def _account_id(session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    account_id = await session.scalar(
        select(Account.id).where(Account.workspace_id == workspace_id).limit(1)
    )
    assert account_id is not None
    return account_id


async def test_payee_tools_are_registered():
    assert "propose_update_payee" in REGISTRY
    assert "propose_merge_payees" in REGISTRY
    assert "propose_create_payee" in REGISTRY
    assert REGISTRY["propose_update_payee"].is_proposal
    assert REGISTRY["propose_merge_payees"].is_proposal
    assert REGISTRY["propose_create_payee"].is_proposal


async def test_preview_update_payee_does_not_write(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    payee_id = cpf_payee["id"]
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(payee_id),
        name="Alex Example",
        tax_ids=[{"kind": "cpf", "value": "111.444.777-35"}],
    )

    assert result["kind"] == "update_payee"
    assert result["target"]["name"] == "111.444.777-35"
    assert result["changes"]["name"] == "Alex Example"
    assert result["changes"]["tax_ids"] == [{"kind": "cpf", "value": "11144477735"}]

    session.expire_all()
    fresh = (
        await session.execute(select(Payee).where(Payee.id == payee_id))
    ).scalar_one()
    tax_rows = (
        await session.execute(
            select(PayeeTaxId).where(PayeeTaxId.payee_id == payee_id)
        )
    ).scalars().all()
    assert fresh.name == "111.444.777-35"
    assert tax_rows == []


async def test_apply_update_payee_writes_name_and_cpf(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    payee_id = cpf_payee["id"]
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(payee_id),
        name="Alex Example",
        tax_ids=[{"kind": "cpf", "value": "111.444.777-35"}],
        apply=True,
    )

    assert result["applied"] is True
    assert result["payee"]["name"] == "Alex Example"
    assert result["payee"]["tax_ids"] == [{"kind": "cpf", "value": "11144477735"}]

    session.expire_all()
    fresh = (
        await session.execute(select(Payee).where(Payee.id == payee_id))
    ).scalar_one()
    tax_rows = (
        await session.execute(
            select(PayeeTaxId).where(PayeeTaxId.payee_id == payee_id)
        )
    ).scalars().all()
    assert fresh.name == "Alex Example"
    assert [(row.kind, row.value) for row in tax_rows] == [("cpf", "11144477735")]


async def test_update_preview_refuses_an_unappliable_type(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    """The dispatcher does not enforce the schema, so the preview must."""
    payee_id = cpf_payee["id"]
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(payee_id),
        type="invalid",
        apply=True,
    )

    assert "kind" not in result
    assert "error" in result

    session.expire_all()
    fresh = (
        await session.execute(select(Payee).where(Payee.id == payee_id))
    ).scalar_one()
    assert fresh.type != "invalid"


async def test_create_preview_refuses_an_unappliable_type(
    session: AsyncSession, external_ctx: CallContext
):
    handler = REGISTRY["propose_create_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        name="Alex Example",
        type="invalid",
        apply=True,
    )

    assert "kind" not in result
    assert "error" in result

    session.expire_all()
    created = (
        await session.execute(select(Payee).where(Payee.name == "Alex Example"))
    ).scalar_one_or_none()
    assert created is None


async def test_update_refuses_duplicate_name(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
):
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(cpf_payee["id"]),
        name=target_payee["name"],
        apply=True,
    )

    assert result["error"] == "duplicate_payee_name"
    # The kind is what makes the chat show the refusal as a card.
    assert result["kind"] == "update_payee"
    assert result["existing"]["id"] == str(target_payee["id"])

    session.expire_all()
    unchanged = (
        await session.execute(select(Payee).where(Payee.id == cpf_payee["id"]))
    ).scalar_one()
    assert unchanged.name == cpf_payee["name"]


async def test_update_refuses_empty_name(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(cpf_payee["id"]),
        name="   ",
    )

    assert result["error"] == "payee name cannot be empty"


async def test_update_accepts_the_payees_own_name(
    session: AsyncSession, external_ctx: CallContext, target_payee: dict
):
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(target_payee["id"]),
        name=target_payee["name"],
        notes="Known counterparty",
        apply=True,
    )

    assert result["applied"] is True
    assert result["payee"]["name"] == target_payee["name"]
    assert result["payee"]["notes"] == "Known counterparty"


async def test_update_replaces_tax_ids_wholesale(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    payee_id = cpf_payee["id"]
    session.add(
        PayeeTaxId(
            id=uuid.uuid4(),
            payee_id=payee_id,
            workspace_id=cpf_payee["workspace_id"],
            kind="cpf",
            value="11144477735",
        )
    )
    await session.commit()

    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(payee_id),
        tax_ids=[{"kind": "cnpj", "value": "11.222.333/0001-81"}],
        apply=True,
    )

    assert result["applied"] is True
    assert result["payee"]["tax_ids"] == [{"kind": "cnpj", "value": "11222333000181"}]

    session.expire_all()
    rows = (
        await session.execute(
            select(PayeeTaxId).where(PayeeTaxId.payee_id == payee_id)
        )
    ).scalars().all()
    assert [(row.kind, row.value) for row in rows] == [("cnpj", "11222333000181")]


async def test_update_clears_tax_ids_when_given_an_empty_list(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    payee_id = cpf_payee["id"]
    session.add(
        PayeeTaxId(
            id=uuid.uuid4(),
            payee_id=payee_id,
            workspace_id=cpf_payee["workspace_id"],
            kind="cpf",
            value="11144477735",
        )
    )
    await session.commit()

    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(payee_id),
        tax_ids=[],
        apply=True,
    )

    assert result["applied"] is True
    assert result["payee"]["tax_ids"] == []

    session.expire_all()
    rows = (
        await session.execute(
            select(PayeeTaxId).where(PayeeTaxId.payee_id == payee_id)
        )
    ).scalars().all()
    assert rows == []


async def test_invalid_cpf_is_refused_before_write(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(cpf_payee["id"]),
        tax_ids=[{"kind": "cpf", "value": "123.456.789-00"}],
    )

    assert "error" in result
    assert result["error"].startswith("invalid_tax_id:cpf")
    assert result["kind"] == "update_payee"


async def test_preview_merge_payees_counts_transactions(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
    test_account,
):
    source_id = cpf_payee["id"]
    target_id = target_payee["id"]
    account_id = await _account_id(session, cpf_payee["workspace_id"])
    transaction = Transaction(
        id=uuid.uuid4(),
        user_id=cpf_payee["user_id"],
        workspace_id=cpf_payee["workspace_id"],
        account_id=account_id,
        description="PIX RECEBIDO ALEX EXAMPLE",
        amount=Decimal("200.00"),
        currency="BRL",
        date=date(2026, 8, 29),
        effective_date=date(2026, 8, 29),
        type="credit",
        source="sync",
        status="posted",
        payee_id=source_id,
    )
    session.add(transaction)
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(source_id)],
        target_id=str(target_id),
    )

    assert result["kind"] == "merge_payees"
    assert result["target"]["id"] == str(target_id)
    assert result["sources"][0]["transaction_count"] == 1
    assert result["transactions_to_reassign"] == 1

    session.expire_all()
    still_there = (
        await session.execute(select(Payee).where(Payee.id == source_id))
    ).scalar_one_or_none()
    assert still_there is not None


async def test_merge_deduplicates_repeated_source_ids(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
    test_account,
):
    source_id = cpf_payee["id"]
    target_id = target_payee["id"]
    account_id = await _account_id(session, cpf_payee["workspace_id"])
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=cpf_payee["user_id"],
            workspace_id=cpf_payee["workspace_id"],
            account_id=account_id,
            description="PIX RECEBIDO ALEX EXAMPLE",
            amount=Decimal("200.00"),
            currency="BRL",
            date=date(2026, 8, 29),
            effective_date=date(2026, 8, 29),
            type="credit",
            source="sync",
            status="posted",
            payee_id=source_id,
        )
    )
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(source_id), str(source_id)],
        target_id=str(target_id),
        apply=True,
    )

    assert [source["id"] for source in result["sources"]] == [str(source_id)]
    assert result["transactions_to_reassign"] == 1
    assert result["transactions_reassigned"] == 1


async def test_apply_merge_payees_reassigns_and_deletes_source(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
    test_account,
):
    source_id = cpf_payee["id"]
    target_id = target_payee["id"]
    account_id = await _account_id(session, cpf_payee["workspace_id"])
    transaction = Transaction(
        id=uuid.uuid4(),
        user_id=cpf_payee["user_id"],
        workspace_id=cpf_payee["workspace_id"],
        account_id=account_id,
        description="PIX RECEBIDO ALEX EXAMPLE",
        amount=Decimal("200.00"),
        currency="BRL",
        date=date(2026, 8, 29),
        effective_date=date(2026, 8, 29),
        type="credit",
        source="sync",
        status="posted",
        payee_id=source_id,
    )
    session.add(transaction)
    transaction_id = transaction.id
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(source_id)],
        target_id=str(target_id),
        apply=True,
    )

    assert result["applied"] is True
    assert result["transactions_reassigned"] == 1

    session.expire_all()
    source = (
        await session.execute(select(Payee).where(Payee.id == source_id))
    ).scalar_one_or_none()
    moved = (
        await session.execute(
            select(Transaction).where(Transaction.id == transaction_id)
        )
    ).scalar_one()
    assert source is None
    assert moved.payee_id == target_id


async def test_merge_refuses_target_as_source(
    session: AsyncSession, external_ctx: CallContext, target_payee: dict
):
    target_id = target_payee["id"]
    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(target_id)],
        target_id=str(target_id),
    )

    assert result["error"] == "target payee cannot also be a source"


async def test_preview_merge_payees_keeps_a_document_the_target_lacks(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
):
    source_id = cpf_payee["id"]
    session.add(
        PayeeTaxId(
            id=uuid.uuid4(),
            payee_id=source_id,
            workspace_id=cpf_payee["workspace_id"],
            kind="cpf",
            value="11144477735",
        )
    )
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(source_id)],
        target_id=str(target_payee["id"]),
    )

    assert result["sources"][0]["tax_ids"] == [
        {"kind": "cpf", "value": "11144477735"}
    ]
    # The target holds no CPF, so the merge carries this one over and
    # nothing is lost.
    assert result["documents_deleted"] == []
    assert result["sources"][0]["live_schedule_count"] == 0
    assert "applied" not in result


async def test_preview_merge_payees_lists_the_document_the_target_already_holds(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
):
    """One document per kind: the target's stays and the source's is lost."""
    session.add_all(
        [
            PayeeTaxId(
                id=uuid.uuid4(),
                payee_id=cpf_payee["id"],
                workspace_id=cpf_payee["workspace_id"],
                kind="cpf",
                value="52998224725",
            ),
            PayeeTaxId(
                id=uuid.uuid4(),
                payee_id=target_payee["id"],
                workspace_id=target_payee["workspace_id"],
                kind="cpf",
                value="11144477735",
            ),
        ]
    )
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(cpf_payee["id"])],
        target_id=str(target_payee["id"]),
    )

    assert result["documents_deleted"] == [
        {"kind": "cpf", "value": "52998224725"}
    ]


async def test_preview_merge_payees_lists_only_the_losing_source_document(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
    test_user,
    test_workspace,
):
    """The first source in source_ids wins a kind, matching merge_payees."""
    second = Payee(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Alex Example Duplicate",
        source="sync",
    )
    session.add(second)
    await session.flush()
    session.add_all(
        [
            PayeeTaxId(
                id=uuid.uuid4(),
                payee_id=cpf_payee["id"],
                workspace_id=cpf_payee["workspace_id"],
                kind="cpf",
                value="11144477735",
            ),
            PayeeTaxId(
                id=uuid.uuid4(),
                payee_id=second.id,
                workspace_id=second.workspace_id,
                kind="cpf",
                value="52998224725",
            ),
        ]
    )
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(cpf_payee["id"]), str(second.id)],
        target_id=str(target_payee["id"]),
    )

    assert [source["tax_ids"] for source in result["sources"]] == [
        [{"kind": "cpf", "value": "11144477735"}],
        [{"kind": "cpf", "value": "52998224725"}],
    ]
    assert result["documents_deleted"] == [
        {"kind": "cpf", "value": "52998224725"}
    ]


async def test_merge_refuses_source_with_schedule(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
):
    source_id = cpf_payee["id"]
    session.add(
        InvoiceSchedule(
            id=uuid.uuid4(),
            workspace_id=cpf_payee["workspace_id"],
            user_id=cpf_payee["user_id"],
            payee_id=source_id,
            name="Retainer",
            status="active",
            origin="local",
            frequency="monthly",
            start_date=date(2026, 1, 5),
            end_type="never",
            currency="BRL",
        )
    )
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(source_id)],
        target_id=str(target_payee["id"]),
        apply=True,
    )

    assert result["sources"][0]["live_schedule_count"] == 1
    assert result["applied"] is False
    assert result["error"] == "payee_has_schedules:1"

    session.expire_all()
    source = (
        await session.execute(select(Payee).where(Payee.id == source_id))
    ).scalar_one_or_none()
    assert source is not None


async def test_merge_moves_an_ended_schedule(
    session: AsyncSession,
    external_ctx: CallContext,
    cpf_payee: dict,
    target_payee: dict,
):
    """An ended agreement is history, so it follows the invoices."""
    source_id = cpf_payee["id"]
    schedule = InvoiceSchedule(
        id=uuid.uuid4(),
        workspace_id=cpf_payee["workspace_id"],
        user_id=cpf_payee["user_id"],
        payee_id=source_id,
        name="Retainer",
        status="ended",
        ended_at=date(2026, 3, 1),
        end_reason="completed",
        origin="local",
        frequency="monthly",
        start_date=date(2026, 1, 5),
        end_type="never",
        currency="BRL",
    )
    session.add(schedule)
    schedule_id = schedule.id
    await session.commit()

    handler = REGISTRY["propose_merge_payees"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        source_ids=[str(source_id)],
        target_id=str(target_payee["id"]),
        apply=True,
    )

    # Nothing live blocks it, and the preview does not count the ended one.
    assert result["sources"][0]["live_schedule_count"] == 0
    assert result["applied"] is True

    session.expire_all()
    moved = (
        await session.execute(
            select(InvoiceSchedule).where(InvoiceSchedule.id == schedule_id)
        )
    ).scalar_one()
    assert moved.payee_id == target_payee["id"]


async def test_preview_update_payee_reads_is_favorite_as_sent(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    """A raw string from an external client must not arrive as True."""
    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(cpf_payee["id"]),
        is_favorite="false",
    )

    assert result["changes"]["is_favorite"] is False


async def test_apply_update_payee_reads_is_favorite_as_sent(
    session: AsyncSession, external_ctx: CallContext, cpf_payee: dict
):
    payee = (
        await session.execute(select(Payee).where(Payee.id == cpf_payee["id"]))
    ).scalar_one()
    payee.is_favorite = True
    await session.commit()

    handler = REGISTRY["propose_update_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        payee_id=str(cpf_payee["id"]),
        is_favorite="false",
        apply=True,
    )

    assert result["applied"] is True
    assert result["payee"]["is_favorite"] is False


async def test_preview_create_payee_does_not_write(
    session: AsyncSession, external_ctx: CallContext
):
    handler = REGISTRY["propose_create_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        name="Alex Example",
        type="person",
    )

    assert result["kind"] == "create_payee"
    assert result["proposed"]["name"] == "Alex Example"
    assert result["proposed"]["type"] == "person"
    assert result["existing"] is None
    assert "applied" not in result

    session.expire_all()
    found = (
        await session.execute(
            select(Payee).where(Payee.name == "Alex Example")
        )
    ).scalar_one_or_none()
    assert found is None


async def test_apply_create_payee_writes_payee_and_cpf(
    session: AsyncSession, external_ctx: CallContext
):
    handler = REGISTRY["propose_create_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        name="Alex Example",
        type="person",
        tax_ids=[{"kind": "cpf", "value": "111.444.777-35"}],
        apply=True,
    )

    assert result["applied"] is True
    assert result["payee"]["name"] == "Alex Example"
    assert result["payee"]["source"] == "manual"
    assert result["payee"]["type"] == "person"
    assert result["payee"]["tax_ids"] == [{"kind": "cpf", "value": "11144477735"}]

    session.expire_all()
    fresh = (
        await session.execute(
            select(Payee).where(Payee.id == uuid.UUID(result["payee"]["id"]))
        )
    ).scalar_one()
    tax_rows = (
        await session.execute(
            select(PayeeTaxId).where(PayeeTaxId.payee_id == fresh.id)
        )
    ).scalars().all()
    assert fresh.name == "Alex Example"
    assert [(row.kind, row.value) for row in tax_rows] == [("cpf", "11144477735")]


async def test_create_payee_refuses_duplicate_name(
    session: AsyncSession, external_ctx: CallContext, target_payee: dict
):
    handler = REGISTRY["propose_create_payee"].handler
    result = await handler(
        session=session, ctx=external_ctx, name="  alex example  "
    )

    assert result["error"] == "duplicate_payee_name"
    assert result["existing"]["id"] == str(target_payee["id"])
    assert result["applied"] is False

    session.expire_all()
    count = await session.scalar(
        select(func.count())
        .select_from(Payee)
        .where(Payee.workspace_id == target_payee["workspace_id"])
    )
    assert count == 1


async def test_create_payee_refuses_invalid_cpf_before_write(
    session: AsyncSession, external_ctx: CallContext
):
    handler = REGISTRY["propose_create_payee"].handler
    result = await handler(
        session=session,
        ctx=external_ctx,
        name="Alex Example",
        tax_ids=[{"kind": "cpf", "value": "123.456.789-00"}],
    )

    assert result["error"].startswith("invalid_tax_id:cpf")
    assert result["kind"] == "create_payee"
    session.expire_all()
    found = (
        await session.execute(
            select(Payee).where(Payee.name == "Alex Example")
        )
    ).scalar_one_or_none()
    assert found is None


async def test_internal_ctx_cannot_apply_create_payee(
    session: AsyncSession, test_user
):
    internal_ctx = CallContext(user_id=test_user.id, conversation_id=uuid.uuid4())
    handler = REGISTRY["propose_create_payee"].handler
    result = await handler(
        session=session,
        ctx=internal_ctx,
        name="Alex Example",
        apply=True,
    )

    assert "applied" not in result
    session.expire_all()
    found = (
        await session.execute(
            select(Payee).where(Payee.name == "Alex Example")
        )
    ).scalar_one_or_none()
    assert found is None
