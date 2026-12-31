"""What issuing needs saved, and what must never leave once it is (ADR 0109)."""
import base64
import io
import json
import logging
import uuid
import zipfile
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.fiscal_documents import certificate as certificates
from app.fiscal_documents import registry, vault
from app.fiscal_documents.certificate import read_certificate
from app.fiscal_documents.contract import (
    ConfigField,
    Environment,
    FieldKind,
    FileFormat,
    InvalidCredential,
    IssuedFile,
    IssuerSpec,
    MissingField,
    Option,
    Unavailable,
)
from app.fiscal_documents.nfse_nacional.certificate import open_company_certificate
from app.models.fiscal_document import (
    FiscalCredential,
    FiscalDocument,
    FiscalIssuerSettings,
    FiscalNumberSeries,
)
from app.models.invoice import Invoice
from app.models.invoice_attachment import InvoiceAttachment
from app.models.workspace import Workspace, WorkspaceMember, WorkspaceTaxId
from app.providers import get_storage_provider
from app.services import backup_service, invoice_attachment_service
from app.services import fiscal_document_service as service
from tests.fiscal_certificates import (
    BRANCH,
    CNPJ,
    CPF_HOLDER_OID,
    OTHER_CNPJ,
    PASSWORD,
    make_old_pfx,
    make_pfx,
    make_slow_pfx,
)
from tests.fiscal_fakes import InstantIssuer, QueuedIssuer

ISSUERS = "/api/fiscal-documents/issuers"
BASE = f"{ISSUERS}/fake-signing"
SETUP = f"{ISSUERS}/fake-signing/setup"
CREDENTIALS = f"{ISSUERS}/fake-signing/credentials"


class SigningIssuer(InstantIssuer):
    """Asks for what a real one does: a certificate, its password and choices."""

    spec = IssuerSpec(
        key="fake-signing",
        name="Signing",
        jurisdiction="XX",
        document_type="service",
        environments=(Environment.TEST, Environment.PRODUCTION),
        config_fields=(
            ConfigField("regime", "Regime", FieldKind.SELECT, choices=("a", "b")),
            ConfigField("city", "City", FieldKind.LOOKUP, required=False),
            ConfigField("retained", "Retained", FieldKind.BOOLEAN, required=False),
            ConfigField("share", "Share", FieldKind.PERCENTAGE, required=False),
            ConfigField("certificate", "Certificate", FieldKind.CERTIFICATE),
            ConfigField("password", "Password", FieldKind.SECRET),
        ),
        can_check=True,
    )
    #: What `check` finds, or raises.
    finds: Any = ()

    def options(self, key, query, config):
        return (Option("1", f"{key} {query} {config.get('regime')}", {"regime": "a"}),)

    async def check(self, account, tax_ids):
        self.asked = (account.environment, dict(account.config), dict(tax_ids))
        if isinstance(self.finds, Exception):
            raise self.finds
        return self.finds

    def check_credentials(self, sealed, tax_ids):
        _, info = open_company_certificate(
            sealed["certificate"], sealed["password"], tax_ids.get("cnpj")
        )
        return {"certificate": info}


@pytest.fixture
def issuers():
    made = [SigningIssuer(), QueuedIssuer()]
    for issuer in made:
        registry.register_issuer(issuer)
    yield made
    for issuer in made:
        registry.unregister_issuer(issuer.spec.key)


@pytest.fixture
async def business(session, test_workspace, issuers):
    test_workspace.kind = "business"
    test_workspace.tax_jurisdiction = "XX"
    session.add(WorkspaceTaxId(workspace_id=test_workspace.id, kind="cnpj", value=CNPJ))
    await session.commit()
    return test_workspace


def form(pfx: bytes, password: str = PASSWORD) -> dict:
    return {"files": {"certificate": ("a1.pfx", pfx)}, "data": {"password": password}}


def make_invoice(workspace, user, **values) -> Invoice:
    values = {"status": "draft", "total": Decimal("100.00"), "currency": "BRL", **values}
    return Invoice(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        user_id=user.id,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 20),
        **values,
    )


