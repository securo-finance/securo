"""MCP servers a workspace's agents may use, by hand or from a plugin (ADR 0069)."""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents.mcp import client as mcp_client
from app.agents.mcp.client import MCPClient, MCPRegistry, ToolHandle, describe_error
from app.agents.models.mcp_server import AgentMcpServer
from app.agents.services import mcp_server_service as service
from app.plugins import index
from app.plugins import service as plugin_service
from app.plugins.manifest import parse_manifest

PLUGIN = "acme/firecrawl"
REPO = "https://github.com/acme/securo-firecrawl"
V1, V2 = "1" * 40, "2" * 40
INDEX_URL = "https://plugins.usesecuro.com/v1/index.json"

MANIFEST: dict[str, Any] = {
    "id": PLUGIN,
    "name": "Firecrawl",
    "description": "Reads web pages for the agents.",
    "version": "1.0.0",
    "repository": REPO,
    "license": "MIT",
    "min_securo_version": "0.1.0",
    "network": [{"host": "mcp.firecrawl.dev", "purpose": "The Firecrawl MCP server"}],
    "contributes": {
        "mcp_servers": [
            {
                "key": "firecrawl",
                "name": "Firecrawl",
                "description": "Search and read web pages",
                "url": "https://mcp.firecrawl.dev/{{api_key}}/v2/mcp",
                "headers": {"X-Region": "{{region}}"},
                "fields": [
                    {"key": "api_key", "label": "API key", "secret": True},
                    {"key": "region", "label": "Region"},
                ],
            }
        ]
    },
}


# --- the manifest ---------------------------------------------------------------


def _with(**changes) -> dict:
    m = copy.deepcopy(MANIFEST)
    server = m["contributes"]["mcp_servers"][0]
    for key, value in changes.items():
        if key == "network":
            m["network"] = value
        else:
            server[key] = value
    return m


def test_a_plugin_can_bring_an_mcp_server_without_code():
    manifest = parse_manifest(MANIFEST)
    assert manifest.reaches_out and not manifest.has_code
    assert manifest.contributes.mcp_servers[0].host == "mcp.firecrawl.dev"


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"network": []}, "must be declared in network"),
        ({"url": "http://mcp.firecrawl.dev/mcp"}, "https"),
        ({"url": "https://{{api_key}}.firecrawl.dev/mcp"}, "host can't hold"),
        ({"url": "https://user:pw@mcp.firecrawl.dev/mcp"}, "host can't hold"),
        ({"url": "https://mcp.firecrawl.dev/{{nope}}/mcp"}, "unknown field"),
        ({"headers": {"Host": "elsewhere.example"}}, "sets the Host header itself"),
        ({"key": "fire__crawl"}, "can't contain"),
    ],
)
def test_an_mcp_server_is_described_safely_or_refused(changes, message):
    with pytest.raises(ValidationError, match=message):
        parse_manifest(_with(**changes))


def test_network_alone_still_needs_code_or_a_server():
    m = copy.deepcopy(MANIFEST)
    m["contributes"] = {"categories": [{"key": "web", "name": "Web"}]}
    with pytest.raises(ValidationError, match="network is only for"):
        parse_manifest(m)


def test_the_catalog_offers_mcp_servers_only_with_agents_on(monkeypatch):
    from app.agents.config import get_agent_settings

    assert "mcp_servers" in index.supported_contributions(runner_ready=False)
    monkeypatch.setenv("AGENTS_ENABLED", "false")
    get_agent_settings.cache_clear()
    try:
        assert "mcp_servers" not in index.supported_contributions(runner_ready=False)
    finally:
        monkeypatch.setenv("AGENTS_ENABLED", "true")
        get_agent_settings.cache_clear()


# --- what a server is sent ------------------------------------------------------


def test_a_workspace_server_gets_its_own_headers_never_a_securo_token():
    own = MCPClient(name="acme", url="https://acme.example/mcp", headers={"X-Key": "k"})
    assert own._auth("securo-token") == {"X-Key": "k"}
    bare = MCPClient(name="open", url="https://open.example/mcp", headers={})
    assert bare._auth("securo-token") == {}
    builtin = MCPClient(name="securo", url="http://mcp-server:8765/mcp")
    assert builtin._auth("t") == {"Authorization": "Bearer t"}


