"""Provider plugins: integrations that return records for the bank sync pipeline (#1461).

The runner is the real one, in process, as in `test_code_plugins`; the
plugin's `sync` returns `data` and Securo writes it as a connected bank.
"""
from __future__ import annotations

import copy
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.plugins import service
from app.plugins.manifest import parse_manifest
from tests import test_code_plugins as code_plugins
from tests.test_code_plugins import MANIFEST, PLUGIN

# The same fake catalog, in-process runner and in-memory sync locks.
catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
states = code_plugins.states
sync_locks = code_plugins.sync_locks
ids = code_plugins.ids


def _provider_manifest(**integration: Any) -> dict[str, Any]:
    manifest = copy.deepcopy(MANIFEST)
    manifest["contributes"]["integrations"][0].update(
        {"provides": ["accounts", "transactions", "holdings", "trades"], **integration}
    )
    return manifest


# --- The manifest -------------------------------------------------------------


def test_an_integration_declares_what_it_provides():
    manifest = parse_manifest(_provider_manifest())
    keys, signin = manifest.contributes.integrations
    assert keys.provides == ["accounts", "transactions", "holdings", "trades"]
    assert keys.is_provider
    assert signin.provides is None and not signin.is_provider


@pytest.mark.parametrize(
    "provides",
    [[], ["transactions"], ["bills"], ["trades"], ["accounts", "accounts"], ["accounts", "payees"]],
    ids=["empty", "transactions-without-accounts", "bills-without-accounts", "trades-without-holdings",
         "duplicate", "unknown-kind"],
)
def test_provides_must_hang_together(provides):
    with pytest.raises(ValidationError):
        parse_manifest(_provider_manifest(provides=provides))


def test_complete_feed_is_off_unless_declared():
    keys, _ = parse_manifest(_provider_manifest()).contributes.integrations
    assert keys.complete_feed is False
    keys, _ = parse_manifest(_provider_manifest(complete_feed=True)).contributes.integrations
    assert keys.complete_feed is True


def test_complete_feed_needs_transactions():
    with pytest.raises(ValidationError):
        parse_manifest(_provider_manifest(provides=["accounts"], complete_feed=True))


def test_provides_and_api_scopes_can_be_declared_together():
    manifest = parse_manifest(_provider_manifest())
    assert manifest.api_scopes and manifest.contributes.integrations[0].provides


@pytest.mark.asyncio
async def test_the_consent_shows_what_an_integration_provides(session: AsyncSession, ids, catalog, plugin_runner):
    catalog.manifests[catalog.commit] = _provider_manifest()
    workspace_id, _ = ids
    plan = await service.plan(session, workspace_id, PLUGIN, "install", lang="en")
    assert plan.code is not None
    by_key = {i["key"]: i for i in plan.code.integrations}
    assert by_key["keys"]["provides"] == ["accounts", "transactions", "holdings", "trades"]
    assert by_key["signin"]["provides"] is None


# --- The payload as a provider --------------------------------------------------

import uuid  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402

from sqlalchemy import select  # noqa: E402

from app.core.app_clock import app_today  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.account_card import AccountCard  # noqa: E402
from app.models.account_reserved_balance import AccountReservedBalance  # noqa: E402
from app.models.asset import Asset  # noqa: E402
from app.models.bank_connection import BankConnection  # noqa: E402
from app.models.transaction import Transaction  # noqa: E402
from app.models.payee import Payee  # noqa: E402
from app.plugins.contract import PayloadError, parse_payload  # noqa: E402
from app.services import account_service  # noqa: E402
from app.plugins.provider import PluginPayloadProvider, provider_name  # noqa: E402
from app.providers.base import ProviderNotConfiguredError  # noqa: E402
from app.services import connection_service  # noqa: E402

ALL_KINDS = ["accounts", "transactions", "holdings", "trades"]


def payload_data(*, transactions: Any = "default", holdings: Any = "default") -> dict[str, Any]:
    if transactions == "default":
        transactions = [
            {"external_id": "t1", "description": "Dividend", "amount": "12.34", "date": "2026-11-14", "type": "credit"},
            {"external_id": "t2", "description": "Fee", "amount": "1.00", "date": "2026-11-15", "type": "debit",
             "status": "pending"},
        ]
    if holdings == "default":
        holdings = [{"external_id": "A1:STK:1", "name": "Example ETF", "currency": "USD",
                     "current_value": "1000.00", "quantity": "10", "ticker": "EXMP"}]
    return {
        "contract": 1,
        "accounts": [{"external_id": "A1:USD", "name": "Broker Cash (USD)", "type": "investment",
                      "balance": "500.00", "currency": "USD", "institution_name": "Example Broker",
                      "transactions": transactions}],
        "holdings": holdings,
    }


def adapter(data: dict[str, Any], provides: list[str] | None = None) -> PluginPayloadProvider:
    payload = parse_payload(data, ALL_KINDS if provides is None else provides)
    assert payload is not None
    return PluginPayloadProvider(provider_name(PLUGIN), payload)


@pytest.fixture
async def bank_connection(session: AsyncSession, test_user, test_workspace) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        provider=provider_name(PLUGIN), external_id=str(uuid.uuid4()), institution_name="Ledger",
        credentials={}, settings={}, status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.commit()
    return connection


async def _pipeline(session, connection, data, user, *, provides: list[str] | None = None):
    return await connection_service.sync_connection(
        session, connection.id, connection.workspace_id, user.id, provider=adapter(data, provides)
    )


async def _rows(session, model, **where):
    query = select(model)
    if model is Transaction:
        # Synced rows only, not the account's opening balance.
        query = query.where(Transaction.external_id.is_not(None))
    for key, value in where.items():
        query = query.where(getattr(model, key) == value)
    return (await session.execute(query)).scalars().all()


@pytest.mark.asyncio
async def test_a_payload_syncs_like_a_connected_bank(session: AsyncSession, bank_connection, test_user):
    _, count, outcome = await _pipeline(session, bank_connection, payload_data(), test_user)
    assert outcome == "refreshed"
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    assert account.external_id == "A1:USD" and account.currency == "USD"
    transactions = await _rows(session, Transaction, account_id=account.id)
    assert {t.external_id: t.status for t in transactions} == {"t1": "posted", "t2": "pending"}
    assert {t.source for t in transactions} == {"sync"}
    (asset,) = await _rows(session, Asset, connection_id=bank_connection.id)
    assert (asset.source, asset.external_id, asset.units) == (provider_name(PLUGIN), "A1:STK:1", Decimal("10"))
    assert bank_connection.last_sync_at is not None