def make_row(workspace, invoice=None, **values) -> FiscalDocument:
    defaults = {
        "issuer": "fake-signing",
        "document_type": "service",
        "environment": "test",
        "series": "1",
        "number": 1,
    }
    return FiscalDocument(
        workspace_id=workspace.id,
        invoice_id=invoice.id if invoice else None,
        **{**defaults, **values},
    )


@pytest.fixture
async def invoice(session, business, test_user):
    made = make_invoice(business, test_user)
    session.add(made)
    await session.commit()
    return made


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_local_path", str(tmp_path))
    return tmp_path


async def refused_by_the_database(session, *rows) -> None:
    session.add_all(rows)
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


# --- What the database refuses -----------------------------------------------

async def test_a_number_is_used_once_per_issuer_series_and_environment(session, business):
    session.add_all(
        [
            make_row(business),
            make_row(business, number=2),
            make_row(business, series="2"),
            make_row(business, environment="production"),
            make_row(business, issuer="another"),
        ]
    )
    await session.commit()
    await refused_by_the_database(session, make_row(business))


async def test_a_refused_document_keeps_its_number(session, business):
    session.add(make_row(business, status="refused"))
    await session.commit()
    await refused_by_the_database(session, make_row(business))


@pytest.mark.parametrize("standing", ["pending", "processing", "unknown", "issued"])
async def test_an_invoice_has_one_standing_document(session, business, invoice, standing):
    session.add(make_row(business, invoice, status=standing))
    await session.commit()
    await refused_by_the_database(session, make_row(business, invoice, number=2))


@pytest.mark.parametrize("over", ["refused", "cancelled"])
async def test_a_document_that_fell_gives_way_to_another(session, business, invoice, over):
    session.add_all(
        [
            make_row(business, invoice, status=over),
            make_row(business, invoice, number=2),
            make_row(business, invoice, environment="production"),
        ]
    )
    await session.commit()


@pytest.mark.parametrize(
    "values", [{"status": "lost"}, {"environment": "homologation"}, {"number": 0}]
)
async def test_values_outside_the_list_are_refused(session, business, values):
    await refused_by_the_database(session, make_row(business, **values))


async def test_one_issuer_is_active_per_document_type(session, business):
    def settings(issuer, document_type="service"):
        return FiscalIssuerSettings(
            workspace_id=business.id, issuer=issuer, document_type=document_type
        )

    session.add_all([settings("one"), settings("other", "goods")])
    await session.commit()
    await refused_by_the_database(session, settings("two"))


# --- The certificate ----------------------------------------------------------

@pytest.mark.parametrize(
    ("pfx", "password", "reason"),
    [
        (lambda: make_pfx(), "nope", "wrong_password"),
        (lambda: make_pfx(), "", "wrong_password"),
        (lambda: b"just some text", PASSWORD, "not_a_certificate"),
        (lambda: b"", PASSWORD, "not_a_certificate"),
        (lambda: make_pfx(with_key=False), PASSWORD, "no_private_key"),
        (lambda: make_pfx(ends=timedelta(days=-1)), PASSWORD, "expired"),
        (lambda: make_pfx(starts=timedelta(days=1)), PASSWORD, "not_yet_valid"),
        (lambda: make_pfx(cnpj=OTHER_CNPJ), PASSWORD, "other_holder"),
        (lambda: make_pfx(cnpj=None), PASSWORD, "wrong_kind"),
        (lambda: make_pfx(oid=CPF_HOLDER_OID), PASSWORD, "wrong_kind"),
        (lambda: make_pfx(signs=False), PASSWORD, "wrong_kind"),
    ],
    ids=[
        "wrong password",
        "no password",
        "text",
        "empty",
        "no key",
        "expired",
        "not yet",
        "other company",
        "no company",
        "a person's",
        "does not sign",
    ],
)
def test_a_certificate_that_can_not_issue_says_why(pfx, password, reason):
    with pytest.raises(InvalidCredential) as caught:
        open_company_certificate(pfx(), password, CNPJ)
    assert caught.value.reason == reason
    assert not password or password not in str(caught.value)


@pytest.mark.parametrize("cnpj", [CNPJ, "11.222.333/0001-81", BRANCH, None])
def test_a_company_signs_for_all_of_its_branches(cnpj):
    certificate, info = open_company_certificate(make_pfx(), PASSWORD, cnpj)
    assert (info.holder, info.tax_id) == ("STUDIO AURORA LTDA", CNPJ)
    assert info.valid_until == certificate.leaf.not_valid_after_utc