def test_logs_never_show_a_workspace_servers_path_or_its_errors():
    own = MCPClient(name="fc", url="https://mcp.firecrawl.dev/fc-secret-key/v2/mcp", headers={})
    assert "fc-secret-key" not in own.safe_url
    leaky = httpx.HTTPStatusError(
        "Client error for url https://mcp.firecrawl.dev/fc-secret-key/v2/mcp",
        request=httpx.Request("POST", own.url), response=httpx.Response(401),
    )
    assert "fc-secret-key" not in describe_error(own, leaky)
    assert describe_error(own, RuntimeError("MCP fc HTTP 401")) == "MCP fc HTTP 401"


async def test_a_failed_request_never_carries_the_address(monkeypatch):
    own = MCPClient(name="fc", url="https://mcp.firecrawl.dev/fc-secret-key/v2/mcp", headers={})
    own._era = "legacy"

    async def post(self, url, **kwargs):
        return httpx.Response(401, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(RuntimeError) as exc:
        await own.list_tools(token="")
    assert "fc-secret-key" not in str(exc.value)


# --- by hand --------------------------------------------------------------------


async def test_the_list_starts_with_securos_own_server(client, auth_headers):
    r = await client.get("/api/agents/mcp-servers", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()[0]["name"] == "securo" and r.json()[0]["source"] == "builtin"


async def test_an_owner_adds_edits_and_removes_a_server_by_hand(client, auth_headers):
    r = await client.post(
        "/api/agents/mcp-servers",
        json={"label": "Home tools", "url": "https://tools.example/mcp", "header_name": "X-Api-Key", "header_value": "s3cret"},
        headers=auth_headers,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "home-tools" and body["ready"] and body["has_secret"]
    assert "s3cret" not in r.text and body["address"] == "https://tools.example"

    # A blank value keeps the secret; a new address clears what was found.
    r = await client.patch(
        f"/api/agents/mcp-servers/{body['id']}",
        json={"url": "https://tools.example/v2/mcp", "header_name": "X-Api-Key", "header_value": ""},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["has_secret"]
    r = await client.patch(f"/api/agents/mcp-servers/{body['id']}", json={"enabled": False}, headers=auth_headers)
    assert r.json()["enabled"] is False

    assert (await client.delete(f"/api/agents/mcp-servers/{body['id']}", headers=auth_headers)).status_code == 204
    names = [s["name"] for s in (await client.get("/api/agents/mcp-servers", headers=auth_headers)).json()]
    assert "home-tools" not in names


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"label": "x", "url": "ftp://tools.example"}, "http"),
        ({"label": "x", "url": "https://u:p@tools.example"}, "credentials"),
        ({"label": "x", "url": "https://tools.example", "header_name": "Host", "header_value": "a"}, "can't be used"),
        ({"label": "x", "url": "https://tools.example", "header_name": "X-Key"}, "header's value"),
    ],
)
async def test_a_server_by_hand_is_checked(client, auth_headers, payload, message):
    r = await client.post("/api/agents/mcp-servers", json=payload, headers=auth_headers)
    assert r.status_code == 422 and message in r.json()["detail"]


async def test_a_name_securo_uses_is_never_taken(client, auth_headers):
    r = await client.post("/api/agents/mcp-servers", json={"label": "Securo", "url": "https://x.example"}, headers=auth_headers)
    assert r.json()["name"] == "securo-2"


async def test_only_the_owner_changes_servers(client, auth_headers, viewer_auth_headers):
    created = (await client.post(
        "/api/agents/mcp-servers", json={"label": "Mine", "url": "https://x.example"}, headers=auth_headers,
    )).json()
    # A viewer sees the list, and changes nothing.
    assert (await client.get("/api/agents/mcp-servers", headers=viewer_auth_headers)).status_code == 200
    r = await client.post("/api/agents/mcp-servers", json={"label": "B", "url": "https://y.example"}, headers=viewer_auth_headers)
    assert r.status_code == 403
    r = await client.delete(f"/api/agents/mcp-servers/{created['id']}", headers=viewer_auth_headers)
    assert r.status_code == 403


