"""Regression tests for plugin sync, replay, lifecycle, and settlement invariants (PR #2005).

Runs natively without requiring the Linux-only `plugin_runner` sandbox.
"""
from __future__ import annotations

import email.message
import importlib.util
import io
import pathlib
import urllib.request
import urllib.response
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.invoice import Invoice, InvoiceAllocation
from app.models.payee import Payee
from app.models.plugin_connection import PluginConnection
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.rule import Rule
from app.models.transaction import USER_EDITED_KEY, Transaction
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, runner, service, vault
from app.plugins.contract import parse_payload
from app.plugins.provider import (
    CLOSED_ACCOUNT_REPLAY_STATES_KEY,
    PENDING_REPLAY_STATE_KEY,
    PluginPayloadProvider,
    provider_name,
)
from app.schemas.transaction import TransactionUpdate
from app.services import account_service, connection_service, transaction_service

PLAID_PLUGIN_PATH = (
    pathlib.Path(__file__).resolve().parents[2]
    / "examples"
    / "plugins"
    / "plaid"
    / "plaid_plugin.py"
)


def _load_plaid_module():
    spec = importlib.util.spec_from_file_location("plaid_plugin_under_test", PLAID_PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _plaid_manifest(plugin_id: str = "acme/plaid") -> dict[str, Any]:
    return {
        "id": plugin_id,
        "name": "Plaid",
        "description": "Plaid test manifest",
        "version": "1.0.0",
        "repository": "https://github.com/acme/plaid",
        "license": "AGPL-3.0-only",
        "min_securo_version": "0.1.0",
        "runtime": {"entrypoint": "plaid_plugin:plugin"},
        "network": [{"host": "sandbox.plaid.com", "purpose": "API"}],
        "contributes": {
            "integrations": [
                {
                    "key": "plaid",
                    "name": "Plaid",
                    "auth": "oauth",
                    "fields": [{"key": "client_id", "label": "Client ID"}],
                    "sync_minutes": 360,
                    "provides": ["accounts", "transactions", "holdings"],
                    "cursor_keys": ["transactions_cursor"],
                }
            ]
        },
    }


def _provider(payload_dict: dict[str, Any], *, plugin_id: str = "acme/plaid") -> PluginPayloadProvider:
    payload = parse_payload(payload_dict, ["accounts", "transactions", "holdings"], {}, set())
    assert payload is not None
    return PluginPayloadProvider(provider_name(plugin_id), payload, {}, scope="scope-1")


async def _make_plugin_bank(
    session: AsyncSession, test_user, test_workspace, *, plugin_id: str = "acme/plaid"
) -> tuple[BankConnection, PluginConnection]:
    commit = "1" * 40
    session.add(
        WorkspacePlugin(
            workspace_id=test_workspace.id,
            plugin_id=plugin_id,
            name="Plaid",
            version="1.0.0",
            commit=commit,
            manifest=_plaid_manifest(plugin_id),
            installed_by=test_user.id,
        )
    )
    bank = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider=provider_name(plugin_id),
        external_id=str(uuid.uuid4()),
        institution_name="Plaid Test Bank",
        status="active",
        credentials={},
        settings={},
    )
    session.add(bank)
    await session.flush()
    pconn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        plugin_id=plugin_id,
        integration="plaid",
        name="Plaid Test",
        status="active",
        config={"client_id": "cid"},
        secrets=vault.seal({"access_token": "tok-initial"}),
        state={},
        sync_minutes=360,
        failures=0,
        bank_connection_id=bank.id,
        created_by=test_user.id,
    )
    session.add(pconn)
    await session.commit()
    return bank, pconn


def test_replay_merge_keeps_live_credit_card_balances_and_plaid_uses_live_cache():
    """Replay must take only the cursor from the checkpoint while keeping live
    `credit_card_balances`, so Plaid never rewinds a card balance when `current`
    is omitted on replay."""
    live_state = {
        "transactions_cursor": "c3",
        "credit_card_balances": {"acc-cc": "300.00"},
        "institution_name": "First Platypus",
    }
    checkpoint_state = {
        "transactions_cursor": "c1",
        "credit_card_balances": {"acc-cc": "100.00"},
    }
    merged = connections._merge_replay_state(
        live_state, checkpoint_state, ["transactions_cursor"]
    )
    assert merged == {
        "transactions_cursor": "c1",
        "credit_card_balances": {"acc-cc": "300.00"},
        "institution_name": "First Platypus",
    }

    mod = _load_plaid_module()

    def fake_requester(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {"institution_id": "ins_1"},
                "accounts": [
                    {
                        "account_id": "acc-cc",
                        "name": "Sapphire Card",
                        "type": "credit",
                        "subtype": "credit card",
                        "balances": {"current": None, "available": None, "iso_currency_code": "USD"},
                    }
                ],
            }
        if url.endswith("/institutions/get_by_id"):
            return {"institution": {"name": "First Platypus"}}
        if url.endswith("/transactions/sync"):
            assert payload.get("cursor") == "c1"
            return {"added": [], "modified": [], "removed": [], "next_cursor": "c3", "has_more": False}
        raise AssertionError(f"Unexpected Plaid call: {url}")

    plugin = mod.PlaidPlugin(requester=fake_requester)
    ctx = type(
        "Ctx",
        (),
        {
            "config": {"client_id": "cid", "environment": "sandbox"},
            "secrets": {"secret": "sec", "access_token": "access-sandbox-1"},
        },
    )()
    reply = plugin.sync({"state": merged}, ctx)
    assert reply["state"]["transactions_cursor"] == "c3"
    assert reply["state"]["credit_card_balances"]["acc-cc"] == "300.00"
    assert reply["data"]["accounts"][0]["balance"] == "300.00"


@pytest.mark.asyncio
async def test_replay_stays_pending_on_null_data_and_balance_only_update(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """Returning `{"data": null}` or a balance-only payload without transactions
    must keep `PENDING_REPLAY_STATE_KEY` queued until the reopened account's
    transaction feed actually runs."""
    bank, pconn = await _make_plugin_bank(session, test_user, test_workspace)
    pconn.state = {"transactions_cursor": "c3", "credit_card_balances": {"acc-cc": "300.00"}}
    bank.settings = {
        PENDING_REPLAY_STATE_KEY: {
            "seq": 1,
            "state": {"transactions_cursor": "c1"},
            "accounts": ["acc-reopened"],
        }
    }
    await session.commit()

    seen_states: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = [
        # Run 1: plugin returns no data and no state.
        {"data": None},
        # Run 2: plugin returns balance-only update (`transactions` omitted -> incomplete).
        {
            "state": {"transactions_cursor": "c3", "credit_card_balances": {"acc-cc": "300.00"}},
            "data": {
                "contract": 1,
                "accounts": [
                    {
                        "external_id": "acc-reopened",
                        "name": "Reopened Checking",
                        "type": "checking",
                        "balance": "150.00",
                        "currency": "USD",
                    }
                ],
            },
        },
        # Run 3: plugin finally returns the reopened account's transaction feed.
        {
            "state": {"transactions_cursor": "c4", "credit_card_balances": {"acc-cc": "300.00"}},
            "data": {
                "contract": 1,
                "accounts": [
                    {
                        "external_id": "acc-reopened",
                        "name": "Reopened Checking",
                        "type": "checking",
                        "balance": "150.00",
                        "currency": "USD",
                        "incremental": True,
                        "transactions": [
                            {
                                "external_id": "tx-replayed-1",
                                "description": "Replayed Coffee",
                                "amount": "5.00",
                                "date": "2026-11-10",
                                "type": "debit",
                                "status": "posted",
                            }
                        ],
                    }
                ],
            },
        },
    ]

    async def fake_call(_session, _conn, _method, params, _record):
        seen_states.append(dict(params["state"]))
        return replies.pop(0), {"access_token": "tok-initial"}

    monkeypatch.setattr(connections, "_call", fake_call)
    monkeypatch.setattr(connections.logos, "urls", AsyncMock(return_value={}))

    # Run 1: null data keeps replay pending and keeps cursor at c3.
    await connections.sync(session, pconn)
    await session.refresh(bank)
    assert PENDING_REPLAY_STATE_KEY in (bank.settings or {})
    assert seen_states[-1]["transactions_cursor"] == "c1"
    assert seen_states[-1]["credit_card_balances"] == {"acc-cc": "300.00"}

    # Run 2: balance-only update (transactions omitted) keeps replay pending.
    await connections.sync(session, pconn)
    await session.refresh(bank)
    assert PENDING_REPLAY_STATE_KEY in (bank.settings or {})
    assert seen_states[-1]["transactions_cursor"] == "c1"

    # Run 3: transaction feed processed -> replay clears and replayed row lands.
    await connections.sync(session, pconn)
    await session.refresh(bank)
    assert PENDING_REPLAY_STATE_KEY not in (bank.settings or {})
    assert pconn.state["transactions_cursor"] == "c4"
    acc = (
        await session.execute(
            select(Account).where(Account.connection_id == bank.id, Account.external_id == "acc-reopened")
        )
    ).scalar_one()
    txs = (
        await session.execute(
            select(Transaction).where(Transaction.account_id == acc.id, Transaction.source == "sync")
        )
    ).scalars().all()
    assert [t.external_id for t in txs] == ["tx-replayed-1"]


@pytest.mark.asyncio
async def test_concurrent_reopen_after_sync_commit_queues_pending_replay(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """If an account is reopened after `sync_connection` skips its closed
    incremental deltas and commits, `_write_payload` sees the account is now
    open under the BankConnection lock and queues `PENDING_REPLAY_STATE_KEY`
    directly instead of stranding the checkpoint in closed-account storage."""
    bank, pconn = await _make_plugin_bank(session, test_user, test_workspace)
    pconn.state = {"transactions_cursor": "c1"}
    closed_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-race",
        name="Race Account",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
        is_closed=True,
        closed_at=datetime.now(timezone.utc),
    )
    session.add(closed_acc)
    await session.commit()
    closed_acc_id = closed_acc.id

    real_sync_connection = connection_service.sync_connection

    async def sync_then_reopen(*args, **kwargs):
        result = await real_sync_connection(*args, **kwargs)
        # Reopen right after `sync_connection` commits, before `_write_payload` saves checkpoints.
        await account_service.reopen_account(session, closed_acc_id, test_workspace.id)
        return result

    async def fake_call(_session, _conn, _method, _params, _record):
        return (
            {
                "state": {"transactions_cursor": "c2"},
                "data": {
                    "contract": 1,
                    "accounts": [
                        {
                            "external_id": "acc-race",
                            "name": "Race Account",
                            "type": "checking",
                            "balance": "120.00",
                            "currency": "USD",
                            "incremental": True,
                            "transactions": [
                                {
                                    "external_id": "tx-missed",
                                    "description": "Missed Delta",
                                    "amount": "20.00",
                                    "date": "2026-11-11",
                                    "type": "credit",
                                    "status": "posted",
                                }
                            ],
                        }
                    ],
                },
            },
            {"access_token": "tok-initial"},
        )

    monkeypatch.setattr(connection_service, "sync_connection", sync_then_reopen)
    monkeypatch.setattr(connections, "_call", fake_call)
    monkeypatch.setattr(connections.logos, "urls", AsyncMock(return_value={}))

    await connections.sync(session, pconn)
    await session.refresh(bank)
    assert CLOSED_ACCOUNT_REPLAY_STATES_KEY not in (bank.settings or {})
    pending = (bank.settings or {}).get(PENDING_REPLAY_STATE_KEY)
    assert pending is not None
    assert pending["state"] == {"transactions_cursor": "c1"}
    assert pending["accounts"] == [str(closed_acc_id)]


@pytest.mark.asyncio
async def test_delete_all_acquires_lock_and_refreshes_stale_secrets(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """`delete_all` must take `plugin-sync:{id}`, raise `ConnectionBusy` if held,
    and refresh credentials under the lock before capturing revocation targets."""
    _, pconn = await _make_plugin_bank(session, test_user, test_workspace)
    pconn_id = pconn.id
    held: set[str] = {f"plugin-sync:{pconn_id}"}

    async def fake_acquire(key: str) -> bool:
        if key in held:
            return False
        held.add(key)
        return True

    async def fake_release(key: str) -> None:
        held.discard(key)

    monkeypatch.setattr(connections, "_acquire", fake_acquire)
    monkeypatch.setattr(connections, "_release", fake_release)
    monkeypatch.setattr(runner, "configured", lambda: True)

    with pytest.raises(connections.ConnectionBusy):
        await connections.delete_all(
            session, test_workspace.id, "acme/plaid", commit="1" * 40, pending_disconnects=[]
        )

    # Rotate token directly in DB without synchronizing `pconn` in memory.
    await session.execute(
        sa_update(PluginConnection)
        .where(PluginConnection.id == pconn_id)
        .values(secrets=vault.seal({"access_token": "tok-rotated-under-lock"}))
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    assert vault.unseal(pconn.secrets)["access_token"] == "tok-initial"

    held.clear()
    targets: list[connections.DisconnectTarget] = []
    removed = await connections.delete_all(
        session,
        test_workspace.id,
        "acme/plaid",
        commit="1" * 40,
        pending_disconnects=targets,
    )
    assert removed == 1
    assert len(targets) == 1
    assert targets[0].secrets["access_token"] == "tok-rotated-under-lock"
    assert held == set()


@pytest.mark.asyncio
async def test_cross_workspace_disconnect_hold_defers_runner_commit_removal(
    session: AsyncSession, monkeypatch
):
    """While Workspace B holds a pending disconnect on V1, Workspace A's
    `_release_code(..., V1)` must not remove V1 from the runner."""
    removed_commits: list[tuple[str, str]] = []

    class FakeRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def remove(self, plugin_id: str, commit: str) -> None:
            removed_commits.append((plugin_id, commit))

    monkeypatch.setattr(runner, "configured", lambda: True)
    monkeypatch.setattr(runner, "RunnerClient", FakeRunnerClient)
    monkeypatch.setattr(service.logos, "release", AsyncMock())

    v1 = "a" * 40
    hold_token = await service._acquire_disconnect_hold("acme/plaid", v1)
    try:
        # Workspace A sees 0 DB rows, but B's pending disconnect hold keeps V1 pinned.
        await service._release_code(session, "acme/plaid", v1)
        assert removed_commits == []
    finally:
        await service._release_disconnect_hold("acme/plaid", v1, hold_token)

    # Once Workspace B finishes and releases its hold, V1 is cleanly removed
    # when Redis is healthy; if Redis errors, `_has_pending_disconnect_hold`
    # fails closed and defers runner cleanup.
    async def broken_redis():
        raise RuntimeError("redis unreachable")

    monkeypatch.setattr(service.redis_store, "get_redis", broken_redis)
    assert await service._has_pending_disconnect_hold("acme/plaid", v1) is True
    await service._release_code(session, "acme/plaid", v1)
    assert removed_commits == []
    monkeypatch.undo()
    monkeypatch.setattr(runner, "configured", lambda: True)
    monkeypatch.setattr(runner, "RunnerClient", FakeRunnerClient)
    monkeypatch.setattr(service.logos, "release", AsyncMock())

    # Sequential multi-target notifications invoke `on_each` to renew holds.
    renewals: list[int] = []
    targets = [
        connections.DisconnectTarget(
            plugin_id="acme/plaid",
            connection_id=uuid.uuid4(),
            commit=v1,
            config={},
            secrets={},
            state={},
            securo={},
        )
        for _ in range(2)
    ]
    monkeypatch.setattr(connections, "_notify_disconnect_target", AsyncMock())

    async def on_each():
        renewals.append(1)

    await connections.notify_disconnect_targets(targets, on_each=on_each)
    assert len(renewals) == 2

    await service._release_code(session, "acme/plaid", v1)
    assert removed_commits == [("acme/plaid", v1)]


@pytest.mark.asyncio
async def test_settlement_reconciles_invoice_and_reimbursement_allocations(
    session: AsyncSession, test_user, test_workspace
):
    """Named pending->posted settlement must keep InvoiceAllocation and
    ReimbursementAllocation invariants intact across amount shrinks, currency
    changes, and direction flips."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-inv",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("500.00"),
    )
    session.add(acc)
    await session.flush()

    # 1. InvoiceAllocation cap on amount shrink ($100 -> $60) and drop on currency change.
    inv_usd = Invoice(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        direction="receivable",
        status="open",
        number=1,
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    inv_usd_2 = Invoice(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        direction="receivable",
        status="open",
        number=2,
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    session.add_all([inv_usd, inv_usd_2])

    hold_shrink = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-inv-shrink",
        description="Client wire",
        original_description="Client wire",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=date(2026, 11, 10),
        type="credit",
        status="pending",
        source="sync",
        raw_data={},
    )
    hold_fx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-reimb-fx",
        description="Refund",
        original_description="Refund",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=date(2026, 11, 10),
        type="credit",
        status="pending",
        source="sync",
        raw_data={},
    )
    anchor_debit = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="anchor-debit",
        description="Flight",
        original_description="Flight",
        amount=Decimal("200.00"),
        currency="USD",
        date=date(2026, 11, 8),
        effective_date=date(2026, 11, 8),
        type="debit",
        status="posted",
        source="sync",
        raw_data={},
    )
    hold_flip = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-reimb-flip",
        description="Reversal",
        original_description="Reversal",
        amount=Decimal("80.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=date(2026, 11, 10),
        type="credit",
        status="pending",
        source="sync",
        raw_data={},
    )
    session.add_all([hold_shrink, hold_fx, anchor_debit, hold_flip])
    await session.flush()

    session.add_all([
        InvoiceAllocation(
            workspace_id=test_workspace.id,
            invoice_id=inv_usd.id,
            transaction_id=hold_shrink.id,
            amount=Decimal("100.00"),
        ),
        InvoiceAllocation(
            workspace_id=test_workspace.id,
            invoice_id=inv_usd_2.id,
            transaction_id=hold_fx.id,
            amount=Decimal("80.00"),
        ),
        ReimbursementAllocation(
            workspace_id=test_workspace.id,
            anchor_id=anchor_debit.id,
            counterpart_id=hold_fx.id,
            amount=Decimal("80.00"),
        ),
        ReimbursementAllocation(
            workspace_id=test_workspace.id,
            anchor_id=anchor_debit.id,
            counterpart_id=hold_flip.id,
            amount=Decimal("50.00"),
        ),
    ])
    await session.commit()

    delta = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inv",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "post-inv-shrink",
                            "replaces_external_id": "hold-inv-shrink",
                            "description": "Client wire",
                            "amount": "60.00",
                            "currency": "USD",
                            "date": "2026-11-11",
                            "type": "credit",
                            "status": "posted",
                        },
                        {
                            "external_id": "post-reimb-fx",
                            "replaces_external_id": "hold-reimb-fx",
                            "description": "Refund",
                            "amount": "100.00",
                            "currency": "EUR",
                            "date": "2026-11-11",
                            "type": "credit",
                            "status": "posted",
                        },
                        {
                            "external_id": "post-reimb-flip",
                            "replaces_external_id": "hold-reimb-flip",
                            "description": "Reversal",
                            "amount": "80.00",
                            "currency": "USD",
                            "date": "2026-11-11",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=delta
    )

    # Invoice allocation capped from 100.00 down to settled 60.00.
    shrink_allocs = (
        await session.execute(
            select(InvoiceAllocation).where(InvoiceAllocation.transaction_id == hold_shrink.id)
        )
    ).scalars().all()
    assert [a.amount for a in shrink_allocs] == [Decimal("60.00")]

    # Currency change (USD -> EUR) dropped both invoice and counterpart reimbursement allocations.
    assert (
        await session.execute(
            select(InvoiceAllocation).where(InvoiceAllocation.transaction_id == hold_fx.id)
        )
    ).scalars().all() == []
    assert (
        await session.execute(
            select(ReimbursementAllocation).where(ReimbursementAllocation.counterpart_id == hold_fx.id)
        )
    ).scalars().all() == []

    # Direction flip (credit -> debit matching debit anchor) unlinked reimbursement allocation.
    assert (
        await session.execute(
            select(ReimbursementAllocation).where(ReimbursementAllocation.counterpart_id == hold_flip.id)
        )
    ).scalars().all() == []


@pytest.mark.asyncio
async def test_cleared_payee_not_restored_by_matching_rule_on_settlement(
    session: AsyncSession, test_user, test_workspace
):
    """When the user explicitly clears a pending hold's payee, a matching
    `set_payee` rule must not restore it on settlement."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    rule_payee = Payee(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Blue Bottle Roasters",
    )
    session.add(rule_payee)
    await session.flush()
    session.add(
        Rule(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Blue Bottle",
            conditions_op="and",
            conditions=[{"field": "description", "op": "contains", "value": "Blue Bottle"}],
            actions=[{"op": "set_payee", "value": str(rule_payee.id)}],
            is_active=True,
        )
    )
    await session.commit()

    p1 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-p",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "50.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "hold-cleared",
                            "description": "Corner Bistro",
                            "payee": "Corner Bistro",
                            "amount": "30.00",
                            "date": "2026-11-14",
                            "type": "debit",
                            "status": "pending",
                        },
                        {
                            "external_id": "hold-untouched",
                            "description": "SQ *PENDING",
                            "payee": "Square",
                            "amount": "6.50",
                            "date": "2026-11-14",
                            "type": "debit",
                            "status": "pending",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p1
    )
    hold_cleared = (
        await session.execute(
            select(Transaction).where(Transaction.external_id == "hold-cleared")
        )
    ).scalar_one()
    await transaction_service.update_transaction(
        session,
        hold_cleared.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(payee_id=None),
    )

    p2 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-p",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "50.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "post-cleared",
                            "replaces_external_id": "hold-cleared",
                            "description": "Blue Bottle Coffee #99",
                            "payee": "Blue Bottle",
                            "amount": "35.00",
                            "date": "2026-11-16",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "post-untouched",
                            "replaces_external_id": "hold-untouched",
                            "description": "Blue Bottle Coffee #12",
                            "payee": "Blue Bottle",
                            "amount": "6.50",
                            "date": "2026-11-16",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                    "removed_transaction_ids": ["hold-cleared", "hold-untouched"],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p2
    )

    post_cleared = (
        await session.execute(select(Transaction).where(Transaction.external_id == "post-cleared"))
    ).scalar_one()
    post_untouched = (
        await session.execute(select(Transaction).where(Transaction.external_id == "post-untouched"))
    ).scalar_one()
    assert post_cleared.payee_id is None
    assert post_untouched.payee_id == rule_payee.id


