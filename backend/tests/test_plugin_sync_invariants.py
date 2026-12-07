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
    assert pending["accounts"] == ["acc-race"]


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
                return {"holdings": holdings_value, "securities": []}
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
