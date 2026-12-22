"""Plugins with code: manifest, consent, install on the runner, connections, sign-in and sync.

The runner here is the real one (its app, in process, with a temporary data
folder), so the plugin's code really runs in a subprocess; only the catalog
and the OAuth state store are fakes.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import app_clock
from app.models.access_token import AccessToken
from app.models.app_settings import AppSetting
from app.models.plugin_connection import PluginConnection
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, index, runner, service, vault
from app.plugins.manifest import parse_manifest
from app.services import oauth_state
from plugin_runner.config import RunnerSettings
from plugin_runner.main import create_app

PLUGIN = "acme/ledger"
REPO = "https://github.com/acme/securo-ledger"
V1, V2 = "1" * 40, "2" * 40
INDEX_URL = "https://plugins.usesecuro.com/v1/index.json"

SOURCE = '''
class Plugin:
    def oauth_url(self, params, context):
        return {"url": "https://auth.example.com/authorize?client_id=" + context.config["client"]
                + "&state=" + params["state"] + "&redirect_uri=" + params["redirect_uri"]}

    def oauth_exchange(self, params, context):
        return {"secrets": {"access_token": "token-for-" + params["code"]}}

    def sync(self, params, context):
        if context.config.get("account") == "broken":
            raise RuntimeError("the service is down")
        if context.config.get("account") == "leaky":
            raise RuntimeError("GET https://api.ledger.example/v1?key=" + context.secrets["api_key"] + " failed")
        if context.config.get("account") == "expired":
            raise type("NeedsAuth", (Exception,), {})("sign in again")
        seen = params["state"].get("runs", 0)
        return {
            "state": {
                "runs": seen + 1,
                "key": context.secrets.get("api_key") or context.secrets.get("access_token"),
                "token": bool(context.securo.get("token")),
                "token_in_secrets": any(k.startswith("__securo") for k in context.secrets),
                "workspace": context.securo.get("workspace_id"),
                "integration": context.securo.get("integration"),
                "timezone": context.securo.get("timezone"),
                "languages": context.securo.get("languages"),
            },
            "secrets": {"refreshed": "yes"},
        }

plugin = Plugin()
'''

MANIFEST: dict[str, Any] = {
    "id": PLUGIN,
    "name": "Ledger",
    "description": "Brings in what happens on Ledger.",
    "version": "1.0.0",
    "repository": REPO,
    "license": "AGPL-3.0-only",
    "min_securo_version": "0.1.0",
    "runtime": {"entrypoint": "ledger:plugin"},
    "network": [{"host": "api.ledger.example", "purpose": "Reads your payouts"}],
    "api_scopes": [{"scope": "transactions:write", "purpose": "Adds your payouts as transactions"}],
    "contributes": {
        "integrations": [
            {
                "key": "keys",
                "name": "Ledger (API key)",
                "auth": "credentials",
                "fields": [
                    {"key": "api_key", "label": "API key", "secret": True},
                    {"key": "account", "label": "Account", "required": False},
                ],
                "sync_minutes": 60,
            },
            {
                "key": "signin",
                "name": "Ledger (sign in)",
                "auth": "oauth",
                "fields": [{"key": "client", "label": "Client ID"}],
                "sync_minutes": 30,
            },
        ]
    },
}


def _tarball(source: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = source.encode()
        info = tarfile.TarInfo("acme-securo-ledger-abc/ledger.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Catalog:
    def __init__(self) -> None:
        self.manifests = {V1: copy.deepcopy(MANIFEST)}
        self.archives = {V1: _tarball(SOURCE)}
        self.commit = V1
        self.archive_tampered = False
        self.listed: list[str] | None = None
        """Every release the index lists, by commit; None lists only the latest (`commit`)."""

    def _manifest(self, commit: str) -> bytes:
        return json.dumps(self.manifests[commit]).encode()

    def index(self) -> dict:
        return {"plugins": [self._entry(commit) for commit in self.listed or [self.commit]]}

    def _entry(self, commit: str) -> dict:
        m = self.manifests[commit]
        return {
            "id": PLUGIN, "repository": REPO, "release": f"v{m['version']}", "commit": commit,
            "manifest": f"manifests/{commit}.json",
            "manifest_sha256": hashlib.sha256(self._manifest(commit)).hexdigest(),
            "archive": f"archives/{commit}.tar.gz",
            "archive_sha256": hashlib.sha256(self.archives[commit]).hexdigest(),
            "name": m["name"], "description": m["description"], "version": m["version"],
            "license": m["license"], "min_securo_version": m["min_securo_version"],
            "contributes": {k: len(v) for k, v in m["contributes"].items()},
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(200, json=self.index())
        for commit in self.manifests:
            if url.endswith(f"/manifests/{commit}.json"):
                return httpx.Response(200, content=self._manifest(commit))
            if url.endswith(f"/archives/{commit}.tar.gz"):
                return httpx.Response(200, content=self.archives[commit] + (b"x" if self.archive_tampered else b""))
        return httpx.Response(404)

    def publish(self, commit: str, change) -> None:
        manifest = copy.deepcopy(self.manifests[self.commit])
        change(manifest)
        self.manifests[commit] = manifest
        self.archives[commit] = _tarball(SOURCE + "\n# " + commit)
        self.commit = commit


@pytest.fixture
def catalog(monkeypatch) -> Catalog:
    fake = Catalog()
    monkeypatch.setattr(index, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)))
    index._manifests.clear()
    monkeypatch.setattr(index, "_last_archive", None)
    monkeypatch.setenv("PLUGINS_ENABLED", "true")
    return fake


RUNNER_TOKEN = "runner-token-for-tests-0123456789abcdef"
EGRESS_SECRET = "egress-secret-for-tests-0123456789abcdef"


@pytest.fixture
def plugin_runner(monkeypatch, tmp_path):
    """The real runner app, in process; the backend's client talks to it."""
    app = create_app(
        RunnerSettings(token=RUNNER_TOKEN, egress_secret=EGRESS_SECRET, data_dir=tmp_path / "runner", call_timeout=20)
    )
    transport = httpx.ASGITransport(app=app)

    class Client(runner.RunnerClient):
        def __init__(self, transport_=None):  # noqa: D401 - same shape as the real one
            self._client = httpx.AsyncClient(base_url="http://runner", headers={"Authorization": f"Bearer {RUNNER_TOKEN}"}, transport=transport)

    monkeypatch.setattr(runner, "RunnerClient", Client)
    monkeypatch.setattr(runner, "configured", lambda: True)
    return Client


@pytest.fixture
def states(monkeypatch) -> dict:
    store: dict[str, dict] = {}

    async def put(payload):
        key = uuid.uuid4().hex
        store[key] = payload
        return key

    async def peek(state):
        return store.get(state)

    async def take(state):
        return store.pop(state, None)

    monkeypatch.setattr(oauth_state, "store_state", put)
    monkeypatch.setattr(oauth_state, "peek_state", peek)
    monkeypatch.setattr(oauth_state, "consume_state", take)
    return store


@pytest.fixture(autouse=True)
def sync_locks(monkeypatch) -> set:
    """The per-connection sync lock, in memory instead of Redis."""
    held: set[str] = set()

    async def acquire(key):
        if key in held:
            return False
        held.add(key)
        return True

    async def release(key):
        held.discard(key)

    monkeypatch.setattr(connections, "_acquire", acquire)
    monkeypatch.setattr(connections, "_release", release)
    return held


@pytest.fixture
def ids(test_user, test_workspace) -> tuple[uuid.UUID, uuid.UUID]:
    return test_workspace.id, test_user.id


async def _apply(session, workspace_id, user_id, action="install", *, is_owner=True):
    plan = await service.plan(session, workspace_id, PLUGIN, action, lang="en")
    return await service.apply(
        session, workspace_id, user_id, PLUGIN, action,
        commit=plan.commit, token=plan.sync.token, lang="en", is_owner=is_owner,
    )


async def _connect(session, workspace_id, user_id, integration="keys", **values):
    return await connections.create(
        session, workspace_id=workspace_id, user_id=user_id, can_write=True, plugin_id=PLUGIN,
        integration_key=integration, name="", values=values or {"api_key": "sk_live_1"}, lang="en",
    )


# --- The manifest -------------------------------------------------------------


def test_the_example_manifest_is_valid():
    manifest = parse_manifest(MANIFEST)
    assert manifest.has_code
    assert [i.key for i in manifest.contributes.integrations] == ["keys", "signin"]


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.pop("runtime"),  # integrations need code
        lambda m: m["network"].append({"host": "*.ledger.example", "purpose": "x"}),
        lambda m: m["network"].append({"host": "10.0.0.1", "purpose": "x"}),
        lambda m: m["network"].append({"host": "api.ledger.example", "purpose": "twice"}),
        lambda m: m["api_scopes"].append({"scope": "admin:write", "purpose": "x"}),
        lambda m: m["runtime"].update(entrypoint="os.system('rm')"),
        lambda m: m["runtime"].update(lockfile="../requirements.txt"),
        lambda m: m["contributes"]["integrations"][0].update(sync_minutes=1),
        lambda m: m["contributes"]["integrations"][0]["fields"].append({"key": "api_key", "label": "again"}),
        lambda m: m["contributes"].update(integrations=[]),  # a runtime with nothing to run
    ],
    ids=["no-runtime", "wildcard-host", "ip-host", "duplicate-host", "unknown-scope", "bad-entrypoint",
         "lockfile-outside", "sync-too-often", "duplicate-field", "runtime-without-integration"],
)
def test_manifests_that_break_the_code_contract_are_rejected(change):
    manifest = copy.deepcopy(MANIFEST)
    change(manifest)
    with pytest.raises(ValidationError):
        parse_manifest(manifest)


def test_a_data_plugin_cannot_declare_network_or_scopes():
    manifest = {k: v for k, v in MANIFEST.items() if k not in ("runtime", "contributes")}
    manifest["contributes"] = {"rules": [{
        "key": "r", "name": "R", "conditions_op": "or",
        "conditions": [{"field": "description", "op": "contains", "value": "X"}],
        "actions": [{"op": "ignore"}],
    }]}
    with pytest.raises(ValidationError, match="only for plugins with a runtime"):
        parse_manifest(manifest)


# --- Install, consent, update and remove --------------------------------------------


@pytest.mark.asyncio
async def test_code_is_only_installable_with_a_runner(session: AsyncSession, ids, catalog, monkeypatch):
    workspace_id, _ = ids
    monkeypatch.setattr(runner, "configured", lambda: False)
    items = await service.catalog(session, workspace_id)
    assert items[0].entry.supported is False
    with pytest.raises(service.PluginUnavailable):
        await service.plan(session, workspace_id, PLUGIN, "install", lang="en")