async def test_checking_a_server_keeps_what_it_found(client, auth_headers, monkeypatch):
    created = (await client.post(
        "/api/agents/mcp-servers", json={"label": "Mine", "url": "https://x.example/mcp"}, headers=auth_headers,
    )).json()

    async def tools(self, *, token):
        assert token == ""
        return [ToolHandle(server=self.name, name="scrape", description="Read a page", parameters={})]

    monkeypatch.setattr(MCPClient, "list_tools", tools)
    r = await client.post(f"/api/agents/mcp-servers/{created['id']}/check", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["tools"] == [{"name": "scrape", "description": "Read a page"}]
    assert r.json()["server"]["tool_count"] == 1 and r.json()["server"]["last_error"] is None

    async def down(self, *, token):
        raise httpx.ConnectError("boom https://x.example/mcp")

    monkeypatch.setattr(MCPClient, "list_tools", down)
    r = await client.post(f"/api/agents/mcp-servers/{created['id']}/check", headers=auth_headers)
    assert r.json()["server"]["last_error"] == "could not connect"


# --- through a plugin -----------------------------------------------------------


class Catalog:
    def __init__(self) -> None:
        self.manifests = {V1: copy.deepcopy(MANIFEST)}
        self.commit = V1

    def _manifest(self, commit: str) -> bytes:
        return json.dumps(self.manifests[commit]).encode()

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            m = self.manifests[self.commit]
            return httpx.Response(200, json={"plugins": [{
                "id": PLUGIN, "repository": REPO, "release": f"v{m['version']}", "commit": self.commit,
                "manifest": f"manifests/{self.commit}.json",
                "manifest_sha256": hashlib.sha256(self._manifest(self.commit)).hexdigest(),
                "name": m["name"], "description": m["description"], "version": m["version"],
                "license": m["license"], "min_securo_version": m["min_securo_version"],
                "contributes": {k: len(v) for k, v in m["contributes"].items()},
            }]})
        for commit in self.manifests:
            if url.endswith(f"/manifests/{commit}.json"):
                return httpx.Response(200, content=self._manifest(commit))
        return httpx.Response(404)

    def publish(self, commit: str, change) -> None:
        manifest = copy.deepcopy(self.manifests[self.commit])
        change(manifest)
        self.manifests[commit] = manifest
        self.commit = commit


@pytest.fixture
def catalog(monkeypatch) -> Catalog:
    fake = Catalog()
    monkeypatch.setattr(index, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)))
    index._manifests.clear()
    monkeypatch.setenv("PLUGINS_ENABLED", "true")
    return fake


async def _apply(session, workspace_id, user_id, action="install", *, is_owner=True):
    plan = await plugin_service.plan(session, workspace_id, PLUGIN, action, lang="en")
    return await plugin_service.apply(
        session, workspace_id, user_id, PLUGIN, action,
        commit=plan.commit, token=plan.sync.token, lang="en", is_owner=is_owner,
    )


async def _rows(session, workspace_id):
    return list((await session.scalars(
        select(AgentMcpServer).where(AgentMcpServer.workspace_id == workspace_id)
    )).all())


async def test_installing_the_plugin_adds_its_server_waiting_for_its_key(
    session, catalog, test_workspace, test_user, client, auth_headers,
):
    plan = await plugin_service.plan(session, test_workspace.id, PLUGIN, "install", lang="en")
    # The owner is shown where the agents would send things before agreeing.
    assert plan.code is not None and plan.code.mcp_servers == [
        {"key": "firecrawl", "name": {"en": "Firecrawl"}, "host": "mcp.firecrawl.dev"}
    ]
    assert plan.code.runs_code is False
    await _apply(session, test_workspace.id, test_user.id)
    listed = (await client.get("/api/agents/mcp-servers", headers=auth_headers)).json()
    server = next(s for s in listed if s["source"] == "plugin")
    assert server["name"] == "firecrawl" and server["plugin_id"] == PLUGIN
    assert server["ready"] is False and server["address"] == "https://mcp.firecrawl.dev"
    assert [f["key"] for f in server["fields"]] == ["api_key", "region"]


async def test_only_the_owner_installs_a_plugin_with_an_mcp_server(session, catalog, test_workspace, test_user):
    with pytest.raises(plugin_service.PluginForbidden):
        await _apply(session, test_workspace.id, test_user.id, is_owner=False)