@pytest.mark.asyncio
async def test_named_replacement_reconciles_when_posted_id_already_exists(
    session: AsyncSession, test_user, test_workspace
):
    """When a posted row landed before its `replaces_external_id` arrived, a
    subsequent delta supplying `replaces_external_id` folds the edited hold's
    user work into the posted row and removes the hold."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Dining",
        icon="utensils",
        color="#FF6600",
    )
    rule_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Auto Rule Cat",
        icon="tag",
        color="#336699",
    )
    posted_user_cat = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Posted User Pick",
        icon="check",
        color="#008844",
    )
    session.add_all([cat, rule_cat, posted_user_cat])
    await session.flush()
    # Automatic rule assigns `rule_cat` to the posted row on Sync 1 so we prove
    # reconciliation overwrites an automatic posted category with the pending
    # hold's user-selected category instead of dropping user work.
    session.add(
        Rule(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Auto categorize posted Bistro",
            conditions_op="and",
            conditions=[{"field": "description", "op": "contains", "value": "Bistro Final"}],
            actions=[{"op": "set_category", "value": str(rule_cat.id)}],
            priority=0,
            is_active=True,
        )
    )
    await session.commit()

    # Sync 1: two pairs land without `replaces_external_id` yet.
    p1 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-merge",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "54.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "hold-20",
                            "description": "Bistro Auth",
                            "amount": "20.00",
                            "date": "2026-11-14",
                            "type": "debit",
                            "status": "pending",
                        },
                        {
                            "external_id": "post-24",
                            "description": "Bistro Final",
                            "amount": "24.00",
                            "date": "2026-11-15",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "hold-30",
                            "description": "Cafe Auth",
                            "amount": "30.00",
                            "date": "2026-11-14",
                            "type": "debit",
                            "status": "pending",
                        },
                        {
                            "external_id": "post-30",
                            "description": "Cafe Final",
                            "amount": "30.00",
                            "date": "2026-11-15",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p1
    )
    post_24_before = (
        await session.execute(select(Transaction).where(Transaction.external_id == "post-24"))
    ).scalar_one()
    assert post_24_before.category_id == rule_cat.id
    hold_tx = (
        await session.execute(select(Transaction).where(Transaction.external_id == "hold-20"))
    ).scalar_one()
    await transaction_service.update_transaction(
        session,
        hold_tx.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(category_id=cat.id, notes="team lunch", description="My Bistro"),
    )
    # On the second pair, the user edited BOTH hold and posted row; the posted
    # row's own explicit user category must stay intact.
    hold_30 = (
        await session.execute(select(Transaction).where(Transaction.external_id == "hold-30"))
    ).scalar_one()
    post_30 = (
        await session.execute(select(Transaction).where(Transaction.external_id == "post-30"))
    ).scalar_one()
    await transaction_service.update_transaction(
        session,
        hold_30.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(category_id=cat.id),
    )
    await transaction_service.update_transaction(
        session,
        post_30.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(category_id=posted_user_cat.id),
    )

    # Sync 2: posted rows arrive with `replaces_external_id` and hold removals.
    p2 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-merge",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "54.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "post-24",
                            "replaces_external_id": "hold-20",
                            "description": "Bistro Final",
                            "amount": "24.00",
                            "date": "2026-11-15",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "post-30",
                            "replaces_external_id": "hold-30",
                            "description": "Cafe Final",
                            "amount": "30.00",
                            "date": "2026-11-15",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                    "removed_transaction_ids": ["hold-20", "hold-30"],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p2
    )

    rows = {
        r.external_id: r
        for r in (
            await session.execute(
                select(Transaction).where(
                    Transaction.workspace_id == test_workspace.id,
                    Transaction.source == "sync",
                )
            )
        ).scalars().all()
    }
    assert set(rows) == {"post-24", "post-30"}
    assert rows["post-24"].amount == Decimal("24.00")
    assert rows["post-24"].category_id == cat.id
    assert rows["post-24"].notes == "team lunch"
    assert rows["post-24"].description == "My Bistro"
    assert rows["post-30"].category_id == posted_user_cat.id


@pytest.mark.asyncio
async def test_incremental_feed_keeps_independent_same_day_hold_and_posting_apart(
    session: AsyncSession, test_user, test_workspace
):
    """Cursor-based incremental feeds must not run Path 2 status-twin matching:
    an unrelated same-day posted debit without `replaces_external_id` must not
    overwrite an independent pending hold."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    p1 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inc",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "40.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "hold-cafe",
                            "description": "Cafe",
                            "amount": "20.00",
                            "date": "2026-11-15",
                            "type": "debit",
                            "status": "pending",
                        }
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p1
    )

    p2 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inc",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "40.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "post-cafe-2",
                            "description": "Cafe",
                            "amount": "20.00",
                            "date": "2026-11-15",
                            "type": "debit",
                            "status": "posted",
                        }
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p2
    )

    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.workspace_id == test_workspace.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert {(r.external_id, r.status) for r in rows} == {
        ("hold-cafe", "pending"),
        ("post-cafe-2", "posted"),
    }


@pytest.mark.asyncio
async def test_closed_incremental_account_excluded_from_phantom_cleanup(
    session: AsyncSession, test_user, test_workspace
):
    """A closed incremental account skipped by the account loop must also be
    excluded from `_cleanup_phantom_duplicates`."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    closed_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-closed-phantom",
        name="Closed Checking",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
        is_closed=True,
        closed_at=datetime.now(timezone.utc),
    )
    session.add(closed_acc)
    await session.flush()

    pair_id = uuid.uuid4()
    paired_tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=closed_acc.id,
        external_id="tx-paired",
        description="Transfer Out",
        original_description="Transfer Out",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=date(2026, 11, 10),
        type="debit",
        status="posted",
        source="sync",
        transfer_pair_id=pair_id,
    )
    unpaired_tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=closed_acc.id,
        external_id="tx-unpaired",
        description="Transfer Out",
        original_description="Transfer Out",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=date(2026, 11, 10),
        type="debit",
        status="posted",
        source="sync",
    )
    closed_acc_id = closed_acc.id
    session.add_all([paired_tx, unpaired_tx])
    await session.commit()

    delta = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-closed-phantom",
                    "name": "Closed Checking",
                    "type": "checking",
                    "balance": "100.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=delta
    )

    remaining = (
        await session.execute(
            select(Transaction).where(Transaction.account_id == closed_acc_id)
        )
    ).scalars().all()
    assert {r.external_id for r in remaining} == {"tx-paired", "tx-unpaired"}


@pytest.mark.asyncio
async def test_description_edit_sets_user_edited_key_and_survives_matching_provider_text(
    session: AsyncSession, test_user, test_workspace
):
    """Renaming a synced transaction records `USER_EDITED_KEY` so a later
    provider update matching that text cannot make explicit removal drop it."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    p1 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-desc",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "15.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "tx-desc-1",
                            "description": "Card purchase",
                            "amount": "15.00",
                            "date": "2026-11-12",
                            "type": "debit",
                            "status": "posted",
                        }
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p1
    )
    tx = (
        await session.execute(select(Transaction).where(Transaction.external_id == "tx-desc-1"))
    ).scalar_one()
    await transaction_service.update_transaction(
        session,
        tx.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="Corner Bistro"),
    )
    await session.refresh(tx)
    assert isinstance(tx.raw_data, dict) and tx.raw_data.get(USER_EDITED_KEY) is True

    # Provider sends updated description matching user's rename, then removes tx.
    p2 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-desc",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "15.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "tx-desc-1",
                            "description": "Corner Bistro",
                            "amount": "15.00",
                            "date": "2026-11-12",
                            "type": "debit",
                            "status": "posted",
                        }
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p2
    )
    p3 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-desc",
                    "name": "Card",
                    "type": "credit_card",
                    "balance": "0.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [],
                    "removed_transaction_ids": ["tx-desc-1"],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=p3
    )
    assert (
        await session.execute(select(Transaction).where(Transaction.external_id == "tx-desc-1"))
    ).scalar_one_or_none() is not None