@pytest.mark.asyncio
async def test_the_plan_shows_what_the_owner_consents_to(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, _ = ids
    plan = await service.plan(session, workspace_id, PLUGIN, "install", lang="en")
    assert plan.code is not None
    assert [h["host"] for h in plan.code.network] == ["api.ledger.example"]
    assert [s["scope"] for s in plan.code.api_scopes] == ["transactions:write"]
    assert [i["auth"] for i in plan.code.integrations] == ["credentials", "oauth"]
    assert plan.code.new_hosts == [] and plan.code.connections == 0


@pytest.mark.asyncio
async def test_only_the_owner_installs_code(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    with pytest.raises(service.PluginForbidden):
        await _apply(session, workspace_id, user_id, is_owner=False)
    assert await session.scalar(select(WorkspacePlugin.id)) is None


@pytest.mark.asyncio
async def test_install_puts_the_code_on_the_runner_and_keeps_the_manifest(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    async with plugin_runner() as client:
        assert [(p.id, p.commit, p.hosts) for p in await client.installed()] == [
            (PLUGIN, V1, ["api.ledger.example:443"])
        ]
    record = await session.scalar(select(WorkspacePlugin))
    assert record is not None and record.manifest is not None
    assert record.manifest["runtime"]["entrypoint"] == "ledger:plugin"


@pytest.mark.asyncio
async def test_code_that_does_not_match_its_checksum_is_refused(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    catalog.archive_tampered = True
    with pytest.raises(index.PluginIndexError, match="checksum"):
        await _apply(session, workspace_id, user_id)
    assert await session.scalar(select(WorkspacePlugin.id)) is None


@pytest.mark.asyncio
async def test_an_update_lists_new_hosts_and_scopes(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    def v2(m):
        m["version"] = "1.1.0"
        m["network"].append({"host": "files.ledger.example", "purpose": "Downloads receipts"})
        m["api_scopes"].append({"scope": "accounts:read", "purpose": "Finds the account"})

    catalog.publish(V2, v2)
    plan = await service.plan(session, workspace_id, PLUGIN, "update", lang="en")
    assert plan.code is not None
    assert plan.code.new_hosts == ["files.ledger.example"]
    assert plan.code.new_scopes == ["accounts:read"]


@pytest.mark.asyncio
async def test_an_update_gives_connections_the_scopes_agreed_to(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    old_token = connection.access_token_id

    catalog.publish(V2, lambda m: m.update(version="1.1.0", api_scopes=m["api_scopes"] + [{"scope": "accounts:read", "purpose": "x"}]))
    await _apply(session, workspace_id, user_id, "update")
    token = await session.get(AccessToken, old_token, populate_existing=True)
    assert token is not None and sorted(token.scopes) == ["accounts:read", "transactions:write"]

    # Dropping every scope revokes the token and the plugin no longer gets one.
    catalog.publish("3" * 40, lambda m: m.update(version="1.2.0", api_scopes=[]))
    await _apply(session, workspace_id, user_id, "update")
    await session.refresh(connection)
    assert connection.access_token_id is None
    assert "__securo_api_token" not in vault.unseal(connection.secrets)
    token = await session.get(AccessToken, old_token, populate_existing=True)
    assert token is not None and token.revoked_at is not None

    # Declaring scopes again mints a fresh token for each connection.
    catalog.publish("4" * 40, lambda m: m.update(version="1.3.0", api_scopes=[{"scope": "accounts:read", "purpose": "x"}]))
    await _apply(session, workspace_id, user_id, "update")
    await session.refresh(connection)
    fresh = await session.get(AccessToken, connection.access_token_id)
    assert fresh is not None and fresh.scopes == ["accounts:read"] and fresh.id != old_token
    assert vault.unseal(connection.secrets)["__securo_api_token"].startswith("sct_")


@pytest.mark.asyncio
async def test_a_workspace_on_an_older_version_is_refused_by_the_runner(
    session: AsyncSession, ids, catalog, plugin_runner
):
    """Another workspace updating must not run new code where nobody agreed to it."""
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    record = await session.scalar(select(WorkspacePlugin))
    assert record is not None
    record.commit = V2  # as if this workspace had agreed to another version
    await session.commit()
    await connections.sync(session, connection)
    assert connection.status == "error" and "not installed" in (connection.last_error or "")


@pytest.mark.asyncio
async def test_remove_drops_connections_revokes_tokens_and_frees_the_runner(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    token_id = connection.access_token_id

    plan = await service.plan(session, workspace_id, PLUGIN, "remove", lang="en")
    assert plan.code is not None and plan.code.connections == 1
    with pytest.raises(service.PluginForbidden):
        await _apply(session, workspace_id, user_id, "remove", is_owner=False)
    await _apply(session, workspace_id, user_id, "remove")

    assert await session.scalar(select(PluginConnection.id)) is None
    token = await session.get(AccessToken, token_id, populate_existing=True)
    assert token is not None and token.revoked_at is not None
    async with plugin_runner() as client:
        assert await client.installed() == []


# --- Connections ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_connection_seals_secrets_and_gets_a_scoped_token(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, link = await _connect(session, workspace_id, user_id, api_key="sk_live_1", account="main")
    assert link is None and connection.status == "pending"
    assert connection.config == {"account": "main"}
    assert "sk_live_1" not in (connection.secrets or "")
    assert vault.unseal(connection.secrets)["api_key"] == "sk_live_1"
    token = await session.get(AccessToken, connection.access_token_id)
    assert token is not None and token.scopes == ["transactions:write"] and token.name == "Ledger: Ledger (API key)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "message"),
    [({}, "api_key is required"), ({"api_key": "k", "extra": "x"}, "unknown fields"), ({"api_key": 5}, "must be text")],
)
async def test_the_form_is_checked_against_the_manifest(session: AsyncSession, ids, catalog, plugin_runner, values, message):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    with pytest.raises(connections.PluginConnectionError, match=message):
        await connections.create(
            session, workspace_id=workspace_id, user_id=user_id, can_write=True, plugin_id=PLUGIN,
            integration_key="keys", name="", values=values, lang="en",
        )


@pytest.mark.asyncio
async def test_sync_runs_the_plugin_and_keeps_its_cursor(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    await connections.sync(session, connection)
    assert connection.status == "active" and connection.last_sync_at is not None
    assert connection.state == {
        "runs": 1, "key": "sk_live_1", "token": True, "token_in_secrets": False, "workspace": str(workspace_id),
        "integration": "keys", "timezone": app_clock.environment_timezone().key, "languages": ["pt-BR"],
    }
    assert vault.unseal(connection.secrets)["refreshed"] == "yes"
    await connections.sync(session, connection)
    assert connection.state["runs"] == 2


@pytest.mark.parametrize(
    ("workspace_zone", "app_zone", "expected"),
    [
        ("America/Sao_Paulo", "Asia/Tokyo", "America/Sao_Paulo"),
        (None, "Asia/Tokyo", "Asia/Tokyo"),
        ("Not/AZone", "Asia/Tokyo", "Asia/Tokyo"),
    ],
)
@pytest.mark.asyncio
async def test_the_plugin_is_told_the_workspace_timezone(
    session: AsyncSession, ids, catalog, plugin_runner, workspace_zone, app_zone, expected
):
    workspace_id, user_id = ids
    workspace = await session.get(Workspace, workspace_id)
    assert workspace is not None
    workspace.timezone = workspace_zone
    session.add(AppSetting(key="timezone", value=app_zone))
    await session.commit()
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    await connections.sync(session, connection)
    assert connection.state["timezone"] == expected


@pytest.mark.parametrize(
    ("role", "preferences", "is_active", "expected"),
    [
        ("editor", {"language": "es"}, True, ["es", "pt-BR"]),
        ("editor", {"language": "pt-BR"}, True, ["pt-BR"]),
        ("editor", {"date_format": "DD/MM/YYYY"}, True, ["en", "pt-BR"]),
        ("editor", {"language": "Ana Souza, ana@example.com"}, True, ["en", "pt-BR"]),
        ("viewer", {"language": "es"}, True, ["pt-BR"]),
        ("editor", {"language": "es"}, False, ["pt-BR"]),
        ("manager", {"language": "es"}, True, ["es", "pt-BR"]),
    ],
    ids=["editor", "same-language-once", "no-language-is-english", "not-a-code-is-english", "viewer-left-out",
         "inactive-left-out", "external-manager"],
)
@pytest.mark.asyncio
async def test_the_plugin_is_told_the_languages_its_writers_read(
    session: AsyncSession, ids, catalog, plugin_runner, role, preferences, is_active, expected
):
    """The owner (test_user) reads pt-BR; one more person joins in `role`."""
    workspace_id, user_id = ids
    person = User(
        id=uuid.uuid4(), email="second@example.com", hashed_password="x", is_active=is_active,
        is_superuser=False, is_verified=True, preferences=preferences,
    )
    session.add(person)
    await session.flush()
    if role == "manager":
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        workspace.managed_by_user_id = person.id
    else:
        session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=workspace_id, user_id=person.id, role=role))
    await session.commit()
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    await connections.sync(session, connection)
    assert connection.state["languages"] == expected


@pytest.mark.asyncio
async def test_with_nobody_to_read_the_plugin_is_told_english(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    owner = await session.get(User, user_id)
    assert owner is not None
    owner.is_active = False
    await session.commit()
    await connections.sync(session, connection)
    assert connection.state["languages"] == ["en"]


@pytest.mark.asyncio
async def test_failures_are_recorded_and_back_off(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id, api_key="k", account="broken")
    await connections.sync(session, connection)
    assert connection.status == "error" and connection.failures == 1
    assert "the service is down" in (connection.last_error or "")
    now = datetime.now(timezone.utc)
    assert not connections.due(connection, now + timedelta(minutes=61))  # doubled after a failure
    assert connections.due(connection, now + timedelta(minutes=121))

    expired, _ = await _connect(session, workspace_id, user_id, api_key="k", account="expired")
    await connections.sync(session, expired)
    assert expired.status == "needs_auth"
    assert not connections.due(expired, now + timedelta(days=30))


@pytest.mark.asyncio
async def test_oauth_sign_in(session: AsyncSession, ids, catalog, plugin_runner, states):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, link = await _connect(session, workspace_id, user_id, "signin", client="abc")
    assert connection.status == "needs_auth"
    assert link is not None and link.startswith("https://auth.example.com/authorize?client_id=abc&state=")
    assert "/plugins/oauth/callback" in link
    state = link.split("state=")[1].split("&")[0]

    other_user = uuid.uuid4()
    with pytest.raises(connections.PluginConnectionError, match="expired"):
        await connections.finish_oauth(session, workspace_id=workspace_id, user_id=other_user, code="c", state=state)
    # A state is single use: the failed attempt above consumed it.
    link = await connections.authorize_url(session, connection, user_id=user_id)
    state = link.split("state=")[1].split("&")[0]
    await connections.finish_oauth(session, workspace_id=workspace_id, user_id=user_id, code="c0de", state=state)
    assert connection.status == "pending"
    assert vault.unseal(connection.secrets)["access_token"] == "token-for-c0de"
    await connections.sync(session, connection)
    assert connection.state["key"] == "token-for-c0de"


@pytest.mark.asyncio
async def test_a_sign_in_that_cannot_start_leaves_nothing_behind(session: AsyncSession, ids, catalog, plugin_runner, states, monkeypatch):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    async def down(*args, **kwargs):
        raise runner.RunnerUnavailable("the plugin runner can't be reached")

    monkeypatch.setattr(connections, "authorize_url", down)
    with pytest.raises(runner.RunnerUnavailable):
        await _connect(session, workspace_id, user_id, "signin", client="abc")
    assert await session.scalar(select(PluginConnection.id)) is None
    tokens = (await session.scalars(select(AccessToken))).all()
    assert all(t.revoked_at is not None for t in tokens)


@pytest.mark.asyncio
async def test_the_schedule_syncs_only_what_is_due(session: AsyncSession, ids, catalog, plugin_runner, states):
    from app.tasks.plugin_tasks import sync_due

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    fresh, _ = await _connect(session, workspace_id, user_id)
    signing_in, _ = await _connect(session, workspace_id, user_id, "signin", client="abc")
    recent, _ = await _connect(session, workspace_id, user_id)
    recent.last_sync_at = datetime.now(timezone.utc)
    await session.commit()
    assert await sync_due(session) == 1
    assert fresh.state["runs"] == 1 and recent.state == {} and signing_in.state == {}


def test_the_schedule_does_nothing_while_plugins_are_off(monkeypatch):
    from app.tasks import plugin_tasks

    monkeypatch.delenv("PLUGINS_ENABLED", raising=False)
    assert plugin_tasks.sync_plugin_connections() == {"synced": 0}


# --- API --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_connections(client: AsyncClient, auth_headers: dict, catalog, plugin_runner, monkeypatch):
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda connection_id: None)
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    assert plan["code"]["network"][0]["host"] == "api.ledger.example"
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    assert (await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=auth_headers)).status_code == 200

    installed = (await client.get("/api/plugins", headers=auth_headers)).json()
    assert [i["key"] for i in installed[0]["integrations"]] == ["keys", "signin"]

    created = await client.post(
        "/api/plugins/connections",
        json={"plugin_id": PLUGIN, "integration": "keys", "name": "Main", "values": {"api_key": "sk_live_9"}},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    connection = created.json()["connection"]
    assert connection["secret_fields"] == ["api_key"]
    assert "sk_live_9" not in created.text

    synced = await client.post(f"/api/plugins/connections/{connection['id']}/sync", headers=auth_headers)
    assert synced.json()["status"] == "active"
    listed = (await client.get("/api/plugins/connections", headers=auth_headers)).json()
    assert [c["name"] for c in listed] == ["Main"]
    assert "sk_live_9" not in json.dumps(listed)

    bad = await client.post(
        "/api/plugins/connections", json={"plugin_id": PLUGIN, "integration": "keys", "values": {}}, headers=auth_headers
    )
    assert bad.status_code == 422
    assert (await client.delete(f"/api/plugins/connections/{connection['id']}", headers=auth_headers)).status_code == 204
    assert (await client.get("/api/plugins/connections", headers=auth_headers)).json() == []


@pytest.mark.asyncio
async def test_api_a_manager_installs_code(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user, catalog, plugin_runner
):
    """`is_owner` covers the manager (ADR 0003), so a managed workspace installs code too."""
    from app.models.workspace import Workspace

    managed = Workspace(
        id=uuid.uuid4(),
        name="Managed",
        kind="personal",
        created_by_user_id=test_user.id,
        managed_by_user_id=test_user.id,
        default_currency="USD",
        locale="en",
    )
    session.add(managed)
    await session.commit()

    headers = {**auth_headers, "X-Workspace-Id": str(managed.id)}
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=headers)).json()
    assert plan["commit"] == V1
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    resp = await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    installed = (await client.get("/api/plugins", headers=headers)).json()
    assert [i["plugin_id"] for i in installed] == [PLUGIN]


@pytest.mark.asyncio
async def test_api_viewers_cannot_connect(
    client: AsyncClient, auth_headers: dict, viewer_auth_headers: dict, catalog, plugin_runner
):
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=auth_headers)
    resp = await client.post(
        "/api/plugins/connections",
        json={"plugin_id": PLUGIN, "integration": "keys", "values": {"api_key": "k"}},
        headers=viewer_auth_headers,
    )
    assert resp.status_code == 403


def test_scoped_tokens_reach_invoices():
    from app.core.access_token_scopes import ALL_SCOPES, required_scope

    assert "invoices:write" in ALL_SCOPES
    assert required_scope("POST", "/api/invoices/{invoice_id}/payments") == "invoices:write"
    assert required_scope("GET", "/api/invoice-schedules") == "invoices:read"


# --- Hardening found in review ------------------------------------------------------


async def _runner_commits(plugin_runner) -> list[str]:
    async with plugin_runner() as client:
        return sorted(p.commit for p in await client.installed())


async def _second_workspace(session, user_id) -> uuid.UUID:
    from app.models.workspace import Workspace, WorkspaceMember

    other = uuid.uuid4()
    session.add(Workspace(id=other, name="Other", kind="personal", default_currency="USD", locale="en"))
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=other, user_id=user_id, role="owner"))
    await session.commit()
    return other


