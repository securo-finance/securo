"""End-to-end tests for the reference Plaid provider plugin in `examples/plugins/plaid`.

Verifies:
1. Manifest compliance and real installation/execution on the sandboxed plugin runner.
2. Full Hosted Link sign-in (`oauth_url` -> `oauth_exchange`), Update Mode reconnect,
   and ephemeral `pending_link_token` cleanup.
3. Full bank sync pipeline integration for Transactions (`/transactions/sync` with
   pagination, mutation retry, pending->posted settlement with tip change, removed holds),
   Liabilities (credit card bills, Nelnet student loans, mortgages), and Investments
   (M1 Finance holdings, buy/sell trades, and `auto_invested_balance` deduction).
4. Graceful handling of `PRODUCT_NOT_READY`, `PRODUCTS_NOT_SUPPORTED`, `ITEM_LOGIN_REQUIRED`,
   and HTTP 429 rate limiting.
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import Transaction
from app.plugins import connections, index, runner, vault
from app.plugins.manifest import parse_manifest
from app.services import account_service
from tests import test_code_plugins as code_plugins
from tests.test_code_plugins import PLUGIN, REPO, V1, _apply
from tests.test_provider_plugins import _bank, _rows

catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
sync_locks = code_plugins.sync_locks
states = code_plugins.states
ids = code_plugins.ids

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "plugins" / "plaid"


def _manifest() -> dict[str, Any]:
    return json.loads((EXAMPLE / "securo-plugin.json").read_text(encoding="utf-8"))


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("plaid_provider_example", EXAMPLE / "plaid_plugin.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(EXAMPLE.iterdir()):
            if path.is_file():
                tar.add(path, arcname=f"your-name-securo-plaid-abc/{path.name}")
    return buffer.getvalue()


@pytest.fixture
def plaid_catalog(catalog, monkeypatch):
    manifest = {**_manifest(), "id": PLUGIN, "repository": REPO}
    if not index.is_compatible(manifest["min_securo_version"]):
        monkeypatch.setattr(index, "securo_version", lambda: manifest["min_securo_version"])
    catalog.manifests[V1] = manifest
    catalog.archives[V1] = _archive()
    return catalog


class FakePlaidServer:
    """Deterministic in-memory mock of Plaid's HTTPS REST API."""

    def __init__(self, mod: ModuleType) -> None:
        self.mod = mod
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.txn_sync_cursors: list[str | None] = []
        self.removed_access_tokens: list[str] = []
        self.link_token_counter = 0
        self.sync_round = 0
        self.require_reauth = False
        self.rate_limited = False
        self.product_not_ready = False
        self.unsupported_optional = False
        self.mutate_once = False
        self.liabilities_only = False

    def __call__(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = "/" + url.split("://", 1)[1].split("/", 1)[1]
        self.calls.append((url, payload))

        if self.rate_limited:
            raise self.mod.PlaidAPIError(
                "RATE_LIMIT_EXCEEDED: slow down",
                status_code=429,
                error_type="RATE_LIMIT_EXCEEDED",
                error_code="TRANSACTIONS_LIMIT",
            )

        if endpoint == "/link/token/create":
            self.link_token_counter += 1
            tok = f"link-sandbox-{self.link_token_counter}"
            return {
                "link_token": tok,
                "hosted_link_url": f"https://hosted.plaid.com/link/{tok}",
            }

        if endpoint == "/link/token/get":
            if payload.get("link_token") == "link-sandbox-2":
                # Update Mode completed cleanly without issuing a new public_token.
                return {
                    "link_token": payload["link_token"],
                    "link_sessions": [
                        {
                            "link_session_id": "ls-update-1",
                            "finished_at": "2026-11-27T12:00:00Z",
                            "results": {"item_add_results": []},
                        }
                    ],
                }
            return {
                "link_token": payload["link_token"],
                "link_sessions": [
                    {
                        "link_session_id": "ls-init-1",
                        "finished_at": "2026-11-27T11:00:00Z",
                        "results": {
                            "item_add_results": [
                                {
                                    "public_token": "public-sandbox-xyz",
                                    "institution": {
                                        "institution_id": "ins_109508",
                                        "name": "First Platypus Bank",
                                    },
                                }
                            ]
                        },
                    }
                ],
            }

        if endpoint == "/item/public_token/exchange":
            assert payload["public_token"] == "public-sandbox-xyz"
            return {"access_token": "access-sandbox-token-1", "item_id": "item-sandbox-1"}

        if endpoint == "/item/remove":
            self.removed_access_tokens.append(str(payload.get("access_token") or ""))
            return {"request_id": "req-remove-1"}

        if self.require_reauth:
            raise self.mod.PlaidAPIError(
                "ITEM_LOGIN_REQUIRED: login expired",
                status_code=400,
                error_type="ITEM_ERROR",
                error_code="ITEM_LOGIN_REQUIRED",
            )

        if endpoint == "/accounts/get":
            if self.liabilities_only:
                return {
                    "item": {"institution_id": "ins_nelnet"},
                    "accounts": [
                        {
                            "account_id": "acc-nelnet",
                            "persistent_account_id": "persist-nelnet",
                            "name": "Nelnet Direct Subsidized",
                            "mask": "8891",
                            "type": "loan",
                            "subtype": "student",
                            "balances": {"current": 18250.40, "iso_currency_code": "USD"},
                        }
                    ],
                }
            return {
                "item": {"institution_id": "ins_109508"},
                "accounts": [
                    {
                        "account_id": "acc-chk",
                        "persistent_account_id": "persist-chk",
                        "name": "Everyday Checking",
                        "mask": "0001",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 2500.00, "available": 2450.00, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-paypal",
                        "name": "PayPal Balance",
                        "mask": "7700",
                        "type": "depository",
                        "subtype": "paypal",
                        "balances": {"current": 140.25, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-cc",
                        "name": "Sapphire Card",
                        "mask": "4242",
                        "type": "credit",
                        "subtype": "credit card",
                        "balances": {
                            "current": 320.50,
                            "available": 4500.00,
                            "limit": 5000.00,
                            "iso_currency_code": "USD",
                        },
                    },
                    {
                        "account_id": "acc-nelnet",
                        "name": "Nelnet Student Loan",
                        "mask": "8891",
                        "type": "loan",
                        "subtype": "student",
                        "balances": {"current": 18250.40, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-mort",
                        "name": "Home Mortgage",
                        "mask": "9900",
                        "type": "loan",
                        "subtype": "mortgage",
                        "balances": {"current": 285000.00, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-m1",
                        "name": "M1 Finance Individual",
                        "mask": "3311",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 2750.00, "iso_currency_code": "USD"},
                    },
                ],
            }

        if endpoint == "/institutions/get_by_id":
            name = "Nelnet" if payload.get("institution_id") == "ins_nelnet" else "First Platypus Bank"
            return {"institution": {"institution_id": payload["institution_id"], "name": name}}

        if endpoint == "/transactions/sync":
            if self.liabilities_only:
                raise self.mod.PlaidAPIError(
                    "PRODUCTS_NOT_SUPPORTED",
                    status_code=400,
                    error_type="ITEM_ERROR",
                    error_code="PRODUCTS_NOT_SUPPORTED",
                )
            if self.product_not_ready:
                raise self.mod.PlaidAPIError(
                    "PRODUCT_NOT_READY",
                    status_code=400,
                    error_type="ITEM_ERROR",
                    error_code="PRODUCT_NOT_READY",
                )
            cursor = payload.get("cursor")
            self.txn_sync_cursors.append(cursor)
            if self.mutate_once and cursor == "page-1":
                self.mutate_once = False
                raise self.mod.PlaidAPIError(
                    "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
                    status_code=400,
                    error_type="TRANSACTIONS_ERROR",
                    error_code="TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
                )
            if not cursor:
                return {
                    "added": [
                        {
                            "transaction_id": "tx-paycheck",
                            "account_id": "acc-chk",
                            "amount": -3200.00,
                            "iso_currency_code": "USD",
                            "date": "2026-11-10",
                            "name": "ACME CORP PAYROLL PPD",
                            "merchant_name": "Acme Corp",
                            "pending": False,
                            "personal_finance_category": {
                                "primary": "INCOME",
                                "detailed": "INCOME_WAGES",
                            },
                        },
                        {
                            "transaction_id": "tx-dinner-pending",
                            "account_id": "acc-cc",
                            "amount": 40.00,
                            "iso_currency_code": "USD",
                            "date": "2026-11-15",
                            "name": "BISTRO 42 AUTH",
                            "merchant_name": "Bistro 42",
                            "pending": True,
                            "personal_finance_category": {
                                "primary": "FOOD_AND_DRINK",
                                "detailed": "FOOD_AND_DRINK_RESTAURANT",
                            },
                        },
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "page-1",
                    "has_more": True,
                }
            if cursor == "page-1":
                return {
                    "added": [
                        {
                            "transaction_id": "tx-gas-hold",
                            "account_id": "acc-cc",
                            "amount": 75.00,
                            "iso_currency_code": "USD",
                            "date": "2026-11-16",
                            "name": "SHELL GAS HOLD",
                            "merchant_name": "Shell",
                            "pending": True,
                        },
                        {
                            "transaction_id": "tx-paypal-1",
                            "account_id": "acc-paypal",
                            "amount": 19.99,
                            "iso_currency_code": "USD",
                            "date": "2026-11-16",
                            "name": "PAYPAL *MERCHANT",
                            "merchant_name": "Bookshop",
                            "pending": False,
                        },
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cursor-v1",
                    "has_more": False,
                }
            if cursor == "cursor-v1":
                return {
                    "added": [
                        {
                            "transaction_id": "tx-dinner-posted",
                            "pending_transaction_id": "tx-dinner-pending",
                            "account_id": "acc-cc",
                            "amount": 48.00,
                            "iso_currency_code": "USD",
                            "date": "2026-11-17",
                            "name": "BISTRO 42 SETTLED",
                            "merchant_name": "Bistro 42",
                            "pending": False,
                            "personal_finance_category": {
                                "primary": "FOOD_AND_DRINK",
                                "detailed": "FOOD_AND_DRINK_RESTAURANT",
                            },
                        }
                    ],
                    "modified": [],
                    "removed": [
                        {"transaction_id": "tx-dinner-pending", "account_id": "acc-cc"},
                        {"transaction_id": "tx-gas-hold", "account_id": "acc-cc"},
                    ],
                    "next_cursor": "cursor-v2",
                    "has_more": False,
                }
            return {"added": [], "modified": [], "removed": [], "next_cursor": cursor, "has_more": False}

        if endpoint == "/liabilities/get":
            if self.unsupported_optional:
                raise self.mod.PlaidAPIError(
                    "PRODUCTS_NOT_SUPPORTED",
                    status_code=400,
                    error_type="ITEM_ERROR",
                    error_code="PRODUCTS_NOT_SUPPORTED",
                )
            return {
                "liabilities": {
                    "credit": [
                        {
                            "account_id": "acc-cc",
                            "minimum_payment_amount": 35.00,
                            "next_payment_due_date": "2026-12-15",
                            "last_statement_issue_date": "2026-11-18",
                            "last_statement_balance": 320.50,
                        }
                    ],
                    "student": [
                        {
                            "account_id": "acc-nelnet",
                            "origination_principal_amount": 22000.00,
                            "interest_rate_percentage": 5.05,
                            "origination_date": "2020-08-15",
                            "expected_payoff_date": "2030-08-15",
                            "next_payment_due_date": "2026-12-20",
                            "minimum_payment_amount": 233.75,
                        }
                    ],
                    "mortgage": [
                        {
                            "account_id": "acc-mort",
                            "origination_principal_amount": 320000.00,
                            "interest_rate": {"percentage": 6.125, "type": "fixed"},
                            "loan_term": "30 year",
                            "origination_date": "2023-05-01",
                            "next_payment_due_date": "2026-12-01",
                            "next_monthly_payment": 1944.36,
                        }
                    ],
                }
            }

        if endpoint == "/investments/holdings/get":
            if self.unsupported_optional:
                raise self.mod.PlaidAPIError(
                    "NO_INVESTMENT_ACCOUNTS",
                    status_code=400,
                    error_type="ITEM_ERROR",
                    error_code="NO_INVESTMENT_ACCOUNTS",
                )
            return {
                "accounts": [
                    {
                        "account_id": "acc-m1",
                        "balances": {"current": 2750.00, "iso_currency_code": "USD"},
                    }
                ],
                "securities": [
                    {
                        "security_id": "sec-vti",
                        "name": "Vanguard Total Stock Market ETF",
                        "ticker_symbol": "VTI",
                        "isin": "US9229087690",
                        "type": "etf",
                        "iso_currency_code": "USD",
                        "is_cash_equivalent": False,
                    },
                    {
                        "security_id": "sec-cash",
                        "name": "U S Dollar",
                        "type": "cash",
                        "iso_currency_code": "USD",
                        "is_cash_equivalent": True,
                    },
                ],
                "holdings": [
                    {
                        "account_id": "acc-m1",
                        "security_id": "sec-vti",
                        "quantity": 10,
                        "institution_price": 250.00,
                        "institution_value": 2500.00,
                        "cost_basis": 2300.00,
                        "iso_currency_code": "USD",
                    },
                    {
                        "account_id": "acc-m1",
                        "security_id": "sec-cash",
                        "quantity": 250,
                        "institution_price": 1.00,
                        "institution_value": 250.00,
                        "iso_currency_code": "USD",
                    },
                ],
            }

        if endpoint == "/investments/transactions/get":
            return {
                "total_investment_transactions": 2,
                "investment_transactions": [
                    {
                        "investment_transaction_id": "inv-buy-1",
                        "account_id": "acc-m1",
                        "security_id": "sec-vti",
                        "date": "2026-10-01",
                        "type": "buy",
                        "quantity": 6,
                        "price": 225.00,
                        "fees": 0,
                    },
                    {
                        "investment_transaction_id": "inv-buy-2",
                        "account_id": "acc-m1",
                        "security_id": "sec-vti",
                        "date": "2026-11-01",
                        "type": "buy",
                        "quantity": 4,
                        "price": 237.50,
                        "fees": 0,
                    },
                ],
            }

        raise AssertionError(f"Unexpected Plaid endpoint: {endpoint}")


def _wire_fake_plaid(monkeypatch, fake: FakePlaidServer) -> None:
    """Route runner calls to PlaidPlugin via MappingProxyType + JSON roundtrip, matching host.py."""
    instance = fake.mod.PlaidPlugin(requester=fake)

    async def fake_call(
        self,
        plugin_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        secrets: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        securo: dict[str, Any] | None = None,
        commit: str | None = None,
        timeout: int | None = None,
    ) -> Any:
        ctx = type(
            "Context",
            (),
            {
                "secrets": MappingProxyType(json.loads(json.dumps(secrets or {}))),
                "config": MappingProxyType(json.loads(json.dumps(config or {}))),
                "securo": MappingProxyType(json.loads(json.dumps(securo or {}))),
            },
        )()
        wire_params = json.loads(json.dumps(params or {}))
        try:
            result = getattr(instance, method)(wire_params, ctx)
            return json.loads(json.dumps(result, default=str))
        except Exception as exc:
            raise runner.PluginCallFailed(type(exc).__name__, str(exc)) from None

    monkeypatch.setattr(runner.RunnerClient, "call", fake_call)


def test_plaid_manifest_is_valid_provider_plugin():
    manifest = parse_manifest(_manifest())
    (integration,) = manifest.contributes.integrations
    assert manifest.has_code and integration.is_provider
    assert integration.auth == "oauth"
    assert integration.provides == ["accounts", "transactions", "bills", "holdings", "trades"]
    assert {h.host for h in manifest.network} == {"production.plaid.com", "sandbox.plaid.com"}


@pytest.mark.asyncio
async def test_plaid_installs_and_runs_in_real_runner_subprocess(
    session: AsyncSession, ids, plaid_catalog, plugin_runner, states
):
    """Installs `examples/plugins/plaid` into the real subprocess runner and
    verifies validation errors propagate cleanly without touching the network."""
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    with pytest.raises(runner.PluginCallFailed, match="environment must be 'production' or 'sandbox'"):
        await connections.create_with_oauth(
            session,
            workspace_id=workspace_id,
            user_id=user_id,
            can_write=True,
            plugin_id=PLUGIN,
            integration_key="plaid",
            name="Bad Env",
            values={"client_id": "cid", "secret": "sec-1234", "environment": "evil.example"},
            lang="en",
        )


@pytest.mark.asyncio
async def test_plaid_full_hosted_link_sync_liabilities_investments_and_update_mode(
    session: AsyncSession, ids, plaid_catalog, plugin_runner, states, monkeypatch
):
    mod = _module()
    fake = FakePlaidServer(mod)
    fake.mutate_once = True
    _wire_fake_plaid(monkeypatch, fake)

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    # 1. Start Hosted Link sign-in
    connection, link, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="plaid",
        name="Plaid All",
        values={
            "client_id": "cid-1",
            "secret": "sec-secret-99",
            "environment": "sandbox",
            "enable_investments": "true",
            "enable_liabilities": "true",
        },
        lang="en",
    )
    assert link == "https://hosted.plaid.com/link/link-sandbox-1"
    assert state is not None
    assert vault.unseal(connection.secrets)["pending_link_token"] == "link-sandbox-1"
    # Verify optional_products includes investments and liabilities
    create_call = next(p for u, p in fake.calls if u.endswith("/link/token/create"))
    assert create_call["products"] == ["transactions"]
    assert set(create_call["optional_products"]) == {"investments", "liabilities"}
    import urllib.parse

    parsed_redirect = urllib.parse.urlsplit(create_call["hosted_link"]["completion_redirect_uri"])
    assert parsed_redirect.path.endswith("/plugins/oauth/callback")
    assert urllib.parse.parse_qs(parsed_redirect.query)["state"] == [state]

    # 2. Complete Hosted Link callback without `?code=`
    await connections.finish_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        code=None,
        state=state,
        params={"status": "success", "link_session_id": "ls-init-1"},
    )
    unsealed = vault.unseal(connection.secrets)
    assert unsealed["access_token"] == "access-sandbox-token-1"
    assert unsealed["item_id"] == "item-sandbox-1"
    assert "pending_link_token" not in unsealed
    assert connection.state["institution_name"] == "First Platypus Bank"

    # 3. Initial sync (exercises mutation retry, multi-page transactions, liabilities, investments)
    await connections.sync(session, connection)
    assert (connection.status, connection.last_error) == ("active", None)
    assert connection.state["transactions_cursor"] == "cursor-v1"
    # Plaid requires mutation recovery to restart the full pull from the original
    # cursor (no cursor -> page-1 [mutated] -> no cursor -> page-1).
    assert fake.txn_sync_cursors == [None, "page-1", None, "page-1"]

    bank = await _bank(session, connection)
    bank_id = bank.id
    assert bank.status == "active"
    assert bank.last_sync_at is not None

    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_id)}
    assert set(accounts) == {"acc-chk", "acc-paypal", "acc-cc", "acc-nelnet", "acc-mort", "acc-m1"}

    # Checking & PayPal wallet
    chk = accounts["acc-chk"]
    assert (chk.type, chk.balance, chk.masked_number, chk.stable_external_id) == (
        "checking",
        Decimal("2500.00"),
        "0001",
        "persist-chk",
    )
    assert accounts["acc-paypal"].type == "wallet"
    assert accounts["acc-paypal"].balance == Decimal("140.25")

    # Checking paycheck sign inverted from Plaid -3200 -> credit 3200
    (paycheck,) = [
        t for t in await _rows(session, Transaction, account_id=chk.id) if t.source == "sync"
    ]
    assert (paycheck.type, paycheck.amount, paycheck.payee) == ("credit", Decimal("3200.00"), "Acme Corp")
    assert paycheck.notes == "ACME CORP PAYROLL PPD"

    # Credit card: balance uses balances.current (320.50), NOT limit - available (500.00)!
    cc = accounts["acc-cc"]
    assert (cc.type, cc.balance, cc.credit_limit, cc.payment_due_day, cc.statement_close_day, cc.minimum_payment) == (
        "credit_card",
        Decimal("320.50"),
        Decimal("5000.00"),
        15,
        18,
        Decimal("35.00"),
    )
    (bill,) = await _rows(session, CreditCardBill, account_id=cc.id)
    assert bill.total_amount == Decimal("320.50")
    assert bill.due_date.isoformat() == "2026-12-15"

    # Nelnet student loan & mortgage terms (only Plaid-established schedule fields)
    nelnet = accounts["acc-nelnet"]
    assert (nelnet.type, nelnet.balance, nelnet.loan_kind) == ("loan", Decimal("18250.40"), "student")
    assert nelnet.loan_original_amount == Decimal("22000.00")
    assert nelnet.loan_interest_rate == Decimal("5.05")
    assert nelnet.loan_rate_period == "yearly_nominal"
    assert nelnet.loan_term_months is None
    assert nelnet.loan_first_payment_date is None
    assert nelnet.payment_due_day == 20
    assert nelnet.minimum_payment == Decimal("233.75")

    mort = accounts["acc-mort"]
    assert (mort.type, mort.loan_kind, mort.loan_term_months, mort.loan_amortization) == (
        "loan",
        "mortgage",
        360,
        "price",
    )
    assert mort.loan_first_payment_date is None
    assert mort.loan_interest_rate == Decimal("6.125")

    # M1 Finance investment account: 2750 total - 2500 VTI holding = 250 cash residual!
    m1 = accounts["acc-m1"]
    assert m1.type == "investment"
    assert m1.balance == Decimal("250.00")
    (vti,) = await _rows(session, Asset, connection_id=bank.id)
    assert vti.ticker == "VTI"
    assert vti.isin == "US9229087690"
    assert vti.units == Decimal("10")
    trades = await _rows(session, AssetTransaction, asset_id=vti.id)
    assert sorted(t.external_id for t in trades) == ["inv-buy-1", "inv-buy-2"]

    # 4. Second incremental sync: dinner settles with tip (40 -> 48) and gas hold is removed
    cc_id = cc.id
    cc_txns_before = {
        t.external_id: t for t in await _rows(session, Transaction, account_id=cc_id) if t.source == "sync"
    }
    assert set(cc_txns_before) == {"tx-dinner-pending", "tx-gas-hold"}
    dinner_id = cc_txns_before["tx-dinner-pending"].id

    await connections.sync(session, connection)
    assert connection.state["transactions_cursor"] == "cursor-v2"
    cc_txns_after = [
        t for t in await _rows(session, Transaction, account_id=cc_id) if t.source == "sync"
    ]
    assert len(cc_txns_after) == 1
    settled_dinner = cc_txns_after[0]
    assert settled_dinner.id == dinner_id
    assert settled_dinner.external_id == "tx-dinner-posted"
    assert settled_dinner.status == "posted"
    assert settled_dinner.amount == Decimal("48.00")

    # 5. ITEM_LOGIN_REQUIRED -> NeedsAuth -> Hosted Link Update Mode reconnect
    fake.require_reauth = True
    await connections.sync(session, connection)
    assert connection.status == "needs_auth"
    assert (await _bank(session, connection)).status == "expired"

    reauth_url, reauth_state = await connections.start_oauth(session, connection, user_id=user_id)
    assert reauth_url == "https://hosted.plaid.com/link/link-sandbox-2"
    last_create = [p for u, p in fake.calls if u.endswith("/link/token/create")][-1]
    assert last_create["access_token"] == "access-sandbox-token-1"
    assert "products" not in last_create
    assert last_create["additional_consented_products"] == ["investments", "liabilities"]

    fake.require_reauth = False
    await connections.finish_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        code=None,
        state=reauth_state,
        params={"status": "success", "link_session_id": "ls-update-1"},
    )
    await connections.sync(session, connection)
    assert connection.status == "active"
    assert len(await _rows(session, Account, connection_id=bank_id)) == 6


