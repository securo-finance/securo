"""What a plugin's bank keeps when the provider's answer is partial, an account
changes id, someone signs in again, or a removal races with an uninstall."""
from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_store
from app.models.account import Account
from app.models.app_settings import AppSetting
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.invoice import Invoice, InvoiceAllocation
from app.models.plugin_connection import PluginConnection
from app.models.transaction import Transaction
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, runner, service, vault
from app.plugins.contract import parse_payload
from app.plugins.provider import (
    CLOSED_ACCOUNT_REPLAY_STATES_KEY,
    PENDING_REPLAY_STATE_KEY,
    PluginPayloadProvider,
    provider_name,
)
from app.services import connection_service, oauth_state
from app.services.fx_rate_service import ACCOUNT_AMOUNT_FROM_USER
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

        disconnected: list[str] = []

        async def call(self, _plugin_id, method, _params, **kwargs):
            Runner.events.append(method)
            if method == "disconnect":
                Runner.disconnected.append(kwargs["secrets"]["access_token"])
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


@pytest.mark.parametrize(("stored", "reply", "lands", "ended"), [
    ({}, {}, False, ["tok-new"]),
    ({"access_token": "tok-old"}, {"retire_previous": True}, False, ["tok-new"]),
    # The same consent under another token: ending it would end the stored one.
    ({"access_token": "tok-old"}, {}, False, []),
    ({"access_token": "tok-new"}, {}, False, []),
    # Saved after all, only the database's answer was lost.
    ({}, {}, True, []),
])
async def test_a_sign_in_that_could_not_be_saved_is_ended_at_the_service(
    session: AsyncSession, test_user, test_workspace, plugin_runner, monkeypatch, stored, reply, lands, ended
):
    """Nothing here would remember the new access, which the service may charge for."""
    _, connection = await _make_plugin_bank(session, test_user, test_workspace)
    connection_id, workspace_id, user_id = connection.id, test_workspace.id, test_user.id
    connection.secrets = vault.seal(stored)
    await session.commit()
    started = {
        "kind": "plugin",
        "connection_id": str(connection_id),
        "user_id": str(user_id),
        "workspace_id": str(workspace_id),
    }
    monkeypatch.setattr(oauth_state, "peek_state", AsyncMock(return_value=started))
    monkeypatch.setattr(oauth_state, "consume_state", AsyncMock(return_value=started))
    plugin_runner.replies["oauth_exchange"] = {"secrets": {"access_token": "tok-new"}, **reply}
    commit = session.commit

    async def failing_commit() -> None:
        if lands:
            await commit()
        raise ConnectionError("database went away")

    with monkeypatch.context() as patch:
        patch.setattr(session, "commit", failing_commit)
        with pytest.raises(ConnectionError):
            await connections.finish_oauth(
                session, workspace_id=workspace_id, user_id=user_id, code="c", state="s"
            )

    assert plugin_runner.disconnected == ended
    await session.rollback()
    kept = await session.get(PluginConnection, connection_id, populate_existing=True)
    assert kept is not None
    assert vault.unseal(kept.secrets) == ({"access_token": "tok-new"} if lands else stored)


