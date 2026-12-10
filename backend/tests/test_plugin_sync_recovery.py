"""What a plugin's bank keeps when the provider's answer is partial, an account
changes id, someone signs in again, or a removal races with an uninstall."""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_store
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.plugin_connection import PluginConnection
from app.models.transaction import Transaction
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, runner, service, vault
from app.plugins.contract import parse_payload
from app.plugins.provider import (
    CLOSED_ACCOUNT_REPLAY_STATES_KEY,
    PluginPayloadProvider,
    provider_name,
)
from app.services import connection_service, oauth_state
from tests.test_plugin_sync_invariants import (
    _load_plaid_module,
    _make_plugin_bank,
    _provider,
)

pytestmark = pytest.mark.asyncio

PLUGIN_ID = "acme/plaid"
COMMIT = "1" * 40


class _Redis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}

    async def set(self, key: str, value: str, **kwargs: Any) -> bool:
        if kwargs.get("nx") and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def getdel(self, key: str) -> str | None:
        return self.kv.pop(key, None)

    async def delete(self, key: str) -> None:
        self.kv.pop(key, None)

    async def sadd(self, key: str, member: str) -> None:
        self.sets.setdefault(key, set()).add(member)

    async def srem(self, key: str, member: str) -> None:
        self.sets.get(key, set()).discard(member)

    async def smembers(self, key: str) -> Any:
        return set(self.sets.get(key, set()))

    async def expire(self, _key: str, _ttl: int) -> bool:
        return True