def test_plaid_malformed_holdings_null_omits_snapshot_and_real_opener_blocks_redirect(
    monkeypatch,
):
    """Plaid `holdings: null` must omit `holdings` (`None`) instead of emitting
    `[]` and archiving live positions, while explicit `holdings: []` stays
    authoritative; `_default_requester` through real `_build_opener` rejects
    redirects with a single transport request."""
    mod = _load_plaid_module()
    ctx = type(
        "Ctx",
        (),
        {
            "config": {
                "client_id": "cid",
                "environment": "sandbox",
                "enable_investments": "true",
            },
            "secrets": {"secret": "sec", "access_token": "access-sandbox-1"},
        },
    )()

    def _make_requester(holdings_value: Any):
        def _req(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
            if url.endswith("/accounts/get"):
                return {
                    "item": {"institution_id": "ins_1"},
                    "accounts": [
                        {
                            "account_id": "acc-inv",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 500.00, "iso_currency_code": "USD"},
                        }
                    ],
                }
            if url.endswith("/institutions/get_by_id"):
                return {"institution": {"name": "Broker"}}
            if url.endswith("/investments/holdings/get"):
                return {
                    "accounts": [
                        {
                            "account_id": "acc-inv",
                            "balances": {"current": 500.00, "iso_currency_code": "USD"},
                        }
                    ],
                    "holdings": holdings_value,
                    "securities": [],
                }
            if url.endswith("/investments/transactions/get"):
                return {"investment_transactions": [], "securities": [], "total_investment_transactions": 0}
            raise AssertionError(f"Unexpected Plaid call: {url}")

        return _req

    null_reply = mod.PlaidPlugin(requester=_make_requester(None)).sync({"state": {}}, ctx)
    assert "holdings" not in null_reply["data"]

    empty_reply = mod.PlaidPlugin(requester=_make_requester([])).sync({"state": {}}, ctx)
    assert empty_reply["data"]["holdings"] == []

    # Real opener redirect check (stubbing only HTTPSHandler.https_open):
    # 302 (which Python's default HTTPRedirectHandler would follow as GET) and
    # 307 must both raise without issuing a second request.
    for redirect_code, redirect_reason in ((302, "Found"), (307, "Temporary Redirect")):
        sent_urls: list[str] = []

        def fake_https_open(self, req, _code=redirect_code, _reason=redirect_reason):
            sent_urls.append(req.full_url)
            hdrs = email.message.Message()
            hdrs["Location"] = "https://sandbox.plaid.com/redirected"
            resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, code=_code)
            setattr(resp, "msg", _reason)
            return resp

        monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)
        with pytest.raises(RuntimeError, match=f"HTTP {redirect_code} redirect"):
            mod._default_requester("https://sandbox.plaid.com/accounts/get", {"secret": "s"})
        assert sent_urls == ["https://sandbox.plaid.com/accounts/get"]


@pytest.mark.asyncio
async def test_closing_reopened_account_moves_pending_replay_back_to_closed_storage(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """Closing a reopened account must remove it from `PENDING_REPLAY_STATE_KEY`
    and preserve its earliest checkpoint in `CLOSED_ACCOUNT_REPLAY_STATES_KEY`
    so open accounts do not keep rewinding while it stays closed."""
    bank, pconn = await _make_plugin_bank(session, test_user, test_workspace)
    pconn.state = {"transactions_cursor": "c5"}
    acc_open = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-open",
        name="Open Checking",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
    )
    acc_a = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-a",
        name="Account A",
        type="checking",
        currency="USD",
        balance=Decimal("200.00"),
        is_closed=True,
        closed_at=datetime.now(timezone.utc),
    )
    acc_b = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-b",
        name="Account B",
        type="checking",
        currency="USD",
        balance=Decimal("300.00"),
        is_closed=True,
        closed_at=datetime.now(timezone.utc),
    )
    session.add_all([acc_open, acc_a, acc_b])
    bank.settings = {
        CLOSED_ACCOUNT_REPLAY_STATES_KEY: {
            "acc-a": {"seq": 1, "state": {"transactions_cursor": "c1"}},
            "acc-b": {"seq": 2, "state": {"transactions_cursor": "c2"}},
        }
    }
    await session.commit()

    # Reopen both A (seq 1) and B (seq 2): legacy external_id checkpoints migrate
    # to local account UUID keys and pending replay starts at earliest (c1).
    await account_service.reopen_account(session, acc_a.id, test_workspace.id)
    await account_service.reopen_account(session, acc_b.id, test_workspace.id)
    await session.refresh(bank)
    settings_after_reopen = bank.settings or {}
    assert settings_after_reopen[PENDING_REPLAY_STATE_KEY]["state"] == {"transactions_cursor": "c1"}
    assert settings_after_reopen[PENDING_REPLAY_STATE_KEY]["accounts"] == [str(acc_a.id), str(acc_b.id)]

    # Re-close A before any sync runs: A moves back to closed storage at seq 1 (c1),
    # and pending replay advances to B's checkpoint (seq 2, c2) instead of rewinding to c1.
    await account_service.close_account(session, acc_a.id, test_workspace.id)
    await session.refresh(bank)
    settings_after_close_a = bank.settings or {}
    assert settings_after_close_a[CLOSED_ACCOUNT_REPLAY_STATES_KEY][str(acc_a.id)] == {
        "seq": 1,
        "state": {"transactions_cursor": "c1"},
    }
    assert settings_after_close_a[PENDING_REPLAY_STATE_KEY]["accounts"] == [str(acc_b.id)]
    assert settings_after_close_a[PENDING_REPLAY_STATE_KEY]["state"] == {"transactions_cursor": "c2"}

    # Re-close B too: PENDING_REPLAY_STATE_KEY is cleared completely so open accounts
    # sync from live cursor c5 without rewinding.
    await account_service.close_account(session, acc_b.id, test_workspace.id)
    await session.refresh(bank)
    settings_after_close_b = bank.settings or {}
    assert PENDING_REPLAY_STATE_KEY not in settings_after_close_b
    assert settings_after_close_b[CLOSED_ACCOUNT_REPLAY_STATES_KEY][str(acc_a.id)]["state"] == {
        "transactions_cursor": "c1"
    }
    assert settings_after_close_b[CLOSED_ACCOUNT_REPLAY_STATES_KEY][str(acc_b.id)]["state"] == {
        "transactions_cursor": "c2"
    }

    seen_cursors: list[str | None] = []

    async def fake_call(_session, _conn, _method, params, _record):
        seen_cursors.append(params["state"].get("transactions_cursor"))
        return (
            {
                "state": {"transactions_cursor": "c6"},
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
                            "transactions": [],
                        }
                    ],
                },
            },
            {"access_token": "tok-initial"},
        )

    monkeypatch.setattr(connections, "_call", fake_call)
    monkeypatch.setattr(connections.logos, "urls", AsyncMock(return_value={}))
    await connections.sync(session, pconn)
    assert seen_cursors == ["c5"]


@pytest.mark.asyncio
async def test_sync_connection_backoff_clear_preserves_concurrent_reopen_replay(
    session: AsyncSession, test_user, test_workspace
):
    """`get_connection(..., for_update=True)` must refresh `bank.settings` with
    `populate_existing=True` so clearing `SYNC_BACKOFF_KEY` after a successful
    plugin sync cannot overwrite a `PENDING_REPLAY_STATE_KEY` committed by a
    concurrent `reopen_account` while the plugin call was running."""
    from app.services.connection_service import SYNC_BACKOFF_KEY

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    bank.settings = {
        SYNC_BACKOFF_KEY: {"failures": 2, "next_retry_at": "2026-11-01T00:00:00+00:00"},
        CLOSED_ACCOUNT_REPLAY_STATES_KEY: {
            "acc-reopen": {"seq": 1, "state": {"transactions_cursor": "c1"}}
        },
    }
    await session.commit()
    # Keep stale `bank` loaded in session identity map (expire_on_commit=False).
    assert SYNC_BACKOFF_KEY in (bank.settings or {})

    # Simulate another request committing `reopen_account` directly in DB while
    # this session still holds the stale `BankConnection` instance.
    concurrent_settings = {
        SYNC_BACKOFF_KEY: {"failures": 2, "next_retry_at": "2026-11-01T00:00:00+00:00"},
        PENDING_REPLAY_STATE_KEY: {
            "seq": 1,
            "state": {"transactions_cursor": "c1"},
            "accounts": ["acc-reopen"],
        },
    }
    await session.execute(
        sa_update(BankConnection)
        .where(BankConnection.id == bank.id)
        .values(settings=concurrent_settings)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    # Session's cached `bank.settings` is STILL stale before `sync_connection`.
    assert PENDING_REPLAY_STATE_KEY not in (bank.settings or {})

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-open",
                    "name": "Open Checking",
                    "type": "checking",
                    "balance": "100.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )
    await session.refresh(bank)
    final_settings = bank.settings or {}
    assert SYNC_BACKOFF_KEY not in final_settings
    assert CLOSED_ACCOUNT_REPLAY_STATES_KEY not in final_settings
    assert final_settings[PENDING_REPLAY_STATE_KEY]["accounts"] == ["acc-reopen"]
    assert final_settings[PENDING_REPLAY_STATE_KEY]["state"] == {"transactions_cursor": "c1"}


@pytest.mark.asyncio
async def test_disconnect_hold_unwind_on_cancel_redis_abort_and_lock_release_error(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """1. Cancelling `_acquire_disconnect_hold` unwinds `_LOCAL_DISCONNECT_HOLDS`.
    2. A Redis failure in `_acquire_disconnect_hold` aborts `service.apply` before commit.
    3. A Redis failure in `connections.release_lock` after commit still runs disconnect hooks
       and releases `_LOCAL_DISCONNECT_HOLDS`."""
    import asyncio
    from app.core import redis as redis_store

    # 1. CancelledError unwinds local hold count cleanly.
    class _CancellingRedis:
        async def set(self, *_a, **_kw):
            raise asyncio.CancelledError

    monkeypatch.setattr(redis_store, "get_redis", AsyncMock(return_value=_CancellingRedis()))
    with pytest.raises(asyncio.CancelledError):
        await service._acquire_disconnect_hold("acme/cancel", "a" * 40)
    assert ("acme/cancel", "a" * 40) not in service._LOCAL_DISCONNECT_HOLDS

    # 2. Redis error in `_acquire_disconnect_hold` aborts `service.apply` remove before commit.
    workspace_id, user_id = test_workspace.id, test_user.id
    _, pconn = await _make_plugin_bank(session, test_user, test_workspace, plugin_id="acme/holdfail")
    pconn_id = pconn.id
    monkeypatch.setattr(runner, "configured", lambda: True)
    monkeypatch.setattr(connections, "_acquire", AsyncMock(return_value=True))
    monkeypatch.setattr(connections, "_release", AsyncMock(return_value=None))

    class _FailingSetRedis:
        async def set(self, *_a, **_kw):
            raise RuntimeError("redis down")

    monkeypatch.setattr(redis_store, "get_redis", AsyncMock(return_value=_FailingSetRedis()))
    remove_plan = await service.plan(
        session, workspace_id, "acme/holdfail", "remove", lang="en"
    )
    with pytest.raises(service.PluginUnavailable, match="coordinate plugin disconnect"):
        await service.apply(
            session,
            workspace_id,
            user_id,
            "acme/holdfail",
            "remove",
            commit=remove_plan.commit,
            token=remove_plan.sync.token,
            lang="en",
            is_owner=True,
        )
    assert ("acme/holdfail", "1" * 40) not in service._LOCAL_DISCONNECT_HOLDS
    assert await session.get(PluginConnection, pconn_id) is not None

    # 3. Redis DELETE failure in `release_lock` after commit does not skip disconnect or hold release.
    class _WorkingHoldRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}
            self.sets: dict[str, set[str]] = {}

        async def set(self, k: str, v: str, ex: int | None = None):
            self.kv[k] = v

        async def sadd(self, k: str, member: str):
            self.sets.setdefault(k, set()).add(member)

        async def expire(self, _k: str, _ttl: int):
            return True

        async def delete(self, k: str):
            self.kv.pop(k, None)

        async def srem(self, k: str, member: str):
            self.sets.get(k, set()).discard(member)

        async def smembers(self, k: str):
            return set(self.sets.get(k, set()))

        async def get(self, k: str):
            return self.kv.get(k)

    hold_redis = _WorkingHoldRedis()
    monkeypatch.setattr(redis_store, "get_redis", AsyncMock(return_value=hold_redis))

    async def failing_release_lock(_lock: str) -> None:
        raise RuntimeError("redis delete failed")

    disconnect_calls: list[str] = []

    async def fake_notify(targets, *, on_each=None):
        disconnect_calls.extend(t.plugin_id for t in targets)
        if on_each is not None:
            await on_each()

    monkeypatch.setattr(connections, "release_lock", failing_release_lock)
    monkeypatch.setattr(connections, "notify_disconnect_targets", fake_notify)
    monkeypatch.setattr(service, "_release_code", AsyncMock(return_value=None))

    remove_plan2 = await service.plan(
        session, workspace_id, "acme/holdfail", "remove", lang="en"
    )
    await service.apply(
        session,
        workspace_id,
        user_id,
        "acme/holdfail",
        "remove",
        commit=remove_plan2.commit,
        token=remove_plan2.sync.token,
        lang="en",
        is_owner=True,
    )
    assert disconnect_calls == ["acme/holdfail"]
    assert ("acme/holdfail", "1" * 40) not in service._LOCAL_DISCONNECT_HOLDS
    assert await session.get(PluginConnection, pconn_id) is None


@pytest.mark.asyncio
async def test_replaced_hold_merge_applies_bill_override_and_preserves_moved_category_lines(
    session: AsyncSession, test_user, test_workspace
):
    """When `_reconcile_replaced_hold_with_existing_posted` merges a pending hold
    into an existing posted row of the SAME amount and type:
    1. Adopting `effective_bill_date` recomputes `effective_date` and links `bill_id`.
    2. Moving `category_lines` preserves every line row after `pending_tx` is deleted
       even when `pending_tx.category_lines` was eagerly loaded (`selectin`)."""
    from app.models.credit_card_bill import CreditCardBill
    from app.models.transaction_category_line import TransactionCategoryLine

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    card = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-cc-1",
        name="Rewards Card",
        type="credit_card",
        currency="USD",
        balance=Decimal("-20.00"),
        statement_close_day=15,
        payment_due_day=25,
    )
    session.add(card)
    await session.flush()

    nov_bill = CreditCardBill(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="bill-nov",
        due_date=date(2026, 11, 25),
        total_amount=Decimal("20.00"),
        currency="USD",
    )
    dec_bill = CreditCardBill(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="bill-dec",
        due_date=date(2026, 12, 25),
        total_amount=Decimal("20.00"),
        currency="USD",
    )
    cat_food = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Food",
        icon="utensils",
        color="#FF5500",
    )
    cat_drinks = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Drinks",
        icon="coffee",
        color="#00AAFF",
    )
    session.add_all([nov_bill, dec_bill, cat_food, cat_drinks])
    await session.flush()

    hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="hold-split-1",
        description="Bistro Hold",
        original_description="Bistro Hold",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=date(2026, 12, 25),
        effective_bill_date=date(2026, 12, 25),
        bill_id=dec_bill.id,
        type="debit",
        source="sync",
        status="pending",
        has_category_lines=True,
    )
    posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="posted-split-1",
        description="Bistro Posted",
        original_description="Bistro Posted",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 11),
        effective_date=date(2026, 11, 25),
        bill_id=nov_bill.id,
        type="debit",
        source="sync",
        status="posted",
        has_category_lines=False,
    )
    session.add_all([hold, posted])
    await session.flush()
    session.add_all(
        [
            TransactionCategoryLine(
                workspace_id=test_workspace.id,
                transaction_id=hold.id,
                category_id=cat_food.id,
                amount=Decimal("12.00"),
                position=0,
            ),
            TransactionCategoryLine(
                workspace_id=test_workspace.id,
                transaction_id=hold.id,
                category_id=cat_drinks.id,
                amount=Decimal("8.00"),
                position=1,
            ),
        ]
    )
    await session.commit()

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-cc-1",
                    "name": "Rewards Card",
                    "type": "credit_card",
                    "balance": "20.00",
                    "currency": "USD",
                    "statement_close_day": 15,
                    "payment_due_day": 25,
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-split-1",
                            "replaces_external_id": "hold-split-1",
                            "description": "Bistro Posted",
                            "amount": "20.00",
                            "date": "2026-11-11",
                            "type": "debit",
                            "status": "posted",
                        }
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    assert await session.get(Transaction, hold.id) is None
    surviving = await session.get(Transaction, posted.id)
    assert surviving is not None
    assert surviving.effective_bill_date == date(2026, 12, 25)
    assert surviving.effective_date == date(2026, 12, 25)
    assert surviving.bill_id == dec_bill.id
    assert surviving.has_category_lines is True
    lines = list(
        (
            await session.execute(
                select(TransactionCategoryLine)
                .where(TransactionCategoryLine.transaction_id == posted.id)
                .order_by(TransactionCategoryLine.position)
            )
        )
        .scalars()
        .all()
    )
    assert [(line.category_id, line.amount) for line in lines] == [
        (cat_food.id, Decimal("12.00")),
        (cat_drinks.id, Decimal("8.00")),
    ]