@pytest.mark.asyncio
async def test_plaid_graceful_fallbacks_for_loan_only_product_not_ready_and_rate_limit(
    session: AsyncSession, ids, plaid_catalog, plugin_runner, states, monkeypatch
):
    mod = _module()
    fake = FakePlaidServer(mod)
    fake.liabilities_only = True
    _wire_fake_plaid(monkeypatch, fake)

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    # Loan-only Nelnet connection with products="liabilities"
    connection, _, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="plaid",
        name="Nelnet",
        values={
            "client_id": "cid-1",
            "secret": "sec-secret-99",
            "environment": "sandbox",
            "products": "liabilities",
            "enable_investments": "false",
        },
        lang="en",
    )
    create_call = next(p for u, p in fake.calls if u.endswith("/link/token/create"))
    assert create_call["products"] == ["liabilities"]
    assert "optional_products" not in create_call and "transactions" not in create_call

    assert state is not None
    await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code=None, state=state, params={"status": "success"}
    )
    await connections.sync(session, connection)
    assert connection.status == "active"
    bank = await _bank(session, connection)
    assert bank.last_sync_at is not None
    (nelnet,) = await _rows(session, Account, connection_id=bank.id)
    assert nelnet.type == "loan" and nelnet.loan_kind == "student"

    # Rate limit keeps connection active with 0 failures
    fake.rate_limited = True
    await connections.sync(session, connection)
    assert connection.status == "active" and connection.failures == 0
    assert (connection.last_error or "").startswith("RateLimited")

    # Optional products returning PRODUCTS_NOT_SUPPORTED do not fail a banking sync
    fake.rate_limited = False
    fake.liabilities_only = False
    fake.unsupported_optional = True
    await connections.sync(session, connection)
    assert connection.status == "active" and connection.last_error is None


def test_plaid_executes_via_host_subprocess_with_mapping_proxy_and_json_roundtrip():
    """Executes `examples/plugins/plaid` directly through `plugin_runner/host.py`
    with `python -I -S` to verify stdlib-only isolation, MappingProxyType context,
    and JSON stdin/stdout error/result serialization."""
    host_py = Path(__file__).resolve().parents[1] / "plugin_runner" / "host.py"

    def run_host(payload: dict[str, Any]) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(host_py), str(EXAMPLE), "plaid_plugin:plugin"],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(proc.stdout)

    missing_token = run_host(
        {
            "method": "sync",
            "params": {"state": {}},
            "secrets": {"secret": "sec-1"},
            "config": {"client_id": "cid-1", "environment": "sandbox"},
            "securo": {},
        }
    )
    assert missing_token["ok"] is False
    assert missing_token["error"]["type"] == "NeedsAuth"

    exited = run_host(
        {
            "method": "oauth_exchange",
            "params": {"params": {"status": "exited"}},
            "secrets": {"access_token": "acc-1", "pending_link_token": "link-1"},
            "config": {"client_id": "cid-1", "environment": "sandbox"},
            "securo": {},
        }
    )
    assert exited["ok"] is False
    assert exited["error"]["type"] == "RuntimeError"
    assert "closed before finishing" in exited["error"]["message"]


def test_plaid_hosted_link_update_mode_exit_and_legacy_fallbacks():
    """Voluntary Hosted Link exit in Update Mode (exit.error is None) and on_exit
    must fail instead of succeeding; multi-session & on_success fallback work."""
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType(
                {"secret": "sec-1", "access_token": "access-existing", "pending_link_token": "link-upd"}
            ),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    # 1. Voluntary Update Mode exit: finished_at is set and exit.error is None.
    def exit_no_error(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert url.endswith("/link/token/get")
        return {
            "link_token": "link-upd",
            "link_sessions": [
                {
                    "link_session_id": "ls-exit",
                    "finished_at": "2026-11-27T12:00:00Z",
                    "exit": {"error": None, "metadata": {"status": "requires_credentials"}},
                    "results": {"item_add_results": []},
                }
            ],
        }

    plugin = mod.PlaidPlugin(requester=exit_no_error)
    with pytest.raises(RuntimeError, match="closed before finishing"):
        plugin.oauth_exchange({"params": {}}, ctx)

    # 2. Deprecated on_exit with error=None must also reject Update Mode.
    def legacy_on_exit(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "link_token": "link-upd",
            "link_sessions": [
                {
                    "link_session_id": "ls-old-exit",
                    "finished_at": "2026-11-27T12:00:00Z",
                    "on_exit": {"error": None, "metadata": {"status": "requires_account_selection"}},
                }
            ],
        }

    with pytest.raises(RuntimeError, match="closed before finishing"):
        mod.PlaidPlugin(requester=legacy_on_exit).oauth_exchange({"params": {}}, ctx)

    # 3. Multi-session: earlier exit followed by finished success in Update Mode succeeds;
    #    earlier finished session followed by trailing exited session rejects.
    def multi_success(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "link_token": "link-upd",
            "link_sessions": [
                {
                    "link_session_id": "ls-1",
                    "finished_at": "2026-11-27T11:55:00Z",
                    "exit": {"error": None, "metadata": {}},
                },
                {
                    "link_session_id": "ls-2",
                    "finished_at": "2026-11-27T12:00:00Z",
                    "results": {"item_add_results": []},
                },
            ],
        }

    res = mod.PlaidPlugin(requester=multi_success).oauth_exchange({"params": {}}, ctx)
    assert res["secrets"] == {"access_token": "access-existing", "pending_link_token": None}

    def multi_trailing_exit(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "link_token": "link-upd",
            "link_sessions": [
                {"link_session_id": "ls-1", "finished_at": "2026-11-27T11:55:00Z", "results": {"item_add_results": []}},
                {"link_session_id": "ls-2", "finished_at": "2026-11-27T12:00:00Z", "exit": {"error": None, "metadata": {}}},
            ],
        }

    with pytest.raises(RuntimeError, match="closed before finishing"):
        mod.PlaidPlugin(requester=multi_trailing_exit).oauth_exchange({"params": {}}, ctx)

    # 4. Deprecated on_success.public_token fallback when results.item_add_results is empty.
    init_ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "pending_link_token": "link-new"}),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    def legacy_on_success(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/link/token/get"):
            return {
                "link_token": "link-new",
                "link_sessions": [
                    {
                        "link_session_id": "ls-legacy",
                        "finished_at": "2026-11-27T12:00:00Z",
                        "results": {"item_add_results": []},
                        "on_success": {
                            "public_token": "public-legacy-123",
                            "metadata": {"institution": {"institution_id": "ins_1", "name": "Legacy Bank"}},
                        },
                    }
                ],
            }
        assert url.endswith("/item/public_token/exchange")
        assert payload["public_token"] == "public-legacy-123"
        return {"access_token": "acc-legacy", "item_id": "item-legacy"}

    exchanged = mod.PlaidPlugin(requester=legacy_on_success).oauth_exchange({"params": {}}, init_ctx)
    assert exchanged["secrets"]["access_token"] == "acc-legacy"
    assert exchanged["state"]["institution_name"] == "Legacy Bank"


@pytest.mark.parametrize(
    "error_code",
    [
        "ITEM_LOGIN_REQUIRED",
        "ITEM_LOCKED",
        "INVALID_CREDENTIALS",
        "USER_SETUP_REQUIRED",
        "PASSWORD_RESET_REQUIRED",
        "MFA_NOT_SUPPORTED",
        "INSUFFICIENT_CREDENTIALS",
        "ADDITIONAL_CONSENT_REQUIRED",
    ],
)
def test_plaid_auth_error_codes_raise_needs_auth_on_primary_calls(error_code: str):
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "access_token": "acc-1"}),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    def fail_accounts(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise mod.PlaidAPIError(
            f"{error_code}: action needed",
            status_code=400,
            error_type="ITEM_ERROR",
            error_code=error_code,
        )

    with pytest.raises(mod.NeedsAuth):
        mod.PlaidPlugin(requester=fail_accounts).sync({"state": {}}, ctx)


def test_plaid_sync_edge_cases_not_ready_unsupported_loan_txns_cursor_guard_and_liabilities():
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "access_token": "acc-1"}),
            "config": MappingProxyType(
                {
                    "client_id": "cid-1",
                    "environment": "sandbox",
                    "enable_investments": "true",
                    "enable_liabilities": "true",
                }
            ),
            "securo": MappingProxyType({}),
        },
    )()

    # 1. 200 OK with transactions_update_status == "NOT_READY" & empty next_cursor returns data=None.
    def sync_200_not_ready(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-1",
                        "name": "Checking",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 100.0, "iso_currency_code": "USD"},
                    }
                ],
            }
        if url.endswith("/transactions/sync"):
            return {
                "transactions_update_status": "NOT_READY",
                "accounts": [],
                "added": [],
                "modified": [],
                "removed": [],
                "next_cursor": "",
                "has_more": False,
            }
        raise AssertionError(url)

    not_ready_res = mod.PlaidPlugin(requester=sync_200_not_ready).sync({"state": {}}, ctx)
    assert not_ready_res["data"] is None

    # 2. ADDITIONAL_CONSENT_REQUIRED on optional liabilities/investments + PRODUCTS_NOT_SUPPORTED on
    #    /transactions/sync still imports accounts & marks incremental transactions=[] (not incomplete).
    def sync_unsupported_txns_and_unconsented_optional(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-chk",
                        "name": "Checking",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 500.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-brk",
                        "name": "Legacy Brokerage",
                        "type": "brokerage",
                        "subtype": "brokerage",
                        "balances": {"current": 1200.0, "iso_currency_code": "USD"},
                    },
                ],
            }
        if url.endswith("/transactions/sync"):
            raise mod.PlaidAPIError(
                "PRODUCTS_NOT_SUPPORTED",
                status_code=400,
                error_type="ITEM_ERROR",
                error_code="PRODUCTS_NOT_SUPPORTED",
            )
        if url.endswith("/investments/holdings/get"):
            raise mod.PlaidAPIError(
                "ADDITIONAL_CONSENT_REQUIRED",
                status_code=400,
                error_type="INVALID_INPUT",
                error_code="ADDITIONAL_CONSENT_REQUIRED",
            )
        raise AssertionError(url)

    unsupported_res = mod.PlaidPlugin(requester=sync_unsupported_txns_and_unconsented_optional).sync(
        {"state": {}}, ctx
    )
    accts = {a["external_id"]: a for a in unsupported_res["data"]["accounts"]}
    assert accts["acc-chk"]["transactions"] == []
    assert accts["acc-chk"]["incremental"] is True
    assert accts["acc-brk"]["type"] == "investment"

    # 3. has_more=True with unchanged or empty next_cursor raises instead of infinite loop.
    def non_advancing_cursor(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-1",
                        "name": "Checking",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 100.0, "iso_currency_code": "USD"},
                    }
                ],
            }
        return {
            "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
            "added": [],
            "modified": [],
            "removed": [],
            "next_cursor": "same-cur",
            "has_more": True,
        }

    with pytest.raises(RuntimeError, match="without advancing next_cursor"):
        mod.PlaidPlugin(requester=non_advancing_cursor).sync(
            {"state": {"transactions_cursor": "same-cur"}}, ctx
        )

    # 4. Loan account /transactions/sync + liabilities.loan + line_of_credit + M1 holdings unofficial currencies.
    def rich_sync(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-auto",
                        "name": "Auto Loan",
                        "type": "loan",
                        "subtype": "auto",
                        "balances": {"current": 12000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-stu-idr",
                        "name": "IDR Student Loan",
                        "type": "loan",
                        "subtype": "student",
                        "balances": {"current": 9000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-loc",
                        "name": "Personal Line",
                        "type": "credit",
                        "subtype": "line of credit",
                        "balances": {"current": 800.0, "limit": 5000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-m1",
                        "name": "M1 Crypto",
                        "type": "brokerage",
                        "subtype": "brokerage",
                        "balances": {"current": 3000.0, "unofficial_currency_code": "BTC"},
                    },
                    {
                        "account_id": "acc-m2",
                        "name": "M1 Stablecoin",
                        "type": "brokerage",
                        "subtype": "brokerage",
                        "balances": {"current": 100.0, "iso_currency_code": "USD"},
                    },
                ],
            }
        if url.endswith("/transactions/sync"):
            return {
                "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
                "added": [
                    {
                        "transaction_id": "tx-loan-pmt",
                        "account_id": "acc-auto",
                        "amount": -350.0,
                        "iso_currency_code": "USD",
                        "date": "2026-11-10",
                        "name": "AUTO LOAN PAYMENT",
                        "pending": False,
                    }
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "cur-loan-1",
                "has_more": False,
            }
        if url.endswith("/liabilities/get"):
            return {
                "liabilities": {
                    "credit": [],
                    "mortgage": [],
                    "student": [
                        {
                            "account_id": "acc-stu-idr",
                            "origination_principal_amount": 10000.0,
                            "interest_rate_percentage": 4.5,
                            "origination_date": "2022-01-01",
                            "expected_payoff_date": "2032-01-01",
                            "repayment_plan": {"type": "income-based repayment", "description": "IBR"},
                        }
                    ],
                    "loan": [
                        {
                            "account_id": "acc-auto",
                            "origination_principal_amount": 18000.0,
                            "interest_rate": {"percentage": 5.25, "type": "fixed"},
                            "origination_date": "2024-06-01",
                            "loan_term_months": 60,
                            "payment_frequency": "monthly",
                            "next_payment_due_date": "2026-12-05",
                            "next_payment_amount": 341.75,
                        }
                    ],
                    "line_of_credit": [
                        {
                            "account_id": "acc-loc",
                            "credit_limit": 5000.0,
                            "minimum_payment_amount": 25.0,
                            "next_payment_due_date": "2026-12-12",
                            "last_statement_issue_date": "2026-11-12",
                            "last_statement_balance": 800.0,
                        }
                    ],
                }
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {"account_id": "acc-m1", "balances": {"current": 3000.0, "unofficial_currency_code": "BTC"}},
                    {"account_id": "acc-m2", "balances": {"current": 100.0, "iso_currency_code": "USD"}},
                ],
                "securities": [
                    {"security_id": "sec-btc", "name": "Bitcoin", "ticker_symbol": "BTC", "type": "cryptocurrency"},
                    {"security_id": "sec-usdt", "name": "Tether", "ticker_symbol": "USDT", "type": "cryptocurrency"},
                ],
                "holdings": [
                    {
                        "account_id": "acc-m1",
                        "security_id": "sec-btc",
                        "quantity": 0.05,
                        "institution_price": 60000.0,
                        "institution_value": 3000.0,
                        "unofficial_currency_code": "BTC",
                    },
                    {
                        "account_id": "acc-m2",
                        "security_id": "sec-usdt",
                        "quantity": 100.0,
                        "institution_price": 1.0,
                        "institution_value": 100.0,
                        "unofficial_currency_code": "USDT",
                    },
                ],
            }
        if url.endswith("/investments/transactions/get"):
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    rich_res = mod.PlaidPlugin(requester=rich_sync).sync({"state": {}}, ctx)
    rich_accts = {a["external_id"]: a for a in rich_res["data"]["accounts"]}
    assert [t["external_id"] for t in rich_accts["acc-auto"]["transactions"]] == ["tx-loan-pmt"]
    assert rich_accts["acc-auto"]["loan_term_months"] == 60
    assert rich_accts["acc-auto"]["loan_amortization"] == "price"
    assert rich_accts["acc-auto"]["minimum_payment"] == "341.75"
    assert "loan_amortization" not in rich_accts["acc-stu-idr"]
    assert rich_accts["acc-loc"]["bills"][0]["total_amount"] == "800.00"
    # 3-char unofficial_currency_code BTC kept on acc-m1; 4-char USDT marks acc-m2
    # incomplete so existing positions on acc-m2 stay live while acc-m1 still syncs.
    assert [(h["ticker"], h["currency"]) for h in rich_res["data"]["holdings"]] == [("BTC", "BTC")]
    assert rich_accts["acc-m2"].get("holdings_incomplete") is True


@pytest.mark.asyncio
async def test_nelnet_student_loan_computes_loan_schedule(
    session: AsyncSession, ids, plaid_catalog, plugin_runner, states, monkeypatch
):
    """Nelnet student loan sets Plaid-established fields without fabricating
    first_payment_date/term from origination/deferment, and once the user fills
    those schedule inputs in, subsequent Plaid syncs preserve them."""
    from datetime import date

    mod = _module()
    fake = FakePlaidServer(mod)
    fake.liabilities_only = True
    _wire_fake_plaid(monkeypatch, fake)

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    connection, _, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="plaid",
        name="Nelnet Schedule",
        values={
            "client_id": "cid-1",
            "secret": "sec-secret-99",
            "environment": "sandbox",
            "products": "liabilities",
            "enable_investments": "false",
        },
        lang="en",
    )
    assert state is not None
    await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code=None, state=state, params={"status": "success"}
    )
    await connections.sync(session, connection)
    bank = await _bank(session, connection)
    bank_id = bank.id
    (nelnet,) = await _rows(session, Account, connection_id=bank_id)
    nelnet_id = nelnet.id
    assert nelnet.loan_amortization == "price"
    assert nelnet.loan_term_months is None
    assert nelnet.loan_first_payment_date is None

    # Before user supplies repayment start/term, schedule reports the exact missing fields.
    schedule_before = await account_service.get_loan_schedule(session, nelnet_id, workspace_id)
    assert schedule_before is not None and schedule_before["configured"] is False
    assert set(schedule_before["missing"]) == {"loan_term_months", "loan_first_payment_date"}

    # User sets their actual post-deferment start date and repayment term; sync preserves them.
    nelnet.loan_first_payment_date = date(2024, 1, 20)
    nelnet.loan_term_months = 120
    await session.commit()

    await connections.sync(session, connection)
    (nelnet_after,) = await _rows(session, Account, connection_id=bank_id)
    assert nelnet_after.loan_first_payment_date == date(2024, 1, 20)
    assert nelnet_after.loan_term_months == 120
    schedule_after = await account_service.get_loan_schedule(session, nelnet_id, workspace_id)
    assert schedule_after is not None and schedule_after["configured"] is True