@pytest.mark.asyncio
async def test_a_stale_preview_installs_no_code(session: AsyncSession, ids, catalog, plugin_runner):
    from app.plugins.sync import SyncPlanChanged

    workspace_id, user_id = ids
    plan = await service.plan(session, workspace_id, PLUGIN, "install", lang="en")
    with pytest.raises(SyncPlanChanged):
        await service.apply(
            session, workspace_id, user_id, PLUGIN, "install",
            commit=plan.commit, token="0" * 64, lang="en", is_owner=True,
        )
    assert await _runner_commits(plugin_runner) == []


@pytest.mark.asyncio
async def test_an_update_keeps_the_old_commit_while_another_workspace_runs_it(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    other = await _second_workspace(session, user_id)
    await _apply(session, workspace_id, user_id)
    await _apply(session, other, user_id)
    kept, _ = await _connect(session, other, user_id)

    catalog.publish(V2, lambda m: m.update(version="1.1.0"))
    await _apply(session, workspace_id, user_id, "update")
    assert await _runner_commits(plugin_runner) == [V1, V2]
    await connections.sync(session, kept)
    assert kept.status == "active"  # the other workspace still runs what its owner agreed to

    await _apply(session, other, user_id, "update")
    assert await _runner_commits(plugin_runner) == [V2]


@pytest.mark.asyncio
async def test_a_lost_commit_is_reinstalled_from_the_catalog(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    async with plugin_runner() as client:
        await client.remove(PLUGIN)  # as if the runner's volume were new
    await connections.sync(session, connection)
    assert connection.status == "active"
    assert await _runner_commits(plugin_runner) == [V1]


@pytest.mark.asyncio
async def test_a_lost_commit_is_reinstalled_while_the_index_still_lists_its_release(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    catalog.publish(V2, lambda m: m.update(version="1.1.0"))
    catalog.listed = [V2, V1]  # a newer release, and the one this workspace runs
    async with plugin_runner() as client:
        await client.remove(PLUGIN)
    await connections.sync(session, connection)
    assert connection.status == "active"
    assert await _runner_commits(plugin_runner) == [V1]


@pytest.mark.asyncio
async def test_an_update_to_a_version_without_code_drops_connections(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    token_id = connection.access_token_id

    def data_only(m):
        for key in ("runtime", "network", "api_scopes"):
            m.pop(key)
        m["version"] = "2.0.0"
        m["contributes"] = {"rules": [{
            "key": "r", "name": "R", "conditions_op": "or",
            "conditions": [{"field": "description", "op": "contains", "value": "LEDGER"}],
            "actions": [{"op": "ignore"}],
        }]}

    catalog.publish(V2, data_only)
    await _apply(session, workspace_id, user_id, "update")
    assert await session.scalar(select(PluginConnection.id)) is None
    token = await session.get(AccessToken, token_id, populate_existing=True)
    assert token is not None and token.revoked_at is not None
    assert await _runner_commits(plugin_runner) == []


@pytest.mark.asyncio
async def test_secrets_never_come_back_in_error_messages(session: AsyncSession, ids, catalog, plugin_runner):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id, api_key="sk_live_SECRET", account="leaky")
    await connections.sync(session, connection)
    assert connection.status == "error"
    assert "sk_live_SECRET" not in (connection.last_error or "")
    assert "key=***" in (connection.last_error or "")


@pytest.mark.asyncio
async def test_a_connection_syncs_once_at_a_time(session: AsyncSession, ids, catalog, plugin_runner, sync_locks):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _ = await _connect(session, workspace_id, user_id)
    sync_locks.add(f"plugin-sync:{connection.id}")  # another sync is running
    with pytest.raises(connections.ConnectionBusy):
        await connections.sync(session, connection)
    assert connection.state == {} and connection.last_sync_at is None
    sync_locks.clear()
    await connections.sync(session, connection)
    assert connection.state["runs"] == 1


@pytest.mark.asyncio
async def test_one_failing_connection_does_not_stop_the_schedule(
    session: AsyncSession, ids, catalog, plugin_runner, monkeypatch
):
    from app.tasks.plugin_tasks import sync_due

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    first, _ = await _connect(session, workspace_id, user_id)
    second, _ = await _connect(session, workspace_id, user_id)
    first_id, second_id = first.id, second.id
    real_sync = connections.sync

    async def flaky(session_, connection):
        if connection.id == first_id:
            raise RuntimeError("database hiccup")
        return await real_sync(session_, connection)

    monkeypatch.setattr(connections, "sync", flaky)
    assert await sync_due(session) == 1
    refreshed = await session.get(PluginConnection, second_id, populate_existing=True)
    assert refreshed is not None and refreshed.state["runs"] == 1



def test_masking_reaches_nested_secrets():
    secrets = {"oauth": {"access_token": "token-1234", "scopes": ["read"]}, "api_key": "sk_9999"}
    assert connections.mask("Bearer token-1234 with sk_9999\x00", secrets) == "Bearer *** with ***"


@pytest.mark.asyncio
async def test_an_update_carries_new_intervals_and_drops_removed_integrations(
    session: AsyncSession, ids, catalog, plugin_runner, states
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    keys, _ = await _connect(session, workspace_id, user_id)
    signin, _ = await _connect(session, workspace_id, user_id, "signin", client="abc")
    signin_id, signin_token = signin.id, signin.access_token_id

    def v2(m):
        m["version"] = "1.1.0"
        m["contributes"]["integrations"] = [dict(m["contributes"]["integrations"][0], sync_minutes=None)]

    catalog.publish(V2, v2)
    await _apply(session, workspace_id, user_id, "update")
    await session.refresh(keys)
    assert keys.sync_minutes is None
    assert await session.get(PluginConnection, signin_id, populate_existing=True) is None
    token = await session.get(AccessToken, signin_token, populate_existing=True)
    assert token is not None and token.revoked_at is not None


@pytest.mark.asyncio
async def test_a_connection_added_after_the_preview_is_never_deleted(session: AsyncSession, ids, catalog, plugin_runner):
    from app.plugins.sync import SyncPlanChanged

    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    plan = await service.plan(session, workspace_id, PLUGIN, "remove", lang="en")
    late, _ = await _connect(session, workspace_id, user_id)
    with pytest.raises(SyncPlanChanged):
        await service.apply(
            session, workspace_id, user_id, PLUGIN, "remove",
            commit=plan.commit, token=plan.sync.token, lang="en", is_owner=True,
        )
    assert await session.get(PluginConnection, late.id, populate_existing=True) is not None


@pytest.mark.asyncio
async def test_the_preview_says_an_update_without_code_drops_connections(
    session: AsyncSession, ids, catalog, plugin_runner
):
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    await _connect(session, workspace_id, user_id)

    def data_only(m):
        for key in ("runtime", "network", "api_scopes"):
            m.pop(key)
        m["version"] = "2.0.0"
        m["contributes"] = {"rules": [{
            "key": "r", "name": "R", "conditions_op": "or",
            "conditions": [{"field": "description", "op": "contains", "value": "LEDGER"}],
            "actions": [{"op": "ignore"}],
        }]}

    catalog.publish(V2, data_only)
    plan = await service.plan(session, workspace_id, PLUGIN, "update", lang="en")
    assert plan.code is not None and plan.code.drops_code and plan.code.connections == 1


@pytest.mark.asyncio
async def test_stateful_hosted_sign_in_persists_handshake_secrets_and_accepts_params_without_code(
    session: AsyncSession, ids, catalog, plugin_runner, states
):
    """Plugins like Plaid Hosted Link or OAuth+PKCE save an ephemeral secret in
    `oauth_url`, receive callback `params` with no `code`, and delete the
    ephemeral secret by setting it to None in `oauth_exchange` (ADR 0080)."""
    hosted_source = '''
class Plugin:
    def oauth_url(self, params, context):
        return {
            "url": "https://hosted.example.com/link/session-1",
            "secrets": {"pending_link_token": "link-tok-" + context.config["client"]},
            "state": {"handshake": "started"},
        }

    def oauth_exchange(self, params, context):
        assert params["code"] == ""
        assert params["params"]["status"] == "success"
        assert params["connection_state"]["handshake"] == "started"
        token = context.secrets["pending_link_token"]
        return {
            "secrets": {"access_token": "access-from-" + token, "pending_link_token": None},
            "state": {"handshake": "done", "session": params["params"]["link_session_id"]},
        }

    def sync(self, params, context):
        return {"state": {**params["state"], "synced_with": context.secrets["access_token"]}}

plugin = Plugin()
'''
    catalog.archives[V1] = _tarball(hosted_source)
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, link, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="signin",
        name="Hosted",
        values={"client": "plaid-app"},
        lang="en",
    )
    assert link == "https://hosted.example.com/link/session-1"
    assert state is not None
    assert vault.unseal(connection.secrets)["pending_link_token"] == "link-tok-plaid-app"
    assert connection.state == {"handshake": "started"}

    await connections.finish_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        code=None,
        state=state,
        params={"status": "success", "link_session_id": "ls-42"},
    )
    unsealed = vault.unseal(connection.secrets)
    assert unsealed["access_token"] == "access-from-link-tok-plaid-app"
    assert "pending_link_token" not in unsealed
    assert connection.state == {"handshake": "done", "session": "ls-42"}
    assert connection.status == "pending"

    await connections.sync(session, connection)
    assert connection.status == "active"
    assert connection.state["synced_with"] == "access-from-link-tok-plaid-app"


@pytest.mark.asyncio
async def test_oauth_api_returns_oauth_state_and_accepts_codeless_callback(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, ids, catalog, plugin_runner, states, monkeypatch
):
    hosted_source = '''
class Plugin:
    def oauth_url(self, params, context):
        match_value = "osid-reauth" if context.secrets.get("access_token") else "osid-create"
        return {
            "url": "https://hosted.example.com/start",
            "secrets": {"verifier": "pkce-1"},
            "callback_match": {"param": "oauth_state_id", "value": match_value},
        }

    def oauth_exchange(self, params, context):
        if params["params"].get("status") != "success":
            raise RuntimeError("expected callback status=success")
        return {"secrets": {"access_token": context.secrets["verifier"] + ":" + params["params"]["status"], "verifier": None}}

    def sync(self, params, context):
        return {"state": {"ok": True}}

plugin = Plugin()
'''
    catalog.archives[V1] = _tarball(hosted_source)
    monkeypatch.setenv("PLUGINS_ENABLED", "true")
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda _cid: None)
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)

    created = await client.post(
        "/api/plugins/connections",
        headers=auth_headers,
        json={"plugin_id": PLUGIN, "integration": "signin", "name": "Hosted", "values": {"client": "c1"}},
    )
    assert created.status_code == 201
    body = created.json()
    assert body["authorize_url"] == "https://hosted.example.com/start"
    assert body["oauth_state"]
    assert body["oauth_callback_match"] == {"param": "oauth_state_id", "value": "osid-create"}

    # Over-sized params are rejected before reaching the runner.
    too_many = await client.post(
        "/api/plugins/oauth/callback",
        headers=auth_headers,
        json={"state": body["oauth_state"], "params": {f"k{i}": "v" for i in range(33)}},
    )
    assert too_many.status_code == 422

    finished = await client.post(
        "/api/plugins/oauth/callback",
        headers=auth_headers,
        json={"state": body["oauth_state"], "params": {"status": "success"}},
    )
    assert finished.status_code == 200
    assert finished.json()["status"] == "pending"
    stored = await session.get(PluginConnection, uuid.UUID(body["connection"]["id"]), populate_existing=True)
    assert stored is not None
    unsealed = vault.unseal(stored.secrets)
    assert unsealed["access_token"] == "pkce-1:success"
    assert "verifier" not in unsealed

    reauth = await client.post(
        f"/api/plugins/connections/{body['connection']['id']}/authorize",
        headers=auth_headers,
    )
    assert reauth.status_code == 200
    assert reauth.json()["oauth_state"]
    assert reauth.json()["oauth_callback_match"] == {"param": "oauth_state_id", "value": "osid-reauth"}