@pytest.fixture
def plugin_runner(monkeypatch):
    """A runner that records what it is asked, on top of an in-memory Redis."""
    redis = _Redis()
    monkeypatch.setattr(redis_store, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(connections, "_acquire", AsyncMock(return_value=True))
    monkeypatch.setattr(connections, "_release", AsyncMock(return_value=None))
    monkeypatch.setattr(runner, "configured", lambda: True)

    class Runner:
        events: list[str] = []
        replies: dict[str, Any] = {}
        during_disconnect: Any = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def call(self, _plugin_id, method, _params, **_kwargs):
            Runner.events.append(method)
            if method == "disconnect":
                if Runner.during_disconnect is not None:
                    await Runner.during_disconnect()
                return {"removed": True}
            return Runner.replies[method]

        async def remove(self, _plugin_id, commit):
            Runner.events.append(f"remove {commit}")

    monkeypatch.setattr(runner, "RunnerClient", Runner)
    return Runner


def _context(**config: str) -> Any:
    return type(
        "Context",
        (),
        {
            "config": {"client_id": "cid", "environment": "sandbox", **config},
            "secrets": {"secret": "sec", "access_token": "access-sandbox-1"},
            "securo": {},
        },
    )()


def _plaid_provider(data: dict[str, Any], scope: str) -> PluginPayloadProvider:
    payload = parse_payload(
        data, ["accounts", "transactions", "bills", "holdings", "trades"], {}, set()
    )
    assert payload is not None
    return PluginPayloadProvider(provider_name(PLUGIN_ID), payload, {}, scope=scope)


@pytest.mark.parametrize(("holdings_balances", "holdings"), [
    ({"current": 1400.0, "iso_currency_code": "CAD"}, ["CAD"]),
    # Without an amount the snapshot is left out, as for any account.
    ({"current": None, "available": None, "iso_currency_code": "CAD"}, None),
])
async def test_plaid_takes_the_currency_from_the_response_that_has_it(holdings_balances, holdings):
    """/accounts/get can leave the currency out while the holdings response has it."""

    def plaid(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [{
                    "account_id": "acc-cad",
                    "name": "Brokerage",
                    "type": "investment",
                    "subtype": "brokerage",
                    "balances": {"current": 1400.0, "iso_currency_code": None},
                }],
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [{"account_id": "acc-cad", "balances": holdings_balances}],
                "securities": [{"security_id": "s1", "name": "XIU", "ticker_symbol": "XIU", "type": "etf"}],
                "holdings": [{
                    "account_id": "acc-cad",
                    "security_id": "s1",
                    "quantity": 30,
                    "institution_price": 30.0,
                    "institution_value": 900.0,
                    "iso_currency_code": "CAD",
                }],
            }
        if url.endswith("/investments/transactions/get"):
            return {"investment_transactions": [], "total_investment_transactions": 0}
        raise AssertionError(url)

    reply = _load_plaid_module().PlaidPlugin(requester=plaid).sync(
        {"state": {}}, _context(enable_investments="true")
    )

    assert reply["data"]["accounts"][0]["currency"] == "CAD"
    sent = reply["data"].get("holdings")
    assert (None if sent is None else [h["currency"] for h in sent]) == holdings


async def test_plaid_card_without_a_balance_owes_what_its_purchases_add_up_to(
    session: AsyncSession, test_user, test_workspace
):
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    balances: dict[str, Any] = {"current": None, "limit": None, "available": None}
    added: list[dict[str, Any]] = []

    def plaid(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [{
                    "account_id": "acc-cc",
                    "name": "Card",
                    "type": "credit",
                    "subtype": "credit card",
                    "balances": {**balances, "iso_currency_code": "USD"},
                }],
            }
        if url.endswith("/transactions/sync"):
            return {
                "added": list(added),
                "modified": [],
                "removed": [],
                "next_cursor": "cur",
                "has_more": False,
            }
        raise AssertionError(url)

    def purchase(key: str, amount: float) -> dict[str, Any]:
        return {
            "transaction_id": key,
            "account_id": "acc-cc",
            "amount": amount,
            "iso_currency_code": "USD",
            "date": "2026-11-02",
            "name": key,
            "pending": False,
        }

    async def sync(state: dict[str, Any]) -> tuple[dict[str, Any], Account, list[Transaction]]:
        reply = _load_plaid_module().PlaidPlugin(requester=plaid).sync({"state": state}, _context())
        await connection_service.sync_connection(
            session, bank.id, test_workspace.id, test_user.id,
            provider=_plaid_provider(reply["data"], bank.external_id),
        )
        account = (
            await session.execute(
                select(Account)
                .where(Account.connection_id == bank.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        openings = list(
            await session.scalars(
                select(Transaction).where(
                    Transaction.account_id == account.id, Transaction.source == "opening_balance"
                )
            )
        )
        return reply["state"], account, openings

    added[:] = [purchase("groceries", 120.0), purchase("fuel", 30.5)]
    state, account, openings = await sync({})
    assert account.balance == Decimal("150.50")
    assert openings == []

    # Still no balance: what is new adds to the debt.
    added[:] = [purchase("cinema", 20.0)]
    state, account, openings = await sync(state)
    assert account.balance == Decimal("170.50")
    assert openings == []

    # The first published balance wins, and the opening row closes the gap.
    balances["current"] = 500.0
    added.clear()
    _, account, openings = await sync(state)
    assert account.balance == Decimal("500.00")
    assert [o.amount for o in openings] == [Decimal("329.50")]


@pytest.mark.parametrize("marked", [True, False])
async def test_holdings_survive_an_account_id_change_with_incomplete_data(
    session: AsyncSession, test_user, test_workspace, marked
):
    """Also in the next incomplete sync, when only the new id is known, and for
    holdings stored before they carried their account in the metadata."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)

    def provider(external_id: str, *, incomplete: bool) -> PluginPayloadProvider:
        account: dict[str, Any] = {
            "external_id": external_id,
            "stable_external_id": "persist-1",
            "name": "Brokerage",
            "type": "investment",
            "balance": "1400.00",
            "auto_invested_balance": "1400.00" if incomplete else "900.00",
            "currency": "USD",
            "incremental": True,
            "transactions": [],
        }
        if incomplete:
            account["holdings_incomplete"] = True
        return _provider({
            "contract": 1,
            "accounts": [account],
            "holdings": [] if incomplete else [{
                "external_id": f"{external_id}:vti",
                "name": "VTI",
                "type": "etf",
                "currency": "USD",
                "current_value": "900.00",
                "account_external_id": external_id,
            }],
        })

    async def sync(external_id: str, *, incomplete: bool) -> tuple[Account, Asset]:
        await connection_service.sync_connection(
            session, bank.id, test_workspace.id, test_user.id,
            provider=provider(external_id, incomplete=incomplete),
        )
        fresh = {"populate_existing": True}
        account = (
            await session.execute(
                select(Account).where(Account.connection_id == bank.id), execution_options=fresh
            )
        ).scalar_one()
        asset = (
            await session.execute(
                select(Asset).where(Asset.connection_id == bank.id), execution_options=fresh
            )
        ).scalar_one()
        return account, asset

    account, asset = await sync("acc-old", incomplete=False)
    assert account.balance == Decimal("500.00")
    if not marked:
        wallet = await session.get(AssetGroup, asset.group_id)
        assert wallet is not None and wallet.external_id == connection_service._wallet_external_id(
            bank.external_id, "acc-old"
        )
        asset.external_metadata = {
            k: v
            for k, v in (asset.external_metadata or {}).items()
            if k != connection_service._HOLDING_ACCOUNT_METADATA_KEY
        }
        await session.commit()

    for _ in range(2):
        account, asset = await sync("acc-new", incomplete=True)
        assert account.external_id == "acc-new"
        assert asset.is_archived is False
        assert account.balance == Decimal("500.00")


@pytest.mark.parametrize(("reply", "kept"), [
    ({"state": {"transactions_cursor": "c2", "institution_name": "Bank"}}, True),
    ({"state": {}}, False),
    ({"state": {"transactions_cursor": "c2"}, "retire_previous": True}, False),
])
async def test_signing_in_again_keeps_the_checkpoints_of_the_same_cursor(
    session: AsyncSession, test_user, test_workspace, plugin_runner, monkeypatch, reply, kept
):
    """Only a sign-in that starts another cursor makes the closed accounts' ones useless."""
    bank, connection = await _make_plugin_bank(session, test_user, test_workspace)
    checkpoints = {str(uuid.uuid4()): {"seq": 1, "state": {"transactions_cursor": "c1"}}}
    bank.settings = {CLOSED_ACCOUNT_REPLAY_STATES_KEY: checkpoints}
    connection.state = {"transactions_cursor": "c2"}
    await session.commit()
    stored = {
        "kind": "plugin",
        "connection_id": str(connection.id),
        "user_id": str(test_user.id),
        "workspace_id": str(test_workspace.id),
    }
    monkeypatch.setattr(oauth_state, "peek_state", AsyncMock(return_value=stored))
    monkeypatch.setattr(oauth_state, "consume_state", AsyncMock(return_value=stored))
    plugin_runner.replies["oauth_exchange"] = {"secrets": {"access_token": "tok-new"}, **reply}

    await connections.finish_oauth(
        session, workspace_id=test_workspace.id, user_id=test_user.id, code="c", state="s"
    )

    await session.refresh(bank)
    assert (bank.settings or {}).get(CLOSED_ACCOUNT_REPLAY_STATES_KEY) == (checkpoints if kept else None)


async def _uninstall(session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
    plan = await service.plan(session, workspace_id, PLUGIN_ID, "remove", lang="en")
    await service.apply(
        session, workspace_id, user_id, PLUGIN_ID, "remove",
        commit=plan.commit, token=plan.sync.token, lang="en", is_owner=True,
    )


async def test_uninstalling_during_a_removal_leaves_the_code_until_the_service_is_told(
    session: AsyncSession, test_user, test_workspace, plugin_runner
):
    _, connection = await _make_plugin_bank(session, test_user, test_workspace)
    workspace_id, user_id = test_workspace.id, test_user.id

    async def uninstall() -> None:
        await _uninstall(session, workspace_id, user_id)
        plugin_runner.events.append("uninstalled")

    plugin_runner.during_disconnect = uninstall

    await connections.delete(session, connection)

    assert plugin_runner.events == ["disconnect", "uninstalled", f"remove {COMMIT}"]
    assert service._LOCAL_DISCONNECT_HOLDS == {}


async def test_a_removal_leaves_the_code_of_a_plugin_still_installed(
    session: AsyncSession, test_user, test_workspace, plugin_runner
):
    _, connection = await _make_plugin_bank(session, test_user, test_workspace)

    await connections.delete(session, connection)

    assert plugin_runner.events == ["disconnect"]
    assert await session.scalar(select(WorkspacePlugin.commit)) == COMMIT


async def test_a_removal_that_cannot_hold_the_code_changes_nothing(
    session: AsyncSession, test_user, test_workspace, plugin_runner, monkeypatch
):
    _, connection = await _make_plugin_bank(session, test_user, test_workspace)
    connection_id = connection.id
    monkeypatch.setattr(redis_store, "get_redis", AsyncMock(side_effect=RuntimeError("redis down")))

    with pytest.raises(connections.ConnectionBusy):
        await connections.delete(session, connection)

    kept = await session.get(PluginConnection, connection_id, populate_existing=True)
    assert kept is not None and vault.unseal(kept.secrets) == {"access_token": "tok-initial"}
    assert plugin_runner.events == []


async def test_a_cancellation_while_releasing_locks_still_tells_the_service(
    session: AsyncSession, test_user, test_workspace, plugin_runner, monkeypatch
):
    _, connection = await _make_plugin_bank(session, test_user, test_workspace)
    connection_id = connection.id
    monkeypatch.setattr(connections, "release_lock", AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await _uninstall(session, test_workspace.id, test_user.id)

    assert await session.get(PluginConnection, connection_id) is None
    assert plugin_runner.events == ["disconnect", f"remove {COMMIT}"]
    assert service._LOCAL_DISCONNECT_HOLDS == {}
