"""A payee edit saved while a sync runs stands.

A sync loads its rows without a lock, and a row an older parser stored
without a payee name is linked to the one its payload now reads (#2409). An
edit committed between the two has to win: a payee someone picked stays,
and one someone picked and took off again stays off, although the row then
looks as empty as the sync loaded it.

Real PostgreSQL, two real sessions: SQLite ignores `FOR UPDATE`.
"""
import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.rule import Rule
from app.models.transaction import PAYEE_REMOVED_KEY, Transaction, mark_payee_removed
from app.providers.base import ACCOUNT_READ_KEY
from app.providers.pluggy import PluggyProvider
from app.schemas.transaction import TransactionUpdate
from app.services import connection_service
from app.services.connection_service import (
    _merge_sync_metadata,
    _refresh_provider_values,
    _reread_stored_rows,
    sync_connection,
)
from app.services.payee_service import get_or_create_payee
from app.services.transaction_service import update_transaction
from tests import test_card_credit_kind as card_sync

# A connected card, synced through `sync_connection` with Pluggy's real parser.
card = card_sync.card

pytestmark = pytest.mark.asyncio

PAYLOAD = {
    "id": "pluggy-card-1",
    "description": "Compra com Cartão",
    "amount": -50.0,
    "date": "2026-03-02T00:00:00.000Z",
    "type": "DEBIT",
    "status": "POSTED",
    "merchant": None,
    "paymentData": None,
    "operationTypeAdditionalInfo": "                02/03 09:10 SHOP TEST*TRIP",
}


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest.mark.parametrize("taken_off", [False, True], ids=["picked", "picked-then-removed"])
async def test_a_payee_edit_saved_while_the_sync_ran_stands(
    session: AsyncSession, postgres_sessions, test_user, test_workspace, taken_off: bool
):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Race", type="checking", balance=Decimal("0.00"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    stored = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, external_id=PAYLOAD["id"], description=PAYLOAD["description"],
        amount=Decimal("50.00"), currency="BRL", date=date(2026, 3, 2), type="debit",
        source="sync", raw_data=PAYLOAD,
    )
    session.add(stored)
    picked = await get_or_create_payee(
        session, test_user.id, "Viagem", workspace_id=test_workspace.id
    )
    await session.commit()

    async with postgres_sessions() as sync:
        row = (
            await sync.execute(select(Transaction).where(Transaction.id == stored.id))
        ).scalar_one()

        async with postgres_sessions() as editor:
            for payee_id in [picked.id, None] if taken_off else [picked.id]:
                await update_transaction(
                    editor, stored.id, test_workspace.id, test_user.id,
                    TransactionUpdate(payee_id=payee_id),
                )
        assert row.payee_id is None
        assert PAYEE_REMOVED_KEY not in row.raw_data

        provider = PluggyProvider()
        incoming = provider._parse_transaction(PAYLOAD, "auto")
        await _refresh_provider_values(
            sync, provider, row, incoming,
            payee_source="auto", account_currency="BRL", user_currency="BRL",
        )
        _merge_sync_metadata(row, incoming)
        await sync.commit()

    await session.refresh(stored)
    assert stored.payee == "SHOP TEST*TRIP"
    assert stored.payee_id == (None if taken_off else picked.id)
    assert ((stored.raw_data or {}).get(PAYEE_REMOVED_KEY) is True) is taken_off


async def _stored_card_row(session: AsyncSession, card, raw: dict, status: str) -> Transaction:
    row = Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, source_connection_id=card.connection_id, external_id=raw["id"],
        description=raw["description"], original_description=raw["description"],
        amount=Decimal("60.00"), currency="BRL", date=card_sync._day(3), type="debit",
        status=status, source="sync", raw_data=raw,
    )
    session.add(row)
    await session.commit()
    return row


def _card_payload(status: str) -> dict:
    return {
        **card_sync._raw("buy-1", 60, 3), "status": status,
        "operationTypeAdditionalInfo": PAYLOAD["operationTypeAdditionalInfo"],
    }


@pytest.mark.parametrize("picks", [True, False], ids=["picked", "untouched"])
async def test_a_rule_replaces_only_a_payee_the_sync_linked_when_the_row_posts(
    session: AsyncSession, postgres_sessions, card, monkeypatch, picks: bool
):
    """The rules run again when a pending row posts, and may replace the
    payee the sync just linked, never one someone picked while it ran."""
    stored = await _stored_card_row(
        session, card, {**_card_payload("PENDING"), ACCOUNT_READ_KEY: True}, "pending"
    )
    picked = await get_or_create_payee(
        session, card.user_id, "Viagem", workspace_id=card.workspace_id
    )
    ruled = await get_or_create_payee(
        session, card.user_id, "From a rule", workspace_id=card.workspace_id
    )
    session.add(Rule(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id, name="Entry",
        conditions_op="and",
        conditions=[{"field": "description", "op": "contains", "value": "ENTRY"}],
        actions=[{"op": "set_payee", "value": str(ruled.id)}], priority=1, is_active=True,
    ))
    await session.commit()

    # The first lock the sync takes on a row about to post: the edit lands
    # after the sync loaded the row and before that.
    read_under_lock = connection_service.read_description_is_manual

    async def read_after_an_edit(sync, transaction):
        assert transaction.payee_id is None
        if picks:
            async with postgres_sessions() as editor:
                await update_transaction(
                    editor, stored.id, card.workspace_id, card.user_id,
                    TransactionUpdate(payee_id=picked.id),
                )
        return await read_under_lock(sync, transaction)

    monkeypatch.setattr(connection_service, "read_description_is_manual", read_after_an_edit)
    provider = card_sync._Pluggy([_card_payload("POSTED")])
    monkeypatch.setattr(connection_service, "get_provider", lambda *args, **kwargs: provider)
    async with postgres_sessions() as sync:
        async with asyncio.timeout(30):
            await sync_connection(sync, card.connection_id, card.workspace_id, card.user_id)

    await session.refresh(stored)
    assert (stored.status, stored.payee) == ("posted", "SHOP TEST*TRIP")
    assert stored.payee_id == (picked.id if picks else ruled.id)


async def test_the_account_stamp_keeps_a_removal_being_saved(
    session: AsyncSession, postgres_sessions, card
):
    """Stamping the stored rows writes `raw_data` whole: it waits for an edit
    in progress and starts from what that edit saved."""
    stored = await _stored_card_row(session, card, _card_payload("POSTED"), "posted")

    async def stamp() -> None:
        async with postgres_sessions() as sync:
            account = await sync.get(Account, card.id)
            await _reread_stored_rows(
                sync, PluggyProvider(), account,
                payee_source="auto", account_currency="BRL", user_currency="BRL",
            )
            await sync.commit()

    async with postgres_sessions() as editor:
        mark_payee_removed(await editor.get(Transaction, stored.id))
        await editor.flush()
        editor_pid = await editor.scalar(text("SELECT pg_backend_pid()"))
        stamping = asyncio.create_task(stamp())
        try:
            async with asyncio.timeout(30):
                while not await session.scalar(
                    text("SELECT count(*) FROM pg_stat_activity"
                         " WHERE :editor = ANY(pg_blocking_pids(pid))"),
                    {"editor": editor_pid},
                ):
                    assert not stamping.done()
                    # A transaction keeps the list of backends it first read.
                    await session.rollback()
                    await asyncio.sleep(0.02)
        finally:
            await editor.commit()
            await stamping

    await session.refresh(stored)
    assert (stored.raw_data or {}).get(ACCOUNT_READ_KEY) is True
    assert (stored.raw_data or {}).get(PAYEE_REMOVED_KEY) is True
