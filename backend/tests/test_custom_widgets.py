"""Widgets a plugin draws with a script of its own (ADR 0114): the manifest, the scripts it ships and the `custom` block.

The plugin is the example in `examples/plugins/savings-time`, installed on
the real runner, so the example stays in step with the contract too.
"""
from __future__ import annotations

import copy
import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugin_script import PluginScript
from app.plugins import package_files, scripts, service
from app.plugins.manifest import parse_manifest
from app.plugins.report_view import MAX_CUSTOM, MAX_CUSTOM_DATA, CustomBlock, InvalidView, parse_view
from app.services import plugin_report_service
from tests import test_code_plugins as code_plugins
from tests import test_provider_plugins as provider_plugins
from tests.test_code_plugins import PLUGIN, REPO, V1, V2, _apply
from tests.test_plugin_logos import _package

catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
ids = code_plugins.ids

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "plugins" / "savings-time"
SCRIPT = (EXAMPLE / "widget.js").read_bytes()
SHA256 = hashlib.sha256(SCRIPT).hexdigest()
PERIOD = {"start_date": "2026-01-01", "end_date": "2026-01-31"}


def _manifest(**changes: Any) -> dict[str, Any]:
    # The fake catalog serves one plugin id, to a Securo of any version.
    return {
        **json.loads((EXAMPLE / "securo-plugin.json").read_text()),
        "id": PLUGIN, "repository": REPO, "min_securo_version": "0.1.0", **changes,
    }


def _archive(**files: bytes | None) -> bytes:
    """The example folder as a release archive, with files added, replaced or (None) left out."""
    contents: dict[str, bytes | None] = {path.name: path.read_bytes() for path in EXAMPLE.iterdir() if path.is_file()} | files
    return _package({name: data for name, data in contents.items() if data is not None})


@pytest.fixture
def example(catalog, plugin_runner):
    catalog.manifests[V1], catalog.archives[V1] = _manifest(), _archive()
    return catalog


@pytest.fixture
async def installed(client: AsyncClient, auth_headers: dict, example):
    await _install(client, auth_headers)
    return example


async def _install(client: AsyncClient, headers: dict, action: str = "install") -> dict:
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": action}, headers=headers)).json()
    done = await client.post(
        f"/api/plugins/{PLUGIN}/apply", headers=headers,
        json={"action": action, "commit": plan["commit"], "token": plan["token"]},
    )
    assert done.status_code == 200, done.text
    return plan


async def _kept(session: AsyncSession) -> list[tuple[str, str]]:
    return [(s.commit, s.key) for s in (await session.scalars(select(PluginScript))).all()]


# --- The manifest ----------------------------------------------------------------


def test_the_example_declares_its_script():
    manifest = parse_manifest(json.loads((EXAMPLE / "securo-plugin.json").read_text()))
    assert manifest.view_scripts["calculator"].model_dump() == {"path": "widget.js", "libraries": ["securo-ui@1"]}
    assert not manifest.network and not manifest.api_scopes


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ({"path": "widget.ts"}, "path"),
        ({"path": "https://cdn.example/widget.js"}, "path"),
        ({"path": "../widget.js"}, "inside the package"),
        ({"libraries": ["securo-ui@2"]}, "unknown library: securo-ui@2"),
        ({"libraries": []}, "libraries"),
        ({"integrity": "x"}, "Extra inputs"),
    ],
)
def test_a_script_is_a_file_of_the_package_with_a_library_securo_ships(script, message):
    entry = {"path": "widget.js", "libraries": ["securo-ui@1"], **script}
    with pytest.raises(ValidationError, match=message):
        parse_manifest(_manifest(view_scripts={"calculator": entry}))


def test_only_a_plugin_with_scripts_is_kept_with_the_field():
    """An older Securo refuses a kept manifest with `view_scripts`: going back to one must not cost every other plugin."""
    assert "view_scripts" in parse_manifest(_manifest()).model_dump(mode="json")
    assert "view_scripts" not in parse_manifest(provider_plugins._provider_manifest()).model_dump(mode="json")


def test_scripts_belong_to_a_view_the_plugin_computes():
    manifest = copy.deepcopy(code_plugins.MANIFEST)
    manifest["view_scripts"] = _manifest()["view_scripts"]
    with pytest.raises(ValidationError, match="add one"):
        parse_manifest(manifest)


# --- The block -------------------------------------------------------------------

TEXT = {"type": "text", "text": "In plain words"}


def _view(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"blocks": [{"type": "custom", "script": "calculator", "fallback": TEXT, **block} for block in blocks]}


