"""Choice fields of a plugin's connection form (ADR 0112)."""
from __future__ import annotations

import copy
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from app.models.plugin_connection import PluginConnection
from app.plugins import connections, vault
from app.plugins.manifest import parse_manifest
from tests import test_code_plugins as code_plugins
from tests.test_code_plugins import PLUGIN, V1, V2, _apply, _tarball

catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
sync_locks = code_plugins.sync_locks
ids = code_plugins.ids
states = code_plugins.states

SOURCE = '''
class Plugin:
    def sync(self, params, context):
        return {"state": {"got": dict(context.config), "calls": params["state"].get("calls", 0) + 1}}

plugin = Plugin()
'''

ACCOUNTS = {
    "key": "accounts",
    "label": {"en": "Accounts", "pt-BR": "Contas"},
    "type": "choice",
    "options": [
        {"value": "all", "label": {"en": "All accounts", "pt-BR": "Todas as contas"}},
        {"value": "personal", "label": "Personal"},
        {"value": "business", "label": "Business"},
    ],
    "default": "all",
}
REGION = {
    "key": "region",
    "label": "Region",
    "type": "choice",
    "required": False,
    "options": [{"value": "eu", "label": "Europe"}, {"value": "us", "label": "United States"}],
}
TOKEN = {"key": "token", "label": "Token", "secret": True}
VALUES = {"token": "hunter22", "accounts": "personal", "region": "eu"}


def _manifest(*fields: dict[str, Any]) -> dict[str, Any]:
    manifest = copy.deepcopy(code_plugins.MANIFEST)
    manifest["contributes"] = {
        "integrations": [
            {
                "key": "bank",
                "name": "Bank",
                "auth": "credentials",
                "fields": copy.deepcopy(list(fields or (TOKEN, ACCOUNTS, REGION))),
                "sync_minutes": 60,
            }
        ]
    }
    return manifest


@pytest.fixture
def installed(catalog, plugin_runner):
    catalog.manifests[V1] = _manifest()
    catalog.archives[V1] = _tarball(SOURCE)
    return catalog


async def _connect(session, ids_, values: dict[str, Any] = VALUES) -> PluginConnection:
    workspace_id, user_id = ids_
    connection, _ = await connections.create(
        session, workspace_id=workspace_id, user_id=user_id, can_write=True, plugin_id=PLUGIN,
        integration_key="bank", name="", lang="en", values=values,
    )
    return connection


async def _update_plugin(session, ids_, installed, change) -> None:
    def newer(manifest):
        manifest["version"] = "1.1.0"
        change(manifest["contributes"]["integrations"][0]["fields"])

    installed.publish(V2, newer)
    installed.archives[V2] = _tarball(SOURCE + "\n# v2")
    await _apply(session, *ids_, "update")


# --- The manifest -------------------------------------------------------------


def test_a_field_can_be_a_choice():
    _, accounts, region = parse_manifest(_manifest()).contributes.integrations[0].fields
    assert accounts.option_values == ["all", "personal", "business"]
    assert accounts.default == "all" and region.default is None
    assert accounts.options[1].label == {"en": "Personal"}


def test_a_manifest_with_choices_reads_back_as_stored():
    manifest = parse_manifest(_manifest())
    assert parse_manifest(manifest.model_dump(mode="json")) == manifest


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda f: f.update(options=[]), "a choice needs options"),
        (lambda f: f["options"].append({"value": "all", "label": "Again"}), "option values must be unique"),
        (lambda f: f.update(default="savings"), "its default must be one of its options"),
        (lambda f: f.update(secret=True), "a choice can't be secret"),
        (lambda f: f["options"].append({"value": " all", "label": "Spaced"}), "value"),
        (lambda f: f["options"].append({"value": "", "label": "Blank"}), "value"),
        (lambda f: f["options"].append({"value": "other"}), "label"),
        (lambda f: f.update(accept=[".pdf"]), "accept and max_kb are for a file field"),
        (lambda f: f.update(type="text"), "options and default are for a choice field"),
        (lambda f: (f.update(type="text"), f.pop("options")), "options and default are for a choice field"),
    ],
    ids=["no-options", "repeated-value", "unknown-default", "secret", "spaced-value", "blank-value", "no-label",
         "file-options", "options-on-text", "default-on-text"],
)
def test_choices_that_break_the_rules_are_refused(change, message):
    manifest = _manifest()
    change(manifest["contributes"]["integrations"][0]["fields"][1])
    with pytest.raises(ValidationError, match=message):
        parse_manifest(manifest)