def test_a_file_from_an_older_tool_opens():
    _, info = open_company_certificate(make_old_pfx(), PASSWORD, CNPJ)
    assert info.tax_id == CNPJ


def test_an_opened_certificate_does_not_print_its_key():
    assert "key=" not in repr(read_certificate(make_pfx(), PASSWORD))


async def test_a_file_made_to_take_long_is_given_up_on(
    client, auth_headers, business, monkeypatch
):
    monkeypatch.setattr(certificates, "OPENING_SECONDS", 0.3)
    opened = []
    monkeypatch.setattr(SigningIssuer, "check_credentials", lambda *_: opened.append(1) or {})
    answer = await client.put(CREDENTIALS, headers=auth_headers, **form(make_slow_pfx()))
    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"]["reason"] == "not_a_certificate"
    assert answer.json()["detail"]["field"] == "certificate"
    assert opened == []


# --- The seal -----------------------------------------------------------------

def test_a_sealed_value_opens_to_the_same_bytes():
    value = bytes(range(256))
    sealed = vault.seal(value)
    assert vault.unseal(sealed) == value
    assert base64.b64encode(value).decode() not in sealed


def test_a_damaged_seal_is_said_so():
    with pytest.raises(vault.SealBroken):
        vault.unseal("not sealed by anyone")


# --- The setup over HTTP ------------------------------------------------------

async def test_a_new_workspace_starts_empty_and_in_test(client, auth_headers, business):
    body = (await client.get(SETUP, headers=auth_headers)).json()
    assert body == {
        "issuer": "fake-signing",
        "is_active": False,
        "environment": "test",
        "config": {},
        "automatic": False,
        "credentials": [],
        "missing": ["regime", "certificate", "password"],
    }


async def test_the_setup_is_saved_in_steps(client, auth_headers, business):
    saved = await client.put(SETUP, headers=auth_headers, json={"config": {"regime": "a"}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["missing"] == ["certificate", "password"]

    saved = await client.put(CREDENTIALS, headers=auth_headers, **form(make_pfx()))
    assert saved.status_code == 200, saved.text
    body = (await client.get(SETUP, headers=auth_headers)).json()
    assert body["is_active"] is True
    assert body["missing"] == []
    shown = {item["key"]: item for item in body["credentials"]}
    assert shown["certificate"]["holder"] == "STUDIO AURORA LTDA"
    assert shown["certificate"]["tax_id"] == CNPJ
    assert shown["certificate"]["valid_until"]
    assert shown["password"] == {
        "key": "password", "holder": None, "tax_id": None, "valid_until": None,
    }


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"config": {"regime": "z"}}, "regime"),
        ({"config": {"retained": "yes"}}, "retained"),
        ({"config": {"regime": True}}, "regime"),
        ({"config": {"share": "100.01"}}, "share"),
        ({"config": {"share": "6,00"}}, "share"),
        ({"config": {"share": "1.234"}}, "share"),
        ({"config": {"nothing": "x"}}, "nothing"),
        # In clear, where it would be sent back and backed up.
        ({"config": {"password": PASSWORD}}, "password"),
    ],
)
async def test_a_setting_that_does_not_fit_is_refused(client, auth_headers, business, body, field):
    response = await client.put(SETUP, headers=auth_headers, json=body)
    assert response.status_code == 400
    assert response.json()["detail"]["field"] == field
    assert PASSWORD not in response.text
    assert (await client.get(SETUP, headers=auth_headers)).json()["is_active"] is False


@pytest.mark.parametrize("share", ["0", "6.5", "13.45", "100", "100.00", ""])
async def test_a_percentage_is_saved_as_written(client, auth_headers, business, share):
    saved = await client.put(SETUP, headers=auth_headers, json={"config": {"share": share}})
    assert saved.json()["config"] == {"share": share}


async def test_an_environment_the_issuer_lacks_is_refused(client, auth_headers, business):
    response = await client.put(
        f"{ISSUERS}/fake-queued/setup",
        headers=auth_headers,
        json={"environment": "production", "config": {}},
    )
    assert response.status_code == 400