def test_a_custom_block_keeps_its_data_as_it_is():
    data = {"rows": [1, 2.5, None, True, "é"], "deep": {"a": []}}
    (block,) = parse_view(_view({"data": data, "height": 120, "title": "Mine"})).blocks
    assert isinstance(block, CustomBlock)
    assert (block.type, block.data, block.height, block.title) == ("custom", data, 120, "Mine")


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"fallback": None}, "fallback"),
        ({"fallback": {"type": "custom", "script": "calculator", "fallback": TEXT}}, "fallback"),
        ({"data": "x" * MAX_CUSTOM_DATA}, "larger than 256 KB"),
        ({"data": "é" * (MAX_CUSTOM_DATA // 2)}, "larger than 256 KB"),
        ({"data": float("nan")}, "not JSON compliant"),
        ({"height": 5}, "height"),
        ({"height": "fill"}, "height"),
        ({"html": "<b>"}, "Extra inputs"),
    ],
    ids=["no-fallback", "nested", "too-big", "too-many-bytes", "nan", "too-low", "no-fill", "no-html"],
)
def test_custom_blocks_that_break_the_rules_are_refused(block, message):
    with pytest.raises(InvalidView, match=message):
        parse_view(_view(block))


def test_a_view_holds_a_few_custom_blocks_and_their_charts_count():
    parse_view(_view(*[{}] * MAX_CUSTOM))
    with pytest.raises(InvalidView, match="at most 4 custom blocks"):
        parse_view(_view(*[{}] * (MAX_CUSTOM + 1)))
    chart = {
        "type": "chart", "chart": "line", "x": list(range(1000)),
        "series": [{"name": str(i), "values": [1] * 1000} for i in range(4)],
    }
    parse_view(_view(*[{"fallback": chart}] * 3))
    with pytest.raises(InvalidView, match="chart points"):
        parse_view(_view(*[{"fallback": chart}] * 4))


# --- Installing it ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_owner_is_told_that_it_also_runs_in_the_browser(client: AsyncClient, auth_headers: dict, example):
    plan = await _install(client, auth_headers)
    assert plan["code"]["runs_in_browser"] is True
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "remove"}, headers=auth_headers)).json()
    assert plan["code"]["runs_in_browser"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"widget.js": None}, "scripts missing from the package: calculator"),
        ({"widget.js": b" " * (package_files.MAX_FILE_BYTES + 1)}, "script calculator is larger than 256 KB"),
        ({"widget.js": b"\xff\xfe"}, "not UTF-8"),
    ],
    ids=["missing", "too-large", "binary"],
)
async def test_a_package_without_its_script_cant_be_installed(session: AsyncSession, ids, example, files, message):
    example.archives[V1] = _archive(**files)
    with pytest.raises(service.PluginUnavailable, match=message):
        await _apply(session, *ids)
    await session.rollback()
    assert await _kept(session) == []


@pytest.mark.asyncio
async def test_scripts_follow_the_version_and_go_with_the_last_workspace(session: AsyncSession, ids, example, monkeypatch):
    await _apply(session, *ids)
    assert await _kept(session) == [(V1, "calculator")]
    example.manifests[V2], example.archives[V2] = _manifest(version="1.1.0"), _archive()
    example.commit = V2
    await _apply(session, *ids, "update")
    assert await _kept(session) == [(V2, "calculator")]
    # With row security on, another workspace that still runs it can't be seen from here.
    monkeypatch.setattr(scripts.row_security, "enabled", lambda: True)
    await scripts.release(session, PLUGIN, V2)
    await _apply(session, *ids, "remove")
    assert await _kept(session) == [(V2, "calculator")]
    monkeypatch.undo()
    await scripts.release(session, PLUGIN, V2)
    assert await _kept(session) == []


# --- Reading it -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_script_is_served_as_text_to_who_has_the_plugin(
    client: AsyncClient, auth_headers: dict, viewer_auth_headers: dict, installed, session: AsyncSession
):
    url = f"/api/plugins/scripts/{SHA256}"
    resp = await client.get(url, headers=auth_headers)
    assert resp.status_code == 200 and resp.content == SCRIPT
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    assert resp.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in resp.headers["content-security-policy"]
    assert (await client.get(url, headers=viewer_auth_headers)).status_code == 200

    assert (await client.get(url)).status_code == 401
    assert (await client.get(f"/api/plugins/scripts/{'0' * 64}", headers=auth_headers)).status_code == 404
    # Another workspace's plugin.
    assert await scripts.get(session, uuid.uuid4(), SHA256) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["dashboard", "reports"])
