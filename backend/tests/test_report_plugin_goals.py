"""Goals input for code reports and dashboard widgets (issue #1739, ADR 0028).

Exercises manifest validation, scope enforcement (`goals:read` / `goals:write`),
workspace isolation, viewer currency conversion, exact money serialization,
and the plugin/report/widget HTTP endpoints without importing POSIX-only
`plugin_runner.sandbox`.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import bcrypt
import httpx
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.models.goal import Goal
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.plugins import index, runner
from app.plugins.manifest import REPORT_INPUTS, parse_manifest
from app.services import plugin_report_service

PLUGIN = "acme/goals-report"
REPO = "https://github.com/acme/securo-goals-report"
INDEX_URL = "https://plugins.usesecuro.com/v1/index.json"
V1 = "1" * 40
RUNNER_TOKEN = "runner-token-for-tests-0123456789abcdef"


def _manifest(
    *,
    scopes: list[dict[str, Any]] | None = None,
    reports: list[dict[str, Any]] | None = None,
    widgets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    contributes: dict[str, Any] = {}
    if reports is not None:
        contributes["reports"] = reports
    elif widgets is None:
        contributes["reports"] = [
            {
                "key": "goal-progress",
                "name": {"en": "Goal progress"},
                "code": True,
                "inputs": ["goals"],
            },
            {
                "key": "no-goals",
                "name": {"en": "Summary"},
                "code": True,
                "inputs": [],
            },
        ]
    if widgets is not None:
        contributes["widgets"] = widgets
    return {
        "id": PLUGIN,
        "name": "Goals Report",
        "description": "Visualizes workspace goals.",
        "version": "1.0.0",
        "repository": REPO,
        "license": "AGPL-3.0-only",
        "min_securo_version": "0.1.0",
        "runtime": {"entrypoint": "goals_report:plugin"},
        "api_scopes": (
            scopes
            if scopes is not None
            else [{"scope": "goals:read", "purpose": "Reads your goals for its charts"}]
        ),
        "contributes": contributes,
    }


def _tarball() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = b"class Plugin:\n    pass\nplugin = Plugin()\n"
        info = tarfile.TarInfo("acme-securo-goals-report-abc/goals_report.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _reset_runner_cache():
    runner.reset_reachability_cache()
    yield
    runner.reset_reachability_cache()


def _install_catalog(monkeypatch, manifest: dict[str, Any]) -> None:
    manifest_bytes = json.dumps(manifest).encode()
    archive_bytes = _tarball()
    entry = {
        "id": PLUGIN,
        "repository": REPO,
        "release": f"v{manifest['version']}",
        "commit": V1,
        "manifest": f"manifests/{V1}.json",
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "archive": f"archives/{V1}.tar.gz",
        "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "name": manifest["name"],
        "description": manifest["description"],
        "version": manifest["version"],
        "license": manifest["license"],
        "min_securo_version": manifest["min_securo_version"],
        "contributes": {k: len(v) for k, v in manifest["contributes"].items()},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(200, json={"plugins": [entry]})
        if url.endswith(f"/manifests/{V1}.json"):
            return httpx.Response(200, content=manifest_bytes)
        if url.endswith(f"/archives/{V1}.tar.gz"):
            return httpx.Response(200, content=archive_bytes)
        return httpx.Response(404)

    monkeypatch.setattr(index, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    index._manifests.clear()
    index._readmes.clear()
    monkeypatch.setattr(index, "_last_archive", None)
    monkeypatch.setenv("PLUGINS_ENABLED", "true")


def _install_mock_runner(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    installed: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "isolated": True})
        if request.method == "GET" and request.url.path == "/plugins":
            return httpx.Response(200, json=installed)
        if request.method == "PUT" and request.url.path.startswith("/plugins/"):
            row = {"id": PLUGIN, "commit": V1, "hosts": []}
            installed.append(row)
            return httpx.Response(200, json=row)
        if request.method == "POST" and request.url.path.endswith("/call"):
            body = json.loads(request.content)
            calls.append(body)
            goals = body["params"]["data"].get("goals", [])
            items = [
                {
                    "label": g["name"],
                    "value": float(Decimal(g["current_amount_primary"])),
                    "target": float(Decimal(g["target_amount_primary"])),
                }
                for g in goals
                if Decimal(g["target_amount_primary"]) > 0
            ]
            blocks: list[dict[str, Any]] = [
                {"type": "kpi", "label": "Goals", "value": len(goals), "format": "number"},
            ]
            if items:
                blocks.append({"type": "progress", "items": items, "over_is": "good"})
            return httpx.Response(200, json={"ok": True, "result": {"blocks": blocks}})
        return httpx.Response(404)

    transport = httpx.MockTransport(handle)

    class MockRunnerClient(runner.RunnerClient):
        def __init__(self, transport_: httpx.AsyncBaseTransport | None = None):
            super().__init__(transport=transport)

    fake_settings = SimpleNamespace(plugins_runner_url="http://plugins-runner:8090", plugins_runner_token=RUNNER_TOKEN)
    monkeypatch.setattr(runner, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(runner, "RunnerClient", MockRunnerClient)
    return calls


# --- Manifest validation & scope enforcement -----------------------------------


def test_goals_input_requires_goals_read_or_write_scope():
    assert REPORT_INPUTS["goals"] == "goals:read"

    parsed = parse_manifest(_manifest())
    assert parsed.contributes.reports[0].inputs == ["goals"]

    # `goals:write` includes `goals:read`.
    write_manifest = _manifest(scopes=[{"scope": "goals:write", "purpose": "Manages goals"}])
    assert parse_manifest(write_manifest).contributes.reports[0].inputs == ["goals"]

    # All four inputs together fit within Report.inputs max_length.
    all_inputs = _manifest(
        scopes=[
            {"scope": "transactions:read", "purpose": "tx"},
            {"scope": "accounts:read", "purpose": "acct"},
            {"scope": "categories:read", "purpose": "cat"},
            {"scope": "goals:read", "purpose": "goals"},
        ],
        reports=[
            {
                "key": "everything",
                "name": {"en": "Everything"},
                "code": True,
                "inputs": ["transactions", "accounts", "categories", "goals"],
            }
        ],
    )
    assert parse_manifest(all_inputs).contributes.reports[0].inputs == [
        "transactions",
        "accounts",
        "categories",
        "goals",
    ]

    # Missing scope is refused for code reports.
    no_scope = _manifest(scopes=[])
    with pytest.raises(ValidationError, match="report goal-progress: input goals needs goals:read in api_scopes"):
        parse_manifest(no_scope)

    # Unrelated scope is refused.
    wrong_scope = _manifest(scopes=[{"scope": "accounts:read", "purpose": "acct"}])
    with pytest.raises(ValidationError, match="report goal-progress: input goals needs goals:read in api_scopes"):
        parse_manifest(wrong_scope)

    # Code widgets enforce the same rule.
    widget_ok = _manifest(
        widgets=[{"key": "goals-card", "name": {"en": "Goals"}, "code": True, "inputs": ["goals"], "width": "half"}]
    )
    assert parse_manifest(widget_ok).contributes.widgets[0].inputs == ["goals"]

    widget_missing = copy.deepcopy(widget_ok)
    widget_missing["api_scopes"] = []
    with pytest.raises(ValidationError, match="widget goals-card: input goals needs goals:read in api_scopes"):
        parse_manifest(widget_missing)

    # Duplicate `goals` input and query report with `inputs: ["goals"]` are refused.
    dup = _manifest(reports=[{"key": "dup", "name": {"en": "Dup"}, "code": True, "inputs": ["goals", "goals"]}])
    with pytest.raises(ValidationError, match="inputs must be unique"):
        parse_manifest(dup)

    query_with_goals = _manifest(
        reports=[
            {
                "key": "bad",
                "name": {"en": "Bad"},
                "code": False,
                "group_by": "category",
                "inputs": ["goals"],
            }
        ]
    )
    with pytest.raises(ValidationError, match="inputs are for a code report"):
        parse_manifest(query_with_goals)


# --- _goals_input service behavior ---------------------------------------------


@pytest.mark.asyncio
async def test_goals_input_returns_ordered_goals_with_exact_money_and_links(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    assert await plugin_report_service._goals_input(session, test_workspace.id, test_user.id) == []

    today = app_today()
    savings = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Savings",
        type="savings",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    card = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Credit Card",
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    wallet = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Long Term",
        icon="wallet",
        color="#0EA5E9",
    )
    fund = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Index Fund",
        type="investment",
        currency="BRL",
        purchase_price=Decimal("1000.00"),
        group_id=wallet.id,
    )
    session.add_all([savings, card, wallet, fund])
    await session.flush()

    session.add_all([
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=savings.id,
            description="Deposit",
            amount=Decimal("1500.00"),
            amount_primary=Decimal("1500.00"),
            date=today,
            type="credit",
            source="manual",
            currency="BRL",
            status="posted",
            created_at=datetime.now(timezone.utc),
        ),
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=card.id,
            description="Purchase",
            amount=Decimal("200.00"),
            amount_primary=Decimal("200.00"),
            date=today,
            type="debit",
            source="manual",
            currency="BRL",
            status="posted",
            created_at=datetime.now(timezone.utc),
        ),
        AssetValue(
            id=uuid.uuid4(),
            asset_id=fund.id,
            workspace_id=test_workspace.id,
            amount=Decimal("4200.00"),
            date=today,
            source="manual",
        ),
    ])

    target_day = today + timedelta(days=180)
    manual_goal = Goal(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Emergency Fund",
        target_amount=Decimal("10000.00"),
        current_amount=Decimal("2500.00"),
        initial_amount=Decimal("0.00"),
        currency="BRL",
        target_date=target_day,
        tracking_type="manual",
        status="active",
        icon="shield",
        color="#10B981",
        position=1,
        metadata_json={"internal": "secret"},
    )
    account_goal = Goal(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="House Down Payment",
        target_amount=Decimal("5000.00"),
        current_amount=Decimal("0.00"),
        initial_amount=Decimal("0.00"),
        currency="BRL",
        tracking_type="account",
        account_id=savings.id,
        status="active",
        position=0,
    )
    asset_goal = Goal(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Retirement Fund",
        target_amount=Decimal("10000.00"),
        current_amount=Decimal("0.00"),
        initial_amount=Decimal("0.00"),
        currency="BRL",
        tracking_type="asset",
        asset_id=fund.id,
        status="active",
        position=2,
    )
    wallet_goal = Goal(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Portfolio Target",
        target_amount=Decimal("8400.00"),
        current_amount=Decimal("0.00"),
        initial_amount=Decimal("0.00"),
        currency="BRL",
        tracking_type="asset_group",
        asset_group_id=wallet.id,
        status="paused",
        position=3,
    )
    net_worth_goal = Goal(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Net Worth Milestone",
        target_amount=Decimal("11000.00"),
        current_amount=Decimal("0.00"),
        initial_amount=Decimal("0.00"),
        currency="BRL",
        tracking_type="net_worth",
        status="active",
        position=4,
    )
    card_debt_goal = Goal(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Pay Off Card",
        target_amount=Decimal("0.00"),
        current_amount=Decimal("0.00"),
        initial_amount=Decimal("-200.00"),
        currency="BRL",
        tracking_type="account",
        account_id=card.id,
        status="active",
        position=5,
    )
    session.add_all([manual_goal, account_goal, asset_goal, wallet_goal, net_worth_goal, card_debt_goal])
    await session.commit()

    rows = await plugin_report_service._goals_input(session, test_workspace.id, test_user.id)
    # Entire payload is plain JSON-serializable data.
    json.dumps(rows)

    assert [r["name"] for r in rows] == [
        "House Down Payment",
        "Emergency Fund",
        "Retirement Fund",
        "Portfolio Target",
        "Net Worth Milestone",
        "Pay Off Card",
    ]

    acct_row, manual_row, asset_row, wallet_row, nw_row, debt_row = rows

    assert acct_row["id"] == str(account_goal.id)
    assert acct_row["tracking_type"] == "account"
    assert acct_row["account_id"] == str(savings.id)
    assert acct_row["account_name"] == "Savings"
    assert acct_row["target_amount"] == "5000.00"
    assert acct_row["current_amount"] == "1500.00"
    assert acct_row["target_amount_primary"] == "5000.00"
    assert acct_row["current_amount_primary"] == "1500.00"
    assert acct_row["percentage"] == 30.0
    assert acct_row["target_date"] is None
    assert acct_row["monthly_contribution"] is None
    assert acct_row["on_track"] is None

    assert manual_row["id"] == str(manual_goal.id)
    assert manual_row["target_amount"] == "10000.00"
    assert manual_row["current_amount"] == "2500.00"
    assert manual_row["target_amount_primary"] == "10000.00"
    assert manual_row["current_amount_primary"] == "2500.00"
    assert manual_row["currency"] == "BRL"
    assert manual_row["target_date"] == target_day.isoformat()
    assert manual_row["status"] == "active"
    assert manual_row["icon"] == "shield"
    assert manual_row["color"] == "#10B981"
    assert manual_row["position"] == 1
    assert manual_row["percentage"] == 25.0
    assert isinstance(manual_row["monthly_contribution"], str)
    assert Decimal(manual_row["monthly_contribution"]) > 0
    assert manual_row["on_track"] in {"ahead", "on_track", "behind", "overdue", "achieved"}
    assert manual_row["created_at"] is not None
    # Internal columns never leak into plugin data.
    assert "user_id" not in manual_row
    assert "workspace_id" not in manual_row
    assert "metadata_json" not in manual_row

    assert asset_row["asset_id"] == str(fund.id)
    assert asset_row["asset_name"] == "Index Fund"
    assert asset_row["current_amount"] == "4200.00"
    assert asset_row["percentage"] == 42.0

    assert wallet_row["asset_group_id"] == str(wallet.id)
    assert wallet_row["asset_group_name"] == "Long Term"
    assert wallet_row["current_amount"] == "4200.00"
    assert wallet_row["percentage"] == 50.0
    assert wallet_row["status"] == "paused"

    # Net worth = 1500 savings - 200 card + 4200 asset = 5500.00 (50% of 11000.00).
    assert nw_row["tracking_type"] == "net_worth"
    assert nw_row["current_amount"] == "5500.00"
    assert nw_row["current_amount_primary"] == "5500.00"
    assert nw_row["percentage"] == 50.0

    assert debt_row["current_amount"] == "-200.00"
    assert debt_row["current_amount_primary"] == "-200.00"
    assert debt_row["target_amount"] == "0.00"


@pytest.mark.asyncio
async def test_goals_input_converts_primary_amounts_to_viewer_currency(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    today = app_today()
    session.add_all([
        FxRate(base_currency="USD", quote_currency="BRL", date=today, rate=Decimal("5.0"), source="test"),
        FxRate(base_currency="USD", quote_currency="EUR", date=today, rate=Decimal("0.9"), source="test"),
    ])

    eur_viewer = User(
        id=uuid.uuid4(),
        email="eur-viewer@example.com",
        hashed_password=bcrypt.hashpw(b"viewerpass", bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
        preferences={"language": "en", "currency_display": "EUR"},
    )
    session.add(eur_viewer)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=test_workspace.id,
            user_id=eur_viewer.id,
            role="viewer",
        )
    )

    session.add_all([
        Goal(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Local BRL",
            target_amount=Decimal("10000.00"),
            current_amount=Decimal("2500.00"),
            currency="BRL",
            tracking_type="manual",
            position=0,
        ),
        Goal(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Foreign USD",
            target_amount=Decimal("1000.00"),
            current_amount=Decimal("500.00"),
            currency="USD",
            tracking_type="manual",
            position=1,
        ),
    ])
    await session.commit()

    brl_rows = {r["name"]: r for r in await plugin_report_service._goals_input(session, test_workspace.id, test_user.id)}
    assert (brl_rows["Local BRL"]["target_amount_primary"], brl_rows["Local BRL"]["current_amount_primary"]) == (
        "10000.00",
        "2500.00",
    )
    assert (brl_rows["Foreign USD"]["target_amount_primary"], brl_rows["Foreign USD"]["current_amount_primary"]) == (
        "5000.00",
        "2500.00",
    )

    eur_rows = {
        r["name"]: r for r in await plugin_report_service._goals_input(session, test_workspace.id, eur_viewer.id)
    }
    assert (eur_rows["Local BRL"]["target_amount_primary"], eur_rows["Local BRL"]["current_amount_primary"]) == (
        "1800.00",
        "450.00",
    )
    assert (eur_rows["Foreign USD"]["target_amount_primary"], eur_rows["Foreign USD"]["current_amount_primary"]) == (
        "900.00",
        "450.00",
    )


@pytest.mark.asyncio
async def test_goals_input_isolates_workspaces(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    other_ws = Workspace(
        id=uuid.uuid4(),
        name="Business",
        kind="business",
        created_by_user_id=test_user.id,
        default_currency="BRL",
        locale="pt-BR",
    )
    session.add(other_ws)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=other_ws.id,
            user_id=test_user.id,
            role="owner",
        )
    )
    session.add_all([
        Goal(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Personal Goal",
            target_amount=Decimal("1000.00"),
            current_amount=Decimal("200.00"),
            currency="BRL",
            tracking_type="manual",
        ),
        Goal(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=other_ws.id,
            name="Business Secret Goal",
            target_amount=Decimal("9000.00"),
            current_amount=Decimal("4500.00"),
            currency="BRL",
            tracking_type="manual",
        ),
    ])
    await session.commit()

    personal = await plugin_report_service._goals_input(session, test_workspace.id, test_user.id)
    business = await plugin_report_service._goals_input(session, other_ws.id, test_user.id)
    assert [g["name"] for g in personal] == ["Personal Goal"]
    assert [g["name"] for g in business] == ["Business Secret Goal"]


# --- End-to-end API (catalog, install, report, widget, scopes) -----------------


@pytest.mark.asyncio
async def test_code_report_and_widget_with_goals_input_install_list_and_run(
    client: AsyncClient,
    auth_headers: dict,
    viewer_auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch,
):
    manifest = _manifest(
        reports=[
            {"key": "goal-progress", "name": {"en": "Goal progress"}, "code": True, "inputs": ["goals"]},
            {"key": "no-goals", "name": {"en": "No goals"}, "code": True, "inputs": []},
        ],
        widgets=[
            {
                "key": "goals-card",
                "name": {"en": "Goals card"},
                "code": True,
                "inputs": ["goals"],
                "width": "half",
            }
        ],
    )
    _install_catalog(monkeypatch, manifest)
    calls = _install_mock_runner(monkeypatch)

    # Catalog detail schema accepts `inputs: ["goals"]` for both reports and widgets.
    detail = await client.get(f"/api/plugins/{PLUGIN}", headers=auth_headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["contents"]["reports"][0]["inputs"] == ["goals"]
    assert detail.json()["contents"]["widgets"][0]["inputs"] == ["goals"]

    # Plan and install.
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    apply = await client.post(
        f"/api/plugins/{PLUGIN}/apply",
        json={"action": "install", "commit": plan["commit"], "token": plan["token"]},
        headers=auth_headers,
    )
    assert apply.status_code == 200, apply.text

    # Installed plugin listing schema also exposes `inputs: ["goals"]`.
    installed = await client.get("/api/plugins", headers=auth_headers)
    assert installed.status_code == 200, installed.text
    assert installed.json()[0]["reports"][0]["inputs"] == ["goals"]
    assert installed.json()[0]["widgets"][0]["inputs"] == ["goals"]

    # Seed one goal in this workspace and one in another workspace.
    other_ws = Workspace(
        id=uuid.uuid4(),
        name="Other",
        kind="personal",
        created_by_user_id=test_user.id,
        default_currency="BRL",
        locale="pt-BR",
    )
    session.add(other_ws)
    await session.flush()
    session.add_all([
        Goal(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Trip",
            target_amount=Decimal("4000.00"),
            current_amount=Decimal("1000.00"),
            currency="BRL",
            tracking_type="manual",
        ),
        Goal(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=other_ws.id,
            name="Leaked Goal",
            target_amount=Decimal("9999.00"),
            current_amount=Decimal("9999.00"),
            currency="BRL",
            tracking_type="manual",
        ),
    ])
    await session.commit()

    today = app_today().isoformat()
    resp = await client.get(
        f"/api/reports/plugins/{PLUGIN}/goal-progress",
        params={"start_date": today, "end_date": today},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    blocks = resp.json()["view"]["blocks"]
    assert blocks[0] == {"type": "kpi", "label": "Goals", "value": 1, "format": "number", "delta_good": "up"}
    assert blocks[1]["type"] == "progress"
    assert blocks[1]["items"] == [{"label": "Trip", "value": 1000.0, "target": 4000.0}]

    # Verify exact payload sent to the runner: ONLY `goals`, strictly workspace-scoped.
    assert len(calls) == 1
    assert list(calls[0]["params"]["data"].keys()) == ["goals"]
    assert [g["name"] for g in calls[0]["params"]["data"]["goals"]] == ["Trip"]

    # Passing account_ids does not drop manual/workspace goals.
    some_account = str(uuid.uuid4())
    filtered = await client.get(
        f"/api/reports/plugins/{PLUGIN}/goal-progress",
        params={"start_date": today, "end_date": today, "account_ids": [some_account]},
        headers=auth_headers,
    )
    assert filtered.status_code == 200, filtered.text
    assert [g["name"] for g in calls[-1]["params"]["data"]["goals"]] == ["Trip"]
    assert calls[-1]["params"]["account_ids"] == [some_account]

    # A sibling report without `"goals"` in `inputs` does NOT receive goals even though the plugin has `goals:read`.
    no_goals = await client.get(
        f"/api/reports/plugins/{PLUGIN}/no-goals",
        params={"start_date": today, "end_date": today},
        headers=auth_headers,
    )
    assert no_goals.status_code == 200, no_goals.text
    assert calls[-1]["params"]["data"] == {}

    # A workspace viewer can read the report.
    viewer_resp = await client.get(
        f"/api/reports/plugins/{PLUGIN}/goal-progress",
        params={"start_date": today, "end_date": today},
        headers=viewer_auth_headers,
    )
    assert viewer_resp.status_code == 200, viewer_resp.text

    # Dashboard widget using `inputs: ["goals"]` also receives workspace goals.
    widget_resp = await client.get(
        f"/api/dashboard/plugins/{PLUGIN}/goals-card",
        params={"start_date": today, "end_date": today},
        headers=auth_headers,
    )
    assert widget_resp.status_code == 200, widget_resp.text
    assert calls[-1]["method"] == "widget"
    assert calls[-1]["params"]["widget"] == "goals-card"
    assert [g["name"] for g in calls[-1]["params"]["data"]["goals"]] == ["Trip"]

    # Access tokens follow ADR 0028: `reports:read` opens the report endpoint, `goals:read` alone does not.
    reports_token = (
        await client.post("/api/access-tokens", headers=auth_headers, json={"name": "r", "scopes": ["reports:read"]})
    ).json()["token"]
    goals_only_token = (
        await client.post("/api/access-tokens", headers=auth_headers, json={"name": "g", "scopes": ["goals:read"]})
    ).json()["token"]
    assert (
        await client.get(
            f"/api/reports/plugins/{PLUGIN}/goal-progress",
            params={"start_date": today, "end_date": today},
            headers={"Authorization": f"Bearer {reports_token}"},
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/reports/plugins/{PLUGIN}/goal-progress",
            params={"start_date": today, "end_date": today},
            headers={"Authorization": f"Bearer {goals_only_token}"},
        )
    ).status_code == 403