@pytest.mark.asyncio
async def test_a_transaction_brings_its_notes(session: AsyncSession, bank_connection, test_user):
    """The bank's full purpose text goes to the notes: searched and matched by rules, not shown in the list."""
    data = payload_data()
    data["accounts"][0]["transactions"][0]["notes"] = "Ihr Einkauf bei Example Shop, order 123-4567890"
    await _pipeline(session, bank_connection, data, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    notes = {t.external_id: t.notes for t in await _rows(session, Transaction, account_id=account.id)}
    assert notes == {"t1": "Ihr Einkauf bei Example Shop, order 123-4567890", "t2": None}


@pytest.mark.asyncio
async def test_a_transaction_brings_the_card_it_was_charged_on(session: AsyncSession, bank_connection, test_user):
    """One credit-card account can have several cards: the ending a plugin sends lands on the row and the account
    learns the card, as for a native provider."""
    data = payload_data(holdings=None)
    data["accounts"][0].update(external_id="C1:BRL", name="Card", type="credit_card", currency="BRL")
    data["accounts"][0]["transactions"][0]["card_masked_number"] = "4242"
    await _pipeline(session, bank_connection, data, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    endings = {t.external_id: t.card_masked_number for t in await _rows(session, Transaction, account_id=account.id)}
    assert endings == {"t1": "4242", "t2": None}
    assert [c.masked_number for c in await _rows(session, AccountCard, account_id=account.id)] == ["4242"]


def _account_txns(*transactions: dict[str, Any]) -> dict[str, Any]:
    return payload_data(transactions=list(transactions), holdings=None)


def _txn(
    external_id: str, *, status: str = "posted", notes: str | None = None, amount: str = "12.34"
) -> dict[str, Any]:
    # Keep the date inside the 14-day complete-feed sync window relative to
    # `app_today()` (ADR 0009) so cancelled-hold expiry tests do not age out.
    txn = {
        "external_id": external_id,
        "description": "Example Shop",
        "amount": amount,
        "date": (app_today() - timedelta(days=1)).isoformat(),
        "type": "debit",
        "status": status,
    }
    if notes is not None:
        txn["notes"] = notes
    return txn


async def _only_row(session, connection) -> Transaction:
    (account,) = await _rows(session, Account, connection_id=connection.id)
    (row,) = await _rows(session, Transaction, account_id=account.id)
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("posted_id", ["p1", "p2"], ids=["same-id", "new-id"])
async def test_notes_reach_a_pending_row_when_it_posts(
    session: AsyncSession, bank_connection, test_user, posted_id
):
    """The bank often adds the purpose text only on booking, under the same id
    or as a twin with a new one: the notes reach the row the hold left."""
    await _pipeline(session, bank_connection, _account_txns(_txn("p1", status="pending")), test_user)
    await _pipeline(session, bank_connection, _account_txns(_txn(posted_id, notes="Ihr Einkauf")), test_user)
    row = await _only_row(session, bank_connection)
    assert (row.external_id, row.status, row.notes) == (posted_id, "posted", "Ihr Einkauf")


@pytest.mark.asyncio
async def test_a_users_notes_stay_and_the_providers_join_them(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, _account_txns(_txn("p1", status="pending")), test_user)
    row = await _only_row(session, bank_connection)
    row.notes = "split with Alex"
    await session.commit()
    await _pipeline(session, bank_connection, _account_txns(_txn("p1", notes="Ihr Einkauf")), test_user)
    await _pipeline(session, bank_connection, _account_txns(_txn("p1", notes="Ihr Einkauf")), test_user)
    row = await _only_row(session, bank_connection)
    assert row.notes == "split with Alex Ihr Einkauf"


async def _complete_feed_sync(session, connection, data, user):
    payload = parse_payload(data, ALL_KINDS)
    assert payload is not None
    provider = PluginPayloadProvider(provider_name(PLUGIN), payload, complete_feed=True)
    return await connection_service.sync_connection(
        session, connection.id, connection.workspace_id, user.id, provider=provider
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [None, "typed over", "cleared"])
async def test_a_cancelled_hold_with_the_providers_notes_still_goes(
    session: AsyncSession, bank_connection, test_user, edit
):
    """Notes the plugin sent are not the user's work: a complete feed that
    drops the hold removes it. Notes the user changed (or cleared) keep it,
    also after a sync that still listed the hold with the plugin's notes."""
    hold = _txn("h1", status="pending", notes="Hotel deposit")
    await _complete_feed_sync(session, bank_connection, _account_txns(hold, _txn("k1", amount="99.00")), test_user)
    if edit is not None:
        row = next(r for r in await _rows(session, Transaction, external_id="h1"))
        row.notes = "Hotel deposit, refund due" if edit == "typed over" else None
        await session.commit()
    # A sync that still lists the hold, its notes unchanged, must not undo the edit.
    await _complete_feed_sync(session, bank_connection, _account_txns(hold, _txn("k1", amount="99.00")), test_user)

    await _complete_feed_sync(session, bank_connection, _account_txns(_txn("k1", amount="99.00")), test_user)

    kept = {r.external_id for r in await _rows(session, Transaction)}
    assert kept == ({"k1"} if edit is None else {"h1", "k1"})


@pytest.mark.asyncio
async def test_a_hold_whose_notes_grew_from_the_provider_still_goes(
    session: AsyncSession, bank_connection, test_user
):
    """Notes the plugin added on a later sync are still its own."""
    await _complete_feed_sync(
        session, bank_connection, _account_txns(_txn("h1", status="pending"), _txn("k1", amount="99.00")), test_user
    )
    await _complete_feed_sync(
        session, bank_connection,
        _account_txns(_txn("h1", status="pending", notes="Hotel deposit"), _txn("k1", amount="99.00")), test_user,
    )
    row = next(r for r in await _rows(session, Transaction, external_id="h1"))
    assert row.notes == "Hotel deposit"

    await _complete_feed_sync(session, bank_connection, _account_txns(_txn("k1", amount="99.00")), test_user)

    assert {r.external_id for r in await _rows(session, Transaction)} == {"k1"}


def test_notes_longer_than_the_column_are_refused():
    data = payload_data()
    data["accounts"][0]["transactions"][0]["notes"] = "x" * 1001
    with pytest.raises(PayloadError):
        parse_payload(data, ALL_KINDS)


async def _t1(session, bank_connection):
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    (row,) = await _rows(session, Transaction, account_id=account.id, external_id="t1")
    return row


def _with_text(**fields):
    data = payload_data()
    data["accounts"][0]["transactions"][0].update(fields)
    return data


@pytest.mark.asyncio
async def test_a_plugin_corrects_its_text_on_rows_nobody_edited(session: AsyncSession, bank_connection, test_user):
    """A plugin that learns to read its bank better sends better text for rows it sent before: they take it."""
    await _pipeline(session, bank_connection, _with_text(description="VISAEXAMPLE SHOP", payee="VISAEXAMPLE SHOP", notes="raw"), test_user)
    await _pipeline(session, bank_connection, _with_text(description="EXAMPLE SHOP", payee="EXAMPLE SHOP", notes="Ihr Einkauf"), test_user)
    row = await _t1(session, bank_connection)
    assert (row.description, row.payee, row.notes) == ("EXAMPLE SHOP", "EXAMPLE SHOP", "Ihr Einkauf")
    payee = await session.get(Payee, row.payee_id) if row.payee_id else None
    assert payee is not None and payee.name == "EXAMPLE SHOP"


@pytest.mark.asyncio
async def test_text_someone_edited_stays(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, _with_text(description="VISAEXAMPLE SHOP", payee="VISAEXAMPLE SHOP", notes="raw"), test_user)
    row = await _t1(session, bank_connection)
    row.description, row.payee, row.notes = "Groceries", "My shop", "split with Ann"
    await session.commit()
    await _pipeline(session, bank_connection, _with_text(description="EXAMPLE SHOP", payee="EXAMPLE SHOP", notes="Ihr Einkauf"), test_user)
    row = await _t1(session, bank_connection)
    assert (row.description, row.payee, row.notes) == ("Groceries", "My shop", "split with Ann")


@pytest.mark.asyncio
async def test_an_amount_the_column_rounds_still_takes_a_correction(session: AsyncSession, bank_connection, test_user):
    """The contract takes eight decimals, the row's column keeps two.

    The snapshot records the figure the column stores, so a later correction
    still applies; and a payload repeating the same rounded amount is not an
    edit, so it must not clear what the amount block clears (a typed
    conversion is the one that shows it). SQLite doesn't round the column, so
    the three decimals here are what make an unrounded comparison fail.
    """
    await _pipeline(session, bank_connection, _with_text(amount="12.345", type="credit"), test_user)
    row = await _t1(session, bank_connection)
    assert row.raw_data["securo_synced"]["amount"] == "12.35"

    row.amount_primary_typed = Decimal("99.99")
    await session.commit()
    await _pipeline(session, bank_connection, _with_text(amount="12.345", type="credit"), test_user)
    row = await _t1(session, bank_connection)
    assert row.amount_primary_typed == Decimal("99.99")

    await _pipeline(session, bank_connection, _with_text(amount="13.00", type="credit"), test_user)
    row = await _t1(session, bank_connection)
    assert (row.amount, row.raw_data["securo_synced"]["amount"]) == (Decimal("13.00"), "13.00")


@pytest.mark.asyncio
async def test_a_twin_under_a_new_id_corrects_the_notes_and_later_syncs_still_can(
    session: AsyncSession, bank_connection, test_user
):
    """A pending row that posts as a twin under a new id takes the twin's
    notes in place of its own, not beside them, so they stay the plugin's and
    a later correction reaches them too."""
    await _pipeline(session, bank_connection, _account_txns(_txn("p1", status="pending", notes="raw")), test_user)
    await _pipeline(session, bank_connection, _account_txns(_txn("p2", notes="Ihr Einkauf")), test_user)
    row = await _only_row(session, bank_connection)
    assert (row.external_id, row.notes) == ("p2", "Ihr Einkauf")

    await _pipeline(session, bank_connection, _account_txns(_txn("p2", notes="Ihr Einkauf, order 123")), test_user)
    row = await _only_row(session, bank_connection)
    assert row.notes == "Ihr Einkauf, order 123"


@pytest.mark.asyncio
async def test_a_twin_under_a_new_id_corrects_the_payee_and_later_syncs_still_can(
    session: AsyncSession, bank_connection, test_user
):
    """The payee follows a twin under a new id like the notes do, linked
    payee included, so the row doesn't read as edited from then on."""
    await _pipeline(session, bank_connection, _account_txns({**_txn("p1", status="pending"), "payee": "VISA SHOP"}), test_user)
    await _pipeline(session, bank_connection, _account_txns({**_txn("p2"), "payee": "Example Shop"}), test_user)
    row = await _only_row(session, bank_connection)
    assert (row.external_id, row.payee) == ("p2", "Example Shop")
    payee = await session.get(Payee, row.payee_id) if row.payee_id else None
    assert payee is not None and payee.name == "Example Shop"

    await _pipeline(session, bank_connection, _account_txns({**_txn("p2"), "payee": "Example Shop GmbH"}), test_user)
    row = await _only_row(session, bank_connection)
    payee = await session.get(Payee, row.payee_id) if row.payee_id else None
    assert row.payee == "Example Shop GmbH" and payee is not None and payee.name == "Example Shop GmbH"


@pytest.mark.asyncio
async def test_a_stale_pending_twin_leaves_the_posted_row_as_it_is(
    session: AsyncSession, bank_connection, test_user
):
    """A pending entry that comes back under its old id after the row posted
    changes neither its payee nor its notes, nor the snapshot later
    corrections compare against."""
    pending = {**_txn("p1", status="pending", notes="raw"), "payee": "VISA SHOP"}
    posted = {**_txn("p2", notes="Ihr Einkauf"), "payee": "Example Shop"}
    await _pipeline(session, bank_connection, _account_txns(pending), test_user)
    await _pipeline(session, bank_connection, _account_txns(posted), test_user)
    await _pipeline(session, bank_connection, _account_txns(pending), test_user)
    row = await _only_row(session, bank_connection)
    assert (row.external_id, row.status, row.payee, row.notes) == ("p2", "posted", "Example Shop", "Ihr Einkauf")
    sent = (row.raw_data or {})["securo_synced"]
    assert (sent["payee"], sent["notes"]) == ("Example Shop", "Ihr Einkauf")


@pytest.mark.asyncio
async def test_a_payee_a_stale_pending_twin_fills_in_still_takes_a_correction(
    session: AsyncSession, bank_connection, test_user
):
    """A posted row with no payee takes one from a stale pending twin; the
    snapshot records it, so the posted entry's later correction applies."""
    await _pipeline(session, bank_connection, _account_txns(_txn("p1", status="pending")), test_user)
    await _pipeline(session, bank_connection, _account_txns(_txn("p2")), test_user)
    await _pipeline(session, bank_connection, _account_txns({**_txn("p1", status="pending"), "payee": "VISA SHOP"}), test_user)
    row = await _only_row(session, bank_connection)
    assert (row.status, row.payee) == ("posted", "VISA SHOP")
    external_id = row.external_id
    assert external_id is not None

    corrected = {**_txn(external_id), "payee": "Example Shop"}
    await _pipeline(session, bank_connection, _account_txns(corrected), test_user)
    row = await _only_row(session, bank_connection)
    assert row.payee == "Example Shop"


@pytest.mark.asyncio
async def test_a_hidden_row_takes_no_correction_from_its_twin(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, _account_txns({**_txn("p1", status="pending"), "payee": "VISA SHOP"}), test_user)
    row = await _only_row(session, bank_connection)
    row.is_ignored = True
    await session.commit()
    await _pipeline(session, bank_connection, _account_txns({**_txn("p2", notes="Ihr Einkauf"), "payee": "Example Shop"}), test_user)
    row = await _only_row(session, bank_connection)
    assert (row.payee, row.notes) == ("VISA SHOP", None)


@pytest.mark.asyncio
async def test_a_payee_of_only_spaces_is_none(session: AsyncSession, bank_connection, test_user):
    """Securo can't name a payee entity after blank text: a blank payee is none, sent first or as a correction."""
    await _pipeline(session, bank_connection, _with_text(payee="   "), test_user)
    row = await _t1(session, bank_connection)
    assert (row.payee, row.payee_id) == (None, None)

    await _pipeline(session, bank_connection, _with_text(payee="Example Shop"), test_user)
    await _pipeline(session, bank_connection, _with_text(payee="  "), test_user)
    row = await _t1(session, bank_connection)
    assert (row.payee, row.payee_id) == (None, None)


@pytest.mark.asyncio
async def test_notes_someone_cleared_stay_cleared_after_the_plugin_sends_none(
    session: AsyncSession, bank_connection, test_user
):
    """A payload without notes must not make the cleared row look like the plugin's again."""
    await _pipeline(session, bank_connection, _with_text(notes="raw"), test_user)
    row = await _t1(session, bank_connection)
    row.notes = None
    await session.commit()
    await _pipeline(session, bank_connection, _with_text(notes=None), test_user)
    await _pipeline(session, bank_connection, _with_text(notes="corrected"), test_user)
    row = await _t1(session, bank_connection)
    assert row.notes is None


@pytest.mark.asyncio
async def test_notes_someone_cleared_stay_cleared(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, _with_text(notes="raw"), test_user)
    row = await _t1(session, bank_connection)
    row.notes = None
    await session.commit()
    await _pipeline(session, bank_connection, _with_text(notes="raw"), test_user)
    await _pipeline(session, bank_connection, _with_text(notes="Ihr Einkauf"), test_user)
    row = await _t1(session, bank_connection)
    assert row.notes is None


@pytest.mark.asyncio
async def test_a_row_from_before_the_snapshot_gets_its_empty_notes_filled(session: AsyncSession, bank_connection, test_user):
    """Rows a plugin sent before Securo kept what it sent: their empty notes are filled, nothing else is guessed."""
    await _pipeline(session, bank_connection, _with_text(description="VISAEXAMPLE SHOP", payee="VISAEXAMPLE SHOP"), test_user)
    row = await _t1(session, bank_connection)
    row.raw_data = None
    await session.commit()
    await _pipeline(session, bank_connection, _with_text(description="EXAMPLE SHOP", payee="EXAMPLE SHOP", notes="Ihr Einkauf"), test_user)
    row = await _t1(session, bank_connection)
    assert (row.description, row.payee, row.notes) == ("EXAMPLE SHOP", "VISAEXAMPLE SHOP", "Ihr Einkauf")


@pytest.mark.asyncio
async def test_the_same_payload_twice_adds_nothing(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, payload_data(), test_user)
    await _pipeline(session, bank_connection, payload_data(), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    assert len(await _rows(session, Transaction, account_id=account.id)) == 2
    assert len(await _rows(session, Asset, connection_id=bank_connection.id)) == 1


@pytest.mark.asyncio
async def test_a_pending_transaction_settles(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, payload_data(), test_user)
    settled = payload_data()
    settled["accounts"][0]["transactions"][1]["status"] = "posted"
    await _pipeline(session, bank_connection, settled, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    statuses = {t.external_id: t.status for t in await _rows(session, Transaction, account_id=account.id)}
    assert statuses == {"t1": "posted", "t2": "posted"}


@pytest.mark.asyncio
async def test_holdings_not_fetched_are_left_and_an_empty_list_archives(
    session: AsyncSession, bank_connection, test_user
):
    await _pipeline(session, bank_connection, payload_data(), test_user)
    await _pipeline(session, bank_connection, payload_data(holdings=None), test_user)
    (asset,) = await _rows(session, Asset, connection_id=bank_connection.id)
    assert not asset.is_archived
    await _pipeline(session, bank_connection, payload_data(holdings=[]), test_user)
    await session.refresh(asset)
    assert asset.is_archived


@pytest.mark.asyncio
async def test_transactions_not_fetched_are_a_partial_feed(session: AsyncSession, bank_connection, test_user):
    await _pipeline(session, bank_connection, payload_data(transactions=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    assert await _rows(session, Transaction, account_id=account.id) == []
    assert bank_connection.last_sync_at is None


def payload_with_reserved(reserved: Any) -> dict[str, Any]:
    data = payload_data()
    data["accounts"][0]["reserved_balances"] = reserved
    return data


#: Reserves kept in the account's own currency (USD), plus one in another (BRL).
POCKETS = [
    {"external_id": "emergency-fund", "name": "Emergency fund", "currency": "USD", "amount": "0"},
    {"external_id": "round-up", "name": "Round-up savings", "currency": "USD", "amount": "2000"},
    {"external_id": "brl-pocket", "name": "Poupanca", "currency": "BRL", "amount": "75"},
]


async def _reserved_rows(session: AsyncSession, bank_connection) -> list[AccountReservedBalance]:
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    rows = await _rows(session, AccountReservedBalance, account_id=account.id)
    return sorted(rows, key=lambda row: row.external_id)


@pytest.mark.asyncio
async def test_reserved_balances_from_a_payload_are_stored_and_never_summed(
    session: AsyncSession, bank_connection, test_user, test_workspace
):
    """ADR 0022 through the plugin path: kept under the account, out of every total."""
    _, _, outcome = await _pipeline(session, bank_connection, payload_with_reserved(POCKETS), test_user)
    assert outcome == "refreshed"

    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    rows = await _reserved_rows(session, bank_connection)
    assert [(r.external_id, r.name, r.currency, r.amount) for r in rows] == [
        ("brl-pocket", "Poupanca", "BRL", Decimal("75")),
        ("emergency-fund", "Emergency fund", "USD", Decimal("0")),
        ("round-up", "Round-up savings", "USD", Decimal("2000")),
    ]
    assert {r.workspace_id for r in rows} == {test_workspace.id}

    # The balance stays the one the plugin reported.
    assert account.balance == Decimal("500.00")
    await session.refresh(account, ["reserved_balances"])
    display = account_service.serialize_account(account, None, None)
    assert sorted(r["external_id"] for r in display["reserved_balances"]) == [
        "brl-pocket", "emergency-fund", "round-up",
    ]
    # Same-currency subtotal only: the BRL pocket never adds to a USD account.
    assert display["reserved_total"] == 2000.0
    assert display["current_balance"] == 500.0


@pytest.mark.asyncio
async def test_reserved_balances_omitted_are_kept_and_an_empty_list_clears_them(
    session: AsyncSession, bank_connection, test_user
):
    await _pipeline(session, bank_connection, payload_with_reserved(POCKETS), test_user)
    assert len(await _reserved_rows(session, bank_connection)) == 3

    # The plugin didn't report the collection this run: what Securo stored stays.
    await _pipeline(session, bank_connection, payload_data(), test_user)
    assert len(await _reserved_rows(session, bank_connection)) == 3

    # An explicit empty list is authoritative: the plugin has none active.
    await _pipeline(session, bank_connection, payload_with_reserved([]), test_user)
    assert await _reserved_rows(session, bank_connection) == []


@pytest.mark.asyncio
async def test_a_plugin_connection_is_never_synced_without_its_plugin(
    session: AsyncSession, bank_connection, test_user
):
    with pytest.raises(ProviderNotConfiguredError, match="synced by its plugin"):
        await connection_service.sync_connection(
            session, bank_connection.id, bank_connection.workspace_id, test_user.id
        )


@pytest.mark.asyncio
async def test_the_bank_sync_schedule_leaves_plugin_connections_to_their_plugin(
    session: AsyncSession, bank_connection, test_user, test_workspace, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.tasks import sync_tasks

    native = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, provider="test",
        external_id="native", institution_name="Bank", credentials={"token": "x"}, settings={},
        status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(native)
    await session.commit()
    engine = AsyncMock()
    monkeypatch.setattr(sync_tasks, "_make_session_maker", lambda: (engine, lambda: session))
    synced = AsyncMock(return_value="refreshed")
    monkeypatch.setattr(sync_tasks, "_sync_one", synced)
    await sync_tasks._sync_all()
    assert [call.args[1] for call in synced.await_args_list] == [native.id]


# --- Syncing a provider plugin through the runner ------------------------------------

import json  # noqa: E402

from app.models.plugin_connection import PluginConnection  # noqa: E402
from app.models.workspace_plugin import WorkspacePlugin  # noqa: E402
from app.plugins import connections, vault  # noqa: E402
from tests.test_code_plugins import V1, _apply, _connect, _tarball  # noqa: E402
from unittest.mock import patch  # noqa: E402

PROVIDER_SOURCE = (
    "import json\n"
    f"PAYLOAD = json.loads({json.dumps(json.dumps(payload_data()))})\n"
    '''
class Plugin:
    def sync(self, params, context):
        mode = context.config.get("account") or "ok"
        runs = params["state"].get("runs", 0)
        if mode == "limited":
            raise type("RateLimited", (Exception,), {})("slow down")
        if mode == "expired":
            raise type("NeedsAuth", (Exception,), {})("sign in again")
        state = {"runs": runs + 1, "since": params.get("since")}
        if mode == "pending":
            return {"state": state, "data": None}
        data = {"contract": 1, "accounts": [{"external_id": "x"}]} if mode == "invalid" else PAYLOAD
        return {"state": state, "secrets": {"refreshed": str(runs + 1)}, "data": data}

plugin = Plugin()
'''
)


@pytest.fixture
def provider_catalog(catalog):
    catalog.manifests[V1] = _provider_manifest()
    catalog.archives[V1] = _tarball(PROVIDER_SOURCE)
    return catalog


async def _provider_connection(session, ids, mode="ok") -> PluginConnection:
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    values = {"api_key": "sk_live_1"} if mode == "ok" else {"api_key": "sk_live_1", "account": mode}
    connection, _ = await _connect(session, workspace_id, user_id, **values)
    return connection


async def _bank(session, connection) -> BankConnection:
    bank = await session.get(BankConnection, connection.bank_connection_id)
    assert bank is not None
    await session.refresh(bank)
    return bank


@pytest.mark.asyncio
async def test_connecting_a_provider_integration_adds_a_bank_connection(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    connection = await _provider_connection(session, ids)
    bank = await _bank(session, connection)
    assert (bank.provider, bank.external_id, bank.status) == (provider_name(PLUGIN), str(connection.id), "active")
    assert bank.institution_name == "Ledger" and bank.credentials == {}
    assert bank.workspace_id == connection.workspace_id and bank.user_id == ids[1]


@pytest.mark.asyncio
async def test_a_sync_writes_the_records_and_keeps_the_cursor(session: AsyncSession, ids, provider_catalog, plugin_runner):
    connection = await _provider_connection(session, ids)
    await connections.sync(session, connection)
    assert (connection.status, connection.last_error, connection.state["runs"]) == ("active", None, 1)
    assert connection.state["since"] is None
    bank = await _bank(session, connection)
    assert bank.status == "active" and bank.last_sync_at is not None
    (account,) = await _rows(session, Account, connection_id=bank.id)
    account_id, first_sync = account.id, bank.last_sync_at
    assert len(await _rows(session, Transaction, account_id=account_id)) == 2
    assert len(await _rows(session, Asset, connection_id=bank.id)) == 1

    await connections.sync(session, connection)
    assert connection.state["runs"] == 2
    assert connection.state["since"] == (first_sync.date() - timedelta(days=14)).isoformat()
    assert len(await _rows(session, Transaction, account_id=account_id)) == 2
    assert vault.unseal(connection.secrets)["refreshed"] == "2"


@pytest.mark.parametrize("vouched", [True, False])
@pytest.mark.asyncio
async def test_the_sync_hands_on_whether_the_feed_is_complete(
    session: AsyncSession, ids, provider_catalog, plugin_runner, vouched
):
    provider_catalog.manifests[V1] = _provider_manifest(complete_feed=True) if vouched else _provider_manifest()
    connection = await _provider_connection(session, ids)
    seen = []

    async def capture(*args, provider=None, **kwargs):
        assert provider is not None
        seen.append(provider.complete_feed)

    with patch("app.services.connection_service.sync_connection", new=capture):
        await connections.sync(session, connection)
    assert seen == [vouched]


@pytest.mark.asyncio
async def test_an_update_during_the_call_does_not_vouch_for_the_old_reply(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    connection = await _provider_connection(session, ids)
    original_call = connections._call
    seen = []

    async def call_then_update(session, connection, method, params, record=None):
        result = await original_call(session, connection, method, params, record)
        installed = await session.scalar(
            select(WorkspacePlugin).where(
                WorkspacePlugin.workspace_id == connection.workspace_id,
                WorkspacePlugin.plugin_id == connection.plugin_id,
            )
        )
        installed.manifest = _provider_manifest(complete_feed=True)
        await session.commit()
        return result

    async def capture(*args, provider=None, **kwargs):
        assert provider is not None
        seen.append(provider.complete_feed)

    with (
        patch.object(connections, "_call", new=call_then_update),
        patch("app.services.connection_service.sync_connection", new=capture),
    ):
        await connections.sync(session, connection)
    assert seen == [False]


@pytest.mark.asyncio
async def test_a_suspension_during_the_run_is_raised_and_keeps_only_the_secrets(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    """ADR 0052: nothing is written, and the run is never recorded as a sync."""
    from app.services.connection_service import WorkspaceSuspendedError

    connection = await _provider_connection(session, ids)
    before = connection.status

    async def suspended(*args, **kwargs):
        raise WorkspaceSuspendedError("suspended")

    with (
        patch("app.services.connection_service.sync_connection", new=suspended),
        pytest.raises(WorkspaceSuspendedError),
    ):
        await connections.sync(session, connection)
    await session.refresh(connection)
    assert (connection.status, connection.failures, connection.state) == (before, 0, {})
    assert vault.unseal(connection.secrets)["refreshed"] == "1"
    bank = await _bank(session, connection)
    assert (bank.status, bank.last_sync_at) == ("active", None)


@pytest.mark.asyncio
async def test_nothing_fetched_keeps_the_cursor_and_writes_nothing(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    connection = await _provider_connection(session, ids, "pending")
    await connections.sync(session, connection)
    assert (connection.status, connection.state["runs"]) == ("active", 1)
    bank = await _bank(session, connection)
    assert await _rows(session, Account, connection_id=bank.id) == []
    assert bank.last_sync_at is None


@pytest.mark.asyncio
async def test_invalid_data_is_a_failure_that_keeps_secrets_but_not_the_cursor(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    connection = await _provider_connection(session, ids, "invalid")
    await connections.sync(session, connection)
    assert connection.status == "error" and connection.failures == 1
    assert "invalid data from the plugin" in (connection.last_error or "")
    assert connection.state == {}
    assert vault.unseal(connection.secrets)["refreshed"] == "1"
    bank = await _bank(session, connection)
    assert bank.status == "error"
    assert await _rows(session, Account, connection_id=bank.id) == []


@pytest.mark.asyncio
async def test_a_signed_out_service_asks_to_reconnect(session: AsyncSession, ids, provider_catalog, plugin_runner):
    connection = await _provider_connection(session, ids, "expired")
    await connections.sync(session, connection)
    assert connection.status == "needs_auth"
    assert (await _bank(session, connection)).status == "expired"


@pytest.mark.asyncio
async def test_a_rate_limited_service_is_no_failure(session: AsyncSession, ids, provider_catalog, plugin_runner):
    connection = await _provider_connection(session, ids, "limited")
    await connections.sync(session, connection)
    assert (connection.status, connection.failures, connection.state) == ("active", 0, {})
    assert "slow down" in (connection.last_error or "")
    assert not connections.due(connection)
    assert (await _bank(session, connection)).status == "active"


@pytest.mark.asyncio
async def test_a_provider_without_its_bank_connection_fails_and_keeps_the_cursor(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    connection = await _provider_connection(session, ids)
    connection.bank_connection_id = None
    await session.commit()
    await connections.sync(session, connection)
    assert (connection.status, connection.state) == ("error", {})
    assert "bank connection is gone" in (connection.last_error or "")
    assert await _rows(session, Account) == []


@pytest.mark.asyncio
async def test_a_failed_write_is_retried_from_the_same_cursor(
    session: AsyncSession, ids, provider_catalog, plugin_runner, monkeypatch
):
    connection = await _provider_connection(session, ids)

    async def broken(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(connection_service, "sync_connection", broken)
    await connections.sync(session, connection)
    failed = await session.get(PluginConnection, connection.id)
    assert failed is not None and failed.status == "error" and failed.state == {}
    message = failed.last_error or ""
    assert "RuntimeError" in message and "database went away" not in message


# --- Disconnecting, removing and updating ------------------------------------------

from httpx import AsyncClient  # noqa: E402

from tests.test_code_plugins import V2  # noqa: E402


def _publish(catalog, commit: str, change) -> None:
    manifest = copy.deepcopy(catalog.manifests[catalog.commit])
    change(manifest)
    catalog.manifests[commit] = manifest
    catalog.archives[commit] = _tarball(PROVIDER_SOURCE + "\n# " + commit)
    catalog.commit = commit


async def _synced(session, ids) -> tuple[PluginConnection, uuid.UUID, uuid.UUID]:
    """A provider connection after one sync: its bank connection id and its asset id."""
    connection = await _provider_connection(session, ids)
    await connections.sync(session, connection)
    bank_id = connection.bank_connection_id
    assert bank_id is not None
    (asset,) = await _rows(session, Asset, connection_id=bank_id)
    (account,) = await _rows(session, Account, connection_id=bank_id)
    # While synced, the account shows under its institution's name.
    assert account.display_name == "Example Broker"
    return connection, bank_id, asset.id


async def _disconnected_like_a_bank(session, bank_id: uuid.UUID, asset_id: uuid.UUID) -> None:
    session.expire_all()
    assert await session.get(BankConnection, bank_id) is None
    assert await _rows(session, Account, connection_id=bank_id) == []
    asset = await session.get(Asset, asset_id)
    # Archived and kept, as a native disconnect leaves it (Postgres also clears its connection_id).
    assert asset is not None and asset.is_archived


@pytest.mark.asyncio
async def test_removing_the_connection_disconnects_its_bank(session: AsyncSession, ids, provider_catalog, plugin_runner):
    connection, bank_id, asset_id = await _synced(session, ids)
    await connections.delete(session, connection)
    await _disconnected_like_a_bank(session, bank_id, asset_id)


async def _unlinked_keeping_records(session, bank_id: uuid.UUID, asset_id: uuid.UUID) -> None:
    """The bank connection is gone, but its accounts and transactions stay as manual ones."""
    session.expire_all()
    assert await session.get(BankConnection, bank_id) is None
    (account,) = (await session.scalars(select(Account).where(Account.external_id == "A1:USD"))).all()
    assert account.connection_id is None
    # Named after itself again, not after the institution the sync showed.
    assert account.display_name is None and account.name == "Broker Cash (USD)"
    synced = await _rows(session, Transaction, account_id=account.id)
    assert sorted(t.external_id for t in synced) == ["t1", "t2"]
    # Its balance carries over: the opening balance makes the transactions add up to it.
    detail = await account_service.get_account_summary(session, account.id, account.workspace_id)
    assert detail is not None and Decimal(str(detail["current_balance"])) == Decimal("500.00")
    asset = await session.get(Asset, asset_id)
    assert asset is not None and asset.is_archived


@pytest.mark.asyncio
async def test_removing_the_plugin_keeps_what_its_banks_synced(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    _, bank_id, asset_id = await _synced(session, ids)
    plan = await service.plan(session, ids[0], PLUGIN, "remove", lang="en")
    assert plan.code is not None and plan.code.unlinks == 1
    await _apply(session, ids[0], ids[1], "remove")
    await _unlinked_keeping_records(session, bank_id, asset_id)
    assert await session.scalar(select(PluginConnection.id)) is None


@pytest.mark.asyncio
async def test_an_update_that_stops_providing_removes_the_connection_but_keeps_the_records(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    _, bank_id, asset_id = await _synced(session, ids)
    _publish(provider_catalog, V2, lambda m: m["contributes"]["integrations"][0].pop("provides"))
    plan = await service.plan(session, ids[0], PLUGIN, "update", lang="en")
    assert plan.code is not None and plan.code.unlinks == 1
    await _apply(session, ids[0], ids[1], "update")
    await _unlinked_keeping_records(session, bank_id, asset_id)
    assert await session.scalar(select(PluginConnection.id)) is None


@pytest.mark.asyncio
async def test_an_update_that_keeps_providing_unlinks_nothing(
    session: AsyncSession, ids, provider_catalog, plugin_runner
):
    await _synced(session, ids)
    _publish(provider_catalog, V2, lambda m: m.update(version="1.1.0"))
    plan = await service.plan(session, ids[0], PLUGIN, "update", lang="en")
    assert plan.code is not None and plan.code.unlinks == 0


@pytest.mark.asyncio
async def test_an_update_that_starts_providing_adds_the_bank_connection(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    assert connection.bank_connection_id is None
    _publish(catalog, V2, lambda m: m["contributes"]["integrations"][0].update(provides=["accounts"]))
    await _apply(session, workspace_id, user_id, "update")
    await session.refresh(connection)
    bank = await _bank(session, connection)
    assert bank.provider == provider_name(PLUGIN)


@pytest.mark.asyncio
async def test_bank_connections_api_syncs_and_disconnects_through_the_plugin(
    client: AsyncClient, auth_headers: dict, provider_catalog, plugin_runner, monkeypatch
):
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda connection_id: None)
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    assert (await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=auth_headers)).status_code == 200
    created = await client.post(
        "/api/plugins/connections",
        json={"plugin_id": PLUGIN, "integration": "keys", "name": "Main", "values": {"api_key": "sk_live_9"}},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text

    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    assert bank["provider"] == provider_name(PLUGIN) and bank["display_name"] == "Main"
    synced = await client.post(f"/api/connections/{bank['id']}/sync", headers=auth_headers)
    assert synced.status_code == 200, synced.text
    assert synced.json()["sync_outcome"] == "refreshed" and synced.json()["last_sync_at"]
    accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    assert [a["name"] for a in accounts if a.get("connection_id") == bank["id"]] == ["Broker Cash (USD)"]

    assert (await client.delete(f"/api/connections/{bank['id']}", headers=auth_headers)).status_code == 204
    assert (await client.get("/api/connections", headers=auth_headers)).json() == []
    assert (await client.get("/api/plugins/connections", headers=auth_headers)).json() == []


@pytest.mark.asyncio
async def test_bank_connections_api_reports_a_plugin_that_needs_sign_in(
    client: AsyncClient, auth_headers: dict, provider_catalog, plugin_runner, monkeypatch
):
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda connection_id: None)
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=auth_headers)
    await client.post(
        "/api/plugins/connections",
        json={"plugin_id": PLUGIN, "integration": "keys", "values": {"api_key": "k", "account": "expired"}},
        headers=auth_headers,
    )
    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    synced = await client.post(f"/api/connections/{bank['id']}/sync", headers=auth_headers)
    assert synced.status_code == 410
    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    assert bank["status"] == "expired"

    monkeypatch.setenv("PLUGINS_ENABLED", "false")
    off = await client.post(f"/api/connections/{bank['id']}/sync", headers=auth_headers)
    assert off.status_code == 503 and "turned off" in off.json()["detail"]


# --- Managing a plugin's connection from Bank Connections ---------------------------------


async def _api_connected(client: AsyncClient, auth_headers: dict, values: dict) -> dict:
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    assert (await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=auth_headers)).status_code == 200
    created = await client.post(
        "/api/plugins/connections",
        json={"plugin_id": PLUGIN, "integration": "keys", "name": "Main", "values": values},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["connection"]


@pytest.mark.asyncio
async def test_bank_connections_api_says_when_the_service_throttled_the_sync(
    client: AsyncClient, auth_headers: dict, provider_catalog, plugin_runner, monkeypatch
):
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda connection_id: None)
    await _api_connected(client, auth_headers, {"api_key": "k", "account": "limited"})
    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    synced = await client.post(f"/api/connections/{bank['id']}/sync", headers=auth_headers)
    assert synced.status_code == 200, synced.text
    assert synced.json()["sync_outcome"] == "rate_limited" and synced.json()["status"] == "active"


@pytest.mark.asyncio
async def test_bank_connections_say_which_plugin_syncs_them(
    client: AsyncClient, auth_headers: dict, provider_catalog, plugin_runner, monkeypatch
):
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda connection_id: None)
    connection = await _api_connected(client, auth_headers, {"api_key": "sk_live_1"})
    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    assert (bank["plugin_connection_id"], bank["plugin_id"], bank["integration"]) == (connection["id"], PLUGIN, "keys")


@pytest.mark.asyncio
async def test_new_values_keep_blank_secrets_and_sync_afresh(
    client: AsyncClient, auth_headers: dict, provider_catalog, plugin_runner, monkeypatch, session: AsyncSession
):
    queued: list = []
    monkeypatch.setattr("app.api.plugins._queue_sync", queued.append)
    connection = await _api_connected(client, auth_headers, {"api_key": "sk_live_1", "account": "expired"})
    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    assert (await client.post(f"/api/connections/{bank['id']}/sync", headers=auth_headers)).status_code == 410

    updated = await client.put(
        f"/api/plugins/connections/{connection['id']}/values",
        json={"name": "Renamed", "values": {"api_key": "", "account": "ok"}},
        headers=auth_headers,
    )
    assert updated.status_code == 200, updated.text
    assert (updated.json()["status"], updated.json()["config"], updated.json()["name"]) == ("pending", {"account": "ok"}, "Renamed")
    stored = await session.get(PluginConnection, uuid.UUID(connection["id"]))
    assert stored is not None and vault.unseal(stored.secrets)["api_key"] == "sk_live_1"
    (bank,) = (await client.get("/api/connections", headers=auth_headers)).json()
    assert (bank["status"], bank["display_name"]) == ("active", "Renamed")
    assert len(queued) == 2  # the first sync, and the one after the new values

    bad = await client.put(
        f"/api/plugins/connections/{connection['id']}/values", json={"values": {"nope": "x"}}, headers=auth_headers
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_the_connection_shows_the_institution_logo_its_accounts_name(
    session: AsyncSession, bank_connection, test_user
):
    data = payload_data()
    data["accounts"][0]["institution_logo"] = "broker"
    payload = parse_payload(data, ALL_KINDS, {"broker"})
    assert payload is not None
    logo = "/api/plugins/logos/" + "a" * 64
    provider = PluginPayloadProvider(provider_name(PLUGIN), payload, {"broker": logo})
    await connection_service.sync_connection(
        session, bank_connection.id, bank_connection.workspace_id, test_user.id, provider=provider
    )
    await session.refresh(bank_connection)
    assert bank_connection.logo_url == logo


def test_an_account_can_only_name_a_logo_the_manifest_ships():
    data = payload_data()
    data["accounts"][0]["institution_logo"] = "elsewhere"
    with pytest.raises(PayloadError, match="logos have no such key"):
        parse_payload(data, ALL_KINDS, {"broker"})
    data["accounts"][0].pop("institution_logo")
    data["accounts"][0]["institution_logo_url"] = "https://tracker.example/pixel.png"
    with pytest.raises(PayloadError, match="institution_logo_url"):
        parse_payload(data, ALL_KINDS, {"broker"})



@pytest.mark.asyncio
async def test_new_values_keep_what_the_plugin_stored_and_wait_for_a_sync(
    session: AsyncSession, ids, provider_catalog, plugin_runner, sync_locks
):
    connection = await _provider_connection(session, ids)
    secrets = vault.unseal(connection.secrets)
    connection.secrets = vault.seal({**secrets, "refresh_token": "kept-by-the-plugin"})
    await session.commit()

    sync_locks.add(f"plugin-sync:{connection.id}")  # a sync is running
    with pytest.raises(connections.PluginConnectionError, match="syncing"):
        await connections.update_values(session, connection, name=None, values={"account": "ok"})
    sync_locks.clear()

    await connections.update_values(session, connection, name=None, values={"api_key": "sk_live_2"})
    stored = vault.unseal(connection.secrets)
    assert stored["api_key"] == "sk_live_2" and stored["refresh_token"] == "kept-by-the-plugin"


@pytest.mark.asyncio
async def test_new_values_clear_the_reason_the_old_ones_left_on_the_bank(
    session: AsyncSession, ids, provider_catalog, plugin_runner, sync_locks
):
    """Issue #1405: the bank card must not keep the old credentials' notice
    until a sync that writes records."""
    connection = await _provider_connection(session, ids)
    bank = await _bank(session, connection)
    failure = {"code": "consent_expired", "at": datetime.now(timezone.utc).isoformat(), "detail": None}
    bank.settings = {**(bank.settings or {}), "last_sync_failure": failure}
    await session.commit()

    await connections.update_values(session, connection, name=None, values={"api_key": "sk_live_2"})

    bank = await _bank(session, connection)
    assert bank.last_sync_failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values", [{}, {"api_key": "sk_live_1"}, {"api_key": "  "}], ids=["rename", "same-key", "blank-key"]
)
async def test_a_rename_or_the_same_values_keep_the_reason_on_the_bank(
    session: AsyncSession, ids, provider_catalog, plugin_runner, sync_locks, values
):
    """Nothing about the credentials changed, so the bank's notice still holds."""
    connection = await _provider_connection(session, ids)
    bank = await _bank(session, connection)
    failure = {"code": "consent_expired", "at": datetime.now(timezone.utc).isoformat(), "detail": None}
    bank.settings = {**(bank.settings or {}), "last_sync_failure": failure}
    await session.commit()

    await connections.update_values(session, connection, name="Renamed", values=values)

    bank = await _bank(session, connection)
    assert bank.display_name == "Renamed"
    assert bank.last_sync_failure is not None
    assert bank.last_sync_failure["code"] == "consent_expired"


@pytest.mark.asyncio
async def test_an_oauth_return_without_new_secrets_keeps_the_reason_on_the_bank(
    session: AsyncSession, ids, provider_catalog, plugin_runner, sync_locks, monkeypatch
):
    connection = await _provider_connection(session, ids)
    bank = await _bank(session, connection)
    failure = {"code": "consent_expired", "at": datetime.now(timezone.utc).isoformat(), "detail": None}
    bank.settings = {**(bank.settings or {}), "last_sync_failure": failure}
    await session.commit()
    workspace_id, user_id = ids

    async def consume(state):
        return {
            "kind": "plugin",
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
            "connection_id": str(connection.id),
        }

    async def exchange(session, connection, method, params):
        return {"secrets": {}}, vault.unseal(connection.secrets)

    monkeypatch.setattr(connections.oauth_state, "peek_state", consume)
    monkeypatch.setattr(connections.oauth_state, "consume_state", consume)
    monkeypatch.setattr(connections, "_call", exchange)
    await connections.finish_oauth(session, workspace_id=workspace_id, user_id=user_id, code="c", state="s")
    bank = await _bank(session, connection)
    assert bank.last_sync_failure is not None

    async def signed_in(session, connection, method, params):
        return {"secrets": {"access_token": "t"}}, vault.unseal(connection.secrets)

    monkeypatch.setattr(connections, "_call", signed_in)
    await connections.finish_oauth(session, workspace_id=workspace_id, user_id=user_id, code="c", state="s")
    bank = await _bank(session, connection)
    assert bank.last_sync_failure is None


@pytest.mark.asyncio
async def test_a_stale_pending_entry_does_not_duplicate_its_posted_row(session: AsyncSession, bank_connection, test_user):
    """A pending entry that comes back after it posted under a new id is a
    stale twin of the posted row: the row keeps the posted entry's id, so the
    posted entry still finds it and nothing is inserted twice."""
    pending = {"external_id": "p1", "description": "Example Shop", "amount": "12.34", "date": "2026-11-14",
               "type": "debit", "status": "pending"}
    posted = {**pending, "external_id": "p2", "status": "posted"}
    for transactions in ([pending], [posted], [pending], [posted], [pending, posted]):
        await _pipeline(session, bank_connection, payload_data(transactions=transactions, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    rows = await _rows(session, Transaction, account_id=account.id)
    assert [(row.external_id, row.status) for row in rows] == [("p2", "posted")]


@pytest.mark.asyncio
async def test_replaces_external_id_settles_pending_even_when_amount_and_date_change(
    session: AsyncSession, bank_connection, test_user
):
    """A posted entry naming `replaces_external_id` upgrades that exact pending
    row in place even when tip/hold amount and posting date shifted, preserving
    user-assigned category and notes (ADR 0058)."""
    from app.models.category import Category

    cat = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Dining",
        icon="utensils",
        color="#FF5500",
    )
    session.add(cat)
    await session.flush()
    cat_id = cat.id

    pending = {
        "external_id": "p-hold-1",
        "description": "Corner Bistro",
        "payee": "Corner Bistro",
        "amount": "20.00",
        "date": "2026-11-14",
        "type": "debit",
        "status": "pending",
    }
    await _pipeline(session, bank_connection, payload_data(transactions=[pending], holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (stored,) = await _rows(session, Transaction, account_id=account_id)
    stored_id = stored.id
    stored.category_id = cat_id
    stored.notes = "Dinner with team"
    await session.commit()

    settled = {
        "external_id": "p-posted-1",
        "replaces_external_id": "p-hold-1",
        "description": "Corner Bistro",
        "payee": "Corner Bistro",
        "amount": "24.00",
        "date": "2026-11-16",
        "type": "debit",
        "status": "posted",
    }
    # Plaid also includes the old pending ID in `removed_transaction_ids` on the same delta.
    delta = payload_data(transactions=[settled], holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["p-hold-1"]
    await _pipeline(session, bank_connection, delta, test_user)

    rows = await _rows(session, Transaction, account_id=account_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.id == stored_id
    assert row.external_id == "p-posted-1"
    assert row.status == "posted"
    assert row.amount == Decimal("24.00")
    assert row.date == date(2026, 11, 16)
    assert row.category_id == cat_id
    assert row.notes == "Dinner with team"


@pytest.mark.asyncio
async def test_removed_transaction_ids_deletes_untouched_and_preserves_user_work(
    session: AsyncSession, bank_connection, test_user
):
    """Explicit removals delete untouched synced entries (cancelled holds and
    reversed entries) while preserving rows the user edited, flagged, or linked."""
    txns = [
        {"external_id": "hold-cancel", "description": "Gas Hold", "amount": "50.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
        {"external_id": "hold-edited", "description": "Hotel Hold", "amount": "200.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
        {"external_id": "posted-reversed", "description": "Duplicate Fee", "payee": "Bank", "amount": "5.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "posted-flagged", "description": "Flagged Fee", "amount": "9.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=txns, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {row.external_id: row for row in await _rows(session, Transaction, account_id=account_id)}
    by_ext["hold-edited"].notes = "User kept this note"
    by_ext["posted-flagged"].is_flagged = True
    await session.commit()

    delta = payload_data(transactions=[], holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = [
        "hold-cancel",
        "hold-edited",
        "posted-reversed",
        "posted-flagged",
    ]
    await _pipeline(session, bank_connection, delta, test_user)

    remaining = {row.external_id for row in await _rows(session, Transaction, account_id=account_id)}
    assert remaining == {"hold-edited", "posted-flagged"}


@pytest.mark.asyncio
async def test_incremental_delta_advances_last_sync_and_preserves_same_day_repeat_next_to_transfer(
    session: AsyncSession, bank_connection, test_user
):
    """An incremental cursor-based delta advances `last_sync_at` without letting
    phantom duplicate cleanup delete a legitimate repeat transaction whose paired
    sibling simply wasn't part of today's delta (ADR 0058)."""
    first = payload_data(
        transactions=[
            {"external_id": "xfer-1", "description": "Transfer Out", "amount": "100.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    await session.refresh(bank_connection)
    assert bank_connection.last_sync_at is not None
    # Step the stored timestamp back slightly so the strict advance check is deterministic.
    previous_sync_at = bank_connection.last_sync_at - timedelta(seconds=5)
    bank_connection.last_sync_at = previous_sync_at

    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (first_tx,) = await _rows(session, Transaction, account_id=account_id)
    first_tx.transfer_pair_id = uuid.uuid4()
    await session.commit()

    second = payload_data(
        transactions=[
            {"external_id": "xfer-2", "description": "Transfer Out", "amount": "100.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    await session.refresh(bank_connection)
    assert bank_connection.last_sync_at is not None and bank_connection.last_sync_at > previous_sync_at

    ext_ids = {row.external_id for row in await _rows(session, Transaction, account_id=account_id)}
    assert ext_ids == {"xfer-1", "xfer-2"}


@pytest.mark.asyncio
async def test_synced_loan_account_persists_terms_and_preserves_them_when_omitted(
    session: AsyncSession, bank_connection, test_user
):
    """Loan contract terms flow from the provider contract onto `Account` and
    survive a later sync that omits them (ADR 0058)."""
    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "nelnet-1",
                "name": "Nelnet Group AA",
                "type": "loan",
                "balance": "14200.50",
                "currency": "USD",
                "payment_due_day": 21,
                "minimum_payment": "185.00",
                "loan_kind": "student",
                "loan_original_amount": "20000.00",
                "loan_interest_rate": "4.99",
                "loan_rate_period": "yearly_nominal",
                "loan_term_months": 120,
                "loan_first_payment_date": "2021-06-01",
                "loan_amortization": "price",
                "incremental": True,
                "transactions": [],
            }
        ],
    }
    await _pipeline(session, bank_connection, first, test_user)
    (loan,) = await _rows(session, Account, connection_id=bank_connection.id)
    assert loan.type == "loan"
    assert loan.balance == Decimal("14200.50")
    assert loan.loan_kind == "student"
    assert loan.loan_original_amount == Decimal("20000.00")
    assert loan.loan_interest_rate == Decimal("4.99")
    assert loan.loan_rate_period == "yearly_nominal"
    assert loan.loan_term_months == 120
    assert loan.loan_first_payment_date == date(2021, 6, 1)
    assert loan.loan_amortization == "price"
    assert loan.payment_due_day == 21
    assert loan.minimum_payment == Decimal("185.00")

    # Follow-up sync omits optional terms: stored values are preserved.
    followup = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "nelnet-1",
                "name": "Nelnet Group AA",
                "type": "loan",
                "balance": "14015.50",
                "currency": "USD",
                "incremental": True,
                "transactions": [],
            }
        ],
    }
    await _pipeline(session, bank_connection, followup, test_user)
    await session.refresh(loan)
    assert loan.balance == Decimal("14015.50")
    assert loan.loan_kind == "student"
    assert loan.loan_original_amount == Decimal("20000.00")
    assert loan.loan_interest_rate == Decimal("4.99")
    assert loan.payment_due_day == 21
    assert loan.minimum_payment == Decimal("185.00")


@pytest.mark.asyncio
async def test_removed_transaction_ids_protects_payee_id_and_typed_fx_edits_on_posted_rows(
    session: AsyncSession, bank_connection, test_user
):
    """Reassigning or clearing `payee_id`, setting `payee_id` on a payeeless row,
    or setting `amount_primary_typed` on a posted synced row must protect it from
    `removed_transaction_ids`, while untouched auto-matched payee rows still delete."""
    from app.models.payee import Payee
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    custom_payee = Payee(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="User Reassigned Payee",
        source="manual",
    )
    session.add(custom_payee)
    await session.flush()
    custom_payee_id = custom_payee.id

    txns = [
        {"external_id": "untouched-with-payee", "description": "Fee", "payee": "Bank", "amount": "5.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "reassigned-payee", "description": "Coffee", "payee": "Bank", "amount": "6.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "cleared-payee", "description": "Snack", "payee": "Bank", "amount": "7.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "added-payee", "description": "Transfer", "amount": "8.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "typed-fx", "description": "Euro Shop", "amount": "10.00", "currency": "EUR", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "reverted-payee-patch", "description": "Patched", "payee": "Bank", "amount": "9.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=txns, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {row.external_id: row for row in await _rows(session, Transaction, account_id=account_id)}

    original_bank_payee_id = by_ext["reverted-payee-patch"].payee_id
    assert original_bank_payee_id is not None

    by_ext["reassigned-payee"].payee_id = custom_payee_id
    by_ext["cleared-payee"].payee_id = None
    by_ext["added-payee"].payee_id = custom_payee_id
    by_ext["typed-fx"].amount_primary_typed = Decimal("11.25")
    by_ext["typed-fx"].amount_primary_typed_currency = "USD"
    await session.commit()

    # Edit via update_transaction and revert back to verify USER_EDITED_KEY holds on posted rows too.
    await transaction_service.update_transaction(
        session,
        by_ext["reverted-payee-patch"].id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(payee_id=custom_payee_id),
    )
    await transaction_service.update_transaction(
        session,
        by_ext["reverted-payee-patch"].id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(payee_id=original_bank_payee_id),
    )

    delta = payload_data(transactions=[], holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = list(txns_id["external_id"] for txns_id in txns)
    await _pipeline(session, bank_connection, delta, test_user)

    remaining = {row.external_id for row in await _rows(session, Transaction, account_id=account_id)}
    assert remaining == {
        "reassigned-payee",
        "cleared-payee",
        "added-payee",
        "typed-fx",
        "reverted-payee-patch",
    }


@pytest.mark.asyncio
async def test_replaces_external_id_restamps_fx_to_settled_date(
    session: AsyncSession, bank_connection, test_user
):
    """When a foreign-currency pending transaction settles on a new date via
    `replaces_external_id` (both with and without an amount change), FX stamps
    use the settled date's rate rather than the old pending date's rate."""
    from app.models.fx_rate import FxRate

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add_all(
        [
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 14), rate=Decimal("0.8"), source="test"),
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 16), rate=Decimal("0.5"), source="test"),
        ]
    )
    await session.commit()

    pending = [
        {
            "external_id": "fx-hold-same-amt",
            "description": "Hotel Auth",
            "amount": "100.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
        {
            "external_id": "fx-hold-tip",
            "description": "Dinner Auth",
            "amount": "40.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    before = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    same_amt_id = before["fx-hold-same-amt"].id
    tip_id = before["fx-hold-tip"].id
    # On 2026-11-14 (1 USD = 0.8 EUR -> 1 EUR = 1.25 USD): 100 EUR -> 125.00 USD, 40 EUR -> 50.00 USD.
    assert before["fx-hold-same-amt"].amount_primary == Decimal("125.00")
    assert before["fx-hold-tip"].amount_primary == Decimal("50.00")

    settled = [
        {
            "external_id": "fx-posted-same-amt",
            "replaces_external_id": "fx-hold-same-amt",
            "description": "Hotel Settled",
            "amount": "100.00",
            "currency": "EUR",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "fx-posted-tip",
            "replaces_external_id": "fx-hold-tip",
            "description": "Dinner Settled",
            "amount": "50.00",
            "currency": "EUR",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["fx-hold-same-amt", "fx-hold-tip"]
    await _pipeline(session, bank_connection, delta, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert set(after) == {"fx-posted-same-amt", "fx-posted-tip"}
    assert after["fx-posted-same-amt"].id == same_amt_id
    assert after["fx-posted-tip"].id == tip_id
    # On 2026-11-16 (1 USD = 0.5 EUR -> 1 EUR = 2.00 USD): 100 EUR -> 200.00 USD, 50 EUR -> 100.00 USD.
    assert after["fx-posted-same-amt"].amount_primary == Decimal("200.00")
    assert after["fx-posted-same-amt"].amount_account == Decimal("200.00")
    assert after["fx-posted-tip"].amount_primary == Decimal("100.00")
    assert after["fx-posted-tip"].amount_account == Decimal("100.00")


@pytest.mark.asyncio
async def test_replaces_external_id_preserves_user_account_amount_on_date_shift_with_bank_amount(
    session: AsyncSession, bank_connection, test_user
):
    """When a foreign-currency pending row has a user-typed primary/account
    conversion (`amount_account_source == 'user'`) and settles on a shifted date
    with unchanged amount and a provider-supplied `amount_in_account_currency`,
    settlement must preserve the user's `amount_account` and `amount_account_source`."""
    from app.models.fx_rate import FxRate
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add_all(
        [
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 14), rate=Decimal("0.8"), source="test"),
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 16), rate=Decimal("0.5"), source="test"),
        ]
    )
    await session.commit()

    pending = [
        {
            "external_id": "fx-user-hold",
            "description": "Euro Shop",
            "amount": "100.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        }
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (stored,) = await _rows(session, Transaction, account_id=account_id)
    stored_id = stored.id

    await transaction_service.update_transaction(
        session,
        stored_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(amount_primary=Decimal("130.00")),
    )
    await session.refresh(stored)
    assert stored.amount_primary_typed == Decimal("130.00")
    assert stored.amount_account == Decimal("130.00")
    assert stored.amount_account_source == "user"

    settled = [
        {
            "external_id": "fx-user-posted",
            "replaces_external_id": "fx-user-hold",
            "description": "Euro Shop",
            "amount": "100.00",
            "currency": "EUR",
            "amount_in_account_currency": "200.00",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        }
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["fx-user-hold"]
    await _pipeline(session, bank_connection, delta, test_user)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == stored_id
    assert after.status == "posted"
    assert after.date == date(2026, 11, 16)
    assert after.amount_primary == Decimal("130.00")
    assert after.amount_primary_typed == Decimal("130.00")
    assert after.amount_account == Decimal("130.00")
    assert after.amount_account_source == "user"


@pytest.mark.asyncio
async def test_replaces_external_id_updates_currency_and_restamps_fx_on_same_date_and_amount(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending hold settles under a different currency with the same date
    and numeric amount, settlement must adopt the posted currency, drop any stale
    conversion typed for the old currency, and restamp primary/account FX."""
    from app.models.fx_rate import FxRate
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add_all(
        [
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 14), rate=Decimal("0.8"), source="test"),
            FxRate(base_currency="USD", quote_currency="GBP", date=date(2026, 11, 14), rate=Decimal("0.5"), source="test"),
        ]
    )
    await session.commit()

    pending = [
        {
            "external_id": "fx-ccy-hold",
            "description": "Cross-Border",
            "amount": "100.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        }
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (stored,) = await _rows(session, Transaction, account_id=account_id)
    stored_id = stored.id

    await transaction_service.update_transaction(
        session,
        stored_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(amount_primary=Decimal("130.00")),
    )

    settled = [
        {
            "external_id": "fx-ccy-posted",
            "replaces_external_id": "fx-ccy-hold",
            "description": "Cross-Border",
            "amount": "100.00",
            "currency": "GBP",
            "date": "2026-11-14",
            "type": "debit",
            "status": "posted",
        }
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["fx-ccy-hold"]
    await _pipeline(session, bank_connection, delta, test_user)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == stored_id
    assert after.external_id == "fx-ccy-posted"
    assert after.status == "posted"
    assert after.currency == "GBP"
    assert after.amount_primary_typed is None
    assert after.amount_primary == Decimal("200.00")
    assert after.fx_rate_used == Decimal("2")
    assert after.amount_account == Decimal("200.00")


@pytest.mark.asyncio
async def test_replaces_external_id_currency_change_clears_stale_fx_when_rate_missing(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending EUR hold settles as GBP and no GBP FX rate exists,
    settlement must clear stale EUR primary/rate/account stamps (both when the
    numeric amount stays the same and when it changes)."""
    from app.models.fx_rate import FxRate
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=date(2026, 11, 14),
            rate=Decimal("0.8"),
            source="test",
        )
    )
    await session.commit()

    pending = [
        {
            "external_id": "fx-norate-same-hold",
            "description": "London Hotel",
            "amount": "100.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
        {
            "external_id": "fx-norate-diff-hold",
            "description": "London Dinner",
            "amount": "40.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    before = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    same_id = before["fx-norate-same-hold"].id
    diff_id = before["fx-norate-diff-hold"].id

    # Give the same-amount hold a user-typed EUR->USD override; leave the
    # tip-changed hold with its derived EUR->USD rate stamp.
    await transaction_service.update_transaction(
        session,
        same_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(amount_primary=Decimal("130.00")),
    )
    assert before["fx-norate-diff-hold"].amount_primary == Decimal("50.00")
    assert before["fx-norate-diff-hold"].fx_rate_used == Decimal("1.25")
    assert before["fx-norate-diff-hold"].amount_account == Decimal("50.00")

    settled = [
        {
            "external_id": "fx-norate-same-posted",
            "replaces_external_id": "fx-norate-same-hold",
            "description": "London Hotel",
            "amount": "100.00",
            "currency": "GBP",
            "date": "2026-11-14",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "fx-norate-diff-posted",
            "replaces_external_id": "fx-norate-diff-hold",
            "description": "London Dinner",
            "amount": "55.00",
            "currency": "GBP",
            "date": "2026-11-15",
            "type": "debit",
            "status": "posted",
        },
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = [
        "fx-norate-same-hold",
        "fx-norate-diff-hold",
    ]
    await _pipeline(session, bank_connection, delta, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert set(after) == {"fx-norate-same-posted", "fx-norate-diff-posted"}
    same_row = after["fx-norate-same-posted"]
    diff_row = after["fx-norate-diff-posted"]
    assert same_row.id == same_id
    assert diff_row.id == diff_id

    for row, expected_amount in (
        (same_row, Decimal("100.00")),
        (diff_row, Decimal("55.00")),
    ):
        assert row.status == "posted"
        assert row.currency == "GBP"
        assert row.amount == expected_amount
        assert row.amount_primary is None
        assert row.fx_rate_used is None
        assert row.amount_primary_typed is None
        assert row.amount_primary_typed_currency is None
        assert row.amount_account is None
        assert row.amount_account_source is None


@pytest.mark.asyncio
async def test_replaces_external_id_currency_and_amount_change_restamps_when_rate_present(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending EUR hold settles in GBP with a changed amount and a GBP
    rate is present, settlement clears the old EUR stamp and restamps cleanly in GBP."""
    from app.models.fx_rate import FxRate

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add_all(
        [
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 14), rate=Decimal("0.8"), source="test"),
            FxRate(base_currency="USD", quote_currency="GBP", date=date(2026, 11, 15), rate=Decimal("0.5"), source="test"),
        ]
    )
    await session.commit()

    pending = [
        {
            "external_id": "fx-ccy-amt-hold",
            "description": "Cross-Border Tip",
            "amount": "40.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        }
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (before,) = await _rows(session, Transaction, account_id=account_id)
    before_id = before.id
    assert before.amount_primary == Decimal("50.00")
    assert before.fx_rate_used == Decimal("1.25")

    settled = [
        {
            "external_id": "fx-ccy-amt-posted",
            "replaces_external_id": "fx-ccy-amt-hold",
            "description": "Cross-Border Tip",
            "amount": "60.00",
            "currency": "GBP",
            "date": "2026-11-15",
            "type": "debit",
            "status": "posted",
        }
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["fx-ccy-amt-hold"]
    await _pipeline(session, bank_connection, delta, test_user)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == before_id
    assert after.external_id == "fx-ccy-amt-posted"
    assert after.status == "posted"
    assert after.currency == "GBP"
    assert after.amount == Decimal("60.00")
    assert after.amount_primary == Decimal("120.00")
    assert after.fx_rate_used == Decimal("2")
    assert after.amount_account == Decimal("120.00")
    assert after.amount_primary_typed is None
    assert after.amount_account_source is None


@pytest.mark.asyncio
async def test_removed_transaction_ids_preserves_mortgage_breakdown_and_bulk_cleared_posted_category(
    session: AsyncSession, bank_connection, test_user
):
    """Explicit removals must preserve posted synced payments linked to a
    MortgagePaymentAllocation and posted synced rows whose category was cleared
    through bulk_update_category."""
    from app.models.category import Category
    from app.models.mortgage_payment_allocation import MORTGAGE_PRINCIPAL_SOURCE, MortgagePaymentAllocation
    from app.services import transaction_service

    cat = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Bills",
        icon="home",
        color="#3366FF",
    )
    loan = Account(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Home Mortgage",
        type="loan",
        balance=Decimal("-200000.00"),
        currency="USD",
    )
    session.add_all([cat, loan])
    await session.flush()
    cat_id = cat.id
    loan_id = loan.id

    txns = [
        {
            "external_id": "mort-pmt",
            "description": "Mortgage Payment",
            "amount": "1500.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "bulk-cleared",
            "description": "Utility Charge",
            "amount": "75.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "untouched-posted",
            "description": "Reversed Fee",
            "amount": "10.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "posted",
        },
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=txns, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    mort_pmt_id = by_ext["mort-pmt"].id
    bulk_cleared_id = by_ext["bulk-cleared"].id

    # Attach a MortgagePaymentAllocation to mort-pmt.
    principal_tx = Transaction(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        account_id=loan_id,
        date=date(2026, 11, 14),
        description="Mortgage principal",
        amount=Decimal("600.00"),
        type="credit",
        currency="USD",
        source=MORTGAGE_PRINCIPAL_SOURCE,
    )
    session.add(principal_tx)
    await session.flush()
    principal_tx_id = principal_tx.id
    alloc = MortgagePaymentAllocation(
        workspace_id=bank_connection.workspace_id,
        payment_transaction_id=mort_pmt_id,
        loan_account_id=loan_id,
        loan_transaction_id=principal_tx_id,
        principal_amount=Decimal("600.00"),
        interest_amount=Decimal("900.00"),
    )
    session.add(alloc)
    # Give bulk-cleared an initial category, then clear it via bulk_update_category.
    by_ext["bulk-cleared"].category_id = cat_id
    await session.commit()

    updated = await transaction_service.bulk_update_category(
        session, bank_connection.workspace_id, [bulk_cleared_id], category_id=None
    )
    assert updated == 1

    delta = payload_data(transactions=[], holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["mort-pmt", "bulk-cleared", "untouched-posted"]
    await _pipeline(session, bank_connection, delta, test_user)

    remaining = {r.external_id for r in await _rows(session, Transaction, account_id=account_id)}
    assert remaining == {"mort-pmt", "bulk-cleared"}
    assert len(await _rows(session, MortgagePaymentAllocation, payment_transaction_id=mort_pmt_id)) == 1
    assert await session.get(Transaction, principal_tx_id) is not None


@pytest.mark.asyncio
async def test_phantom_cleanup_skips_accounts_omitted_from_reply_without_rate_limiting(
    session: AsyncSession, bank_connection, test_user
):
    """When a provider omits a previously synced account from its reply (even
    with no rate-limited accounts), phantom cleanup must skip that omitted
    account rather than deleting a legitimate same-day repeat transfer."""
    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "acc-a",
                "name": "Checking A",
                "type": "checking",
                "balance": "100.00",
                "currency": "USD",
                "transactions": [],
            },
            {
                "external_id": "acc-b",
                "name": "Checking B",
                "type": "checking",
                "balance": "200.00",
                "currency": "USD",
                "transactions": [
                    {
                        "external_id": "b-xfer-1",
                        "description": "Transfer Out",
                        "amount": "50.00",
                        "date": "2026-11-15",
                        "type": "debit",
                        "status": "posted",
                    },
                    {
                        "external_id": "b-xfer-2",
                        "description": "Transfer Out",
                        "amount": "50.00",
                        "date": "2026-11-15",
                        "type": "debit",
                        "status": "posted",
                    },
                ],
            },
        ],
    }
    await _pipeline(session, bank_connection, first, test_user)
    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)}
    acc_b_id = accounts["acc-b"].id
    b_txns = {t.external_id: t for t in await _rows(session, Transaction, account_id=acc_b_id)}
    b_txns["b-xfer-1"].transfer_pair_id = uuid.uuid4()
    await session.commit()

    # Second sync returns only acc-a (acc-b is omitted, with zero rate-limited accounts).
    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "acc-a",
                "name": "Checking A",
                "type": "checking",
                "balance": "100.00",
                "currency": "USD",
                "transactions": [],
            }
        ],
    }
    await _pipeline(session, bank_connection, second, test_user)

    remaining_b = {t.external_id for t in await _rows(session, Transaction, account_id=acc_b_id)}
    assert remaining_b == {"b-xfer-1", "b-xfer-2"}


@pytest.mark.asyncio
async def test_omitted_holdings_deducts_retained_investment_holdings_and_handles_edge_cases(
    session: AsyncSession, bank_connection, test_user
):
    """When a follow-up sync omits `holdings` (`holdings=None`), an investment
    account that reports its gross balance as `auto_invested_balance` (e.g. Plaid)
    deducts the latest stored values of its live same-currency attributed holdings
    (capped at the gross balance), while a cash-only investment account (e.g. IBKR,
    no `auto_invested_balance`) keeps its full cash balance untouched. Positions
    with no stored value, negative/archived/sold/foreign-currency positions, and
    authoritative empty `holdings=[]` snapshots are handled cleanly."""
    from sqlalchemy import delete

    from app.models.asset_group import AssetGroup
    from app.models.asset_value import AssetValue

    # 1. Initial complete sync:
    #    - inv-1 reports 2750 gross balance with 2500 same-currency holdings -> 250 cash
    #    - inv-cash reports 500 cash-only balance (no auto_invested_balance) with a 1000 holding -> 500 cash
    #    - chk-1 is a non-investment account with an attributed holding -> stays 1000
    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "inv-1",
                "name": "Brokerage",
                "type": "investment",
                "balance": "2750.00",
                "currency": "USD",
                "auto_invested_balance": "2500.00",
                "incremental": True,
                "transactions": [],
            },
            {
                "external_id": "inv-cash",
                "name": "Broker Cash (USD)",
                "type": "investment",
                "balance": "500.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [],
            },
            {
                "external_id": "chk-1",
                "name": "Checking",
                "type": "checking",
                "balance": "1000.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [],
            },
        ],
        "holdings": [
            {
                "external_id": "h-vti",
                "name": "VTI",
                "type": "etf",
                "currency": "USD",
                "current_value": "2000.00",
                "account_external_id": "inv-1",
            },
            {
                "external_id": "h-vxus",
                "name": "VXUS",
                "type": "etf",
                "currency": "USD",
                "current_value": "500.00",
                "account_external_id": "inv-1",
            },
            {
                "external_id": "h-eur",
                "name": "Euro ETF",
                "type": "etf",
                "currency": "EUR",
                "current_value": "300.00",
                "account_external_id": "inv-1",
            },
            {
                "external_id": "h-ibkr-etf",
                "name": "IBKR ETF",
                "type": "etf",
                "currency": "USD",
                "current_value": "1000.00",
                "account_external_id": "inv-cash",
            },
            {
                "external_id": "h-chk-fund",
                "name": "Checking Fund",
                "type": "fund",
                "currency": "USD",
                "current_value": "400.00",
                "account_external_id": "chk-1",
            },
        ],
    }
    await _pipeline(session, bank_connection, first, test_user)
    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)}
    assert accounts["inv-1"].balance == Decimal("250.00")
    assert accounts["inv-cash"].balance == Decimal("500.00")
    assert accounts["chk-1"].balance == Decimal("1000.00")

    assets = {a.external_id: a for a in await _rows(session, Asset, connection_id=bank_connection.id)}
    inv_wallet = await session.get(AssetGroup, assets["h-vti"].group_id)
    assert inv_wallet is not None

    # Update h-vti to have an older snapshot (1800) and newer snapshot (2500),
    # strip all AssetValue rows from h-vxus (simulating missing valuation), and
    # add negative, archived, and sold synced positions in inv-1's wallet.
    await session.execute(delete(AssetValue).where(AssetValue.asset_id.in_([assets["h-vti"].id, assets["h-vxus"].id])))
    session.add_all(
        [
            AssetValue(
                asset_id=assets["h-vti"].id,
                workspace_id=bank_connection.workspace_id,
                amount=Decimal("1800.00"),
                date=date(2026, 11, 1),
                source="sync",
            ),
            AssetValue(
                asset_id=assets["h-vti"].id,
                workspace_id=bank_connection.workspace_id,
                amount=Decimal("2500.00"),
                date=date(2026, 11, 15),
                source="sync",
            ),
        ]
    )
    short_asset = Asset(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        connection_id=bank_connection.id,
        source=bank_connection.provider,
        external_id="h-short",
        name="Short Put",
        type="investment",
        currency="USD",
        valuation_method="manual",
        group_id=inv_wallet.id,
    )
    archived_asset = Asset(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        connection_id=bank_connection.id,
        source=bank_connection.provider,
        external_id="h-archived",
        name="Old Stock",
        type="investment",
        currency="USD",
        valuation_method="manual",
        group_id=inv_wallet.id,
        is_archived=True,
    )
    sold_asset = Asset(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        connection_id=bank_connection.id,
        source=bank_connection.provider,
        external_id="h-sold",
        name="Sold Stock",
        type="investment",
        currency="USD",
        valuation_method="manual",
        group_id=inv_wallet.id,
        sell_date=date(2026, 11, 10),
    )
    session.add_all([short_asset, archived_asset, sold_asset])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=short_asset.id,
                workspace_id=bank_connection.workspace_id,
                amount=Decimal("-150.00"),
                date=date(2026, 11, 15),
                source="sync",
            ),
            AssetValue(
                asset_id=archived_asset.id,
                workspace_id=bank_connection.workspace_id,
                amount=Decimal("900.00"),
                date=date(2026, 11, 15),
                source="sync",
            ),
            AssetValue(
                asset_id=sold_asset.id,
                workspace_id=bank_connection.workspace_id,
                amount=Decimal("700.00"),
                date=date(2026, 11, 15),
                source="sync",
            ),
        ]
    )
    await session.commit()

    # 2a. Uncapped omitted-holdings sync (auto_invested_balance=2750 >= stored 2500):
    #     proves every exclusion (short -150, archived 900, sold 700, EUR 300,
    #     valueless h-vxus) affects the balance (2750 - 2500 = 250 cash), while
    #     inv-cash omits auto_invested_balance and keeps 500 cash.
    omitted_uncapped: dict[str, Any] = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "inv-1",
                "name": "Brokerage",
                "type": "investment",
                "balance": "2750.00",
                "currency": "USD",
                "auto_invested_balance": "2750.00",
                "incremental": True,
                "transactions": [],
            },
            {
                "external_id": "inv-cash",
                "name": "Broker Cash (USD)",
                "type": "investment",
                "balance": "500.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [],
            },
            {
                "external_id": "chk-1",
                "name": "Checking",
                "type": "checking",
                "balance": "1000.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [],
            },
        ],
    }
    await _pipeline(session, bank_connection, omitted_uncapped, test_user)
    accounts_after_uncapped = {
        a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)
    }
    # Eligible positive USD holdings sum to 2500 (excluding short -150, archived, sold, EUR, valueless).
    assert accounts_after_uncapped["inv-1"].balance == Decimal("250.00")
    assert accounts_after_uncapped["inv-cash"].balance == Decimal("500.00")
    assert accounts_after_uncapped["chk-1"].balance == Decimal("1000.00")

    # 2b. Capped omitted-holdings sync (auto_invested_balance=2300 < stored 2500):
    #     proves min(retained_holdings, cap) clips the deduction to 2300 -> 450 cash.
    omitted = copy.deepcopy(omitted_uncapped)
    omitted["accounts"][0]["auto_invested_balance"] = "2300.00"
    await _pipeline(session, bank_connection, omitted, test_user)
    accounts_after_omitted = {
        a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)
    }
    # Stored positive USD holdings sum to 2500, capped at auto_invested_balance=2300 -> 2750 - 2300 = 450.
    assert accounts_after_omitted["inv-1"].balance == Decimal("450.00")
    assert accounts_after_omitted["inv-cash"].balance == Decimal("500.00")
    assert accounts_after_omitted["chk-1"].balance == Decimal("1000.00")
    assets_after_omitted = {
        a.external_id: a for a in await _rows(session, Asset, connection_id=bank_connection.id)
    }
    assert assets_after_omitted["h-vti"].is_archived is False
    assert assets_after_omitted["h-vxus"].is_archived is False
    assert assets_after_omitted["h-ibkr-etf"].is_archived is False

    # 3. Third sync reports an authoritative empty portfolio (`holdings: []`, no auto_invested_balance):
    #    live holdings archive and the investment account takes the full 2750 cash balance.
    empty = {
        "contract": 1,
        "accounts": [
            {k: v for k, v in acc.items() if k != "auto_invested_balance"}
            for acc in omitted["accounts"]
        ],
        "holdings": [],
    }
    await _pipeline(session, bank_connection, empty, test_user)
    accounts_after_empty = {
        a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)
    }
    assert accounts_after_empty["inv-1"].balance == Decimal("2750.00")
    assert accounts_after_empty["inv-cash"].balance == Decimal("500.00")
    assets_after_empty = {
        a.external_id: a for a in await _rows(session, Asset, connection_id=bank_connection.id)
    }
    assert assets_after_empty["h-vti"].is_archived is True
    assert assets_after_empty["h-vxus"].is_archived is True


@pytest.mark.asyncio
async def test_replaces_external_id_reserves_pending_hold_against_earlier_posted_twin_in_same_batch(
    session: AsyncSession, bank_connection, test_user
):
    """When one batch contains an unrelated posted entry matching a stored hold's
    heuristic fingerprint BEFORE the posted entry that explicitly names that hold
    via `replaces_external_id`, `_find_synced_duplicate` must skip the reserved
    hold so the unrelated entry inserts cleanly and the named settlement upgrades
    the hold in place."""
    from app.models.category import Category

    cat = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Dining",
        icon="utensils",
        color="#FF5500",
    )
    session.add(cat)
    await session.flush()
    cat_id = cat.id

    pending = [
        {
            "external_id": "hold-bistro",
            "description": "Corner Bistro",
            "amount": "20.00",
            "date": "2026-11-15",
            "type": "debit",
            "status": "pending",
        }
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (stored_hold,) = await _rows(session, Transaction, account_id=account_id)
    hold_id = stored_hold.id
    stored_hold.category_id = cat_id
    await session.commit()

    # Order matters: the $20 unrelated posted entry arrives BEFORE the $24 named settlement.
    delta = payload_data(
        transactions=[
            {
                "external_id": "posted-unrelated",
                "description": "Corner Bistro",
                "amount": "20.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "posted-settled",
                "replaces_external_id": "hold-bistro",
                "description": "Corner Bistro",
                "amount": "24.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["hold-bistro"]
    await _pipeline(session, bank_connection, delta, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert set(after) == {"posted-unrelated", "posted-settled"}
    assert after["posted-settled"].id == hold_id
    assert after["posted-settled"].amount == Decimal("24.00")
    assert after["posted-settled"].category_id == cat_id
    assert after["posted-unrelated"].id != hold_id
    assert after["posted-unrelated"].amount == Decimal("20.00")
    assert after["posted-unrelated"].category_id is None


@pytest.mark.asyncio
async def test_replaces_external_id_preserves_retained_bill_due_date_when_settlement_omits_bill_id(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending credit-card row linked to a CreditCardBill settles on a
    shifted date crossing statement_close_day without sending a new bill_external_id,
    effective_date stays aligned with the retained bill's due_date."""
    from app.models.credit_card_bill import CreditCardBill

    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "cc-bill-1",
                "name": "Rewards Card",
                "type": "credit_card",
                "balance": "100.00",
                "currency": "USD",
                "statement_close_day": 15,
                "payment_due_day": 25,
                "bills": [
                    {
                        "external_id": "bill-nov",
                        "due_date": "2026-11-25",
                        "total_amount": "100.00",
                        "currency": "USD",
                    }
                ],
                "transactions": [
                    {
                        "external_id": "cc-hold-1",
                        "description": "Airline Hold",
                        "amount": "100.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                        "bill_external_id": "bill-nov",
                    }
                ],
            }
        ],
    }
    bill_kinds = ["accounts", "transactions", "bills"]
    await _pipeline(session, bank_connection, first, test_user, provides=bill_kinds)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (bill,) = await _rows(session, CreditCardBill, account_id=account_id)
    bill_id = bill.id
    (before,) = await _rows(session, Transaction, account_id=account_id)
    before_id = before.id
    assert before.bill_id == bill_id
    assert before.effective_date == date(2026, 11, 25)

    # Settle after statement_close_day (16 > 15) without supplying bill_external_id.
    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "cc-bill-1",
                "name": "Rewards Card",
                "type": "credit_card",
                "balance": "100.00",
                "currency": "USD",
                "statement_close_day": 15,
                "payment_due_day": 25,
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "cc-posted-1",
                        "replaces_external_id": "cc-hold-1",
                        "description": "Airline Hold",
                        "amount": "100.00",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    }
                ],
                "removed_transaction_ids": ["cc-hold-1"],
            }
        ],
    }
    await _pipeline(session, bank_connection, second, test_user, provides=bill_kinds)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == before_id
    assert after.status == "posted"
    assert after.date == date(2026, 11, 16)
    assert after.bill_id == bill_id
    assert after.effective_date == date(2026, 11, 25)


@pytest.mark.asyncio
async def test_replaces_external_id_is_isolated_to_same_account(
    session: AsyncSession, bank_connection, test_user
):
    """A posted transaction on Account B naming a pending external_id from
    Account A must never settle or modify Account A's pending transaction."""
    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "acc-a",
                "name": "Checking A",
                "type": "checking",
                "balance": "100.00",
                "currency": "USD",
                "transactions": [
                    {
                        "external_id": "hold-shared-id",
                        "description": "Coffee Shop",
                        "amount": "15.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    }
                ],
            },
            {
                "external_id": "acc-b",
                "name": "Checking B",
                "type": "checking",
                "balance": "200.00",
                "currency": "USD",
                "transactions": [],
            },
        ],
    }
    await _pipeline(session, bank_connection, first, test_user)
    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)}
    acc_a_id = accounts["acc-a"].id
    acc_b_id = accounts["acc-b"].id
    (hold_a,) = await _rows(session, Transaction, account_id=acc_a_id)
    hold_a_id = hold_a.id

    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "acc-a",
                "name": "Checking A",
                "type": "checking",
                "balance": "100.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [],
            },
            {
                "external_id": "acc-b",
                "name": "Checking B",
                "type": "checking",
                "balance": "180.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-b",
                        "replaces_external_id": "hold-shared-id",
                        "description": "Other Charge",
                        "amount": "20.00",
                        "date": "2026-11-15",
                        "type": "debit",
                        "status": "posted",
                    }
                ],
            },
        ],
    }
    await _pipeline(session, bank_connection, second, test_user)

    (after_a,) = await _rows(session, Transaction, account_id=acc_a_id)
    assert after_a.id == hold_a_id
    assert after_a.external_id == "hold-shared-id"
    assert after_a.status == "pending"
    assert after_a.amount == Decimal("15.00")

    (after_b,) = await _rows(session, Transaction, account_id=acc_b_id)
    assert after_b.id != hold_a_id
    assert after_b.external_id == "posted-b"
    assert after_b.status == "posted"
    assert after_b.amount == Decimal("20.00")


@pytest.mark.asyncio
async def test_replaces_external_id_settles_foreign_hold_to_account_currency_when_omitted(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending foreign-currency (EUR) hold on a USD account settles with
    `currency` omitted (meaning account currency USD), settlement updates the
    currency to USD and clears stale foreign account-amount stamps."""
    from app.models.fx_rate import FxRate

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=date(2026, 11, 14),
            rate=Decimal("0.8"),
            source="test",
        )
    )
    await session.commit()

    pending = [
        {
            "external_id": "eur-to-usd-hold",
            "description": "Duty Free",
            "amount": "100.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        }
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (before,) = await _rows(session, Transaction, account_id=account_id)
    before_id = before.id
    assert before.currency == "EUR"
    assert before.amount_primary == Decimal("125.00")
    assert before.amount_account == Decimal("125.00")

    # Settled entry omits `currency` (defaults to account currency USD).
    settled = [
        {
            "external_id": "eur-to-usd-posted",
            "replaces_external_id": "eur-to-usd-hold",
            "description": "Duty Free",
            "amount": "100.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "posted",
        }
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["eur-to-usd-hold"]
    await _pipeline(session, bank_connection, delta, test_user)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == before_id
    assert after.currency == "USD"
    assert after.amount == Decimal("100.00")
    assert after.amount_primary == Decimal("100.00")
    assert after.fx_rate_used == Decimal("1")
    assert after.amount_account is None
    assert after.amount_account_source is None


@pytest.mark.asyncio
async def test_replaces_external_id_preserves_user_typed_primary_on_cross_currency_account(
    session: AsyncSession, bank_connection, test_user
):
    """On a GBP account with USD primary currency, a user-typed `amount_primary`
    on a pending EUR hold must not be overwritten when settlement supplies a
    bank-converted `amount_in_account_currency` (GBP)."""
    from app.models.fx_rate import FxRate
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    session.add_all(
        [
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 14), rate=Decimal("0.8"), source="test"),
            FxRate(base_currency="USD", quote_currency="GBP", date=date(2026, 11, 14), rate=Decimal("0.64"), source="test"),
            FxRate(base_currency="USD", quote_currency="EUR", date=date(2026, 11, 16), rate=Decimal("0.5"), source="test"),
            FxRate(base_currency="USD", quote_currency="GBP", date=date(2026, 11, 16), rate=Decimal("0.5"), source="test"),
        ]
    )
    await session.commit()

    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "gbp-card",
                "name": "UK Card",
                "type": "credit_card",
                "balance": "80.00",
                "currency": "GBP",
                "transactions": [
                    {
                        "external_id": "eur-on-gbp-hold",
                        "description": "Paris Cafe",
                        "amount": "100.00",
                        "currency": "EUR",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    }
                ],
            }
        ],
    }
    await _pipeline(session, bank_connection, first, test_user, provides=["accounts", "transactions"])
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (stored,) = await _rows(session, Transaction, account_id=account_id)
    stored_id = stored.id

    await transaction_service.update_transaction(
        session,
        stored_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(amount_primary=Decimal("130.00")),
    )
    await session.refresh(stored)
    assert stored.amount_primary_typed == Decimal("130.00")
    assert stored.amount_account_source is None  # account currency (GBP) != primary (USD)

    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "gbp-card",
                "name": "UK Card",
                "type": "credit_card",
                "balance": "87.50",
                "currency": "GBP",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "eur-on-gbp-posted",
                        "replaces_external_id": "eur-on-gbp-hold",
                        "description": "Paris Cafe",
                        "amount": "100.00",
                        "currency": "EUR",
                        "amount_in_account_currency": "87.50",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    }
                ],
                "removed_transaction_ids": ["eur-on-gbp-hold"],
            }
        ],
    }
    await _pipeline(session, bank_connection, second, test_user, provides=["accounts", "transactions"])

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == stored_id
    assert after.status == "posted"
    assert after.amount_primary == Decimal("130.00")
    assert after.amount_primary_typed == Decimal("130.00")
    assert after.amount_account == Decimal("87.50")
    assert after.amount_account_source == "bank"


@pytest.mark.asyncio
async def test_replaces_external_id_rescales_group_splits_and_reconciles_type_flip(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending row settles via `replaces_external_id`:
    1. Equal group splits rescale to match the settled tip amount.
    2. Flipping a credit-card debit with a transfer-category line to `credit`
       undoes the invalid card-credit split while preserving the largest category.
    3. Flipping a transfer-paired debit to `credit` unlinks the broken same-direction pair."""
    from app.models.category import Category
    from app.models.group import Group, GroupMember
    from app.models.transaction_category_line import TransactionCategoryLine
    from app.models.transaction_split import TransactionSplit

    group = Group(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Dinner Crew",
        default_currency="USD",
    )
    session.add(group)
    await session.flush()
    m1 = GroupMember(
        group_id=group.id,
        workspace_id=bank_connection.workspace_id,
        name="Alice",
        is_self=True,
        linked_user_id=test_user.id,
    )
    m2 = GroupMember(
        group_id=group.id,
        workspace_id=bank_connection.workspace_id,
        name="Bob",
    )
    cat_transfer = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Card Transfer",
        icon="repeat",
        color="#111111",
        treat_as_transfer=True,
    )
    cat_food = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Food",
        icon="utensils",
        color="#222222",
    )
    other_acc = Account(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Savings",
        type="savings",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add_all([m1, m2, cat_transfer, cat_food, other_acc])
    await session.flush()
    m1_id, m2_id = m1.id, m2.id
    cat_transfer_id, cat_food_id = cat_transfer.id, cat_food.id
    other_acc_id = other_acc.id

    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "cc-links",
                "name": "Visa",
                "type": "credit_card",
                "balance": "170.00",
                "currency": "USD",
                "transactions": [
                    {
                        "external_id": "hold-split",
                        "description": "Shared Dinner",
                        "amount": "20.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    },
                    {
                        "external_id": "hold-cat-flip",
                        "description": "Reversal Candidate",
                        "amount": "50.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    },
                    {
                        "external_id": "hold-xfer-flip",
                        "description": "Transfer Hold",
                        "amount": "100.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    },
                ],
            }
        ],
    }
    await _pipeline(session, bank_connection, first, test_user, provides=["accounts", "transactions"])
    (cc_acc,) = [
        a for a in await _rows(session, Account, connection_id=bank_connection.id)
        if a.external_id == "cc-links"
    ]
    cc_id = cc_acc.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=cc_id)}
    split_tx_id = by_ext["hold-split"].id
    cat_flip_id = by_ext["hold-cat-flip"].id
    xfer_flip_id = by_ext["hold-xfer-flip"].id

    # 1. Equal group splits ($10/$10 on $20 hold)
    session.add_all([
        TransactionSplit(
            transaction_id=split_tx_id,
            workspace_id=bank_connection.workspace_id,
            group_member_id=m1_id,
            share_amount=Decimal("10.00"),
            share_type="equal",
        ),
        TransactionSplit(
            transaction_id=split_tx_id,
            workspace_id=bank_connection.workspace_id,
            group_member_id=m2_id,
            share_amount=Decimal("10.00"),
            share_type="equal",
        ),
    ])
    # 2. Category split lines on CC debit (largest = cat_food $30, smaller = cat_transfer $20)
    by_ext["hold-cat-flip"].has_category_lines = True
    session.add_all([
        TransactionCategoryLine(
            workspace_id=bank_connection.workspace_id,
            transaction_id=cat_flip_id,
            category_id=cat_food_id,
            amount=Decimal("30.00"),
            share_type="exact",
            position=0,
        ),
        TransactionCategoryLine(
            workspace_id=bank_connection.workspace_id,
            transaction_id=cat_flip_id,
            category_id=cat_transfer_id,
            amount=Decimal("20.00"),
            share_type="exact",
            position=1,
        ),
    ])
    # 3. Transfer pair with a credit counterpart on Savings
    pair_id = uuid.uuid4()
    by_ext["hold-xfer-flip"].transfer_pair_id = pair_id
    counterpart = Transaction(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        account_id=other_acc_id,
        description="Counterpart",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 14),
        type="credit",
        source="manual",
        status="posted",
        transfer_pair_id=pair_id,
    )
    session.add(counterpart)
    await session.commit()
    counterpart_id = counterpart.id

    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "cc-links",
                "name": "Visa",
                "type": "credit_card",
                "balance": "174.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-split",
                        "replaces_external_id": "hold-split",
                        "description": "Shared Dinner",
                        "amount": "24.00",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    },
                    {
                        "external_id": "posted-cat-flip",
                        "replaces_external_id": "hold-cat-flip",
                        "description": "Reversal Candidate",
                        "amount": "50.00",
                        "date": "2026-11-16",
                        "type": "credit",
                        "status": "posted",
                    },
                    {
                        "external_id": "posted-xfer-flip",
                        "replaces_external_id": "hold-xfer-flip",
                        "description": "Transfer Hold",
                        "amount": "100.00",
                        "date": "2026-11-16",
                        "type": "credit",
                        "status": "posted",
                    },
                ],
                "removed_transaction_ids": ["hold-split", "hold-cat-flip", "hold-xfer-flip"],
            }
        ],
    }
    await _pipeline(session, bank_connection, second, test_user, provides=["accounts", "transactions"])

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=cc_id)}
    assert set(after) == {"posted-split", "posted-cat-flip", "posted-xfer-flip"}

    splits_after = await _rows(session, TransactionSplit, transaction_id=split_tx_id)
    assert sorted(s.share_amount for s in splits_after) == [Decimal("12.00"), Decimal("12.00")]

    cat_row = after["posted-cat-flip"]
    assert cat_row.type == "credit"
    assert cat_row.has_category_lines is False
    assert cat_row.category_id == cat_food_id
    assert await _rows(session, TransactionCategoryLine, transaction_id=cat_flip_id) == []

    xfer_row = after["posted-xfer-flip"]
    assert xfer_row.id == xfer_flip_id
    assert xfer_row.type == "credit"
    assert xfer_row.transfer_pair_id is None
    counterpart_after = await session.get(Transaction, counterpart_id)
    assert counterpart_after is not None and counterpart_after.transfer_pair_id is None


@pytest.mark.asyncio
async def test_replaces_external_id_respects_cleared_payee_and_runs_payee_rules_on_refresh(
    session: AsyncSession, bank_connection, test_user
):
    """Settling via `replaces_external_id`:
    - never resurrects a `payee_id` the user explicitly cleared on the pending hold;
    - passes a newly-refreshed provider payee as `synced_payee_id` so a matching
      `set_payee` rule overrides it on settlement."""
    from app.models.payee import Payee
    from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
    from app.schemas.transaction import TransactionUpdate
    from app.services import rule_service, transaction_service

    rule_payee = Payee(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Blue Bottle Coffee",
        source="manual",
    )
    session.add(rule_payee)
    await session.flush()
    rule_payee_id = rule_payee.id

    await rule_service.create_rule(
        session,
        bank_connection.workspace_id,
        test_user.id,
        RuleCreate(
            name="Normalize Blue Bottle",
            conditions=[RuleCondition(field="description", op="contains", value="Blue Bottle")],
            actions=[RuleAction(op="set_payee", value=str(rule_payee_id))],
            apply_to_existing=False,
        ),
    )
    await session.commit()

    pending = [
        {
            "external_id": "hold-cleared-payee",
            "description": "Corner Bistro",
            "payee": "Corner Bistro",
            "amount": "30.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
        {
            "external_id": "hold-placeholder-payee",
            "description": "SQ *PENDING",
            "payee": "Square",
            "amount": "6.50",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    cleared_id = by_ext["hold-cleared-payee"].id

    # User clears payee_id on the first hold.
    await transaction_service.update_transaction(
        session,
        cleared_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(payee_id=None),
    )

    settled = [
        {
            "external_id": "posted-cleared-payee",
            "replaces_external_id": "hold-cleared-payee",
            "description": "Corner Bistro",
            "payee": "Corner Bistro",
            "amount": "35.00",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "posted-rule-payee",
            "replaces_external_id": "hold-placeholder-payee",
            "description": "Blue Bottle Coffee #12",
            "payee": "Blue Bottle",
            "amount": "6.50",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["hold-cleared-payee", "hold-placeholder-payee"]
    await _pipeline(session, bank_connection, delta, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert after["posted-cleared-payee"].payee_id is None
    assert after["posted-cleared-payee"].amount == Decimal("35.00")
    assert after["posted-rule-payee"].payee_id == rule_payee_id


@pytest.mark.asyncio
async def test_replaces_external_id_settles_amount_without_snapshot_and_claims_once(
    session: AsyncSession, bank_connection, test_user
):
    """A native/non-plugin provider without `parse_raw_transaction` still updates
    settled amount/type on `replaces_external_id`, and a duplicate replacement of
    an ignored hold in the same batch only claims it once."""
    from app.providers.base import AccountData, BankProvider, ConnectionData, TransactionData

    class MinimalProvider(BankProvider):
        def __init__(self, txns: list[TransactionData]):
            super().__init__()
            self._txns = txns
            self.incremental_account_ids = {"native-1"}

        @property
        def name(self) -> str:
            return "native_test"

        async def get_oauth_url(self, redirect_uri, state, flow_params=None) -> str:
            return ""

        async def handle_oauth_callback(self, code) -> ConnectionData:
            raise NotImplementedError

        async def refresh_credentials(self, credentials: dict) -> dict:
            return credentials

        async def get_accounts(self, credentials: dict) -> list[AccountData]:
            return [AccountData(external_id="native-1", name="Checking", type="checking", balance=Decimal("500.00"), currency="USD")]

        async def get_transactions(self, credentials, account_external_id, since=None, payee_source="auto") -> list[TransactionData]:
            return list(self._txns)

    first_provider = MinimalProvider([
        TransactionData(
            external_id="n-hold-tip", description="Cafe", amount=Decimal("20.00"),
            date=date(2026, 11, 14), type="debit", status="pending", currency="USD",
        ),
        TransactionData(
            external_id="n-hold-ignored", description="Ignored Hold", amount=Decimal("10.00"),
            date=date(2026, 11, 14), type="debit", status="pending", currency="USD",
        ),
    ])
    await connection_service.sync_connection(
        session, bank_connection.id, bank_connection.workspace_id, test_user.id, provider=first_provider
    )
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    tip_id = by_ext["n-hold-tip"].id
    by_ext["n-hold-ignored"].is_ignored = True
    await session.commit()

    second_provider = MinimalProvider([
        TransactionData(
            external_id="n-posted-tip", replaces_external_id="n-hold-tip",
            description="Cafe", amount=Decimal("24.50"),
            date=date(2026, 11, 16), type="debit", status="posted", currency="USD",
        ),
        TransactionData(
            external_id="n-posted-ign-1", replaces_external_id="n-hold-ignored",
            description="Ignored Hold", amount=Decimal("10.00"),
            date=date(2026, 11, 16), type="debit", status="posted", currency="USD",
        ),
        TransactionData(
            external_id="n-posted-ign-2", replaces_external_id="n-hold-ignored",
            description="Second Unrelated Posted", amount=Decimal("11.00"),
            date=date(2026, 11, 16), type="debit", status="posted", currency="USD",
        ),
    ])
    await connection_service.sync_connection(
        session, bank_connection.id, bank_connection.workspace_id, test_user.id, provider=second_provider
    )

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert after["n-posted-tip"].id == tip_id
    assert after["n-posted-tip"].amount == Decimal("24.50")
    assert after["n-posted-tip"].status == "posted"
    # First replacement respected the ignored hold; second wasn't silently dropped.
    assert "n-hold-ignored" in after
    assert "n-posted-ign-1" not in after
    assert "n-posted-ign-2" in after


@pytest.mark.asyncio
async def test_removed_transaction_ids_protects_all_links_user_flags_payee_none_and_large_batches(
    session: AsyncSession, bank_connection, test_user
):
    """Explicit removals must:
    - preserve rows linked via GroupSettlement (payer & receiver), InvoiceDeduction,
      and DocumentExtraction;
    - preserve rows with `exclude_from_pnl=True`, `is_paid=False`, or user-flipped `type`;
    - still delete untouched rows when `payee_source == 'none'`;
    - handle >500 removed IDs across chunked IN(...) batches cleanly."""
    from app.models.document_extraction import DocumentExtraction
    from app.models.group import Group, GroupMember
    from app.models.group_settlement import GroupSettlement
    from app.models.invoice import Invoice, InvoiceDeduction

    bank_connection.settings = {**(bank_connection.settings or {}), "payee_source": "none"}
    await session.commit()

    txns = [
        {"external_id": "rem-untouched", "description": "Untouched Fee", "payee": "Bank", "amount": "5.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "rem-settle-payer", "description": "Settle Out", "amount": "20.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "rem-settle-recv", "description": "Settle In", "amount": "25.00", "date": "2026-11-14", "type": "credit", "status": "posted"},
        {"external_id": "rem-inv-deduct", "description": "Client Net Payment", "amount": "90.00", "date": "2026-11-14", "type": "credit", "status": "posted"},
        {"external_id": "rem-receipt", "description": "Hardware Store", "amount": "42.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "rem-excl-pnl", "description": "Excluded Row", "amount": "15.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "rem-unpaid", "description": "Marked Unpaid", "amount": "16.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
        {"external_id": "rem-type-flipped", "description": "Type Flipped", "amount": "17.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=txns, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}

    group = Group(user_id=test_user.id, workspace_id=bank_connection.workspace_id, name="Trips", default_currency="USD")
    session.add(group)
    await session.flush()
    gm1 = GroupMember(
        group_id=group.id,
        workspace_id=bank_connection.workspace_id,
        name="Me",
        is_self=True,
        linked_user_id=test_user.id,
    )
    gm2 = GroupMember(
        group_id=group.id,
        workspace_id=bank_connection.workspace_id,
        name="Friend",
    )
    inv = Invoice(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        number=100,
        status="open",
        currency="USD",
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    session.add_all([gm1, gm2, inv])
    await session.flush()

    session.add_all([
        GroupSettlement(
            group_id=group.id,
            workspace_id=bank_connection.workspace_id,
            from_member_id=gm1.id,
            to_member_id=gm2.id,
            amount=Decimal("20.00"),
            currency="USD",
            date=date(2026, 11, 14),
            transaction_id=by_ext["rem-settle-payer"].id,
        ),
        GroupSettlement(
            group_id=group.id,
            workspace_id=bank_connection.workspace_id,
            from_member_id=gm2.id,
            to_member_id=gm1.id,
            amount=Decimal("25.00"),
            currency="USD",
            date=date(2026, 11, 14),
            receiver_transaction_id=by_ext["rem-settle-recv"].id,
        ),
        InvoiceDeduction(
            invoice_id=inv.id,
            workspace_id=bank_connection.workspace_id,
            kind="gateway_fee",
            amount=Decimal("10.00"),
            transaction_id=by_ext["rem-inv-deduct"].id,
        ),
        DocumentExtraction(
            workspace_id=bank_connection.workspace_id,
            user_id=test_user.id,
            kind="receipt",
            status="done",
            filename="receipt.pdf",
            content_type="application/pdf",
            size=1024,
            sha256="a" * 64,
            storage_key=f"{bank_connection.workspace_id}/receipt.pdf",
            transaction_id=by_ext["rem-receipt"].id,
        ),
    ])
    by_ext["rem-excl-pnl"].exclude_from_pnl = True
    by_ext["rem-unpaid"].is_paid = False
    by_ext["rem-type-flipped"].type = "credit"
    await session.commit()

    # Include 600 non-existent padding IDs so chunked IN(...) batching (>500) is exercised.
    padded_removed = [f"pad-{i}" for i in range(600)] + [t["external_id"] for t in txns]
    delta = payload_data(transactions=[], holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = padded_removed
    await _pipeline(session, bank_connection, delta, test_user)

    remaining = {r.external_id for r in await _rows(session, Transaction, account_id=account_id)}
    assert remaining == {
        "rem-settle-payer",
        "rem-settle-recv",
        "rem-inv-deduct",
        "rem-receipt",
        "rem-excl-pnl",
        "rem-unpaid",
        "rem-type-flipped",
    }


@pytest.mark.asyncio
async def test_replaces_external_id_settles_zero_foreign_hold_with_bank_account_amount(
    session: AsyncSession, bank_connection, test_user
):
    """Settling a 0.00 EUR hold on a USD account to 24.00 EUR with a bank-provided
    `amount_in_account_currency` must not raise DivisionByZero and must stamp
    accurate amount, amount_account, amount_primary, and fx_rate_used."""
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()

    pending = [
        {
            "external_id": "zero-eur-hold",
            "description": "Card Check",
            "amount": "0.00",
            "currency": "EUR",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        }
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (before,) = await _rows(session, Transaction, account_id=account_id)
    before_id = before.id
    assert before.amount == Decimal("0.00")

    settled = [
        {
            "external_id": "zero-eur-posted",
            "replaces_external_id": "zero-eur-hold",
            "description": "Card Check",
            "amount": "24.00",
            "currency": "EUR",
            "amount_in_account_currency": "26.00",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        }
    ]
    delta = payload_data(transactions=settled, holdings=None)
    delta["accounts"][0]["incremental"] = True
    delta["accounts"][0]["removed_transaction_ids"] = ["zero-eur-hold"]
    await _pipeline(session, bank_connection, delta, test_user)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.id == before_id
    assert after.status == "posted"
    assert after.amount == Decimal("24.00")
    assert after.currency == "EUR"
    assert after.amount_account == Decimal("26.00")
    assert after.amount_account_source == "bank"
    assert after.amount_primary == Decimal("26.00")
    assert after.fx_rate_used is not None
    assert abs(after.fx_rate_used - (Decimal("26.00") / Decimal("24.00"))) < Decimal("1e-9")


@pytest.mark.asyncio
async def test_replaces_external_id_updates_sync_payee_key_for_subsequent_removal(
    session: AsyncSession, bank_connection, test_user
):
    """When settlement updates or newly links a provider payee on a pending row,
    `SYNC_PAYEE_KEY` tracks the settled payee so a later `removed_transaction_ids`
    still deletes untouched rows while preserving a user-picked payee."""
    from app.models.payee import Payee
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    user_payee = Payee(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="My Custom Merchant",
        source="manual",
    )
    session.add(user_payee)
    await session.flush()
    user_payee_id = user_payee.id

    pending = [
        {
            "external_id": "hold-payee-changes",
            "description": "SQ *PENDING",
            "payee": "Square",
            "amount": "12.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
        {
            "external_id": "hold-payee-gained",
            "description": "Pending Card Auth",
            "amount": "18.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
        {
            "external_id": "hold-user-payee",
            "description": "SQ *USER EDITED",
            "payee": "Square",
            "amount": "22.00",
            "date": "2026-11-14",
            "type": "debit",
            "status": "pending",
        },
    ]
    await _pipeline(session, bank_connection, payload_data(transactions=pending, holdings=None), test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}

    await transaction_service.update_transaction(
        session,
        by_ext["hold-user-payee"].id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(payee_id=user_payee_id),
    )

    settled = [
        {
            "external_id": "posted-payee-changes",
            "replaces_external_id": "hold-payee-changes",
            "description": "Blue Bottle Coffee",
            "payee": "Blue Bottle",
            "amount": "12.00",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "posted-payee-gained",
            "replaces_external_id": "hold-payee-gained",
            "description": "Corner Bistro",
            "payee": "Corner Bistro",
            "amount": "18.00",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
        {
            "external_id": "posted-user-payee",
            "replaces_external_id": "hold-user-payee",
            "description": "Blue Bottle Coffee",
            "payee": "Blue Bottle",
            "amount": "22.00",
            "date": "2026-11-16",
            "type": "debit",
            "status": "posted",
        },
    ]
    delta_settle = payload_data(transactions=settled, holdings=None)
    delta_settle["accounts"][0]["incremental"] = True
    delta_settle["accounts"][0]["removed_transaction_ids"] = [
        "hold-payee-changes",
        "hold-payee-gained",
        "hold-user-payee",
    ]
    await _pipeline(session, bank_connection, delta_settle, test_user)

    delta_remove = payload_data(transactions=[], holdings=None)
    delta_remove["accounts"][0]["incremental"] = True
    delta_remove["accounts"][0]["removed_transaction_ids"] = [
        "posted-payee-changes",
        "posted-payee-gained",
        "posted-user-payee",
    ]
    await _pipeline(session, bank_connection, delta_remove, test_user)

    remaining = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert set(remaining) == {"posted-user-payee"}
    assert remaining["posted-user-payee"].payee_id == user_payee_id


@pytest.mark.asyncio
async def test_phantom_cleanup_preserves_removed_rows_protected_by_user_work_or_flag(
    session: AsyncSession, bank_connection, test_user
):
    """On a non-incremental reply that still lists a paired sibling, rows
    preserved by user edits, flags, or linked records must survive both the
    removal sync and subsequent non-incremental syncs that no longer repeat
    `removed_transaction_ids`, while genuine untouched phantoms are removed."""
    from app.models.transaction_attachment import TransactionAttachment

    first = payload_data(
        transactions=[
            {
                "external_id": "sib-paired",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "sib-edited",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "sib-flagged",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "sib-linked",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "sib-phantom",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    by_ext["sib-paired"].transfer_pair_id = uuid.uuid4()
    by_ext["sib-edited"].notes = "User kept this debit"
    by_ext["sib-flagged"].is_flagged = True
    session.add(
        TransactionAttachment(
            id=uuid.uuid4(),
            transaction_id=by_ext["sib-linked"].id,
            workspace_id=bank_connection.workspace_id,
            user_id=test_user.id,
            filename="receipt.pdf",
            content_type="application/pdf",
            size=128,
            storage_key=f"{bank_connection.workspace_id}/receipt.pdf",
        )
    )
    await session.commit()

    # Sync 2: non-incremental reply (`incremental=False`): only `sib-paired`
    # stays live, while protected rows are explicitly removed and `sib-phantom`
    # is an untouched duplicate that should still be cleaned up.
    second = payload_data(
        transactions=[
            {
                "external_id": "sib-paired",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["removed_transaction_ids"] = ["sib-edited", "sib-flagged", "sib-linked"]
    await _pipeline(session, bank_connection, second, test_user)

    remaining_after_removal = {
        r.external_id for r in await _rows(session, Transaction, account_id=account_id)
    }
    assert remaining_after_removal == {"sib-paired", "sib-edited", "sib-flagged", "sib-linked"}

    # Sync 3: a later non-incremental sync no longer mentions the removed IDs
    # (so `protected_transaction_ids` is empty), yet the paired sibling stays
    # live. User-edited, flagged, and linked rows must STILL survive cleanup.
    third = payload_data(
        transactions=[
            {
                "external_id": "sib-paired",
                "description": "Transfer Out",
                "amount": "50.00",
                "date": "2026-11-15",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    await _pipeline(session, bank_connection, third, test_user)

    remaining_after_later_sync = {
        r.external_id for r in await _rows(session, Transaction, account_id=account_id)
    }
    assert remaining_after_later_sync == {"sib-paired", "sib-edited", "sib-flagged", "sib-linked"}


@pytest.mark.asyncio
async def test_replaces_external_id_keeps_transfer_pair_when_both_legs_flip_in_same_sync(
    session: AsyncSession, bank_connection, test_user
):
    """When both legs of a paired pending transfer reverse direction in the same
    sync, the deferred post-loop transfer check sees opposite final directions
    and keeps the transfer pair linked."""
    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "xfer-acc-a",
                "name": "Checking A",
                "type": "checking",
                "balance": "100.00",
                "currency": "USD",
                "transactions": [
                    {
                        "external_id": "hold-leg-a",
                        "description": "Internal Move",
                        "amount": "100.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    }
                ],
            },
            {
                "external_id": "xfer-acc-b",
                "name": "Savings B",
                "type": "savings",
                "balance": "200.00",
                "currency": "USD",
                "transactions": [
                    {
                        "external_id": "hold-leg-b",
                        "description": "Internal Move",
                        "amount": "100.00",
                        "date": "2026-11-14",
                        "type": "credit",
                        "status": "pending",
                    }
                ],
            },
        ],
    }
    await _pipeline(session, bank_connection, first, test_user, provides=["accounts", "transactions"])
    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)}
    acc_a_id, acc_b_id = accounts["xfer-acc-a"].id, accounts["xfer-acc-b"].id
    (leg_a,) = await _rows(session, Transaction, account_id=acc_a_id)
    (leg_b,) = await _rows(session, Transaction, account_id=acc_b_id)
    pair_id = uuid.uuid4()
    leg_a.transfer_pair_id = pair_id
    leg_b.transfer_pair_id = pair_id
    leg_a_id, leg_b_id = leg_a.id, leg_b.id
    await session.commit()

    # Both legs settle with reversed directions in one sync.
    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "xfer-acc-a",
                "name": "Checking A",
                "type": "checking",
                "balance": "300.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-leg-a",
                        "replaces_external_id": "hold-leg-a",
                        "description": "Internal Move",
                        "amount": "100.00",
                        "date": "2026-11-16",
                        "type": "credit",
                        "status": "posted",
                    }
                ],
                "removed_transaction_ids": ["hold-leg-a"],
            },
            {
                "external_id": "xfer-acc-b",
                "name": "Savings B",
                "type": "savings",
                "balance": "0.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-leg-b",
                        "replaces_external_id": "hold-leg-b",
                        "description": "Internal Move",
                        "amount": "100.00",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    }
                ],
                "removed_transaction_ids": ["hold-leg-b"],
            },
        ],
    }
    await _pipeline(session, bank_connection, second, test_user, provides=["accounts", "transactions"])

    (after_a,) = await _rows(session, Transaction, account_id=acc_a_id)
    (after_b,) = await _rows(session, Transaction, account_id=acc_b_id)
    assert after_a.id == leg_a_id and after_a.type == "credit"
    assert after_b.id == leg_b_id and after_b.type == "debit"
    assert after_a.transfer_pair_id == pair_id
    assert after_b.transfer_pair_id == pair_id


@pytest.mark.asyncio
async def test_replaces_external_id_amount_change_clears_or_restamps_stale_bank_account_amount(
    session: AsyncSession, bank_connection, test_user
):
    """When a foreign hold with a bank-sourced `amount_account` settles at a
    different amount without a new `amount_in_account_currency`:
    - without an FX rate, stale `amount_account`/`amount_primary` are cleared so
      the row stays honestly unconverted (ADR 0027, #353) instead of keeping the
      old hold's USD figure;
    - with an FX rate, `amount_account` and `amount_primary` restamp from the
      rate (and `amount_account_source` clears from `'bank'` to `None`);
    - an unchanged-amount sibling hold still keeps its bank-sourced charge."""
    from app.models.fx_rate import FxRate

    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()

    # Sync 1 (no FX rates stored): two EUR holds on a USD account and one EUR
    # hold on a third-currency GBP account, each carrying a bank account charge.
    first = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "usd-card-fx",
                "name": "US Card",
                "type": "credit_card",
                "balance": "44.00",
                "currency": "USD",
                "transactions": [
                    {
                        "external_id": "hold-amt-no-rate",
                        "description": "Paris Bistro",
                        "amount": "20.00",
                        "currency": "EUR",
                        "amount_in_account_currency": "22.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    },
                    {
                        "external_id": "hold-same-amt",
                        "description": "Paris Museum",
                        "amount": "20.00",
                        "currency": "EUR",
                        "amount_in_account_currency": "22.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    },
                ],
            },
            {
                "external_id": "gbp-card-fx",
                "name": "UK Card",
                "type": "credit_card",
                "balance": "18.00",
                "currency": "GBP",
                "transactions": [
                    {
                        "external_id": "hold-gbp-no-rate",
                        "description": "Lyon Cafe",
                        "amount": "20.00",
                        "currency": "EUR",
                        "amount_in_account_currency": "18.00",
                        "date": "2026-11-14",
                        "type": "debit",
                        "status": "pending",
                    }
                ],
            },
        ],
    }
    await _pipeline(session, bank_connection, first, test_user, provides=["accounts", "transactions"])
    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_connection.id)}
    usd_acc_id, gbp_acc_id = accounts["usd-card-fx"].id, accounts["gbp-card-fx"].id
    usd_before = {r.external_id: r for r in await _rows(session, Transaction, account_id=usd_acc_id)}
    assert usd_before["hold-amt-no-rate"].amount_account == Decimal("22.00")
    assert usd_before["hold-amt-no-rate"].amount_account_source == "bank"
    (gbp_before,) = await _rows(session, Transaction, account_id=gbp_acc_id)
    assert gbp_before.amount_account == Decimal("18.00")
    assert gbp_before.amount_account_source == "bank"

    # Sync 2 (still no FX rates): amount-changed holds settle without a bank
    # charge -> stale bank charges clear; unchanged-amount hold shifts date and
    # keeps its bank charge.
    second = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "usd-card-fx",
                "name": "US Card",
                "type": "credit_card",
                "balance": "48.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-amt-no-rate",
                        "replaces_external_id": "hold-amt-no-rate",
                        "description": "Paris Bistro",
                        "amount": "24.00",
                        "currency": "EUR",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    },
                    {
                        "external_id": "posted-same-amt",
                        "replaces_external_id": "hold-same-amt",
                        "description": "Paris Museum",
                        "amount": "20.00",
                        "currency": "EUR",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    },
                ],
                "removed_transaction_ids": ["hold-amt-no-rate", "hold-same-amt"],
            },
            {
                "external_id": "gbp-card-fx",
                "name": "UK Card",
                "type": "credit_card",
                "balance": "22.00",
                "currency": "GBP",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-gbp-no-rate",
                        "replaces_external_id": "hold-gbp-no-rate",
                        "description": "Lyon Cafe",
                        "amount": "24.00",
                        "currency": "EUR",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    }
                ],
                "removed_transaction_ids": ["hold-gbp-no-rate"],
            },
        ],
    }
    await _pipeline(session, bank_connection, second, test_user, provides=["accounts", "transactions"])
    usd_after = {r.external_id: r for r in await _rows(session, Transaction, account_id=usd_acc_id)}
    changed_no_rate = usd_after["posted-amt-no-rate"]
    assert changed_no_rate.amount == Decimal("24.00")
    assert changed_no_rate.amount_account is None
    assert changed_no_rate.amount_account_source is None
    assert changed_no_rate.amount_primary is None
    assert changed_no_rate.fx_rate_used is None

    same_amt = usd_after["posted-same-amt"]
    assert same_amt.amount == Decimal("20.00")
    assert same_amt.amount_account == Decimal("22.00")
    assert same_amt.amount_account_source == "bank"
    assert same_amt.amount_primary == Decimal("22.00")

    (gbp_after,) = await _rows(session, Transaction, account_id=gbp_acc_id)
    assert gbp_after.amount == Decimal("24.00")
    assert gbp_after.amount_account is None
    assert gbp_after.amount_account_source is None
    assert gbp_after.amount_primary is None

    # Sync 3 & 4 (with EUR FX rate stored: 1 USD = 0.8 EUR -> 1 EUR = 1.25 USD):
    # settling a EUR 20 hold (bank charge USD 22) to EUR 24 without a bank charge
    # restamps both `amount_primary` and `amount_account` from the FX rate (30.00)
    # and drops the stale `'bank'` source tag.
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=date(2026, 11, 16),
            rate=Decimal("0.8"),
            source="test",
        )
    )
    await session.commit()

    third = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "usd-card-fx",
                "name": "US Card",
                "type": "credit_card",
                "balance": "70.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "hold-amt-with-rate",
                        "description": "Nice Bakery",
                        "amount": "20.00",
                        "currency": "EUR",
                        "amount_in_account_currency": "22.00",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "pending",
                    }
                ],
            }
        ],
    }
    await _pipeline(session, bank_connection, third, test_user, provides=["accounts", "transactions"])

    fourth = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "usd-card-fx",
                "name": "US Card",
                "type": "credit_card",
                "balance": "78.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "posted-amt-with-rate",
                        "replaces_external_id": "hold-amt-with-rate",
                        "description": "Nice Bakery",
                        "amount": "24.00",
                        "currency": "EUR",
                        "date": "2026-11-16",
                        "type": "debit",
                        "status": "posted",
                    }
                ],
                "removed_transaction_ids": ["hold-amt-with-rate"],
            }
        ],
    }
    await _pipeline(session, bank_connection, fourth, test_user, provides=["accounts", "transactions"])
    usd_final = {r.external_id: r for r in await _rows(session, Transaction, account_id=usd_acc_id)}
    restamped = usd_final["posted-amt-with-rate"]
    assert restamped.amount == Decimal("24.00")
    assert restamped.amount_primary == Decimal("30.00")
    assert restamped.amount_account == Decimal("30.00")
    assert restamped.amount_account_source is None
    assert restamped.fx_rate_used == Decimal("1.25")