def test_plaid_nonascii_unofficial_currency_falls_back_without_payload_error():
    """A non-ASCII 3-char unofficial_currency_code (e.g. 'üsd') must be omitted
    from the transaction record so it falls back to account currency instead of
    failing contract ^[A-Z]{3}$ validation, while valid ASCII codes (e.g. 'BTC') stay."""
    from app.plugins.contract import parse_payload

    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "access_token": "acc-1"}),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    def sync_nonascii_currency(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-1",
                        "name": "Checking",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 100.0, "iso_currency_code": "USD"},
                    }
                ],
            }
        if url.endswith("/transactions/sync"):
            return {
                "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
                "added": [
                    {
                        "transaction_id": "tx-nonascii",
                        "account_id": "acc-1",
                        "amount": 15.0,
                        "iso_currency_code": None,
                        "unofficial_currency_code": "üsd",
                        "date": "2026-11-15",
                        "name": "Weird Currency",
                        "pending": False,
                    },
                    {
                        "transaction_id": "tx-btc",
                        "account_id": "acc-1",
                        "amount": 1.5,
                        "iso_currency_code": None,
                        "unofficial_currency_code": "btc",
                        "date": "2026-11-15",
                        "name": "Bitcoin Spend",
                        "pending": False,
                    },
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "cur-1",
                "has_more": False,
            }
        if url.endswith("/liabilities/get") or url.endswith("/investments/holdings/get"):
            raise mod.PlaidAPIError(
                "PRODUCTS_NOT_SUPPORTED",
                status_code=400,
                error_type="ITEM_ERROR",
                error_code="PRODUCTS_NOT_SUPPORTED",
            )
        raise AssertionError(url)

    res = mod.PlaidPlugin(requester=sync_nonascii_currency).sync({"state": {}}, ctx)
    parsed = parse_payload(res["data"], ["accounts", "transactions"])
    assert parsed is not None and parsed.accounts is not None
    txns = {t.external_id: t for t in (parsed.accounts[0].transactions or [])}
    assert txns["tx-nonascii"].currency is None
    assert txns["tx-btc"].currency == "BTC"


def test_plaid_oauth_exchange_sorts_reverse_chronological_link_sessions():
    """If Plaid returns link_sessions out of chronological order, oauth_exchange
    must select the session with the latest finished_at (tie-broken by index)."""
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "pending_link_token": "link-rev"}),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    # 1. Newer exited session appears BEFORE older succeeded session.
    def rev_newer_exit(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert url.endswith("/link/token/get")
        return {
            "link_token": "link-rev",
            "link_sessions": [
                {
                    "link_session_id": "ls-newer-exit",
                    "finished_at": "2026-11-27T12:05:00Z",
                    "exit": {"error": None, "metadata": {"status": "requires_credentials"}},
                },
                {
                    "link_session_id": "ls-older-success",
                    "finished_at": "2026-11-27T12:00:00Z",
                    "results": {
                        "item_add_results": [
                            {
                                "public_token": "public-older",
                                "institution": {"institution_id": "ins_old", "name": "Old Bank"},
                            }
                        ]
                    },
                },
            ],
        }

    with pytest.raises(RuntimeError, match="closed before finishing"):
        mod.PlaidPlugin(requester=rev_newer_exit).oauth_exchange({"params": {}}, ctx)

    # 2. Newer succeeded session appears BEFORE older exited session.
    def rev_newer_success(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/link/token/get"):
            return {
                "link_token": "link-rev",
                "link_sessions": [
                    {
                        "link_session_id": "ls-newer-success",
                        "finished_at": "2026-11-27T12:05:00Z",
                        "results": {
                            "item_add_results": [
                                {
                                    "public_token": "public-newer",
                                    "institution": {"institution_id": "ins_new", "name": "New Bank"},
                                }
                            ]
                        },
                    },
                    {
                        "link_session_id": "ls-older-exit",
                        "finished_at": "2026-11-27T12:00:00Z",
                        "exit": {"error": None, "metadata": {}},
                    },
                ],
            }
        assert url.endswith("/item/public_token/exchange")
        assert payload["public_token"] == "public-newer"
        return {"access_token": "acc-newer", "item_id": "item-newer"}

    exchanged = mod.PlaidPlugin(requester=rev_newer_success).oauth_exchange({"params": {}}, ctx)
    assert exchanged["secrets"]["access_token"] == "acc-newer"
    assert exchanged["state"]["institution_name"] == "New Bank"


def test_plaid_rejects_primary_product_when_opted_out_before_calling_plaid():
    """Conflicting products + enable_*=false must be rejected before calling
    /link/token/create so Plaid is never initialized for an opted-out product."""
    mod = _module()
    calls: list[tuple[str, dict[str, Any]]] = []

    def recorder(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((url, payload))
        return {"hosted_link_url": "https://hosted.plaid.com/link/ok", "link_token": "link-ok"}

    def _ctx(config: dict[str, Any]):
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType({"secret": "sec-1"}),
                "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox", **config}),
                "securo": MappingProxyType({"connection_id": "c-1"}),
            },
        )()

    with pytest.raises(ValueError, match="enable_investments is false"):
        mod.PlaidPlugin(requester=recorder).oauth_url(
            {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
            _ctx({"products": "investments", "enable_investments": "false"}),
        )
    with pytest.raises(ValueError, match="enable_liabilities is false"):
        mod.PlaidPlugin(requester=recorder).oauth_url(
            {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
            _ctx({"products": "liabilities", "enable_liabilities": "false"}),
        )
    assert calls == []

    # Allowing investments as a primary product when enabled still works.
    res = mod.PlaidPlugin(requester=recorder).oauth_url(
        {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
        _ctx({"products": "investments", "enable_investments": "true"}),
    )
    assert res["url"] == "https://hosted.plaid.com/link/ok"
    assert calls[0][1]["products"] == ["investments"]


def test_plaid_incomplete_holdings_snapshot_omits_holdings_instead_of_archiving(monkeypatch):
    """A holdings response with a null institution_value or exceeding the cap
    must omit `holdings` from data so Securo does not archive live positions,
    while a confirmed empty portfolio still sends `holdings: []`."""
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "access_token": "acc-1"}),
            "config": MappingProxyType(
                {"client_id": "cid-1", "environment": "sandbox", "enable_investments": "true"}
            ),
            "securo": MappingProxyType({}),
        },
    )()

    def _make_requester(holdings_rows: list[dict[str, Any]], balances: dict[str, Any] | None = None):
        bal = balances or {"current": 5000.0, "iso_currency_code": "USD"}

        def req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
            if url.endswith("/accounts/get"):
                return {
                    "item": {},
                    "accounts": [
                        {
                            "account_id": "acc-m1",
                            "name": "M1 Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": bal,
                        }
                    ],
                }
            if url.endswith("/investments/holdings/get"):
                return {
                    "accounts": [
                        {
                            "account_id": "acc-m1",
                            "balances": bal,
                        }
                    ],
                    "securities": [
                        {"security_id": f"sec-{i}", "name": f"ETF {i}", "ticker_symbol": f"E{i}", "type": "etf"}
                        for i in range(5)
                    ],
                    "holdings": holdings_rows,
                }
            if url.endswith("/investments/transactions/get"):
                return {"investment_transactions": [], "total_investment_transactions": 0}
            raise AssertionError(url)

        return req

    # 1. Null institution_value -> omit holdings so existing positions aren't archived,
    #    and report gross balance as auto_invested_balance upper bound for retained holdings.
    res_null = mod.PlaidPlugin(
        requester=_make_requester(
            [
                {"account_id": "acc-m1", "security_id": "sec-0", "quantity": 10, "institution_value": 2500.0},
                {"account_id": "acc-m1", "security_id": "sec-1", "quantity": 5, "institution_value": None},
            ]
        )
    ).sync({"state": {}}, ctx)
    assert "holdings" not in res_null["data"]
    assert res_null["data"]["accounts"][0]["auto_invested_balance"] == "5000.00"

    # 2. Exceeding MAX_SYNC_HOLDINGS -> omit holdings rather than publishing a truncated list.
    monkeypatch.setattr(mod, "MAX_SYNC_HOLDINGS", 2)
    res_cap = mod.PlaidPlugin(
        requester=_make_requester(
            [
                {"account_id": "acc-m1", "security_id": f"sec-{i}", "quantity": 1, "institution_value": 100.0}
                for i in range(3)
            ]
        )
    ).sync({"state": {}}, ctx)
    assert "holdings" not in res_cap["data"]
    assert res_cap["data"]["accounts"][0]["auto_invested_balance"] == "5000.00"

    # 3. Confirmed empty portfolio -> still sends holdings: [] with no auto_invested_balance.
    res_empty = mod.PlaidPlugin(requester=_make_requester([])).sync({"state": {}}, ctx)
    assert res_empty["data"]["holdings"] == []
    assert "auto_invested_balance" not in res_empty["data"]["accounts"][0]

    # 4. A position worth more than a billion fits its column, so the snapshot stays complete.
    res_large = mod.PlaidPlugin(
        requester=_make_requester(
            [{"account_id": "acc-m1", "security_id": "sec-0", "quantity": 10, "institution_value": 2500000000.5}]
        )
    ).sync({"state": {}}, ctx)
    assert [h["current_value"] for h in res_large["data"]["holdings"]] == ["2500000000.5"]

    # 5. Positions that fit one by one but not added up: the deduction has no column
    #    to go in, so the snapshot is incomplete and the gross balance stands in for it.
    res_total = mod.PlaidPlugin(
        requester=_make_requester(
            [
                {"account_id": "acc-m1", "security_id": f"sec-{i}", "quantity": 1, "institution_value": 6000000000000}
                for i in range(2)
            ]
        )
    ).sync({"state": {}}, ctx)
    assert "holdings" not in res_total["data"]
    assert res_total["data"]["accounts"][0]["auto_invested_balance"] == "5000.00"

    # 6. The same positions with only `available` cash: no deduction is ever sent
    #    against cash, so the total doesn't need to fit one and both are published.
    res_cash = mod.PlaidPlugin(
        requester=_make_requester(
            [
                {"account_id": "acc-m1", "security_id": f"sec-{i}", "quantity": 1, "institution_value": 6000000000000}
                for i in range(2)
            ],
            balances={"current": None, "available": 250.0, "iso_currency_code": "USD"},
        )
    ).sync({"state": {}}, ctx)
    assert len(res_cash["data"]["holdings"]) == 2
    assert "auto_invested_balance" not in res_cash["data"]["accounts"][0]


@pytest.mark.asyncio
async def test_plaid_omitted_incomplete_holdings_retains_assets_and_cash_balance(
    session: AsyncSession, ids, plaid_catalog, plugin_runner, states, monkeypatch
):
    """End-to-end Plaid regression: after an initial complete sync (2750 gross,
    2500 VTI -> 250 cash), a follow-up sync where Plaid returns a position with
    `institution_value: null` omits `holdings` and reports gross balance as the
    `auto_invested_balance` cap, so Securo retains VTI and keeps cash at 250
    (and clamps cleanly to 0 if gross balance drops below stored VTI value). An
    explicit empty portfolio (`holdings: []`) later archives VTI and restores 2750."""
    mod = _module()

    class _IncompleteHoldingsPlaid(FakePlaidServer):
        def __init__(self, plugin_mod: ModuleType) -> None:
            super().__init__(plugin_mod)
            self.holdings_mode = "complete"
            self.gross_override: float | None = None

        def __call__(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
            if url.endswith("/accounts/get") and self.gross_override is not None:
                resp = super().__call__(url, payload)
                accounts = [
                    {**a, "balances": {**a["balances"], "current": self.gross_override}}
                    if a["account_id"] == "acc-m1"
                    else a
                    for a in resp["accounts"]
                ]
                return {**resp, "accounts": accounts}
            if url.endswith("/investments/holdings/get"):
                if self.holdings_mode == "incomplete":
                    return {
                        "securities": [
                            {
                                "security_id": "sec-vti",
                                "name": "Vanguard Total Stock Market ETF",
                                "ticker_symbol": "VTI",
                                "type": "etf",
                                "iso_currency_code": "USD",
                                "is_cash_equivalent": False,
                            },
                            {
                                "security_id": "sec-unpriced",
                                "name": "Unpriced Fund",
                                "ticker_symbol": "UNPR",
                                "type": "mutual fund",
                                "iso_currency_code": "USD",
                                "is_cash_equivalent": False,
                            },
                        ],
                        "holdings": [
                            {
                                "account_id": "acc-m1",
                                "security_id": "sec-vti",
                                "quantity": 10,
                                "institution_price": 250.00,
                                "institution_value": 2500.00,
                                "iso_currency_code": "USD",
                            },
                            {
                                "account_id": "acc-m1",
                                "security_id": "sec-unpriced",
                                "quantity": 5,
                                "institution_price": None,
                                "institution_value": None,
                                "iso_currency_code": "USD",
                            },
                        ],
                    }
                if self.holdings_mode == "empty":
                    return {
                        "accounts": [
                            {
                                "account_id": "acc-m1",
                                "balances": {
                                    "current": self.gross_override if self.gross_override is not None else 2750.00,
                                    "iso_currency_code": "USD",
                                },
                            }
                        ],
                        "securities": [],
                        "holdings": [],
                    }
            return super().__call__(url, payload)

    fake = _IncompleteHoldingsPlaid(mod)
    _wire_fake_plaid(monkeypatch, fake)

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    connection, _, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="plaid",
        name="Plaid M1",
        values={
            "client_id": "cid-1",
            "secret": "sec-secret-99",
            "environment": "sandbox",
            "enable_investments": "true",
        },
        lang="en",
    )
    assert state is not None
    await connections.finish_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        code=None,
        state=state,
        params={"status": "success", "link_session_id": "ls-init-1"},
    )

    # 1. Initial complete sync: 2750 gross - 2500 VTI = 250 cash.
    await connections.sync(session, connection)
    bank = await _bank(session, connection)
    bank_id = bank.id
    accounts = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_id)}
    assert accounts["acc-m1"].balance == Decimal("250.00")
    assert accounts["acc-chk"].balance == Decimal("2500.00")
    (vti,) = await _rows(session, Asset, connection_id=bank_id)
    vti_id = vti.id
    assert vti.ticker == "VTI" and vti.is_archived is False

    # 2. Incomplete holdings snapshot (null institution_value): holdings omitted,
    #    VTI stays live AND acc-m1 cash balance stays 250.00 (not inflated to 2750.00).
    fake.holdings_mode = "incomplete"
    await connections.sync(session, connection)
    assert connection.status == "active"
    accounts_incomplete = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_id)}
    assert accounts_incomplete["acc-m1"].balance == Decimal("250.00")
    assert accounts_incomplete["acc-chk"].balance == Decimal("2500.00")
    (vti_retained,) = await _rows(session, Asset, connection_id=bank_id)
    assert vti_retained.id == vti_id and vti_retained.is_archived is False

    # 2b. If gross balance drops below stored VTI value (2200 < 2500) during an
    #     incomplete snapshot, deduction caps at gross balance so cash clamps at 0.00.
    fake.gross_override = 2200.00
    await connections.sync(session, connection)
    accounts_dropped = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_id)}
    assert accounts_dropped["acc-m1"].balance == Decimal("0.00")
    fake.gross_override = None

    # 3. Authoritative empty holdings snapshot: VTI is archived and cash becomes 2750.00.
    fake.holdings_mode = "empty"
    await connections.sync(session, connection)
    accounts_empty = {a.external_id: a for a in await _rows(session, Account, connection_id=bank_id)}
    assert accounts_empty["acc-m1"].balance == Decimal("2750.00")
    (vti_archived,) = await _rows(session, Asset, connection_id=bank_id)
    assert vti_archived.is_archived is True