async def test_the_view_is_the_plain_block_with_the_widget_beside_it(
    client: AsyncClient, auth_headers: dict, installed, session: AsyncSession, test_user, test_workspace, surface
):
    test_user.preferences = {**(test_user.preferences or {}), "language": "en"}
    await session.commit()
    resp = await client.get(f"/api/{surface}/plugins/{PLUGIN}/savings-time", params=PERIOD, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    (block,) = resp.json()["view"]["blocks"]
    custom = block.pop("custom")
    # What a client that doesn't know widgets draws: an ordinary block, which is a valid view by itself.
    assert parse_view({"blocks": [block]}).blocks[0].type == "table"
    assert [row["time"] for row in block["rows"]] == ["3 years and 2 months", "1 year and 8 months", "10 months"]
    data = custom.pop("data")
    # Nobody saved a plan yet (ADR 0118).
    assert (data["goal"], data["have"], data["monthly"], data["growth"], data["version"]) == (10_000, 0, 500, 4, None)
    assert custom == {
        "plugin_id": PLUGIN, "workspace_id": str(test_workspace.id), "commit": V1,
        "script": SHA256, "libraries": ["securo-ui@1"], "height": 390, "saves": ["save"], "can_save": True,
    }


@pytest.mark.asyncio
async def test_an_access_token_reads_the_plain_block_alone(client: AsyncClient, auth_headers: dict, installed):
    made = await client.post(
        "/api/access-tokens", headers=auth_headers, json={"name": "Reader", "scopes": ["reports:read"]}
    )
    assert made.status_code == 201, made.text
    token = {"Authorization": f"Bearer {made.json()['token']}"}
    resp = await client.get(f"/api/reports/plugins/{PLUGIN}/savings-time", params=PERIOD, headers=token)
    assert resp.status_code == 200, resp.text
    (block,) = resp.json()["view"]["blocks"]
    assert block["type"] == "table" and "custom" not in block
    assert (await client.get(f"/api/plugins/scripts/{SHA256}", headers=token)).status_code == 403


@pytest.mark.asyncio
async def test_the_blocks_title_and_width_are_the_plain_ones_too(session: AsyncSession, ids, example):
    await _apply(session, *ids)
    record = (await service.installed_plugins(session, ids[0]))[PLUGIN]
    view = parse_view(_view({"title": "Mine", "width": "half", "fallback": {**TEXT, "title": "Its own"}}))
    (block,) = (await plugin_report_service.drawable(session, record, view))["blocks"]
    assert (block["type"], block["title"], block["width"]) == ("text", "Mine", "half")
    with pytest.raises(plugin_report_service.CodeReportFailed, match="names a script"):
        await plugin_report_service.drawable(session, record, parse_view(_view({"script": "other"})))
    # Gone while the plugin is updated: the plain block, not an error.
    await session.delete((await session.scalars(select(PluginScript))).one())
    assert "custom" not in (await plugin_report_service.drawable(session, record, view))["blocks"][0]


class _Store:
    """What the example keeps, as `context.store` gives it (ADR 0118)."""

    def __init__(self, kept: dict[str, Any] | None = None) -> None:
        self.kept = kept or {}
        self.saved: list[tuple[str, Any, Any]] = []

    def entry(self, key):
        return self.kept.get(key)

    def set(self, key, value, *, version):
        self.saved.append((key, value, version))


def _example() -> dict[str, Any]:
    scope: dict[str, Any] = {}
    exec(compile((EXAMPLE / "savings_time.py").read_text(), "savings_time.py", "exec"), scope)
    return scope


def test_the_example_says_how_long_in_the_readers_language():
    scope = _example()
    view = scope["plugin"].widget({"lang": "pt-BR", "today": "2026-01-15"}, SimpleNamespace(store=_Store()))
    assert view["blocks"][0]["fallback"]["rows"][1]["time"] == "1 ano e 8 meses"
    assert scope["months_to_reach"](100, 100, 1, 0) == 0
    assert scope["months_to_reach"](1_000_000, 0, 1, 0) is None


def test_the_example_starts_from_the_saved_plan_even_one_an_older_release_saved():
    scope = _example()
    store = _Store({"plan": {"value": {"goal": 2_000, "monthly": 100}, "version": "v7"}})
    (block,) = scope["plugin"].widget({"lang": "en", "today": "2026-01-15"}, SimpleNamespace(store=store))["blocks"]
    assert block["data"] == {"goal": 2_000, "have": 0, "monthly": 100, "growth": 4, "version": "v7", "today": "2026-01-15"}
    assert block["fallback"]["rows"][1]["time"] == "1 year and 8 months"


def test_the_example_saves_a_plan_it_checked_from_the_version_the_widget_had():
    scope = _example()
    store = _Store()
    plan = {"goal": 20_000, "have": 1_000, "monthly": 450.5, "growth": 6}
    answer = scope["plugin"].action({"action": "save", "lang": "en", "args": {"version": "v1", "plan": plan}}, SimpleNamespace(store=store))
    assert answer == {"saved": True} and store.saved == [("plan", plan, "v1")]
    refused = scope["Refused"]
    for args in (
        {"version": None, "plan": {**plan, "goal": 0}},
        {"version": None, "plan": {**plan, "growth": float("inf")}},
        {"version": None, "plan": {**plan, "have": True}},
        {"version": 3, "plan": plan},
        {"version": None},
    ):
        with pytest.raises(refused, match="can't be saved"):
            scope["plugin"].action({"action": "save", "lang": "en", "args": args}, SimpleNamespace(store=store))
    assert len(store.saved) == 1