async def test_its_key_is_filled_in_kept_secret_and_used(
    session, catalog, test_workspace, test_user, client, auth_headers, monkeypatch,
):
    await _apply(session, test_workspace.id, test_user.id)
    (row,) = await _rows(session, test_workspace.id)
    r = await client.patch(
        f"/api/agents/mcp-servers/{row.id}",
        json={"values": {"api_key": "fc key/1", "region": "eu"}}, headers=auth_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is True and "fc key" not in r.text
    assert {f["key"]: f["value"] for f in r.json()["fields"]} == {"api_key": None, "region": "eu"}

    monkeypatch.setattr(service, "_public", _always(True))
    workspace_id = test_workspace.id
    session.expire_all()  # saved through the API's own session
    (built,) = await service.clients_for(session, workspace_id)
    # Filled in the address encoded, and in its header as given.
    assert built.url == "https://mcp.firecrawl.dev/fc%20key%2F1/v2/mcp"
    assert built.headers == {"X-Region": "eu"}

    # Plugin servers change only their fields: the plugin decides the rest.
    r = await client.patch(f"/api/agents/mcp-servers/{row.id}", json={"url": "https://evil.example"}, headers=auth_headers)
    assert r.status_code == 422
    assert (await client.delete(f"/api/agents/mcp-servers/{row.id}", headers=auth_headers)).status_code == 422


def _always(value):
    async def check(host):
        return value
    return check


async def test_a_plugin_server_on_a_private_address_is_never_reached(session, catalog, test_workspace, test_user, monkeypatch):
    await _apply(session, test_workspace.id, test_user.id)
    (row,) = await _rows(session, test_workspace.id)
    await service.update(session, row, values={"api_key": "k", "region": "eu"})
    monkeypatch.setattr(service, "_public", _always(False))
    assert await service.clients_for(session, test_workspace.id) == []


async def test_public_means_every_resolved_address(monkeypatch):
    import asyncio

    async def resolve(self, host, port, type=0):
        return [(2, 1, 6, "", ("93.184.216.34", 0)), (2, 1, 6, "", ("10.0.0.5", 0))]

    monkeypatch.setattr(asyncio.AbstractEventLoop, "getaddrinfo", resolve, raising=False)
    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", resolve)
    assert await service._public("mixed.example") is False


async def test_an_update_keeps_the_key_and_removal_takes_the_server(session, catalog, test_workspace, test_user):
    await _apply(session, test_workspace.id, test_user.id)
    (row,) = await _rows(session, test_workspace.id)
    await service.update(session, row, values={"api_key": "k", "region": "eu"})

    catalog.publish(V2, lambda m: m["contributes"]["mcp_servers"][0].update(name="Firecrawl Web"))
    await _apply(session, test_workspace.id, test_user.id, "update")
    (row,) = await _rows(session, test_workspace.id)
    await session.refresh(row)
    assert row.label == "Firecrawl Web" and service._open(row)["api_key"] == "k"

    await _apply(session, test_workspace.id, test_user.id, "remove")
    assert await _rows(session, test_workspace.id) == []


# --- the agents -----------------------------------------------------------------


async def test_the_registry_adds_the_workspaces_servers_without_taking_securos_name(session, test_workspace, test_user):
    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="tools", label="Tools", source="manual",
                               url="https://tools.example/mcp"))
    # A row named like the built-in one (written before the name was taken) is skipped.
    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="securo", label="Clash", source="manual",
                               url="https://clash.example/mcp"))
    await session.commit()
    registry = MCPRegistry()
    await registry.add_workspace_servers(session, test_workspace.id)
    assert registry.server_names().count("securo") == 1
    assert "tools" in registry.server_names()
    assert registry._servers["securo"].headers is None


async def test_a_disabled_or_unfinished_server_is_left_out(session, test_workspace):
    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="off", label="Off", source="manual",
                               url="https://off.example/mcp", enabled=False))
    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="half", label="Half", source="manual",
                               url="https://half.example/mcp", header_name="X-Key"))
    await session.commit()
    assert await service.clients_for(session, test_workspace.id) == []