@pytest.mark.asyncio
async def test_authorize_url_holds_sync_lock_and_refreshes_rotated_secrets(
    session: AsyncSession, ids, catalog, plugin_runner, states, sync_locks
):
    """authorize_url / start_oauth must hold the per-connection lock and refresh
    the connection so saving handshake secrets cannot clobber a token rotated by
    a concurrent sync."""
    from sqlalchemy import update

    hosted_source = '''
class Plugin:
    def oauth_url(self, params, context):
        return {
            "url": "https://hosted.example.com/reauth",
            "secrets": {"pending_link_token": "link-tok-2"},
        }

    def oauth_exchange(self, params, context):
        return {"secrets": {"refresh_token": "rot-1", "pending_link_token": None}}

    def sync(self, params, context):
        return {"state": {}}

plugin = Plugin()
'''
    catalog.archives[V1] = _tarball(hosted_source)
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    connection, _, state = await connections.create_with_oauth(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        can_write=True,
        plugin_id=PLUGIN,
        integration_key="signin",
        name="Locked",
        values={"client": "c1"},
        lang="en",
    )
    assert state is not None
    await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code=None, state=state, params={}
    )

    # 1. While the per-connection lock is held, authorize_url / start_oauth refuse with busy error.
    lock_key = f"plugin-sync:{connection.id}"
    sync_locks.add(lock_key)
    with pytest.raises(connections.PluginConnectionError, match="syncing right now"):
        await connections.authorize_url(session, connection, user_id=user_id)
    with pytest.raises(connections.PluginConnectionError, match="syncing right now"):
        await connections.start_oauth(session, connection, user_id=user_id)
    sync_locks.discard(lock_key)

    # 2. Simulate a concurrent sync rotating refresh_token behind the stale ORM copy.
    current_secrets = vault.unseal(connection.secrets)
    rotated = vault.seal({**current_secrets, "refresh_token": "rot-2"})
    await session.execute(
        update(PluginConnection)
        .where(PluginConnection.id == connection.id)
        .values(secrets=rotated)
        .execution_options(synchronize_session=False)
    )
    await session.commit()

    url, _ = await connections.start_oauth(session, connection, user_id=user_id)
    assert url == "https://hosted.example.com/reauth"
    unsealed = vault.unseal(connection.secrets)
    assert unsealed["refresh_token"] == "rot-2"
    assert unsealed["pending_link_token"] == "link-tok-2"

    # 3. finish_oauth also holds the per-connection lock, keeps state intact when
    # busy so the callback can retry, consumes it once accepted, and refreshes rotated secrets.
    _, state_busy = await connections.start_oauth(session, connection, user_id=user_id)
    sync_locks.add(lock_key)
    with pytest.raises(connections.PluginConnectionError, match="syncing right now"):
        await connections.finish_oauth(
            session, workspace_id=workspace_id, user_id=user_id, code=None, state=state_busy, params={}
        )
    sync_locks.discard(lock_key)
    assert state_busy in states

    # Rotate an extra secret in DB before retrying with the same state_busy;
    # oauth_exchange keeps it when merging and consumes state_busy once.
    rotated_extra = vault.seal({**vault.unseal(connection.secrets), "rotated_key": "fresh-3"})
    await session.execute(
        update(PluginConnection)
        .where(PluginConnection.id == connection.id)
        .values(secrets=rotated_extra)
        .execution_options(synchronize_session=False)
    )
    await session.commit()

    finished = await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code=None, state=state_busy, params={}
    )
    unsealed_after = vault.unseal(finished.secrets)
    assert unsealed_after["rotated_key"] == "fresh-3"
    assert unsealed_after["refresh_token"] == "rot-1"
    assert "pending_link_token" not in unsealed_after
    assert state_busy not in states
    with pytest.raises(connections.PluginConnectionError, match="expired"):
        await connections.finish_oauth(
            session, workspace_id=workspace_id, user_id=user_id, code=None, state=state_busy, params={}
        )


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://auth.example.com/start",
        "javascript:alert(1)",
        "https://",
        "https:///path-without-host",
        "https:opaque",
        "https://user:pass@auth.example.com/start",
        " https://auth.example.com/start",
        "https://auth.example.com/start\r\nInjected: 1",
        "https://auth.example.com/start\x00",
        "https://good.example.com\\@evil.example.com/start",
        "https://[::1/start",
        "https://auth.example.com:99999/start",
        "https://auth.example.com/" + "a" * 5000,
        None,
        123,
    ],
)
def test_validate_authorize_url_rejects_unsafe_links(bad_url):
    with pytest.raises(connections.PluginConnectionError, match="https sign-in link"):
        connections._validate_authorize_url(bad_url)


def test_validate_authorize_url_accepts_clean_https():
    url = "https://hosted.plaid.com/link/token?foo=bar&baz=1"
    assert connections._validate_authorize_url(url) == url


@pytest.mark.parametrize(
    "payload",
    [
        {"state": "   "},
        {"state": "bad\nstate"},
        {"state": "bad state"},
        {"state": "ok", "code": "abc\x00def"},
        {"state": "ok", "params": {"": "v"}},
        {"state": "ok", "params": {"k\x00": "v"}},
        {"state": "ok", "params": {"k": "v\x00"}},
        {"state": "ok", "params": {"k" * 129: "v"}},
        {"state": "ok", "params": {"k": "v" * 4097}},
        {"state": "ok", "params": {f"k{i}": "v" for i in range(33)}},
    ],
)
def test_oauth_callback_schema_rejects_malformed_inputs(payload):
    from app.schemas.plugin import PluginOAuthCallback

    with pytest.raises(ValidationError):
        PluginOAuthCallback(**payload)


@pytest.mark.asyncio
async def test_finish_oauth_rejects_malformed_state_payloads_without_crashing(
    session: AsyncSession, ids, states
):
    workspace_id, user_id = ids
    for bad_connection_id in (None, "", "not-a-uuid", 12345):
        key = uuid.uuid4().hex
        states[key] = {
            "kind": "plugin",
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
            "connection_id": bad_connection_id,
        }
        with pytest.raises(connections.PluginConnectionError, match="expired"):
            await connections.finish_oauth(
                session, workspace_id=workspace_id, user_id=user_id, code=None, state=key, params={}
            )

    missing_key = uuid.uuid4().hex
    states[missing_key] = {
        "kind": "plugin",
        "user_id": str(user_id),
        "workspace_id": str(workspace_id),
    }
    with pytest.raises(connections.PluginConnectionError, match="expired"):
        await connections.finish_oauth(
            session, workspace_id=workspace_id, user_id=user_id, code=None, state=missing_key, params={}
        )