@pytest.mark.asyncio
async def test_incremental_delta_skips_path2_pending_to_posted_heuristic(
    session: AsyncSession, bank_connection, test_user
):
    """On an incremental cursor delta (`incremental=True`), a new posted entry
    without `replaces_external_id` must NOT heuristically merge into an
    unrelated same-day pending hold omitted from the delta."""
    first = payload_data(
        transactions=[
            {
                "external_id": "hold-cafe",
                "description": "Corner Cafe",
                "amount": "20.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            }
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)

    second = payload_data(
        transactions=[
            {
                "external_id": "posted-cafe-2",
                "description": "Corner Cafe",
                "amount": "20.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)

    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account.id)}
    assert set(by_ext) == {"hold-cafe", "posted-cafe-2"}
    assert by_ext["hold-cafe"].status == "pending"
    assert by_ext["posted-cafe-2"].status == "posted"


@pytest.mark.asyncio
async def test_description_edit_sets_user_edited_key_and_survives_matching_provider_sync_then_removal(
    session: AsyncSession, bank_connection, test_user
):
    """Renaming a synced transaction's description records `USER_EDITED_KEY` so
    even if a later provider sync updates `original_description` to the same
    text, explicit removal still preserves the user-edited row. Saving without
    changing protected fields leaves `USER_EDITED_KEY` unset."""
    from app.models.transaction import USER_EDITED_KEY
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    first = payload_data(
        transactions=[
            {
                "external_id": "desc-renamed",
                "description": "Card purchase",
                "amount": "25.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "desc-untouched",
                "description": "Coffee Shop",
                "amount": "5.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    renamed_id = by_ext["desc-renamed"].id
    untouched_id = by_ext["desc-untouched"].id

    # User renames description -> stamps USER_EDITED_KEY.
    updated = await transaction_service.update_transaction(
        session,
        renamed_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(description="Corner Bistro"),
    )
    assert updated is not None
    assert isinstance(updated.raw_data, dict) and updated.raw_data.get(USER_EDITED_KEY) is True

    # Saving an unchanged description / unrelated field does NOT stamp USER_EDITED_KEY.
    unchanged = await transaction_service.update_transaction(
        session,
        untouched_id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(description="Coffee Shop"),
    )
    assert unchanged is not None
    assert not (isinstance(unchanged.raw_data, dict) and unchanged.raw_data.get(USER_EDITED_KEY))

    # Provider later sends the exact same text ("Corner Bistro"), aligning original_description.
    second = payload_data(
        transactions=[
            {
                "external_id": "desc-renamed",
                "description": "Corner Bistro",
                "amount": "25.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    row_after_sync = await session.get(Transaction, renamed_id)
    assert row_after_sync is not None
    assert row_after_sync.description == "Corner Bistro"
    assert row_after_sync.original_description == "Corner Bistro"

    # Explicit removal of both rows keeps the user-renamed row and deletes the untouched row.
    third = payload_data(transactions=[], holdings=None)
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["desc-renamed", "desc-untouched"]
    await _pipeline(session, bank_connection, third, test_user)

    remaining = {r.external_id for r in await _rows(session, Transaction, account_id=account_id)}
    assert remaining == {"desc-renamed"}


@pytest.mark.asyncio
async def test_replaces_external_id_reconciles_existing_posted_twin_with_named_hold(
    session: AsyncSession, bank_connection, test_user
):
    """When a posted transaction previously landed without `replaces_external_id`
    beside its pending hold and a later delta sends the same posted id WITH
    `replaces_external_id`:
    - edited hold + untouched posted twin -> deletes untouched twin and settles hold in place;
    - untouched hold + posted twin -> deletes stale untouched hold, keeps posted twin;
    - both edited -> merges hold edits into posted twin and retires the hold so one active row remains."""
    from app.models.category import Category

    cat_food = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Dining",
        icon="utensils",
        color="#222222",
    )
    session.add(cat_food)
    await session.flush()
    cat_food_id = cat_food.id

    # Sync 1: three pending holds.
    first = payload_data(
        transactions=[
            {"external_id": "hold-a", "description": "Bistro A", "amount": "20.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
            {"external_id": "hold-b", "description": "Bistro B", "amount": "15.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
            {"external_id": "hold-c", "description": "Bistro C", "amount": "30.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    holds = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    hold_a_id = holds["hold-a"].id
    holds["hold-a"].notes = "Dinner with Alex"
    holds["hold-a"].category_id = cat_food_id
    holds["hold-c"].notes = "User edited hold C"
    await session.commit()

    # Sync 2: all three posted entries arrive WITHOUT replaces_external_id (different amounts).
    second = payload_data(
        transactions=[
            {"external_id": "posted-a", "description": "Bistro A", "amount": "24.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
            {"external_id": "posted-b", "description": "Bistro B", "amount": "18.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
            {"external_id": "posted-c", "description": "Bistro C", "amount": "35.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    rows_mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert set(rows_mid) == {"hold-a", "hold-b", "hold-c", "posted-a", "posted-b", "posted-c"}
    posted_b_id = rows_mid["posted-b"].id
    rows_mid["posted-b"].category_id = cat_food_id
    rows_mid["posted-c"].notes = "User edited posted C"
    await session.commit()

    # Sync 3: same posted external_ids return WITH replaces_external_id + removals.
    third = payload_data(
        transactions=[
            {"external_id": "posted-a", "replaces_external_id": "hold-a", "description": "Bistro A", "amount": "24.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
            {"external_id": "posted-b", "replaces_external_id": "hold-b", "description": "Bistro B", "amount": "18.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
            {"external_id": "posted-c", "replaces_external_id": "hold-c", "description": "Bistro C", "amount": "35.00", "date": "2026-11-15", "type": "debit", "status": "posted"},
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["hold-a", "hold-b", "hold-c"]
    await _pipeline(session, bank_connection, third, test_user)

    final = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert set(final) == {"posted-a", "posted-b", "posted-c"}
    # Case A: hold-a settled in place preserving its id, notes, and category.
    assert final["posted-a"].id == hold_a_id
    assert final["posted-a"].status == "posted"
    assert final["posted-a"].amount == Decimal("24.00")
    assert final["posted-a"].notes == "Dinner with Alex"
    assert final["posted-a"].category_id == cat_food_id
    # Case B: untouched hold-b deleted; posted-b preserved with its id and category.
    assert final["posted-b"].id == posted_b_id
    assert final["posted-b"].category_id == cat_food_id
    # Case C: hold-c's edits merged into posted-c and hold-c retired cleanly.
    assert final["posted-c"].status == "posted"
    assert "User edited posted C" in (final["posted-c"].notes or "")
    assert "User edited hold C" in (final["posted-c"].notes or "")


@pytest.mark.asyncio
async def test_replaces_external_id_recaps_or_unlinks_reimbursement_allocations(
    session: AsyncSession, bank_connection, test_user
):
    """When a pending reimbursement counterpart settles lower than its stored
    `ReimbursementAllocation` total, the allocation is re-capped to the settled
    amount; flipping direction incompatibly removes the broken link; and explicit
    removal preserves rows still referenced by a `ReimbursementAllocation`."""
    from app.models.reimbursement_allocation import ReimbursementAllocation

    first = payload_data(
        transactions=[
            {"external_id": "anchor-dinner", "description": "Group Dinner", "amount": "120.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
            {"external_id": "hold-refund", "description": "Friend Refund", "amount": "100.00", "date": "2026-11-14", "type": "credit", "status": "pending"},
            {"external_id": "anchor-flip", "description": "Store Purchase", "amount": "50.00", "date": "2026-11-14", "type": "debit", "status": "posted"},
            {"external_id": "hold-flip", "description": "Reversed Refund", "amount": "50.00", "date": "2026-11-14", "type": "credit", "status": "pending"},
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    refund_id = by_ext["hold-refund"].id
    flip_id = by_ext["hold-flip"].id
    session.add_all([
        ReimbursementAllocation(
            workspace_id=bank_connection.workspace_id,
            anchor_id=by_ext["anchor-dinner"].id,
            counterpart_id=refund_id,
            amount=Decimal("80.00"),
        ),
        ReimbursementAllocation(
            workspace_id=bank_connection.workspace_id,
            anchor_id=by_ext["anchor-flip"].id,
            counterpart_id=flip_id,
            amount=Decimal("40.00"),
        ),
    ])
    await session.commit()

    second = payload_data(
        transactions=[
            {"external_id": "posted-refund", "replaces_external_id": "hold-refund", "description": "Friend Refund", "amount": "60.00", "date": "2026-11-16", "type": "credit", "status": "posted"},
            {"external_id": "posted-flip", "replaces_external_id": "hold-flip", "description": "Reversed Refund", "amount": "50.00", "date": "2026-11-16", "type": "debit", "status": "posted"},
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = ["hold-refund", "hold-flip"]
    await _pipeline(session, bank_connection, second, test_user)

    allocs_refund = await _rows(session, ReimbursementAllocation, counterpart_id=refund_id)
    assert len(allocs_refund) == 1
    assert allocs_refund[0].amount == Decimal("60.00")
    assert await _rows(session, ReimbursementAllocation, counterpart_id=flip_id) == []

    # Explicit removal of the linked reimbursement row must preserve it.
    third = payload_data(transactions=[], holdings=None)
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["posted-refund"]
    await _pipeline(session, bank_connection, third, test_user)
    remaining = {r.external_id for r in await _rows(session, Transaction, account_id=account_id)}
    assert "posted-refund" in remaining


@pytest.mark.asyncio
async def test_replaces_external_id_keeps_cleared_payee_clear_during_settlement_rules(
    session: AsyncSession, bank_connection, test_user
):
    """When a user explicitly clears a hold's payee, settlement rules may still
    apply non-payee actions (e.g. `set_category`) while leaving `payee_id` None;
    an untouched hold with no payee still receives the rule's `set_payee`."""
    from app.models.category import Category
    from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
    from app.schemas.transaction import TransactionUpdate
    from app.services import rule_service, transaction_service

    cat_food = Category(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Restaurants",
        icon="utensils",
        color="#222222",
    )
    rule_payee = Payee(
        user_id=test_user.id,
        workspace_id=bank_connection.workspace_id,
        name="Corner Bistro Official",
        source="manual",
    )
    session.add_all([cat_food, rule_payee])
    await session.flush()
    cat_food_id, rule_payee_id = cat_food.id, rule_payee.id

    await rule_service.create_rule(
        session,
        bank_connection.workspace_id,
        test_user.id,
        RuleCreate(
            name="Corner Bistro Rule",
            conditions=[RuleCondition(field="description", op="contains", value="Corner Bistro")],
            actions=[
                RuleAction(op="set_category", value=str(cat_food_id)),
                RuleAction(op="set_payee", value=str(rule_payee_id)),
            ],
            apply_to_existing=False,
        ),
    )
    await session.commit()

    first = payload_data(
        transactions=[
            {"external_id": "hold-cleared", "description": "PENDING AUTH", "payee": "Corner Bistro", "amount": "30.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
            {"external_id": "hold-empty", "description": "PENDING AUTH", "amount": "12.00", "date": "2026-11-14", "type": "debit", "status": "pending"},
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert by_ext["hold-cleared"].payee_id is not None
    assert by_ext["hold-empty"].payee_id is None

    # User explicitly clears payee on hold-cleared.
    await transaction_service.update_transaction(
        session,
        by_ext["hold-cleared"].id,
        bank_connection.workspace_id,
        test_user.id,
        TransactionUpdate(payee_id=None),
    )

    second = payload_data(
        transactions=[
            {"external_id": "posted-cleared", "replaces_external_id": "hold-cleared", "description": "Corner Bistro #9", "payee": "Corner Bistro", "amount": "32.00", "date": "2026-11-16", "type": "debit", "status": "posted"},
            {"external_id": "posted-empty", "replaces_external_id": "hold-empty", "description": "Corner Bistro #9", "amount": "12.00", "date": "2026-11-16", "type": "debit", "status": "posted"},
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = ["hold-cleared", "hold-empty"]
    await _pipeline(session, bank_connection, second, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert after["posted-cleared"].category_id == cat_food_id
    assert after["posted-cleared"].payee_id is None
    assert after["posted-empty"].category_id == cat_food_id
    assert after["posted-empty"].payee_id == rule_payee_id


@pytest.mark.asyncio
async def test_replaces_external_id_merges_dual_edited_hold_links_and_overrides_into_posted(
    session: AsyncSession, bank_connection, test_user
):
    """When both a pending hold and its previously-landed posted twin hold
    state (rule category + notes on posted; user category override, notes,
    attachment, group splits, or reimbursement allocation on hold), adding
    `replaces_external_id` merges all edits and links onto the posted row,
    rescales splits and re-caps reimbursements, and retires the hold so only
    one active row remains."""
    from app.models.category import Category
    from app.models.group import Group, GroupMember
    from app.models.reimbursement_allocation import ReimbursementAllocation
    from app.models.transaction_attachment import TransactionAttachment
    from app.models.transaction_split import TransactionSplit
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
    from app.schemas.transaction import TransactionUpdate
    from app.services import reimbursement_service, rule_service, transaction_service

    ws_id = bank_connection.workspace_id
    cat_dining = Category(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Dining",
        icon="utensils",
        color="#FF5500",
    )
    cat_business = Category(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Business Meals",
        icon="briefcase",
        color="#0066CC",
    )
    group = Group(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Merge Group",
        default_currency="USD",
    )
    session.add_all([cat_dining, cat_business, group])
    await session.flush()
    m1 = GroupMember(
        group_id=group.id,
        workspace_id=ws_id,
        name="Alice",
        is_self=True,
        linked_user_id=test_user.id,
    )
    m2 = GroupMember(
        group_id=group.id,
        workspace_id=ws_id,
        name="Bob",
    )
    session.add_all([m1, m2])
    await session.flush()
    cat_dining_id, cat_business_id = cat_dining.id, cat_business.id
    m1_id, m2_id = m1.id, m2.id

    await rule_service.create_rule(
        session,
        ws_id,
        test_user.id,
        RuleCreate(
            name="Auto Dining Dual",
            conditions=[RuleCondition(field="description", op="contains", value="Rule Bistro")],
            actions=[RuleAction(op="set_category", value=str(cat_dining_id))],
            apply_to_existing=False,
        ),
    )
    await session.commit()

    # Sync 1: one debit hold (splits + attachment + category override) and one
    # credit hold (reimbursement allocation).
    first = payload_data(
        transactions=[
            {
                "external_id": "dual-hold-dinner",
                "description": "Rule Bistro",
                "amount": "20.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "dual-hold-refund",
                "description": "Airline Refund",
                "amount": "100.00",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    dinner_hold_id = by_ext["dual-hold-dinner"].id
    refund_hold_id = by_ext["dual-hold-refund"].id

    # Edit dinner hold: override rule category, add note, attach receipt, split $10/$10.
    await transaction_service.update_transaction(
        session,
        dinner_hold_id,
        ws_id,
        test_user.id,
        TransactionUpdate(category_id=cat_business_id, notes="Team lunch"),
    )
    anchor_tx = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Flight Ticket",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 10),
        type="debit",
        source="manual",
        status="posted",
    )
    session.add_all([
        anchor_tx,
        TransactionAttachment(
            id=uuid.uuid4(),
            transaction_id=dinner_hold_id,
            workspace_id=ws_id,
            user_id=test_user.id,
            filename="bistro.pdf",
            content_type="application/pdf",
            size=100,
            storage_key=f"{ws_id}/bistro.pdf",
        ),
        TransactionSplit(
            transaction_id=dinner_hold_id,
            workspace_id=ws_id,
            group_member_id=m1_id,
            share_amount=Decimal("10.00"),
            share_type="equal",
        ),
        TransactionSplit(
            transaction_id=dinner_hold_id,
            workspace_id=ws_id,
            group_member_id=m2_id,
            share_amount=Decimal("10.00"),
            share_type="equal",
        ),
    ])
    await session.flush()
    await reimbursement_service.replace_allocations(
        session,
        anchor_tx,
        [ReimbursementAllocationInput(counterpart_id=refund_hold_id, amount=Decimal("80.00"))],
    )
    await session.commit()

    # Sync 2: posted rows arrive without `replaces_external_id`.
    second = payload_data(
        transactions=[
            {
                "external_id": "dual-posted-dinner",
                "description": "Rule Bistro",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "dual-posted-refund",
                "description": "Airline Refund",
                "amount": "60.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    mid = {
        r.external_id: r
        for r in await _rows(session, Transaction, account_id=account_id)
        if r.external_id
    }
    posted_dinner_id = mid["dual-posted-dinner"].id
    posted_refund_id = mid["dual-posted-refund"].id
    assert mid["dual-posted-dinner"].category_id == cat_dining_id
    # User adds a note on both posted twins so both pairs hit dual-state merge.
    mid["dual-posted-dinner"].notes = "Tip was $4"
    mid["dual-posted-refund"].notes = "Settled partial refund"
    await session.commit()

    # Sync 3: late replacement references + removals arrive.
    third = payload_data(
        transactions=[
            {
                "external_id": "dual-posted-dinner",
                "replaces_external_id": "dual-hold-dinner",
                "description": "Rule Bistro",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "dual-posted-refund",
                "replaces_external_id": "dual-hold-refund",
                "description": "Airline Refund",
                "amount": "60.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = [
        "dual-hold-dinner",
        "dual-hold-refund",
    ]
    await _pipeline(session, bank_connection, third, test_user)

    synced_after = {
        r.external_id: r
        for r in await _rows(session, Transaction, account_id=account_id)
        if r.external_id
    }
    assert set(synced_after) == {"dual-posted-dinner", "dual-posted-refund"}

    dinner = synced_after["dual-posted-dinner"]
    assert dinner.id == posted_dinner_id
    assert dinner.category_id == cat_business_id
    assert "Tip was $4" in (dinner.notes or "") and "Team lunch" in (dinner.notes or "")
    assert len(await _rows(session, TransactionAttachment, transaction_id=dinner.id)) == 1
    assert sorted(
        s.share_amount for s in await _rows(session, TransactionSplit, transaction_id=dinner.id)
    ) == [Decimal("12.00"), Decimal("12.00")]

    refund = synced_after["dual-posted-refund"]
    assert refund.id == posted_refund_id
    assert refund.notes == "Settled partial refund"
    refund_allocs = await _rows(
        session, ReimbursementAllocation, counterpart_id=refund.id
    )
    assert [a.amount for a in refund_allocs] == [Decimal("60.00")]


@pytest.mark.asyncio
async def test_replaces_external_id_explicit_payee_clear_key_vs_other_edits_on_empty_payee(
    session: AsyncSession, bank_connection, test_user
):
    """`USER_CLEARED_PAYEE_KEY` distinguishes an explicit user payee clear from
    editing another field (e.g. category or description) on a hold whose
    `payee_id` is empty:
    - Editing category/description on an untouched `payee_id=None` hold (even
      when raw `tx.payee` text is present) still allows `set_payee` rules.
    - Explicitly clearing a rule-assigned or manually-assigned payee via
      `update_transaction(payee_id=None)` keeps `payee_id=None` past both
      `_refresh_payee` and `set_payee` rules."""
    from app.models.category import Category
    from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
    from app.schemas.transaction import TransactionUpdate
    from app.services import rule_service, transaction_service

    ws_id = bank_connection.workspace_id
    cat_dining = Category(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Dining",
        icon="utensils",
        color="#FF5500",
    )
    rule_bistro = Payee(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Rule Corner Bistro",
        source="manual",
    )
    manual_payee = Payee(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Temporary Manual Payee",
        source="manual",
    )
    session.add_all([cat_dining, rule_bistro, manual_payee])
    await session.flush()
    cat_dining_id = cat_dining.id
    rule_bistro_id, manual_payee_id = rule_bistro.id, manual_payee.id

    await rule_service.create_rule(
        session,
        ws_id,
        test_user.id,
        RuleCreate(
            name="Bistro Rule",
            conditions=[RuleCondition(field="description", op="contains", value="Corner Bistro")],
            actions=[RuleAction(op="set_payee", value=str(rule_bistro_id))],
            apply_to_existing=False,
        ),
    )
    await session.commit()

    first = payload_data(
        transactions=[
            {
                "external_id": "hold-cat-only-with-text",
                "description": "TEMP AUTH 1",
                "amount": "15.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "hold-cleared-rule-payee",
                "description": "Corner Bistro Auth",
                "amount": "22.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "hold-set-then-cleared",
                "description": "TEMP AUTH 2",
                "amount": "18.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}

    # Simulate an unlinked hold that carries raw provider `payee` text while
    # `payee_id` is None and `SYNC_PAYEE_KEY == ""`, then user only categorizes
    # it (stamping USER_EDITED_KEY without clearing payee).
    by_ext["hold-cat-only-with-text"].payee = "Pending Label"
    await session.commit()
    await transaction_service.update_transaction(
        session,
        by_ext["hold-cat-only-with-text"].id,
        ws_id,
        test_user.id,
        TransactionUpdate(category_id=cat_dining_id),
    )

    # Hold 2 got `rule_bistro_id` at pending insert; user explicitly clears it.
    assert by_ext["hold-cleared-rule-payee"].payee_id == rule_bistro_id
    await transaction_service.update_transaction(
        session,
        by_ext["hold-cleared-rule-payee"].id,
        ws_id,
        test_user.id,
        TransactionUpdate(payee_id=None),
    )

    # Hold 3 started with SYNC_PAYEE_KEY=""; user assigns manual_payee then clears it.
    await transaction_service.update_transaction(
        session,
        by_ext["hold-set-then-cleared"].id,
        ws_id,
        test_user.id,
        TransactionUpdate(payee_id=manual_payee_id),
    )
    await transaction_service.update_transaction(
        session,
        by_ext["hold-set-then-cleared"].id,
        ws_id,
        test_user.id,
        TransactionUpdate(payee_id=None),
    )

    second = payload_data(
        transactions=[
            {
                "external_id": "posted-cat-only-with-text",
                "replaces_external_id": "hold-cat-only-with-text",
                "description": "Corner Bistro #1",
                "amount": "15.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "posted-cleared-rule-payee",
                "replaces_external_id": "hold-cleared-rule-payee",
                "description": "Corner Bistro #2",
                "payee": "Corner Bistro",
                "amount": "22.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "posted-set-then-cleared",
                "replaces_external_id": "hold-set-then-cleared",
                "description": "Corner Bistro #3",
                "payee": "Corner Bistro",
                "amount": "18.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = [
        "hold-cat-only-with-text",
        "hold-cleared-rule-payee",
        "hold-set-then-cleared",
    ]
    await _pipeline(session, bank_connection, second, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert after["posted-cat-only-with-text"].category_id == cat_dining_id
    assert after["posted-cat-only-with-text"].payee_id == rule_bistro_id
    assert after["posted-cleared-rule-payee"].payee_id is None
    assert after["posted-set-then-cleared"].payee_id is None


@pytest.mark.asyncio
async def test_replaces_external_id_reimbursement_service_recaps_multi_and_zeroes_anchor_or_counterpart(
    session: AsyncSession, bank_connection, test_user
):
    """`reimbursement_service.cap_counterpart_allocations` proportionally scales
    multi-anchor allocations when a pending counterpart settles lower, leaves
    allocations that still fit intact, and removes all allocations touching a
    row (anchor or counterpart) when it settles at 0.00."""
    from app.models.reimbursement_allocation import ReimbursementAllocation
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    ws_id = bank_connection.workspace_id
    first = payload_data(
        transactions=[
            {
                "external_id": "reimb-multi-hold",
                "description": "Multi Refund",
                "amount": "100.00",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "reimb-fits-hold",
                "description": "Fits Refund",
                "amount": "100.00",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "reimb-zero-counterpart-hold",
                "description": "Zero Counterpart",
                "amount": "100.00",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "reimb-zero-anchor-hold",
                "description": "Zero Anchor",
                "amount": "100.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}

    anchors = [
        Transaction(
            user_id=test_user.id,
            workspace_id=ws_id,
            account_id=account_id,
            description=f"Manual Anchor {i}",
            amount=Decimal("100.00"),
            currency="USD",
            date=date(2026, 11, 10),
            type="debit",
            source="manual",
            status="posted",
        )
        for i in range(4)
    ]
    credit_for_zero_anchor = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Credit For Zero Anchor",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 12),
        type="credit",
        source="manual",
        status="posted",
    )
    session.add_all([*anchors, credit_for_zero_anchor])
    await session.flush()

    await reimbursement_service.replace_allocations(
        session,
        anchors[0],
        [ReimbursementAllocationInput(counterpart_id=by_ext["reimb-multi-hold"].id, amount=Decimal("50.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        anchors[1],
        [ReimbursementAllocationInput(counterpart_id=by_ext["reimb-multi-hold"].id, amount=Decimal("30.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        anchors[2],
        [ReimbursementAllocationInput(counterpart_id=by_ext["reimb-fits-hold"].id, amount=Decimal("80.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        anchors[3],
        [ReimbursementAllocationInput(counterpart_id=by_ext["reimb-zero-counterpart-hold"].id, amount=Decimal("80.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        by_ext["reimb-zero-anchor-hold"],
        [ReimbursementAllocationInput(counterpart_id=credit_for_zero_anchor.id, amount=Decimal("50.00"))],
    )
    await session.commit()

    second = payload_data(
        transactions=[
            {
                "external_id": "reimb-multi-posted",
                "replaces_external_id": "reimb-multi-hold",
                "description": "Multi Refund",
                "amount": "60.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "reimb-fits-posted",
                "replaces_external_id": "reimb-fits-hold",
                "description": "Fits Refund",
                "amount": "90.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "reimb-zero-counterpart-posted",
                "replaces_external_id": "reimb-zero-counterpart-hold",
                "description": "Zero Counterpart",
                "amount": "0.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "reimb-zero-anchor-posted",
                "replaces_external_id": "reimb-zero-anchor-hold",
                "description": "Zero Anchor",
                "amount": "0.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = [
        "reimb-multi-hold",
        "reimb-fits-hold",
        "reimb-zero-counterpart-hold",
        "reimb-zero-anchor-hold",
    ]
    await _pipeline(session, bank_connection, second, test_user)

    after = {
        r.external_id: r
        for r in await _rows(session, Transaction, account_id=account_id)
        if r.external_id
    }

    multi_allocs = await _rows(
        session, ReimbursementAllocation, counterpart_id=after["reimb-multi-posted"].id
    )
    assert sorted(a.amount for a in multi_allocs) == [Decimal("22.50"), Decimal("37.50")]
    multi_read = await reimbursement_service.get_reimbursements(session, after["reimb-multi-posted"])
    assert multi_read.over_allocated is False
    assert multi_read.unallocated == Decimal("0.00")

    fits_allocs = await _rows(
        session, ReimbursementAllocation, counterpart_id=after["reimb-fits-posted"].id
    )
    assert [a.amount for a in fits_allocs] == [Decimal("80.00")]

    assert (
        await _rows(
            session, ReimbursementAllocation, counterpart_id=after["reimb-zero-counterpart-posted"].id
        )
        == []
    )
    assert (
        await _rows(
            session, ReimbursementAllocation, anchor_id=after["reimb-zero-anchor-posted"].id
        )
        == []
    )


@pytest.mark.asyncio
async def test_replaces_external_id_drops_stale_reimbursement_allocation_on_currency_change(
    session: AsyncSession, bank_connection, test_user
):
    """`ReimbursementAllocation.amount` is denominated in the counterpart's
    currency (ADR 0033):
    - when a USD 100 pending credit with a USD 80 allocation settles as EUR 100
      (same numeric amount, changed currency), the stale USD 80 allocation is
      dropped instead of being treated as EUR 80;
    - when a dual-edited USD 100 pending credit reconciles into an already-posted
      EUR 100 row via `transfer_allocations`, the stale USD 80 counterpart
      allocation is dropped and the hold retires cleanly;
    - when an anchor changes currency (USD 100 -> EUR 100), its counterpart's
      USD 50 allocation remains valid and stays intact."""
    from app.models.reimbursement_allocation import ReimbursementAllocation
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    ws_id = bank_connection.workspace_id
    first = payload_data(
        transactions=[
            {
                "external_id": "fx-reimb-counterpart-hold",
                "description": "Foreign Refund",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "fx-reimb-merge-hold",
                "description": "Late Merge Refund",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "fx-reimb-anchor-hold",
                "description": "Foreign Dinner",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}

    anchor_1 = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Dinner 1",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 10),
        type="debit",
        source="manual",
        status="posted",
    )
    anchor_2 = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Dinner 2",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 10),
        type="debit",
        source="manual",
        status="posted",
    )
    usd_counterpart = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Friend USD Payback",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 12),
        type="credit",
        source="manual",
        status="posted",
    )
    session.add_all([anchor_1, anchor_2, usd_counterpart])
    await session.flush()

    counterpart_hold_id = by_ext["fx-reimb-counterpart-hold"].id
    merge_hold_id = by_ext["fx-reimb-merge-hold"].id
    anchor_hold_id = by_ext["fx-reimb-anchor-hold"].id
    by_ext["fx-reimb-merge-hold"].notes = "User note on USD hold"

    await reimbursement_service.replace_allocations(
        session,
        anchor_1,
        [ReimbursementAllocationInput(counterpart_id=counterpart_hold_id, amount=Decimal("80.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        anchor_2,
        [ReimbursementAllocationInput(counterpart_id=merge_hold_id, amount=Decimal("80.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        by_ext["fx-reimb-anchor-hold"],
        [ReimbursementAllocationInput(counterpart_id=usd_counterpart.id, amount=Decimal("50.00"))],
    )
    await session.commit()

    # Sync 2: settle counterpart_hold and anchor_hold in EUR 100 (same numeric
    # amount, different currency), and land an unlinked EUR 100 posted twin for
    # merge_hold.
    second = payload_data(
        transactions=[
            {
                "external_id": "fx-reimb-counterpart-posted",
                "replaces_external_id": "fx-reimb-counterpart-hold",
                "description": "Foreign Refund",
                "amount": "100.00",
                "currency": "EUR",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "fx-reimb-anchor-posted",
                "replaces_external_id": "fx-reimb-anchor-hold",
                "description": "Foreign Dinner",
                "amount": "100.00",
                "currency": "EUR",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "fx-reimb-merge-posted",
                "description": "Late Merge Refund",
                "amount": "100.00",
                "currency": "EUR",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = [
        "fx-reimb-counterpart-hold",
        "fx-reimb-anchor-hold",
    ]
    await _pipeline(session, bank_connection, second, test_user)

    # Counterpart currency changed USD -> EUR: stale USD 80 allocation dropped.
    assert (
        await _rows(session, ReimbursementAllocation, counterpart_id=counterpart_hold_id)
        == []
    )
    # Anchor currency changed USD -> EUR, but counterpart is still USD 50: kept.
    anchor_allocs = await _rows(
        session, ReimbursementAllocation, anchor_id=anchor_hold_id
    )
    assert [a.amount for a in anchor_allocs] == [Decimal("50.00")]

    # Mark posted twin with a user note so Sync 3 exercises dual-edited merge +
    # `transfer_allocations` across USD -> EUR currency mismatch.
    mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    merge_posted_id = mid["fx-reimb-merge-posted"].id
    mid["fx-reimb-merge-posted"].notes = "User note on EUR posted"
    await session.commit()

    third = payload_data(
        transactions=[
            {
                "external_id": "fx-reimb-merge-posted",
                "replaces_external_id": "fx-reimb-merge-hold",
                "description": "Late Merge Refund",
                "amount": "100.00",
                "currency": "EUR",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["fx-reimb-merge-hold"]
    await _pipeline(session, bank_connection, third, test_user)

    synced_after = {
        r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)
    }
    assert "fx-reimb-merge-hold" not in synced_after
    assert "fx-reimb-merge-posted" in synced_after
    assert (
        await _rows(session, ReimbursementAllocation, counterpart_id=merge_posted_id)
        == []
    )
    assert (
        await _rows(session, ReimbursementAllocation, counterpart_id=merge_hold_id)
        == []
    )


@pytest.mark.asyncio
async def test_reconcile_existing_posted_with_named_hold_locks_both_rows_for_update_in_id_order(
    session: AsyncSession, bank_connection, test_user
):
    """`_reconcile_existing_posted_with_named_hold` must lock both the pending
    hold and existing posted row in deterministic `transactions.id` order with
    `FOR UPDATE` strictly before checking `_rows_with_links` or deleting."""
    from sqlalchemy.dialects import postgresql

    first = payload_data(
        transactions=[
            {
                "external_id": "lock-hold-1",
                "description": "Lock Bistro",
                "amount": "20.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            }
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)

    second = payload_data(
        transactions=[
            {
                "external_id": "lock-posted-1",
                "description": "Lock Bistro",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)

    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    before_by_ext = {
        r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)
    }
    hold_id = before_by_ext["lock-hold-1"].id
    posted_id = before_by_ext["lock-posted-1"].id

    third = payload_data(
        transactions=[
            {
                "external_id": "lock-posted-1",
                "replaces_external_id": "lock-hold-1",
                "description": "Lock Bistro",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["lock-hold-1"]

    compiled_queries: list[tuple[str, dict[str, Any]]] = []
    real_execute = session.execute

    async def capture_execute(statement, *args, **kwargs):
        if hasattr(statement, "compile"):
            compiled = statement.compile(dialect=postgresql.dialect())
            compiled_queries.append((str(compiled).strip(), dict(compiled.params)))
        return await real_execute(statement, *args, **kwargs)

    with patch.object(session, "execute", side_effect=capture_execute):
        await _pipeline(session, bank_connection, third, test_user)

    lock_idx = next(
        (
            idx
            for idx, (sql, _params) in enumerate(compiled_queries)
            if "FROM transactions" in sql
            and "ORDER BY transactions.id" in sql
            and sql.endswith("FOR UPDATE")
        ),
        None,
    )
    links_idx = next(
        (
            idx
            for idx, (sql, _params) in enumerate(compiled_queries)
            if "FROM transaction_attachments" in sql
        ),
        None,
    )
    assert lock_idx is not None, compiled_queries
    assert links_idx is not None and lock_idx < links_idx

    bound_ids: list[uuid.UUID] = []
    for val in compiled_queries[lock_idx][1].values():
        items = val if isinstance(val, (list, tuple, set)) else (val,)
        for item in items:
            if isinstance(item, uuid.UUID):
                bound_ids.append(item)
    assert bound_ids == sorted((hold_id, posted_id)), compiled_queries[lock_idx]

    remaining = {r.external_id for r in await _rows(session, Transaction, account_id=account_id)}
    assert remaining == {"lock-posted-1"}


@pytest.mark.asyncio
async def test_same_id_settlement_respects_user_cleared_payee_when_first_provider_payee_arrives(
    session: AsyncSession, bank_connection, test_user
):
    """When a hold starts with no provider payee text, receives a payee from a
    rule, has that payee explicitly cleared via `update_transaction(payee_id=None)`,
    and then settles under the SAME `external_id` with the first provider payee,
    neither `_refresh_provider_values` nor settlement rules repopulate `payee_id`
    while non-payee rule actions still run."""
    from app.models.category import Category
    from app.schemas.rule import RuleAction, RuleCondition, RuleCreate
    from app.schemas.transaction import TransactionUpdate
    from app.services import rule_service, transaction_service

    ws_id = bank_connection.workspace_id
    cat_food = Category(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Same-ID Dining",
        icon="utensils",
        color="#222222",
    )
    rule_payee = Payee(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Same-ID Bistro Official",
        source="manual",
    )
    session.add_all([cat_food, rule_payee])
    await session.flush()
    cat_food_id, rule_payee_id = cat_food.id, rule_payee.id

    await rule_service.create_rule(
        session,
        ws_id,
        test_user.id,
        RuleCreate(
            name="Same-ID Bistro Rule",
            conditions=[RuleCondition(field="description", op="contains", value="Bistro")],
            actions=[
                RuleAction(op="set_payee", value=str(rule_payee_id)),
                RuleAction(op="set_category", value=str(cat_food_id)),
            ],
            apply_to_existing=False,
        ),
    )
    await session.commit()

    # Pending hold has NO provider payee text; rule assigns rule_payee_id + cat_food_id.
    first = payload_data(
        transactions=[
            {
                "external_id": "same-id-cleared",
                "description": "Bistro Auth",
                "amount": "22.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            }
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (hold,) = await _rows(session, Transaction, account_id=account_id)
    assert hold.payee is None
    assert hold.payee_id == rule_payee_id

    # User clears payee_id (stamps USER_CLEARED_PAYEE_KEY) and clears category to verify non-payee rule still runs.
    await transaction_service.update_transaction(
        session,
        hold.id,
        ws_id,
        test_user.id,
        TransactionUpdate(payee_id=None, category_id=None),
    )

    # Posted entry arrives under the SAME external_id with the FIRST provider payee text.
    second = payload_data(
        transactions=[
            {
                "external_id": "same-id-cleared",
                "description": "Bistro Final #42",
                "payee": "Corner Bistro",
                "amount": "22.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)

    (after,) = await _rows(session, Transaction, account_id=account_id)
    assert after.status == "posted"
    assert after.payee == "Corner Bistro"
    assert after.payee_id is None
    assert after.category_id == cat_food_id


@pytest.mark.asyncio
async def test_invoice_allocations_capped_and_reconciled_on_hold_merge_and_settlement(
    session: AsyncSession, bank_connection, test_user
):
    """Moved and settled `InvoiceAllocation` rows must stay within `abs(tx.amount)`
    and match `tx.currency`, keeping `allocated_total(invoice)` and `derive_state`
    accurate when a hold settles lower or in another currency."""
    from datetime import timedelta

    from app.core.app_clock import app_today
    from app.models.invoice import Invoice, InvoiceAllocation
    from app.services import invoice_service

    ws_id = bank_connection.workspace_id
    today = app_today()
    due = today + timedelta(days=30)

    first = payload_data(
        transactions=[
            {
                "external_id": "inv-merge-hold",
                "description": "Client Payment Merge",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "inv-settle-hold",
                "description": "Client Payment Settle",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "inv-fx-hold",
                "description": "Client Payment FX",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    merge_hold_id = by_ext["inv-merge-hold"].id
    settle_hold_id = by_ext["inv-settle-hold"].id
    fx_hold_id = by_ext["inv-fx-hold"].id

    inv_merge = Invoice(
        workspace_id=ws_id,
        user_id=test_user.id,
        status="open",
        direction="receivable",
        origin="local",
        number=101,
        series="A",
        issue_date=today,
        due_date=due,
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    inv_settle = Invoice(
        workspace_id=ws_id,
        user_id=test_user.id,
        status="open",
        direction="receivable",
        origin="local",
        number=102,
        series="A",
        issue_date=today,
        due_date=due,
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    inv_fx = Invoice(
        workspace_id=ws_id,
        user_id=test_user.id,
        status="open",
        direction="receivable",
        origin="local",
        number=103,
        series="A",
        issue_date=today,
        due_date=due,
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    session.add_all([inv_merge, inv_settle, inv_fx])
    await session.flush()
    inv_merge_id, inv_settle_id, inv_fx_id = inv_merge.id, inv_settle.id, inv_fx.id

    await invoice_service.allocate(session, inv_merge, merge_hold_id, Decimal("100.00"))
    await invoice_service.allocate(session, inv_settle, settle_hold_id, Decimal("100.00"))
    await invoice_service.allocate(session, inv_fx, fx_hold_id, Decimal("100.00"))
    await session.commit()

    # Sync 2: settle `inv-settle-hold` in place at $60; land unlinked $60 USD
    # posted twin for `inv-merge-hold` and $100 EUR posted twin for `inv-fx-hold`.
    second = payload_data(
        transactions=[
            {
                "external_id": "inv-settle-posted",
                "replaces_external_id": "inv-settle-hold",
                "description": "Client Payment Settle",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "inv-merge-posted",
                "description": "Client Payment Merge",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "inv-fx-posted",
                "description": "Client Payment FX",
                "amount": "100.00",
                "currency": "EUR",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = ["inv-settle-hold"]
    await _pipeline(session, bank_connection, second, test_user)

    # Mark both posted twins with user notes so Sync 3 takes the dual-edited
    # merge path (`_merge_named_hold_into_posted` -> `_transfer_hold_links`).
    mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    merge_posted_id = mid["inv-merge-posted"].id
    fx_posted_id = mid["inv-fx-posted"].id
    mid["inv-merge-posted"].notes = "Posted note merge"
    mid["inv-fx-posted"].notes = "Posted note fx"
    await session.commit()

    third = payload_data(
        transactions=[
            {
                "external_id": "inv-merge-posted",
                "replaces_external_id": "inv-merge-hold",
                "description": "Client Payment Merge",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "inv-fx-posted",
                "replaces_external_id": "inv-fx-hold",
                "description": "Client Payment FX",
                "amount": "100.00",
                "currency": "EUR",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["inv-merge-hold", "inv-fx-hold"]
    await _pipeline(session, bank_connection, third, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert "inv-merge-hold" not in after
    assert "inv-settle-hold" not in after
    assert "inv-fx-hold" not in after

    # Merge path: $100 hold allocation moved to $60 posted twin and capped to $60.00.
    merge_allocs = await _rows(session, InvoiceAllocation, transaction_id=merge_posted_id)
    assert [(a.invoice_id, a.amount) for a in merge_allocs] == [(inv_merge_id, Decimal("60.00"))]
    inv_merge_reloaded = await session.get(Invoice, inv_merge_id)
    assert inv_merge_reloaded is not None
    await session.refresh(inv_merge_reloaded, ["allocations", "deductions", "installments"])
    assert invoice_service.allocated_total(inv_merge_reloaded) == Decimal("60.00")
    assert invoice_service.balance(inv_merge_reloaded) == Decimal("40.00")
    assert invoice_service.derive_state(inv_merge_reloaded, today=today) == "partial"

    # In-place settlement path: $100 -> $60 caps allocation to $60.00.
    settle_allocs = await _rows(session, InvoiceAllocation, transaction_id=settle_hold_id)
    assert [(a.invoice_id, a.amount) for a in settle_allocs] == [(inv_settle_id, Decimal("60.00"))]
    inv_settle_reloaded = await session.get(Invoice, inv_settle_id)
    assert inv_settle_reloaded is not None
    await session.refresh(inv_settle_reloaded, ["allocations", "deductions", "installments"])
    assert invoice_service.allocated_total(inv_settle_reloaded) == Decimal("60.00")
    assert invoice_service.derive_state(inv_settle_reloaded, today=today) == "partial"

    # Currency-mismatch merge path: USD invoice allocation dropped cleanly.
    assert await _rows(session, InvoiceAllocation, transaction_id=fx_posted_id) == []
    inv_fx_reloaded = await session.get(Invoice, inv_fx_id)
    assert inv_fx_reloaded is not None
    await session.refresh(inv_fx_reloaded, ["allocations", "deductions", "installments"])
    assert invoice_service.allocated_total(inv_fx_reloaded) == Decimal("0.00")
    assert invoice_service.derive_state(inv_fx_reloaded, today=today) == "open"


@pytest.mark.asyncio
async def test_merge_named_hold_preserves_user_edited_type_across_different_amount(
    session: AsyncSession, bank_connection, test_user
):
    """When a user flips a pending hold's `type` (`debit` -> `credit`), merging
    that hold into an untouched-direction posted twin with a different settled
    amount preserves the user-edited `type`, unlinks any now-same-direction
    transfer pair on the posted twin, and respects an explicit user edit on the
    posted twin's own `type`."""
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    ws_id = bank_connection.workspace_id
    first = payload_data(
        transactions=[
            {
                "external_id": "type-merge-hold",
                "description": "Type Flip Cafe",
                "amount": "20.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "type-guard-hold",
                "description": "Type Guard Shop",
                "amount": "30.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    merge_hold_id = by_ext["type-merge-hold"].id
    guard_hold_id = by_ext["type-guard-hold"].id

    # User flips both holds from debit -> credit.
    await transaction_service.update_transaction(
        session, merge_hold_id, ws_id, test_user.id, TransactionUpdate(type="credit")
    )
    await transaction_service.update_transaction(
        session, guard_hold_id, ws_id, test_user.id, TransactionUpdate(type="credit")
    )

    # Sync 2: unlinked posted twins land with different settled amounts.
    second = payload_data(
        transactions=[
            {
                "external_id": "type-merge-posted",
                "description": "Type Flip Cafe",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "type-guard-posted",
                "description": "Type Guard Shop",
                "amount": "35.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)

    mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    merge_posted = mid["type-merge-posted"]
    guard_posted = mid["type-guard-posted"]
    merge_posted_id, guard_posted_id = merge_posted.id, guard_posted.id

    # Protect `type-merge-posted` with a note + transfer pair to a credit leg
    # (without editing its type); explicitly edit `type-guard-posted`'s type to
    # `debit` (flipping away from provider's `credit`).
    pair_id = uuid.uuid4()
    other_acct = Account(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="Other Checking",
        type="checking",
        currency="USD",
        balance=Decimal("0.00"),
    )
    session.add(other_acct)
    await session.flush()
    partner_tx = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=other_acct.id,
        description="Transfer Partner",
        amount=Decimal("24.00"),
        currency="USD",
        date=date(2026, 11, 16),
        type="credit",
        status="posted",
        source="manual",
        transfer_pair_id=pair_id,
    )
    session.add(partner_tx)
    merge_posted.transfer_pair_id = pair_id
    await session.flush()
    partner_tx_id = partner_tx.id
    await session.commit()

    await transaction_service.update_transaction(
        session, merge_posted_id, ws_id, test_user.id, TransactionUpdate(notes="Posted note")
    )
    await transaction_service.update_transaction(
        session, guard_posted_id, ws_id, test_user.id, TransactionUpdate(type="debit")
    )

    # Sync 3: late-link both holds onto their posted twins.
    third = payload_data(
        transactions=[
            {
                "external_id": "type-merge-posted",
                "replaces_external_id": "type-merge-hold",
                "description": "Type Flip Cafe",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "type-guard-posted",
                "replaces_external_id": "type-guard-hold",
                "description": "Type Guard Shop",
                "amount": "35.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["type-merge-hold", "type-guard-hold"]
    await _pipeline(session, bank_connection, third, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert "type-merge-hold" not in after
    assert "type-guard-hold" not in after
    assert after["type-merge-posted"].amount == Decimal("24.00")
    assert after["type-merge-posted"].notes == "Posted note"
    assert after["type-merge-posted"].type == "credit"
    assert after["type-merge-posted"].transfer_pair_id is None
    partner_after = await session.get(Transaction, partner_tx_id)
    assert partner_after is not None and partner_after.transfer_pair_id is None
    # User explicitly edited `type-guard-posted` to `debit`; hold's edit must not overwrite it.
    assert after["type-guard-posted"].type == "debit"

    # Sync 4: subsequent provider update with `debit` still preserves user's `credit`.
    fourth = payload_data(
        transactions=[
            {
                "external_id": "type-merge-posted",
                "description": "Type Flip Cafe",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    fourth["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, fourth, test_user)
    final = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert final["type-merge-posted"].type == "credit"


@pytest.mark.asyncio
async def test_merge_hold_drops_invalid_same_direction_reimbursement_before_capping_existing(
    session: AsyncSession, bank_connection, test_user
):
    """When a merged hold carries a reimbursement allocation that would be
    same-direction on the posted row, that invalid allocation must be removed
    BEFORE counterpart capping so existing valid allocations on the posted row
    keep their full amount (not scaled down and then left permanently short)."""
    from app.models.reimbursement_allocation import ReimbursementAllocation
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    ws_id = bank_connection.workspace_id
    first = payload_data(
        transactions=[
            {
                "external_id": "reimb-dir-hold",
                "description": "Flipped Refund Hold",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            }
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    (hold_tx,) = await _rows(session, Transaction, account_id=account_id)
    hold_id = hold_tx.id
    hold_tx.notes = "Hold note"

    anchor_for_hold = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Credit Anchor For Hold",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 13),
        type="credit",
        status="posted",
        source="manual",
    )
    anchor_for_posted = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Debit Anchor For Posted",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 13),
        type="debit",
        status="posted",
        source="manual",
    )
    session.add_all([anchor_for_hold, anchor_for_posted])
    await session.flush()
    anchor_for_hold_id = anchor_for_hold.id
    anchor_for_posted_id = anchor_for_posted.id

    await reimbursement_service.replace_allocations(
        session,
        anchor_for_hold,
        [ReimbursementAllocationInput(counterpart_id=hold_id, amount=Decimal("60.00"))],
    )
    await session.commit()

    # Sync 2: unlinked posted $60 credit twin lands, and user links it to
    # `anchor_for_posted` (debit) for the full $60.00.
    second = payload_data(
        transactions=[
            {
                "external_id": "reimb-dir-posted",
                "description": "Flipped Refund Posted",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    posted_id = mid["reimb-dir-posted"].id
    anchor_for_posted_reloaded = await session.get(Transaction, anchor_for_posted_id)
    assert anchor_for_posted_reloaded is not None
    await reimbursement_service.replace_allocations(
        session,
        anchor_for_posted_reloaded,
        [ReimbursementAllocationInput(counterpart_id=posted_id, amount=Decimal("60.00"))],
    )
    await session.commit()

    # Sync 3: late-link `reimb-dir-posted` to `reimb-dir-hold`.
    third = payload_data(
        transactions=[
            {
                "external_id": "reimb-dir-posted",
                "replaces_external_id": "reimb-dir-hold",
                "description": "Flipped Refund Posted",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["reimb-dir-hold"]
    await _pipeline(session, bank_connection, third, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert "reimb-dir-hold" not in after
    assert "reimb-dir-posted" in after
    posted_allocs = await _rows(session, ReimbursementAllocation, counterpart_id=posted_id)
    assert [(a.anchor_id, a.amount) for a in posted_allocs] == [
        (anchor_for_posted_id, Decimal("60.00"))
    ]
    assert await _rows(session, ReimbursementAllocation, anchor_id=anchor_for_hold_id) == []

    # Direct standalone `transfer_allocations` (default `defer_cap=False`)
    # enforces the exact same ordering: drop invalid same-direction links first.
    direct_src = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Direct Src Debit",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 17),
        type="debit",
        status="pending",
        source="sync",
    )
    direct_dst = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Direct Dst Credit",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 17),
        type="credit",
        status="posted",
        source="sync",
    )
    direct_anchor_valid = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Direct Valid Debit Anchor",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 17),
        type="debit",
        status="posted",
        source="manual",
    )
    direct_anchor_invalid = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Direct Invalid Credit Anchor",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 17),
        type="credit",
        status="posted",
        source="manual",
    )
    session.add_all([direct_src, direct_dst, direct_anchor_valid, direct_anchor_invalid])
    await session.flush()
    direct_dst_id = direct_dst.id
    direct_anchor_valid_id = direct_anchor_valid.id
    direct_anchor_invalid_id = direct_anchor_invalid.id

    await reimbursement_service.replace_allocations(
        session,
        direct_anchor_valid,
        [ReimbursementAllocationInput(counterpart_id=direct_dst.id, amount=Decimal("60.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        direct_anchor_invalid,
        [ReimbursementAllocationInput(counterpart_id=direct_src.id, amount=Decimal("60.00"))],
    )
    await reimbursement_service.transfer_allocations(session, direct_src, direct_dst)
    direct_allocs = await _rows(session, ReimbursementAllocation, counterpart_id=direct_dst_id)
    assert [(a.anchor_id, a.amount) for a in direct_allocs] == [
        (direct_anchor_valid_id, Decimal("60.00"))
    ]
    assert (
        await _rows(session, ReimbursementAllocation, anchor_id=direct_anchor_invalid_id) == []
    )


@pytest.mark.asyncio
async def test_merged_direction_override_survives_provider_convergence_and_reversion(
    session: AsyncSession, bank_connection, test_user
):
    """After a hold's user-edited `credit` merges onto a posted `debit`, a later
    provider sync reporting `credit` (causing `SYNCED_TEXT` to match) followed
    by another sync reporting `debit` must STILL preserve the user's `credit`,
    while an untouched-direction row with a non-direction user edit (e.g. note)
    continues to accept provider direction corrections (`r4793651310`)."""
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    ws_id = bank_connection.workspace_id
    first = payload_data(
        transactions=[
            {
                "external_id": "dir-override-hold",
                "description": "Override Diner",
                "amount": "20.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "dir-no-override-posted",
                "description": "No Override Diner",
                "amount": "25.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    hold_id = by_ext["dir-override-hold"].id
    no_override_id = by_ext["dir-no-override-posted"].id

    # User flips hold `debit -> credit`, and edits ONLY notes on `dir-no-override-posted`.
    await transaction_service.update_transaction(
        session, hold_id, ws_id, test_user.id, TransactionUpdate(type="credit")
    )
    await transaction_service.update_transaction(
        session, no_override_id, ws_id, test_user.id, TransactionUpdate(notes="Just a note")
    )

    # Sync 2: unlinked posted `debit` twin lands for the hold.
    second = payload_data(
        transactions=[
            {
                "external_id": "dir-override-posted",
                "description": "Override Diner",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    posted_id = mid["dir-override-posted"].id
    # Protect posted twin with a note so Sync 3 takes the dual-edited merge path.
    await transaction_service.update_transaction(
        session, posted_id, ws_id, test_user.id, TransactionUpdate(notes="Posted note")
    )

    # Sync 3: late-link hold into posted twin -> posted inherits `credit` + `"type"` override.
    third = payload_data(
        transactions=[
            {
                "external_id": "dir-override-posted",
                "replaces_external_id": "dir-override-hold",
                "description": "Override Diner",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["dir-override-hold"]
    await _pipeline(session, bank_connection, third, test_user)
    after_merge = {
        r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)
    }
    assert after_merge["dir-override-posted"].type == "credit"

    # Sync 4: provider temporarily reports `credit` on BOTH rows (`SYNCED_TEXT` converges!).
    fourth = payload_data(
        transactions=[
            {
                "external_id": "dir-override-posted",
                "description": "Override Diner",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "dir-no-override-posted",
                "description": "No Override Diner",
                "amount": "25.00",
                "date": "2026-11-14",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    fourth["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, fourth, test_user)
    after_converge = {
        r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)
    }
    assert after_converge["dir-override-posted"].type == "credit"
    # Row with NO direction override accepts provider direction correction `debit -> credit`.
    assert after_converge["dir-no-override-posted"].type == "credit"

    # Sync 5: provider reverts BOTH rows back to `debit`.
    fifth = payload_data(
        transactions=[
            {
                "external_id": "dir-override-posted",
                "description": "Override Diner",
                "amount": "24.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "dir-no-override-posted",
                "description": "No Override Diner",
                "amount": "25.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    fifth["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, fifth, test_user)
    final = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert final["dir-override-posted"].type == "credit"
    assert final["dir-override-posted"].amount == Decimal("24.00")
    assert final["dir-no-override-posted"].type == "debit"

    # Sync 6: provider corrects the amount to $30.00 debit. Because the user
    # only overrode direction (not amount), `dir-override-posted` keeps its
    # `credit` direction AND accepts the $30.00 provider correction. A row
    # whose stored amount differs from the previous provider amount preserves
    # both its direction override and its custom amount.
    await transaction_service.update_transaction(
        session,
        final["dir-no-override-posted"].id,
        ws_id,
        test_user.id,
        TransactionUpdate(type="credit"),
    )
    edited_row = await session.get(Transaction, final["dir-no-override-posted"].id)
    assert edited_row is not None
    edited_row.amount = Decimal("22.00")
    await session.commit()
    sixth = payload_data(
        transactions=[
            {
                "external_id": "dir-override-posted",
                "description": "Override Diner",
                "amount": "30.00",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "dir-no-override-posted",
                "description": "No Override Diner",
                "amount": "30.00",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    sixth["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, sixth, test_user)
    corrected = {
        r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)
    }
    assert corrected["dir-override-posted"].type == "credit"
    assert corrected["dir-override-posted"].amount == Decimal("30.00")
    assert corrected["dir-no-override-posted"].type == "credit"
    assert corrected["dir-no-override-posted"].amount == Decimal("22.00")


@pytest.mark.asyncio
async def test_blocked_reimbursement_move_retried_after_post_loop_direction_cleanup(
    session: AsyncSession, bank_connection, test_user
):
    """Exact `r4793651321` scenario: credit hold `H` reimburses debit `A` (`A -> H`),
    posted credit `P` anchors `P -> B` (`B` debit), and ONE sync both merges `H`
    into `P` and flips `B` from `debit` to `credit`. Post-loop cleanup must
    unlink `P -> B`, retry moving `A -> H` onto `P`, retire `H`, and then cap
    `A -> P` against `abs(P.amount)`."""
    from app.models.reimbursement_allocation import ReimbursementAllocation
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    ws_id = bank_connection.workspace_id
    # Sync 1: credit hold `H` ($100) and debit pending `B` ($50).
    first = payload_data(
        transactions=[
            {
                "external_id": "retry-hold-H",
                "description": "Refund H",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "retry-B",
                "description": "Counterpart B",
                "amount": "50.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "debit",
                "status": "pending",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id

    # Manual debit anchor `A` ($100).
    anchor_A = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=account_id,
        description="Debit Anchor A",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 13),
        type="debit",
        status="posted",
        source="manual",
    )
    session.add(anchor_A)
    await session.flush()
    anchor_A_id = anchor_A.id

    by_ext = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    hold_H_id = by_ext["retry-hold-H"].id
    tx_B_id = by_ext["retry-B"].id
    # Link `A -> H` ($100) and add a user note on `H`.
    by_ext["retry-hold-H"].notes = "Hold H note"
    await reimbursement_service.replace_allocations(
        session,
        anchor_A,
        [ReimbursementAllocationInput(counterpart_id=hold_H_id, amount=Decimal("100.00"))],
    )
    await session.commit()

    # Sync 2: unlinked posted credit `P` ($60, lower than hold's $100 to verify
    # post-retry capping too!) lands; user links `P -> B` ($50).
    second = payload_data(
        transactions=[
            {
                "external_id": "retry-posted-P",
                "description": "Refund H",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            }
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, second, test_user)
    mid = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    posted_P = mid["retry-posted-P"]
    posted_P_id = posted_P.id
    await reimbursement_service.replace_allocations(
        session,
        posted_P,
        [ReimbursementAllocationInput(counterpart_id=tx_B_id, amount=Decimal("50.00"))],
    )
    await session.commit()

    # Sync 3: in ONE sync, merge `H` into `P` AND flip `B` from `debit` -> `credit`.
    # `P` comes BEFORE `B` so `P -> B` is definitely still blocking during `H -> P`.
    third = payload_data(
        transactions=[
            {
                "external_id": "retry-posted-P",
                "replaces_external_id": "retry-hold-H",
                "description": "Refund H",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "retry-B",
                "description": "Counterpart B",
                "amount": "50.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    third["accounts"][0]["removed_transaction_ids"] = ["retry-hold-H"]
    await _pipeline(session, bank_connection, third, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    # `H` was cleanly retired once `A -> H` retried onto `P`.
    assert "retry-hold-H" not in after
    assert "retry-posted-P" in after
    assert after["retry-B"].type == "credit"
    # Invalid `P -> B` was unlinked.
    assert await _rows(session, ReimbursementAllocation, anchor_id=posted_P_id) == []
    assert await _rows(session, ReimbursementAllocation, counterpart_id=tx_B_id) == []
    # `A -> H` moved onto `P` and was capped from $100.00 down to `abs(P.amount)` = $60.00.
    p_allocs = await _rows(session, ReimbursementAllocation, counterpart_id=posted_P_id)
    assert [(a.anchor_id, a.amount) for a in p_allocs] == [(anchor_A_id, Decimal("60.00"))]
    assert await _rows(session, ReimbursementAllocation, counterpart_id=hold_H_id) == []


@pytest.mark.asyncio
async def test_invoice_allocation_for_update_targets_only_invoice_allocations_on_postgres_dialect(
    session: AsyncSession, bank_connection, test_user
):
    """Sanity-check compiled PostgreSQL SQL for `invoice_service.reconcile_transaction_allocations`
    and `transfer_allocations` uses `FOR UPDATE OF invoice_allocations` (never bare
    `FOR UPDATE` over the `LEFT OUTER JOIN` on `InvoiceAllocation.transaction`)."""
    from datetime import timedelta

    from sqlalchemy.dialects import postgresql

    from app.core.app_clock import app_today
    from app.models.invoice import Invoice
    from app.services import invoice_service

    ws_id = bank_connection.workspace_id
    today = app_today()
    acct = Account(
        user_id=test_user.id,
        workspace_id=ws_id,
        name="PG Lock Check",
        type="checking",
        currency="USD",
        balance=Decimal("0.00"),
    )
    session.add(acct)
    await session.flush()
    src = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=acct.id,
        description="Src",
        amount=Decimal("100.00"),
        currency="USD",
        date=today,
        effective_date=today,
        type="credit",
        status="pending",
        source="sync",
    )
    dst = Transaction(
        user_id=test_user.id,
        workspace_id=ws_id,
        account_id=acct.id,
        description="Dst",
        amount=Decimal("60.00"),
        currency="USD",
        date=today,
        effective_date=today,
        type="credit",
        status="posted",
        source="sync",
    )
    inv = Invoice(
        workspace_id=ws_id,
        user_id=test_user.id,
        status="open",
        direction="receivable",
        origin="local",
        number=901,
        series="PG",
        issue_date=today,
        due_date=today + timedelta(days=30),
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    session.add_all([src, dst, inv])
    await session.flush()
    await invoice_service.allocate(session, inv, src.id, Decimal("100.00"))

    compiled_sql: list[str] = []
    real_execute = session.execute

    async def capture(statement, *args, **kwargs):
        if hasattr(statement, "compile"):
            compiled_sql.append(
                str(statement.compile(dialect=postgresql.dialect())).strip()
            )
        return await real_execute(statement, *args, **kwargs)

    with patch.object(session, "execute", side_effect=capture):
        await invoice_service.transfer_allocations(session, src, dst)

    for_update_queries = [sql for sql in compiled_sql if "FOR UPDATE" in sql]
    assert len(for_update_queries) >= 2, compiled_sql
    assert all(
        "FOR UPDATE OF invoice_allocations" in sql for sql in for_update_queries
    ), for_update_queries


@pytest.mark.asyncio
async def test_deferred_reimbursement_preserved_when_anchor_and_target_counterpart_both_reverse(
    session: AsyncSession, bank_connection, test_user
):
    """Debit A -> credit hold H and debit posting P -> credit B: when one sync
    merges H into P and reverses BOTH A (debit -> credit) and B (credit -> debit),
    first-pass direction cleanup drops P -> B while sparing deferred source H so
    retry validates credit A against debit P, moves A -> P, caps it to P's amount,
    and retires H. If B does NOT reverse (P -> B stays valid), the role guard
    keeps P -> B intact and post-retry cleanup unlinks same-direction A -> H."""
    from app.models.reimbursement_allocation import ReimbursementAllocation
    from app.schemas.reimbursement import ReimbursementAllocationInput
    from app.services import reimbursement_service

    # --- Case 1: Both A and B reverse -> A -> P is preserved and capped to $60 ---
    first = payload_data(
        transactions=[
            {
                "external_id": "both-rev-A",
                "description": "Anchor A",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-13",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "both-rev-H",
                "description": "Hold H",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "both-rev-B",
                "description": "Counterpart B",
                "amount": "50.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "both-rev-P",
                "description": "Hold H",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    first["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, first, test_user)
    (account,) = await _rows(session, Account, connection_id=bank_connection.id)
    account_id = account.id
    rows = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    tx_A, tx_H, tx_P, tx_B = (
        rows["both-rev-A"],
        rows["both-rev-H"],
        rows["both-rev-P"],
        rows["both-rev-B"],
    )
    tx_A_id, tx_H_id, tx_P_id, tx_B_id = tx_A.id, tx_H.id, tx_P.id, tx_B.id
    await reimbursement_service.replace_allocations(
        session,
        tx_A,
        [ReimbursementAllocationInput(counterpart_id=tx_H_id, amount=Decimal("100.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        tx_P,
        [ReimbursementAllocationInput(counterpart_id=tx_B_id, amount=Decimal("50.00"))],
    )
    await session.commit()

    second = payload_data(
        transactions=[
            {
                "external_id": "both-rev-P",
                "replaces_external_id": "both-rev-H",
                "description": "Hold H",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "both-rev-A",
                "description": "Anchor A",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-13",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "both-rev-B",
                "description": "Counterpart B",
                "amount": "50.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    second["accounts"][0]["incremental"] = True
    second["accounts"][0]["removed_transaction_ids"] = ["both-rev-H"]
    await _pipeline(session, bank_connection, second, test_user)

    after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    assert "both-rev-H" not in after
    assert after["both-rev-A"].type == "credit"
    assert after["both-rev-P"].type == "debit"
    assert after["both-rev-B"].type == "debit"
    assert await _rows(session, ReimbursementAllocation, anchor_id=tx_P_id) == []
    assert await _rows(session, ReimbursementAllocation, counterpart_id=tx_B_id) == []
    p_allocs = await _rows(session, ReimbursementAllocation, counterpart_id=tx_P_id)
    assert [(a.anchor_id, a.amount) for a in p_allocs] == [(tx_A_id, Decimal("60.00"))]
    assert await _rows(session, ReimbursementAllocation, counterpart_id=tx_H_id) == []

    # --- Case 2: Only A reverses while P -> B stays valid -> role guard holds ---
    third = payload_data(
        transactions=[
            {
                "external_id": "guard-A",
                "description": "Guard A",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-13",
                "type": "debit",
                "status": "pending",
            },
            {
                "external_id": "guard-H",
                "description": "Guard H",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "pending",
            },
            {
                "external_id": "guard-B",
                "description": "Guard B",
                "amount": "50.00",
                "currency": "USD",
                "date": "2026-11-14",
                "type": "credit",
                "status": "posted",
            },
            {
                "external_id": "guard-P",
                "description": "Guard H",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    third["accounts"][0]["incremental"] = True
    await _pipeline(session, bank_connection, third, test_user)
    g_rows = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    gA, gH, gP, gB = (
        g_rows["guard-A"],
        g_rows["guard-H"],
        g_rows["guard-P"],
        g_rows["guard-B"],
    )
    gA_id, gH_id, gP_id, gB_id = gA.id, gH.id, gP.id, gB.id
    await reimbursement_service.replace_allocations(
        session,
        gA,
        [ReimbursementAllocationInput(counterpart_id=gH_id, amount=Decimal("100.00"))],
    )
    await reimbursement_service.replace_allocations(
        session,
        gP,
        [ReimbursementAllocationInput(counterpart_id=gB_id, amount=Decimal("50.00"))],
    )
    await session.commit()

    fourth = payload_data(
        transactions=[
            {
                "external_id": "guard-P",
                "replaces_external_id": "guard-H",
                "description": "Guard H",
                "amount": "60.00",
                "currency": "USD",
                "date": "2026-11-16",
                "type": "debit",
                "status": "posted",
            },
            {
                "external_id": "guard-A",
                "description": "Guard A",
                "amount": "100.00",
                "currency": "USD",
                "date": "2026-11-13",
                "type": "credit",
                "status": "posted",
            },
        ],
        holdings=None,
    )
    fourth["accounts"][0]["incremental"] = True
    fourth["accounts"][0]["removed_transaction_ids"] = ["guard-H"]
    await _pipeline(session, bank_connection, fourth, test_user)

    g_after = {r.external_id: r for r in await _rows(session, Transaction, account_id=account_id)}
    # P -> B stayed valid, so role guard kept it intact and blocked A -> P.
    gp_anchor_allocs = await _rows(session, ReimbursementAllocation, anchor_id=gP_id)
    assert [(a.counterpart_id, a.amount) for a in gp_anchor_allocs] == [(gB_id, Decimal("50.00"))]
    assert await _rows(session, ReimbursementAllocation, counterpart_id=gP_id) == []
    # Same-direction A (credit) -> H (credit) was unlinked and empty ignored H retired.
    assert await _rows(session, ReimbursementAllocation, anchor_id=gA_id) == []
    assert await _rows(session, ReimbursementAllocation, counterpart_id=gH_id) == []
    assert "guard-H" not in g_after


@pytest.mark.asyncio
async def test_closed_incremental_account_replays_skipped_deltas_on_reopen(
    session: AsyncSession, ids, catalog, plugin_runner
):
    """Skipping incremental deltas on a closed account leaves the closed account
    untouched and lets open accounts advance the Item cursor; reopening replays
    from the earliest pre-skip cursor so missed deltas land without duplicating
    open-account rows."""
    from app.plugins.provider import (
        CLOSED_ACCOUNT_REPLAY_STATES_KEY,
        PENDING_REPLAY_STATE_KEY,
    )

    incremental_source = '''
class Plugin:
    def sync(self, params, context):
        cursor = params["state"].get("cursor")
        seen = list(params["state"].get("seen", []))
        seen.append(cursor)
        # Incremental delta stream keyed by cursor:
        # None -> c1: initial seed for both accounts
        # c1   -> c2: delta 2 for both open and closed accounts
        # c2   -> c3: delta 3 for both open and closed accounts
        # When replaying from c1 while stream head is c3, return both c1->c2 and c2->c3.
        head = context.config.get("account") or "c1"
        steps = ["c1", "c2", "c3"]
        start_idx = 0 if cursor is None else steps.index(cursor) + 1
        end_idx = steps.index(head) + 1
        open_txns = []
        closed_txns = []
        for step in steps[start_idx:end_idx]:
            if step == "c1":
                open_txns.append({"external_id": "open-1", "description": "Open 1", "amount": "10.00", "date": "2026-11-10", "type": "debit"})
                closed_txns.append({"external_id": "closed-1", "description": "Closed 1", "amount": "20.00", "date": "2026-11-10", "type": "debit"})
            elif step == "c2":
                open_txns.append({"external_id": "open-2", "description": "Open 2", "amount": "15.00", "date": "2026-11-12", "type": "debit"})
                closed_txns.append({"external_id": "closed-2", "description": "Closed 2", "amount": "25.00", "date": "2026-11-12", "type": "debit"})
            elif step == "c3":
                open_txns.append({"external_id": "open-3", "description": "Open 3", "amount": "18.00", "date": "2026-11-14", "type": "debit"})
                closed_txns.append({"external_id": "closed-3", "description": "Closed 3", "amount": "28.00", "date": "2026-11-14", "type": "debit"})
        return {
            "state": {"cursor": head, "seen": seen},
            "data": {
                "contract": 1,
                "accounts": [
                    {
                        "external_id": "acc-open",
                        "name": "Open Checking",
                        "type": "checking",
                        "balance": "100.00",
                        "currency": "USD",
                        "incremental": True,
                        "transactions": open_txns,
                    },
                    {
                        "external_id": "acc-closed",
                        "name": "Closed Checking",
                        "type": "checking",
                        "balance": "200.00",
                        "currency": "USD",
                        "incremental": True,
                        "transactions": closed_txns,
                    },
                ],
            },
        }

plugin = Plugin()
'''
    catalog.manifests[V1] = _provider_manifest()
    catalog.archives[V1] = _tarball(incremental_source)
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id, api_key="sk_live_1", account="c1")

    # Sync 1 (cursor None -> c1): both accounts created with their initial transaction.
    await connections.sync(session, connection)
    assert connection.state["cursor"] == "c1"
    bank = await _bank(session, connection)
    by_acc = {a.external_id: a for a in await _rows(session, Account, connection_id=bank.id)}
    open_acc_id = by_acc["acc-open"].id
    closed_acc_id = by_acc["acc-closed"].id
    assert {t.external_id for t in await _rows(session, Transaction, account_id=open_acc_id)} == {"open-1"}
    assert {t.external_id for t in await _rows(session, Transaction, account_id=closed_acc_id)} == {"closed-1"}

    # Close `acc-closed`.
    closed_acc = await account_service.close_account(session, closed_acc_id, workspace_id)
    assert closed_acc is not None and closed_acc.is_closed is True

    # Sync 2 (c1 -> c2): open account receives `open-2`, closed account stays untouched,
    # cursor advances to `c2`, and `c1` is saved as the pre-skip replay checkpoint.
    connection.config = {"account": "c2"}
    await session.commit()
    await connections.sync(session, connection)
    assert connection.state["cursor"] == "c2"
    assert {t.external_id for t in await _rows(session, Transaction, account_id=open_acc_id)} == {"open-1", "open-2"}
    assert {t.external_id for t in await _rows(session, Transaction, account_id=closed_acc_id)} == {"closed-1"}
    bank = await _bank(session, connection)
    assert bank.settings is not None
    replay_states = bank.settings[CLOSED_ACCOUNT_REPLAY_STATES_KEY]
    assert replay_states["acc-closed"]["state"]["cursor"] == "c1"

    # Sync 3 (c2 -> c3): open account receives `open-3`, closed account still untouched,
    # and the earliest pre-skip checkpoint (`c1`, NOT `c2`) is preserved.
    connection.config = {"account": "c3"}
    await session.commit()
    await connections.sync(session, connection)
    assert connection.state["cursor"] == "c3"
    assert {t.external_id for t in await _rows(session, Transaction, account_id=open_acc_id)} == {
        "open-1",
        "open-2",
        "open-3",
    }
    assert {t.external_id for t in await _rows(session, Transaction, account_id=closed_acc_id)} == {"closed-1"}
    bank = await _bank(session, connection)
    assert bank.settings is not None
    assert bank.settings[CLOSED_ACCOUNT_REPLAY_STATES_KEY]["acc-closed"]["state"]["cursor"] == "c1"

    # Reopen `acc-closed`: queues pending replay from `c1`.
    reopened = await account_service.reopen_account(session, closed_acc_id, workspace_id)
    assert reopened is not None and reopened.is_closed is False
    bank = await _bank(session, connection)
    assert bank.settings is not None
    assert CLOSED_ACCOUNT_REPLAY_STATES_KEY not in bank.settings
    assert bank.settings[PENDING_REPLAY_STATE_KEY]["state"]["cursor"] == "c1"

    # Sync 4: starts from queued replay state `c1`, replays `closed-2` and `closed-3`,
    # does not duplicate `open-1..3`, advances back to `c3`, and clears pending replay.
    await connections.sync(session, connection)
    assert connection.state["cursor"] == "c3"
    assert connection.state["seen"][-1] == "c1"
    open_rows = await _rows(session, Transaction, account_id=open_acc_id)
    closed_rows = await _rows(session, Transaction, account_id=closed_acc_id)
    assert sorted(t.external_id for t in open_rows) == ["open-1", "open-2", "open-3"]
    assert sorted(t.external_id for t in closed_rows) == ["closed-1", "closed-2", "closed-3"]
    bank = await _bank(session, connection)
    assert PENDING_REPLAY_STATE_KEY not in (bank.settings or {})
    assert CLOSED_ACCOUNT_REPLAY_STATES_KEY not in (bank.settings or {})