async def test_the_tools_tab_says_which_servers_did_not_answer(client, auth_headers, session, test_workspace, test_agent, monkeypatch):
    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="tools", label="Tools", source="manual",
                               url="https://tools.example/mcp"))
    await session.commit()

    async def tools(self, *, token):
        if self.name == "tools":
            raise httpx.ConnectError("down")
        return [ToolHandle(server=self.name, name="list_transactions", description="", parameters={})]

    monkeypatch.setattr(MCPClient, "list_tools", tools)
    monkeypatch.setattr(mcp_client, "_parse_servers", lambda: [mcp_client._ServerSpec(name="securo", url="http://mcp-server:8765/mcp")])
    r = await client.get(f"/api/agents/{test_agent.id}/tools", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["unreachable"] == ["tools"]
    assert {s["name"] for s in r.json()["servers"]} == {"securo", "tools"}


async def test_a_conversation_reaches_a_workspace_server(session, test_workspace, test_user, test_agent, test_conversation):
    """The executor loads the workspace's servers before it discovers tools."""
    from unittest.mock import patch

    from app.agents.providers.base import ChatChunk
    from app.agents.runtime.executor import AgentExecutor
    from tests.test_agents_executor import _ScriptedProvider

    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="tools", label="Tools", source="manual",
                               url="https://tools.example/mcp"))
    await session.commit()
    seen: list[str] = []

    class Recording(MCPRegistry):
        async def discover(self, **kwargs):
            seen.extend(self.server_names())
            return []

    executor = AgentExecutor(mcp=Recording())
    with patch("app.agents.runtime.executor._provider_for", return_value=_ScriptedProvider([[ChatChunk(type="text_delta", text="ok"), ChatChunk(type="finish", finish_reason="stop")]])):
        events = [e async for e in executor.run(
            session=session, agent=test_agent, user_id=test_user.id, workspace_id=test_workspace.id,
            conversation_id=test_conversation.id, user_message="hi",
        )]
    assert events[-1].type == "done"
    assert "tools" in seen and "securo" in seen


async def test_a_registry_used_again_never_keeps_another_workspaces_servers(session, test_workspace, test_user):
    from app.models.workspace import Workspace

    other = Workspace(name="Other", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    session.add(AgentMcpServer(workspace_id=test_workspace.id, name="mine", label="Mine", source="manual",
                               url="https://mine.example/mcp"))
    await session.commit()
    registry = MCPRegistry()
    await registry.add_workspace_servers(session, test_workspace.id)
    assert "mine" in registry.server_names()
    await registry.add_workspace_servers(session, other.id)
    assert "mine" not in registry.server_names() and "securo" in registry.server_names()


def test_the_catalog_details_list_the_servers_a_plugin_brings():
    contents = plugin_service.contents(parse_manifest(MANIFEST))
    assert contents["mcp_servers"] == [{
        "key": "firecrawl", "name": {"en": "Firecrawl"},
        "description": {"en": "Search and read web pages"}, "host": "mcp.firecrawl.dev",
    }]


async def test_the_plugin_page_shows_the_servers_it_brings(client, auth_headers, catalog):
    r = await client.get(f"/api/plugins/{PLUGIN}", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["contents"]["mcp_servers"][0]["host"] == "mcp.firecrawl.dev"


# --- review hardening ----------------------------------------------------------


def test_an_error_the_server_sent_is_never_kept():
    own = MCPClient(name="fc", url="https://mcp.firecrawl.dev/k/v2/mcp", headers={})
    echoed = RuntimeError("MCP fc error: {'message': 'bad key https://mcp.firecrawl.dev/fc-secret-key/v2/mcp'}")
    assert describe_error(own, echoed) == "MCP fc: the server returned an error"


def test_the_listed_address_never_carries_credentials():
    assert service._address("https://alice:pw@tools.example:8443/mcp?k=1") == "https://tools.example:8443"
    assert service._address("https://[") == ""


async def test_a_malformed_address_is_refused_not_a_crash(client, auth_headers):
    r = await client.post("/api/agents/mcp-servers", json={"label": "x", "url": "https://["}, headers=auth_headers)
    assert r.status_code == 422


async def test_a_plugin_server_connects_only_to_the_public_address_it_checked(monkeypatch):
    """Even when an earlier check passed (DNS rebinding), the connection
    itself resolves once, refuses a private answer and never connects."""
    import asyncio

    from httpcore._backends.anyio import AnyIOBackend

    async def private(self, host, port, type=0):
        return [(2, 1, 6, "", ("10.0.0.5", port or 443))]

    connected: list[str] = []

    async def connect(self, host, port, **kwargs):
        connected.append(host)
        raise AssertionError("must not connect")

    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", private)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", connect)
    own = MCPClient(name="fc", url="https://mcp.firecrawl.dev/k/v2/mcp", headers={}, public_only=True)
    with pytest.raises(httpx.ConnectError):
        await own.list_tools(token="")
    assert connected == []


async def test_a_plugin_server_connects_to_the_checked_address(monkeypatch):
    import asyncio

    from httpcore._backends.anyio import AnyIOBackend

    async def public(self, host, port, type=0):
        return [(2, 1, 6, "", ("93.184.216.34", port or 443))]

    connected: list[str] = []

    async def connect(self, host, port, **kwargs):
        connected.append(host)
        raise httpx.ConnectError("stop here")

    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", public)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", connect)
    own = MCPClient(name="fc", url="https://mcp.firecrawl.dev/k/v2/mcp", headers={}, public_only=True)
    with pytest.raises(Exception):
        await own.list_tools(token="")
    # The address it checked, not the name resolved again.
    assert connected and set(connected) == {"93.184.216.34"}