@pytest.mark.asyncio
async def test_oauth_state_binding_blocks_superseded_sign_in_and_cleans_up_failed_starts(
    session: AsyncSession, ids, states, sync_locks, monkeypatch
):
    """Starting sign-in twice binds the connection to the newest state so an
    earlier callback cannot exchange against or clobber the newer handshake,
    and failed starts never leak unused state tokens."""
    workspace_id, user_id = ids
    plugin_record = WorkspacePlugin(
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        name=MANIFEST["name"],
        version=MANIFEST["version"],
        commit=V1,
        manifest=copy.deepcopy(MANIFEST),
    )
    session.add(plugin_record)
    connection = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="signin",
        name="Hosted",
        status="needs_auth",
        config={"client": "c1"},
        secrets=vault.seal({}),
        state={},
        sync_minutes=30,
        failures=4,
        last_error="AuthError: expired",
        created_by=user_id,
    )
    non_oauth = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="keys",
        name="Keys",
        status="active",
        config={},
        secrets=vault.seal({"api_key": "sk_1"}),
        state={},
        sync_minutes=60,
        failures=0,
        created_by=user_id,
    )
    session.add_all([connection, non_oauth])
    await session.commit()

    # Non-OAuth integrations are refused cleanly and leave no state in Redis.
    with pytest.raises(connections.PluginConnectionError, match="doesn't use sign-in"):
        await connections.start_oauth(session, non_oauth, user_id=user_id)
    assert states == {}

    # Busy lock refuses with ConnectionBusy and leaves no state in Redis.
    lock_key = f"plugin-sync:{connection.id}"
    sync_locks.add(lock_key)
    with pytest.raises(connections.ConnectionBusy, match="syncing right now"):
        await connections.start_oauth(session, connection, user_id=user_id)
    sync_locks.discard(lock_key)
    assert states == {}

    call_count = 0

    async def fake_call(_session, conn, method, _params, _record=None, **_kw):
        nonlocal call_count
        opened = vault.unseal(conn.secrets)
        if method == "oauth_url":
            call_count += 1
            return {
                "url": f"https://hosted.example.com/link/{call_count}",
                "secrets": {"pending_link_token": f"link-tok-{call_count}"},
            }, opened
        if method == "oauth_exchange":
            return {
                "secrets": {
                    "access_token": "acc-" + opened["pending_link_token"],
                    "pending_link_token": None,
                }
            }, opened
        raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(connections, "_call", fake_call)

    # Start sign-in three times: state_1 and state_2 are superseded by state_3.
    _, state_1 = await connections.start_oauth(session, connection, user_id=user_id)
    _, state_2 = await connections.start_oauth(session, connection, user_id=user_id)
    _, state_3 = await connections.start_oauth(session, connection, user_id=user_id)
    assert vault.unseal(connection.secrets)["pending_link_token"] == "link-tok-3"

    # Stale state_1 is rejected and cannot touch link-tok-3.
    with pytest.raises(connections.PluginConnectionError, match="expired"):
        await connections.finish_oauth(
            session, workspace_id=workspace_id, user_id=user_id, code=None, state=state_1, params={}
        )
    assert state_1 not in states
    assert vault.unseal(connection.secrets)["pending_link_token"] == "link-tok-3"

    # Active state_3 succeeds, exchanges link-tok-3, and resets failures to 0.
    finished = await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code=None, state=state_3, params={}
    )
    unsealed = vault.unseal(finished.secrets)
    assert unsealed["access_token"] == "acc-link-tok-3"
    assert "pending_link_token" not in unsealed
    assert finished.status == "pending"
    assert finished.failures == 0
    assert finished.last_error is None

    # Stale state_2 arriving AFTER state_3 finished is still rejected.
    with pytest.raises(connections.PluginConnectionError, match="expired"):
        await connections.finish_oauth(
            session, workspace_id=workspace_id, user_id=user_id, code=None, state=state_2, params={}
        )
    assert state_2 not in states


@pytest.mark.asyncio
async def test_api_oauth_callback_returns_409_when_busy_and_preserves_state(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, ids, states, sync_locks, monkeypatch
):
    monkeypatch.setenv("PLUGINS_ENABLED", "true")
    monkeypatch.setattr("app.api.plugins._queue_sync", lambda _cid: None)
    workspace_id, user_id = ids
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=MANIFEST["name"],
            version=MANIFEST["version"],
            commit=V1,
            manifest=copy.deepcopy(MANIFEST),
        )
    )
    connection = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="signin",
        name="BusyHosted",
        status="needs_auth",
        config={"client": "c1"},
        secrets=vault.seal({}),
        state={},
        sync_minutes=30,
        failures=0,
        created_by=user_id,
    )
    session.add(connection)
    await session.commit()

    async def fake_call(_session, conn, method, _params, _record=None, **_kw):
        opened = vault.unseal(conn.secrets)
        if method == "oauth_url":
            return {"url": "https://hosted.example.com/busy"}, opened
        if method == "oauth_exchange":
            return {"secrets": {"access_token": "tok-busy"}}, opened
        raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(connections, "_call", fake_call)
    _, state = await connections.start_oauth(session, connection, user_id=user_id)

    lock_key = f"plugin-sync:{connection.id}"
    sync_locks.add(lock_key)
    busy = await client.post(
        "/api/plugins/oauth/callback",
        headers=auth_headers,
        json={"state": state, "params": {"status": "success"}},
    )
    assert busy.status_code == 409
    assert state in states

    sync_locks.discard(lock_key)
    retried = await client.post(
        "/api/plugins/oauth/callback",
        headers=auth_headers,
        json={"state": state, "params": {"status": "success"}},
    )
    assert retried.status_code == 200
    assert retried.json()["status"] == "pending"
    assert state not in states


@pytest.mark.asyncio
async def test_disconnect_hook_invoked_on_delete_delete_all_and_follow_manifest(
    session: AsyncSession, ids, sync_locks, monkeypatch, caplog
):
    """Deleting a connection, removing a plugin (`delete_all`), or dropping an
    integration in `follow_manifest` runs optional `disconnect` AFTER commit
    with `reinstall=False` semantics, logs unconfirmed `removed=False` without
    credentials, keeps `LookupError` and `skipped=True` quiet, serializes with
    `plugin-sync:{id}`, and uses the previous commit on retired integrations."""
    import logging

    workspace_id, user_id = ids
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=MANIFEST["name"],
            version=MANIFEST["version"],
            commit=V1,
            manifest=copy.deepcopy(MANIFEST),
        )
    )
    await session.flush()

    def _make_conn(name: str, *, integration: str = "signin", token: str = "tok_secret_123"):
        conn = PluginConnection(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            integration=integration,
            name=name,
            status="active",
            config={"client": "c1"},
            secrets=vault.seal({"access_token": token}),
            state={"cursor": f"cur-{name}"},
            sync_minutes=30,
            failures=0,
            created_by=user_id,
        )
        session.add(conn)
        return conn

    c_delete = _make_conn("del-one", token="tok_secret_one")
    c_lookup = _make_conn("del-lookup", token="tok_secret_lookup")
    c_skipped = _make_conn("del-skipped", token="tok_secret_skipped")
    c_unconfirmed = _make_conn("del-unconfirmed", token="tok_secret_429_value")
    c_error = _make_conn("del-error", token="tok_secret_boom_value")
    c_broken = _make_conn("del-broken")
    c_broken.secrets = "not-valid-sealed-data"
    c_rollback = _make_conn("del-rollback")
    c_busy = _make_conn("del-busy", token="tok_secret_busy")
    c_commit_fail = _make_conn("del-commit-fail", token="tok_secret_commit_fail")
    c_all = _make_conn("del-all", token="tok_secret_all")
    c_follow = _make_conn("del-follow", integration="keys", token="tok_secret_follow")
    await session.commit()

    monkeypatch.setattr(runner, "configured", lambda: True)
    seen: list[tuple[str, str, dict[str, Any], str, str]] = []
    conn_by_token = {
        "tok_secret_one": c_delete,
        "tok_secret_lookup": c_lookup,
        "tok_secret_skipped": c_skipped,
        "tok_secret_429_value": c_unconfirmed,
        "tok_secret_boom_value": c_error,
        "tok_secret_busy": c_busy,
        "tok_secret_commit_fail": c_commit_fail,
        "tok_secret_all": c_all,
        "tok_secret_follow": c_follow,
    }

    class RecordingRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(
            self,
            plugin_id,
            method,
            params,
            *,
            secrets,
            config,
            securo,
            commit,
            timeout=None,
        ):
            assert timeout == connections._DISCONNECT_TIMEOUT
            tok = secrets["access_token"]
            conn = conn_by_token[tok]
            # Local removal MUST already be committed before remote disconnect runs.
            assert await session.get(PluginConnection, conn.id, populate_existing=True) is None
            seen.append((conn.name, method, dict(params), commit, tok))
            if conn.name == "del-lookup":
                raise runner.PluginCallFailed("LookupError", "the plugin has no method 'disconnect'")
            if conn.name == "del-skipped":
                return {"removed": False, "skipped": True}
            if conn.name == "del-unconfirmed":
                return {"removed": False}
            if conn.name == "del-error":
                raise runner.PluginCallFailed("RuntimeError", f"provider failed for {tok}")
            return {"removed": True}

    monkeypatch.setattr(runner, "RunnerClient", RecordingRunnerClient)

    caplog.set_level(logging.WARNING, logger="app.plugins.connections")
    # 1. Standard `delete` commits first, then runs `disconnect`.
    await connections.delete(session, c_delete)
    assert caplog.records == []
    # 2. Missing `disconnect` method (`LookupError`) is silently ignored (no warning).
    await connections.delete(session, c_lookup)
    assert caplog.records == []
    # 3. Connection without an Item (`skipped: True`) stays quiet (no warning).
    await connections.delete(session, c_skipped)
    assert caplog.records == []
    # 4. Unconfirmed `{"removed": False}` logs a warning without leaking credentials.
    await connections.delete(session, c_unconfirmed)
    assert len(caplog.records) == 1
    assert "did not confirm remote removal" in caplog.records[-1].getMessage()
    assert "tok_secret_429_value" not in caplog.records[-1].getMessage()
    # 5. Runtime error in `disconnect` logs with secret masked and keeps local deletion.
    await connections.delete(session, c_error)
    assert len(caplog.records) == 2
    assert "tok_secret_boom_value" not in caplog.records[-1].getMessage()
    # 6. Unreadable/broken secrets and `notify_plugin=False` rollback skip the hook.
    await connections.delete(session, c_broken)
    await connections.delete(session, c_rollback, notify_plugin=False)

    # 7. Concurrent `plugin-sync:{id}` lock blocks `delete` with ConnectionBusy, and
    #    after lock release `delete` re-reads updated credentials stored under the lock.
    c_busy_id = c_busy.id
    sync_locks.add(f"plugin-sync:{c_busy_id}")
    with pytest.raises(connections.ConnectionBusy):
        await connections.delete(session, c_busy)
    assert await session.get(PluginConnection, c_busy_id) is not None
    # Simulate `finish_oauth` replacing credentials while holding the lock,
    # updating the database without synchronizing `c_busy` so `delete` must
    # refresh the row under the lock rather than reading the stale ORM object.
    from sqlalchemy import update as sa_update

    sealed_new = vault.seal({"access_token": "tok_secret_busy_new"})
    await session.execute(
        sa_update(PluginConnection)
        .where(PluginConnection.id == c_busy_id)
        .values(secrets=sealed_new)
        .execution_options(synchronize_session=False)
    )
    conn_by_token["tok_secret_busy_new"] = c_busy
    await session.commit()
    assert vault.unseal(c_busy.secrets)["access_token"] == "tok_secret_busy"
    sync_locks.discard(f"plugin-sync:{c_busy_id}")
    await connections.delete(session, c_busy)
    assert await session.get(PluginConnection, c_busy_id) is None

    # 8. If `session.commit()` fails, `disconnect` MUST NOT run (keeps remote Item valid).
    c_commit_fail_id = c_commit_fail.id
    real_commit = session.commit

    async def fail_commit():
        raise RuntimeError("db commit failed")

    monkeypatch.setattr(session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="db commit failed"):
        await connections.delete(session, c_commit_fail)
    monkeypatch.setattr(session, "commit", real_commit)
    await session.rollback()
    still_there = await session.get(PluginConnection, c_commit_fail_id)
    assert still_there is not None
    assert all(entry[0] != "del-commit-fail" for entry in seen)
    # Clean up `c_commit_fail` without invoking hook so `delete_all` only sees `c_all`.
    await connections.delete(session, still_there, notify_plugin=False)

    # 9. `follow_manifest` captures `previous_commit` and defers `disconnect` until caller commits.
    trimmed_manifest = copy.deepcopy(MANIFEST)
    trimmed_manifest["contributes"]["integrations"] = [
        i for i in trimmed_manifest["contributes"]["integrations"] if i["key"] != "keys"
    ]
    pending_follow: list[connections.DisconnectTarget] = []
    await connections.follow_manifest(
        session,
        workspace_id,
        parse_manifest(trimmed_manifest),
        lang="en",
        previous_commit=V1,
        pending_disconnects=pending_follow,
    )
    assert all(entry[0] != "del-follow" for entry in seen)
    await session.commit()
    await connections.notify_disconnect_targets(pending_follow)
    assert await session.get(PluginConnection, c_follow.id) is None

    # 10. `delete_all` captures targets and defers `disconnect` until caller commits.
    pending_all: list[connections.DisconnectTarget] = []
    removed_count = await connections.delete_all(
        session, workspace_id, PLUGIN, commit=V1, pending_disconnects=pending_all
    )
    assert removed_count == 1
    assert all(entry[0] != "del-all" for entry in seen)
    await session.commit()
    await connections.notify_disconnect_targets(pending_all)
    assert await session.get(PluginConnection, c_all.id) is None

    assert seen == [
        ("del-one", "disconnect", {"state": {"cursor": "cur-del-one"}}, V1, "tok_secret_one"),
        ("del-lookup", "disconnect", {"state": {"cursor": "cur-del-lookup"}}, V1, "tok_secret_lookup"),
        ("del-skipped", "disconnect", {"state": {"cursor": "cur-del-skipped"}}, V1, "tok_secret_skipped"),
        ("del-unconfirmed", "disconnect", {"state": {"cursor": "cur-del-unconfirmed"}}, V1, "tok_secret_429_value"),
        ("del-error", "disconnect", {"state": {"cursor": "cur-del-error"}}, V1, "tok_secret_boom_value"),
        ("del-busy", "disconnect", {"state": {"cursor": "cur-del-busy"}}, V1, "tok_secret_busy_new"),
        ("del-follow", "disconnect", {"state": {"cursor": "cur-del-follow"}}, V1, "tok_secret_follow"),
        ("del-all", "disconnect", {"state": {"cursor": "cur-del-all"}}, V1, "tok_secret_all"),
    ]


