"""The issuer interface, its registry and its switch (ADR 0109)."""
import dataclasses
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.access_token_scopes import required_scope
from app.core.config import Settings, get_settings
from app.fiscal_documents import registry
from app.fiscal_documents.contract import (
    Account,
    Environment,
    MissingData,
    Refused,
)
from tests.fiscal_fakes import InstantIssuer, QueuedIssuer, make_document
from tests.fiscal_issuer_contract import IssuerContract

URL = "/api/fiscal-documents/issuers"
BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def registered():
    """Both fakes in the registry, and out of it afterwards."""
    issuers = (InstantIssuer(), QueuedIssuer())
    for issuer in issuers:
        registry.register_issuer(issuer)
    yield issuers
    for issuer in issuers:
        registry.unregister_issuer(issuer.spec.key)


class TestInstantIssuer(IssuerContract):
    @pytest.fixture
    def issuer(self, registered):
        return registered[0]

    @pytest.fixture
    def account(self):
        return Account(environment=Environment.TEST)

    @pytest.fixture
    def document(self):
        return make_document()


class TestQueuedIssuer(IssuerContract):
    @pytest.fixture
    def issuer(self, registered):
        return registered[1]

    @pytest.fixture
    def account(self):
        return Account(Environment.TEST, {"branch": "main"}, {"access": "not-in-the-logs"})

    @pytest.fixture
    def document(self):
        return make_document()


# --- The registry ------------------------------------------------------------

def test_issuers_are_found_by_jurisdiction_and_document(registered):
    keys = {issuer.spec.key for issuer in registered}
    assert {i.spec.key for i in registry.issuers_for("xx")} == keys
    assert {i.spec.key for i in registry.issuers_for("XX", "service")} == keys
    assert registry.issuers_for("XX", "goods") == []
    assert registry.issuers_for("YY") == []


@pytest.mark.parametrize("jurisdiction", [None, ""])
def test_a_workspace_with_no_jurisdiction_has_no_issuer(registered, jurisdiction):
    assert registry.issuers_for(jurisdiction) == []


def test_a_key_belongs_to_one_issuer(registered):
    with pytest.raises(ValueError, match="already registered"):
        registry.register_issuer(InstantIssuer())


def test_an_unknown_key_is_said_so():
    with pytest.raises(registry.UnknownIssuer):
        registry.get_issuer("nobody")


@pytest.mark.parametrize(
    "changes",
    [
        {"key": ""},
        {"jurisdiction": "xx"},
        {"document_type": "Service"},
        {"environments": ()},
        {"config_fields": QueuedIssuer.spec.config_fields[:1] * 2},
    ],
)
def test_a_spec_that_does_not_add_up_is_refused(changes):
    class Broken(InstantIssuer):
        spec = dataclasses.replace(InstantIssuer.spec, **{"key": "broken", **changes})

    with pytest.raises(ValueError):
        registry.register_issuer(Broken())


def test_an_error_without_its_reason_is_a_mistake():
    with pytest.raises(ValueError):
        MissingData(())
    with pytest.raises(ValueError):
        Refused(())


# --- The route ---------------------------------------------------------------

@pytest.fixture
async def business(session, test_workspace):
    test_workspace.kind = "business"
    test_workspace.tax_jurisdiction = "XX"
    session.add(test_workspace)
    await session.commit()
    return test_workspace


async def test_the_workspace_sees_the_issuers_of_its_jurisdiction(
    client, auth_headers, business, registered
):
    response = await client.get(URL, headers=auth_headers)
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()}
    assert by_key.keys() == {"fake-instant", "fake-queued"}
    assert by_key["fake-instant"]["can_cancel"] is True
    assert by_key["fake-queued"]["config_fields"][1] == {
        "key": "access",
        "label": "Access key",
        "kind": "secret",
        "required": True,
        "choices": [],
    }


async def test_a_personal_workspace_does_not_know_the_route(client, auth_headers, registered):
    assert (await client.get(URL, headers=auth_headers)).status_code == 404


def test_no_access_token_opens_the_route():
    assert required_scope("GET", URL) is None


# --- The switch --------------------------------------------------------------

_SCRIPT = """
import json, sys
from app.main import app
from app.worker import celery_app
celery_app.loader.import_default_modules()
print(json.dumps({
    "routes": [p for p in app.openapi()["paths"] if p.startswith("/api/fiscal-documents")],
    "modules": [m for m in sys.modules if "fiscal_document" in m and m != "app.models.fiscal_document"],
    "jobs": [j["task"] for j in celery_app.conf.beat_schedule.values() if "fiscal_document" in j["task"]],
    "tasks": [t for t in celery_app.tasks if "fiscal_document" in t],
}))
"""


def _loaded(value: str) -> dict:
    """What the API and the worker load with the switch at `value`."""
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        env={**os.environ, "FISCAL_DOCUMENTS_ENABLED": value},
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_off_it_leaves_no_trace():
    """No route, import, job or task, and so nobody to call out (ADR 0004).

    The tables are on every install, so their models always load.
    """
    assert _loaded("false") == {"routes": [], "modules": [], "jobs": [], "tasks": []}


def test_on_the_routes_and_the_job_are_there():
    loaded = _loaded("true")
    assert URL in loaded["routes"]
    task = "app.tasks.fiscal_document_tasks.resolve_fiscal_documents"
    assert loaded["jobs"] == loaded["tasks"] == [task]


def test_it_is_off_unless_someone_turns_it_on():
    assert Settings.model_fields["fiscal_documents_enabled"].default is False


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_frontend_learns_the_switch(client, monkeypatch, enabled):
    monkeypatch.setattr(get_settings(), "fiscal_documents_enabled", enabled)
    features = (await client.get("/api/info")).json()["features"]
    assert features["fiscal_documents"] is enabled


# --- The core stays neutral --------------------------------------------------

@pytest.mark.parametrize(
    "path",
    [
        "app/fiscal_documents/__init__.py",
        "app/fiscal_documents/contract.py",
        "app/fiscal_documents/certificate.py",
        "app/fiscal_documents/registry.py",
        "app/fiscal_documents/vault.py",
        "app/api/fiscal_documents.py",
        "app/models/fiscal_document.py",
        "app/schemas/fiscal_document.py",
        "app/services/fiscal_document_service.py",
        "app/services/fiscal_issue_service.py",
        "app/tasks/fiscal_document_tasks.py",
    ],
)
def test_the_core_names_no_country_or_document(path):
    """`_BUILT_IN` lists each issuer's module, and nothing else may."""
    text = (BACKEND / path).read_text(encoding="utf-8")
    text = re.sub(r"_BUILT_IN: .*?\n(?=\n)", "", text, flags=re.S)
    assert not re.findall(r"(?i)sefin|\bdps\b|nfs-?e|bra[sz]il|cnpj", text)


def test_invoices_know_nothing_of_an_issuer():
    for folder in ("models", "services", "api", "schemas"):
        for path in (BACKEND / "app" / folder).glob("invoice*.py"):
            assert not re.findall(r"(?i)sefin|\bdps\b", path.read_text(encoding="utf-8")), path