async def test_a_hold_renewed_while_expired_ones_are_dropped_still_counts(
    session: AsyncSession, plugin_runner, monkeypatch
):
    key = service._disconnect_hold_db_key(PLUGIN_ID, COMMIT, "hold")
    session.add(AppSetting(key=key, value=service._disconnect_hold_db_value(PLUGIN_ID, COMMIT, -60)))
    await session.commit()
    renewed = service._disconnect_hold_db_value(PLUGIN_ID, COMMIT, 600)
    execute = session.execute

    async def renew_before_the_delete(statement, *args, **kwargs):
        if getattr(statement, "is_delete", False):
            await execute(
                update(AppSetting).where(AppSetting.key == key).values(value=renewed),
                execution_options={"synchronize_session": False},
            )
        return await execute(statement, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(session, "execute", renew_before_the_delete)
        assert await service._has_pending_disconnect_hold(PLUGIN_ID, COMMIT, session=session)
    assert await session.scalar(select(AppSetting.value).where(AppSetting.key == key)) == renewed
    await session.execute(delete(AppSetting).where(AppSetting.key == key))
    await session.commit()


async def test_an_expired_hold_is_dropped(session: AsyncSession, plugin_runner):
    key = service._disconnect_hold_db_key(PLUGIN_ID, COMMIT, "hold")
    session.add(AppSetting(key=key, value=service._disconnect_hold_db_value(PLUGIN_ID, COMMIT, -60)))
    await session.commit()

    assert not await service._has_pending_disconnect_hold(PLUGIN_ID, COMMIT, session=session)
    assert await session.scalar(select(AppSetting.key).where(AppSetting.key == key)) is None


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


async def test_a_removal_stands_when_its_lock_cannot_be_released(
    session: AsyncSession, test_user, test_workspace, plugin_runner, monkeypatch
):
    _, connection = await _make_plugin_bank(session, test_user, test_workspace)
    connection_id = connection.id
    monkeypatch.setattr(connections, "_release", AsyncMock(side_effect=ConnectionError("redis down")))

    await connections.delete(session, connection)

    assert await session.get(PluginConnection, connection_id) is None
    assert plugin_runner.events == ["disconnect"]


async def test_the_hold_on_the_code_outlasts_a_second_call_to_every_service():
    one_call = connections._DISCONNECT_TIMEOUT + runner._CALL_MARGIN
    assert service._disconnect_hold_ttl_seconds(50) > 50 * 2 * one_call


async def test_removals_alone_need_an_incremental_feed():
    account = {
        "external_id": "acc", "name": "Card", "type": "credit_card", "balance": "0", "currency": "USD",
        "transactions": [], "removed_transaction_ids": ["hold-1"],
    }
    with pytest.raises(ValueError, match="requires incremental"):
        _provider({"contract": 1, "accounts": [account]})
    _provider({"contract": 1, "accounts": [{**account, "incremental": True}]})
    _provider({"contract": 1, "accounts": [{**account, "removed_transaction_ids": []}]})


@pytest.mark.parametrize("incremental", [True, False])
async def test_only_an_incremental_feed_uses_up_a_replay(
    session: AsyncSession, test_user, test_workspace, monkeypatch, incremental
):
    """A date window doesn't bring what the account missed while it was closed."""
    bank, connection = await _make_plugin_bank(session, test_user, test_workspace)
    connection.state = {"transactions_cursor": "c3"}
    bank.settings = {
        PENDING_REPLAY_STATE_KEY: {
            "seq": 1, "state": {"transactions_cursor": "c1"}, "accounts": ["acc"],
        }
    }
    await session.commit()
    account: dict[str, Any] = {
        "external_id": "acc", "name": "Checking", "type": "checking", "balance": "0", "currency": "USD",
        "transactions": [],
    }
    if incremental:
        account["incremental"] = True
    reply = {"state": {"transactions_cursor": "c4"}, "data": {"contract": 1, "accounts": [account]}}
    call = AsyncMock(return_value=(reply, {"access_token": "t"}))
    monkeypatch.setattr(connections, "_call", call)
    monkeypatch.setattr(connections.logos, "urls", AsyncMock(return_value={}))

    await connections.sync(session, connection)

    assert call.await_args is not None
    assert call.await_args.args[3]["state"] == {"transactions_cursor": "c1"}
    await session.refresh(bank)
    assert (PENDING_REPLAY_STATE_KEY in (bank.settings or {})) is not incremental


def _brokerage(external_id: str, **over: Any) -> dict[str, Any]:
    return {
        "external_id": external_id, "name": external_id, "type": "investment", "balance": "1400.00",
        "currency": "USD", "incremental": True, "transactions": [], **over,
    }


def _position(account_id: str, value: str) -> dict[str, Any]:
    return {
        "external_id": f"{account_id}:vti", "name": f"VTI {account_id}", "type": "etf", "currency": "USD",
        "current_value": value, "account_external_id": account_id,
    }


async def _assets(session: AsyncSession, bank_id: uuid.UUID) -> dict[str, Asset]:
    rows = await session.scalars(
        select(Asset).where(Asset.connection_id == bank_id), execution_options={"populate_existing": True}
    )
    return {asset.name: asset for asset in rows}


async def test_holdings_follow_a_new_id_next_to_an_account_already_known(
    session: AsyncSession, test_user, test_workspace
):
    """Two accounts share a stable id; only one of them changes its own."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    bank_id = bank.id

    async def sync(*accounts: dict[str, Any], holdings: list[dict[str, Any]]) -> None:
        await connection_service.sync_connection(
            session, bank_id, test_workspace.id, test_user.id,
            provider=_provider({"contract": 1, "accounts": list(accounts), "holdings": holdings}),
        )

    await sync(
        _brokerage("acc-old", stable_external_id="persist"),
        _brokerage("acc-kept", stable_external_id="persist"),
        holdings=[_position("acc-old", "900.00"), _position("acc-kept", "300.00")],
    )
    await sync(
        _brokerage("acc-new", stable_external_id="persist", holdings_incomplete=True),
        _brokerage("acc-kept", stable_external_id="persist"),
        holdings=[_position("acc-kept", "300.00")],
    )

    moved = (await _assets(session, bank_id))["VTI acc-old"]
    assert moved.is_archived is False
    assert (moved.external_metadata or {})[connection_service._HOLDING_ACCOUNT_METADATA_KEY] == "acc-new"


async def test_a_holding_sent_without_its_account_keeps_the_one_it_had(
    session: AsyncSession, test_user, test_workspace
):
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    bank_id = bank.id
    position = _position("acc-a", "300.00")
    unnamed = {key: value for key, value in position.items() if key != "account_external_id"}
    owners = []
    for holding in (position, unnamed, {**position, "account_external_id": "acc-b"}):
        await connection_service.sync_connection(
            session, bank_id, test_workspace.id, test_user.id,
            provider=_provider({
                "contract": 1, "accounts": [_brokerage("acc-a"), _brokerage("acc-b")], "holdings": [holding],
            }),
        )
        (asset,) = (await _assets(session, bank_id)).values()
        owners.append((asset.external_metadata or {}).get(connection_service._HOLDING_ACCOUNT_METADATA_KEY))

    assert owners == ["acc-a", "acc-a", "acc-b"]


@pytest.mark.parametrize("snapshot", [True, False])
async def test_a_holding_belongs_to_its_account_not_to_the_wallet_it_sits_in(
    session: AsyncSession, test_user, test_workspace, snapshot
):
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    bank_id = bank.id
    await connection_service.sync_connection(
        session, bank_id, test_workspace.id, test_user.id,
        provider=_provider({
            "contract": 1,
            "accounts": [_brokerage("acc-a"), _brokerage("acc-b")],
            "holdings": [_position("acc-a", "300.00"), _position("acc-b", "900.00")],
        }),
    )
    assets = await _assets(session, bank_id)
    assets["VTI acc-a"].group_id = assets["VTI acc-b"].group_id
    await session.commit()

    second: dict[str, Any] = {"contract": 1, "accounts": [_brokerage("acc-b", auto_invested_balance="1400.00")]}
    if snapshot:
        # Account A sold everything; B's positions couldn't be read.
        second["accounts"][0]["holdings_incomplete"] = True
        second["accounts"].append(_brokerage("acc-a"))
        second["holdings"] = []
    await connection_service.sync_connection(
        session, bank_id, test_workspace.id, test_user.id, provider=_provider(second)
    )

    assets = await _assets(session, bank_id)
    assert assets["VTI acc-b"].is_archived is False
    assert assets["VTI acc-a"].is_archived is snapshot
    balance = await session.scalar(
        select(Account.balance).where(Account.connection_id == bank_id, Account.external_id == "acc-b")
    )
    assert balance == Decimal("500.00")


def _movement(external_id: str, status: str, **over: Any) -> dict[str, Any]:
    return {
        "external_id": external_id, "description": "Shop", "amount": "100.00", "date": "2026-11-14",
        "type": "debit", "status": status, **over,
    }


async def _settle(session: AsyncSession, bank, workspace, user, *rows: dict[str, Any]) -> dict[str | None, Transaction]:
    bank_id = bank.id
    await connection_service.sync_connection(
        session, bank_id, workspace.id, user.id,
        provider=_provider({"contract": 1, "accounts": [{
            "external_id": "acc", "name": "Checking", "type": "checking", "balance": "0", "currency": "USD",
            "incremental": True, "transactions": list(rows),
        }]}),
    )
    found = await session.scalars(
        select(Transaction).where(Transaction.workspace_id == workspace.id, Transaction.source == "sync"),
        execution_options={"populate_existing": True},
    )
    return {tx.external_id: tx for tx in found}


async def test_a_hold_folded_into_its_posting_brings_the_unpaid_mark_and_typed_conversion(
    session: AsyncSession, test_user, test_workspace
):
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    shown_in = test_user.primary_currency
    foreign = "EUR" if shown_in != "EUR" else "GBP"
    pairs = [
        _movement("hold", "pending", currency=foreign),
        _movement("posted", "posted", currency=foreign),
        # Settled at another amount: the typed conversion was of the old one.
        _movement("hold-tip", "pending", currency=foreign),
        _movement("posted-tip", "posted", currency=foreign, amount="120.00"),
    ]
    rows = await _settle(session, bank, test_workspace, test_user, *pairs)
    for key in ("hold", "hold-tip"):
        rows[key].is_paid = False
        rows[key].amount_primary_typed = rows[key].amount_primary = Decimal("550.00")
        rows[key].amount_primary_typed_currency = shown_in
        rows[key].fx_rate_used = Decimal("5.5")
        rows[key].amount_account = Decimal("111.00")
        rows[key].amount_account_source = ACCOUNT_AMOUNT_FROM_USER
    await session.commit()

    rows = await _settle(
        session, bank, test_workspace, test_user,
        {**pairs[1], "replaces_external_id": "hold"},
        {**pairs[3], "replaces_external_id": "hold-tip"},
    )

    assert set(rows) == {"posted", "posted-tip"}
    posted = rows["posted"]
    assert posted.is_paid is False
    assert (posted.amount_primary_typed, posted.amount_primary_typed_currency) == (Decimal("550.00"), shown_in)
    assert (posted.amount_primary, posted.fx_rate_used) == (Decimal("550.00"), Decimal("5.5"))
    assert (posted.amount_account, posted.amount_account_source) == (Decimal("111.00"), ACCOUNT_AMOUNT_FROM_USER)
    assert rows["posted-tip"].is_paid is False
    assert rows["posted-tip"].amount_primary_typed is None
    assert rows["posted-tip"].amount_account_source != ACCOUNT_AMOUNT_FROM_USER


@pytest.mark.parametrize("posted_first", [True, False])
@pytest.mark.parametrize(("direction", "settled_type", "kept"), [
    ("receivable", "debit", False),
    ("receivable", "credit", True),
    ("payable", "credit", False),
    ("payable", "debit", True),
])
async def test_an_invoice_keeps_only_money_that_moves_its_way(
    session: AsyncSession, test_user, test_workspace, posted_first, direction, settled_type, kept
):
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    hold = _movement("hold", "pending", type="credit" if direction == "receivable" else "debit")
    posted = _movement("posted", "posted", type=settled_type)
    rows = await _settle(session, bank, test_workspace, test_user, hold, *([posted] if posted_first else []))
    invoice = Invoice(
        id=uuid.uuid4(), workspace_id=test_workspace.id, direction=direction, status="open", number=1,
        issue_date=date(2026, 11, 1), due_date=date(2026, 11, 30), currency="USD",
        subtotal=Decimal("100.00"), total=Decimal("100.00"),
    )
    session.add(invoice)
    await session.flush()
    session.add(InvoiceAllocation(
        workspace_id=test_workspace.id, invoice_id=invoice.id, transaction_id=rows["hold"].id,
        amount=Decimal("100.00"),
    ))
    await session.commit()

    rows = await _settle(
        session, bank, test_workspace, test_user, {**posted, "replaces_external_id": "hold"}
    )

    assert set(rows) == {"posted"}
    linked = list(await session.scalars(select(InvoiceAllocation.transaction_id)))
    assert linked == ([rows["posted"].id] if kept else [])