@pytest.mark.asyncio
async def test_replaced_hold_merge_aborts_on_incompatible_reimbursement_roles(
    session: AsyncSession, test_user, test_workspace
):
    """If debit A takes credit hold H as a reimbursement (`A -> H`) and existing
    credit posting P already has a reimbursement from debit B (`P -> B`), merging
    H into P would create a forbidden `A -> P -> B` chain. Leave H and both links
    intact instead of silently deleting the user's link."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-reimb-role",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
    )
    session.add(acc)
    await session.flush()

    tx_a = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="debit-a",
        description="Expense A",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="posted",
    )
    tx_b = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="debit-b",
        description="Clawback B",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="debit",
        source="sync",
        status="posted",
    )
    tx_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="credit-hold-h",
        description="Refund Hold",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 3),
        effective_date=date(2026, 11, 3),
        type="credit",
        source="sync",
        status="pending",
    )
    tx_posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="credit-posted-p",
        description="Refund Posted",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 11, 4),
        effective_date=date(2026, 11, 4),
        type="credit",
        source="sync",
        status="posted",
    )
    session.add_all([tx_a, tx_b, tx_hold, tx_posted])
    await session.flush()
    session.add_all(
        [
            ReimbursementAllocation(
                workspace_id=test_workspace.id,
                anchor_id=tx_a.id,
                counterpart_id=tx_hold.id,
                amount=Decimal("50.00"),
            ),
            ReimbursementAllocation(
                workspace_id=test_workspace.id,
                anchor_id=tx_posted.id,
                counterpart_id=tx_b.id,
                amount=Decimal("50.00"),
            ),
        ]
    )
    await session.commit()

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-reimb-role",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "100.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "credit-posted-p",
                            "replaces_external_id": "credit-hold-h",
                            "description": "Refund Posted",
                            "amount": "50.00",
                            "date": "2026-11-04",
                            "type": "credit",
                            "status": "posted",
                        }
                    ],
                    "removed_transaction_ids": ["credit-hold-h"],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    assert await session.get(Transaction, tx_hold.id) is not None
    assert await session.get(Transaction, tx_posted.id) is not None
    pairs = {
        (row.anchor_id, row.counterpart_id)
        for row in (await session.execute(select(ReimbursementAllocation))).scalars().all()
    }
    assert pairs == {(tx_a.id, tx_hold.id), (tx_posted.id, tx_b.id)}


@pytest.mark.asyncio
async def test_reimbursement_caps_run_after_same_sync_direction_flips(
    session: AsyncSession, test_user, test_workspace
):
    """Both `_reconcile_replaced_hold_with_existing_posted` (same-direction merge)
    and `_settle_replaced_pending` (same-direction amount drop) must remove
    invalidated reimbursement links from direction flips BEFORE capping remaining
    valid allocations."""
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-reimb-cap",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("500.00"),
    )
    session.add(acc)
    await session.flush()

    t0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 11, 1, 11, 0, tzinfo=timezone.utc)

    # Scenario A: merge hold H1 ($40 link to debit B1) into existing posted P1 ($60, older $60 link to debit A1),
    # while A1 flips from debit to credit later in the same sync.
    a1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="a1-hold",
        description="A1",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="pending",
    )
    b1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="b1-posted",
        description="B1",
        amount=Decimal("40.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="posted",
    )
    h1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="h1-hold",
        description="H1",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="credit",
        source="sync",
        status="pending",
    )
    p1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="p1-posted",
        description="P1",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="credit",
        source="sync",
        status="posted",
    )

    # Scenario B: $100 credit hold H2 has older $60 link to debit A2 and newer $40 link to debit B2.
    # H2 posts at $60 (same direction) while A2 flips to credit later in the same sync.
    a2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="a2-hold",
        description="A2",
        amount=Decimal("60.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="pending",
    )
    b2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="b2-posted",
        description="B2",
        amount=Decimal("40.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="posted",
    )
    h2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="h2-hold",
        description="H2",
        amount=Decimal("100.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="credit",
        source="sync",
        status="pending",
    )
    session.add_all([a1, b1, h1, p1, a2, b2, h2])
    await session.flush()
    session.add_all(
        [
            ReimbursementAllocation(
                workspace_id=test_workspace.id,
                anchor_id=a1.id,
                counterpart_id=p1.id,
                amount=Decimal("60.00"),
                created_at=t0,
            ),
            ReimbursementAllocation(
                workspace_id=test_workspace.id,
                anchor_id=b1.id,
                counterpart_id=h1.id,
                amount=Decimal("40.00"),
                created_at=t1,
            ),
            ReimbursementAllocation(
                workspace_id=test_workspace.id,
                anchor_id=a2.id,
                counterpart_id=h2.id,
                amount=Decimal("60.00"),
                created_at=t0,
            ),
            ReimbursementAllocation(
                workspace_id=test_workspace.id,
                anchor_id=b2.id,
                counterpart_id=h2.id,
                amount=Decimal("40.00"),
                created_at=t1,
            ),
        ]
    )
    await session.commit()

    # Process P1 and H2 BEFORE A1 and A2 flip direction in the same sync!
    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-reimb-cap",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "p1-posted",
                            "replaces_external_id": "h1-hold",
                            "description": "P1",
                            "amount": "60.00",
                            "date": "2026-11-02",
                            "type": "credit",
                            "status": "posted",
                        },
                        {
                            "external_id": "h2-posted",
                            "replaces_external_id": "h2-hold",
                            "description": "H2",
                            "amount": "60.00",
                            "date": "2026-11-02",
                            "type": "credit",
                            "status": "posted",
                        },
                        {
                            "external_id": "a1-posted",
                            "replaces_external_id": "a1-hold",
                            "description": "A1 flipped",
                            "amount": "60.00",
                            "date": "2026-11-02",
                            "type": "credit",
                            "status": "posted",
                        },
                        {
                            "external_id": "a2-posted",
                            "replaces_external_id": "a2-hold",
                            "description": "A2 flipped",
                            "amount": "60.00",
                            "date": "2026-11-02",
                            "type": "credit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    allocs = {
        (row.anchor_id, row.counterpart_id): row.amount
        for row in (await session.execute(select(ReimbursementAllocation))).scalars().all()
    }
    assert allocs == {
        (b1.id, p1.id): Decimal("40.00"),
        (b2.id, h2.id): Decimal("40.00"),
    }


@pytest.mark.asyncio
async def test_plaid_per_account_incomplete_holdings_retains_cad_asset_and_syncs_sibling_usd(
    session: AsyncSession, test_user, test_workspace
):
    """When one brokerage account on an Item holds a cross-currency security,
    Plaid marks only that account `holdings_incomplete=True` so:
    1. Securo retains its stored CAD asset (even if moved into a custom wallet)
       and deducts its stored CAD value from the account's gross balance.
    2. Sibling complete brokerages on the same Item keep syncing holdings & trades.
    3. `parse_payload` rejects mixing `holdings_incomplete=True` with holdings for that account."""
    from app.models.asset import Asset
    from app.models.asset_group import AssetGroup
    from app.models.asset_transaction import AssetTransaction
    from app.plugins.contract import PayloadError

    with pytest.raises(PayloadError, match="holdings_incomplete"):
        parse_payload(
            {
                "contract": 1,
                "accounts": [
                    {
                        "external_id": "acc-cad",
                        "name": "CAD Brokerage",
                        "type": "investment",
                        "balance": "1400.00",
                        "currency": "CAD",
                        "holdings_incomplete": True,
                    }
                ],
                "holdings": [
                    {
                        "external_id": "acc-cad:sec-1",
                        "name": "XIU",
                        "currency": "CAD",
                        "current_value": "900.00",
                        "account_external_id": "acc-cad",
                    }
                ],
            },
            ["accounts", "holdings"],
            {},
            set(),
        )

    mod = _load_plaid_module()
    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    ctx = type(
        "Ctx",
        (),
        {
            "config": {
                "client_id": "cid",
                "environment": "sandbox",
                "enable_investments": "true",
            },
            "secrets": {"secret": "sec", "access_token": "access-sandbox-1"},
        },
    )()

    phase = {"n": 1}

    def fake_plaid(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {"institution_id": "ins_1"},
                "accounts": [
                    {
                        "account_id": "acc-cad",
                        "name": "CAD Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 1400.0, "available": None, "iso_currency_code": "CAD"},
                    },
                    {
                        "account_id": "acc-usd",
                        "name": "USD Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {
                            "current": 2000.0 if phase["n"] == 1 else 2100.0,
                            "available": None,
                            "iso_currency_code": "USD",
                        },
                    },
                ],
            }
        if url.endswith("/institutions/get_by_id"):
            return {"institution": {"name": "Dual Broker"}}
        if url.endswith("/investments/holdings/get"):
            h_accounts = [
                {
                    "account_id": "acc-cad",
                    "balances": {"current": 1400.0, "available": None, "iso_currency_code": "CAD"},
                },
                {
                    "account_id": "acc-usd",
                    "balances": {
                        "current": 2000.0 if phase["n"] == 1 else 2100.0,
                        "available": None,
                        "iso_currency_code": "USD",
                    },
                },
            ]
            if phase["n"] == 1:
                return {
                    "accounts": h_accounts,
                    "securities": [
                        {"security_id": "sec-xiu", "name": "XIU", "ticker_symbol": "XIU", "type": "etf"},
                        {"security_id": "sec-vti", "name": "VTI", "ticker_symbol": "VTI", "type": "etf"},
                    ],
                    "holdings": [
                        {
                            "account_id": "acc-cad",
                            "security_id": "sec-xiu",
                            "quantity": 30,
                            "institution_price": 30.0,
                            "institution_value": 900.0,
                            "iso_currency_code": "CAD",
                        },
                        {
                            "account_id": "acc-usd",
                            "security_id": "sec-vti",
                            "quantity": 6,
                            "institution_price": 250.0,
                            "institution_value": 1500.0,
                            "iso_currency_code": "USD",
                        },
                    ],
                }
            return {
                "accounts": h_accounts,
                "securities": [
                    {"security_id": "sec-xiu", "name": "XIU", "ticker_symbol": "XIU", "type": "etf"},
                    {"security_id": "sec-aapl", "name": "AAPL", "ticker_symbol": "AAPL", "type": "equity"},
                    {"security_id": "sec-vti", "name": "VTI", "ticker_symbol": "VTI", "type": "etf"},
                ],
                "holdings": [
                    {
                        "account_id": "acc-cad",
                        "security_id": "sec-xiu",
                        "quantity": 30,
                        "institution_price": 30.0,
                        "institution_value": 900.0,
                        "iso_currency_code": "CAD",
                    },
                    {
                        "account_id": "acc-cad",
                        "security_id": "sec-aapl",
                        "quantity": 2,
                        "institution_price": 200.0,
                        "institution_value": 400.0,
                        "iso_currency_code": "USD",
                    },
                    {
                        "account_id": "acc-usd",
                        "security_id": "sec-vti",
                        "quantity": 6.4,
                        "institution_price": 250.0,
                        "institution_value": 1600.0,
                        "iso_currency_code": "USD",
                    },
                ],
            }
        if url.endswith("/investments/transactions/get"):
            txns = [
                {
                    "investment_transaction_id": "inv-vti-1",
                    "account_id": "acc-usd",
                    "security_id": "sec-vti",
                    "date": "2026-11-01",
                    "type": "buy",
                    "quantity": 6,
                    "price": 250.0,
                    "fees": 0.0,
                }
            ]
            if phase["n"] >= 2:
                txns.append(
                    {
                        "investment_transaction_id": "inv-vti-2",
                        "account_id": "acc-usd",
                        "security_id": "sec-vti",
                        "date": "2026-11-10",
                        "type": "buy",
                        "quantity": 0.4,
                        "price": 250.0,
                        "fees": 0.0,
                    }
                )
            return {"investment_transactions": txns, "total_investment_transactions": len(txns)}
        raise AssertionError(url)

    def _plaid_provider(reply_data: dict[str, Any]) -> PluginPayloadProvider:
        payload = parse_payload(
            reply_data, ["accounts", "transactions", "bills", "holdings", "trades"], {}, set()
        )
        assert payload is not None
        return PluginPayloadProvider(provider_name("acme/plaid"), payload, {}, scope=bank.external_id)

    # Sync 1: complete holdings for both accounts.
    r1 = mod.PlaidPlugin(requester=fake_plaid).sync({"state": {}}, ctx)
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=_plaid_provider(r1["data"])
    )
    accts_1 = {
        a.external_id: a
        for a in (
            await session.execute(select(Account).where(Account.connection_id == bank.id))
        ).scalars().all()
    }
    assert accts_1["acc-cad"].balance == Decimal("500.00")
    assert accts_1["acc-usd"].balance == Decimal("500.00")

    # Move XIU into a custom manual wallet to verify metadata marker still protects it.
    custom_wallet = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="My Canadian ETFs",
        source="manual",
    )
    session.add(custom_wallet)
    await session.flush()
    xiu = (
        await session.execute(
            select(Asset).where(Asset.connection_id == bank.id, Asset.ticker == "XIU")
        )
    ).scalar_one()
    xiu.group_id = custom_wallet.id
    await session.commit()

    # Sync 2: acc-cad gets a USD stock while acc-usd updates VTI + adds a trade.
    phase["n"] = 2
    r2 = mod.PlaidPlugin(requester=fake_plaid).sync({"state": r1["state"]}, ctx)
    by_ext = {a["external_id"]: a for a in r2["data"]["accounts"]}
    assert by_ext["acc-cad"].get("holdings_incomplete") is True
    assert by_ext["acc-cad"]["auto_invested_balance"] == "1400.00"
    assert not by_ext["acc-usd"].get("holdings_incomplete")
    assert [h["ticker"] for h in r2["data"]["holdings"]] == ["VTI"]

    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=_plaid_provider(r2["data"])
    )
    accts_2 = {
        a.external_id: a
        for a in (
            await session.execute(select(Account).where(Account.connection_id == bank.id))
        ).scalars().all()
    }
    assert accts_2["acc-cad"].balance == Decimal("500.00")
    assert accts_2["acc-usd"].balance == Decimal("500.00")
    assets_2 = {
        a.ticker: a
        for a in (
            await session.execute(select(Asset).where(Asset.connection_id == bank.id))
        ).scalars().all()
    }
    assert set(assets_2) == {"XIU", "VTI"}
    assert assets_2["XIU"].is_archived is False
    assert assets_2["VTI"].is_archived is False
    assert assets_2["VTI"].units == Decimal("6.4")
    vti_trades = list(
        (
            await session.execute(
                select(AssetTransaction).where(AssetTransaction.asset_id == assets_2["VTI"].id)
            )
        )
        .scalars()
        .all()
    )
    assert len(vti_trades) == 2


@pytest.mark.asyncio
async def test_replaced_hold_merge_preserves_user_cleared_posted_category_and_splits(
    session: AsyncSession, test_user, test_workspace
):
    """If the user explicitly cleared a posted transaction's category, merging a
    pending hold (with either a single category or split category lines) must
    preserve `category_id=None` and `has_category_lines=False`."""
    from app.services.connection_service import SYNC_CATEGORY_KEY
    from app.models.transaction_category_line import TransactionCategoryLine

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-cleared-cat",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
    )
    cat_a = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Food",
        icon="utensils",
        color="#FF5500",
    )
    cat_b = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Drinks",
        icon="coffee",
        color="#00AAFF",
    )
    session.add_all([acc, cat_a, cat_b])
    await session.flush()

    # Case 1: Hold has single category, posted row had category cleared by user (USER_EDITED_KEY).
    hold_single = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-single-1",
        description="Shop 1",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_a.id,
        raw_data={USER_EDITED_KEY: True},
    )
    posted_single = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="posted-single-1",
        description="Shop 1",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="debit",
        source="sync",
        status="posted",
        category_id=None,
        raw_data={USER_EDITED_KEY: True},
    )

    # Case 2: Hold has split category lines, posted row had sync category cleared by user (SYNC_CATEGORY_KEY differs).
    hold_split = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-split-clr",
        description="Shop 2",
        amount=Decimal("30.00"),
        currency="USD",
        date=date(2026, 11, 3),
        effective_date=date(2026, 11, 3),
        type="debit",
        source="sync",
        status="pending",
        has_category_lines=True,
    )
    posted_split = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="posted-split-clr",
        description="Shop 2",
        amount=Decimal("30.00"),
        currency="USD",
        date=date(2026, 11, 4),
        effective_date=date(2026, 11, 4),
        type="debit",
        source="sync",
        status="posted",
        category_id=None,
        has_category_lines=False,
        raw_data={SYNC_CATEGORY_KEY: str(cat_a.id)},
    )
    session.add_all([hold_single, posted_single, hold_split, posted_split])
    await session.flush()
    session.add_all(
        [
            TransactionCategoryLine(
                workspace_id=test_workspace.id,
                transaction_id=hold_split.id,
                category_id=cat_a.id,
                amount=Decimal("18.00"),
                position=0,
            ),
            TransactionCategoryLine(
                workspace_id=test_workspace.id,
                transaction_id=hold_split.id,
                category_id=cat_b.id,
                amount=Decimal("12.00"),
                position=1,
            ),
        ]
    )
    await session.commit()

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-cleared-cat",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "100.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-single-1",
                            "replaces_external_id": "hold-single-1",
                            "description": "Shop 1",
                            "amount": "20.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-split-clr",
                            "replaces_external_id": "hold-split-clr",
                            "description": "Shop 2",
                            "amount": "30.00",
                            "date": "2026-11-04",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    p_single = await session.get(Transaction, posted_single.id)
    assert p_single is not None
    assert p_single.category_id is None
    assert p_single.has_category_lines is False
    assert await session.get(Transaction, hold_single.id) is None

    p_split = await session.get(Transaction, posted_split.id)
    assert p_split is not None
    assert p_split.category_id is None
    assert p_split.has_category_lines is False
    assert await session.get(Transaction, hold_split.id) is None
    split_lines = list(
        (
            await session.execute(
                select(TransactionCategoryLine).where(
                    TransactionCategoryLine.transaction_id == posted_split.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert split_lines == []


@pytest.mark.asyncio
async def test_disconnect_hold_survives_redis_renewal_failure_and_expiry_across_workers(
    session: AsyncSession, monkeypatch
):
    """If Redis renewals fail past the Redis TTL while disconnect hooks are still
    pending, the durable DB hold keeps the commit protected from cleanup by
    another worker (which has no `_LOCAL_DISCONNECT_HOLDS` entry)."""
    from app.core import redis as redis_store
    from app.plugins import runner as plugin_runner_mod
    from app.plugins import service as plugin_service

    plugin_id = "acme/plaid-hold-expiry"
    commit = "d" * 40
    removed_commits: list[tuple[str, str | None]] = []

    class _MemoryRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}
            self.sets: dict[str, set[str]] = {}
            self.fail_writes = False

        async def set(self, k: str, v: str, ex: int | None = None):
            if self.fail_writes:
                raise ConnectionError("redis down during renewal")
            self.kv[k] = v

        async def get(self, k: str):
            return self.kv.get(k)

        async def delete(self, k: str):
            self.kv.pop(k, None)

        async def sadd(self, k: str, member: str):
            if self.fail_writes:
                raise ConnectionError("redis down during renewal")
            self.sets.setdefault(k, set()).add(member)

        async def srem(self, k: str, member: str):
            if k in self.sets:
                self.sets[k].discard(member)

        async def smembers(self, k: str):
            return set(self.sets.get(k, set()))

        async def expire(self, k: str, ex: int):
            if self.fail_writes:
                raise ConnectionError("redis down during renewal")
            return True

    class _FakeRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def remove(self, pid: str, c: str | None = None):
            removed_commits.append((pid, c))

    fake_redis = _MemoryRedis()
    monkeypatch.setattr(redis_store, "get_redis", AsyncMock(return_value=fake_redis))
    monkeypatch.setattr(plugin_runner_mod, "configured", lambda: True)
    monkeypatch.setattr(plugin_runner_mod, "RunnerClient", _FakeRunnerClient)

    # Worker 1 acquires the hold (with 15 disconnect targets -> TTL > 300s) and commits.
    token = await plugin_service._acquire_disconnect_hold(
        plugin_id, commit, session=session, target_count=15
    )
    await session.commit()

    # Simulate Redis outage during renewal, followed by Redis hold expiry/eviction.
    fake_redis.fail_writes = True
    await plugin_service._renew_disconnect_holds(
        [(plugin_id, commit, token, plugin_service._disconnect_hold_ttl_seconds(15))],
        session=session,
    )
    fake_redis.fail_writes = False
    fake_redis.kv.clear()
    fake_redis.sets.clear()

    # Simulate Worker 2 (no local hold entry) attempting runner cleanup.
    saved_local = dict(plugin_service._LOCAL_DISCONNECT_HOLDS)
    plugin_service._LOCAL_DISCONNECT_HOLDS.clear()
    try:
        await plugin_service._release_code(session, plugin_id, commit)
        assert removed_commits == []
    finally:
        plugin_service._LOCAL_DISCONNECT_HOLDS.update(saved_local)

    # Once Worker 1 finishes hooks and releases the hold, cleanup removes the commit.
    await plugin_service._release_disconnect_hold(plugin_id, commit, token, session=session)
    await plugin_service._release_code(session, plugin_id, commit)
    assert removed_commits == [(plugin_id, commit)]


@pytest.mark.asyncio
async def test_closed_account_replay_checkpoint_survives_provider_external_id_rebind(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """If a closed account skips deltas under provider ID `A` at `c1`, then a
    later sync rebinds that same account row to provider ID `B` via
    `stable_external_id`, reopening must still replay from `c1` and clear
    `PENDING_REPLAY_STATE_KEY` after replaying under `B`."""
    from app.plugins import connections

    bank, pconn = await _make_plugin_bank(session, test_user, test_workspace)
    pconn.state = {"transactions_cursor": "c1"}
    closed_acc = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-old-A",
        stable_external_id="persist-shared-1",
        name="Rebind Checking",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
        is_closed=True,
        closed_at=datetime.now(timezone.utc),
    )
    session.add(closed_acc)
    await session.commit()
    closed_acc_id = closed_acc.id

    sync_calls: list[str | None] = []
    phase = {"step": 1}

    async def fake_call(_session, _conn, _method, params, _record):
        cursor = params["state"].get("transactions_cursor")
        sync_calls.append(cursor)
        if phase["step"] == 1:
            # Closed account under old ID `acc-old-A` has skipped delta at c1 -> c2.
            return (
                {
                    "state": {"transactions_cursor": "c2"},
                    "data": {
                        "contract": 1,
                        "accounts": [
                            {
                                "external_id": "acc-old-A",
                                "stable_external_id": "persist-shared-1",
                                "name": "Rebind Checking",
                                "type": "checking",
                                "balance": "100.00",
                                "currency": "USD",
                                "incremental": True,
                                "transactions": [
                                    {
                                        "external_id": "tx-missed-1",
                                        "description": "Missed Coffee",
                                        "amount": "5.00",
                                        "date": "2026-11-01",
                                        "type": "debit",
                                        "status": "posted",
                                    }
                                ],
                            }
                        ],
                    },
                },
                {"access_token": "tok-1"},
            )
        if phase["step"] == 2:
            # Provider rotates external_id A -> B while account is still closed (c2 -> c3).
            return (
                {
                    "state": {"transactions_cursor": "c3"},
                    "data": {
                        "contract": 1,
                        "accounts": [
                            {
                                "external_id": "acc-new-B",
                                "stable_external_id": "persist-shared-1",
                                "name": "Rebind Checking",
                                "type": "checking",
                                "balance": "100.00",
                                "currency": "USD",
                                "incremental": True,
                                "transactions": [
                                    {
                                        "external_id": "tx-missed-2",
                                        "description": "Missed Lunch",
                                        "amount": "12.00",
                                        "date": "2026-11-02",
                                        "type": "debit",
                                        "status": "posted",
                                    }
                                ],
                            }
                        ],
                    },
                },
                {"access_token": "tok-1"},
            )
        # Step 3: Replay from c1 delivers both missed deltas under new external_id `acc-new-B`.
        assert cursor == "c1"
        return (
            {
                "state": {"transactions_cursor": "c3"},
                "data": {
                    "contract": 1,
                    "accounts": [
                        {
                            "external_id": "acc-new-B",
                            "stable_external_id": "persist-shared-1",
                            "name": "Rebind Checking",
                            "type": "checking",
                            "balance": "83.00",
                            "currency": "USD",
                            "incremental": True,
                            "transactions": [
                                {
                                    "external_id": "tx-missed-1",
                                    "description": "Missed Coffee",
                                    "amount": "5.00",
                                    "date": "2026-11-01",
                                    "type": "debit",
                                    "status": "posted",
                                },
                                {
                                    "external_id": "tx-missed-2",
                                    "description": "Missed Lunch",
                                    "amount": "12.00",
                                    "date": "2026-11-02",
                                    "type": "debit",
                                    "status": "posted",
                                },
                            ],
                        }
                    ],
                },
            },
            {"access_token": "tok-1"},
        )

    monkeypatch.setattr(connections, "_call", fake_call)
    monkeypatch.setattr(connections.logos, "urls", AsyncMock(return_value={}))

    # Sync 1: skips delta at c1.
    await connections.sync(session, pconn)
    await session.refresh(bank)
    assert (bank.settings or {})[CLOSED_ACCOUNT_REPLAY_STATES_KEY][str(closed_acc_id)]["state"] == {
        "transactions_cursor": "c1"
    }

    # Sync 2: rebinds closed account to `acc-new-B` and keeps earliest checkpoint `c1`.
    phase["step"] = 2
    await connections.sync(session, pconn)
    await session.refresh(closed_acc)
    await session.refresh(bank)
    assert closed_acc.external_id == "acc-new-B"
    assert (bank.settings or {})[CLOSED_ACCOUNT_REPLAY_STATES_KEY][str(closed_acc_id)]["state"] == {
        "transactions_cursor": "c1"
    }

    # Reopen under `acc-new-B` -> queues `c1`.
    await account_service.reopen_account(session, closed_acc_id, test_workspace.id)
    await session.refresh(bank)
    assert CLOSED_ACCOUNT_REPLAY_STATES_KEY not in (bank.settings or {})
    assert (bank.settings or {})[PENDING_REPLAY_STATE_KEY]["state"] == {
        "transactions_cursor": "c1"
    }

    # Sync 3: replays from `c1`, imports both missed rows, and clears pending replay.
    phase["step"] = 3
    await connections.sync(session, pconn)
    await session.refresh(bank)
    assert PENDING_REPLAY_STATE_KEY not in (bank.settings or {})
    assert sync_calls == ["c1", "c2", "c1"]
    rows = list(
        (
            await session.execute(
                select(Transaction).where(
                    Transaction.account_id == closed_acc_id,
                    Transaction.source == "sync",
                )
            )
        )
        .scalars()
        .all()
    )
    assert {r.external_id for r in rows} == {"tx-missed-1", "tx-missed-2"}


@pytest.mark.asyncio
async def test_counted_holdings_excludes_reassigned_live_holding_from_incomplete_account(
    session: AsyncSession, test_user, test_workspace
):
    """When a holding previously stored in incomplete account A is reported live
    under complete account B with the same external_id, `_counted_holdings` must
    count it once under B and not deduct it a second time from A."""
    from app.models.asset import Asset
    from app.models.asset_group import AssetGroup
    from app.models.asset_value import AssetValue
    from app.providers.base import AccountData, HoldingData

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    wallet_a = AssetGroup(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Brokerage A",
        external_id=connection_service._wallet_external_id(bank.external_id, "acc-a"),
    )
    session.add(wallet_a)
    await session.flush()
    moved_asset = Asset(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        group_id=wallet_a.id,
        source=bank.provider,
        external_id="holding-shared-1",
        name="VTI",
        type="etf",
        currency="USD",
        external_metadata={connection_service._HOLDING_ACCOUNT_METADATA_KEY: "acc-a"},
    )
    session.add(moved_asset)
    await session.flush()
    session.add(
        AssetValue(
            asset_id=moved_asset.id,
            workspace_id=test_workspace.id,
            date=date(2026, 11, 1),
            amount=Decimal("500.00"),
        )
    )
    await session.commit()

    counted = await connection_service._counted_holdings(
        session,
        bank,
        [
            HoldingData(
                external_id="holding-shared-1",
                name="VTI",
                currency="USD",
                current_value=Decimal("500.00"),
                account_external_id="acc-b",
            )
        ],
        [
            AccountData(
                external_id="acc-a", name="A", type="investment", balance=Decimal("500.00"), currency="USD"
            ),
            AccountData(
                external_id="acc-b", name="B", type="investment", balance=Decimal("500.00"), currency="USD"
            ),
        ],
        incomplete_holdings_account_ids={"acc-a"},
    )
    assert [(h.account_external_id, h.value) for h in counted] == [("acc-b", Decimal("500.00"))]


@pytest.mark.asyncio
async def test_replaced_hold_handles_multiple_bills_sharing_override_due_date(
    session: AsyncSession, test_user, test_workspace
):
    """When two credit card bills share the manual override due date, settling a
    hold onto an existing posting must not raise `MultipleResultsFound`: it
    applies `effective_bill_date` and leaves `bill_id = None` (while still
    inferring `bill_id` when exactly one bill matches)."""
    from app.models.credit_card_bill import CreditCardBill

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    card = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-cc-dupbills",
        name="Ambiguous Bill Card",
        type="credit_card",
        currency="USD",
        balance=Decimal("100.00"),
        statement_close_day=15,
        payment_due_day=25,
    )
    session.add(card)
    await session.flush()

    shared_due = date(2026, 11, 25)
    unique_due = date(2026, 12, 25)
    bill_dup_1 = CreditCardBill(
        user_id=test_user.id,
        account_id=card.id,
        workspace_id=test_workspace.id,
        external_id="bill-dup-1",
        due_date=shared_due,
        total_amount=Decimal("50.00"),
        currency="USD",
    )
    bill_dup_2 = CreditCardBill(
        user_id=test_user.id,
        account_id=card.id,
        workspace_id=test_workspace.id,
        external_id="bill-dup-2",
        due_date=shared_due,
        total_amount=Decimal("50.00"),
        currency="USD",
    )
    bill_unique = CreditCardBill(
        user_id=test_user.id,
        account_id=card.id,
        workspace_id=test_workspace.id,
        external_id="bill-unique-1",
        due_date=unique_due,
        total_amount=Decimal("40.00"),
        currency="USD",
    )
    session.add_all([bill_dup_1, bill_dup_2, bill_unique])

    hold_dup = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="hold-dup-bill",
        source="sync",
        status="pending",
        description="Cafe Dup",
        original_description="Cafe Dup",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 11, 10),
        effective_date=shared_due,
        effective_bill_date=shared_due,
        type="debit",
    )
    posted_dup = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="posted-dup-bill",
        source="sync",
        status="posted",
        description="Cafe Dup",
        original_description="Cafe Dup",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 11, 11),
        effective_date=date(2026, 11, 11),
        type="debit",
    )
    hold_uniq = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="hold-uniq-bill",
        source="sync",
        status="pending",
        description="Cafe Uniq",
        original_description="Cafe Uniq",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 20),
        effective_date=unique_due,
        effective_bill_date=unique_due,
        type="debit",
    )
    posted_uniq = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        external_id="posted-uniq-bill",
        source="sync",
        status="posted",
        description="Cafe Uniq",
        original_description="Cafe Uniq",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 21),
        effective_date=date(2026, 11, 21),
        type="debit",
    )
    session.add_all([hold_dup, posted_dup, hold_uniq, posted_uniq])
    await session.commit()

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-cc-dupbills",
                    "name": "Ambiguous Bill Card",
                    "type": "credit_card",
                    "balance": "100.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-dup-bill",
                            "replaces_external_id": "hold-dup-bill",
                            "description": "Cafe Dup",
                            "amount": "15.00",
                            "date": "2026-11-11",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-uniq-bill",
                            "replaces_external_id": "hold-uniq-bill",
                            "description": "Cafe Uniq",
                            "amount": "20.00",
                            "date": "2026-11-21",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    refreshed_dup = await session.get(Transaction, posted_dup.id)
    assert refreshed_dup is not None
    assert refreshed_dup.effective_bill_date == shared_due
    assert refreshed_dup.effective_date == shared_due
    assert refreshed_dup.bill_id is None
    assert await session.get(Transaction, hold_dup.id) is None

    refreshed_uniq = await session.get(Transaction, posted_uniq.id)
    assert refreshed_uniq is not None
    assert refreshed_uniq.effective_bill_date == unique_due
    assert refreshed_uniq.effective_date == unique_due
    assert refreshed_uniq.bill_id == bill_unique.id
    assert await session.get(Transaction, hold_uniq.id) is None


@pytest.mark.asyncio
async def test_replaced_hold_keeps_cleared_posted_payee_and_preserves_flag_reminder(
    session: AsyncSession, test_user, test_workspace
):
    """1. An explicitly cleared payee on a posted row stays empty when the
    replaced pending hold carries a payee, while an untouched payee still
    receives the hold's payee even after an unrelated category edit.
    2. A flag and reminder (`is_flagged`, `flag_due_date`, `flag_note`) on the
    pending hold move onto an unflagged posting without overwriting an existing
    posting's own flag."""
    from app.models.payee import Payee
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-payee-flag",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("200.00"),
    )
    payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Corner Shop")
    cat = Category(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Misc",
        icon="tag",
        color="#64748B",
    )
    session.add_all([acc, payee, cat])
    await session.flush()

    # Pair 1: posted row has payee cleared by user; hold has payee + flag reminder.
    hold_1 = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-pf-1",
        source="sync",
        status="pending",
        description="Corner Shop 1",
        original_description="Corner Shop 1",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        payee_id=payee.id,
        is_flagged=True,
        flag_due_date=date(2026, 11, 15),
        flag_note="Request receipt",
    )
    posted_1 = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="posted-pf-1",
        source="sync",
        status="posted",
        description="Corner Shop 1",
        original_description="Corner Shop 1",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="debit",
        payee_id=payee.id,
    )
    # Pair 2: posted row has untouched empty payee, unrelated category edit, and its own flag.
    hold_2 = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-pf-2",
        source="sync",
        status="pending",
        description="Corner Shop 2",
        original_description="Corner Shop 2",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 11, 3),
        effective_date=date(2026, 11, 3),
        type="debit",
        payee_id=payee.id,
        is_flagged=True,
        flag_due_date=date(2026, 11, 18),
        flag_note="Hold reminder",
    )
    posted_2 = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="posted-pf-2",
        source="sync",
        status="posted",
        description="Corner Shop 2",
        original_description="Corner Shop 2",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 11, 4),
        effective_date=date(2026, 11, 4),
        type="debit",
        is_flagged=True,
        flag_due_date=date(2026, 11, 20),
        flag_note="Posted reminder",
    )
    session.add_all([hold_1, posted_1, hold_2, posted_2])
    await session.commit()

    # User explicitly clears payee on posted_1 and edits only category on posted_2.
    await transaction_service.update_transaction(
        session, posted_1.id, test_workspace.id, test_user.id, TransactionUpdate(payee_id=None)
    )
    await transaction_service.update_transaction(
        session, posted_2.id, test_workspace.id, test_user.id, TransactionUpdate(category_id=cat.id)
    )

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-payee-flag",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "200.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-pf-1",
                            "replaces_external_id": "hold-pf-1",
                            "description": "Corner Shop 1",
                            "amount": "10.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-pf-2",
                            "replaces_external_id": "hold-pf-2",
                            "description": "Corner Shop 2",
                            "amount": "15.00",
                            "date": "2026-11-04",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    p1 = await session.get(Transaction, posted_1.id)
    assert p1 is not None
    assert p1.payee_id is None
    assert p1.is_flagged is True
    assert p1.flag_due_date == date(2026, 11, 15)
    assert p1.flag_note == "Request receipt"
    assert await session.get(Transaction, hold_1.id) is None

    p2 = await session.get(Transaction, posted_2.id)
    assert p2 is not None
    assert p2.payee_id == payee.id
    assert p2.is_flagged is True
    assert p2.flag_due_date == date(2026, 11, 20)
    assert p2.flag_note == "Posted reminder"
    assert await session.get(Transaction, hold_2.id) is None