# --- Saving -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_plugin_gets_the_value_chosen(session, ids, installed):
    await _apply(session, *ids)
    connection = await _connect(session, ids)
    assert connection.config == {"accounts": "personal", "region": "eu"}
    await connections.sync(session, connection)
    assert connection.status == "active", connection.last_error
    assert connection.state["got"] == {"accounts": "personal", "region": "eu"}


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"accounts": "Personal"}, "accounts must be one of: all, personal, business"),
        ({"accounts": ["personal"]}, "accounts must be one of"),
        ({"accounts": {"name": "x", "content": "eA=="}}, "accounts must be one of"),
        ({"region": "asia"}, "region must be one of: eu, us"),
        ({"accounts": ""}, "accounts is required"),
    ],
    ids=["label-instead-of-value", "list", "file", "optional", "blank-required"],
)
@pytest.mark.asyncio
async def test_a_value_that_isnt_offered_is_refused(session, ids, installed, values, message):
    await _apply(session, *ids)
    with pytest.raises(connections.PluginConnectionError, match=message):
        await _connect(session, ids, {**VALUES, **values})
    connection = await _connect(session, ids)
    with pytest.raises(connections.PluginConnectionError, match=message):
        await connections.update_values(session, connection, name=None, values=values)
    assert connection.config == {"accounts": "personal", "region": "eu"}


@pytest.mark.asyncio
async def test_the_default_isnt_filled_in_for_a_client_that_leaves_the_choice_out(session, ids, installed):
    await _apply(session, *ids)
    with pytest.raises(connections.PluginConnectionError, match="accounts is required"):
        await _connect(session, ids, {"token": "hunter22"})


@pytest.mark.asyncio
async def test_a_choice_is_changed_kept_or_cleared(session, ids, installed):
    await _apply(session, *ids)
    connection = await _connect(session, ids)

    _, changed = await connections.update_values(session, connection, name=None, values={"accounts": "business"})
    assert changed and connection.config == {"accounts": "business", "region": "eu"}

    # What the form shows, sent again: nothing changed.
    _, changed = await connections.update_values(
        session, connection, name="Renamed", values={"accounts": "business", "region": "eu", "token": ""}
    )
    assert not changed and connection.name == "Renamed"

    # "None" clears it; a blank secret still keeps its value.
    _, changed = await connections.update_values(session, connection, name=None, values={"region": "", "token": ""})
    assert changed and connection.config == {"accounts": "business"}
    assert connection.status == "pending"
    assert vault.unseal(connection.secrets)["token"] == "hunter22"

    # None again is no change.
    _, changed = await connections.update_values(session, connection, name=None, values={"region": ""})
    assert not changed


# --- An update that takes the choice away ------------------------------------------


@pytest.mark.asyncio
async def test_a_choice_an_update_removed_never_reaches_the_plugin(session, ids, installed):
    await _apply(session, *ids)
    connection = await _connect(session, ids)
    await connections.sync(session, connection)
    assert connection.state["calls"] == 1

    await _update_plugin(session, ids, installed, lambda fields: fields[1]["options"].pop(1))
    await connections.sync(session, connection)
    assert connection.status == "error"
    assert "Accounts" in (connection.last_error or "") and "choose again" in (connection.last_error or "")
    assert connection.state["calls"] == 1  # the plugin didn't run

    # Saving without choosing is refused; choosing brings it back.
    with pytest.raises(connections.PluginConnectionError, match="accounts must be one of: all, business"):
        await connections.update_values(session, connection, name=None, values={})
    _, changed = await connections.update_values(session, connection, name=None, values={"accounts": "business"})
    assert changed and connection.status == "pending"
    await connections.sync(session, connection)
    assert connection.status == "active" and connection.state["got"]["accounts"] == "business"