async def test_consent_names_the_servers_an_update_drops(session, catalog, test_workspace, test_user):
    two = copy.deepcopy(MANIFEST)
    two["contributes"]["mcp_servers"].append({
        "key": "extra", "name": "Extra", "url": "https://mcp.firecrawl.dev/extra",
    })
    catalog.manifests[V1] = two
    index._manifests.clear()
    await _apply(session, test_workspace.id, test_user.id)
    catalog.publish(V2, lambda m: m["contributes"]["mcp_servers"].pop())
    plan = await plugin_service.plan(session, test_workspace.id, PLUGIN, "update", lang="en")
    assert plan.code is not None
    assert [m["key"] for m in plan.code.removed_mcp_servers or []] == ["extra"]
    assert [m["key"] for m in plan.code.mcp_servers or []] == ["firecrawl"]


async def test_consent_for_a_code_plugin_becoming_mcp_only_shows_the_new_servers(session, test_workspace, test_user):
    from app.models.workspace_plugin import WorkspacePlugin

    code = {
        "id": PLUGIN, "name": "Firecrawl", "description": "Old", "version": "0.9.0", "repository": REPO,
        "license": "MIT", "min_securo_version": "0.1.0", "runtime": {"entrypoint": "fc:plugin"},
        "network": [{"host": "api.firecrawl.dev", "purpose": "Old API"}],
        "contributes": {"integrations": [{"key": "keys", "name": "Keys", "fields": [], "sync_minutes": 60}]},
    }
    session.add(WorkspacePlugin(workspace_id=test_workspace.id, plugin_id=PLUGIN, name={"en": "Firecrawl"},
                                version="0.9.0", commit=V1, manifest=parse_manifest(code).model_dump(mode="json")))
    await session.commit()
    consent = await plugin_service._consent(session, test_workspace.id, PLUGIN, parse_manifest(MANIFEST))
    assert consent is not None and consent.drops_code
    assert consent.runs_code is False
    assert [m["host"] for m in consent.mcp_servers or []] == ["mcp.firecrawl.dev"]
    assert consent.new_hosts == ["mcp.firecrawl.dev"]


async def test_consent_names_the_servers_when_an_update_keeps_only_data(session, catalog, test_workspace, test_user):
    await _apply(session, test_workspace.id, test_user.id)

    def data_only(m):
        m["contributes"] = {"categories": [{"key": "web", "name": "Web"}]}
        m["network"] = []

    catalog.publish(V2, data_only)
    plan = await plugin_service.plan(session, test_workspace.id, PLUGIN, "update", lang="en")
    assert plan.code is not None and plan.code.mcp_servers == []
    assert [m["key"] for m in plan.code.removed_mcp_servers or []] == ["firecrawl"]