@pytest.mark.asyncio
async def test_counted_holdings_no_snapshot_uses_marker_and_excludes_withdrawn_cross_account(
    session: AsyncSession, test_user, test_workspace
):
    """1. When Plaid omits all holdings (`holdings=None`), `_counted_holdings`
       still attributes an asset moved into a custom wallet via its stored
       account metadata marker so brokerage cash is not overstated.
    2. When a mixed snapshot reports a stored holding of incomplete account A as
       withdrawn under complete account B, `_counted_holdings` excludes it from
       A's retained holdings so A's balance is not understated."""
    from app.models.asset import Asset
    from app.models.asset_group import AssetGroup
    from app.models.asset_value import AssetValue
    from app.providers.base import AccountData, HoldingData
    from app.services.connection_service import (
        _HOLDING_ACCOUNT_METADATA_KEY,
        _counted_holdings,
        _resolve_auto_invested_deductions,
    )

    bank = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider=provider_name("acme/plaid"),
        external_id="plugin:plaid-marker-test",
        institution_name="Plaid",
        credentials={},
        status="active",
    )
    custom_wallet = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Custom CAD Wallet",
        source="manual",
    )
    session.add_all([bank, custom_wallet])
    await session.flush()

    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        group_id=custom_wallet.id,
        name="XIU ETF",
        type="etf",
        currency="CAD",
        source=bank.provider,
        external_id="holding-xiu-1",
        external_metadata={_HOLDING_ACCOUNT_METADATA_KEY: "acc-cad"},
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetValue(
            id=uuid.uuid4(),
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            date=date(2026, 11, 1),
            amount=Decimal("900.00"),
        )
    )
    await session.commit()

    accounts_data = [
        AccountData(
            external_id="acc-cad",
            name="CAD Brokerage",
            type="investment",
            balance=Decimal("1400.00"),
            currency="CAD",
            auto_invested_balance=Decimal("1400.00"),
        ),
        AccountData(
            external_id="acc-usd",
            name="USD Brokerage",
            type="investment",
            balance=Decimal("500.00"),
            currency="USD",
        ),
    ]

    # 1. No-snapshot branch (`holdings=None`): marker attributes CAD 900 to acc-cad.
    deductions = await _resolve_auto_invested_deductions(
        session, bank, None, accounts_data
    )
    assert deductions == {"acc-cad": Decimal("900.00")}

    # 2. Mixed snapshot where `holding-xiu-1` is reported withdrawn under complete acc-usd:
    # must NOT be counted as retained under incomplete acc-cad.
    counted = await _counted_holdings(
        session,
        bank,
        [
            HoldingData(
                external_id="holding-xiu-1",
                name="XIU ETF",
                asset_type="etf",
                currency="CAD",
                current_value=Decimal("0.00"),
                account_external_id="acc-usd",
                is_withdrawn=True,
            )
        ],
        accounts_data,
        incomplete_holdings_account_ids={"acc-cad"},
    )
    assert counted == []