@pytest.mark.asyncio
async def test_plaid_null_current_balance_and_cross_currency_holdings_prevent_double_counting(
    session: AsyncSession, ids, plaid_catalog, plugin_runner, states, monkeypatch
):
    """Two Plaid investment balance safeguards:
    1. When `balances.current` is null and `available` is cash-only (250), Plaid
       must NOT send `auto_invested_balance` (neither on complete nor omitted
       holdings snapshots), so stored cash stays 250 instead of -2250 or 0.
    2. When an investment account in CAD (1400 CAD gross) holds a USD stock
       (1000 USD), Plaid treats the snapshot as incomplete (omits `holdings` and
       caps `auto_invested_balance` at `current`), preventing double counting."""
    mod = _module()

    def _ctx():
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType({"secret": "sec-1", "access_token": "acc-1"}),
                "config": MappingProxyType(
                    {"client_id": "cid-1", "environment": "sandbox", "enable_investments": "true"}
                ),
                "securo": MappingProxyType({}),
            },
        )()

    # 1a. current=None, available=250 with complete holdings -> NO auto_invested_balance.
    def null_current_complete(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-avail",
                        "name": "Available Only Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": None, "available": 250.0, "iso_currency_code": "USD"},
                    }
                ],
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "securities": [{"security_id": "sec-vti", "name": "VTI", "ticker_symbol": "VTI", "type": "etf"}],
                "holdings": [
                    {
                        "account_id": "acc-avail",
                        "security_id": "sec-vti",
                        "quantity": 10,
                        "institution_value": 2500.0,
                        "iso_currency_code": "USD",
                    }
                ],
            }
        if url.endswith("/investments/transactions/get"):
            return {"investment_transactions": [], "total_investment_transactions": 0}
        raise AssertionError(url)

    res_avail = mod.PlaidPlugin(requester=null_current_complete).sync({"state": {}}, _ctx())
    assert res_avail["data"]["accounts"][0]["balance"] == "250.00"
    assert "auto_invested_balance" not in res_avail["data"]["accounts"][0]
    assert len(res_avail["data"]["holdings"]) == 1

    # 1b. current=None, available=250 with omitted holdings -> STILL NO auto_invested_balance.
    def null_current_omitted(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/investments/holdings/get"):
            return {
                "securities": [{"security_id": "sec-vti", "name": "VTI", "ticker_symbol": "VTI", "type": "etf"}],
                "holdings": [
                    {
                        "account_id": "acc-avail",
                        "security_id": "sec-vti",
                        "quantity": 10,
                        "institution_value": None,
                        "iso_currency_code": "USD",
                    }
                ],
            }
        return null_current_complete(url, payload)

    res_avail_omitted = mod.PlaidPlugin(requester=null_current_omitted).sync({"state": {}}, _ctx())
    assert "holdings" not in res_avail_omitted["data"]
    assert res_avail_omitted["data"]["accounts"][0]["balance"] == "250.00"
    assert "auto_invested_balance" not in res_avail_omitted["data"]["accounts"][0]

    # 2. CAD brokerage account holding a USD stock -> treated as incomplete ONLY
    #    for `acc-cad`: first sync stores a complete CAD ETF on `acc-cad` plus a
    #    USD ETF + trade on sibling `acc-usd`; second sync introduces a USD stock
    #    on `acc-cad` while updating `acc-usd`'s holding and trade. `acc-cad` must
    #    retain its stored CAD asset and deduct its stored value from CAD cash,
    #    while `acc-usd` keeps syncing its holdings and trades normally.
    class _CrossCurrencyAndNullCurrentPlaid(FakePlaidServer):
        def __init__(self, plugin_mod: ModuleType) -> None:
            super().__init__(plugin_mod)
            self.phase = 1

        def __call__(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
            if url.endswith("/accounts/get"):
                usd_current = 2000.0 if self.phase == 1 else 2100.0
                return {
                    "item": {"item_id": "item-1", "institution_id": "ins_1"},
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
                            "balances": {"current": usd_current, "available": None, "iso_currency_code": "USD"},
                        },
                        {
                            "account_id": "acc-avail",
                            "name": "Cash-Only Avail Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": None, "available": 250.0, "iso_currency_code": "USD"},
                        },
                    ],
                }
            if url.endswith("/investments/holdings/get"):
                h_usd_current = 2000.0 if self.phase == 1 else 2100.0
                h_accounts = [
                    {"account_id": "acc-cad", "balances": {"current": 1400.0, "available": None, "iso_currency_code": "CAD"}},
                    {"account_id": "acc-usd", "balances": {"current": h_usd_current, "available": None, "iso_currency_code": "USD"}},
                    {"account_id": "acc-avail", "balances": {"current": None, "available": 250.0, "iso_currency_code": "USD"}},
                ]
                if self.phase == 1:
                    return {
                        "accounts": h_accounts,
                        "securities": [
                            {"security_id": "sec-xiu", "name": "iShares S&P/TSX 60", "ticker_symbol": "XIU", "type": "etf"},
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
                        {"security_id": "sec-xiu", "name": "iShares S&P/TSX 60", "ticker_symbol": "XIU", "type": "etf"},
                        {"security_id": "sec-aapl", "name": "Apple", "ticker_symbol": "AAPL", "type": "equity"},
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
                if self.phase >= 2:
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
                return {
                    "investment_transactions": txns,
                    "total_investment_transactions": len(txns),
                }
            return super().__call__(url, payload)

    fake = _CrossCurrencyAndNullCurrentPlaid(mod)
    _wire_fake_plaid(monkeypatch, fake)

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="plaid",
        name="Plaid Multi-CCY",
        values={
            "client_id": "cid-1",
            "secret": "sec-secret-99",
            "environment": "sandbox",
            "enable_investments": "true",
        },
        lang="en",
    )
    assert state is not None
    await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code=None, state=state, params={"status": "success"}
    )

    # Sync 1: complete CAD and USD snapshots store both positions and deduct each from cash.
    await connections.sync(session, connection)
    bank = await _bank(session, connection)
    accts_p1 = {a.external_id: a for a in await _rows(session, Account, connection_id=bank.id)}
    assert accts_p1["acc-cad"].balance == Decimal("500.00")
    assert accts_p1["acc-usd"].balance == Decimal("500.00")
    assert accts_p1["acc-avail"].balance == Decimal("250.00")
    assets_p1 = {a.ticker: a for a in await _rows(session, Asset, connection_id=bank.id)}
    assert set(assets_p1) == {"XIU", "VTI"}
    assert all(not a.is_archived for a in assets_p1.values())

    # Sync 2: acc-cad adds a USD position (cross-currency fallback) while acc-usd updates VTI + adds a trade.
    fake.phase = 2
    await connections.sync(session, connection)
    accts_p2 = {a.external_id: a for a in await _rows(session, Account, connection_id=bank.id)}
    assert accts_p2["acc-cad"].balance == Decimal("500.00")
    assert accts_p2["acc-usd"].balance == Decimal("500.00")
    assert accts_p2["acc-avail"].balance == Decimal("250.00")
    assets_p2 = {a.ticker: a for a in await _rows(session, Asset, connection_id=bank.id)}
    assert set(assets_p2) == {"XIU", "VTI"}
    assert assets_p2["XIU"].is_archived is False
    assert assets_p2["VTI"].is_archived is False
    assert assets_p2["VTI"].units == Decimal("6.4")
    vti_trades = await _rows(session, AssetTransaction, asset_id=assets_p2["VTI"].id)
    assert len(vti_trades) == 2