async def test_an_issuer_without_a_test_environment_starts_in_its_own(
    session, client, auth_headers, business
):
    class RealOnly(InstantIssuer):
        spec = replace(
            InstantIssuer.spec, key="fake-real", environments=(Environment.PRODUCTION,)
        )

    issuer = RealOnly()
    registry.register_issuer(issuer)
    try:
        setup = f"{ISSUERS}/fake-real/setup"
        body = (await client.get(setup, headers=auth_headers)).json()
        assert body["environment"] == "production"
        account = await service.account_for(session, business.id, issuer)
        assert account.environment is Environment.PRODUCTION
        # What was read can be saved as it is.
        saved = await client.put(
            setup, headers=auth_headers, json={"environment": body["environment"], "config": {}}
        )
        assert saved.status_code == 200, saved.text
    finally:
        registry.unregister_issuer("fake-real")


async def test_choosing_another_issuer_keeps_the_first_ones_settings(
    client, auth_headers, business
):
    await client.put(SETUP, headers=auth_headers, json={"config": {"regime": "b"}})
    other = await client.put(
        f"{ISSUERS}/fake-queued/setup", headers=auth_headers, json={"config": {"branch": "main"}}
    )
    assert other.json()["is_active"] is True
    first = (await client.get(SETUP, headers=auth_headers)).json()
    assert (first["is_active"], first["config"]) == (False, {"regime": "b"})


async def test_a_refused_certificate_changes_nothing(client, auth_headers, business):
    await client.put(CREDENTIALS, headers=auth_headers, **form(make_pfx()))
    before = (await client.get(SETUP, headers=auth_headers)).json()

    response = await client.put(
        CREDENTIALS, headers=auth_headers, **form(make_pfx(cnpj=OTHER_CNPJ))
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("invalid_credential", "other_holder")
    assert (await client.get(SETUP, headers=auth_headers)).json() == before


async def test_half_of_the_credentials_is_refused(client, auth_headers, business):
    response = await client.put(
        CREDENTIALS, headers=auth_headers, files={"certificate": ("a1.pfx", make_pfx())}
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert (detail["reason"], detail["field"]) == ("missing", "password")


async def test_the_credentials_can_be_removed(session, client, auth_headers, business):
    await client.put(CREDENTIALS, headers=auth_headers, **form(make_pfx()))
    assert (await client.delete(CREDENTIALS, headers=auth_headers)).status_code == 204
    assert (await client.get(SETUP, headers=auth_headers)).json()["credentials"] == []
    assert await session.scalar(select(func.count(FiscalCredential.id))) == 0


async def test_a_lookup_is_answered_by_the_issuer(client, auth_headers, business):
    url = f"{BASE}/options"
    asked = {"field": "city", "query": "sao", "config": {"regime": "b"}}
    response = await client.post(url, headers=auth_headers, json=asked)
    assert response.json() == [{"value": "1", "label": "city sao b", "sets": {"regime": "a"}, "review": []}]
    for field in ("regime", "certificate", "nope"):
        response = await client.post(url, headers=auth_headers, json={"field": field})
        assert response.status_code == 404


async def test_the_connection_is_checked_with_what_is_saved(
    client, auth_headers, business, issuers
):
    url = f"{BASE}/check"
    await client.put(SETUP, headers=auth_headers, json={"config": {"regime": "b"}})
    response = await client.post(url, headers=auth_headers, json={})
    assert response.json() == {"environment": "test", "problems": []}
    assert issuers[0].asked == (Environment.TEST, {"regime": "b"}, {"cnpj": CNPJ})

    issuers[0].finds = (MissingField("config.city", "Not here"),)
    asked = {"environment": "production"}
    response = await client.post(url, headers=auth_headers, json=asked)
    problems = [{"field": "config.city", "message": "Not here"}]
    assert response.json() == {"environment": "production", "problems": problems}
    # Looking at production isn't going there.
    setup = (await client.get(SETUP, headers=auth_headers)).json()
    assert setup["environment"] == "test"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (Unavailable("Down"), 503, "unavailable"),
        (InvalidCredential("No", reason="rejected"), 400, "invalid_credential"),
    ],
)
async def test_a_check_that_fails_says_why(
    client, auth_headers, business, issuers, error, status, code
):
    issuers[0].finds = error
    response = await client.post(f"{BASE}/check", headers=auth_headers, json={})
    assert (response.status_code, response.json()["detail"]["code"]) == (status, code)