@pytest.mark.asyncio
async def test_create_with_oauth_rollback_skips_disconnect_hook(
    session: AsyncSession, ids, states, sync_locks, monkeypatch
):
    """When `start_oauth` fails during `create_with_oauth`, rolling back the
    brand-new connection must NOT invoke the plugin's `disconnect` hook even
    when the integration has a plugin-visible secret."""
    workspace_id, user_id = ids
    manifest = copy.deepcopy(MANIFEST)
    for integration in manifest["contributes"]["integrations"]:
        if integration["key"] == "signin":
            integration["fields"].append(
                {"key": "client_secret", "label": "Client Secret", "secret": True}
            )
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=manifest["name"],
            version=manifest["version"],
            commit=V1,
            manifest=manifest,
        )
    )
    await session.commit()

    monkeypatch.setattr(runner, "configured", lambda: True)
    methods: list[str] = []

    class TrackingRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, _plugin_id, method, _params, **_kwargs):
            methods.append(method)
            if method == "oauth_url":
                raise runner.PluginCallFailed("RuntimeError", "hosted link failed")
            raise AssertionError(f"unexpected call to {method}")

    monkeypatch.setattr(runner, "RunnerClient", TrackingRunnerClient)

    with pytest.raises(runner.PluginCallFailed, match="hosted link failed"):
        await connections.create_with_oauth(
            session,
            workspace_id=workspace_id,
            user_id=user_id,
            can_write=True,
            plugin_id=PLUGIN,
            integration_key="signin",
            name="FailedOAuth",
            values={"client": "c1", "client_secret": "shh-secret"},
            lang="en",
        )

    assert methods == ["oauth_url"]
    assert await session.scalar(select(PluginConnection.id)) is None
    assert states == {}


@pytest.mark.asyncio
async def test_disconnect_hook_never_reinstalls_from_catalog_on_runner_404(
    session: AsyncSession, ids, monkeypatch
):
    """Post-commit disconnect must invoke the runner's `disconnect` method and
    never contact the catalog when the runner returns 404."""
    workspace_id, user_id = ids
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=MANIFEST["name"],
            version=MANIFEST["version"],
            commit=V1,
            manifest=copy.deepcopy(MANIFEST),
        )
    )
    conn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="signin",
        name="OfflineDelete",
        status="active",
        config={"client": "c1"},
        secrets=vault.seal({"access_token": "tok_offline"}),
        state={},
        sync_minutes=30,
        failures=0,
        created_by=user_id,
    )
    session.add(conn)
    await session.commit()

    monkeypatch.setattr(runner, "configured", lambda: True)
    reinstall_called = False
    runner_calls: list[tuple[str, str, str | None]] = []

    async def fail_reinstall(_record):
        nonlocal reinstall_called
        reinstall_called = True
        return True

    class MissingRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, plugin_id, method, _params, *, commit=None, **_kwargs):
            runner_calls.append((plugin_id, method, commit))
            raise runner.RunnerRefused("not installed", status=404)

    monkeypatch.setattr(connections, "_reinstall", fail_reinstall)
    monkeypatch.setattr(runner, "RunnerClient", MissingRunnerClient)

    await connections.delete(session, conn)
    assert runner_calls == [(PLUGIN, "disconnect", V1)]
    assert reinstall_called is False
    assert await session.get(PluginConnection, conn.id) is None


@pytest.mark.asyncio
async def test_service_update_retires_integration_with_previous_commit_after_commit(
    session: AsyncSession, ids, catalog, monkeypatch
):
    """Updating a plugin to V2 that drops an integration must run `disconnect`
    using V1 AFTER `session.commit()` and BEFORE `_release_code(..., V1)`."""
    workspace_id, user_id = ids
    monkeypatch.setattr(runner, "configured", lambda: True)
    events: list[tuple[str, str | None]] = []

    async def fake_install(_entry, _manifest):
        return True

    async def fake_release(_session, _plugin_id, commit):
        events.append(("release", commit))

    class TrackingRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, _plugin_id, method, _params, *, commit=None, **_kwargs):
            # V1 record must already be updated to V2 in the DB (post-commit)
            # AND V1 must not have been released from the runner yet.
            rec = (await service.installed_plugins(session, workspace_id)).get(PLUGIN)
            assert rec is not None and rec.commit == V2
            events.append((method, commit))
            return {"removed": True}

    async def fake_reachable():
        return True

    monkeypatch.setattr(runner, "reachable", fake_reachable)
    monkeypatch.setattr(service, "_install_code", fake_install)
    monkeypatch.setattr(service, "_release_code", fake_release)
    monkeypatch.setattr(runner, "RunnerClient", TrackingRunnerClient)

    install_plan = await service.plan(session, workspace_id, PLUGIN, "install", lang="en")
    await service.apply(
        session,
        workspace_id,
        user_id,
        PLUGIN,
        "install",
        commit=install_plan.commit,
        token=install_plan.sync.token,
        lang="en",
        is_owner=True,
    )
    conn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="keys",
        name="RetiredKeys",
        status="active",
        config={},
        secrets=vault.seal({"api_key": "old-key-v1"}),
        state={"cursor": "v1-cur"},
        sync_minutes=60,
        failures=0,
        created_by=user_id,
    )
    conn_id = conn.id
    session.add(conn)
    await session.commit()

    real_commit = session.commit

    async def tracked_commit():
        events.append(("commit", None))
        return await real_commit()

    monkeypatch.setattr(session, "commit", tracked_commit)

    # Publish V2 dropping the `keys` integration.
    def _drop_keys(manifest: dict[str, Any]) -> None:
        manifest["version"] = "2.0.0"
        manifest["contributes"]["integrations"] = [
            i for i in manifest["contributes"]["integrations"] if i["key"] != "keys"
        ]

    catalog.publish(V2, _drop_keys)
    update_plan = await service.plan(session, workspace_id, PLUGIN, "update", lang="en")
    await service.apply(
        session,
        workspace_id,
        user_id,
        PLUGIN,
        "update",
        commit=update_plan.commit,
        token=update_plan.sync.token,
        lang="en",
        is_owner=True,
    )
    # DB-backed disconnect hold renewal/release may issue follow-up commits;
    # verify the apply commit lands first, followed by V1 disconnect, then V1 release.
    assert events[0] == ("commit", None)
    assert [e for e in events if e[0] != "commit"] == [("disconnect", V1), ("release", V1)]
    assert await session.get(PluginConnection, conn_id) is None