@pytest.mark.asyncio
async def test_replaced_hold_category_rename_explicit_payee_clear_and_receipt_link(
    session: AsyncSession, test_user, test_workspace
):
    """When a replaced pending hold merges into an existing posted row:
    1. A description-only rename on the posted row does NOT block the hold's
       user-chosen category from transferring, while an explicit category edit
       on the posted row DOES block it.
    2. An explicit payee clear on the hold clears an automatic payee on the
       posting, while an untouched empty hold keeps the posting's automatic payee.
    3. A confirmed receipt (`DocumentExtraction`) linked to the hold stays
       linked to the surviving posted row (both FK column and `confirmed` JSON)."""
    from app.models.category import Category
    from app.models.document_extraction import DocumentExtraction
    from app.models.payee import Payee
    from app.models.transaction import USER_EDITED_CATEGORY_KEY, USER_EDITED_PAYEE_KEY
    from app.schemas.transaction import TransactionUpdate
    from app.services import transaction_service

    bank = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider=provider_name("acme/plaid"),
        external_id="plugin:plaid-hold-cat-payee-receipt",
        institution_name="Plaid",
        credentials={},
        status="active",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-reconcile-r2",
        name="Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="USD",
    )
    cat_hold = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Dining Hold",
        icon="utensils",
        color="#ef4444",
    )
    cat_rule = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Auto Rule",
        icon="tag",
        color="#3b82f6",
    )
    cat_posted_user = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Posted User Cat",
        icon="tag",
        color="#10b981",
    )
    payee_auto = Payee(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Corner Cafe",
    )
    session.add_all([bank, account, cat_hold, cat_rule, cat_posted_user, payee_auto])
    await session.flush()

    # Pair 1: Posted row renamed only (not category-edited); hold has user category,
    # explicitly cleared payee, and a confirmed receipt extraction.
    hold_1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-r2-1",
        description="Cafe Hold",
        original_description="Cafe Hold",
        amount=Decimal("18.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_rule.id,
        payee_id=payee_auto.id,
        raw_data={
            connection_service.SYNC_CATEGORY_KEY: str(cat_rule.id),
            connection_service.SYNC_PAYEE_KEY: str(payee_auto.id),
        },
    )
    posted_1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-r2-1",
        description="Cafe Posted",
        original_description="Cafe Posted",
        amount=Decimal("18.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_rule.id,
        payee_id=payee_auto.id,
        raw_data={},
    )
    # Pair 2: Posted row has explicit user category; hold is untouched empty payee.
    hold_2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-r2-2",
        description="Shop Hold",
        original_description="Shop Hold",
        amount=Decimal("25.00"),
        currency="USD",
        date=date(2026, 11, 3),
        effective_date=date(2026, 11, 3),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_hold.id,
        payee_id=None,
        raw_data={USER_EDITED_CATEGORY_KEY: True},
    )
    posted_2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-r2-2",
        description="Shop Posted",
        original_description="Shop Posted",
        amount=Decimal("25.00"),
        currency="USD",
        date=date(2026, 11, 4),
        effective_date=date(2026, 11, 4),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_rule.id,
        payee_id=payee_auto.id,
        raw_data={},
    )
    receipt = DocumentExtraction(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind="receipt",
        status="done",
        filename="cafe.jpg",
        content_type="image/jpeg",
        size=1024,
        sha256="a" * 64,
        storage_key=f"{test_workspace.id}/receipts/cafe.jpg",
        transaction_id=hold_1.id,
        confirmed={"action": "attach", "transaction_id": str(hold_1.id)},
    )
    session.add_all([hold_1, posted_1, hold_2, posted_2, receipt])
    await session.commit()

    # User picks category & clears payee on hold_1; renames posted_1 only; picks category on posted_2.
    await transaction_service.update_transaction(
        session, hold_1.id, test_workspace.id, test_user.id,
        TransactionUpdate(category_id=cat_hold.id, payee_id=None),
    )
    await transaction_service.update_transaction(
        session, posted_1.id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Team Coffee"),
    )
    await transaction_service.update_transaction(
        session, posted_2.id, test_workspace.id, test_user.id,
        TransactionUpdate(category_id=cat_posted_user.id),
    )

    from app.models.transaction import USER_EDITED_DESCRIPTION_KEY

    await session.refresh(posted_1)
    await session.refresh(posted_2)
    assert (posted_1.raw_data or {}).get(USER_EDITED_DESCRIPTION_KEY) is True
    assert (posted_2.raw_data or {}).get(USER_EDITED_CATEGORY_KEY) is True

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-reconcile-r2",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-r2-1",
                            "replaces_external_id": "hold-r2-1",
                            "description": "Cafe Posted",
                            "amount": "18.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-r2-2",
                            "replaces_external_id": "hold-r2-2",
                            "description": "Shop Posted",
                            "amount": "25.00",
                            "date": "2026-11-04",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    p1 = await session.get(Transaction, posted_1.id)
    assert p1 is not None
    assert p1.description == "Team Coffee"
    assert p1.category_id == cat_hold.id
    assert p1.payee_id is None
    assert (p1.raw_data or {}).get(USER_EDITED_CATEGORY_KEY) is True
    assert (p1.raw_data or {}).get(USER_EDITED_PAYEE_KEY) is True
    assert await session.get(Transaction, hold_1.id) is None

    reloaded_receipt = await session.get(DocumentExtraction, receipt.id)
    assert reloaded_receipt is not None
    assert reloaded_receipt.transaction_id == posted_1.id
    assert reloaded_receipt.confirmed == {"action": "attach", "transaction_id": str(posted_1.id)}

    p2 = await session.get(Transaction, posted_2.id)
    assert p2 is not None
    assert p2.category_id == cat_posted_user.id
    assert p2.payee_id == payee_auto.id
    assert await session.get(Transaction, hold_2.id) is None