async def test_an_issuer_with_nothing_to_check_says_so(client, auth_headers, business, issuers):
    other = f"{ISSUERS}/{issuers[1].spec.key}/check"
    response = await client.post(other, headers=auth_headers, json={})
    assert (response.status_code, response.json()["detail"]["code"]) == (409, "not_supported")


async def test_a_viewer_reads_the_setup_and_changes_nothing(client, viewer_auth_headers, business):
    headers = viewer_auth_headers
    assert (await client.get(SETUP, headers=headers)).status_code == 200
    # What a saved code is called, or the setup would read as numbers.
    names = await client.post(f"{BASE}/options", headers=headers, json={"field": "city"})
    assert names.status_code == 200
    for response in (
        await client.put(SETUP, headers=headers, json={"config": {}}),
        await client.put(CREDENTIALS, headers=headers, **form(make_pfx())),
        await client.delete(CREDENTIALS, headers=headers),
        await client.post(f"{BASE}/check", headers=headers, json={}),
    ):
        assert response.status_code == 403


async def test_an_issuer_of_another_country_is_not_found(session, client, auth_headers, business):
    business.tax_jurisdiction = "YY"
    await session.commit()
    assert (await client.get(SETUP, headers=auth_headers)).status_code == 404


# --- What never leaves --------------------------------------------------------

async def test_the_certificate_and_password_never_come_out(
    session, client, auth_headers, business, caplog
):
    caplog.set_level(logging.DEBUG)
    # The test database's driver prints every statement at this level.
    caplog.set_level(logging.INFO, "aiosqlite")
    pfx = make_pfx()
    responses = [
        await client.put(CREDENTIALS, headers=auth_headers, **form(pfx)),
        await client.put(CREDENTIALS, headers=auth_headers, **form(pfx, PASSWORD + "!")),
        # Not the shape the route expects.
        await client.put(CREDENTIALS, headers=auth_headers, json={"password": PASSWORD}),
        await client.put(
            CREDENTIALS, headers=auth_headers, data={"certificate": "text", "password": PASSWORD}
        ),
        await client.put(
            CREDENTIALS, headers=auth_headers, data={"passwrod": PASSWORD, "certificate": "x"}
        ),
        await client.put(
            CREDENTIALS,
            headers=auth_headers,
            files={"certificate": ("a1.pfx", b"0" * 300_000)},
            data={"password": PASSWORD},
        ),
        await client.get(SETUP, headers=auth_headers),
        await client.get(ISSUERS, headers=auth_headers),
    ]
    assert [r.status_code for r in responses] == [200, 400, 400, 400, 400, 413, 200, 200]

    archive = await backup_service.build_backup_zip(session, business)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        exported = b"\n".join(zf.read(name) for name in zf.namelist())
        assert "fiscal_credentials.json" not in zf.namelist()

    rows = list(await session.scalars(select(FiscalCredential)))
    assert len(rows) == 2
    secrets = [
        PASSWORD.encode(),
        pfx[100:160],
        base64.b64encode(pfx)[:80],
        pfx.hex()[:80].encode(),
        *[row.sealed.encode() for row in rows],
    ]
    places = [exported, caplog.text.encode(), *[r.content for r in responses]]
    for secret in secrets:
        assert not [place for place in places if secret in place]
    # In the database, only sealed.
    assert PASSWORD not in "".join(row.sealed for row in rows)


async def test_an_account_opens_what_was_saved_and_does_not_print_it(session, business, issuers):
    pfx = make_pfx()
    await service.save_credentials(
        session, business, issuers[0], {"certificate": pfx, "password": PASSWORD}
    )
    account = await service.account_for(session, business.id, issuers[0])
    assert account.environment is Environment.TEST
    assert account.sealed == {"certificate": pfx, "password": PASSWORD}
    assert PASSWORD not in repr(account)


