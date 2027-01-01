"""Plugins in folders on the server: what is read from them, and what never is."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import tarfile
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_token_scopes import required_scope
from app.core.config import get_settings
from app.models.access_token import AccessToken
from app.models.category import Category
from app.models.plugin_connection import PluginConnection
from app.models.rule import Rule
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, index, local, runner, service
from app.plugins.manifest import parse_manifest
from plugin_runner.store import unpack
from tests import test_code_plugins as code_plugins
from tests import test_custom_widgets as custom_widgets
from tests import test_data_plugins as data_plugins
from tests.test_code_plugins import MANIFEST as CODE_MANIFEST
from tests.test_code_plugins import SOURCE, V1, V2, _connect, _second_workspace

PLUGIN = CODE_MANIFEST["id"]
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 24

catalog = code_plugins.catalog
data_catalog = data_plugins.catalog
ids = code_plugins.ids
plugin_runner = code_plugins.plugin_runner
sync_locks = code_plugins.sync_locks


@pytest.fixture
def directory(monkeypatch, tmp_path) -> Path:
    """The operator's directory of plugin folders."""
    folder = tmp_path / "local-plugins"
    folder.mkdir()
    monkeypatch.setattr(get_settings(), "plugins_local_dir", str(folder))
    return folder


def _write(directory: Path, folder: str = "ledger", source: str = SOURCE, **changes: Any) -> Path:
    """A plugin folder with no `repository`, as someone's own plugin has."""
    manifest = {**copy.deepcopy(CODE_MANIFEST), **changes}
    if "repository" not in changes:
        del manifest["repository"]
    path = directory / folder
    path.mkdir(exist_ok=True)
    (path / "securo-plugin.json").write_text(json.dumps(manifest))
    (path / "ledger.py").write_text(source)
    return path


async def _only() -> local.LocalPlugin:
    found = await local.read_all()
    assert found.problems == []
    [plugin] = found.plugins
    return plugin