@pytest.mark.asyncio
async def test_reconcile_replaced_hold_keeps_hold_category_when_provider_echoes_posted_rename(
    session: AsyncSession, test_user, test_workspace
):
    """Renaming a synced posting stamps `USER_EDITED_DESCRIPTION_KEY`. Even if
    the provider later echoes that exact text (making `description == original_description`),
    reconciling a replaced hold must still transfer the hold's user category
    instead of misreading `USER_EDITED_KEY` as category provenance, while an
    explicit category clear on a renamed posting stays authoritative."""
    from app.models.transaction import (
        USER_EDITED_CATEGORY_KEY,
        USER_EDITED_DESCRIPTION_KEY,
    )

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    cat_hold = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Dining Echo",
    )
    cat_initial = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="General Echo",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-echo-rename",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("500.00"),
    )
    session.add_all([cat_hold, cat_initial, account])
    await session.flush()

    hold_1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-echo-1",
        description="Cafe Hold",
        original_description="Cafe Hold",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_hold.id,
        raw_data={USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True},
    )
    posted_1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-echo-1",
        description="CARD PURCHASE 1234",
        original_description="CARD PURCHASE 1234",
        amount=Decimal("20.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_initial.id,
        raw_data={},
    )
    hold_2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-echo-2",
        description="Bakery Hold",
        original_description="Bakery Hold",
        amount=Decimal("12.00"),
        currency="USD",
        date=date(2026, 11, 1),
        effective_date=date(2026, 11, 1),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_hold.id,
        raw_data={USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True},
    )
    posted_2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-echo-2",
        description="BAKERY POS",
        original_description="BAKERY POS",
        amount=Decimal("12.00"),
        currency="USD",
        date=date(2026, 11, 2),
        effective_date=date(2026, 11, 2),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_initial.id,
        raw_data={},
    )
    session.add_all([hold_1, posted_1, hold_2, posted_2])
    await session.commit()

    # User renames posted_1 only; user renames posted_2 AND explicitly clears its category.
    await transaction_service.update_transaction(
        session, posted_1.id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Corner Bistro"),
    )
    await transaction_service.update_transaction(
        session, posted_2.id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Artisan Bakery", category_id=None),
    )

    # Sync 1: provider echoes the exact renamed text on both posted rows so
    # `original_description` becomes equal to `description`.
    prov_echo = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-echo-rename",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-echo-1",
                            "description": "Corner Bistro",
                            "amount": "20.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-echo-2",
                            "description": "Artisan Bakery",
                            "amount": "12.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov_echo
    )
    p1_mid = await session.get(Transaction, posted_1.id, populate_existing=True)
    assert p1_mid is not None
    assert p1_mid.description == p1_mid.original_description == "Corner Bistro"
    assert (p1_mid.raw_data or {}).get(USER_EDITED_DESCRIPTION_KEY) is True

    # Sync 2: provider sends a new description and links the holds via `replaces_external_id`.
    prov_settle = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-echo-rename",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-echo-1",
                            "replaces_external_id": "hold-echo-1",
                            "description": "CORNER BISTRO #004",
                            "amount": "20.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-echo-2",
                            "replaces_external_id": "hold-echo-2",
                            "description": "ARTISAN BAKERY #009",
                            "amount": "12.00",
                            "date": "2026-11-02",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov_settle
    )

    p1 = await session.get(Transaction, posted_1.id, populate_existing=True)
    p2 = await session.get(Transaction, posted_2.id, populate_existing=True)
    assert p1 is not None and p2 is not None
    assert p1.description == "Corner Bistro"
    assert p1.category_id == cat_hold.id
    assert (p1.raw_data or {}).get(USER_EDITED_CATEGORY_KEY) is True
    assert p2.description == "Artisan Bakery"
    assert p2.category_id is None
    assert await session.get(Transaction, hold_1.id) is None
    assert await session.get(Transaction, hold_2.id) is None


@pytest.mark.asyncio
async def test_automatic_category_fallback_does_not_mark_hold_as_user_edited_unlike_accept(
    session: AsyncSession, test_user, test_workspace
):
    """Automatic bulk category application (`origin='automatic'`, used by
    `category_fallback_service._apply`) must not mark synced holds as
    user-edited, whereas `origin='user'` (manual edits and accepted
    suggestions) must record user-edit markers."""
    from app.models.transaction import SYNC_CATEGORY_KEY, USER_EDITED_CATEGORY_KEY

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    cat_auto_hold = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Auto Fallback",
    )
    cat_accepted = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="User Accepted",
    )
    cat_posted = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Posted Rule",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-origin-bulk",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("500.00"),
    )
    session.add_all([cat_auto_hold, cat_accepted, cat_posted, account])
    await session.flush()

    hold_auto = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-origin-auto",
        description="Coffee Auto",
        original_description="Coffee Auto",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=None,
        raw_data={SYNC_CATEGORY_KEY: ""},
    )
    posted_auto = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-origin-auto",
        description="Coffee Auto",
        original_description="Coffee Auto",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 11, 6),
        effective_date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_posted.id,
        raw_data={},
    )
    hold_user = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-origin-user",
        description="Coffee Accepted",
        original_description="Coffee Accepted",
        amount=Decimal("14.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=None,
        raw_data={SYNC_CATEGORY_KEY: ""},
    )
    posted_user = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-origin-user",
        description="Coffee Accepted",
        original_description="Coffee Accepted",
        amount=Decimal("14.00"),
        currency="USD",
        date=date(2026, 11, 6),
        effective_date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_posted.id,
        raw_data={},
    )
    session.add_all([hold_auto, posted_auto, hold_user, posted_user])
    await session.commit()

    await transaction_service.bulk_update_category(
        session,
        test_workspace.id,
        [hold_auto.id],
        cat_auto_hold.id,
        only_uncategorized=True,
        origin="automatic",
    )
    await transaction_service.bulk_update_category(
        session,
        test_workspace.id,
        [hold_user.id],
        cat_accepted.id,
        only_uncategorized=True,
        origin="user",
    )

    h_auto = await session.get(Transaction, hold_auto.id, populate_existing=True)
    h_user = await session.get(Transaction, hold_user.id, populate_existing=True)
    assert h_auto is not None and h_user is not None
    assert h_auto.category_id == cat_auto_hold.id
    assert (h_auto.raw_data or {}).get(SYNC_CATEGORY_KEY) == str(cat_auto_hold.id)
    assert not (h_auto.raw_data or {}).get(USER_EDITED_KEY)
    assert not (h_auto.raw_data or {}).get(USER_EDITED_CATEGORY_KEY)
    assert h_user.category_id == cat_accepted.id
    assert (h_user.raw_data or {}).get(SYNC_CATEGORY_KEY) == ""
    assert (h_user.raw_data or {}).get(USER_EDITED_KEY) is True
    assert (h_user.raw_data or {}).get(USER_EDITED_CATEGORY_KEY) is True

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-origin-bulk",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-origin-auto",
                            "replaces_external_id": "hold-origin-auto",
                            "description": "Coffee Auto",
                            "amount": "10.00",
                            "date": "2026-11-06",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-origin-user",
                            "replaces_external_id": "hold-origin-user",
                            "description": "Coffee Accepted",
                            "amount": "14.00",
                            "date": "2026-11-06",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    p_auto = await session.get(Transaction, posted_auto.id, populate_existing=True)
    p_user = await session.get(Transaction, posted_user.id, populate_existing=True)
    assert p_auto is not None and p_user is not None
    assert p_auto.category_id == cat_posted.id
    assert not (p_auto.raw_data or {}).get(USER_EDITED_CATEGORY_KEY)
    assert p_user.category_id == cat_accepted.id
    assert (p_user.raw_data or {}).get(USER_EDITED_CATEGORY_KEY) is True


@pytest.mark.asyncio
async def test_attach_receipt_commits_atomically_and_releases_claim_on_deleted_hold(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """`attach_receipt` commits the `TransactionAttachment` row and
    `extraction.transaction_id` atomically. If a concurrent settlement deletes
    the target hold and raises `IntegrityError` at commit time, the uploaded
    blob is removed, the attachment row is rolled back, the claim is released,
    and retrying against the surviving posted row attaches cleanly without
    duplicates."""
    from sqlalchemy.exc import IntegrityError

    from app.models.document_extraction import DocumentExtraction
    from app.models.transaction_attachment import TransactionAttachment
    from app.providers.storage import StoredFile
    from app.services import document_extraction_service

    class FakeStorage:
        def __init__(self) -> None:
            self.blobs: dict[str, bytes] = {}
            self.deleted: list[str] = []

        async def upload(self, key: str, data: bytes, content_type: str) -> StoredFile:
            self.blobs[key] = data
            return StoredFile(storage_key=key, content_type=content_type, size=len(data))

        async def download(self, key: str) -> bytes:
            return self.blobs[key]

        async def delete(self, key: str) -> None:
            self.deleted.append(key)
            self.blobs.pop(key, None)

    storage = FakeStorage()
    monkeypatch.setattr("app.services.attachment_service.get_storage_provider", lambda: storage)
    monkeypatch.setattr("app.services.document_extraction_service.get_storage_provider", lambda: storage)

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("500.00"),
    )
    session.add(account)
    await session.flush()

    hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Hold",
        amount=Decimal("18.00"),
        currency="USD",
        date=date(2026, 11, 7),
        effective_date=date(2026, 11, 7),
        type="debit",
        source="sync",
        status="pending",
    )
    posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Posted",
        amount=Decimal("18.00"),
        currency="USD",
        date=date(2026, 11, 8),
        effective_date=date(2026, 11, 8),
        type="debit",
        source="sync",
        status="posted",
    )
    receipt_key = f"{test_workspace.id}/receipts/orig.jpg"
    storage.blobs[receipt_key] = b"\xff\xd8\xffreceipt-bytes"
    extraction = DocumentExtraction(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind="receipt",
        status="done",
        filename="receipt.jpg",
        content_type="image/jpeg",
        size=len(storage.blobs[receipt_key]),
        sha256="b" * 64,
        storage_key=receipt_key,
    )
    session.add_all([hold, posted, extraction])
    await session.commit()

    ws_id = test_workspace.id
    uid = test_user.id
    hold_id = hold.id
    posted_id = posted.id
    extraction_id = extraction.id

    # Simulate settlement deleting the hold right before the combined commit lands:
    # the first commit (inside _claim_receipt) succeeds, the second commit (attachment + link)
    # raises IntegrityError.
    real_commit = session.commit
    commit_count = 0
    observed_at_commit: list[tuple[bool, uuid.UUID | None]] = []

    async def _fail_second_commit():
        nonlocal commit_count
        commit_count += 1
        if commit_count == 2:
            # Verify both the staged attachment row and the extraction link are
            # in this single combined commit (fails if upload_attachment
            # committed separately before extraction.transaction_id was set).
            staged_att = await session.scalar(
                select(TransactionAttachment).where(
                    TransactionAttachment.transaction_id == hold_id
                )
            )
            staged_ext = await session.get(DocumentExtraction, extraction_id)
            observed_at_commit.append(
                (staged_att is not None, staged_ext.transaction_id if staged_ext else None)
            )
            raise IntegrityError("INSERT/UPDATE FK violation", {}, Exception("fk"))
        return await real_commit()

    monkeypatch.setattr(session, "commit", _fail_second_commit)

    with pytest.raises(document_extraction_service.ExtractionError) as exc_info:
        await document_extraction_service.attach_receipt(
            session, ws_id, uid, extraction_id, hold_id
        )
    assert exc_info.value.code == "not_found"
    assert exc_info.value.status == 404
    assert observed_at_commit == [(True, hold_id)]

    monkeypatch.setattr(session, "commit", real_commit)

    # No attachment row survived, the orphaned blob was deleted, and the claim was released.
    atts_after_fail = (
        await session.scalars(
            select(TransactionAttachment).where(
                TransactionAttachment.workspace_id == ws_id
            )
        )
    ).all()
    assert atts_after_fail == []
    assert len(storage.deleted) == 1
    assert set(storage.blobs.keys()) == {receipt_key}
    reloaded = await session.get(DocumentExtraction, extraction_id, populate_existing=True)
    assert reloaded is not None
    assert reloaded.confirmed_at is None
    assert reloaded.transaction_id is None

    # Retrying against the surviving posted row commits exactly one attachment + link.
    attached = await document_extraction_service.attach_receipt(
        session, ws_id, uid, extraction_id, posted_id
    )
    assert attached.transaction_id == posted_id
    assert attached.confirmed_at is not None
    atts_after_retry = (
        await session.scalars(
            select(TransactionAttachment).where(
                TransactionAttachment.transaction_id == posted_id
            )
        )
    ).all()
    assert len(atts_after_retry) == 1