@pytest.mark.asyncio
async def test_a_text_field_that_becomes_a_choice_keeps_only_values_it_offers(session, ids, installed):
    text = {"key": "accounts", "label": "Accounts"}
    installed.manifests[V1] = _manifest(TOKEN, text)
    await _apply(session, *ids)
    fits = await _connect(session, ids, {"token": "hunter22", "accounts": "business"})
    typo = await _connect(session, ids, {"token": "hunter22", "accounts": "Bussiness"})

    await _update_plugin(session, ids, installed, lambda fields: fields.__setitem__(1, copy.deepcopy(ACCOUNTS)))
    await connections.sync(session, fits)
    await connections.sync(session, typo)
    assert fits.status == "active" and fits.state["got"] == {"accounts": "business"}
    assert typo.status == "error" and "choose again" in (typo.last_error or "")


# --- The API --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_api_describes_the_choice_and_refuses_another_value(
    client: AsyncClient, auth_headers: dict, session, ids, installed
):
    await _apply(session, *ids)
    (plugin,) = (await client.get("/api/plugins", headers=auth_headers)).json()
    field = plugin["integrations"][0]["fields"][1]
    assert (field["type"], field["default"]) == ("choice", "all")
    assert field["options"][0] == {"value": "all", "label": {"en": "All accounts", "pt-BR": "Todas as contas"}}

    refused = await client.post(
        "/api/plugins/connections",
        json={"plugin_id": PLUGIN, "integration": "bank", "values": {**VALUES, "accounts": "savings"}},
        headers=auth_headers,
    )
    assert refused.status_code == 422
    assert refused.json()["detail"] == "accounts must be one of: all, personal, business"


# --- Secrets, routines and sign-in ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_secret_text_field_that_becomes_a_choice_is_asked_for_again(session, ids, installed):
    installed.manifests[V1] = _manifest(TOKEN, {"key": "accounts", "label": "Accounts", "secret": True})
    await _apply(session, *ids)
    connection = await _connect(session, ids, {"token": "hunter22", "accounts": "business"})
    await _update_plugin(session, ids, installed, lambda fields: fields.__setitem__(1, copy.deepcopy(ACCOUNTS)))

    await connections.sync(session, connection)
    assert connection.status == "error" and "choose again" in (connection.last_error or "")
    assert "business" not in (connection.last_error or "")

    await connections.update_values(session, connection, name=None, values={"accounts": "personal"})
    assert "accounts" not in vault.unseal(connection.secrets)
    await connections.sync(session, connection)
    assert connection.status == "active" and connection.state["got"] == {"accounts": "personal"}


@pytest.mark.asyncio
async def test_a_routine_doesnt_run_with_a_removed_choice(session, ids, installed):
    manifest = _manifest()
    manifest["contributes"]["integrations"][0]["routines"] = [{"key": "send", "name": "Send", "every_minutes": 15}]
    installed.manifests[V1] = manifest
    await _apply(session, *ids)
    connection = await _connect(session, ids)
    await _update_plugin(session, ids, installed, lambda fields: fields[1]["options"].pop(1))
    routine = await connections.get_routine(session, connection, "send")
    await connections.run_routine(session, connection, routine)
    assert "choose again" in (routine.last_error or "") and routine.failures == 1