async def test_what_can_not_be_opened_any_more_is_asked_for_again(session, business, issuers):
    session.add(
        FiscalCredential(
            workspace_id=business.id, issuer="fake-signing", key="password", sealed="old"
        )
    )
    await session.commit()
    with pytest.raises(InvalidCredential) as caught:
        await service.account_for(session, business.id, issuers[0])
    assert (caught.value.reason, caught.value.field) == ("unreadable", "password")


# --- One workspace and another ------------------------------------------------

async def test_a_workspace_never_sees_anothers_setup(
    session, client, auth_headers, business, test_user, issuers
):
    other = Workspace(
        id=uuid.uuid4(),
        name="Other",
        kind="business",
        tax_jurisdiction="XX",
    )
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()

    mine = {**auth_headers, "X-Workspace-Id": str(business.id)}
    theirs = {**auth_headers, "X-Workspace-Id": str(other.id)}
    await client.put(SETUP, headers=mine, json={"config": {"regime": "a"}})
    await client.put(CREDENTIALS, headers=mine, **form(make_pfx()))

    body = (await client.get(SETUP, headers=theirs)).json()
    assert (body["config"], body["credentials"]) == ({}, [])
    assert (await service.account_for(session, other.id, issuers[0])).sealed == {}
    assert (await client.delete(CREDENTIALS, headers=theirs)).status_code == 204
    assert len((await client.get(SETUP, headers=mine)).json()["credentials"]) == 2


# --- The files and the invoice ------------------------------------------------

XML = IssuedFile(FileFormat.XML, "1.xml", "application/xml", b"<document>\xc3\xa9</document>")
PDF = IssuedFile(FileFormat.PDF, "1.pdf", "application/pdf", b"%PDF-1.4\n%%EOF\n")


@pytest.fixture
async def issued(session, business, invoice, storage):
    row = make_row(business, invoice, status="issued", document_number="77")
    session.add(row)
    await session.commit()
    return row