def test_plaid_http_requester_blocks_redirects_oversized_responses_bad_urls_and_redacts_secrets(
    monkeypatch,
):
    """_default_requester must refuse non-Plaid/http URLs, disable HTTP 3xx
    redirects so POST secrets are never forwarded, cap response size, reject
    malformed JSON, and redact secrets/tokens from all raised errors."""
    import email.message
    import urllib.error
    import urllib.request

    mod = _module()

    # 1. URL validation blocks plain HTTP, non-Plaid hosts, creds, non-443 ports, backslashes, DEL, malformed IPv6.
    for bad_url in (
        "http://sandbox.plaid.com/accounts/get",
        "https://evil.example/accounts/get",
        "https://sandbox.plaid.com.evil.example/accounts/get",
        "https://evil.com\\.plaid.com/accounts/get",
        "https://user:pass@sandbox.plaid.com/accounts/get",
        "https://sandbox.plaid.com:8443/accounts/get",
        "https://sandbox.plaid.com/accounts/get\r\nX-Inject: 1",
        "https://sandbox.plaid.com/accounts/get\x7f",
        "https://[::1/accounts/get",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError, match="Plaid API URL"):
            mod._default_requester(bad_url, {"client_id": "cid-1", "secret": "sec-1"})

    # 2. _NoRedirectHandler refuses 301/302/307/308 redirects cleanly instead of following.
    handler = mod._NoRedirectHandler()
    req = urllib.request.Request("https://sandbox.plaid.com/accounts/get", method="POST")
    for code in (301, 302, 303, 307, 308):
        assert (
            handler.redirect_request(
                req,
                io.BytesIO(b""),
                code,
                "Redirect",
                email.message.Message(),
                "https://evil.example/steal",
            )
            is None
        )

    class _FakeOpener:
        def __init__(self, behavior):
            self._behavior = behavior

        def open(self, request, timeout=None):
            return self._behavior(request, timeout)

    class _FakeResp:
        def __init__(self, data: bytes):
            self._buf = io.BytesIO(data)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # 3. 302 (which Python's default HTTPRedirectHandler would follow as GET)
    #    and 307 redirects through the REAL opener from `_build_opener` (stubbing
    #    only the HTTPS transport) must raise without sending a second request.
    import urllib.response

    for redirect_code, redirect_reason in ((302, "Found"), (307, "Temporary Redirect")):
        sent_redirect_urls: list[str] = []

        def fake_https_open(self, req, _code=redirect_code, _reason=redirect_reason):
            sent_redirect_urls.append(req.full_url)
            hdrs = email.message.Message()
            hdrs["Location"] = "https://sandbox.plaid.com/redirect-target"
            resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, code=_code)
            setattr(resp, "msg", _reason)
            return resp

        monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)
        with pytest.raises(RuntimeError, match=f"HTTP {redirect_code} redirect"):
            mod._default_requester(
                "https://sandbox.plaid.com/accounts/get", {"secret": "super-secret-value"}
            )
        assert sent_redirect_urls == ["https://sandbox.plaid.com/accounts/get"]

    # 4. Oversized response body raises size-limit RuntimeError and enforces a bounded read.
    class _BoundedFakeResp(_FakeResp):
        def __init__(self, data: bytes, max_read: int):
            super().__init__(data)
            self._max_read = max_read

        def read(self, n: int = -1) -> bytes:
            assert n is not None and 0 < n <= self._max_read, f"unbounded read({n!r})"
            return super().read(n)

    monkeypatch.setattr(mod, "MAX_RESPONSE_BYTES", 32)
    monkeypatch.setattr(
        mod,
        "_build_opener",
        lambda: _FakeOpener(lambda r, t: _BoundedFakeResp(b"{" + b"a" * 64 + b"}", 33)),
    )
    with pytest.raises(RuntimeError, match="exceeded size limit"):
        mod._default_requester("https://sandbox.plaid.com/accounts/get", {"secret": "super-secret-value"})

    # 5. Non-JSON and non-object JSON responses raise clean RuntimeErrors.
    monkeypatch.setattr(mod, "MAX_RESPONSE_BYTES", 1024)
    monkeypatch.setattr(
        mod, "_build_opener", lambda: _FakeOpener(lambda r, t: _FakeResp(b"<html>502</html>"))
    )
    with pytest.raises(RuntimeError, match="invalid JSON"):
        mod._default_requester("https://sandbox.plaid.com/accounts/get", {"secret": "super-secret-value"})

    monkeypatch.setattr(
        mod, "_build_opener", lambda: _FakeOpener(lambda r, t: _FakeResp(b"[1, 2, 3]"))
    )
    with pytest.raises(RuntimeError, match="non-object JSON"):
        mod._default_requester("https://sandbox.plaid.com/accounts/get", {"secret": "super-secret-value"})

    # 6. Secret/token/client_id redaction in HTTPError and URLError messages.
    leaked_payload = {
        "client_id": "client-id-secret-42",
        "secret": "plaid-super-secret-99",
        "access_token": "access-sandbox-aaaaaaaa-1111",
        "public_token": "public-sandbox-bbbbbbbb-2222",
        "link_token": "link-sandbox-cccccccc-3333",
    }

    def raise_leaky_http(request, timeout):
        err_json = json.dumps(
            {
                "error_type": "INVALID_INPUT",
                "error_code": "INVALID_FIELD",
                "error_message": (
                    "Bad client-id-secret-42 secret plaid-super-secret-99 "
                    "tok access-sandbox-aaaaaaaa-1111 public-sandbox-bbbbbbbb-2222 "
                    "link-sandbox-cccccccc-3333"
                ),
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            request.full_url, 400, "Bad Request", email.message.Message(), io.BytesIO(err_json)
        )

    monkeypatch.setattr(mod, "_build_opener", lambda: _FakeOpener(raise_leaky_http))
    with pytest.raises(mod.PlaidAPIError) as exc_info:
        mod._default_requester("https://sandbox.plaid.com/accounts/get", leaked_payload)
    err_text = str(exc_info.value)
    for sensitive_val in leaked_payload.values():
        assert sensitive_val not in err_text
    assert "[REDACTED]" in err_text

    def raise_leaky_url(request, timeout):
        raise urllib.error.URLError("proxy refused plaid-super-secret-99 and access-production-zzzz")

    monkeypatch.setattr(mod, "_build_opener", lambda: _FakeOpener(raise_leaky_url))
    with pytest.raises(RuntimeError) as url_exc:
        mod._default_requester("https://sandbox.plaid.com/accounts/get", leaked_payload)
    assert "plaid-super-secret-99" not in str(url_exc.value)
    assert "access-production-zzzz" not in str(url_exc.value)


def test_plaid_hosted_link_url_validation_update_fallback_timestamps_and_cursor_reset():
    """Verify Hosted Link security & spec edge cases:
    - hosted_link_url restricted to https://*.plaid.com without creds/whitespace
    - invalid products / country_codes rejected before calling Plaid
    - Update Mode fallback on ITEM_NOT_FOUND/INVALID_ACCESS_TOKEN starts fresh create mode
      and refuses empty Update Mode completion
    - sub-second ISO-8601 finished_at sorting ('.5Z' > 'Z')
    - untrusted query-string public_token cannot bypass an incomplete Hosted Link session
    - replacing an Item clears stale transactions_cursor; expired link tokens fail cleanly
    """
    mod = _module()

    def _ctx(secrets: dict[str, Any], config: dict[str, Any] | None = None):
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType(secrets),
                "config": MappingProxyType(
                    {"client_id": "client-id-1234", "environment": "sandbox", **(config or {})}
                ),
                "securo": MappingProxyType({"connection_id": "conn-1"}),
            },
        )()

    # 1. hosted_link_url validation: accept secure.plaid.com & hosted.plaid.com, reject others.
    assert mod._is_valid_hosted_link_url("https://secure.plaid.com/hl/abc123")
    assert mod._is_valid_hosted_link_url("https://hosted.plaid.com/link/tok")
    for bad_hosted in (
        "http://secure.plaid.com/hl/abc",
        "https://evil.example/hl/abc",
        "https://plaid.com.evil.example/hl/abc",
        "https://evil.com\\.plaid.com/link",
        "https://[::1/link",
        "https://user:pw@secure.plaid.com/hl/abc",
        "https://secure.plaid.com:8443/hl/abc",
        "https://secure.plaid.com/hl/abc\nfoo",
        "https://secure.plaid.com/hl/abc\x7ffoo",
        "javascript:alert(1)",
        "",
        None,
    ):
        assert not mod._is_valid_hosted_link_url(bad_hosted)

    with pytest.raises(RuntimeError, match="valid Hosted Link URL"):
        mod.PlaidPlugin(
            requester=lambda u, p: {"hosted_link_url": "https://evil.example/phish", "link_token": "link-sandbox-1"}
        ).oauth_url({"redirect_uri": "https://securo.example/plugins/oauth/callback"}, _ctx({"secret": "sec-1234"}))

    # 2. Unsupported product names and invalid country codes rejected before API call.
    with pytest.raises(ValueError, match="Unsupported Plaid product"):
        mod.PlaidPlugin(requester=lambda u, p: {}).oauth_url(
            {}, _ctx({"secret": "sec-1234"}, {"products": "transactons"})
        )
    with pytest.raises(ValueError, match="2-letter ISO"):
        mod.PlaidPlugin(requester=lambda u, p: {}).oauth_url(
            {}, _ctx({"secret": "sec-1234"}, {"country_codes": "USA"})
        )

    # 3. Update Mode fallback on ITEM_NOT_FOUND -> retries in create mode & marks pending_link_mode="create".
    create_calls: list[dict[str, Any]] = []

    def fallback_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        create_calls.append(payload)
        if "access_token" in payload:
            raise mod.PlaidAPIError(
                "ITEM_NOT_FOUND: item gone",
                status_code=400,
                error_type="ITEM_ERROR",
                error_code="ITEM_NOT_FOUND",
            )
        return {
            "link_token": "link-sandbox-fresh",
            "hosted_link_url": "https://secure.plaid.com/hl/fresh",
        }

    url_res = mod.PlaidPlugin(requester=fallback_req).oauth_url(
        {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
        _ctx({"secret": "sec-1234", "access_token": "access-sandbox-dead"}),
    )
    assert len(create_calls) == 2
    assert "access_token" in create_calls[0]
    assert "access_token" not in create_calls[1] and create_calls[1]["products"] == ["transactions"]
    assert url_res["url"] == "https://secure.plaid.com/hl/fresh"
    assert url_res["secrets"] == {"pending_link_token": "link-sandbox-fresh", "pending_link_mode": "create"}

    # With pending_link_mode="create", an empty item_add_results must NOT pass as Update Mode!
    with pytest.raises(RuntimeError, match="did not return a public token"):
        mod.PlaidPlugin(
            requester=lambda u, p: {
                "link_sessions": [{"finished_at": "2026-11-27T12:00:00Z", "results": {"item_add_results": []}}]
            }
        ).oauth_exchange(
            {"params": {}},
            _ctx(
                {
                    "secret": "sec-1234",
                    "access_token": "access-sandbox-dead",
                    "pending_link_token": "link-sandbox-fresh",
                    "pending_link_mode": "create",
                }
            ),
        )

    # Completing fresh create mode replaces access_token, clears pending_link_mode,
    # removes the replaced Item best-effort, and drops stale cursor!
    removed_on_replace: list[str] = []

    def fresh_exchange(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/link/token/get"):
            return {
                "link_sessions": [
                    {
                        "finished_at": "2026-11-27T12:00:00Z",
                        "results": {
                            "item_add_results": [
                                {
                                    "public_token": "public-sandbox-new-item",
                                    "institution": {"institution_id": "ins_new", "name": "New Bank"},
                                }
                            ]
                        },
                    }
                ]
            }
        if url.endswith("/item/remove"):
            removed_on_replace.append(str(payload.get("access_token") or ""))
            return {"request_id": "req-remove-replaced"}
        return {"access_token": "access-sandbox-new-item", "item_id": "item-new"}

    exchanged = mod.PlaidPlugin(requester=fresh_exchange).oauth_exchange(
        {
            "params": {},
            "connection_state": {
                "transactions_cursor": "old-item-cursor",
                "institution_id": "ins_old",
                "institution_name": "Old Bank",
            },
        },
        _ctx(
            {
                "secret": "sec-1234",
                "access_token": "access-sandbox-dead",
                "item_id": "item-old",
                "pending_link_token": "link-sandbox-fresh",
                "pending_link_mode": "create",
            }
        ),
    )
    assert removed_on_replace == []
    assert exchanged["retire_previous"] is True
    assert exchanged["secrets"] == {
        "access_token": "access-sandbox-new-item",
        "item_id": "item-new",
        "pending_link_token": None,
        "pending_link_mode": None,
    }
    assert "transactions_cursor" not in exchanged["state"]
    assert exchanged["state"]["institution_name"] == "New Bank"

    # 4. Fractional second ISO-8601 finished_at sorting: '.5Z' is AFTER 'Z' (ASCII '.' < 'Z' trap!).
    def fractional_sessions(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "link_sessions": [
                {
                    "link_session_id": "ls-later-frac-exit",
                    "finished_at": "2026-11-27T12:00:00.5000001Z",
                    "exit": {"error": None, "metadata": {}},
                },
                {
                    "link_session_id": "ls-earlier-whole-ok",
                    "finished_at": "2026-11-27T12:00:00Z",
                    "results": {
                        "item_add_results": [
                            {"public_token": "public-sandbox-old", "institution": {"name": "Old"}}
                        ]
                    },
                },
            ]
        }

    with pytest.raises(RuntimeError, match="closed before finishing"):
        mod.PlaidPlugin(requester=fractional_sessions).oauth_exchange(
            {"params": {}},
            _ctx({"secret": "sec-1234", "pending_link_token": "link-sandbox-frac"}),
        )

    # 5. Spoofed query-string public_token cannot bypass empty link_sessions when pending_link_token is set.
    with pytest.raises(RuntimeError, match="has not completed yet"):
        mod.PlaidPlugin(requester=lambda u, p: {"link_sessions": []}).oauth_exchange(
            {"code": "public-sandbox-spoofed", "params": {"public_token": "public-sandbox-spoofed"}},
            _ctx({"secret": "sec-1234", "pending_link_token": "link-sandbox-active"}),
        )

    # 6. INVALID_LINK_TOKEN maps to clean expiration message without leaking link_token.
    def expired_link(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise mod.PlaidAPIError(
            "INVALID_LINK_TOKEN: token link-sandbox-secret-tok expired",
            status_code=400,
            error_type="INVALID_INPUT",
            error_code="INVALID_LINK_TOKEN",
        )

    with pytest.raises(RuntimeError, match="session expired") as exp_err:
        mod.PlaidPlugin(requester=expired_link).oauth_exchange(
            {"params": {}},
            _ctx({"secret": "sec-1234", "pending_link_token": "link-sandbox-secret-tok"}),
        )
    assert "link-sandbox-secret-tok" not in str(exp_err.value)


def test_plaid_transactions_sync_edge_cases_caps_replacements_and_contract_compliance(monkeypatch):
    """Verify /transactions/sync reliability & contract compliance across:
    - repeated mutation exhaustion preserves saved cursor
    - MAX_SYNC_PAGES and MAX_SYNC_TRANSACTIONS/MAX_SYNC_REMOVED refuse to advance cursor when truncated
    - modified updating existing txns does not falsely trip MAX_SYNC_TRANSACTIONS
    - duplicate/cross-page added/modified/removed + wildcard '*' removal + >255 char IDs
    - pending_transaction_id self-ref (incl. post-truncation), duplicate replaces, posted target
    - negative/zero/NaN/Infinity/string/huge amounts, authorized_date fallback, long text truncation
    """
    from app.plugins.contract import parse_payload

    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
            "config": MappingProxyType({"client_id": "client-1234", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    checking_accounts = {
        "item": {},
        "accounts": [
            {
                "account_id": "acc-1",
                "name": "   ",
                "official_name": "Official Checking",
                "type": "depository",
                "subtype": "checking",
                "balances": {"current": 0, "iso_currency_code": "USD"},
            }
        ],
    }

    # 1. Repeated TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION exhausts retries cleanly without advancing cursor.
    mutation_attempts = 0

    def always_mutating(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal mutation_attempts
        if url.endswith("/accounts/get"):
            return checking_accounts
        if payload.get("cursor") == "cur-saved":
            return {"added": [], "modified": [], "removed": [], "next_cursor": "cur-page-1", "has_more": True}
        mutation_attempts += 1
        raise mod.PlaidAPIError(
            "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
            status_code=400,
            error_type="TRANSACTIONS_ERROR",
            error_code="TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
        )

    saved_state = {"transactions_cursor": "cur-saved"}
    with pytest.raises(RuntimeError, match="changed repeatedly during pagination"):
        mod.PlaidPlugin(requester=always_mutating).sync({"state": saved_state}, ctx)
    assert mutation_attempts == mod.MAX_MUTATION_RETRIES
    assert saved_state["transactions_cursor"] == "cur-saved"

    # 2. MAX_SYNC_PAGES cap with has_more=True raises and NEVER advances cursor!
    monkeypatch.setattr(mod, "MAX_SYNC_PAGES", 2)
    page_num = 0

    def runaway_pages(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal page_num
        if url.endswith("/accounts/get"):
            return checking_accounts
        page_num += 1
        return {
            "added": [],
            "modified": [],
            "removed": [],
            "next_cursor": f"cur-runaway-{page_num}",
            "has_more": True,
        }

    with pytest.raises(RuntimeError, match="keeping previous cursor"):
        mod.PlaidPlugin(requester=runaway_pages).sync({"state": {"transactions_cursor": "cur-saved"}}, ctx)
    assert page_num == 2

    # 3. MAX_SYNC_TRANSACTIONS checks deduplicated count: adding 2 then modifying 2 fits cap=2,
    #    while adding a 3rd exceeds cap=2 and raises without advancing cursor.
    monkeypatch.setattr(mod, "MAX_SYNC_PAGES", 10)
    monkeypatch.setattr(mod, "MAX_SYNC_TRANSACTIONS", 2)

    def modify_within_cap(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return checking_accounts
        if not payload.get("cursor"):
            return {
                "added": [
                    {"transaction_id": "t1", "account_id": "acc-1", "amount": 10, "date": "2026-11-01", "name": "A"},
                    {"transaction_id": "t2", "account_id": "acc-1", "amount": 20, "date": "2026-11-02", "name": "B"},
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "p1",
                "has_more": True,
            }
        return {
            "added": [],
            "modified": [
                {"transaction_id": "t1", "account_id": "acc-1", "amount": 11, "date": "2026-11-01", "name": "A2"},
                {"transaction_id": "t2", "account_id": "acc-1", "amount": 22, "date": "2026-11-02", "name": "B2"},
            ],
            "removed": [],
            "next_cursor": "cur-done",
            "has_more": False,
        }

    cap_ok = mod.PlaidPlugin(requester=modify_within_cap).sync({"state": {}}, ctx)
    assert cap_ok["state"]["transactions_cursor"] == "cur-done"
    assert len(cap_ok["data"]["accounts"][0]["transactions"]) == 2
    cap_txns = {t["external_id"]: t for t in cap_ok["data"]["accounts"][0]["transactions"]}
    assert cap_txns["t1"]["amount"] == "11.00"
    assert cap_txns["t2"]["amount"] == "22.00"

    def exceed_cap(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return checking_accounts
        return {
            "added": [
                {"transaction_id": f"t{i}", "account_id": "acc-1", "amount": 10, "date": "2026-11-01", "name": f"T{i}"}
                for i in range(3)
            ],
            "modified": [],
            "removed": [],
            "next_cursor": "cur-bad",
            "has_more": False,
        }

    with pytest.raises(RuntimeError, match="exceeded 2 transactions"):
        mod.PlaidPlugin(requester=exceed_cap).sync({"state": {"transactions_cursor": "cur-orig"}}, ctx)

    # 4. Rich multi-page edge cases: duplicates, wildcard removal, long IDs (>255),
    #    replaces_external_id edge cases (self-ref post-truncation, duplicate pending ref,
    #    target posted in same batch), pending modified & removed across pages,
    #    zero/negative/NaN/Inf/string/huge amounts, authorized_date fallback, long strings.
    monkeypatch.setattr(mod, "MAX_SYNC_TRANSACTIONS", 20_000)
    long_prefix = "x" * 255
    long_rem_id = "r" * 300

    def complex_sync(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return checking_accounts
        if not payload.get("cursor"):
            return {
                "added": [
                    # Will be modified then removed on page 2
                    {
                        "transaction_id": "tx-pend-vanish",
                        "account_id": "acc-1",
                        "amount": 40,
                        "date": "2026-11-10",
                        "name": "Pending Hold",
                        "pending": True,
                    },
                    # Will be removed via wildcard '*' on page 2
                    {
                        "transaction_id": "tx-wild-gone",
                        "account_id": "acc-1",
                        "amount": 15,
                        "date": "2026-11-10",
                        "name": "Wildcard Gone",
                        "pending": True,
                    },
                    # Long ID >255 chars whose pending_transaction_id collides after [:255]
                    {
                        "transaction_id": f"{long_prefix}-aaa",
                        "pending_transaction_id": f"{long_prefix}-bbb",
                        "account_id": "acc-1",
                        "amount": "12.34",
                        "date": None,
                        "authorized_date": "2026-11-11",
                        "merchant_name": "M" * 600,
                        "original_description": "N" * 1500,
                        "personal_finance_category": {"primary": "FOOD_AND_DRINK", "detailed": "FOOD_AND_DRINK_"},
                        "pending": False,
                    },
                    # Two posted txns referencing the same pending_transaction_id
                    {
                        "transaction_id": "tx-split-1",
                        "pending_transaction_id": "tx-shared-pend",
                        "account_id": "acc-1",
                        "amount": 30,
                        "date": "2026-11-12",
                        "name": "Split 1",
                        "pending": False,
                    },
                    {
                        "transaction_id": "tx-split-2",
                        "pending_transaction_id": "tx-shared-pend",
                        "account_id": "acc-1",
                        "amount": 20,
                        "date": "2026-11-12",
                        "name": "Split 2",
                        "pending": False,
                    },
                    # Posted txn whose pending_transaction_id points to another posted txn in same batch
                    {
                        "transaction_id": "tx-post-target",
                        "account_id": "acc-1",
                        "amount": 5,
                        "date": "2026-11-12",
                        "name": "Already Posted",
                        "pending": False,
                    },
                    {
                        "transaction_id": "tx-bad-ref-posted",
                        "pending_transaction_id": "tx-post-target",
                        "account_id": "acc-1",
                        "amount": 5,
                        "date": "2026-11-12",
                        "name": "Bad Ref",
                        "pending": False,
                    },
                    # Edge amounts: zero, -0.001 (must not format '-0.00'), NaN, Inf, huge (skipped)
                    {"transaction_id": "tx-zero", "account_id": "acc-1", "amount": 0, "date": "2026-11-12", "name": "Zero"},
                    {"transaction_id": "tx-tiny-neg", "account_id": "acc-1", "amount": -0.001, "date": "2026-11-12", "name": "Tiny"},
                    {"transaction_id": "tx-nan", "account_id": "acc-1", "amount": "NaN", "date": "2026-11-12", "name": "NaN"},
                    {"transaction_id": "tx-inf", "account_id": "acc-1", "amount": "Infinity", "date": "2026-11-12", "name": "Inf"},
                    {"transaction_id": "tx-huge", "account_id": "acc-1", "amount": "1e30", "date": "2026-11-12", "name": "Huge"},
                ],
                "modified": [],
                "removed": [{"transaction_id": long_rem_id, "account_id": "acc-1"}],
                "next_cursor": "p-complex-1",
                "has_more": True,
            }
        return {
            "added": [],
            "modified": [
                {
                    "transaction_id": "tx-pend-vanish",
                    "account_id": "acc-1",
                    "amount": 42,
                    "date": "2026-11-11",
                    "name": "Pending Hold Updated",
                    "pending": True,
                }
            ],
            "removed": [
                {"transaction_id": "tx-pend-vanish", "account_id": "acc-1"},
                {"transaction_id": "tx-wild-gone", "account_id": ""},
            ],
            "next_cursor": "cur-complex-done",
            "has_more": False,
        }

    complex_res = mod.PlaidPlugin(requester=complex_sync).sync({"state": {}}, ctx)
    # Entire payload must pass Securo's strict contract validator!
    parsed = parse_payload(complex_res["data"], ["accounts", "transactions"])
    assert parsed is not None and parsed.accounts is not None
    acc = parsed.accounts[0]
    assert acc.name == "Official Checking"
    assert acc.balance == Decimal("0.00")

    by_id = {t.external_id: t for t in (acc.transactions or [])}
    assert "tx-pend-vanish" not in by_id
    assert "tx-wild-gone" not in by_id
    assert "tx-nan" not in by_id and "tx-inf" not in by_id and "tx-huge" not in by_id
    assert set(acc.removed_transaction_ids or []) == {"tx-pend-vanish", "tx-wild-gone", long_rem_id[:255]}
    # Post-truncation self-reference cleared; authorized_date used; truncation obeys limits.
    long_tx = by_id[long_prefix]
    assert long_tx.replaces_external_id is None
    assert long_tx.date.isoformat() == "2026-11-11"
    assert len(long_tx.description) == 500
    assert long_tx.payee is not None and len(long_tx.payee) == 200
    assert long_tx.notes is not None and len(long_tx.notes) == 1000
    assert long_tx.provider_category == "Food And Drink"
    # Only one posted tx keeps replaces_external_id="tx-shared-pend"; posted target dropped.
    assert by_id["tx-split-1"].replaces_external_id == "tx-shared-pend"
    assert by_id["tx-split-2"].replaces_external_id is None
    assert by_id["tx-bad-ref-posted"].replaces_external_id is None
    assert by_id["tx-zero"].amount == Decimal("0.00")
    assert by_id["tx-tiny-neg"].amount == Decimal("0.00")
    assert complex_res["data"]["accounts"][0]["transactions"]
    tiny_raw = next(t for t in complex_res["data"]["accounts"][0]["transactions"] if t["external_id"] == "tx-tiny-neg")
    assert tiny_raw["amount"] == "0.00"


def test_plaid_investments_and_liabilities_edge_cases(monkeypatch):
    """Verify investments & liabilities edge cases:
    - short position (negative institution_value), missing security entry, whitespace security name,
      oversized quantity omitted, dust trade quantity (1e-7) skipped cleanly
    - trade pagination across 2 pages; MAX_SYNC_TRADES truncation omits trades cleanly
    - empty holdings skips /investments/transactions/get call
    - PRODUCT_NOT_ENABLED treated as unsupported on optional endpoints
    - HELOC line_of_credit on loan account populates loan_interest_rate; hyphenated '30-year' term parsed
    """
    from app.plugins.contract import parse_payload

    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
            "config": MappingProxyType(
                {
                    "client_id": "client-1234",
                    "environment": "sandbox",
                    "enable_investments": "true",
                    "enable_liabilities": "true",
                }
            ),
            "securo": MappingProxyType({}),
        },
    )()

    trade_calls = 0

    def rich_edge_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal trade_calls
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-inv",
                        "name": "Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 1500.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-heloc",
                        "name": "Home Equity Line",
                        "type": "loan",
                        "subtype": "home equity",
                        "balances": {"current": 24000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-mort-hyphen",
                        "name": "Hyphen Mortgage",
                        "type": "loan",
                        "subtype": "mortgage",
                        "balances": {"current": 180000.0, "iso_currency_code": "USD"},
                    },
                ],
            }
        if url.endswith("/transactions/sync"):
            raise mod.PlaidAPIError(
                "PRODUCT_NOT_ENABLED",
                status_code=400,
                error_type="ITEM_ERROR",
                error_code="PRODUCT_NOT_ENABLED",
            )
        if url.endswith("/liabilities/get"):
            return {
                "liabilities": {
                    "credit": [],
                    "student": [],
                    "mortgage": [
                        {
                            "account_id": "acc-mort-hyphen",
                            "origination_principal_amount": 0.001,  # rounds to 0.00 -> must be omitted!
                            "interest_rate": {"percentage": 5.5, "type": "fixed"},
                            "loan_term": "30-year",
                            "next_monthly_payment": 1100.0,
                            "next_payment_due_date": "2026-12-01",
                        }
                    ],
                    "line_of_credit": [
                        {
                            "account_id": "acc-heloc",
                            "interest_rate": {"percentage": 8.25, "type": "variable"},
                            "minimum_payment_amount": None,
                            "next_payment_amount": 180.0,
                            "next_payment_due_date": "2026-12-05",
                        }
                    ],
                }
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-inv",
                        "balances": {"current": 1500.0, "iso_currency_code": "USD"},
                    }
                ],
                "securities": [
                    {
                        "security_id": "sec-short",
                        "name": "   ",
                        "ticker_symbol": "TSLA",
                        "type": "equity",
                        "is_cash_equivalent": False,
                    },
                    {
                        "security_id": "sec-meme",
                        "name": "Meme Coin",
                        "type": "cryptocurrency",
                        "is_cash_equivalent": False,
                    },
                ],
                "holdings": [
                    # Short position: negative institution_value & negative quantity, does not inflate auto_invested
                    {
                        "account_id": "acc-inv",
                        "security_id": "sec-short",
                        "quantity": -2,
                        "institution_price": 250.0,
                        "institution_value": -500.0,
                        "iso_currency_code": "USD",
                    },
                    # Missing security entry in `securities`
                    {
                        "account_id": "acc-inv",
                        "security_id": "sec-missing",
                        "quantity": 5,
                        "institution_price": 200.0,
                        "institution_value": 1000.0,
                        "iso_currency_code": "USD",
                    },
                    # Huge quantity (> 10^9 Units limit) -> quantity omitted, holding still valid!
                    {
                        "account_id": "acc-inv",
                        "security_id": "sec-meme",
                        "quantity": 5_000_000_000,
                        "institution_price": 0.000001,
                        "institution_value": 250.0,
                        "iso_currency_code": "USD",
                    },
                ],
            }
        if url.endswith("/investments/transactions/get"):
            trade_calls += 1
            offset = payload["options"]["offset"]
            if offset == 0:
                return {
                    "total_investment_transactions": 3,
                    "investment_transactions": [
                        # Dust quantity rounds to 0 -> must be skipped so Trade.quantity > 0 holds!
                        {
                            "investment_transaction_id": "inv-dust",
                            "account_id": "acc-inv",
                            "security_id": "sec-missing",
                            "date": "2026-11-01",
                            "type": "buy",
                            "quantity": 0.000000001,
                            "price": 100.0,
                        },
                        {
                            "investment_transaction_id": "inv-p1",
                            "account_id": "acc-inv",
                            "security_id": "sec-missing",
                            "date": "2026-11-02",
                            "type": "buy",
                            "quantity": 2,
                            "price": 200.0,
                            "fees": 1.5,
                        },
                    ],
                }
            return {
                "total_investment_transactions": 3,
                "investment_transactions": [
                    {
                        "investment_transaction_id": "inv-p2",
                        "account_id": "acc-inv",
                        "security_id": "sec-missing",
                        "date": "2026-11-03",
                        "type": "buy",
                        "quantity": 0.12345678,
                        "price": 200.0,
                    }
                ],
            }
        raise AssertionError(url)

    res = mod.PlaidPlugin(requester=rich_edge_req).sync({"state": {}}, ctx)
    parsed = parse_payload(res["data"], ["accounts", "transactions", "bills", "holdings", "trades"])
    assert parsed is not None and parsed.accounts is not None and parsed.holdings is not None
    assert trade_calls == 2

    accts = {a.external_id: a for a in parsed.accounts}
    # Only positive holdings (1000 + 250 = 1250) deducted, not negative short (-500).
    assert accts["acc-inv"].auto_invested_balance == Decimal("1250.00")
    assert accts["acc-heloc"].loan_interest_rate == Decimal("8.25")
    assert accts["acc-heloc"].loan_rate_period == "yearly_nominal"
    assert accts["acc-heloc"].minimum_payment == Decimal("180.00")
    assert accts["acc-mort-hyphen"].loan_term_months == 360
    assert accts["acc-mort-hyphen"].loan_original_amount is None

    holdings = {h.external_id: h for h in parsed.holdings}
    assert holdings["acc-inv:sec-short"].name == "TSLA"
    assert holdings["acc-inv:sec-short"].current_value == Decimal("-500")
    assert holdings["acc-inv:sec-missing"].name == "sec-missing"
    assert [t.external_id for t in (holdings["acc-inv:sec-missing"].trades or [])] == ["inv-p1", "inv-p2"]
    # The quantity columns keep eight decimals, as fractional shares and crypto need.
    assert [t.quantity for t in (holdings["acc-inv:sec-missing"].trades or [])] == [
        Decimal("2"), Decimal("0.12345678")
    ]
    assert holdings["acc-inv:sec-meme"].quantity is None

    # Truncated trades (exceeding MAX_SYNC_TRADES) omit `trades` instead of returning partial history.
    monkeypatch.setattr(mod, "MAX_SYNC_TRADES", 1)
    res_trunc = mod.PlaidPlugin(requester=rich_edge_req).sync({"state": {}}, ctx)
    assert all("trades" not in h for h in res_trunc["data"]["holdings"])

    # Empty holdings skips /investments/transactions/get entirely.
    inv_txn_called = False

    def empty_holdings_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal inv_txn_called
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-inv",
                        "name": "Empty Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 100.0, "iso_currency_code": "USD"},
                    }
                ],
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {"account_id": "acc-inv", "balances": {"current": 1000.0, "iso_currency_code": "USD"}}
                ],
                "securities": [],
                "holdings": [],
            }
        if url.endswith("/investments/transactions/get"):
            inv_txn_called = True
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    empty_res = mod.PlaidPlugin(requester=empty_holdings_req).sync({"state": {}}, ctx)
    assert empty_res["data"]["holdings"] == []
    assert inv_txn_called is False


def test_plaid_optional_products_default_off_and_primary_products_enable_their_sync():
    """enable_investments and enable_liabilities default to False so a standard
    banking connection sends no optional_products and never calls /liabilities/get
    or /investments/*, while setting products='investments' or 'liabilities' still
    enables fetching that primary product even when the switch is left blank."""
    mod = _module()

    def _ctx(config: dict[str, Any], *, with_token: bool = False):
        secrets = {"secret": "sec-1234"}
        if with_token:
            secrets["access_token"] = "access-sandbox-1"
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType(secrets),
                "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox", **config}),
                "securo": MappingProxyType({"connection_id": "conn-1"}),
            },
        )()

    # 1. Default connection (products="transactions", switches blank): NO optional_products & NO add-on calls.
    default_calls: list[tuple[str, dict[str, Any]]] = []

    def default_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        default_calls.append((url, payload))
        if url.endswith("/link/token/create"):
            return {"link_token": "link-sandbox-def", "hosted_link_url": "https://secure.plaid.com/hl/def"}
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-chk",
                        "name": "Checking",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 500.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-cc",
                        "name": "Card",
                        "type": "credit",
                        "subtype": "credit card",
                        "balances": {"current": 120.0, "limit": 2000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-inv",
                        "name": "Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 3000.0, "iso_currency_code": "USD"},
                    },
                ],
            }
        if url.endswith("/transactions/sync"):
            return {"added": [], "modified": [], "removed": [], "next_cursor": "cur-1", "has_more": False}
        raise AssertionError(f"Add-on endpoint must not be called by default: {url}")

    plugin = mod.PlaidPlugin(requester=default_req)
    plugin.oauth_url({"redirect_uri": "https://securo.example/plugins/oauth/callback"}, _ctx({"products": "transactions"}))
    create_payload = default_calls[0][1]
    assert create_payload["products"] == ["transactions"]
    assert "optional_products" not in create_payload

    sync_res = plugin.sync({"state": {}}, _ctx({"products": "transactions"}, with_token=True))
    called_endpoints = [u.split("plaid.com", 1)[1] for u, _ in default_calls[1:]]
    assert called_endpoints == ["/accounts/get", "/transactions/sync"]
    assert "holdings" not in sync_res["data"]

    # 2. Primary products="investments" with blank switches enables investments (not liabilities).
    inv_calls: list[str] = []

    def inv_primary_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        inv_calls.append(url.split("plaid.com", 1)[1])
        if url.endswith("/link/token/create"):
            assert payload["products"] == ["investments"]
            assert "optional_products" not in payload and "transactions" not in payload
            return {"link_token": "link-sandbox-inv", "hosted_link_url": "https://secure.plaid.com/hl/inv"}
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-inv",
                        "name": "M1",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 1000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-cc",
                        "name": "Card",
                        "type": "credit",
                        "subtype": "credit card",
                        "balances": {"current": 50.0, "iso_currency_code": "USD"},
                    },
                ],
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {"account_id": "acc-inv", "balances": {"current": 1000.0, "iso_currency_code": "USD"}}
                ],
                "securities": [],
                "holdings": [],
            }
        raise AssertionError(f"Unexpected endpoint: {url}")

    inv_plugin = mod.PlaidPlugin(requester=inv_primary_req)
    inv_plugin.oauth_url({}, _ctx({"products": "investments"}))
    inv_res = inv_plugin.sync({"state": {}}, _ctx({"products": "investments"}, with_token=True))
    assert inv_res["data"]["holdings"] == []
    assert "/investments/holdings/get" in inv_calls
    assert "/liabilities/get" not in inv_calls
    card = next(a for a in inv_res["data"]["accounts"] if a["external_id"] == "acc-cc")
    assert card["transactions"] == [] and card["incremental"] is True