@pytest.mark.asyncio
async def test_finish_oauth_retires_previous_item_only_after_commit(
    session: AsyncSession, ids, states, sync_locks, monkeypatch
):
    """When `oauth_exchange` returns `retire_previous=True`, `finish_oauth`
    must keep the previous token usable if `session.commit()` fails, and call
    `disconnect` with the previous token only after commit succeeds."""
    workspace_id, user_id = ids
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=MANIFEST["name"],
            version=MANIFEST["version"],
            commit=V1,
            manifest=copy.deepcopy(MANIFEST),
        )
    )
    conn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="signin",
        name="ReplaceItem",
        status="active",
        config={"client": "c1"},
        secrets=vault.seal({"access_token": "tok_A"}),
        state={"transactions_cursor": "cur_A"},
        sync_minutes=30,
        failures=0,
        created_by=user_id,
    )
    conn_id = conn.id
    session.add(conn)
    await session.commit()

    monkeypatch.setattr(runner, "configured", lambda: True)
    disconnect_calls: list[tuple[str, dict[str, Any]]] = []

    class FakeRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, _plugin_id, method, params, *, secrets, **_kwargs):
            if method == "oauth_exchange":
                return {
                    "secrets": {"access_token": "tok_B"},
                    "state": {},
                    "retire_previous": True,
                }
            if method == "disconnect":
                # Only the access that isn't stored is ever ended.
                stored = await session.get(PluginConnection, conn_id, populate_existing=True)
                assert stored is not None
                assert vault.unseal(stored.secrets)["access_token"] != secrets["access_token"]
                disconnect_calls.append((secrets["access_token"], dict(params["state"])))
                return {"removed": True}
            raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(runner, "RunnerClient", FakeRunnerClient)

    # 1. If commit fails, tok_A stays stored and only the unsaved tok_B is ended.
    state_fail = await oauth_state.store_state(
        {
            "kind": "plugin",
            "connection_id": str(conn_id),
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
        }
    )
    real_commit = session.commit

    async def boom_commit():
        raise RuntimeError("commit failed")

    monkeypatch.setattr(session, "commit", boom_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await connections.finish_oauth(
            session, workspace_id=workspace_id, user_id=user_id, code="c1", state=state_fail
        )
    monkeypatch.setattr(session, "commit", real_commit)
    await session.rollback()
    assert disconnect_calls == [("tok_B", {})]
    disconnect_calls.clear()
    reloaded = await session.get(PluginConnection, conn_id, populate_existing=True)
    assert reloaded is not None
    assert vault.unseal(reloaded.secrets)["access_token"] == "tok_A"

    # 2. When commit succeeds, `disconnect` runs post-commit with tok_A and old state.
    state_ok = await oauth_state.store_state(
        {
            "kind": "plugin",
            "connection_id": str(conn_id),
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
        }
    )
    await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code="c2", state=state_ok
    )
    assert disconnect_calls == [("tok_A", {"transactions_cursor": "cur_A"})]
    updated = await session.get(PluginConnection, conn_id, populate_existing=True)
    assert updated is not None
    assert vault.unseal(updated.secrets)["access_token"] == "tok_B"


@pytest.mark.asyncio
async def test_update_values_preserves_prior_oauth_credentials_for_item_retirement(
    session: AsyncSession, ids, states, sync_locks, monkeypatch
):
    """Editing an OAuth connection's environment/credentials (Production ->
    Sandbox) must preserve the old Item's matching config + credentials until
    fresh sign-in retires the old Item post-commit."""
    workspace_id, user_id = ids
    manifest = copy.deepcopy(MANIFEST)
    for integration in manifest["contributes"]["integrations"]:
        if integration["key"] == "signin":
            integration["fields"] = [
                {"key": "client", "label": "Client", "required": True},
                {"key": "environment", "label": "Environment", "required": True},
                {"key": "client_secret", "label": "Secret", "secret": True, "required": True},
            ]
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=manifest["name"],
            version=manifest["version"],
            commit=V1,
            manifest=manifest,
        )
    )
    conn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="signin",
        name="Plaid Prod",
        status="active",
        config={"client": "prod-cid", "environment": "production"},
        secrets=vault.seal({"client_secret": "prod-sec", "access_token": "tok-prod-1"}),
        state={"cursor": "cur-prod"},
        created_by=user_id,
    )
    session.add(conn)
    await session.commit()
    conn_id = conn.id

    # Edit Production -> Sandbox before re-signing in.
    await connections.update_values(
        session,
        conn,
        name=None,
        values={"client": "sbx-cid", "environment": "sandbox", "client_secret": "sbx-sec"},
    )
    # A second edit on Sandbox settings before sign-in must not overwrite the Production snapshot.
    await connections.update_values(
        session,
        conn,
        name="Plaid Sandbox",
        values={"client": "sbx-cid-2"},
    )

    monkeypatch.setattr(runner, "configured", lambda: True)
    disconnect_calls: list[tuple[dict, dict]] = []

    class FakeRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, _plugin_id, method, _params, *, config=None, secrets=None, **_kwargs):
            if method == "oauth_exchange":
                assert config == {"client": "sbx-cid-2", "environment": "sandbox"}
                assert secrets is not None and secrets["client_secret"] == "sbx-sec"
                return {
                    "secrets": {"access_token": "tok-sbx-2"},
                    "state": {"cursor": ""},
                    "retire_previous": True,
                }
            if method == "disconnect":
                disconnect_calls.append((dict(config or {}), dict(secrets or {})))
                return {"removed": True}
            raise AssertionError(method)

    monkeypatch.setattr(runner, "RunnerClient", FakeRunnerClient)
    state = await oauth_state.store_state(
        {
            "kind": "plugin",
            "connection_id": str(conn_id),
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
        }
    )
    await connections.finish_oauth(
        session, workspace_id=workspace_id, user_id=user_id, code="c-sbx", state=state
    )

    assert len(disconnect_calls) == 1
    disc_cfg, disc_sec = disconnect_calls[0]
    assert disc_cfg == {"client": "prod-cid", "environment": "production"}
    assert disc_sec["client_secret"] == "prod-sec"
    assert disc_sec["access_token"] == "tok-prod-1"

    reloaded = await session.get(PluginConnection, conn_id, populate_existing=True)
    assert reloaded is not None
    unsealed = vault.unseal(reloaded.secrets)
    assert unsealed["access_token"] == "tok-sbx-2"
    assert connections._PRIOR_DISCONNECT_SNAPSHOT not in unsealed