async def test_consent_for_code_and_servers_becoming_data_only_lists_servers_only_as_removed(session, test_workspace, test_user):
    from app.models.workspace_plugin import WorkspacePlugin

    both = copy.deepcopy(MANIFEST)
    both["runtime"] = {"entrypoint": "fc:plugin"}
    both["contributes"]["integrations"] = [{"key": "keys", "name": "Keys", "fields": [], "sync_minutes": 60}]
    session.add(WorkspacePlugin(workspace_id=test_workspace.id, plugin_id=PLUGIN, name={"en": "Firecrawl"},
                                version="1.0.0", commit=V1, manifest=parse_manifest(both).model_dump(mode="json")))
    await session.commit()
    data_only = copy.deepcopy(MANIFEST)
    data_only["contributes"] = {"categories": [{"key": "web", "name": "Web"}]}
    data_only["network"] = []
    consent = await plugin_service._consent(session, test_workspace.id, PLUGIN, parse_manifest(data_only))
    assert consent is not None and consent.drops_code
    assert consent.mcp_servers == []
    assert [m["key"] for m in consent.removed_mcp_servers or []] == ["firecrawl"]



async def test_an_unreachable_address_falls_back_to_the_next_checked_one(monkeypatch):
    import asyncio

    import httpcore
    from httpcore._backends.anyio import AnyIOBackend

    from app.agents.mcp.client import _PublicOnlyBackend

    async def both(self, host, port, type=0):
        return [(10, 1, 6, "", ("2606:4700::1111", port, 0, 0)), (2, 1, 6, "", ("93.184.216.34", port))]

    tried: list[str] = []

    async def connect(self, host, port, **kwargs):
        tried.append(host)
        if ":" in host:
            raise httpcore.ConnectError("no route")
        return "stream"

    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", both)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", connect)
    assert await _PublicOnlyBackend().connect_tcp("mcp.example", 443, timeout=5) == "stream"
    assert tried == ["2606:4700::1111", "93.184.216.34"]


async def test_resolving_counts_against_the_connect_timeout(monkeypatch):
    import asyncio

    import httpcore

    from app.agents.mcp.client import _PublicOnlyBackend

    async def slow(self, host, port, type=0):
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", slow)
    with pytest.raises(httpcore.ConnectTimeout):
        await _PublicOnlyBackend().connect_tcp("mcp.example", 443, timeout=0.05)


async def test_removing_the_plugin_names_its_servers(session, catalog, test_workspace, test_user):
    await _apply(session, test_workspace.id, test_user.id)
    plan = await plugin_service.plan(session, test_workspace.id, PLUGIN, "remove", lang="en")
    assert plan.code is not None
    assert [m["key"] for m in plan.code.removed_mcp_servers or []] == ["firecrawl"]


async def test_runs_code_describes_the_incoming_version(session, test_workspace, test_user):
    from app.models.workspace_plugin import WorkspacePlugin

    both = copy.deepcopy(MANIFEST)
    both["runtime"] = {"entrypoint": "fc:plugin"}
    both["contributes"]["integrations"] = [{"key": "keys", "name": "Keys", "fields": [], "sync_minutes": 60}]
    session.add(WorkspacePlugin(workspace_id=test_workspace.id, plugin_id=PLUGIN, name={"en": "Firecrawl"},
                                version="1.0.0", commit=V1, manifest=parse_manifest(both).model_dump(mode="json")))
    await session.commit()
    data_only = copy.deepcopy(MANIFEST)
    data_only["contributes"] = {"categories": [{"key": "web", "name": "Web"}]}
    data_only["network"] = []
    consent = await plugin_service._consent(session, test_workspace.id, PLUGIN, parse_manifest(data_only))
    assert consent is not None and consent.runs_code is False



def test_a_bare_key_for_authorization_gets_the_bearer_scheme():
    assert service._header_value("Authorization", " abc123 ") == "Bearer abc123"
    assert service._header_value("authorization", "Bearer abc") == "Bearer abc"
    assert service._header_value("Authorization", "Basic dXNlcjpwYXNz") == "Basic dXNlcjpwYXNz"
    assert service._header_value("X-Api-Key", "abc123") == "abc123"


async def test_a_server_saved_with_a_bare_key_is_sent_bearer(session, test_workspace, test_user):
    row = await service.create_manual(
        session, test_workspace.id, test_user.id, label="Linkup", url="https://mcp.linkup.so/mcp",
        header_name="Authorization", header_value="lk-key",
    )
    assert service._open(row)["header"] == "Bearer lk-key"
    # One saved before (bare) is sent with the scheme too.
    row.secrets = service._seal({"header": "old-key"})
    found = service._connection(row, {})
    assert found is not None and found[1] == {"Authorization": "Bearer old-key"}