@pytest.mark.parametrize("limited", ["/link/token/get", "/item/public_token/exchange"])
@pytest.mark.parametrize("failures", [1, 10])
def test_plaid_sign_in_waits_out_a_rate_limit(monkeypatch, limited, failures):
    mod = _module()
    waits: list[float] = []
    monkeypatch.setattr(mod.time, "sleep", waits.append)
    left = failures

    def req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal left
        if url.endswith(limited) and left:
            left -= 1
            raise mod.PlaidAPIError("slow down", status_code=429, error_type="RATE_LIMIT_EXCEEDED", error_code="X")
        if url.endswith("/link/token/get"):
            added = {"public_token": "public-1", "institution": {"institution_id": "ins_1", "name": "Bank"}}
            return {"link_sessions": [
                {"finished_at": "2026-11-27T12:00:00Z", "results": {"item_add_results": [added]}}
            ]}
        return {"access_token": "access-1", "item_id": "item-1"}

    ctx = type("Context", (), {
        "secrets": MappingProxyType({"secret": "sec-1", "pending_link_token": "link-1"}),
        "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
        "securo": MappingProxyType({}),
    })()
    plugin = mod.PlaidPlugin(requester=req)
    if failures == 1:
        assert plugin.oauth_exchange({"params": {}}, ctx)["secrets"]["access_token"] == "access-1"
        assert len(waits) == 1
    else:
        with pytest.raises(mod.RateLimited):
            plugin.oauth_exchange({"params": {}}, ctx)
        assert waits == list(mod.SIGN_IN_RETRY_WAITS)


def test_plaid_sync_refetches_accounts_for_missing_delta_account_and_keeps_cursor_if_still_absent():
    """If /transactions/sync returns a delta for an account absent from the first
    /accounts/get snapshot, sync() refetches /accounts/get once. If found, the
    delta is emitted and cursor advances; if still absent, sync() raises with
    'keeping previous cursor' so the cursor does NOT advance."""
    from app.plugins.contract import parse_payload

    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
            "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    # (a) Newly surfaced account appears on the single /accounts/get refetch -> succeeds & emits delta.
    accounts_fetches = 0

    def newly_surfaced_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal accounts_fetches
        if url.endswith("/accounts/get"):
            accounts_fetches += 1
            accts = [
                {
                    "account_id": "acc-1",
                    "name": "Checking",
                    "type": "depository",
                    "subtype": "checking",
                    "balances": {"current": 100.0, "iso_currency_code": "USD"},
                }
            ]
            if accounts_fetches >= 2:
                accts.append(
                    {
                        "account_id": "acc-new",
                        "name": "New Savings",
                        "type": "depository",
                        "subtype": "savings",
                        "balances": {"current": 500.0, "iso_currency_code": "USD"},
                    }
                )
            return {"item": {}, "accounts": accts}
        if url.endswith("/transactions/sync"):
            return {
                "added": [
                    {
                        "transaction_id": "tx-new-acc",
                        "account_id": "acc-new",
                        "amount": -500.0,
                        "iso_currency_code": "USD",
                        "date": "2026-11-20",
                        "name": "Opening Deposit",
                        "pending": False,
                    }
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "cur-new-2",
                "has_more": False,
            }
        raise AssertionError(url)

    res = mod.PlaidPlugin(requester=newly_surfaced_req).sync({"state": {"transactions_cursor": "cur-1"}}, ctx)
    assert accounts_fetches == 2
    assert res["state"]["transactions_cursor"] == "cur-new-2"
    parsed = parse_payload(res["data"], ["accounts", "transactions"])
    assert parsed is not None and parsed.accounts is not None
    by_acc = {a.external_id: a for a in parsed.accounts}
    assert set(by_acc) == {"acc-1", "acc-new"}
    assert [t.external_id for t in (by_acc["acc-new"].transactions or [])] == ["tx-new-acc"]

    # (b) Account still absent after the single refetch -> raises 'keeping previous cursor' without advancing.
    for delta_payload in (
        {
            "added": [
                {
                    "transaction_id": "tx-ghost",
                    "account_id": "acc-ghost",
                    "amount": 10.0,
                    "date": "2026-11-20",
                    "name": "Ghost Tx",
                }
            ],
            "modified": [],
            "removed": [],
            "next_cursor": "cur-must-not-save",
            "has_more": False,
        },
        {
            "added": [],
            "modified": [],
            "removed": [{"transaction_id": "tx-ghost-rem", "account_id": "acc-ghost"}],
            "next_cursor": "cur-must-not-save",
            "has_more": False,
        },
    ):
        refetch_count = 0

        def still_missing_req(url: str, payload: dict[str, Any], dp=delta_payload) -> dict[str, Any]:
            nonlocal refetch_count
            if url.endswith("/accounts/get"):
                refetch_count += 1
                return {
                    "item": {},
                    "accounts": [
                        {
                            "account_id": "acc-1",
                            "name": "Checking",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 100.0, "iso_currency_code": "USD"},
                        }
                    ],
                }
            if url.endswith("/transactions/sync"):
                return dp
            raise AssertionError(url)

        saved_state = {"transactions_cursor": "cur-prev"}
        with pytest.raises(RuntimeError, match="keeping previous cursor"):
            mod.PlaidPlugin(requester=still_missing_req).sync({"state": saved_state}, ctx)
        assert refetch_count == 2
        assert saved_state["transactions_cursor"] == "cur-prev"


def test_plaid_credit_card_null_current_balance_never_uses_available_and_reuses_saved_balance():
    """A credit card with current=null, limit=null must NEVER fall back balance
    to available (free credit) and must NOT emit available_credit without a
    same-response limit (preventing stale-limit subtraction after limit hikes):
    - current=null, limit=null, available=4500 on first sync -> balance='0.00', no available_credit
    - after current=320.50, limit=5000 -> later current=null, limit=null, available=5500
      reuses balance='320.50' with no available_credit (core keeps 320.50 debt, not -500!)
    - current=null, limit=5000, available=4500 -> emits BOTH credit_limit='5000.00' and available_credit='4500.00'
    - closed card is pruned from state['credit_card_balances']."""
    from app.plugins.contract import parse_payload
    from app.services.connection_service import _provider_to_internal_balance

    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
            "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    card_balances_queue: list[list[dict[str, Any]]] = [
        # Sync 1: current=None, limit=None, available=4500 on first sync -> balance="0.00", NO available_credit
        [
            {
                "account_id": "acc-cc",
                "name": "Card",
                "type": "credit",
                "subtype": "credit card",
                "balances": {"current": None, "limit": None, "available": 4500.0, "iso_currency_code": "USD"},
            }
        ],
        # Sync 2: current=320.50, limit=5000 reported -> balance="320.50" & cached in state["credit_card_balances"]
        [
            {
                "account_id": "acc-cc",
                "name": "Card",
                "type": "credit",
                "subtype": "credit card",
                "balances": {"current": 320.50, "limit": 5000.0, "available": 4500.0, "iso_currency_code": "USD"},
            }
        ],
        # Sync 3: current=None, limit=None, available=5500 (limit increased but omitted) -> reuses "320.50", NO available_credit
        [
            {
                "account_id": "acc-cc",
                "name": "Card",
                "type": "credit",
                "subtype": "credit card",
                "balances": {"current": None, "limit": None, "available": 5500.0, "iso_currency_code": "USD"},
            }
        ],
        # Sync 4: current=None, limit=5000, available=4500 -> emits BOTH credit_limit and available_credit,
        #         derives debt 500.00, and updates state["credit_card_balances"] to "500.00"
        [
            {
                "account_id": "acc-cc",
                "name": "Card",
                "type": "credit",
                "subtype": "credit card",
                "balances": {"current": None, "limit": 5000.0, "available": 4500.0, "iso_currency_code": "USD"},
            }
        ],
        # Sync 5: current=None, limit=None, available=5500 -> reuses derived "500.00" (NOT stale "320.50")!
        [
            {
                "account_id": "acc-cc",
                "name": "Card",
                "type": "credit",
                "subtype": "credit card",
                "balances": {"current": None, "limit": None, "available": 5500.0, "iso_currency_code": "USD"},
            }
        ],
        # Sync 6: card gone -> credit_card_balances pruned from state
        [
            {
                "account_id": "acc-chk",
                "name": "Checking",
                "type": "depository",
                "subtype": "checking",
                "balances": {"current": 100.0, "iso_currency_code": "USD"},
            }
        ],
    ]
    call_idx = 0

    def req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_idx
        if url.endswith("/accounts/get"):
            accts = card_balances_queue[call_idx]
            call_idx += 1
            return {"item": {}, "accounts": accts}
        if url.endswith("/transactions/sync"):
            return {"added": [], "modified": [], "removed": [], "next_cursor": f"cur-{call_idx}", "has_more": False}
        raise AssertionError(url)

    plugin = mod.PlaidPlugin(requester=req)

    # Sync 1: no limit -> balance="0.00" and NO available_credit
    r1 = plugin.sync({"state": {}}, ctx)
    assert "available_credit" not in r1["data"]["accounts"][0]
    p1 = parse_payload(r1["data"], ["accounts", "transactions"])
    assert p1 is not None and p1.accounts is not None
    assert p1.accounts[0].balance == Decimal("0.00")
    assert p1.accounts[0].available_credit is None
    assert p1.accounts[0].balance_published is False
    assert "credit_card_balances" not in r1["state"]

    # Sync 2: current=320.50, limit=5000 -> cached
    r2 = plugin.sync({"state": r1["state"]}, ctx)
    p2 = parse_payload(r2["data"], ["accounts", "transactions"])
    assert p2 is not None and p2.accounts is not None
    assert p2.accounts[0].balance == Decimal("320.50")
    assert p2.accounts[0].credit_limit == Decimal("5000.00")
    assert p2.accounts[0].available_credit is None
    assert r2["state"]["credit_card_balances"] == {"acc-cc": "320.50"}

    # Sync 3: current=None, limit=None, available=5500 -> reuses 320.50, NO available_credit (stale 5000 limit won't yield -500!)
    r3 = plugin.sync({"state": r2["state"]}, ctx)
    assert "available_credit" not in r3["data"]["accounts"][0]
    p3 = parse_payload(r3["data"], ["accounts", "transactions"])
    assert p3 is not None and p3.accounts is not None
    assert p3.accounts[0].balance == Decimal("320.50")
    assert p3.accounts[0].available_credit is None
    assert r3["state"]["credit_card_balances"] == {"acc-cc": "320.50"}
    # Confirm Securo core keeps 320.50 debt even when the DB account still carries stored credit_limit=5000.
    stored_balance_after_s3 = _provider_to_internal_balance(
        "plugin:your-name/plaid",
        "credit_card",
        p3.accounts[0].balance,
        available_credit=p3.accounts[0].available_credit,
        credit_limit=Decimal("5000.00"),
    )
    assert stored_balance_after_s3 == Decimal("320.50")

    # Sync 4: current=None, limit=5000, available=4500 -> emits both so core derives 500.00 debt and caches it
    r4 = plugin.sync({"state": r3["state"]}, ctx)
    p4 = parse_payload(r4["data"], ["accounts", "transactions"])
    assert p4 is not None and p4.accounts is not None
    assert p4.accounts[0].balance == Decimal("500.00")
    assert p4.accounts[0].credit_limit == Decimal("5000.00")
    assert p4.accounts[0].available_credit == Decimal("4500.00")
    assert r4["state"]["credit_card_balances"] == {"acc-cc": "500.00"}
    derived_balance = _provider_to_internal_balance(
        "plugin:your-name/plaid",
        "credit_card",
        p4.accounts[0].balance,
        available_credit=p4.accounts[0].available_credit,
        credit_limit=p4.accounts[0].credit_limit,
    )
    assert derived_balance == Decimal("500.00")

    # Sync 5: current=None, limit=None, available=5500 -> reuses derived "500.00" (NOT stale "320.50")
    r5 = plugin.sync({"state": r4["state"]}, ctx)
    assert "available_credit" not in r5["data"]["accounts"][0]
    p5 = parse_payload(r5["data"], ["accounts", "transactions"])
    assert p5 is not None and p5.accounts is not None
    assert p5.accounts[0].balance == Decimal("500.00")
    assert p5.accounts[0].available_credit is None
    assert r5["state"]["credit_card_balances"] == {"acc-cc": "500.00"}

    # Sync 6 (pruning closed card)
    r6 = plugin.sync({"state": r5["state"]}, ctx)
    assert "credit_card_balances" not in r6["state"]


@pytest.mark.parametrize(
    ("balances", "expected_balance", "published"),
    [
        ({"current": None, "available": None, "iso_currency_code": "USD"}, "0.00", False),
        ({"iso_currency_code": "USD"}, "0.00", False),
        (None, "0.00", False),
        ({"current": 0, "available": None, "iso_currency_code": "USD"}, "0.00", True),
        ({"current": None, "available": 0, "iso_currency_code": "USD"}, "0.00", True),
        ({"current": None, "available": 42.5, "iso_currency_code": "USD"}, "42.50", True),
    ],
)
def test_plaid_checking_without_any_balance_is_not_published_as_zero(
    balances, expected_balance, published
):
    """A checking account whose `current` and `available` are both missing must
    not publish 0.00 over the stored balance; a zero the bank reports still goes out."""
    from app.plugins.contract import parse_payload

    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
            "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()
    account: dict[str, Any] = {
        "account_id": "acc-chk",
        "name": "Checking",
        "type": "depository",
        "subtype": "checking",
    }
    if balances is not None:
        account["balances"] = balances

    def req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {"item": {}, "accounts": [account]}
        if url.endswith("/transactions/sync"):
            return {"added": [], "modified": [], "removed": [], "next_cursor": "cur-1", "has_more": False}
        raise AssertionError(url)

    result = mod.PlaidPlugin(requester=req).sync({"state": {}}, ctx)
    parsed = parse_payload(result["data"], ["accounts", "transactions"])
    assert parsed is not None and parsed.accounts is not None
    assert parsed.accounts[0].balance == Decimal(expected_balance)
    if published:
        assert parsed.accounts[0].balance_published is not False
    else:
        assert parsed.accounts[0].balance_published is False


def test_plaid_bool_config_rejects_unrecognized_strings_before_api_calls():
    """Typoed or invalid boolean config values (e.g. 'flase', 'maybe') on
    enable_investments / enable_liabilities must raise ValueError before calling
    /link/token/create or /accounts/get so paid add-ons are never silently enabled."""
    mod = _module()

    # Valid true/false literals, native bools, and blank/None default preservation.
    for true_val in (True, "true", "TRUE", " 1 ", "yes", "On"):
        assert mod._bool_config({"enable_investments": true_val}, "enable_investments", default=False) is True
    for false_val in (False, "false", "FALSE", " 0 ", "no", "Off"):
        assert mod._bool_config({"enable_investments": false_val}, "enable_investments", default=True) is False
    for blank_val in (None, "", "   "):
        assert mod._bool_config({"enable_investments": blank_val}, "enable_investments", default=False) is False
        assert mod._bool_config({"enable_investments": blank_val}, "enable_investments", default=True) is True

    calls: list[str] = []

    def fail_if_called(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(url)
        raise AssertionError(f"Plaid API must not be called on invalid bool config: {url}")

    plugin = mod.PlaidPlugin(requester=fail_if_called)

    for key in ("enable_investments", "enable_liabilities"):
        for bad_val in ("flase", "maybe", "2", "enabled"):
            ctx = type(
                "Context",
                (),
                {
                    "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
                    "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox", key: bad_val}),
                    "securo": MappingProxyType({"connection_id": "conn-1"}),
                },
            )()
            create_ctx = type(
                "Context",
                (),
                {
                    "secrets": MappingProxyType({"secret": "sec-1234"}),
                    "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox", key: bad_val}),
                    "securo": MappingProxyType({"connection_id": "conn-1"}),
                },
            )()
            with pytest.raises(ValueError, match=key):
                plugin.oauth_url({"redirect_uri": "https://securo.example/plugins/oauth/callback"}, create_ctx)
            with pytest.raises(ValueError, match=key):
                plugin.oauth_url({"redirect_uri": "https://securo.example/plugins/oauth/callback"}, ctx)
            with pytest.raises(ValueError, match=key):
                plugin.sync({"state": {}}, ctx)
    assert calls == []