@pytest.mark.asyncio
async def test_follow_manifest_locks_and_refreshes_retained_connection_before_rewriting_secrets(
    session: AsyncSession, ids, sync_locks
):
    """Adding the first API scope on a retained connection in `follow_manifest`
    must acquire `plugin-sync:{connection.id}` (failing with ConnectionBusy
    while locked) and reload secrets so a concurrent OAuth handshake is not
    overwritten."""
    from sqlalchemy import update

    from app.plugins.manifest import Manifest

    workspace_id, user_id = ids
    conn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        plugin_id=PLUGIN,
        integration="signin",
        name="Retained",
        status="active",
        config={"client": "c1"},
        secrets=vault.seal({"access_token": "tok-1"}),
        state={},
        created_by=user_id,
    )
    session.add(conn)
    await session.commit()

    manifest_with_scope = copy.deepcopy(MANIFEST)
    manifest_with_scope["api_scopes"] = [{"scope": "accounts:read", "purpose": "Reads accounts"}]
    parsed = Manifest.model_validate(manifest_with_scope)

    # 1. While the per-connection lock is held (e.g. authorize_url / sync in flight),
    # follow_manifest refuses with ConnectionBusy rather than clobbering secrets.
    sync_locks.add(f"plugin-sync:{conn.id}")
    with pytest.raises(connections.ConnectionBusy):
        await connections.follow_manifest(session, workspace_id, parsed, lang="en")
    sync_locks.discard(f"plugin-sync:{conn.id}")

    # 2. Once unlocked, follow_manifest issues the API token while preserving
    # any handshake secret saved right before the lock was acquired.
    await session.execute(
        update(PluginConnection)
        .where(PluginConnection.id == conn.id)
        .values(secrets=vault.seal({"access_token": "tok-1", "link_token": "lt-fresh"}))
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    # Keep the loaded `conn` stale so a missing under-lock refresh would fail this test.
    assert "link_token" not in vault.unseal(conn.secrets)

    await connections.follow_manifest(session, workspace_id, parsed, lang="en")
    await session.commit()
    reloaded = await session.get(PluginConnection, conn.id, populate_existing=True)
    assert reloaded is not None
    unsealed = vault.unseal(reloaded.secrets)
    assert unsealed["link_token"] == "lt-fresh"
    assert connections._API_TOKEN in unsealed


@pytest.mark.asyncio
async def test_rotated_sync_secrets_retire_prior_disconnect_snapshot_even_on_payload_failure(
    session: AsyncSession, ids, monkeypatch
):
    """If an OAuth form edit created `_PRIOR_DISCONNECT_SNAPSHOT`, committing
    rotated secrets during sync retires the snapshot even when payload parsing
    fails, so deleting the connection passes the rotated token to `disconnect`.
    When sync fails with `NeedsAuth` without returning replacement credentials,
    the old-environment snapshot stays active for `disconnect`."""
    from app.plugins import runner

    workspace_id, user_id = ids
    provider_manifest = copy.deepcopy(MANIFEST)
    for integration in provider_manifest["contributes"]["integrations"]:
        if integration["key"] == "signin":
            integration["provides"] = ["accounts"]
            integration["fields"] = [
                {"key": "client", "label": "Client ID", "secret": False, "required": True},
                {"key": "environment", "label": "Environment", "secret": False, "required": False},
                {"key": "client_secret", "label": "Client secret", "secret": True, "required": True},
            ]
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=provider_manifest["name"],
            version=provider_manifest["version"],
            commit=V1,
            manifest=provider_manifest,
        )
    )

    from app.models.bank_connection import BankConnection
    from app.models.plugin_connection import PluginConnectionRoutine

    def _make_conn(name: str, token: str) -> tuple[BankConnection, PluginConnection]:
        bank = BankConnection(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            user_id=user_id,
            provider=f"plugin:{PLUGIN}",
            institution_name="Ledger",
            external_id=f"ext-{name}",
            status="active",
        )
        conn = PluginConnection(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            integration="signin",
            name=name,
            status="active",
            config={"client": "prod-cid", "environment": "production"},
            secrets=vault.seal({"client_secret": "prod-sec", "access_token": token}),
            state={},
            bank_connection_id=bank.id,
            created_by=user_id,
        )
        return bank, conn

    bank_rotated, conn_rotated = _make_conn("Rotated", "tok-A")
    bank_form_secret, conn_form_secret = _make_conn("FormSecret", "tok-prod-form-rot")
    bank_aux, conn_aux = _make_conn("AuxOnly", "tok-prod-aux")
    bank_routine, conn_routine = _make_conn("Routine", "tok-prod-routine")
    bank_needs_auth, conn_needs_auth = _make_conn("AuthFail", "tok-old-env")
    routine_row = PluginConnectionRoutine(
        id=uuid.uuid4(),
        connection_id=conn_routine.id,
        routine="refresh_cache",
        every_minutes=60,
        timeout_seconds=30,
        state={},
    )
    session.add_all(
        [
            bank_rotated,
            bank_form_secret,
            bank_aux,
            bank_routine,
            bank_needs_auth,
            conn_rotated,
            conn_form_secret,
            conn_aux,
            conn_routine,
            conn_needs_auth,
            routine_row,
        ]
    )
    await session.commit()

    # Edit OAuth connections so each captures a prior disconnect snapshot.
    for target_conn in (conn_rotated, conn_form_secret):
        await connections.update_values(
            session,
            target_conn,
            name=None,
            values={"client": "prod-cid-2", "environment": "production", "client_secret": "prod-sec-2"},
        )
    for target_conn in (conn_aux, conn_routine, conn_needs_auth):
        await connections.update_values(
            session,
            target_conn,
            name=None,
            values={"client": "sbx-cid", "environment": "sandbox", "client_secret": "sbx-sec"},
        )

    monkeypatch.setattr(runner, "configured", lambda: True)
    disconnect_calls: list[tuple[dict, dict]] = []
    routine_mode = ["aux"]

    class FakeRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, _plugin_id, method, _params, *, config=None, secrets=None, **_kwargs):
            if method == "sync":
                tok = (secrets or {}).get("access_token")
                if tok == "tok-A":
                    # Declares credential rotation A -> B, then returns malformed payload data.
                    return {
                        "secrets": {"access_token": "tok-B"},
                        "credentials_rotated": True,
                        "data": {"contract": 1, "accounts": "not-a-list"},
                    }
                if tok == "tok-prod-form-rot":
                    # Succeeds with the rotated form secret without declaring token rotation.
                    assert (secrets or {}).get("client_secret") == "prod-sec-2"
                    return {"data": {"contract": 1, "accounts": []}}
                if tok == "tok-prod-aux":
                    # Succeeds while writing only an auxiliary secret without declaring rotation.
                    return {
                        "secrets": {"cache_key": "aux-1"},
                        "data": {"contract": 1, "accounts": []},
                    }
                raise runner.PluginCallFailed("NeedsAuth", "item login required")
            if method == "routine":
                if routine_mode[0] == "aux":
                    return {"secrets": {"cache_key": "aux-routine"}, "state": {"step": 1}}
                return {
                    "secrets": {"access_token": "tok-routine-rotated"},
                    "credentials_rotated": True,
                    "state": {"step": 2},
                }
            if method == "disconnect":
                cfg_d, sec_d = dict(config or {}), dict(secrets or {})
                disconnect_calls.append((cfg_d, sec_d))
                # Sandbox rejects Production tokens (returns removed=False or NeedsAuth),
                # and the revoked `prod-sec` fails for `tok-prod-form-rot`.
                if cfg_d.get("environment") == "sandbox" and sec_d.get("access_token") in (
                    "tok-prod-aux",
                    "tok-old-env",
                ):
                    if sec_d.get("access_token") == "tok-old-env":
                        raise runner.PluginCallFailed("NeedsAuth", "invalid token for sandbox")
                    return {"removed": False}
                if sec_d.get("access_token") == "tok-prod-form-rot" and sec_d.get("client_secret") == "prod-sec":
                    return {"removed": False}
                return {"removed": True}
            raise AssertionError(method)

    monkeypatch.setattr(runner, "RunnerClient", FakeRunnerClient)

    # 1. Declared credential rotation commits before malformed payload fails -> snapshot retired.
    await connections.sync(session, conn_rotated)
    reloaded_rotated = await session.get(PluginConnection, conn_rotated.id, populate_existing=True)
    assert reloaded_rotated is not None
    assert reloaded_rotated.status == "error"
    unsealed_rotated = vault.unseal(reloaded_rotated.secrets)
    assert unsealed_rotated["access_token"] == "tok-B"
    assert connections._PRIOR_DISCONNECT_SNAPSHOT not in unsealed_rotated

    await connections.delete(session, reloaded_rotated)
    assert len(disconnect_calls) == 1
    cfg1, sec1 = disconnect_calls[0]
    assert cfg1 == {"client": "prod-cid-2", "environment": "production"}
    assert sec1["access_token"] == "tok-B"
    assert sec1["client_secret"] == "prod-sec-2"

    # 2. Form secret rotation (`prod-sec` revoked -> `prod-sec-2`): disconnect tries
    #    the current edited config first, succeeds, and never sends the revoked secret.
    await connections.sync(session, conn_form_secret)
    reloaded_form = await session.get(PluginConnection, conn_form_secret.id, populate_existing=True)
    assert reloaded_form is not None
    assert reloaded_form.status == "active"

    disconnect_calls.clear()
    await connections.delete(session, reloaded_form)
    assert len(disconnect_calls) == 1
    cfg_f, sec_f = disconnect_calls[0]
    assert cfg_f == {"client": "prod-cid-2", "environment": "production"}
    assert sec_f["access_token"] == "tok-prod-form-rot"
    assert sec_f["client_secret"] == "prod-sec-2"

    # 3. Prod -> Sandbox edit + auxiliary-only sync: disconnect tries Sandbox first
    #    (removed=False), then falls back to the saved Production snapshot and succeeds.
    await connections.sync(session, conn_aux)
    reloaded_aux = await session.get(PluginConnection, conn_aux.id, populate_existing=True)
    assert reloaded_aux is not None
    assert reloaded_aux.status == "active"
    unsealed_aux = vault.unseal(reloaded_aux.secrets)
    assert unsealed_aux["cache_key"] == "aux-1"
    assert connections._PRIOR_DISCONNECT_SNAPSHOT in unsealed_aux

    disconnect_calls.clear()
    await connections.delete(session, reloaded_aux)
    assert len(disconnect_calls) == 2
    assert disconnect_calls[0][0] == {"client": "sbx-cid", "environment": "sandbox"}
    assert disconnect_calls[1][0] == {"client": "prod-cid", "environment": "production"}
    assert disconnect_calls[1][1]["access_token"] == "tok-prod-aux"
    assert disconnect_calls[1][1]["client_secret"] == "prod-sec"

    # 4. Routine auxiliary secret keeps snapshot; routine with credentials_rotated retires it.
    assert await connections.run_routine(session, conn_routine, routine_row) == "ran"
    reloaded_routine = await session.get(PluginConnection, conn_routine.id, populate_existing=True)
    assert reloaded_routine is not None
    unsealed_routine = vault.unseal(reloaded_routine.secrets)
    assert unsealed_routine["cache_key"] == "aux-routine"
    assert connections._PRIOR_DISCONNECT_SNAPSHOT in unsealed_routine

    routine_mode[0] = "rotate"
    assert await connections.run_routine(session, reloaded_routine, routine_row) == "ran"
    reloaded_routine = await session.get(PluginConnection, conn_routine.id, populate_existing=True)
    assert reloaded_routine is not None
    unsealed_routine = vault.unseal(reloaded_routine.secrets)
    assert unsealed_routine["access_token"] == "tok-routine-rotated"
    assert connections._PRIOR_DISCONNECT_SNAPSHOT not in unsealed_routine

    # 5. NeedsAuth after Prod -> Sandbox edit: disconnect tries Sandbox first
    #    (raises NeedsAuth), then falls back to the Production snapshot.
    await connections.sync(session, conn_needs_auth)
    reloaded_auth = await session.get(PluginConnection, conn_needs_auth.id, populate_existing=True)
    assert reloaded_auth is not None
    assert reloaded_auth.status == "needs_auth"
    assert connections._PRIOR_DISCONNECT_SNAPSHOT in vault.unseal(reloaded_auth.secrets)

    disconnect_calls.clear()
    await connections.delete(session, reloaded_auth)
    assert len(disconnect_calls) == 2
    assert disconnect_calls[0][0] == {"client": "sbx-cid", "environment": "sandbox"}
    assert disconnect_calls[1][0] == {"client": "prod-cid", "environment": "production"}
    assert disconnect_calls[1][1]["access_token"] == "tok-old-env"
    assert disconnect_calls[1][1]["client_secret"] == "prod-sec"


@pytest.mark.asyncio
async def test_oauth_url_callback_match_prebinding_and_validation(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, ids, states, monkeypatch
):
    """`oauth_url` may return an optional `callback_match` to pre-bind a
    per-attempt return parameter before redirecting (serialized on both
    `POST /api/plugins/connections` and `POST /api/plugins/connections/{id}/authorize`),
    while reserved names and surrounding whitespace are rejected."""
    from app.plugins import runner

    workspace_id, user_id = ids
    monkeypatch.setenv("PLUGINS_ENABLED", "true")
    session.add(
        WorkspacePlugin(
            workspace_id=workspace_id,
            plugin_id=PLUGIN,
            name=MANIFEST["name"],
            version=MANIFEST["version"],
            commit=V1,
            manifest=MANIFEST,
        )
    )
    await session.commit()
    monkeypatch.setattr(runner, "configured", lambda: True)

    reply_box: list[dict] = [
        {
            "url": "https://hosted.example/signin/1",
            "secrets": {"link_token": "lt-1"},
            "callback_match": {"param": "oauth_state_id", "value": "osid-1"},
        }
    ]

    class FakeRunnerClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, _plugin_id, method, _params, **_kwargs):
            assert method == "oauth_url"
            return reply_box[0]

    monkeypatch.setattr(runner, "RunnerClient", FakeRunnerClient)

    created = await client.post(
        "/api/plugins/connections",
        headers=auth_headers,
        json={"plugin_id": PLUGIN, "integration": "signin", "name": "Hosted", "values": {"client": "cid-1"}},
    )
    assert created.status_code == 201
    created_body = created.json()
    assert created_body["authorize_url"] == "https://hosted.example/signin/1"
    assert created_body["oauth_state"]
    assert created_body["oauth_callback_match"] == {"param": "oauth_state_id", "value": "osid-1"}

    # Re-authorizing returns the updated pre-bound callback_match via HTTP too.
    reply_box[0] = {
        "url": "https://hosted.example/signin/2",
        "callback_match": {"param": "oauth_state_id", "value": "osid-2"},
    }
    conn_id = created_body["connection"]["id"]
    reauth = await client.post(
        f"/api/plugins/connections/{conn_id}/authorize",
        headers=auth_headers,
    )
    assert reauth.status_code == 200
    reauth_body = reauth.json()
    assert reauth_body["oauth_state"]
    assert reauth_body["oauth_callback_match"] == {"param": "oauth_state_id", "value": "osid-2"}

    conn = await session.get(PluginConnection, uuid.UUID(conn_id), populate_existing=True)
    assert conn is not None

    # Malformed matchers (reserved names, surrounding whitespace, extra keys, empty) are rejected.
    for bad in (
        {"param": "state", "value": "x"},
        {"param": "code", "value": "x"},
        {"param": "error", "value": "access_denied"},
        {"param": "error_description", "value": "cancelled"},
        {"param": "__proto__", "value": "x"},
        {"param": "constructor", "value": "x"},
        {"param": "prototype", "value": "x"},
        {"param": " oauth_state_id", "value": "osid-1"},
        {"param": "oauth_state_id", "value": " osid-1"},
        {"param": "oauth_state_id", "value": "osid-1 "},
        {"param": "oauth_state_id", "value": "x", "extra": "y"},
        {"param": "oauth_state_id", "value": "   "},
        "not-a-dict",
    ):
        reply_box[0] = {"url": "https://hosted.example/signin/bad", "callback_match": bad}
        with pytest.raises(connections.PluginConnectionError, match="callback matcher"):
            await connections.start_oauth_flow(session, conn, user_id=user_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [RuntimeError("database went away"), asyncio.CancelledError()])
async def test_a_sign_in_that_is_not_saved_ends_the_new_access(
    session: AsyncSession, ids, catalog, plugin_runner, states, monkeypatch, interruption
):
    """A failed or cancelled callback leaves the new access unsaved; it is
    handed to the plugin to end, and the interruption still propagates."""
    workspace_id, user_id = ids
    await _apply(session, workspace_id, user_id)
    _connection, link = await _connect(session, workspace_id, user_id, "signin", client="abc")
    assert link is not None
    state = link.split("state=")[1].split("&")[0]

    async def interrupted(*_args, **_kwargs):
        raise interruption

    ended: list = []

    async def record(targets):
        ended.extend(targets)

    monkeypatch.setattr(connections, "_commit_and_notify", interrupted)
    monkeypatch.setattr(connections, "notify_disconnect_targets", record)
    with pytest.raises(type(interruption)):
        await connections.finish_oauth(session, workspace_id=workspace_id, user_id=user_id, code="c0de", state=state)
    assert len(ended) == 1