async def test_the_files_go_to_the_invoices_folder_once(session, issued, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_max_attachments_per_invoice", 0)
    filed = await service.file_documents(session, issued, [XML, PDF])
    again = await service.file_documents(session, issued, [XML, PDF])
    assert [row.id for row in filed] == [row.id for row in again]
    assert {(row.kind, row.source, row.document_number) for row in filed} == {
        ("fiscal", "fake-signing", "77")
    }
    assert await invoice_attachment_service.read_bytes(session, filed[0]) == XML.content


async def test_a_filed_document_is_neither_changed_nor_removed(
    session, client, auth_headers, issued
):
    [xml] = await service.file_documents(session, issued, [XML])
    url = f"/api/invoices/{issued.invoice_id}/attachments/{xml.id}"
    for change in ({"kind": "other"}, {"source": None}, {"document_number": "1"}):
        assert (await client.patch(url, headers=auth_headers, json=change)).status_code == 400
    assert (await client.delete(url, headers=auth_headers)).status_code == 400
    assert (await client.get(url, headers=auth_headers)).content == XML.content
    first = await client.patch(url, headers=auth_headers, json={"is_primary": True})
    assert first.status_code == 200


async def test_a_file_someone_uploaded_can_still_be_removed(
    session, client, auth_headers, issued, business
):
    mine = await invoice_attachment_service.upload(
        session, business.id, None, issued.invoice_id, "scan.pdf", PDF.content,
        kind="fiscal", source="email", external_id=f"{uuid.uuid4()}:pdf",
    )
    url = f"/api/invoices/{issued.invoice_id}/attachments/{mine.id}"
    assert (await client.delete(url, headers=auth_headers)).status_code == 204


@pytest.mark.parametrize("status", ["pending", "issued", "refused", "cancelled"])
async def test_an_invoice_with_a_document_is_not_deleted(
    session, client, auth_headers, business, invoice, status
):
    session.add(make_row(business, invoice, status=status))
    await session.commit()
    response = await client.delete(f"/api/invoices/{invoice.id}", headers=auth_headers)
    assert response.status_code in (400, 409)
    assert response.json()["detail"]["code"] == "has_fiscal_documents"
    assert await session.scalar(select(func.count(Invoice.id))) == 1


async def test_an_invoice_without_one_is_deleted_as_before(client, auth_headers, invoice, storage):
    response = await client.delete(f"/api/invoices/{invoice.id}", headers=auth_headers)
    assert response.status_code == 204


# --- Backup and restore -------------------------------------------------------

async def _restore(session, workspace, user, data, mode):
    return await backup_service.restore_backup_bytes(
        session,
        data=data,
        target_user_id=user.id,
        current_workspace=workspace,
        content=backup_service.BackupContent.both,
        mode=mode,
        confirmation="RESTORE",
    )


@pytest.mark.parametrize("mode", list(backup_service.BackupRestoreMode))
async def test_a_restore_brings_the_documents_and_not_the_credentials(
    session, business, issued, issuers, test_user, mode
):
    await service.save_settings(
        session, business, issuers[0], Environment.PRODUCTION, {"regime": "a"}
    )
    await session.execute(update(FiscalIssuerSettings).values(automatic=True))
    session.add(
        FiscalNumberSeries(
            workspace_id=business.id,
            issuer="fake-signing",
            environment="test",
            series="1",
            next_number=8,
        )
    )
    await session.commit()
    await service.file_documents(session, issued, [XML])
    request_id = issued.request_id

    data = await backup_service.build_backup_zip(session, business)
    result = await _restore(session, business, test_user, data, mode)
    session.expire_all()

    async def only(model):
        return (
            await session.scalars(select(model).where(model.workspace_id == result.workspace_id))
        ).one()

    document = await only(FiscalDocument)
    assert (document.request_id, document.status, document.number) == (request_id, "issued", 1)
    assert document.invoice_id == (await only(Invoice)).id
    assert (await only(FiscalNumberSeries)).next_number == 8
    settings = await only(FiscalIssuerSettings)
    assert (settings.environment, settings.config) == ("production", {"regime": "a"})
    # Nothing real is issued by itself before a person says so again.
    assert settings.automatic is False
    # Still the same document's file: filing again finds it, and it stays kept.
    [xml] = await service.file_documents(session, document, [XML])
    assert xml.id == (await only(InvoiceAttachment)).id
    with pytest.raises(ValueError):
        await invoice_attachment_service.delete(session, xml.id, result.workspace_id)


async def _backup_from_before(session, business) -> bytes:
    """As 1.5 wrote it, which knew nothing of fiscal documents."""
    data = await backup_service.build_backup_zip(session, business)
    old = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(old, "w") as target:
        for name in source.namelist():
            if name.startswith("fiscal_"):
                continue
            content = source.read(name)
            if name == "metadata.json":
                metadata = json.loads(content)
                assert metadata["format_version"] == backup_service.FORMAT_VERSION
                content = json.dumps({**metadata, "format_version": "1.5"}).encode()
            target.writestr(name, content)
    return old.getvalue()


async def test_an_archive_from_before_leaves_the_documents_there(
    session, business, issued, test_user
):
    mine = await invoice_attachment_service.upload(
        session, business.id, None, issued.invoice_id, "scan.pdf", PDF.content, is_primary=True
    )
    old = await _backup_from_before(session, business)
    [xml, pdf] = await service.file_documents(session, issued, [XML, PDF])
    late = await invoice_attachment_service.upload(
        session, business.id, None, issued.invoice_id, "late.pdf", PDF.content
    )
    await invoice_attachment_service.update(
        session, pdf.id, business.id, {"is_primary": True}
    )
    await session.commit()
    document_id, invoice_id = issued.id, issued.invoice_id
    kept, gone = {xml.id: XML.content, pdf.id: PDF.content}, late.storage_key
    mine_id = mine.id

    await _restore(
        session, business, test_user, old,
        backup_service.BackupRestoreMode.current_workspace,
    )
    session.expire_all()
    document = await session.get(FiscalDocument, document_id)
    assert document is not None
    assert document.invoice_id == invoice_id
    # Its files come back with it. One nobody filed for a document does not.
    files = {row.id: row for row in await session.scalars(select(InvoiceAttachment))}
    assert set(files) == {mine_id, *kept}
    for file_id, content in kept.items():
        assert await invoice_attachment_service.read_bytes(session, files[file_id]) == content
    # The archive says which file is the invoice, and there is only one.
    assert [row.id for row in files.values() if row.is_primary] == [mine_id]
    with pytest.raises(FileNotFoundError):
        await get_storage_provider().download(gone)