def test_plaid_disconnect_and_item_replacement_remove_old_item():
    """Verify disconnect() calls POST /item/remove best-effort (treating idempotent
    Plaid codes as removed=True and never raising on errors) and oauth_exchange()
    removes the replaced Item best-effort after securing the new access_token."""
    mod = _module()

    def _ctx(
        secrets: dict[str, Any],
        config: dict[str, Any] | None = None,
    ) -> Any:
        cfg = {"client_id": "cid-1234", "environment": "sandbox", **(config or {})}
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType(secrets),
                "config": MappingProxyType(cfg),
                "securo": MappingProxyType({"connection_id": "conn-1"}),
            },
        )()

    # 1. disconnect() with 200 OK returns removed=True and sends exact /item/remove payload.
    fake = FakePlaidServer(mod)
    res_ok = mod.PlaidPlugin(requester=fake).disconnect(
        {"state": {}},
        _ctx({"secret": "sec-1234", "access_token": "access-sandbox-tok-1"}),
    )
    assert res_ok == {"removed": True}
    assert fake.removed_access_tokens == ["access-sandbox-tok-1"]
    remove_url, remove_payload = fake.calls[-1]
    assert remove_url == "https://sandbox.plaid.com/item/remove"
    assert remove_payload == {
        "client_id": "cid-1234",
        "secret": "sec-1234",
        "access_token": "access-sandbox-tok-1",
    }

    # 2. Idempotent codes (Item definitively gone/revoked) are treated as removed=True.
    for code in (
        "ITEM_NOT_FOUND",
        "ITEM_CONCURRENTLY_DELETED",
        "USER_PERMISSION_REVOKED",
    ):
        def _idempotent_err(url: str, payload: dict[str, Any], err_code: str = code) -> dict[str, Any]:
            raise mod.PlaidAPIError(
                f"{err_code}: already gone",
                status_code=400,
                error_type="INVALID_INPUT",
                error_code=err_code,
            )

        res = mod.PlaidPlugin(requester=_idempotent_err).disconnect(
            {"state": {}},
            _ctx({"secret": "sec-1234", "access_token": "access-sandbox-gone"}),
        )
        assert res == {"removed": True}, code

    # INVALID_ACCESS_TOKEN can indicate a wrong-environment token rather than a removed Item,
    # so it must NOT be treated as confirmed removal.
    def _invalid_token_err(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise mod.PlaidAPIError(
            "INVALID_ACCESS_TOKEN: wrong environment",
            status_code=400,
            error_type="INVALID_INPUT",
            error_code="INVALID_ACCESS_TOKEN",
        )

    assert mod.PlaidPlugin(requester=_invalid_token_err).disconnect(
        {"state": {}},
        _ctx({"secret": "sec-1234", "access_token": "access-production-tok"}),
    ) == {"removed": False}

    # 3. Non-fatal failures (500, 429, network, invalid API keys, bad config, missing creds)
    #    return removed=False without raising.
    non_fatal_requesters: list[Any] = [
        lambda u, p: (_ for _ in ()).throw(
            mod.PlaidAPIError(
                "INTERNAL_SERVER_ERROR: boom",
                status_code=500,
                error_type="API_ERROR",
                error_code="INTERNAL_SERVER_ERROR",
            )
        ),
        lambda u, p: (_ for _ in ()).throw(
            mod.PlaidAPIError(
                "RATE_LIMIT_EXCEEDED: slow down",
                status_code=429,
                error_type="RATE_LIMIT_EXCEEDED",
                error_code="ITEM_REMOVE_LIMIT",
            )
        ),
        lambda u, p: (_ for _ in ()).throw(
            mod.PlaidAPIError(
                "INVALID_API_KEYS: bad key",
                status_code=400,
                error_type="INVALID_INPUT",
                error_code="INVALID_API_KEYS",
            )
        ),
        lambda u, p: (_ for _ in ()).throw(RuntimeError("network unreachable")),
    ]
    for req in non_fatal_requesters:
        assert mod.PlaidPlugin(requester=req).disconnect(
            {"state": {}},
            _ctx({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
        ) == {"removed": False}

    called: list[str] = []

    def _fail_if_called(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        called.append(url)
        raise AssertionError("Should not call Plaid")

    # Missing/blank access_token skips quietly (`skipped=True`); missing secret/client_id/bad env -> removed=False.
    assert mod.PlaidPlugin(requester=_fail_if_called).disconnect(
        {"state": {}}, _ctx({"secret": "sec-1234"})
    ) == {"removed": False, "skipped": True}
    assert mod.PlaidPlugin(requester=_fail_if_called).disconnect(
        {"state": {}}, _ctx({"secret": "sec-1234", "access_token": "   "})
    ) == {"removed": False, "skipped": True}
    assert mod.PlaidPlugin(requester=_fail_if_called).disconnect(
        {"state": {}}, _ctx({"access_token": "access-sandbox-1"})
    ) == {"removed": False}
    assert mod.PlaidPlugin(requester=_fail_if_called).disconnect(
        {"state": {}},
        _ctx({"secret": "sec-1234", "access_token": "access-sandbox-1"}, {"client_id": ""}),
    ) == {"removed": False}
    assert mod.PlaidPlugin(requester=_fail_if_called).disconnect(
        {"state": {}},
        _ctx({"secret": "sec-1234", "access_token": "access-sandbox-1"}, {"environment": "invalid"}),
    ) == {"removed": False}
    assert called == []

    # 4. oauth_exchange() replacing an Item must NOT call /item/remove prematurely before
    #    Securo commits the new secrets; instead it returns `retire_previous=True` so
    #    `finish_oauth` runs `disconnect` on the old credentials after commit.
    call_order: list[tuple[str, str]] = []

    def _replace_exchange(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = "/" + url.split("://", 1)[1].split("/", 1)[1]
        if endpoint == "/link/token/get":
            call_order.append((endpoint, str(payload.get("link_token"))))
            return {
                "link_sessions": [
                    {
                        "finished_at": "2026-11-27T12:00:00Z",
                        "results": {
                            "item_add_results": [
                                {
                                    "public_token": "public-sandbox-replacement",
                                    "institution": {"institution_id": "ins_2", "name": "Bank Two"},
                                }
                            ]
                        },
                    }
                ]
            }
        if endpoint == "/item/public_token/exchange":
            call_order.append((endpoint, str(payload.get("public_token"))))
            return {"access_token": "access-sandbox-new", "item_id": "item-new"}
        raise AssertionError(f"Unexpected endpoint {endpoint}")

    exchanged = mod.PlaidPlugin(requester=_replace_exchange).oauth_exchange(
        {
            "params": {},
            "connection_state": {
                "transactions_cursor": "stale-cursor",
                "credit_card_balances": {"acc-cc": "100.00"},
            },
        },
        _ctx(
            {
                "secret": "sec-1234",
                "access_token": "access-sandbox-old",
                "item_id": "item-old",
                "pending_link_token": "link-sandbox-replace",
                "pending_link_mode": "create",
            }
        ),
    )
    assert call_order == [
        ("/link/token/get", "link-sandbox-replace"),
        ("/item/public_token/exchange", "public-sandbox-replacement"),
    ]
    assert exchanged["secrets"]["access_token"] == "access-sandbox-new"
    assert exchanged["secrets"]["item_id"] == "item-new"
    assert exchanged.get("retire_previous") is True
    assert "transactions_cursor" not in exchanged["state"]
    assert "credit_card_balances" not in exchanged["state"]

    # 5. If Plaid somehow returns the exact same access_token with a different item_id,
    #    retire_previous must NOT be set and /item/remove must NOT be called.
    same_token_calls: list[str] = []

    def _same_token_exchange(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = "/" + url.split("://", 1)[1].split("/", 1)[1]
        same_token_calls.append(endpoint)
        if endpoint == "/link/token/get":
            return {
                "link_sessions": [
                    {
                        "finished_at": "2026-11-27T12:00:00Z",
                        "results": {
                            "item_add_results": [{"public_token": "public-sandbox-same"}]
                        },
                    }
                ]
            }
        if endpoint == "/item/public_token/exchange":
            return {"access_token": "access-sandbox-same", "item_id": "item-2"}
        raise AssertionError(f"Must not call {endpoint}")

    same_res = mod.PlaidPlugin(requester=_same_token_exchange).oauth_exchange(
        {"params": {}},
        _ctx(
            {
                "secret": "sec-1234",
                "access_token": "access-sandbox-same",
                "item_id": "item-1",
                "pending_link_token": "link-sandbox-same",
            }
        ),
    )
    assert "/item/remove" not in same_token_calls
    assert same_res.get("retire_previous") is not True


def test_plaid_user_permission_revoked_removes_item_and_falls_back_to_create():
    """When Update Mode /link/token/create fails with USER_PERMISSION_REVOKED,
    Plaid docs require deleting the revoked Item best-effort via /item/remove
    and launching a fresh create-mode Link session."""
    mod = _module()

    def _ctx() -> Any:
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType(
                    {"secret": "sec-1234", "access_token": "access-sandbox-revoked"}
                ),
                "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox"}),
                "securo": MappingProxyType({"connection_id": "conn-revoked"}),
            },
        )()

    for remove_fails in (False, True):
        events: list[tuple[str, dict[str, Any]]] = []

        def _req(url: str, payload: dict[str, Any], fail_remove: bool = remove_fails) -> dict[str, Any]:
            endpoint = "/" + url.split("://", 1)[1].split("/", 1)[1]
            events.append((endpoint, dict(payload)))
            if endpoint == "/link/token/create" and "access_token" in payload:
                raise mod.PlaidAPIError(
                    "USER_PERMISSION_REVOKED: user revoked access at institution",
                    status_code=400,
                    error_type="ITEM_ERROR",
                    error_code="USER_PERMISSION_REVOKED",
                )
            if endpoint == "/item/remove":
                if fail_remove:
                    raise RuntimeError("transient network error during /item/remove")
                return {"request_id": "req-rm-revoked"}
            if endpoint == "/link/token/create":
                return {
                    "link_token": "link-sandbox-fresh-after-revoke",
                    "hosted_link_url": "https://secure.plaid.com/hl/fresh-after-revoke",
                }
            raise AssertionError(f"Unexpected endpoint {endpoint}")

        res = mod.PlaidPlugin(requester=_req).oauth_url(
            {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
            _ctx(),
        )
        assert [ep for ep, _ in events] == [
            "/link/token/create",
            "/item/remove",
            "/link/token/create",
        ]
        assert events[0][1]["access_token"] == "access-sandbox-revoked"
        assert events[1][1]["access_token"] == "access-sandbox-revoked"
        assert "access_token" not in events[2][1]
        assert events[2][1]["products"] == ["transactions"]
        assert res["url"] == "https://secure.plaid.com/hl/fresh-after-revoke"
        assert res["secrets"] == {
            "pending_link_token": "link-sandbox-fresh-after-revoke",
            "pending_link_mode": "create",
        }


def test_plaid_update_mode_additional_consented_products_and_rejection_fallback():
    """Update Mode omits additional_consented_products by default, passes opted-in
    liabilities/investments when enabled, retries plain Update Mode if Plaid
    rejects additional_consented_products, and still falls back to create mode
    if the retry hits a reset code."""
    mod = _module()

    def _ctx(config: dict[str, Any] | None = None) -> Any:
        cfg = {"client_id": "cid-1234", "environment": "sandbox", **(config or {})}
        return type(
            "Context",
            (),
            {
                "secrets": MappingProxyType(
                    {"secret": "sec-1234", "access_token": "access-sandbox-existing"}
                ),
                "config": MappingProxyType(cfg),
                "securo": MappingProxyType({"connection_id": "conn-upd"}),
            },
        )()

    # 1. Default config (add-ons off): no additional_consented_products sent.
    default_calls: list[dict[str, Any]] = []

    def _ok_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        default_calls.append(dict(payload))
        return {
            "link_token": "link-sandbox-upd-ok",
            "hosted_link_url": "https://hosted.plaid.com/link/upd-ok",
        }

    mod.PlaidPlugin(requester=_ok_req).oauth_url(
        {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
        _ctx(),
    )
    assert len(default_calls) == 1
    assert default_calls[0]["access_token"] == "access-sandbox-existing"
    assert "products" not in default_calls[0]
    assert "additional_consented_products" not in default_calls[0]

    # 2. Opting into liabilities only sends ["liabilities"]; both sends ["investments", "liabilities"].
    for cfg, expected in (
        ({"enable_liabilities": "true"}, ["liabilities"]),
        ({"enable_investments": "true"}, ["investments"]),
        ({"enable_investments": "true", "enable_liabilities": "true"}, ["investments", "liabilities"]),
    ):
        calls: list[dict[str, Any]] = []

        def _rec(url: str, payload: dict[str, Any], bucket: list[dict[str, Any]] = calls) -> dict[str, Any]:
            bucket.append(dict(payload))
            return {
                "link_token": "link-sandbox-upd-opt",
                "hosted_link_url": "https://hosted.plaid.com/link/upd-opt",
            }

        mod.PlaidPlugin(requester=_rec).oauth_url(
            {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
            _ctx(cfg),
        )
        assert len(calls) == 1
        assert calls[0]["access_token"] == "access-sandbox-existing"
        assert "products" not in calls[0]
        assert calls[0]["additional_consented_products"] == expected

    # 3. Plaid rejecting additional_consented_products with INVALID_PRODUCT / INVALID_FIELD
    #    (or PRODUCTS_NOT_SUPPORTED / PRODUCT_NOT_ENABLED) retries plain Update Mode cleanly.
    for reject_code in (
        "INVALID_PRODUCT",
        "INVALID_FIELD",
        "PRODUCTS_NOT_SUPPORTED",
        "PRODUCT_NOT_ENABLED",
    ):
        retry_calls: list[dict[str, Any]] = []

        def _reject_consent(
            url: str,
            payload: dict[str, Any],
            code: str = reject_code,
            bucket: list[dict[str, Any]] = retry_calls,
        ) -> dict[str, Any]:
            bucket.append(dict(payload))
            if "additional_consented_products" in payload:
                raise mod.PlaidAPIError(
                    f"{code}: additional_consented_products not supported",
                    status_code=400,
                    error_type="INVALID_REQUEST",
                    error_code=code,
                )
            return {
                "link_token": "link-sandbox-upd-plain",
                "hosted_link_url": "https://hosted.plaid.com/link/upd-plain",
            }

        res = mod.PlaidPlugin(requester=_reject_consent).oauth_url(
            {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
            _ctx({"enable_liabilities": "true"}),
        )
        assert len(retry_calls) == 2, reject_code
        assert retry_calls[0]["additional_consented_products"] == ["liabilities"]
        assert "additional_consented_products" not in retry_calls[1]
        assert retry_calls[1]["access_token"] == "access-sandbox-existing"
        assert res["url"] == "https://hosted.plaid.com/link/upd-plain"
        assert res["secrets"] == {"pending_link_token": "link-sandbox-upd-plain"}

    # 4. Without additional_consented_products, INVALID_FIELD raises immediately (no pointless retry).
    single_call_count = 0

    def _plain_invalid_field(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal single_call_count
        single_call_count += 1
        raise mod.PlaidAPIError(
            "INVALID_FIELD: bad country_codes",
            status_code=400,
            error_type="INVALID_REQUEST",
            error_code="INVALID_FIELD",
        )

    with pytest.raises(mod.PlaidAPIError, match="INVALID_FIELD"):
        mod.PlaidPlugin(requester=_plain_invalid_field).oauth_url(
            {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
            _ctx(),
        )
    assert single_call_count == 1

    # 5. If plain Update Mode retry after INVALID_FIELD hits USER_PERMISSION_REVOKED,
    #    we still call /item/remove best-effort and fall back to fresh create mode.
    chained_events: list[tuple[str, dict[str, Any]]] = []

    def _reject_then_revoked(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = "/" + url.split("://", 1)[1].split("/", 1)[1]
        chained_events.append((endpoint, dict(payload)))
        if endpoint == "/link/token/create" and "additional_consented_products" in payload:
            raise mod.PlaidAPIError(
                "INVALID_FIELD: unsupported",
                status_code=400,
                error_type="INVALID_REQUEST",
                error_code="INVALID_FIELD",
            )
        if endpoint == "/link/token/create" and "access_token" in payload:
            raise mod.PlaidAPIError(
                "USER_PERMISSION_REVOKED: revoked",
                status_code=400,
                error_type="ITEM_ERROR",
                error_code="USER_PERMISSION_REVOKED",
            )
        if endpoint == "/item/remove":
            return {"request_id": "req-rm-chained"}
        return {
            "link_token": "link-sandbox-chained-fresh",
            "hosted_link_url": "https://hosted.plaid.com/link/chained-fresh",
        }

    chained_res = mod.PlaidPlugin(requester=_reject_then_revoked).oauth_url(
        {"redirect_uri": "https://securo.example/plugins/oauth/callback"},
        _ctx({"enable_investments": "true"}),
    )
    assert [ep for ep, _ in chained_events] == [
        "/link/token/create",
        "/link/token/create",
        "/item/remove",
        "/link/token/create",
    ]
    assert chained_res["secrets"] == {
        "pending_link_token": "link-sandbox-chained-fresh",
        "pending_link_mode": "create",
    }


def test_plaid_counterparties_payee_priority():
    """When merchant_name is absent, payee selection prefers CounterpartyType priority
    (merchant > income_source > marketplace > payment_app > payment_terminal >
    financial_institution > delivery_service > other > unknown), preserving order on ties,
    while merchant_name still wins when present."""
    from app.plugins.contract import parse_payload

    mod = _module()

    # Direct unit assertions on _pick_counterparty_name
    assert mod._pick_counterparty_name(None) == ""
    assert mod._pick_counterparty_name("not-a-list") == ""
    assert mod._pick_counterparty_name([{"name": "   ", "type": "merchant"}, "junk"]) == ""

    # merchant beats every lower-priority type even when listed last
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Square", "type": "payment_terminal"},
                {"name": "Chase", "type": "financial_institution"},
                {"name": "Uber Eats", "type": "delivery_service"},
                {"name": "Blue Bottle Coffee", "type": "merchant"},
            ]
        )
        == "Blue Bottle Coffee"
    )
    # income_source beats financial_institution & marketplace
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Bank of America", "type": "financial_institution"},
                {"name": "Stripe Market", "type": "marketplace"},
                {"name": "Acme Payroll", "type": "income_source"},
            ]
        )
        == "Acme Payroll"
    )
    # marketplace beats payment_app & payment_terminal
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Square", "type": "payment_terminal"},
                {"name": "PayPal", "type": "payment_app"},
                {"name": "Etsy", "type": "marketplace"},
            ]
        )
        == "Etsy"
    )
    # payment_app beats payment_terminal & financial_institution
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Chase", "type": "financial_institution"},
                {"name": "Toast POS", "type": "payment_terminal"},
                {"name": "Venmo", "type": "payment_app"},
            ]
        )
        == "Venmo"
    )
    # payment_terminal > financial_institution > delivery_service > other > unknown
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Misc", "type": "other"},
                {"name": "DoorDash", "type": "delivery_service"},
                {"name": "Wells Fargo", "type": "financial_institution"},
                {"name": "Clover", "type": "payment_terminal"},
            ]
        )
        == "Clover"
    )
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Future Corp", "type": "brand_new_type"},
                {"name": "DoorDash", "type": "delivery_service"},
                {"name": "Wells Fargo", "type": "financial_institution"},
            ]
        )
        == "Wells Fargo"
    )
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Unknown Co"},
                {"name": "Generic Other", "type": "other"},
                {"name": "DoorDash", "type": "delivery_service"},
            ]
        )
        == "DoorDash"
    )
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "Unknown Co"},
                {"name": "Generic Other", "type": "other"},
            ]
        )
        == "Generic Other"
    )
    # Ties preserve first non-empty entry in Plaid's order
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "   ", "type": "merchant"},
                {"name": "First Merchant", "type": "merchant"},
                {"name": "Second Merchant", "type": "merchant"},
            ]
        )
        == "First Merchant"
    )
    assert (
        mod._pick_counterparty_name(
            [
                {"name": "First Unknown"},
                {"name": "Second Unknown"},
            ]
        )
        == "First Unknown"
    )

    # End-to-end sync + Securo contract check verifying merchant_name precedence & counterparty priority
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1234", "access_token": "access-sandbox-1"}),
            "config": MappingProxyType({"client_id": "cid-1234", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    def _sync_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "item": {},
                "accounts": [
                    {
                        "account_id": "acc-1",
                        "name": "Checking",
                        "type": "depository",
                        "subtype": "checking",
                        "balances": {"current": 500, "iso_currency_code": "USD"},
                    }
                ],
            }
        return {
            "added": [
                {
                    "transaction_id": "tx-merchant-name-wins",
                    "account_id": "acc-1",
                    "amount": 12.50,
                    "date": "2026-11-20",
                    "name": "SQ *BLUE BOTTLE",
                    "merchant_name": "Blue Bottle",
                    "counterparties": [
                        {"name": "Square", "type": "payment_terminal"},
                        {"name": "Other Merchant", "type": "merchant"},
                    ],
                },
                {
                    "transaction_id": "tx-cp-priority",
                    "account_id": "acc-1",
                    "amount": 25.00,
                    "date": "2026-11-20",
                    "name": "UBER EATS CHIPOTLE",
                    "merchant_name": None,
                    "counterparties": [
                        {"name": "Uber Eats", "type": "delivery_service"},
                        {"name": "Chipotle", "type": "merchant"},
                    ],
                },
                {
                    "transaction_id": "tx-payroll",
                    "account_id": "acc-1",
                    "amount": -3000.00,
                    "date": "2026-11-20",
                    "name": "DIRECT DEP ACME",
                    "merchant_name": None,
                    "counterparties": [
                        {"name": "Chase", "type": "financial_institution"},
                        {"name": "Acme Corp", "type": "income_source"},
                    ],
                },
            ],
            "modified": [],
            "removed": [],
            "next_cursor": "cur-cp-1",
            "has_more": False,
        }

    res = mod.PlaidPlugin(requester=_sync_req).sync({"state": {}}, ctx)
    parsed = parse_payload(res["data"], ["accounts", "transactions"])
    assert parsed is not None and parsed.accounts is not None
    by_id = {t.external_id: t for t in (parsed.accounts[0].transactions or [])}
    assert by_id["tx-merchant-name-wins"].payee == "Blue Bottle"
    assert by_id["tx-cp-priority"].payee == "Chipotle"
    assert by_id["tx-payroll"].payee == "Acme Corp"


def test_plaid_holdings_malformed_usdt_same_snapshot_and_missing_bill_due_date():
    """Unit coverage for Plaid holdings & liability invariants:
    1. Malformed holding rows (`[None]` or missing `account_id`) omit the snapshot
       instead of publishing `[]`, while a genuinely empty list stays `[]`.
    2. An unrepresentable currency (`USDT`) marks that account `holdings_incomplete`
       without blocking sibling investment accounts.
    3. Credit card and line-of-credit liabilities omit `bills` when
       `next_payment_due_date` is null instead of falling back to statement date.
    4. Investment cash residual uses `/investments/holdings/get` account balances
       so gross balance and holdings total come from the same Item snapshot.
    5. Manifest labels explain when blank add-on switches default to true."""
    mod = _module()
    ctx = type(
        "Ctx",
        (),
        {
            "config": {
                "client_id": "cid",
                "environment": "sandbox",
                "enable_investments": "true",
                "enable_liabilities": "true",
            },
            "secrets": {"secret": "sec", "access_token": "tok-1"},
            "securo": {},
        },
    )()

    # 1. Malformed holdings row omits `holdings`; genuine empty list publishes `[]`.
    def _make_holdings_req(holdings_list):
        def _req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
            if url.endswith("/accounts/get"):
                return {
                    "accounts": [
                        {
                            "account_id": "acc-inv-1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 1000.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            if url.endswith("/investments/holdings/get"):
                return {
                    "accounts": [
                        {
                            "account_id": "acc-inv-1",
                            "balances": {"current": 1000.0, "iso_currency_code": "USD"},
                        }
                    ],
                    "securities": [],
                    "holdings": holdings_list,
                }
            if url.endswith("/investments/transactions/get"):
                return {"total_investment_transactions": 0, "investment_transactions": []}
            raise AssertionError(url)

        return _req

    malformed_res = mod.PlaidPlugin(requester=_make_holdings_req([None])).sync({"state": {}}, ctx)
    assert "holdings" not in malformed_res["data"]

    missing_acc_res = mod.PlaidPlugin(
        requester=_make_holdings_req([{"security_id": "sec-1", "institution_value": 100.0}])
    ).sync({"state": {}}, ctx)
    assert "holdings" not in missing_acc_res["data"]

    empty_res = mod.PlaidPlugin(requester=_make_holdings_req([])).sync({"state": {}}, ctx)
    assert empty_res["data"]["holdings"] == []

    # 2, 3, 4: USDT marks only its account incomplete, null due date omits bills,
    # and investment balance comes from /investments/holdings/get (same Item snapshot).
    def _combined_req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-inv-ok",
                        "name": "Main Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        # Stale snapshot balance ($1000) vs $1250 in /investments/holdings/get.
                        "balances": {"current": 1000.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-inv-usdt",
                        "name": "Crypto Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 500.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-cc-nodue",
                        "name": "Paid Card",
                        "type": "credit",
                        "subtype": "credit card",
                        "balances": {"current": 0.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-loc-nodue",
                        "name": "Paid LOC",
                        "type": "credit",
                        "subtype": "line of credit",
                        "balances": {"current": 0.0, "iso_currency_code": "USD"},
                    },
                ]
            }
        if url.endswith("/transactions/sync"):
            return {
                "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
                "added": [],
                "modified": [],
                "removed": [],
                "next_cursor": "cur-1",
                "has_more": False,
            }
        if url.endswith("/liabilities/get"):
            return {
                "liabilities": {
                    "credit": [
                        {
                            "account_id": "acc-cc-nodue",
                            "minimum_payment_amount": 0.0,
                            "next_payment_due_date": None,
                            "last_statement_issue_date": "2026-11-18",
                            "last_statement_balance": 320.50,
                        }
                    ],
                    "line_of_credit": [
                        {
                            "account_id": "acc-loc-nodue",
                            "minimum_payment_amount": 0.0,
                            "next_payment_due_date": None,
                            "last_statement_issue_date": "2026-11-12",
                            "last_statement_balance": 800.0,
                        }
                    ],
                    "student": [],
                    "mortgage": [],
                }
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-inv-ok",
                        "balances": {"current": 1250.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-inv-usdt",
                        "balances": {"current": 500.0, "iso_currency_code": "USD"},
                    },
                ],
                "securities": [
                    {"security_id": "sec-vti", "name": "VTI", "ticker_symbol": "VTI", "type": "etf"},
                    {"security_id": "sec-usdt", "name": "Tether", "ticker_symbol": "USDT", "type": "cryptocurrency"},
                ],
                "holdings": [
                    {
                        "account_id": "acc-inv-ok",
                        "security_id": "sec-vti",
                        "quantity": 4.0,
                        "institution_price": 250.0,
                        "institution_value": 1000.0,
                        "iso_currency_code": "USD",
                    },
                    {
                        "account_id": "acc-inv-usdt",
                        "security_id": "sec-usdt",
                        "quantity": 500.0,
                        "institution_price": 1.0,
                        "institution_value": 500.0,
                        "unofficial_currency_code": "USDT",
                    },
                ],
            }
        if url.endswith("/investments/transactions/get"):
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    combined = mod.PlaidPlugin(requester=_combined_req).sync({"state": {}}, ctx)
    accts = {a["external_id"]: a for a in combined["data"]["accounts"]}
    # Gross balance from /investments/holdings/get ($1250) paired with $1000 holdings -> $250 cash residual.
    assert accts["acc-inv-ok"]["balance"] == "1250.00"
    assert accts["acc-inv-ok"]["auto_invested_balance"] == "1000.00"
    assert "holdings_incomplete" not in accts["acc-inv-ok"]
    assert accts["acc-inv-usdt"].get("holdings_incomplete") is True
    assert [h["external_id"] for h in combined["data"]["holdings"]] == ["acc-inv-ok:sec-vti"]
    # Null next_payment_due_date omits bills while preserving other liability fields.
    assert "bills" not in accts["acc-cc-nodue"]
    assert accts["acc-cc-nodue"]["statement_close_day"] == 18
    assert accts["acc-cc-nodue"]["minimum_payment"] == "0.00"
    assert "bills" not in accts["acc-loc-nodue"]
    assert accts["acc-loc-nodue"]["statement_close_day"] == 12

    # 5. Manifest labels clarify when blank add-on switches default to true.
    manifest = _manifest()
    fields = {
        f["key"]: f["label"]
        for f in manifest["contributes"]["integrations"][0]["fields"]
    }
    assert "unless investments is a primary product" in fields["enable_investments"]["en"]
    assert "produto principal" in fields["enable_investments"]["pt-BR"]
    assert "unless liabilities is a primary product" in fields["enable_liabilities"]["en"]
    assert "produto principal" in fields["enable_liabilities"]["pt-BR"]


def test_plaid_holdings_null_balances_never_pair_older_gross_with_new_holdings():
    """When /accounts/get reports gross $1000 and /investments/holdings/get
    reports $1000 of securities with BOTH current and available null, Plaid must
    not pair the older gross with the new deduction; instead it falls back to
    an incomplete snapshot while preserving available-only cash accounts."""
    mod = _module()
    ctx = type(
        "Ctx",
        (),
        {
            "config": {
                "client_id": "cid",
                "environment": "sandbox",
                "enable_investments": "true",
            },
            "secrets": {"secret": "sec", "access_token": "tok-null-bal"},
            "securo": {"connection_id": "conn-null-bal"},
        },
    )()

    def _req(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-null-bal",
                        "name": "Stale Gross Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 1000.0, "available": None, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-avail-only",
                        "name": "Avail Cash Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": None, "available": 250.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-ok",
                        "name": "Complete Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {"current": 1000.0, "available": None, "iso_currency_code": "USD"},
                    },
                ]
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-null-bal",
                        "balances": {"current": None, "available": None, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-avail-only",
                        "balances": {"current": None, "available": 250.0, "iso_currency_code": "USD"},
                    },
                    {
                        "account_id": "acc-ok",
                        "balances": {"current": 1200.0, "available": None, "iso_currency_code": "USD"},
                    },
                ],
                "securities": [
                    {"security_id": "sec-vti", "name": "VTI", "ticker_symbol": "VTI", "type": "etf"},
                ],
                "holdings": [
                    {
                        "account_id": "acc-null-bal",
                        "security_id": "sec-vti",
                        "quantity": 4,
                        "institution_price": 250.0,
                        "institution_value": 1000.0,
                        "iso_currency_code": "USD",
                    },
                    {
                        "account_id": "acc-avail-only",
                        "security_id": "sec-vti",
                        "quantity": 2,
                        "institution_price": 250.0,
                        "institution_value": 500.0,
                        "iso_currency_code": "USD",
                    },
                    {
                        "account_id": "acc-ok",
                        "security_id": "sec-vti",
                        "quantity": 4,
                        "institution_price": 250.0,
                        "institution_value": 1000.0,
                        "iso_currency_code": "USD",
                    },
                ],
            }
        if url.endswith("/investments/transactions/get"):
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    res = mod.PlaidPlugin(requester=_req).sync({"state": {}}, ctx)
    accts = {a["external_id"]: a for a in res["data"]["accounts"]}
    # acc-null-bal uses explicit incomplete-snapshot fallback (no new holdings emitted).
    assert accts["acc-null-bal"]["balance"] == "1000.00"
    assert accts["acc-null-bal"]["holdings_incomplete"] is True
    assert accts["acc-null-bal"]["auto_invested_balance"] == "1000.00"
    # acc-avail-only preserves available-only cash behavior without deduction.
    assert accts["acc-avail-only"]["balance"] == "250.00"
    assert "auto_invested_balance" not in accts["acc-avail-only"]
    assert "holdings_incomplete" not in accts["acc-avail-only"]
    # acc-ok uses /investments/holdings/get gross ($1200) with $1000 holdings.
    assert accts["acc-ok"]["balance"] == "1200.00"
    assert accts["acc-ok"]["auto_invested_balance"] == "1000.00"
    assert {h["external_id"] for h in res["data"]["holdings"]} == {
        "acc-avail-only:sec-vti",
        "acc-ok:sec-vti",
    }