@pytest.mark.asyncio
async def test_upload_attachment_post_commit_refresh_failure_preserves_committed_file(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """If `session.commit()` succeeds in `upload_attachment` and a subsequent
    `session.refresh()` fails, the already-committed storage blob must NOT be
    deleted."""
    from app.models.transaction_attachment import TransactionAttachment
    from app.providers.storage import StoredFile
    from app.services import attachment_service

    class FakeStorage:
        def __init__(self) -> None:
            self.blobs: dict[str, bytes] = {}
            self.deleted: list[str] = []

        async def upload(self, key: str, data: bytes, content_type: str) -> StoredFile:
            self.blobs[key] = data
            return StoredFile(storage_key=key, content_type=content_type, size=len(data))

        async def delete(self, key: str) -> None:
            self.deleted.append(key)
            self.blobs.pop(key, None)

    storage = FakeStorage()
    monkeypatch.setattr("app.services.attachment_service.get_storage_provider", lambda: storage)

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("100.00"),
    )
    session.add(account)
    await session.flush()

    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Coffee",
        amount=Decimal("5.00"),
        currency="USD",
        date=date(2026, 11, 7),
        effective_date=date(2026, 11, 7),
        type="debit",
        source="sync",
        status="posted",
    )
    session.add(tx)
    await session.commit()

    async def _fail_refresh(_obj):
        raise RuntimeError("transient post-commit read failure")

    monkeypatch.setattr(session, "refresh", _fail_refresh)

    with pytest.raises(RuntimeError, match="transient post-commit read failure"):
        await attachment_service.upload_attachment(
            session,
            test_workspace.id,
            test_user.id,
            tx.id,
            "receipt.jpg",
            b"\xff\xd8\xffbytes",
        )

    assert storage.deleted == []
    assert len(storage.blobs) == 1
    saved = (
        await session.scalars(
            select(TransactionAttachment).where(TransactionAttachment.transaction_id == tx.id)
        )
    ).all()
    assert len(saved) == 1
    assert saved[0].storage_key in storage.blobs


@pytest.mark.asyncio
async def test_legacy_cleared_category_stays_cleared_after_rename_while_fresh_rename_allows_hold_category(
    session: AsyncSession, test_user, test_workspace
):
    """Renaming a legacy synced row that had only broad `USER_EDITED_KEY` (and
    a cleared blank category) must preserve its cleared-category protection when
    adding `USER_EDITED_DESCRIPTION_KEY`, whereas a description-only edit on a
    fresh synced row with a rule category still allows the hold's category
    through."""
    from app.models.transaction import (
        USER_EDITED_CATEGORY_KEY,
        USER_EDITED_DESCRIPTION_KEY,
    )
    from app.schemas.transaction import TransactionUpdate

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    cat_hold = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Dining Hold",
    )
    cat_rule = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Rule Default",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-legacy-rename",
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("500.00"),
    )
    session.add_all([cat_hold, cat_rule, account])
    await session.flush()

    # 1. Legacy row whose user cleared the category before field-specific markers existed.
    legacy_posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-legacy-cleared",
        description="Cafe Legacy",
        original_description="Cafe Legacy",
        amount=Decimal("12.00"),
        currency="USD",
        date=date(2026, 11, 6),
        effective_date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="posted",
        category_id=None,
        raw_data={USER_EDITED_KEY: True},
    )
    legacy_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-legacy-cleared",
        description="Cafe Legacy",
        original_description="Cafe Legacy",
        amount=Decimal("12.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_hold.id,
        raw_data={USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True},
    )

    # 2. Fresh row with a rule-assigned category and NO prior user edits.
    fresh_posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="posted-fresh-rename",
        description="Cafe Fresh",
        original_description="Cafe Fresh",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 11, 6),
        effective_date=date(2026, 11, 6),
        type="debit",
        source="sync",
        status="posted",
        category_id=cat_rule.id,
        raw_data={},
    )
    fresh_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-fresh-rename",
        description="Cafe Fresh",
        original_description="Cafe Fresh",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=cat_hold.id,
        raw_data={USER_EDITED_KEY: True, USER_EDITED_CATEGORY_KEY: True},
    )
    session.add_all([legacy_posted, legacy_hold, fresh_posted, fresh_hold])
    await session.commit()

    # Rename both posted rows (description-only edits).
    await transaction_service.update_transaction(
        session,
        legacy_posted.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="My Legacy Cafe"),
    )
    await transaction_service.update_transaction(
        session,
        fresh_posted.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(description="My Fresh Cafe"),
    )

    reloaded_legacy = await session.get(Transaction, legacy_posted.id, populate_existing=True)
    reloaded_fresh = await session.get(Transaction, fresh_posted.id, populate_existing=True)
    assert reloaded_legacy is not None and reloaded_fresh is not None
    assert (reloaded_legacy.raw_data or {}).get(USER_EDITED_DESCRIPTION_KEY) is True
    assert (reloaded_legacy.raw_data or {}).get(USER_EDITED_CATEGORY_KEY) is True
    assert (reloaded_fresh.raw_data or {}).get(USER_EDITED_DESCRIPTION_KEY) is True
    assert not (reloaded_fresh.raw_data or {}).get(USER_EDITED_CATEGORY_KEY)

    # Settle both holds onto their posted counterparts.
    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-legacy-rename",
                    "name": "Checking",
                    "type": "checking",
                    "balance": "500.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-legacy-cleared",
                            "replaces_external_id": "hold-legacy-cleared",
                            "description": "Cafe Legacy",
                            "amount": "12.00",
                            "date": "2026-11-06",
                            "type": "debit",
                            "status": "posted",
                        },
                        {
                            "external_id": "posted-fresh-rename",
                            "replaces_external_id": "hold-fresh-rename",
                            "description": "Cafe Fresh",
                            "amount": "15.00",
                            "date": "2026-11-06",
                            "type": "debit",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    final_legacy = await session.get(Transaction, legacy_posted.id, populate_existing=True)
    final_fresh = await session.get(Transaction, fresh_posted.id, populate_existing=True)
    assert final_legacy is not None and final_fresh is not None
    assert final_legacy.description == "My Legacy Cafe"
    assert final_legacy.category_id is None
    assert final_fresh.description == "My Fresh Cafe"
    assert final_fresh.category_id == cat_hold.id
    # Both replaced holds must actually be removed by settlement (fails if merge returned early).
    assert await session.get(Transaction, legacy_hold.id, populate_existing=True) is None
    assert await session.get(Transaction, fresh_hold.id, populate_existing=True) is None


@pytest.mark.asyncio
async def test_named_replacement_repoints_invoice_deduction_onto_surviving_posting(
    session: AsyncSession, test_user, test_workspace
):
    """When a named replacement merges a pending hold into an existing posting,
    any `InvoiceDeduction` linked to the hold must be repointed onto the
    surviving posting before the hold is deleted (ON DELETE SET NULL)."""
    from app.models.invoice import Invoice, InvoiceDeduction

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-inv-ded",
        name="Business Checking",
        type="checking",
        currency="USD",
        balance=Decimal("1000.00"),
    )
    inv = Invoice(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        direction="receivable",
        status="open",
        number=101,
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        currency="USD",
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
    )
    session.add_all([acc, inv])
    await session.flush()

    hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="hold-inv-ded",
        description="Stripe payout",
        original_description="Stripe payout",
        amount=Decimal("95.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="credit",
        source="sync",
        status="pending",
    )
    posted = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="posted-inv-ded",
        description="Stripe payout",
        original_description="Stripe payout",
        amount=Decimal("95.00"),
        currency="USD",
        date=date(2026, 11, 6),
        effective_date=date(2026, 11, 6),
        type="credit",
        source="sync",
        status="posted",
    )
    session.add_all([hold, posted])
    await session.flush()

    deduction = InvoiceDeduction(
        id=uuid.uuid4(),
        invoice_id=inv.id,
        workspace_id=test_workspace.id,
        kind="gateway_fee",
        amount=Decimal("5.00"),
        transaction_id=hold.id,
    )
    session.add(deduction)
    await session.commit()

    prov = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inv-ded",
                    "name": "Business Checking",
                    "type": "checking",
                    "balance": "1000.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [
                        {
                            "external_id": "posted-inv-ded",
                            "replaces_external_id": "hold-inv-ded",
                            "description": "Stripe payout",
                            "amount": "95.00",
                            "date": "2026-11-06",
                            "type": "credit",
                            "status": "posted",
                        }
                    ],
                }
            ],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov
    )

    assert await session.get(Transaction, hold.id, populate_existing=True) is None
    reloaded_ded = await session.get(InvoiceDeduction, deduction.id, populate_existing=True)
    assert reloaded_ded is not None
    assert reloaded_ded.transaction_id == posted.id


@pytest.mark.asyncio
async def test_automatic_bulk_category_skips_user_cleared_sync_hold(
    session: AsyncSession, test_user, test_workspace
):
    """`bulk_update_category(..., origin='automatic')` must skip synced holds
    whose category was explicitly cleared by the user (`USER_EDITED_CATEGORY_KEY`)
    while still categorizing untouched blank holds."""
    from app.models.transaction import SYNC_CATEGORY_KEY, USER_EDITED_CATEGORY_KEY

    cat_auto = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Auto Dining",
    )
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        currency="USD",
        balance=Decimal("200.00"),
    )
    session.add_all([cat_auto, account])
    await session.flush()

    cleared_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-cleared-by-user",
        description="Cafe Cleared",
        original_description="Cafe Cleared",
        amount=Decimal("9.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=None,
        raw_data={
            SYNC_CATEGORY_KEY: "",
            USER_EDITED_KEY: True,
            USER_EDITED_CATEGORY_KEY: True,
        },
    )
    legacy_snapshot_cleared_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-legacy-snapshot-cleared",
        description="Cafe Legacy Cleared",
        original_description="Cafe Legacy Cleared",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=None,
        raw_data={
            SYNC_CATEGORY_KEY: str(cat_auto.id),
            USER_EDITED_KEY: True,
        },
    )
    untouched_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        external_id="hold-untouched-blank",
        description="Cafe Untouched",
        original_description="Cafe Untouched",
        amount=Decimal("11.00"),
        currency="USD",
        date=date(2026, 11, 5),
        effective_date=date(2026, 11, 5),
        type="debit",
        source="sync",
        status="pending",
        category_id=None,
        raw_data={SYNC_CATEGORY_KEY: ""},
    )
    session.add_all([cleared_hold, legacy_snapshot_cleared_hold, untouched_hold])
    await session.commit()

    updated = await transaction_service.bulk_update_category(
        session,
        test_workspace.id,
        [cleared_hold.id, legacy_snapshot_cleared_hold.id, untouched_hold.id],
        cat_auto.id,
        only_uncategorized=True,
        origin="automatic",
    )
    assert updated == 1

    reloaded_cleared = await session.get(Transaction, cleared_hold.id, populate_existing=True)
    reloaded_legacy = await session.get(
        Transaction, legacy_snapshot_cleared_hold.id, populate_existing=True
    )
    reloaded_untouched = await session.get(Transaction, untouched_hold.id, populate_existing=True)
    assert (
        reloaded_cleared is not None
        and reloaded_legacy is not None
        and reloaded_untouched is not None
    )
    assert reloaded_cleared.category_id is None
    assert (reloaded_cleared.raw_data or {}).get(SYNC_CATEGORY_KEY) == ""
    assert reloaded_legacy.category_id is None
    assert (reloaded_legacy.raw_data or {}).get(SYNC_CATEGORY_KEY) == str(cat_auto.id)
    assert reloaded_untouched.category_id == cat_auto.id
    assert (reloaded_untouched.raw_data or {}).get(SYNC_CATEGORY_KEY) == str(cat_auto.id)


@pytest.mark.asyncio
async def test_unpublished_balance_preserves_stored_account_balance_with_archived_holding(
    session: AsyncSession, test_user, test_workspace
):
    """When a provider emits `balance_published=False` (e.g. Plaid reporting
    null/null balances alongside `holdings: []`), Securo core preserves the
    exact balance it stored (including when an archived holding was not
    deducted) instead of overwriting it with zero or a stale recomputed cache,
    while explicit `0.00` still updates the balance."""
    from app.models.asset import Asset

    bank, _ = await _make_plugin_bank(session, test_user, test_workspace)
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=bank.id,
        external_id="acc-inv-unpub",
        name="Brokerage",
        type="investment",
        currency="USD",
        balance=Decimal("0.00"),
    )
    session.add(acc)
    await session.commit()

    prov1 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inv-unpub",
                    "name": "Brokerage",
                    "type": "investment",
                    "balance": "1200.00",
                    "auto_invested_balance": "1000.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [],
                }
            ],
            "holdings": [
                {
                    "external_id": "h-arch",
                    "name": "Archived Fund",
                    "type": "stock",
                    "currency": "USD",
                    "current_value": "1000.00",
                    "account_external_id": "acc-inv-unpub",
                }
            ],
        }
    )
    # Sync 1a: active $1,000 holding deducted -> $200.00 cash stored.
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov1
    )
    reloaded = await session.get(Account, acc.id, populate_existing=True)
    assert reloaded is not None and reloaded.balance == Decimal("200.00")

    # User archives the holding; Sync 1b does not deduct archived holdings -> $1,200.00 stored.
    holding_asset = await session.scalar(
        select(Asset).where(Asset.workspace_id == test_workspace.id, Asset.name == "Archived Fund")
    )
    assert holding_asset is not None
    holding_asset.is_archived = True
    await session.commit()

    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov1
    )
    reloaded = await session.get(Account, acc.id, populate_existing=True)
    assert reloaded is not None and reloaded.balance == Decimal("1200.00")

    # Sync 2: Provider reports empty holdings with `balance_published=False`
    # -> Securo keeps the exact stored $1,200.00 balance.
    prov2 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inv-unpub",
                    "name": "Brokerage",
                    "type": "investment",
                    "balance": "0.00",
                    "balance_published": False,
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [],
                }
            ],
            "holdings": [],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov2
    )
    reloaded = await session.get(Account, acc.id, populate_existing=True)
    assert reloaded is not None and reloaded.balance == Decimal("1200.00")

    # Sync 3: Explicit zero balance updates stored balance to $0.00, and a later
    # `balance_published=False` stays at $0.00 without resurrecting $1,200.00.
    prov3 = _provider(
        {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "acc-inv-unpub",
                    "name": "Brokerage",
                    "type": "investment",
                    "balance": "0.00",
                    "currency": "USD",
                    "incremental": True,
                    "transactions": [],
                }
            ],
            "holdings": [],
        }
    )
    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov3
    )
    reloaded = await session.get(Account, acc.id, populate_existing=True)
    assert reloaded is not None and reloaded.balance == Decimal("0.00")

    await connection_service.sync_connection(
        session, bank.id, test_workspace.id, test_user.id, provider=prov2
    )
    reloaded = await session.get(Account, acc.id, populate_existing=True)
    assert reloaded is not None and reloaded.balance == Decimal("0.00")