def _names(archive: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        return set(tar.getnames())


# --- Reading a folder ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_folder_with_a_manifest_is_a_plugin(directory):
    folder = _write(directory)
    (folder / "README.md").write_text("# Ledger")
    (folder / "icon.png").write_bytes(PNG)
    (directory / "notes").mkdir()  # no manifest: not a plugin, and nothing wrong either
    (directory / "a-file.txt").write_text("x")
    plugin = await _only()
    assert (plugin.folder, plugin.manifest.id, plugin.manifest.repository) == ("ledger", PLUGIN, None)
    assert plugin.readme == "# Ledger"
    assert plugin.icon == PNG
    assert len(plugin.content_id) == 40 and set(plugin.content_id) <= set("0123456789abcdef")
    assert plugin.manifest_sha256 == hashlib.sha256((folder / "securo-plugin.json").read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_with_no_directory_set_nothing_is_read(monkeypatch):
    assert get_settings().plugins_local_dir == ""
    monkeypatch.setattr(local, "_read_directory", lambda _: pytest.fail("read the disk"))
    assert await local.read_all() == local.LocalPlugins([], [])


@pytest.mark.asyncio
async def test_the_id_and_the_archive_follow_the_contents_and_nothing_else(directory):
    folder = _write(directory)
    first = await _only()
    os.utime(folder / "ledger.py", (1, 1))
    touched = await _only()
    assert touched.content_id == first.content_id
    assert touched.archive() == first.archive()

    (folder / "ledger.py").write_text(SOURCE + "#")
    edited = await _only()
    assert edited.content_id != first.content_id
    assert edited.manifest.version == first.manifest.version

    (folder / "ledger.py").write_text(SOURCE)
    (folder / "ledger.py").rename(folder / "other.py")
    assert (await _only()).content_id not in (first.content_id, edited.content_id)


@pytest.mark.asyncio
async def test_a_plugin_already_read_does_not_follow_later_edits(directory):
    folder = _write(directory)
    plugin = await _only()
    before = plugin.archive()
    (folder / "ledger.py").write_text("changed")
    assert plugin.archive() == before


@pytest.mark.asyncio
async def test_the_runner_unpacks_the_archive_as_the_folder(directory, tmp_path):
    folder = _write(directory)
    (folder / "lib").mkdir()
    (folder / "lib" / "tool.sh").write_text("#!/bin/sh")
    (folder / "lib" / "tool.sh").chmod(0o755)
    target = tmp_path / "unpacked"
    target.mkdir()
    unpack((await _only()).archive(), target)
    assert (target / "ledger.py").read_text() == SOURCE
    assert (target / "lib" / "tool.sh").stat().st_mode & 0o111
    assert not (target / "ledger.py").stat().st_mode & 0o111


@pytest.mark.asyncio
async def test_what_a_working_folder_holds_never_reaches_the_archive(directory, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("outside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "key.pem").write_text("outside")
    folder = _write(directory)
    before = await _only()
    (folder / ".env").write_text("API_KEY=1")
    for name in (".git", ".venv", "__pycache__"):
        (folder / name).mkdir()
        (folder / name / "x").write_text("x")
    (folder / "linked.txt").symlink_to(secret)
    (folder / "linked").symlink_to(outside)
    os.mkfifo(folder / "pipe")  # reading one would wait forever
    plugin = await _only()
    assert _names(plugin.archive()) == {"plugin/ledger.py", "plugin/securo-plugin.json"}
    assert plugin.content_id == before.content_id


# --- Folders that can't be offered --------------------------------------------------


@pytest.mark.asyncio
async def test_a_wrong_folder_says_why_and_hides_no_other(directory, tmp_path, monkeypatch):
    monkeypatch.setattr(local, "MAX_ARCHIVE_BYTES", 20_000)
    _write(directory, "a-good-one")
    _write(directory, "b-same-id")
    _write(directory, "c-bad-version", id="acme/other", version="one")
    (_write(directory, "d-not-json") / "securo-plugin.json").write_text("{")
    (_write(directory, "e-too-large", id="acme/large") / "data.bin").write_bytes(b"0" * 20_000)
    linked = _write(directory, "f-linked-manifest") / "securo-plugin.json"
    linked.rename(tmp_path / "elsewhere.json")
    linked.symlink_to(tmp_path / "elsewhere.json")
    (directory / "g-linked-folder").symlink_to(tmp_path)
    _write(directory, "z-last", id="acme/last")

    found = await local.read_all()
    assert [p.folder for p in found.plugins] == ["a-good-one", "z-last"]
    reasons = {p.folder: p.reason for p in found.problems}
    assert list(reasons) == [
        "b-same-id", "c-bad-version", "d-not-json", "e-too-large", "f-linked-manifest", "g-linked-folder",
    ]
    assert "a-good-one" in reasons["b-same-id"]
    assert "version" in reasons["c-bad-version"]
    assert "JSON" in reasons["d-not-json"]
    assert "larger" in reasons["e-too-large"]
    assert "regular file" in reasons["f-linked-manifest"]
    assert "link" in reasons["g-linked-folder"]
    assert not any(str(directory) in reason for reason in reasons.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda folder: (folder / "widget.js").unlink(), "script calculator: widget.js isn't in the folder"),
        (lambda folder: (folder / "widget.js").write_bytes(b"\xff"), "script calculator is not UTF-8 text"),
        (lambda folder: (folder / "widget.js").write_bytes(b"/" * 300_000), "script calculator: widget.js is larger than 256 KB"),
    ],
    ids=["not-built", "not-text", "too-large"],
)
async def test_a_script_that_cannot_be_installed_is_a_problem_of_the_folder(directory, change, reason):
    """Said before the install, which could only refuse it: a script is often built, and not built yet."""
    folder = directory / "savings"
    shutil.copytree(custom_widgets.EXAMPLE, folder)
    assert (await local.read_all()).problems == []
    change(folder)
    found = await local.read_all()
    assert found.plugins == [] and [p.reason for p in found.problems] == [reason]


@pytest.mark.asyncio
async def test_a_logo_that_is_not_there_is_a_problem_of_the_folder(directory):
    folder = _write(directory, logos={"bank": "./logos/bank.png"})
    [problem] = (await local.read_all()).problems
    assert problem.reason == "logo bank: ./logos/bank.png isn't in the folder"
    (folder / "logos").mkdir()
    (folder / "logos" / "bank.png").write_bytes(PNG)
    assert (await local.read_all()).problems == []


@pytest.mark.asyncio
async def test_too_many_files_is_a_problem(directory, monkeypatch):
    monkeypatch.setattr(local, "MAX_FILES", 3)
    folder = _write(directory)
    for n in range(2):
        (folder / f"{n}.txt").write_text("x")
    assert "more than 3 files" in (await local.read_all()).problems[0].reason


@pytest.mark.asyncio
async def test_a_name_that_is_not_utf8_is_a_problem(directory):
    folder = _write(directory)
    try:
        with open(os.path.join(os.fsencode(folder), b"\xff.txt"), "w") as file:
            file.write("x")
    except OSError:
        pytest.skip("this file system only takes UTF-8 names")
    assert "UTF-8" in (await local.read_all()).problems[0].reason


@pytest.mark.asyncio
async def test_a_directory_that_is_not_there_is_a_problem(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "plugins_local_dir", str(tmp_path / "missing"))
    found = await local.read_all()
    assert found.plugins == []
    [problem] = found.problems
    assert problem.folder is None
    assert str(tmp_path) not in problem.reason


# --- The manifest without a repository ----------------------------------------------


def test_a_manifest_may_leave_out_its_repository_but_not_make_one_up():
    manifest = {k: v for k, v in CODE_MANIFEST.items() if k != "repository"}
    assert parse_manifest(manifest).repository is None
    with pytest.raises(ValueError):
        parse_manifest({**manifest, "repository": "https://git.example.com/me/plugin"})


@pytest.mark.asyncio
async def test_the_catalog_still_refuses_a_manifest_without_a_repository(data_catalog):
    del data_catalog.manifests[data_plugins.V1]["repository"]
    async with index.http_client() as client:
        [entry] = await index.fetch_index(client)
        with pytest.raises(index.PluginIndexError, match="isn't the plugin the catalog lists"):
            await index.fetch_manifest(client, entry)


# --- Install, update and remove -----------------------------------------------------


@pytest.fixture
def offline(monkeypatch) -> None:
    """No request may leave: installing from a folder never needs one."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(index, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    monkeypatch.setenv("PLUGINS_ENABLED", "true")


async def _plan(session, workspace_id, action="install", source=None, plugin_id=PLUGIN):
    return await service.plan(session, workspace_id, plugin_id, action, lang="en", source=source)


async def _confirm(session, ids, plan, *, source=None, is_owner=True):
    workspace_id, user_id = ids
    return await service.apply(
        session, workspace_id, user_id, plan.plugin_id, plan.action,
        commit=plan.commit, token=plan.sync.token, lang="en", is_owner=is_owner, source=source,
    )


async def _do(session, ids, action="install", source=None, plugin_id=PLUGIN):
    return await _confirm(session, ids, await _plan(session, ids[0], action, source, plugin_id), source=source)


async def _record(session, workspace_id) -> WorkspacePlugin | None:
    return await session.scalar(select(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id))


async def _installed(session, workspace_id) -> WorkspacePlugin:
    record = await _record(session, workspace_id)
    assert record is not None
    return record


async def _on_runner() -> set[str]:
    async with runner.RunnerClient() as client:
        return {p.commit for p in await client.installed()}


async def _local_item(session, workspace_id) -> service.CatalogItem:
    items, problems = await service.local_catalog(session, workspace_id)
    assert problems == []
    [item] = items
    return item


#: The same plugin, answering its syncs differently.
EDITED = SOURCE.replace('"runs": seen + 1', '"runs": seen + 100')


@pytest.mark.asyncio
async def test_a_folder_installs_with_consent_and_its_code_runs(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    _write(directory)
    item = await _local_item(session, ids[0])
    assert (item.entry.source, item.entry.repository, item.entry.owner) == ("local", None, "acme")
    assert item.supported and item.installed is None and not item.update_available

    plan = await _plan(session, ids[0])
    assert plan.commit == item.entry.commit and plan.repository is None and plan.whats_new == []
    assert plan.code is not None and plan.code.runs_code
    assert [h["host"] for h in plan.code.network] == ["api.ledger.example"]
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, plan, is_owner=False)
    assert await _record(session, ids[0]) is None and await _on_runner() == set()

    await _confirm(session, ids, plan)
    record = await _installed(session, ids[0])
    assert (record.source, record.enabled, record.commit) == ("local", True, plan.commit)
    assert await _on_runner() == {plan.commit}
    connection, _ = await _connect(session, *ids)
    assert (await connections.sync(session, connection)).state["runs"] == 1


@pytest.mark.asyncio
async def test_an_edit_is_an_update_and_keeps_the_connection(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    _write(directory)
    first = await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    await connections.sync(session, connection)
    assert not (await _local_item(session, ids[0])).update_available
    with pytest.raises(service.PluginUnavailable, match="up to date"):
        await _plan(session, ids[0], "update")

    _write(directory, source=EDITED)
    assert (await _local_item(session, ids[0])).update_available
    second = await _do(session, ids, "update")
    assert second.commit != first.commit
    assert await _on_runner() == {second.commit}
    assert (await session.scalars(select(PluginConnection.id))).all() == [connection.id]
    assert (await connections.sync(session, connection)).state["runs"] == 101


@pytest.mark.asyncio
async def test_a_folder_is_an_update_even_at_a_lower_version(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    _write(directory, version="2.0.0")
    await _do(session, ids)
    _write(directory, version="1.0.0")
    await _do(session, ids, "update")
    assert (await _installed(session, ids[0])).version == "1.0.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("installed", [False, True], ids=["install", "update"])
async def test_an_edit_after_the_preview_is_refused(
    session: AsyncSession, ids, directory, offline, plugin_runner, installed
):
    _write(directory)
    if installed:
        await _do(session, ids)
        _write(directory, source=EDITED)
    before = await _on_runner()
    plan = await _plan(session, ids[0], "update" if installed else "install")
    _write(directory, source=EDITED + "# not what was shown")
    with pytest.raises(service.PluginChanged):
        await _confirm(session, ids, plan)
    assert await _on_runner() == before
    record = await _record(session, ids[0])
    assert ({record.commit} if record else set()) == before


@pytest.mark.asyncio
async def test_without_its_folder_the_installed_copy_runs_and_can_be_removed(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    folder = _write(directory)
    await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    shutil.rmtree(folder)
    assert isinstance((await _local_item(session, ids[0])).entry, local.MissingEntry)
    assert (await connections.sync(session, connection)).status == "active"
    with pytest.raises(service.PluginNotFound):
        await _plan(session, ids[0], "update")
    await _do(session, ids, "remove")
    assert await _record(session, ids[0]) is None and await _on_runner() == set()


@pytest.mark.asyncio
async def test_a_folder_never_takes_over_the_public_version_by_itself(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    _write(directory)
    await _do(session, ids, source="catalog")
    record = await _installed(session, ids[0])
    assert (record.source, record.commit) == ("catalog", V1)
    assert not (await _local_item(session, ids[0])).update_available

    catalog.publish(V2, lambda m: m.update(version="1.1.0"))
    [public] = await service.catalog(session, ids[0])
    assert public.update_available
    assert (await _do(session, ids, "update")).commit == V2


@pytest.mark.asyncio
async def test_the_catalog_never_updates_a_local_copy(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    _write(directory)
    await _do(session, ids)
    catalog.publish(V2, lambda m: m.update(version="9.0.0"))
    [public] = await service.catalog(session, ids[0])
    assert not public.update_available
    with pytest.raises(service.PluginUnavailable, match="up to date"):
        await _plan(session, ids[0], "update")


@pytest.mark.asyncio
async def test_a_data_plugin_in_a_folder_needs_no_runner(session: AsyncSession, ids, directory, offline):
    (directory / "home").mkdir()
    manifest = {k: v for k, v in data_plugins.MANIFEST.items() if k != "repository"}
    (directory / "home" / "securo-plugin.json").write_text(json.dumps(manifest))
    await _do(session, ids, plugin_id=data_plugins.PLUGIN)
    names = (await session.scalars(select(Category.name).where(Category.source == data_plugins.PLUGIN))).all()
    assert set(names) == {"Pets", "Garden"}


@pytest.mark.asyncio
async def test_the_logos_in_a_folder_are_kept_and_go_with_it(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    from app.plugins import logos

    (_write(directory, logos={"bank": "bank.png"}) / "bank.png").write_bytes(PNG)
    plan = await _do(session, ids)
    assert set(await logos.urls(session, PLUGIN, plan.commit)) == {"bank"}
    await _do(session, ids, "remove")
    assert await logos.urls(session, PLUGIN, plan.commit) == {}


@pytest.mark.asyncio
async def test_a_plugin_in_a_folder_opens_through_the_api(
    client: AsyncClient, auth_headers, directory, offline, plugin_runner
):
    (_write(directory) / "README.md").write_text("# Ledger")
    response = await client.get(f"/api/plugins/{PLUGIN}", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["readme"], body["plugin"]["repository"], body["releases"]) == ("# Ledger", None, [])
    assert body["contents"]["integrations"][0]["key"] == "keys"


# --- Code the runner lost -----------------------------------------------------------


async def _lose_the_code() -> None:
    async with runner.RunnerClient() as client:
        await client.remove(PLUGIN)
    assert await _on_runner() == set()


@pytest.mark.asyncio
async def test_lost_code_is_reinstalled_from_the_folder(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    _write(directory)
    plan = await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    await _lose_the_code()
    synced = await connections.sync(session, connection)
    assert (synced.status, synced.last_error) == ("active", None)
    assert await _on_runner() == {plan.commit}


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True], ids=["edited", "gone"])
async def test_lost_code_is_not_replaced_by_what_nobody_agreed_to(
    session: AsyncSession, ids, directory, offline, plugin_runner, gone
):
    folder = _write(directory)
    await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    await _lose_the_code()
    if gone:
        shutil.rmtree(folder)
    else:
        _write(directory, source=EDITED)
    synced = await connections.sync(session, connection)
    assert synced.status == "error" and "update the plugin" in (synced.last_error or "")
    assert await _on_runner() == set()
    if not gone:
        await _do(session, ids, "update")
        assert (await connections.sync(session, connection)).status == "active"


@pytest.mark.asyncio
async def test_a_public_version_is_never_reinstalled_from_the_folder(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    _write(directory)
    await _do(session, ids, source="catalog")
    connection, _ = await _connect(session, *ids)
    await _lose_the_code()
    assert (await connections.sync(session, connection)).status == "active"
    assert await _on_runner() == {V1}


# --- A local copy over the public version -------------------------------------------


async def _over_public(session, ids, directory, *, source_code: str = EDITED, **changes: Any) -> tuple[service.PluginPlan, PluginConnection]:
    """The public version installed and connected, and then the folder's copy used in its place."""
    await _do(session, ids, source="catalog")
    connection, _ = await _connect(session, *ids)
    await connections.sync(session, connection)
    _write(directory, source=source_code, **{"version": "1.3.0", **changes})
    return await _do(session, ids, "use_local"), connection


@pytest.mark.asyncio
async def test_disable_goes_back_to_the_public_version_and_its_updates(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    plan, connection = await _over_public(session, ids, directory)
    record = await _installed(session, ids[0])
    assert (record.source, record.version, record.commit) == ("local", "1.3.0", plan.commit)
    assert (record.public_version, record.public_commit) == ("1.0.0", V1)
    assert await _on_runner() == {V1, plan.commit}
    assert (await connections.sync(session, connection)).state["runs"] == 101

    catalog.publish(V2, lambda m: m.update(version="1.2.0"))  # newer than public, older than local
    [public] = await service.catalog(session, ids[0])
    assert not public.update_available

    back = await _do(session, ids, "disable")
    assert (back.commit, back.sync.version) == (V1, "1.0.0")
    record = await _installed(session, ids[0])
    assert (record.source, record.enabled, record.version, record.commit) == ("catalog", True, "1.0.0", V1)
    assert (record.public_version, record.public_commit, record.public_manifest) == (None, None, None)
    assert record.manifest == parse_manifest(catalog.manifests[V1]).model_dump(mode="json")
    assert await _on_runner() == {V1}
    assert (await session.scalars(select(PluginConnection.id))).all() == [connection.id]
    assert (await connections.sync(session, connection)).state["runs"] == 102  # the public code, on the kept state

    [public] = await service.catalog(session, ids[0])
    assert public.update_available
    assert (await _do(session, ids, "update")).commit == V2


@pytest.mark.asyncio
async def test_disable_needs_neither_the_catalog_nor_the_folder(
    session: AsyncSession, ids, directory, catalog, plugin_runner, monkeypatch
):
    _, connection = await _over_public(session, ids, directory)
    shutil.rmtree(directory)
    monkeypatch.setattr(index, "http_client", lambda: pytest.fail("reached the catalog"))
    await _do(session, ids, "disable")
    assert (await _installed(session, ids[0])).commit == V1
    assert (await connections.sync(session, connection)).status == "active"


@pytest.mark.asyncio
async def test_updating_the_local_copy_keeps_the_public_version_under_it(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    await _over_public(session, ids, directory)
    _write(directory, source=EDITED + "# again", version="1.4.0")
    plan = await _do(session, ids, "update")
    record = await _installed(session, ids[0])
    assert (record.version, record.public_version, record.public_commit) == ("1.4.0", "1.0.0", V1)
    assert await _on_runner() == {V1, plan.commit}
    await _do(session, ids, "remove")
    assert await _record(session, ids[0]) is None and await _on_runner() == set()


@pytest.mark.asyncio
async def test_the_previews_ask_for_the_same_consent_as_an_update(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    await _do(session, ids, source="catalog")
    hosts = [*CODE_MANIFEST["network"], {"host": "test.ledger.example", "purpose": "Reads the test account"}]
    _write(directory, version="1.3.0", network=hosts)
    plan = await _plan(session, ids[0], "use_local")
    assert plan.code is not None and plan.code.new_hosts == ["test.ledger.example"]
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, plan, is_owner=False)
    _write(directory, version="1.3.0", network=hosts, source=EDITED)
    with pytest.raises(service.PluginChanged):
        await _confirm(session, ids, plan)
    assert (await _installed(session, ids[0])).source == "catalog"

    await _do(session, ids, "use_local")
    back = await _plan(session, ids[0], "disable")
    assert back.code is not None and [h["host"] for h in back.code.network] == ["api.ledger.example"]
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, back, is_owner=False)
    assert (await _installed(session, ids[0])).source == "local"


@pytest.mark.asyncio
async def test_moves_that_make_no_sense_are_refused(session: AsyncSession, ids, directory, catalog, plugin_runner):
    _write(directory)
    for action in ("use_local", "disable"):
        with pytest.raises(service.PluginUnavailable, match="not installed"):
            await _plan(session, ids[0], action)
    await _do(session, ids, source="catalog")
    with pytest.raises(service.PluginUnavailable, match="local copy"):
        await _plan(session, ids[0], "disable")
    await _do(session, ids, "use_local")
    with pytest.raises(service.PluginUnavailable, match="already"):
        await _plan(session, ids[0], "use_local")
    await _do(session, ids, "disable")
    shutil.rmtree(directory / "ledger")
    with pytest.raises(service.PluginNotFound):
        await _plan(session, ids[0], "use_local")


@pytest.mark.asyncio
async def test_a_remembered_version_that_was_lost_comes_back_from_the_catalog(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    await _over_public(session, ids, directory)
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))
    catalog.listed = [V2, V1]
    await _lose_the_code()
    await _do(session, ids, "disable")
    assert (await _installed(session, ids[0])).commit == V1
    assert await _on_runner() == {V1}


@pytest.mark.asyncio
async def test_disable_changes_nothing_when_the_remembered_version_is_nowhere(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    plan, _ = await _over_public(session, ids, directory)
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))  # and 1.0.0 is no longer listed
    await _lose_the_code()
    with pytest.raises(service.PluginUnavailable, match=r"1\.0\.0"):
        await _plan(session, ids[0], "disable")
    record = await _installed(session, ids[0])
    assert (record.source, record.commit, record.public_commit) == ("local", plan.commit, V1)


@pytest.mark.asyncio
async def test_another_workspace_keeps_what_it_runs(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    other_workspace = await _second_workspace(session, ids[1])
    other = (other_workspace, ids[1])
    await _do(session, other, source="catalog")
    plan, _ = await _over_public(session, ids, directory)
    record = await _installed(session, other_workspace)
    assert (record.source, record.commit, record.public_commit) == ("catalog", V1, None)
    # The code this workspace remembers stays when the last one running it lets go.
    await _do(session, other, "remove")
    assert await _on_runner() == {V1, plan.commit}
    # And a local copy another workspace uses stays when this one disables it.
    await _do(session, other)
    await _do(session, ids, "disable")
    assert await _on_runner() == {V1, plan.commit}
    assert (await _installed(session, other_workspace)).commit == plan.commit


@pytest.mark.asyncio
async def test_the_logos_of_the_remembered_version_are_kept(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    from app.plugins import logos

    catalog.manifests[V1]["logos"] = {"bank": "ledger.png"}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in (("ledger.py", SOURCE.encode()), ("ledger.png", PNG)):
            info = tarfile.TarInfo(f"acme-securo-ledger-abc/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    catalog.archives[V1] = buffer.getvalue()
    await _over_public(session, ids, directory)
    assert set(await logos.urls(session, PLUGIN, V1)) == {"bank"}
    await _do(session, ids, "disable")
    assert set(await logos.urls(session, PLUGIN, V1)) == {"bank"}


@pytest.mark.asyncio
async def test_a_data_plugin_goes_back_to_its_public_items(session: AsyncSession, ids, directory, data_catalog):
    plugin_id = data_plugins.PLUGIN
    await _do(session, ids, source="catalog", plugin_id=plugin_id)
    manifest: dict[str, Any] = copy.deepcopy(data_plugins.MANIFEST) | {"version": "2.0.0"}
    manifest["contributes"]["categories"].append({"key": "fish", "name": "Fish", "group": "home"})
    (directory / "home").mkdir()
    (directory / "home" / "securo-plugin.json").write_text(json.dumps(manifest))
    query = select(Category.name).where(Category.source == plugin_id)
    await _do(session, ids, "use_local", plugin_id=plugin_id)
    assert set((await session.scalars(query)).all()) == {"Pets", "Garden", "Fish"}
    data_catalog.down = True
    await _do(session, ids, "disable", plugin_id=plugin_id)
    assert set((await session.scalars(query)).all()) == {"Pets", "Garden"}


@pytest.mark.asyncio
async def test_a_change_that_lands_during_the_move_is_not_overwritten(
    session: AsyncSession, ids, directory, catalog, plugin_runner, monkeypatch
):
    """Another confirmation moves the public version after this one read it and before it takes the lock."""
    await _do(session, ids, source="catalog")
    _write(directory, version="1.3.0")
    plan = await _plan(session, ids[0], "use_local")
    consent = service._consent

    async def meanwhile(*args, **kwargs):
        await session.execute(
            update(WorkspacePlugin).values(commit=V2, version="1.1.0").execution_options(synchronize_session=False)
        )
        return await consent(*args, **kwargs)

    monkeypatch.setattr(service, "_consent", meanwhile)
    with pytest.raises(service.PluginChanged):
        await _confirm(session, ids, plan)


@pytest.mark.asyncio
async def test_both_moves_go_through_the_api(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, catalog, plugin_runner
):
    await _do(session, ids, source="catalog")
    _write(directory, version="1.3.0")
    for action, version in (("use_local", "1.3.0"), ("disable", "1.0.0")):
        plan = await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": action}, headers=auth_headers)
        assert plan.status_code == 200, plan.text
        body = plan.json()
        assert (body["action"], body["version"]) == (action, version)
        done = await client.post(
            f"/api/plugins/{PLUGIN}/apply", headers=auth_headers,
            json={"action": action, "commit": body["commit"], "token": body["token"]},
        )
        assert done.status_code == 200, done.text
        [installed] = (await client.get("/api/plugins", headers=auth_headers)).json()
        assert installed["version"] == version


# --- Connections and routines through the moves -------------------------------------

#: The folder's copy, with an integration and a routine the public version doesn't have.
EXTRA_SOURCE = EDITED.replace(
    "\nplugin = Plugin()",
    '''
    def routine(self, params, context):
        return {"state": {"runs": params["state"].get("runs", 0) + 1}}

plugin = Plugin()''',
)


def _contributes(*, extra: bool = False, keys: bool = True, routine: bool = False) -> dict[str, Any]:
    """The plugin's integrations: the public `signin`, and `keys` and `extra` when asked for."""
    integrations = copy.deepcopy(CODE_MANIFEST["contributes"]["integrations"])
    if routine:
        integrations[0]["routines"] = [{"key": "watch", "name": "Watch", "every_minutes": 60}]
    if extra:
        integrations.append({**integrations[0], "key": "extra", "name": "Extra"})
    return {"integrations": integrations if keys else integrations[1:]}


def _kept(connection: PluginConnection) -> dict[str, Any]:
    """What a person would have to set up again if a move lost it."""
    return {
        "id": connection.id, "config": connection.config, "state": connection.state,
        "secrets": connections.vault.unseal(connection.secrets), "token": connection.access_token_id,
        "status": connection.status, "last_sync_at": connection.last_sync_at,
    }


async def _reload(session, connection_id: uuid.UUID) -> PluginConnection | None:
    return await session.get(PluginConnection, connection_id, populate_existing=True)


async def _found(session, connection_id: uuid.UUID) -> PluginConnection:
    connection = await _reload(session, connection_id)
    assert connection is not None
    return connection


async def _routines(session, connection_id: uuid.UUID) -> dict[str, dict]:
    rows = await connections.list_routines(session, [connection_id])
    return {row.routine: row.state for row in rows}


@pytest.mark.asyncio
async def test_a_connection_is_the_same_before_and_after_both_moves(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    await _do(session, ids, source="catalog")
    connection, _ = await _connect(session, *ids, api_key="sk_live_1", account="main")
    await connections.sync(session, connection)
    before = _kept(await _found(session, connection.id))
    assert before["state"] and before["secrets"]["api_key"] == "sk_live_1" and before["token"]
    _write(directory, source=EDITED, version="1.3.0")
    for action in ("use_local", "disable"):
        plan = await _do(session, ids, action)
        assert _kept(await _found(session, connection.id)) == before
        assert plan.code is not None and (plan.code.waiting, plan.code.unlinks) == (0, 0)


@pytest.mark.asyncio
async def test_what_only_the_local_copy_has_waits_and_runs_again_with_it(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    await _do(session, ids, source="catalog")
    shared, _ = await _connect(session, *ids)
    _write(directory, source=EXTRA_SOURCE, version="1.3.0", contributes=_contributes(extra=True, routine=True))
    await _do(session, ids, "use_local")
    extra, _ = await _connect(session, *ids, integration="extra")
    await connections.sync(session, extra)
    [watch] = await connections.list_routines(session, [shared.id])
    assert await connections.run_routine(session, shared, watch) == "ran"
    before = _kept(await _found(session, extra.id))

    preview = await _plan(session, ids[0], "disable")
    assert preview.code is not None and (preview.code.waiting, preview.code.connections) == (1, 2)
    await _confirm(session, ids, preview)
    assert _kept(await _found(session, extra.id)) == before
    assert await _routines(session, shared.id) == {"watch": {"runs": 1}}

    catalog.publish(V2, lambda m: m.update(version="1.2.0"))
    await _do(session, ids, "update")
    assert _kept(await _found(session, extra.id)) == before
    assert await _routines(session, shared.id) == {"watch": {"runs": 1}}

    await _do(session, ids, "use_local")
    again = await connections.sync(session, await _found(session, extra.id))
    assert (again.status, again.state["runs"]) == ("active", before["state"]["runs"] + 100)
    [watch] = await connections.list_routines(session, [shared.id])
    assert await connections.run_routine(session, shared, watch) == "ran"
    assert (await _routines(session, shared.id)) == {"watch": {"runs": 2}}


@pytest.mark.asyncio
async def test_what_the_local_copy_leaves_out_waits_for_the_public_version(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    """Whether the folder never had it or an edit took it out, it's the public version's to come back to."""
    catalog.manifests[V1]["contributes"] = _contributes(routine=True)
    await _do(session, ids, source="catalog")
    connection, _ = await _connect(session, *ids)
    _write(directory, version="1.3.0", contributes=_contributes(routine=True))
    await _do(session, ids, "use_local")
    before = _kept(await _found(session, connection.id))

    _write(directory, version="1.3.0", contributes=_contributes())  # the routine goes
    await _do(session, ids, "update")
    assert set(await _routines(session, connection.id)) == {"watch"}
    _write(directory, version="1.3.0", contributes=_contributes(keys=False))  # and then the integration
    preview = await _plan(session, ids[0], "update")
    assert preview.code is not None and preview.code.waiting == 1
    await _confirm(session, ids, preview)
    assert _kept(await _found(session, connection.id)) == before

    await _do(session, ids, "disable")
    assert set(await _routines(session, connection.id)) == {"watch"}
    assert (await connections.sync(session, await _found(session, connection.id))).status == "active"


@pytest.mark.asyncio
async def test_an_edit_that_drops_what_only_the_folder_had_removes_it(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    await _over_public(session, ids, directory, contributes=_contributes(extra=True))
    extra, _ = await _connect(session, *ids, integration="extra")
    _write(directory, version="1.4.0")
    await _do(session, ids, "update")
    assert await _reload(session, extra.id) is None


@pytest.mark.asyncio
async def test_a_public_update_still_removes_what_it_drops(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    _, connection = await _over_public(session, ids, directory)
    await _do(session, ids, "disable")
    catalog.publish(V2, lambda m: m.update(version="1.2.0", contributes=_contributes(keys=False)))
    await _do(session, ids, "update")
    assert await _reload(session, connection.id) is None


@pytest.mark.asyncio
async def test_a_public_version_without_code_keeps_the_connections_waiting(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    data_only = {"categories": [{"key": "fees", "name": "Fees"}]}
    for key in ("runtime", "network", "api_scopes"):
        del catalog.manifests[V1][key]
    catalog.manifests[V1]["contributes"] = data_only
    await _do(session, ids, source="catalog")
    _write(directory, version="1.3.0")
    await _do(session, ids, "use_local")
    connection, _ = await _connect(session, *ids)
    await connections.sync(session, connection)
    token_id = connection.access_token_id

    preview = await _plan(session, ids[0], "disable")
    assert preview.code is not None
    assert (preview.code.waiting, preview.code.drops_code, preview.code.runs_code) == (1, False, False)
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, preview, is_owner=False)
    await _confirm(session, ids, preview)
    waiting = await _found(session, connection.id)
    assert waiting.state["runs"] == 1
    # Nothing runs with it now, so the key it had into the workspace is revoked, not left lying there.
    token = await session.get(AccessToken, token_id, populate_existing=True)
    assert token is not None and token.revoked_at is not None and waiting.access_token_id is None

    await _do(session, ids, "use_local")
    again = await connections.sync(session, await _found(session, connection.id))
    assert again.state["runs"] == 2 and again.state["key"] == "sk_live_1" and again.state["token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("public_provides", [True, False], ids=["public-provides", "local-provides"])
async def test_a_bank_stays_linked_when_only_one_of_the_two_provides(
    session: AsyncSession, ids, directory, catalog, plugin_runner, public_provides
):
    def contributes(provides: bool) -> dict[str, Any]:
        found = _contributes()
        if provides:
            found["integrations"][0]["provides"] = ["accounts", "transactions"]
        return found

    catalog.manifests[V1]["contributes"] = contributes(public_provides)
    await _do(session, ids, source="catalog")
    connection, _ = await _connect(session, *ids)
    _write(directory, version="1.3.0", contributes=contributes(not public_provides))
    await _do(session, ids, "use_local")
    bank_id = (await _found(session, connection.id)).bank_connection_id
    assert bank_id is not None
    preview = await _plan(session, ids[0], "disable")
    assert preview.code is not None and (preview.code.unlinks, preview.code.waiting) == (0, 0)
    await _confirm(session, ids, preview)
    assert (await _found(session, connection.id)).bank_connection_id == bank_id
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))
    await _do(session, ids, "update")
    assert (await _found(session, connection.id)).bank_connection_id == bank_id


# --- A plugin that is off -----------------------------------------------------------


async def _off(session, ids, directory, **changes: Any) -> PluginConnection:
    """A plugin that only exists in the folder, connected, synced once and then disabled."""
    _write(directory, **changes)
    await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    await connections.sync(session, connection)
    await _do(session, ids, "disable")
    return await _found(session, connection.id)


def _unreachable(monkeypatch) -> None:
    async def call(*args: Any, **kwargs: Any) -> None:
        pytest.fail("called the plugin")

    monkeypatch.setattr(runner.RunnerClient, "call", call)


@pytest.mark.asyncio
async def test_disabling_a_plugin_with_no_public_version_stops_it_and_keeps_everything(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    _write(directory, contributes=_contributes(routine=True))
    installed = await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    await connections.sync(session, connection)
    before = _kept(await _found(session, connection.id))

    shutil.rmtree(directory / "ledger")  # turning it off doesn't need the folder
    preview = await _plan(session, ids[0], "disable")
    assert preview.code is not None
    assert (preview.code.waiting, preview.code.runs_code, preview.code.drops_code) == (1, False, False)
    assert preview.turns_off
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, preview, is_owner=False)
    await _confirm(session, ids, preview)
    record = await _installed(session, ids[0])
    assert (record.source, record.enabled, record.commit) == ("local", False, installed.commit)

    after = _kept(await _found(session, connection.id))
    # Only its key into the workspace goes, revoked while nothing runs.
    token = await session.get(AccessToken, before.pop("token"), populate_existing=True)
    assert token is not None and token.revoked_at is not None and after.pop("token") is None
    del before["secrets"]["__securo_api_token"]
    assert after == before
    assert set(await _routines(session, connection.id)) == {"watch"}
    for action in ("disable", "update"):
        with pytest.raises(service.PluginUnavailable, match="off"):
            await _plan(session, ids[0], action)


@pytest.mark.asyncio
async def test_nothing_runs_while_it_is_off(
    session: AsyncSession, ids, directory, offline, plugin_runner, monkeypatch
):
    from app.services import notification_service
    from app.tasks.plugin_tasks import run_due_routines, sync_due

    connection = await _off(session, ids, directory, contributes=_contributes(routine=True))
    connection.last_sync_at = None  # due, as its routine is
    await session.commit()
    before = _kept(connection)
    [watch] = await connections.list_routines(session, [connection.id])
    monkeypatch.setattr(service, "install_on_runner", lambda *_: pytest.fail("reinstalled"))
    _unreachable(monkeypatch)
    raised = []
    monkeypatch.setattr(notification_service, "connection_changed", lambda *a, **k: raised.append(a))

    assert await sync_due(session) == 0
    assert await run_due_routines(session) == 0
    for call in (
        lambda: connections.sync(session, connection),
        lambda: connections.run_routine(session, connection, watch),
        lambda: connections.authorize_url(session, connection, user_id=ids[1]),
        lambda: connections.update_values(session, connection, name=None, values={"api_key": "sk_live_2"}),
        lambda: _connect(session, *ids),
    ):
        with pytest.raises(connections.PluginOff):
            await call()
    assert _kept(await _found(session, connection.id)) == before
    [watch] = await connections.list_routines(session, [connection.id])
    assert (watch.failures, watch.last_run_at, watch.last_error) == (0, None, None)
    assert (await session.scalars(select(PluginConnection.id))).all() == [connection.id]
    assert raised == []


@pytest.mark.asyncio
async def test_using_it_again_resumes_what_was_stopped(session: AsyncSession, ids, directory, offline, plugin_runner):
    connection = await _off(session, ids, directory)
    await _do(session, ids, "use_local")
    record = await _installed(session, ids[0])
    assert (record.source, record.enabled, record.public_commit) == ("local", True, None)
    again = await connections.sync(session, await _found(session, connection.id))
    assert (again.status, again.state["runs"], again.state["token"]) == ("active", 2, True)


@pytest.mark.asyncio
async def test_a_waiting_connection_is_skipped_and_never_fails(
    session: AsyncSession, ids, directory, catalog, plugin_runner, monkeypatch
):
    from app.tasks.plugin_tasks import run_due_routines, sync_due

    await _over_public(
        session, ids, directory, source_code=EXTRA_SOURCE, contributes=_contributes(extra=True, routine=True)
    )
    extra, _ = await _connect(session, *ids, integration="extra")
    await _do(session, ids, "disable")
    before = _kept(await _found(session, extra.id))
    with pytest.raises(connections.PluginOff):
        await connections.sync(session, extra)
    await sync_due(session)  # the shared connection may run; the waiting one must not
    assert await run_due_routines(session) == 0
    after = await _found(session, extra.id)
    assert _kept(after) == before and after.failures == 0 and after.last_error is None


@pytest.mark.asyncio
async def test_turning_it_off_leaves_categories_and_rules(session: AsyncSession, ids, directory, offline):
    plugin_id = data_plugins.PLUGIN
    (directory / "home").mkdir()
    path = directory / "home" / "securo-plugin.json"
    path.write_text(json.dumps(data_plugins.MANIFEST))
    await _do(session, ids, plugin_id=plugin_id)
    rules = select(Rule.name, Rule.is_active).where(Rule.source == plugin_id).order_by(Rule.name)
    before = (await session.execute(rules)).all()
    assert len(before) == 2
    plan = await _do(session, ids, "disable", plugin_id=plugin_id)
    assert plan.sync.delete == plan.sync.release == () and plan.code is None
    assert (await session.execute(rules)).all() == before
    await _do(session, ids, "use_local", plugin_id=plugin_id)
    assert (await session.execute(rules)).all() == before
    await _do(session, ids, "disable", plugin_id=plugin_id)
    await _do(session, ids, "remove", plugin_id=plugin_id)
    assert (await session.execute(rules)).all() == []


@pytest.mark.asyncio
async def test_off_is_an_answer_of_its_own_in_the_api(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, offline, plugin_runner
):
    provides = _contributes(routine=True)
    provides["integrations"][0]["provides"] = ["accounts", "transactions"]
    connection = await _off(session, ids, directory, contributes=provides)
    [listed] = (await client.get("/api/plugins/local", headers=auth_headers)).json()["plugins"]
    assert (listed["installed_source"], listed["enabled"]) == ("local", False)
    assert connection.bank_connection_id is not None
    base = f"/api/plugins/connections/{connection.id}"
    for path in (
        f"{base}/sync", f"{base}/routines/watch/run", f"{base}/authorize",
        f"/api/connections/{connection.bank_connection_id}/sync",
    ):
        response = await client.post(path, headers=auth_headers)
        assert response.status_code == 409, (path, response.text)
        assert response.json()["detail"].items() >= {"code": "plugin_off", "waiting": False}.items()
    [installed] = (await client.get("/api/plugins", headers=auth_headers)).json()
    assert (installed["source"], installed["enabled"], installed["public_version"]) == ("local", False, None)
    assert [i["key"] for i in installed["integrations"]] == ["keys", "signin"]  # its connections still have a name


@pytest.mark.asyncio
async def test_an_old_failure_is_no_problem_while_it_is_off(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    from app.models.notification import Notification
    from app.models.workspace import Workspace
    from app.services import notification_service

    _write(directory)
    await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    connection.status, connection.last_error, connection.failures = "error", "the service is down", 9
    await session.commit()
    workspace = await session.get_one(Workspace, ids[0])

    async def told() -> list[bool]:
        """Each notification about it, and whether it's still open, after the hourly run."""
        await notification_service._check_connections(session, workspace)
        await session.commit()
        rows = await session.scalars(
            select(Notification)
            .where(Notification.workspace_id == ids[0], Notification.kind == notification_service.CONNECTION_ERROR)
            .execution_options(populate_existing=True)
        )
        return [row.resolved_at is None for row in rows]

    assert await told() == [True]
    await _do(session, ids, "disable")
    assert await told() == [False]
    await _do(session, ids, "use_local")
    assert any(await told())


# --- The public version when there is none to go back to ----------------------------


@pytest.mark.asyncio
async def test_the_public_version_can_take_the_place_of_a_copy_that_is_off(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    _write(directory, version="1.3.0")
    local_plan = await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    await connections.sync(session, connection)
    with pytest.raises(service.PluginUnavailable, match="disable the local copy first"):
        await _plan(session, ids[0], source="catalog")
    await _do(session, ids, "disable")
    assert await _on_runner() == {local_plan.commit}
    with pytest.raises(service.PluginUnavailable, match="already installed"):
        await _plan(session, ids[0])
    await _do(session, ids, source="catalog")  # 1.0.0: a lower number than the copy's
    record = await _installed(session, ids[0])
    assert (record.source, record.enabled, record.version, record.public_commit) == ("catalog", True, "1.0.0", None)
    assert await _on_runner() == {V1}
    synced = await connections.sync(session, await _found(session, connection.id))
    assert (synced.state["runs"], synced.state["token"]) == (2, True)


@pytest.mark.asyncio
async def test_the_catalogs_version_replaces_one_that_cannot_come_back(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    _, connection = await _over_public(session, ids, directory)
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))
    with pytest.raises(service.PluginUnavailable, match="disable the local copy first"):
        await _plan(session, ids[0], source="catalog")
    await _lose_the_code()
    with pytest.raises(service.PublicVersionLost):
        await _plan(session, ids[0], "disable")
    await _do(session, ids, source="catalog")
    record = await _installed(session, ids[0])
    assert (record.source, record.commit, record.public_commit) == ("catalog", V2, None)
    assert (await connections.sync(session, await _found(session, connection.id))).status == "active"


# --- What a plugin that is off no longer offers -------------------------------------


@pytest.mark.asyncio
async def test_what_it_adds_to_the_library_goes_and_comes_back(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, offline, plugin_runner, test_user
):
    from app.agents.models.mcp_server import AgentMcpServer
    from app.agents.services import mcp_server_service
    from app.services import notification_service, plugin_report_service
    from tests.test_agent_mcp_servers import MANIFEST as SERVER
    from tests.test_theme_plugins import NEON
    from tests.test_widget_plugins import BY_CATEGORY

    contributes = {
        **_contributes(),
        "themes": [copy.deepcopy(NEON)],
        "reports": [{k: v for k, v in BY_CATEGORY.items() if k not in ("width", "period")}],
        "widgets": [copy.deepcopy(BY_CATEGORY)],
        "notifications": [{"key": "needs-review", "name": "Something to add by hand", "mode": "event"}],
        "mcp_servers": copy.deepcopy(SERVER["contributes"]["mcp_servers"]),
    }
    _write(directory, contributes=contributes, network=[*CODE_MANIFEST["network"], *SERVER["network"]])

    async def offered() -> dict[str, int]:
        [installed] = (await client.get("/api/plugins", headers=auth_headers)).json()
        servers = [s for s in await mcp_server_service.list_servers(session, ids[0]) if s.source == "plugin"]
        return {
            "themes": len(installed["themes"]), "reports": len(installed["reports"]),
            "widgets": len(installed["widgets"]), "servers": len(servers),
            "kinds": len(await notification_service.plugin_kinds(session, ids[0])),
        }

    everything = {"themes": 1, "reports": 1, "widgets": 1, "servers": 1, "kinds": 1}
    await _do(session, ids)
    server = await session.scalar(select(AgentMcpServer).where(AgentMcpServer.plugin_id == PLUGIN))
    assert server is not None
    await mcp_server_service.update(session, server, values={"api_key": "fc-key", "region": "eu"})
    test_user.theme = service.theme_id(PLUGIN, "neon")
    await session.commit()
    assert await offered() == everything
    key = BY_CATEGORY["key"]
    await plugin_report_service.installed_report(session, ids[0], PLUGIN, key, "widgets")

    preview = await _plan(session, ids[0], "disable")
    assert preview.themes is not None and [t["key"] for t in preview.themes["removed"]] == ["neon"]
    await _confirm(session, ids, preview)
    assert await offered() == dict.fromkeys(everything, 0)
    for kind in ("reports", "widgets"):
        with pytest.raises(plugin_report_service.PluginReportNotFound):
            await plugin_report_service.installed_report(session, ids[0], PLUGIN, key, kind)
    assert await mcp_server_service.clients_for(session, ids[0]) == []
    await session.refresh(test_user)
    assert test_user.theme is None

    back = await _plan(session, ids[0], "use_local")
    assert back.themes is not None and [t["key"] for t in back.themes["added"]] == ["neon"]
    await _confirm(session, ids, back)
    assert await offered() == everything
    [again] = (await session.scalars(select(AgentMcpServer).where(AgentMcpServer.plugin_id == PLUGIN))).all()
    assert again.id == server.id and mcp_server_service._open(again) == {"api_key": "fc-key", "region": "eu"}


# --- The API ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_folders_are_listed_apart_from_the_catalog(
    client: AsyncClient, auth_headers, viewer_auth_headers, directory, offline, plugin_runner
):
    (_write(directory) / "icon.png").write_bytes(PNG)
    assert (await client.get("/api/plugins/catalog", headers=auth_headers)).status_code == 502
    response = await client.get("/api/plugins/local", headers=viewer_auth_headers)
    assert response.status_code == 200, response.text
    [plugin] = response.json()["plugins"]
    assert (plugin["id"], plugin["source"], plugin["owner"], plugin["repository"]) == (PLUGIN, "local", "acme", None)
    assert plugin["icon_url"].startswith("data:image/png;base64,")
    assert (plugin["installed_version"], plugin["enabled"], plugin["update_available"]) == (None, True, False)
    assert plugin["installed_source"] is None


@pytest.mark.asyncio
async def test_only_an_administrator_is_told_what_is_wrong_with_a_folder(
    client: AsyncClient, session: AsyncSession, auth_headers, test_user, directory, offline
):
    _write(directory, "broken", version="one")
    assert (await client.get("/api/plugins/local", headers=auth_headers)).json() == {"plugins": [], "problems": []}
    test_user.is_superuser = True
    await session.commit()
    [problem] = (await client.get("/api/plugins/local", headers=auth_headers)).json()["problems"]
    assert problem["folder"] == "broken" and "version" in problem["reason"]
    assert str(directory) not in problem["reason"]


@pytest.mark.asyncio
async def test_with_no_directory_the_list_is_empty(client: AsyncClient, auth_headers, offline):
    response = await client.get("/api/plugins/local", headers=auth_headers)
    assert (response.status_code, response.json()) == (200, {"plugins": [], "problems": []})


@pytest.mark.asyncio
async def test_while_plugins_are_off_the_folders_are_not_listed(client: AsyncClient, auth_headers, directory, monkeypatch):
    monkeypatch.delenv("PLUGINS_ENABLED", raising=False)
    assert (await client.get("/api/plugins/local", headers=auth_headers)).status_code == 404


def test_access_tokens_never_reach_the_folders():
    assert required_scope("GET", "/api/plugins/local") is None


@pytest.mark.asyncio
async def test_the_source_picks_which_copy_the_api_reads_and_installs(
    client: AsyncClient, auth_headers, viewer_auth_headers, directory, catalog, plugin_runner
):
    _write(directory, version="1.3.0")
    path = f"/api/plugins/{PLUGIN}"

    async def shown(**params) -> tuple[str, str]:
        body = (await client.get(path, params=params, headers=auth_headers)).json()["plugin"]
        return body["source"], body["version"]

    assert await shown() == ("local", "1.3.0")
    assert await shown(source="catalog") == ("catalog", "1.0.0")

    params = {"action": "install", "source": "catalog"}
    plan = (await client.get(f"{path}/plan", params=params, headers=auth_headers)).json()
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"], "source": "catalog"}
    assert (await client.post(f"{path}/apply", json=body, headers=viewer_auth_headers)).status_code == 403
    assert (await client.post(f"{path}/apply", json=body, headers=auth_headers)).status_code == 200
    [installed] = (await client.get("/api/plugins", headers=auth_headers)).json()
    assert (installed["source"], installed["version"]) == ("catalog", "1.0.0")
    for path_ in ("local", "catalog"):
        listed = (await client.get(f"/api/plugins/{path_}", headers=auth_headers)).json()
        [entry] = listed["plugins"] if path_ == "local" else listed
        assert (entry["source"], entry["installed_source"]) == (path_, "catalog")
    assert await shown() == ("catalog", "1.0.0")


@pytest.mark.asyncio
async def test_a_lost_public_version_has_a_code_of_its_own(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, catalog, plugin_runner
):
    await _over_public(session, ids, directory)
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))
    await _lose_the_code()
    response = await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "disable"}, headers=auth_headers)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "public_version_lost" and "1.0.0" in response.json()["detail"]["message"]


# --- What belongs to the copy that isn't in use -------------------------------------

_DATA_ONLY = {"categories": [{"key": "fees", "name": "Fees"}]}


def _without_code(manifest: dict[str, Any]) -> None:
    for key in ("runtime", "network", "api_scopes"):
        manifest.pop(key, None)
    manifest["contributes"] = copy.deepcopy(_DATA_ONLY)


@pytest.mark.asyncio
@pytest.mark.parametrize("public_has_code", [False, True], ids=["public-is-data", "local-is-data"])
async def test_only_the_owner_removes_what_waits_for_the_other_copy(
    session: AsyncSession, ids, directory, catalog, plugin_runner, public_has_code
):
    """The copy in use brings only data, so removing it looks harmless, and would take the other's connections."""
    provides = _contributes()
    provides["integrations"][0]["provides"] = ["accounts", "transactions"]
    if public_has_code:
        catalog.manifests[V1]["contributes"] = provides
        await _do(session, ids, source="catalog")
        connection, _ = await _connect(session, *ids)
        path = _write(directory, version="1.3.0") / "securo-plugin.json"
        manifest = json.loads(path.read_text())
        _without_code(manifest)
        path.write_text(json.dumps(manifest))
        await _do(session, ids, "use_local")
    else:
        _without_code(catalog.manifests[V1])
        await _do(session, ids, source="catalog")
        _write(directory, version="1.3.0", contributes=provides)
        await _do(session, ids, "use_local")
        connection, _ = await _connect(session, *ids)
        await _do(session, ids, "disable")

    preview = await _plan(session, ids[0], "remove")
    assert preview.code is not None
    assert (preview.code.connections, preview.code.unlinks, preview.code.runs_code) == (1, 1, False)
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, preview, is_owner=False)
    assert await _reload(session, connection.id) is not None
    await _confirm(session, ids, preview)
    assert await _reload(session, connection.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("only_in", ["catalog", "local"])
async def test_the_keys_of_a_server_only_one_copy_has_survive_the_moves(
    session: AsyncSession, ids, directory, catalog, plugin_runner, only_in
):
    from app.agents.models.mcp_server import AgentMcpServer
    from app.agents.services import mcp_server_service
    from tests.test_agent_mcp_servers import MANIFEST as SERVER

    with_server: dict[str, Any] = {
        "contributes": {**_contributes(), "mcp_servers": copy.deepcopy(SERVER["contributes"]["mcp_servers"])},
        "network": [*CODE_MANIFEST["network"], *SERVER["network"]],
    }
    if only_in == "catalog":
        catalog.manifests[V1].update(with_server)
    await _do(session, ids, source="catalog")
    _write(directory, version="1.3.0", **(with_server if only_in == "local" else {}))

    async def listed() -> int:
        return len([s for s in await mcp_server_service.list_servers(session, ids[0]) if s.source == "plugin"])

    if only_in == "local":
        await _do(session, ids, "use_local")
    [server] = (await session.scalars(select(AgentMcpServer).where(AgentMcpServer.plugin_id == PLUGIN))).all()
    await mcp_server_service.update(session, server, values={"api_key": "fc-key", "region": "eu"})
    there, back = ("disable", "use_local") if only_in == "local" else ("use_local", "disable")

    preview = await _plan(session, ids[0], there)
    assert preview.code is not None and not preview.code.removed_mcp_servers
    await _confirm(session, ids, preview)
    assert await listed() == 0 and await mcp_server_service.clients_for(session, ids[0]) == []
    await _do(session, ids, back)
    assert await listed() == 1
    [again] = (await session.scalars(select(AgentMcpServer).where(AgentMcpServer.plugin_id == PLUGIN))).all()
    assert again.id == server.id and mcp_server_service._open(again) == {"api_key": "fc-key", "region": "eu"}


@pytest.mark.asyncio
async def test_a_waiting_connection_is_no_problem_to_act_on(
    session: AsyncSession, ids, directory, catalog, plugin_runner, monkeypatch
):
    from app.models.workspace import Workspace
    from app.services import notification_service

    _, shared = await _over_public(session, ids, directory, contributes=_contributes(extra=True))
    extra, _ = await _connect(session, *ids, integration="extra")
    await _do(session, ids, "disable")
    for connection in (await _found(session, extra.id), await _found(session, shared.id)):
        connection.status, connection.last_error, connection.failures = "error", "the service is down", 9
    await session.commit()
    seen: list[Any] = []

    async def reconcile(_session, _workspace, _kind, wanted, **_kwargs):
        seen.extend(wanted)

    monkeypatch.setattr(notification_service, "_reconcile", reconcile)
    await notification_service._check_connections(session, await session.get_one(Workspace, ids[0]))
    assert {w.data["connection_id"] for w in seen} == {str(shared.id)}


@pytest.mark.asyncio
async def test_a_theme_goes_when_the_other_workspace_has_the_plugin_off_too(
    session: AsyncSession, ids, directory, offline, test_user
):
    from tests.test_theme_plugins import NEON

    plugin_id = data_plugins.PLUGIN
    (directory / "home").mkdir()
    (directory / "home" / "securo-plugin.json").write_text(
        json.dumps({**data_plugins.MANIFEST, "contributes": {"themes": [NEON]}})
    )
    other = (await _second_workspace(session, ids[1]), ids[1])
    for workspace in (ids, other):
        await _do(session, workspace, plugin_id=plugin_id)
    test_user.theme = service.theme_id(plugin_id, "neon")
    await session.commit()
    await _do(session, ids, "disable", plugin_id=plugin_id)
    await session.refresh(test_user)
    assert test_user.theme is not None  # the other workspace still offers it
    await _do(session, other, "disable", plugin_id=plugin_id)
    await session.refresh(test_user)
    assert test_user.theme is None


@pytest.mark.asyncio
async def test_a_call_that_fails_as_the_plugin_is_turned_off_is_no_failure(
    session: AsyncSession, ids, directory, offline, plugin_runner, monkeypatch
):
    _write(directory, contributes=_contributes(routine=True))
    await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    before = _kept(await _found(session, connection.id))
    [watch] = await connections.list_routines(session, [connection.id])

    async def turned_off_meanwhile(self, *args: Any, **kwargs: Any) -> None:
        await session.execute(update(WorkspacePlugin).values(enabled=False))
        await session.commit()
        raise runner.PluginCallFailed("HTTPError", "401: the token was revoked")

    monkeypatch.setattr(runner.RunnerClient, "call", turned_off_meanwhile)
    for run in (lambda: connections.sync(session, connection), lambda: connections.run_routine(session, connection, watch)):
        await session.execute(update(WorkspacePlugin).values(enabled=True))
        await session.commit()
        with pytest.raises(connections.PluginOff):
            await run()
    after = await _found(session, connection.id)
    assert _kept(after) == before and after.failures == 0 and after.last_error is None
    assert (watch.failures, watch.last_error) == (0, None)


# --- What changes between a preview, a call and their end ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["sync", "routine"])
async def test_a_call_that_ends_after_the_plugin_was_used_again_keeps_the_new_token(
    session: AsyncSession, ids, directory, offline, plugin_runner, monkeypatch, what
):
    """The call began with a token that was revoked while it ran: what it hands back never brings that one back."""
    _write(directory, contributes=_contributes(routine=True))
    await _do(session, ids)
    connection, _ = await _connect(session, *ids)
    [watch] = await connections.list_routines(session, [connection.id])
    old = connections.vault.unseal(connection.secrets)["__securo_api_token"]

    async def meanwhile(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        for action in ("disable", "use_local"):
            await _do(session, ids, action)
        return {"secrets": {"refreshed": "yes"}, "state": {}}

    monkeypatch.setattr(runner.RunnerClient, "call", meanwhile)
    await (connections.sync(session, connection) if what == "sync" else connections.run_routine(session, connection, watch))
    after = await _found(session, connection.id)
    secrets = connections.vault.unseal(after.secrets)
    assert secrets["refreshed"] == "yes" and secrets["api_key"] == "sk_live_1"
    assert secrets["__securo_api_token"] != old
    token = await session.get_one(AccessToken, after.access_token_id, populate_existing=True)
    assert token.revoked_at is None and secrets["__securo_api_token"].startswith(token.token_prefix)


@pytest.mark.asyncio
async def test_a_preview_is_only_good_for_the_copy_it_was_made_for(
    session: AsyncSession, ids, directory, offline, plugin_runner
):
    """Another copy, with a server of its own, was installed and set up since: confirming would take that away."""
    from app.agents.models.mcp_server import AgentMcpServer
    from app.agents.services import mcp_server_service
    from app.plugins.sync import SyncPlanChanged
    from tests.test_agent_mcp_servers import MANIFEST as SERVER

    _write(directory)
    await _do(session, ids)
    _write(directory, source=EDITED)
    stale = await _plan(session, ids[0], "update")
    _write(
        directory,
        contributes={**_contributes(), "mcp_servers": copy.deepcopy(SERVER["contributes"]["mcp_servers"])},
        network=[*CODE_MANIFEST["network"], *SERVER["network"]],
    )
    await _do(session, ids, "update")
    server = await session.scalar(select(AgentMcpServer).where(AgentMcpServer.plugin_id == PLUGIN))
    assert server is not None
    await mcp_server_service.update(session, server, values={"api_key": "fc-key", "region": "eu"})

    _write(directory, source=EDITED)
    with pytest.raises(SyncPlanChanged):
        await _confirm(session, ids, stale)
    [kept] = (await session.scalars(select(AgentMcpServer).where(AgentMcpServer.plugin_id == PLUGIN))).all()
    assert mcp_server_service._open(kept) == {"api_key": "fc-key", "region": "eu"}


@pytest.mark.asyncio
async def test_a_public_version_recorded_without_its_manifest_is_one_that_cannot_come_back(
    session: AsyncSession, ids, directory, data_catalog
):
    plugin_id = data_plugins.PLUGIN
    await _do(session, ids, source="catalog", plugin_id=plugin_id)
    (await _installed(session, ids[0])).manifest = None
    await session.commit()
    (directory / "home").mkdir()
    (directory / "home" / "securo-plugin.json").write_text(json.dumps(data_plugins.MANIFEST))
    await _do(session, ids, "use_local", plugin_id=plugin_id)
    with pytest.raises(service.PublicVersionLost):
        await _plan(session, ids[0], "disable", plugin_id=plugin_id)
    await _do(session, ids, source="catalog", plugin_id=plugin_id)
    record = await _installed(session, ids[0])
    assert (record.source, record.manifest is not None) == ("catalog", True)


# --- What stays in sight ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["deleted", "broken", "no-directory"])
async def test_an_installed_copy_stays_listed_without_its_folder(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, offline, plugin_runner, monkeypatch, why
):
    folder = _write(directory, version="1.3.0")
    await _do(session, ids)
    if why == "deleted":
        shutil.rmtree(folder)
    elif why == "broken":
        (folder / "securo-plugin.json").write_text("{")
    else:
        monkeypatch.setattr(get_settings(), "plugins_local_dir", "")

    async def listed() -> dict[str, Any]:
        [plugin] = (await client.get("/api/plugins/local", headers=auth_headers)).json()["plugins"]
        return plugin

    plugin = await listed()
    assert (plugin["id"], plugin["version"], plugin["source"], plugin["folder_missing"]) == (PLUGIN, "1.3.0", "local", True)
    assert (plugin["installed_version"], plugin["enabled"], plugin["update_available"]) == ("1.3.0", True, False)
    assert plugin["name"] == {"en": "Ledger"} and plugin["contributes"] == {"integrations": 2}
    await _do(session, ids, "disable")
    assert (await listed())["enabled"] is False
    await _do(session, ids, "remove")
    assert (await client.get("/api/plugins/local", headers=auth_headers)).json()["plugins"] == []


@pytest.mark.asyncio
async def test_a_public_plugin_is_not_listed_among_the_folders(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, catalog, plugin_runner
):
    await _do(session, ids, source="catalog")
    assert (await client.get("/api/plugins/local", headers=auth_headers)).json()["plugins"] == []
    _write(directory, version="1.3.0")
    [plugin] = (await client.get("/api/plugins/local", headers=auth_headers)).json()["plugins"]
    assert plugin["folder_missing"] is False


@pytest.mark.asyncio
async def test_a_waiting_connection_still_says_what_it_is(
    client: AsyncClient, session: AsyncSession, ids, auth_headers, directory, catalog, plugin_runner
):
    """Its integration is only in the other copy's manifest: its name and its bank are still its own."""
    contributes = _contributes(extra=True)
    contributes["integrations"][-1]["provides"] = ["accounts", "transactions"]
    await _over_public(session, ids, directory, contributes=contributes)
    await _connect(session, *ids, integration="extra")

    async def shown() -> dict[str, tuple[Any, bool]]:
        rows = (await client.get("/api/plugins/connections", headers=auth_headers)).json()
        return {row["integration"]: (row["integration_name"], row["syncs_as_bank"]) for row in rows}

    await _do(session, ids, "disable")
    assert await shown() == {"keys": (None, False), "extra": ({"en": "Extra"}, True)}
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))
    await _do(session, ids, "update")
    assert (await shown())["extra"] == ({"en": "Extra"}, True)
    await _do(session, ids, "use_local")
    assert (await shown())["extra"] == (None, True)


# --- The scripts a plugin draws its widgets with (ADR 0114) -------------------------


@pytest.mark.asyncio
async def test_the_remembered_version_keeps_the_scripts_it_draws_with(
    session: AsyncSession, ids, directory, catalog, plugin_runner
):
    """Each copy is served its own, and going back needs neither the package nor the catalog."""
    from app.plugins import scripts

    catalog.manifests[V1], catalog.archives[V1] = custom_widgets._manifest(), custom_widgets._archive()
    await _do(session, ids, source="catalog")
    folder = directory / "savings"
    shutil.copytree(custom_widgets.EXAMPLE, folder)
    (folder / "securo-plugin.json").write_text(json.dumps(custom_widgets._manifest(version="1.3.0")))
    (folder / "widget.js").write_text("// edited\n" + custom_widgets.SCRIPT.decode())

    async def drawn(commit: str) -> bytes | None:
        """What the workspace gets of the script kept for that copy."""
        kept = await scripts.checksums(session, PLUGIN, commit)
        return await scripts.get(session, ids[0], kept["calculator"]) if kept else None

    local_commit = (await _do(session, ids, "use_local")).commit
    assert local_commit is not None
    assert ((await drawn(local_commit)) or b"").startswith(b"// edited")
    assert await drawn(V1) is None and await scripts.checksums(session, PLUGIN, V1)  # kept, not in use
    catalog.publish(V2, lambda m: m.update(version="1.2.0"))  # and 1.0.0 is no longer listed
    await _do(session, ids, "disable")
    assert await drawn(V1) == custom_widgets.SCRIPT
    assert await scripts.checksums(session, PLUGIN, local_commit) == {}


@pytest.mark.asyncio
async def test_a_plugin_that_is_off_serves_no_script(session: AsyncSession, ids, directory, offline, plugin_runner):
    from app.plugins import scripts

    shutil.copytree(custom_widgets.EXAMPLE, directory / "savings")
    (directory / "savings" / "securo-plugin.json").write_text(json.dumps(custom_widgets._manifest()))
    await _do(session, ids)
    assert await scripts.get(session, ids[0], custom_widgets.SHA256) == custom_widgets.SCRIPT
    await _do(session, ids, "disable")
    assert await scripts.get(session, ids[0], custom_widgets.SHA256) is None
    await _do(session, ids, "use_local")
    assert await scripts.get(session, ids[0], custom_widgets.SHA256) == custom_widgets.SCRIPT


# --- What the copy that is no longer in use leaves ----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["sync", "routine"])
@pytest.mark.parametrize("shared", [False, True], ids=["only-local", "in-both"])
@pytest.mark.parametrize(
    "failure",
    [runner.PluginCallFailed("AuthError", "401: the token was revoked"), runner.RunnerRefused("not installed", 400)],
    ids=["call-failed", "code-gone"],
)
async def test_a_failure_of_the_copy_that_was_replaced_is_not_the_connections(
    session: AsyncSession, ids, directory, catalog, plugin_runner, monkeypatch, what, shared, failure
):
    """Its token went with the copy, so a call still running can only fail; that says nothing of the connection."""
    contributes = _contributes(extra=True, routine=True)
    if shared:
        catalog.manifests[V1]["contributes"] = copy.deepcopy(contributes)
    catalog.manifests[V1].pop("api_scopes")
    await _over_public(session, ids, directory, source_code=EXTRA_SOURCE, contributes=contributes)
    connection, _ = await _connect(session, *ids, integration="extra")
    before = _kept(await _found(session, connection.id))
    [watch] = await connections.list_routines(session, [connection.id])

    async def replaced_meanwhile(self, *args: Any, **kwargs: Any) -> None:
        await _do(session, ids, "disable")
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(runner.RunnerClient, "call", replaced_meanwhile)
        if what == "routine" and shared:
            assert await connections.run_routine(session, connection, watch) == "busy"
        else:
            expected = connections.ConnectionBusy if shared else connections.PluginOff
            with pytest.raises(expected):
                await (
                    connections.sync(session, connection)
                    if what == "sync"
                    else connections.run_routine(session, connection, watch)
                )
    after = await _found(session, connection.id)
    assert (after.status, after.failures, after.last_error) == (before["status"], 0, None)
    [watch] = await connections.list_routines(session, [connection.id])
    assert (watch.failures, watch.last_error) == (0, None)


@pytest.mark.asyncio
async def test_only_the_owner_removes_the_keys_of_a_server_that_waits(session: AsyncSession, ids, directory, data_catalog):
    """Neither the public copy in use nor any connection says so: only the server kept for the other copy does."""
    from app.agents.models.mcp_server import AgentMcpServer
    from app.agents.services import mcp_server_service
    from tests.test_agent_mcp_servers import MANIFEST as SERVER

    plugin_id = data_plugins.PLUGIN
    await _do(session, ids, source="catalog", plugin_id=plugin_id)
    (directory / "home").mkdir()
    (directory / "home" / "securo-plugin.json").write_text(json.dumps({**SERVER, "id": plugin_id, "version": "2.0.0"}))
    await _do(session, ids, "use_local", plugin_id=plugin_id)
    query = select(AgentMcpServer).where(AgentMcpServer.plugin_id == plugin_id)
    [server] = (await session.scalars(query)).all()
    await mcp_server_service.update(session, server, values={"api_key": "fc-key", "region": "eu"})
    await _do(session, ids, "disable", plugin_id=plugin_id)
    data_catalog.publish(V2, lambda m: m.update(version="1.1.0"))
    update_plan = await _plan(session, ids[0], "update", plugin_id=plugin_id)
    assert update_plan.code is None  # it keeps the server, so there is nothing to agree to
    await _confirm(session, ids, update_plan, is_owner=False)

    preview = await _plan(session, ids[0], "remove", plugin_id=plugin_id)
    assert preview.code is not None
    assert [s["name"] for s in preview.code.removed_mcp_servers or []] == [{"en": "Firecrawl"}]
    with pytest.raises(service.PluginForbidden):
        await _confirm(session, ids, preview, is_owner=False)
    assert len((await session.scalars(query)).all()) == 1
    await _confirm(session, ids, preview)
    assert (await session.scalars(query)).all() == []