@pytest.mark.asyncio
async def test_a_sign_in_connection_takes_another_choice_without_signing_in_again(
    session, ids, installed, states, monkeypatch
):
    manifest = _manifest()
    manifest["contributes"]["integrations"][0]["auth"] = "oauth"
    installed.manifests[V1] = manifest

    async def link(*args, **kwargs):
        return "https://bank.example/sign-in"

    with monkeypatch.context() as patched:
        patched.setattr(connections, "authorize_url", link)
        await _apply(session, *ids)
        connection = await _connect(session, ids)

    # Before the sign-in, a choice changes nothing about needing it.
    await connections.update_values(session, connection, name=None, values={"accounts": "all"})
    assert connection.status == "needs_auth"

    connection.status = "active"
    await session.commit()
    await connections.update_values(session, connection, name=None, values={"accounts": "personal"})
    assert connection.status == "pending"

    # Other values are proved by signing in.
    connection.status = "active"
    await session.commit()
    await connections.update_values(session, connection, name=None, values={"accounts": "all", "token": "another1"})
    assert connection.status == "active"

    await connections.update_values(session, connection, name=None, values={"accounts": "personal"})
    await _update_plugin(session, ids, installed, lambda fields: fields[1]["options"].pop(1))
    with pytest.raises(connections.PluginConnectionError, match="choose again"):
        await connections.authorize_url(session, connection, user_id=ids[1])


async def _with_a_sealed_value(session, ids_, installed, choice) -> PluginConnection:
    """A connection whose secret text field, holding "business" or "eu", an update turned into `choice`."""
    key = choice["key"]
    installed.manifests[V1] = _manifest(TOKEN, {"key": key, "label": "Before", "secret": True})
    await _apply(session, *ids_)
    value = "business" if key == "accounts" else "eu"
    connection = await _connect(session, ids_, {"token": "hunter22", key: value})
    await _update_plugin(session, ids_, installed, lambda fields: fields.__setitem__(1, copy.deepcopy(choice)))
    await connections.sync(session, connection)
    assert connection.status == "error"
    return connection


@pytest.mark.asyncio
async def test_choosing_the_value_a_secret_field_held_is_a_change(session, ids, installed):
    connection = await _with_a_sealed_value(session, ids, installed, ACCOUNTS)
    _, changed = await connections.update_values(session, connection, name=None, values={"accounts": "business"})
    assert changed and connection.status == "pending"
    assert connection.last_error is None and connection.failures == 0
    assert connection.config == {"accounts": "business"} and "accounts" not in vault.unseal(connection.secrets)


@pytest.mark.asyncio
async def test_none_clears_what_a_secret_field_held(session, ids, installed):
    connection = await _with_a_sealed_value(session, ids, installed, REGION)
    _, changed = await connections.update_values(session, connection, name=None, values={"region": ""})
    assert changed and connection.status == "pending"
    assert connection.config == {} and "region" not in vault.unseal(connection.secrets)


@pytest.mark.parametrize("choice", [ACCOUNTS, REGION], ids=["required", "optional"])
@pytest.mark.asyncio
async def test_what_a_secret_field_held_is_never_moved_to_the_settings(session, ids, installed, choice):
    connection = await _with_a_sealed_value(session, ids, installed, choice)
    with pytest.raises(connections.PluginConnectionError, match="choose again"):
        await connections.update_values(session, connection, name="Renamed", values={})
    assert connection.config == {} and choice["key"] in vault.unseal(connection.secrets)


@pytest.mark.asyncio
async def test_choosing_what_a_secret_field_held_runs_a_sign_in_connection_too(session, ids, installed):
    connection = await _with_a_sealed_value(session, ids, installed, ACCOUNTS)
    record, _ = await connections._installed(session, connection.workspace_id, connection.plugin_id)
    manifest = copy.deepcopy(record.manifest)
    assert manifest is not None
    manifest["contributes"]["integrations"][0]["auth"] = "oauth"
    record.manifest = manifest
    await session.commit()
    await connections.update_values(session, connection, name=None, values={"accounts": "business"})
    assert connection.status == "pending" and connection.last_error is None


@pytest.mark.asyncio
async def test_a_choice_made_wins_over_a_secret_of_the_same_name(session, ids, installed):
    await _apply(session, *ids)
    connection = await _connect(session, ids)
    # The plugin may hand back a secret under any name, a choice's included.
    connection.secrets = vault.seal({**vault.unseal(connection.secrets), "accounts": "business"})
    await session.commit()
    _, changed = await connections.update_values(session, connection, name="Renamed", values={})
    assert not changed and connection.name == "Renamed"
    assert connection.config == {"accounts": "personal", "region": "eu"}