def test_plaid_empty_holdings_without_holdings_balance_stays_authoritative_and_avoids_stale_gross():
    """When `/investments/holdings/get` returns `holdings: []` and omits a usable
    balance for an investment account, that account must stay authoritative
    (so `holdings: []` is emitted and liquidated positions are archived): prefer
    available cash when reported, preserve `/accounts/get`'s known `current`
    balance for cash-only brokerages when `available` is null, and emit zero
    only when neither balance is reported."""
    mod = _module()
    ctx = type(
        "Ctx",
        (),
        {
            "config": {
                "client_id": "cid",
                "environment": "sandbox",
                "enable_investments": "true",
            },
            "secrets": {"secret": "sec", "access_token": "tok-1"},
            "securo": {},
        },
    )()

    def _req(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-empty-avail",
                        "name": "Liquidated With Cash",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {
                            "current": 5000.0,
                            "available": 120.0,
                            "iso_currency_code": "USD",
                        },
                    },
                    {
                        "account_id": "acc-empty-cash-only",
                        "name": "Cash Only Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {
                            "current": 5000.0,
                            "available": None,
                            "iso_currency_code": "USD",
                        },
                    },
                    {
                        "account_id": "acc-empty-zero",
                        "name": "No Balance Reported",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {
                            "current": None,
                            "available": None,
                            "iso_currency_code": "USD",
                        },
                    },
                ]
            }
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-empty-avail",
                        "balances": {
                            "current": None,
                            "available": None,
                            "iso_currency_code": "USD",
                        },
                    },
                ],
                "securities": [],
                "holdings": [],
            }
        if url.endswith("/investments/transactions/get"):
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    res = mod.PlaidPlugin(requester=_req).sync({"state": {}}, ctx)
    accts = {a["external_id"]: a for a in res["data"]["accounts"]}
    assert res["data"]["holdings"] == []
    for ext_id in ("acc-empty-avail", "acc-empty-cash-only", "acc-empty-zero"):
        assert "holdings_incomplete" not in accts[ext_id]
        assert "auto_invested_balance" not in accts[ext_id]
    assert accts["acc-empty-avail"]["balance"] == "120.00"
    assert "balance_published" not in accts["acc-empty-avail"]
    assert accts["acc-empty-cash-only"]["balance"] == "5000.00"
    assert "balance_published" not in accts["acc-empty-cash-only"]
    assert accts["acc-empty-zero"]["balance"] == "0.00"
    assert accts["acc-empty-zero"]["balance_published"] is False

    # Follow-up sync where Plaid intermittently returns null/null marks
    # `balance_published=False` so Securo core preserves the exact stored
    # balance (without relying on a recomputed plugin cache), while keeping
    # `holdings=[]` authoritative.
    def _req_null_followup(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-empty-cash-only",
                        "name": "Cash Only Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {
                            "current": None,
                            "available": None,
                            "iso_currency_code": "USD",
                        },
                    },
                ]
            }
        if url.endswith("/investments/holdings/get"):
            return {"accounts": [], "securities": [], "holdings": []}
        if url.endswith("/investments/transactions/get"):
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    res2 = mod.PlaidPlugin(requester=_req_null_followup).sync({"state": res["state"]}, ctx)
    accts2 = {a["external_id"]: a for a in res2["data"]["accounts"]}
    assert res2["data"]["holdings"] == []
    assert "holdings_incomplete" not in accts2["acc-empty-cash-only"]
    assert accts2["acc-empty-cash-only"]["balance"] == "0.00"
    assert accts2["acc-empty-cash-only"]["balance_published"] is False
    assert "investment_balances" not in res2["state"]

    # An explicit zero reported by Plaid omits `balance_published=False` so core
    # updates the stored balance to 0.00.
    def _req_explicit_zero(url: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {
                "accounts": [
                    {
                        "account_id": "acc-empty-cash-only",
                        "name": "Cash Only Brokerage",
                        "type": "investment",
                        "subtype": "brokerage",
                        "balances": {
                            "current": 0.0,
                            "available": 0.0,
                            "iso_currency_code": "USD",
                        },
                    },
                ]
            }
        if url.endswith("/investments/holdings/get"):
            return {"accounts": [], "securities": [], "holdings": []}
        if url.endswith("/investments/transactions/get"):
            return {"total_investment_transactions": 0, "investment_transactions": []}
        raise AssertionError(url)

    res3 = mod.PlaidPlugin(requester=_req_explicit_zero).sync({"state": res2["state"]}, ctx)
    accts3 = {a["external_id"]: a for a in res3["data"]["accounts"]}
    assert res3["data"]["holdings"] == []
    assert accts3["acc-empty-cash-only"]["balance"] == "0.00"
    assert "balance_published" not in accts3["acc-empty-cash-only"]


@pytest.mark.parametrize("field", ["added", "modified", "removed"])
def test_plaid_sync_rejects_a_malformed_collection_instead_of_moving_the_cursor(field):
    """A `/transactions/sync` page whose collection is present but not a list
    must fail the sync: reading it as empty would advance the cursor past it."""
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1"}),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    def requester(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert url.endswith("/transactions/sync")
        page: dict[str, Any] = {
            "added": [],
            "modified": [],
            "removed": [],
            "next_cursor": "cursor-after",
            "has_more": False,
        }
        page[field] = {"transaction_id": "tx-1"}
        return page

    plugin = mod.PlaidPlugin(requester=requester)
    with pytest.raises(RuntimeError, match=f"malformed '{field}' page"):
        plugin._sync_transactions(ctx, "access-1", "cursor-before")


def test_plaid_sync_accepts_explicit_empty_collections():
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1"}),
            "config": MappingProxyType({"client_id": "cid-1", "environment": "sandbox"}),
            "securo": MappingProxyType({}),
        },
    )()

    def requester(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"added": [], "modified": [], "removed": [], "next_cursor": "cursor-after", "has_more": False}

    txns, removed, cursor, status = mod.PlaidPlugin(requester=requester)._sync_transactions(
        ctx, "access-1", "cursor-before"
    )
    assert (txns, removed, cursor, status) == ({}, {}, "cursor-after", "ready")


def test_plaid_incomplete_holdings_on_every_account_keep_the_fresh_balance():
    """Omitting incomplete holdings must not drop the balance that came with
    them: a sole brokerage stores the same balance as one with a complete sibling."""
    mod = _module()
    ctx = type(
        "Context",
        (),
        {
            "secrets": MappingProxyType({"secret": "sec-1", "access_token": "acc-1"}),
            "config": MappingProxyType(
                {"client_id": "cid-1", "environment": "sandbox", "enable_investments": "true"}
            ),
            "securo": MappingProxyType({}),
        },
    )()

    def req(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/accounts/get"):
            return {"item": {}, "accounts": [{
                "account_id": "acc-m1", "name": "M1 Brokerage", "type": "investment", "subtype": "brokerage",
                "balances": {"current": 5000.0, "iso_currency_code": "USD"},
            }]}
        if url.endswith("/investments/holdings/get"):
            return {
                "accounts": [{"account_id": "acc-m1", "balances": {"current": 6000.0, "iso_currency_code": "USD"}}],
                "securities": [{"security_id": "sec-0", "name": "ETF", "ticker_symbol": "E0", "type": "etf"}],
                "holdings": [{"account_id": "acc-m1", "security_id": "sec-0", "quantity": 5, "institution_value": None}],
            }
        if url.endswith("/investments/transactions/get"):
            return {"investment_transactions": [], "total_investment_transactions": 0}
        raise AssertionError(url)

    data = mod.PlaidPlugin(requester=req).sync({"state": {}}, ctx)["data"]
    assert "holdings" not in data
    assert data["accounts"][0]["balance"] == "6000.00"
