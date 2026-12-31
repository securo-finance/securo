"""Issuing, finding, cancelling and reading NFS-e against the simulator (ADR 0110)."""
from __future__ import annotations

import base64
import gzip
import io
import json
import logging
import os
import ssl
import tempfile
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pypdf import PdfReader

from app.fiscal_documents.contract import (
    Account,
    CancelRequest,
    DocumentReference,
    DocumentStatus,
    Environment,
    FileFormat,
    InvalidCredential,
    MissingData,
    Refused,
    Unavailable,
    UnknownOutcome,
    Withheld,
)
from app.fiscal_documents.nfse_nacional import client as client_module
from app.fiscal_documents.nfse_nacional.client import HOSTS, Hosts, unpack, unpack_event
from app.fiscal_documents.nfse_nacional.issuer import City, NfseNacional
from app.fiscal_documents.nfse_nacional.schemas import check_schema
from tests.fiscal_certificates import CNPJ, OTHER_CNPJ, PASSWORD, make_pfx
from tests.fiscal_issuer_contract import IssuerContract
from tests.nfse_simulator import Fault, Simulator, packed
from tests.test_nfse_dps import COMPANY, item, make_account, make_request, withholds

REASON = "The service was not provided"
HTML = Fault(status=403, body=b"<html>Forbidden</html>", content_type="text/html")


@pytest.fixture
def simulator():
    with Simulator() as running:
        yield running


@pytest.fixture
def issuer(simulator):
    return NfseNacional({Environment.TEST: simulator.hosts}, simulator.trust)


@pytest.fixture
def account():
    return with_certificate(make_pfx())


def with_certificate(pfx: bytes, password: str = PASSWORD) -> Account:
    return replace(make_account(), sealed={"certificate": pfx, "password": password})


def reference_for(issuer, account, request, external_id=None) -> DocumentReference:
    return DocumentReference(
        request.request_id,
        request.series,
        request.number,
        external_id=external_id,
        locator=issuer.locator(account, request),
    )


class TestContract(IssuerContract):
    @pytest.fixture
    def document(self):
        return make_request().document


# --- issuing ---------------------------------------------------------------------


async def test_an_issued_note_carries_its_number_key_and_date(issuer, account, simulator):
    state = await issuer.issue(account, make_request())
    assert state.status is DocumentStatus.ISSUED
    assert state.document_number == "1"
    assert state.external_id in simulator.notes
    assert state.issued_at and state.issued_at.tzinfo
    # The public page knows nothing of the notes of the test environment.
    assert state.verification_url is None


async def test_an_issued_note_says_what_the_customer_keeps_back(issuer, account, simulator):
    customer = withholds(irrf_rate="1.5", social_withheld=True, inss_rate="11")
    request = make_request(customer, details={"iss_withheld": True})
    state = await issuer.issue(account, request)
    assert state.withheld == (
        Withheld("ISS", Decimal("50.00"), "BRL"),
        Withheld("IRRF", Decimal("15.00"), "BRL"),
        Withheld("PIS/COFINS/CSLL", Decimal("46.50"), "BRL"),
        Withheld("INSS", Decimal("110.00"), "BRL"),
    )
    found = await issuer.consult(account, reference_for(issuer, account, request))
    assert found.withheld == state.withheld


async def test_an_issued_note_with_nothing_withheld_says_so(issuer, account, simulator):
    assert (await issuer.issue(account, make_request())).withheld == ()


async def test_a_real_note_can_be_checked_by_anyone(simulator, account):
    """Only the simulator plays the part of production here."""
    both = NfseNacional(dict.fromkeys(Environment, simulator.hosts), simulator.trust)
    reference = await issued(both, account)
    state = await both.consult(replace(account, environment=Environment.PRODUCTION), reference)
    assert state.verification_url == (
        f"https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave={reference.external_id}"
    )


async def test_the_reasons_for_a_refusal_come_as_received(issuer, account, simulator):
    errors = [
        {"codigo": "E0160", "descricao": "Opção pelo Simples Nacional diverge.", "complemento": "x"},
        {"Codigo": "E0312", "Descricao": "Código de serviço inexistente."},
    ]
    body = json.dumps({"erros": errors}).encode()
    simulator.fail("POST", "/nfse$", Fault(status=400, body=body))
    with pytest.raises(Refused) as raised:
        await issuer.issue(account, make_request())
    assert [(each.code, each.message) for each in raised.value.refusals] == [
        ("E0160", "Opção pelo Simples Nacional diverge. x"),
        ("E0312", "Código de serviço inexistente."),
    ]


async def test_what_is_sent_is_signed_and_on_the_schema(issuer, account, simulator):
    await issuer.issue(account, make_request())
    (call,) = simulator.sent("POST")
    assert call.body is not None
    check_schema(gzip.decompress(base64.b64decode(call.body["dpsXmlGZipB64"])))


# --- a lost answer never makes a second note ---------------------------------------


@pytest.mark.parametrize(
    "fault",
    [
        Fault(done=True),
        Fault(done=True, status=500, body=b"{}"),
        Fault(done=True, status=502, body=b"<html>", content_type="text/html"),
        Fault(done=True, status=408),
        Fault(done=True, status=201, body=b"not json"),
        Fault(done=True, status=201, body=b'{"chaveAcesso": "1"}'),
        Fault(done=True, status=200, body=b"<html>", content_type="text/html"),
    ],
    ids=["dropped", "error", "gateway", "timeout", "garbage", "incomplete", "page"],
)
async def test_a_lost_answer_is_recovered_by_asking(issuer, account, simulator, fault):
    request = make_request()
    simulator.fail("POST", "/nfse$", fault)
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, request)
    state = await issuer.consult(account, reference_for(issuer, account, request))
    assert state.status is DocumentStatus.ISSUED
    assert list(simulator.notes) == [state.external_id]
    assert len(simulator.sent("POST")) == 1  # nothing was sent again on its own


async def test_an_answer_that_takes_too_long_is_an_unknown_outcome(
    issuer, account, simulator, monkeypatch
):
    monkeypatch.setattr(client_module, "_TIMEOUT", httpx.Timeout(5, read=0.3))
    simulator.fail("POST", "/nfse$", Fault(done=True, status=201, body=b"{}", wait=1))
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, make_request())
    assert len(simulator.notes) == 1


async def test_a_request_that_never_arrived_is_not_found(issuer, account, simulator):
    request = make_request()
    simulator.fail("POST", "/nfse$", Fault())
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, request)
    state = await issuer.consult(account, reference_for(issuer, account, request))
    assert state.status is DocumentStatus.NOT_FOUND


async def test_sending_again_after_all_gives_back_the_first_note(issuer, account, simulator):
    first = await issuer.issue(account, make_request())
    assert (await issuer.issue(account, make_request())).external_id == first.external_id
    assert len(simulator.notes) == 1


async def test_a_number_used_by_another_document_is_a_refusal(issuer, account, simulator):
    await issuer.issue(account, replace(make_request(), request_id="another"))
    with pytest.raises(Refused) as raised:
        await issuer.issue(account, make_request(discount="10"))
    assert raised.value.refusals[0].code == "E0014"
    assert raised.value.number_taken
    assert len(simulator.notes) == 1


async def test_a_corrected_request_whose_first_note_was_made_gives_back_that_note(
    issuer, account, simulator
):
    """The answer was lost, Sefin said it had no such note, and the person changed the text."""
    simulator.fail("POST", "/nfse$", Fault(done=True))
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, make_request())
    [made] = simulator.notes
    state = await issuer.issue(account, make_request(details={"description": "Corrected"}))
    assert (state.status, state.external_id) == (DocumentStatus.ISSUED, made)
    assert list(simulator.notes) == [made]


async def test_the_same_document_asked_for_twice_is_two_documents(issuer, account, simulator):
    """The company's other workspace, or Securo installed again, charged the same."""
    await issuer.issue(account, replace(make_request(), request_id="another"))
    with pytest.raises(Refused) as raised:
        await issuer.issue(account, make_request())
    assert raised.value.number_taken


async def test_a_note_of_someone_else_is_never_found_as_this_one(issuer, account, simulator):
    """Their number is the same, and this one never arrived."""
    theirs, mine = replace(make_request(discount="10"), request_id="another"), make_request()
    await issuer.issue(account, theirs)
    simulator.fail("POST", "/nfse$", Fault())
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, mine)
    state = await issuer.consult(account, reference_for(issuer, account, mine))
    assert state.status is DocumentStatus.NOT_FOUND
    found = await issuer.consult(account, reference_for(issuer, account, theirs))
    assert found.status is DocumentStatus.ISSUED


async def test_a_repeated_send_that_cant_be_checked_is_an_unknown_outcome(
    issuer, account, simulator
):
    await issuer.issue(account, make_request())
    simulator.fail("GET", "/dps/", Fault())
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, make_request())


async def test_the_note_is_found_after_the_company_moves_to_another_city(
    issuer, account, simulator
):
    request = make_request()
    reference = reference_for(issuer, account, request)
    simulator.fail("POST", "/nfse$", Fault(done=True))
    with pytest.raises(UnknownOutcome):
        await issuer.issue(account, request)
    moved = replace(account, config={**account.config, "municipality": "3304557"})
    assert (await issuer.consult(moved, reference)).status is DocumentStatus.ISSUED


# --- nothing was issued --------------------------------------------------------------


async def test_a_service_out_of_reach_means_nothing_was_sent(simulator, account):
    away = NfseNacional({Environment.TEST: Hosts("https://127.0.0.1:1", "")}, simulator.trust)
    for call in (
        away.issue(account, make_request()),
        away.consult(account, reference_for(away, account, make_request())),
    ):
        with pytest.raises(Unavailable):
            await call


@pytest.mark.parametrize("status", [302, 404, 413, 429])
async def test_a_request_turned_away_at_the_door_can_be_sent_later(
    issuer, account, simulator, status
):
    simulator.fail("POST", "/nfse$", Fault(status=status, content_type="text/html"))
    with pytest.raises(Unavailable):
        await issuer.issue(account, make_request())


@pytest.mark.parametrize(
    "fault",
    [
        Fault(),
        Fault(status=404, body=b"<html>", content_type="text/html"),
        Fault(status=500, body=b"{}"),
        Fault(status=200, body=b"{}"),
    ],
    ids=["dropped", "page", "error", "empty"],
)
async def test_only_sefin_can_say_a_note_doesnt_exist(issuer, account, simulator, fault):
    simulator.fail("GET", "/dps/", fault)
    with pytest.raises(Unavailable):
        await issuer.consult(account, reference_for(issuer, account, make_request()))


async def test_an_issued_note_that_isnt_shown_is_not_a_missing_one(issuer, account, simulator):
    request = make_request()
    await issuer.issue(account, request)
    simulator.notes.clear()
    with pytest.raises(Unavailable):
        await issuer.consult(account, reference_for(issuer, account, request))


async def test_a_server_without_a_known_certificate_gets_nothing(simulator, account):
    """The public authorities, which didn't sign the simulator's."""
    issuer = NfseNacional({Environment.TEST: simulator.hosts})
    with pytest.raises(Unavailable):
        await issuer.issue(account, make_request())
    assert simulator.calls == []


async def test_what_is_missing_is_said_before_connecting(issuer, simulator):
    fields = {each.field for each in issuer.validate(make_account(), make_request())}
    assert fields == {"config.certificate", "config.password"}
    with pytest.raises(MissingData):
        await issuer.issue(make_account(), make_request())
    assert simulator.calls == []


# --- the certificate ---------------------------------------------------------------------


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
async def test_a_certificate_turned_down_by_the_connection(version):
    with Simulator(highest_tls=version) as simulator:
        issuer = NfseNacional({Environment.TEST: simulator.hosts}, simulator.trust)
        account = with_certificate(make_pfx(trusted=False))
        reference = reference_for(issuer, account, make_request())
        for call in (issuer.issue(account, make_request()), issuer.consult(account, reference)):
            with pytest.raises(InvalidCredential) as raised:
                await call
            assert (raised.value.reason, raised.value.field) == ("rejected", "certificate")
        assert simulator.calls == []


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (HTML, "rejected"),
        (Fault(status=403, body=b'{"erros": [{"codigo": "E1203"}]}'), "expired"),
        (Fault(status=403, body=b'{"erros": [{"codigo": "E1209"}]}'), "wrong_kind"),
        (Fault(status=400, body=b'{"erros": [{"codigo": "E1206"}]}'), "rejected"),
    ],
    ids=["page", "expired", "no-cnpj", "revoked"],
)
async def test_a_certificate_turned_down_by_sefin(issuer, account, simulator, fault, reason):
    simulator.fail("POST", "/nfse$", fault)
    with pytest.raises(InvalidCredential) as raised:
        await issuer.issue(account, make_request())
    assert raised.value.reason == reason


@pytest.mark.parametrize(
    ("sealed", "reason", "field"),
    [
        ({}, "missing", "certificate"),
        ({"certificate": b"x", "password": "y"}, "not_a_certificate", "certificate"),
        ({"certificate": make_pfx(), "password": "no"}, "wrong_password", "password"),
        ({"certificate": make_pfx(cnpj=OTHER_CNPJ), "password": PASSWORD}, "other_holder",
         "certificate"),
    ],
    ids=["none", "not-one", "password", "holder"],
)  # fmt: skip
def test_the_certificate_is_checked_before_it_is_saved(sealed, reason, field):
    with pytest.raises(InvalidCredential) as raised:
        NfseNacional().check_credentials(sealed, {"cnpj": CNPJ})
    assert (raised.value.reason, raised.value.field) == (reason, field)


def test_a_good_certificate_shows_whose_it_is(account):
    found = NfseNacional().check_credentials(account.sealed, {"cnpj": CNPJ})
    assert found["certificate"].holder == "STUDIO AURORA LTDA"
    assert found["certificate"].tax_id == CNPJ


async def test_the_key_is_never_in_a_file_anyone_can_read(
    issuer, account, simulator, monkeypatch, tmp_path, caplog
):
    """The one file there is is encrypted and closed to others, and then is gone."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    seen = []
    load = ssl.SSLContext.load_cert_chain

    def watched(self, certfile, keyfile=None, password=None):
        content = Path(certfile).read_bytes()
        seen.append((os.stat(certfile).st_mode & 0o777, content))
        return load(self, certfile, keyfile, password)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", watched)
    caplog.set_level(logging.DEBUG)
    await issuer.issue(account, make_request())

    ((mode, content),) = seen
    assert mode == 0o600
    assert b"BEGIN ENCRYPTED PRIVATE KEY" in content
    with pytest.raises(TypeError):  # it asks for a password
        load_pem_private_key(content, None)
    assert list(tmp_path.iterdir()) == []
    assert PASSWORD not in caplog.text and "PRIVATE KEY" not in caplog.text


async def test_the_file_is_gone_even_when_it_cant_be_used(issuer, account, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def broken(self, *_, **__):
        raise ssl.SSLError("no")

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", broken)
    with pytest.raises(InvalidCredential):
        await issuer.issue(account, make_request())
    assert list(tmp_path.iterdir()) == []


def test_the_class_of_an_export_is_of_that_sale_alone():
    codes = {"service_code": "010801", "nbs": "114031000"}
    issuer = NfseNacional()
    assert issuer.lasting({**codes, "tax_class": "410004", "operation_code": "100301"}) == codes
    kept = {**codes, "tax_class": "000001", "operation_code": "100301"}
    assert issuer.lasting(kept) == kept


def test_the_certificate_is_only_shown_to_the_governments_hosts():
    addresses = [url for hosts in HOSTS.values() for url in (hosts.sefin, hosts.parameters)]
    assert all(httpx.URL(url).scheme == "https" for url in addresses)
    assert all(httpx.URL(url).host.endswith(".nfse.gov.br") for url in addresses)
    test = HOSTS[Environment.TEST]
    assert all("producaorestrita" in url for url in (test.sefin, test.parameters))
    assert NfseNacional()._hosts is HOSTS


# --- cancelling ------------------------------------------------------------------------------


async def issued(issuer, account) -> DocumentReference:
    request = make_request()
    state = await issuer.issue(account, request)
    return reference_for(issuer, account, request, state.external_id)


async def test_a_cancelled_note_says_when(issuer, account, simulator):
    reference = await issued(issuer, account)
    state = await issuer.cancel(account, CancelRequest(reference, REASON, "2"))
    assert state.status is DocumentStatus.CANCELLED
    assert state.cancelled_at and state.document_number == "1"
    (call,) = simulator.sent("POST", "/eventos")
    assert call.body is not None
    sent = gzip.decompress(base64.b64decode(call.body["pedidoRegistroEventoXmlGZipB64"]))
    check_schema(sent, "pedRegEvento")
    assert b"<cMotivo>2</cMotivo>" in sent and REASON.encode() in sent


async def test_a_note_can_be_cancelled_when_its_key_was_lost(issuer, account):
    reference = replace(await issued(issuer, account), external_id=None)
    state = await issuer.cancel(account, CancelRequest(reference, REASON))
    assert state.status is DocumentStatus.CANCELLED


async def test_a_cancellation_whose_answer_was_lost_is_found_by_asking(
    issuer, account, simulator
):
    reference = await issued(issuer, account)
    simulator.fail("POST", "/eventos$", Fault(done=True))
    with pytest.raises(UnknownOutcome):
        await issuer.cancel(account, CancelRequest(reference, REASON))
    assert (await issuer.consult(account, reference)).status is DocumentStatus.CANCELLED


async def test_a_cancellation_that_cant_be_confirmed_is_an_unknown_outcome(
    issuer, account, simulator
):
    reference = await issued(issuer, account)
    simulator.fail("GET", "/nfse/", Fault())
    with pytest.raises(UnknownOutcome):
        await issuer.cancel(account, CancelRequest(reference, REASON))


@pytest.mark.parametrize("listed", [True, False])
async def test_a_cancellation_out_of_time_is_refused_and_the_note_stands(
    issuer, account, simulator, listed
):
    reference = await issued(issuer, account)
    error = {"codigo": "E0822", "descricao": "Prazo expirado."}
    body = json.dumps({"erro": [error] if listed else error}).encode()
    simulator.fail("POST", "/eventos$", Fault(status=400, body=body))
    with pytest.raises(Refused) as raised:
        await issuer.cancel(account, CancelRequest(reference, REASON))
    assert raised.value.refusals[0].code == "E0822"
    assert (await issuer.consult(account, reference)).status is DocumentStatus.ISSUED


async def test_a_note_the_city_is_looking_into_still_stands(issuer, account, simulator):
    reference = await issued(issuer, account)
    body = json.dumps({"erro": {"codigo": "E0840", "descricao": "Outro evento."}}).encode()
    simulator.fail("POST", "/eventos$", Fault(status=400, body=body))
    with pytest.raises(Refused) as raised:
        await issuer.cancel(account, CancelRequest(reference, REASON))
    assert raised.value.refusals[0].code == "E0840"


def test_an_event_is_read_in_every_shape():
    once = packed(b"<evento/>")
    twice = base64.b64encode(once.encode()).decode()
    for answer in (
        {"eventoXmlGZipB64": once},
        {"eventos": [{"arquivoXml": once}]},
        {"eventos": [{"arquivoXml": twice}]},
    ):
        assert unpack_event(answer) == b"<evento/>"


@pytest.mark.parametrize(
    "answer",
    [{}, {"eventos": []}, {"eventos": ["?"]}, {"eventos": [{}]},
     {"eventos": [{"arquivoXml": "?"}]}, {"eventos": [{"arquivoXml": "/////w=="}]}],
)  # fmt: skip
def test_an_answer_with_no_event_is_never_taken_for_one(answer):
    with pytest.raises(ValueError):
        unpack_event(answer)


@pytest.mark.parametrize("kind", ["101101", "105102", "105104", "305101"])
async def test_a_note_ended_somewhere_else_is_cancelled_here(issuer, account, simulator, kind):
    reference = await issued(issuer, account)
    simulator.end(reference.external_id or "", kind)
    assert (await issuer.consult(account, reference)).status is DocumentStatus.CANCELLED
    again = await issuer.cancel(account, CancelRequest(reference, REASON))
    assert again.status is DocumentStatus.CANCELLED


@pytest.mark.parametrize(
    ("reason", "code", "field"),
    [("too short", None, "reason"), ("x" * 256, None, "reason"), (REASON, "7", "reason_code")],
    ids=["short", "long", "code"],
)
async def test_a_cancellation_needs_a_reason(issuer, account, simulator, reason, code, field):
    reference = await issued(issuer, account)
    with pytest.raises(MissingData) as raised:
        await issuer.cancel(account, CancelRequest(reference, reason, code))
    assert [each.field for each in raised.value.fields] == [field]
    assert simulator.sent("POST", "/eventos") == []


async def test_cancelling_what_was_never_issued_is_refused(issuer, account):
    reference = reference_for(issuer, account, make_request())
    with pytest.raises(Refused):
        await issuer.cancel(account, CancelRequest(reference, REASON))


# --- the document -----------------------------------------------------------------------------


async def test_the_xml_is_the_one_sefin_made_to_the_byte(issuer, account, simulator):
    reference = await issued(issuer, account)
    file, _ = await issuer.files(account, reference)
    assert file.format is FileFormat.XML
    assert file.filename == f"{reference.external_id}.xml"
    assert file.content == simulator.notes[reference.external_id]


async def test_the_pdf_goes_with_the_xml(issuer, account):
    reference = await issued(issuer, account)
    _, file = await issuer.files(account, reference)
    assert (file.format, file.filename) == (FileFormat.PDF, f"{reference.external_id}.pdf")
    text = PdfReader(io.BytesIO(file.content)).pages[0].extract_text()
    assert str(reference.external_id) in text
    assert "SEM VALIDADE JURÍDICA" in text
    assert "CANCELADA" not in text


@pytest.mark.parametrize(
    ("kind", "word"),
    [("101101", "CANCELADA"), ("105102", "SUBSTITUÍDA"), ("305101", "CANCELADA")],
    ids=["cancelled", "replaced", "by the city"],
)
async def test_the_pdf_of_a_note_that_ended_says_so(issuer, account, simulator, kind, word):
    reference = await issued(issuer, account)
    simulator.end(reference.external_id, kind)
    xml, pdf, event = await issuer.files(account, reference)
    assert xml.content == simulator.notes[reference.external_id]
    assert word in PdfReader(io.BytesIO(pdf.content)).pages[0].extract_text()
    assert (event.format, event.filename) == (
        FileFormat.CANCELLATION, f"{reference.external_id}-cancelamento.xml"
    )
    assert b"<evento " in event.content


async def test_another_note_in_the_answer_is_not_taken_for_ours(issuer, account, simulator):
    first = await issued(issuer, account)
    other = replace(make_request(), number=43)
    await issuer.issue(account, other)
    wrong = simulator.notes[[key for key in simulator.notes if key != first.external_id][0]]
    body = json.dumps({"nfseXmlGZipB64": packed(wrong)}).encode()
    simulator.fail("GET", "/nfse/", Fault(status=200, body=body))
    with pytest.raises(Unavailable):
        await issuer.files(account, first)


@pytest.mark.parametrize("external_id", ["../../x", "1" * 49, "a" * 50])
async def test_only_an_access_key_goes_in_an_address(issuer, account, simulator, external_id):
    reference = DocumentReference("r", "1", 1, external_id=external_id)
    with pytest.raises(ValueError):
        await issuer.files(account, reference)
    assert simulator.calls == []


@pytest.mark.parametrize(
    "value",
    [None, "%%%", base64.b64encode(b"plain").decode(), packed(b"whole")[:-12]],
    ids=["none", "not-base64", "not-gzip", "cut"],
)
def test_a_document_that_cant_be_read_is_said_so(value):
    with pytest.raises(ValueError):
        unpack(value)


def test_a_small_answer_that_opens_into_a_huge_one_is_dropped():
    with pytest.raises(ValueError, match="too large"):
        unpack(packed(b"0" * (11 * 1024 * 1024)))


# --- the city's parameters ------------------------------------------------------------------------


async def test_whether_a_citys_companies_issue_here(issuer, account, simulator):
    simulator.cities["3550308"] = {"aderenteAmbienteNacional": 1, "aderenteEmissorNacional": 0}
    simulator.cities["3304557"] = {"aderenteAmbienteNacional": 1, "aderenteEmissorNacional": 1}
    assert await issuer.city(account, "3550308") == City(joined=True, issues_here=False)
    assert await issuer.city(account, "3304557") == City(joined=True, issues_here=True)
    assert await issuer.city(account, "1100015") == City(joined=False, issues_here=False)


JOINED = {"aderenteAmbienteNacional": 1, "aderenteEmissorNacional": 1}


async def test_a_company_that_is_ready_has_nothing_in_the_way(issuer, account, simulator):
    simulator.cities[account.config["municipality"]] = JOINED
    assert await issuer.check(account, {"cnpj": CNPJ}) == ()
    assert not simulator.sent("POST") and not simulator.notes


@pytest.mark.parametrize(
    ("agreed", "message"),
    [(JOINED | {"aderenteEmissorNacional": 0}, "cityIssuesElsewhere"), (None, "cityNotJoined")],
)
async def test_a_city_that_does_not_issue_here_is_said(issuer, account, simulator, agreed, message):
    if agreed:
        simulator.cities[account.config["municipality"]] = agreed
    (problem,) = await issuer.check(account, {"cnpj": CNPJ})
    assert problem.field == "config.municipality"
    assert problem.message.endswith(f".{message}")


async def test_what_is_not_filled_in_is_said_before_anything_is_sent(issuer, account, simulator):
    nowhere = replace(account, config={**account.config, "municipality": ""})
    (problem,) = await issuer.check(nowhere, {"cnpj": CNPJ})
    assert problem.field == "config.municipality"
    (problem,) = await issuer.check(account, {})
    assert problem.field == "issuer.tax_ids"
    with pytest.raises(InvalidCredential) as raised:
        await issuer.check(replace(account, sealed={}), {"cnpj": CNPJ})
    assert (raised.value.reason, raised.value.field) == ("missing", "certificate")
    with pytest.raises(InvalidCredential) as raised:
        await issuer.check(account, {"cnpj": OTHER_CNPJ})
    assert raised.value.reason == "other_holder"
    assert simulator.calls == []


async def test_a_certificate_sefin_turns_away_is_said(issuer, account, simulator):
    simulator.cities[account.config["municipality"]] = JOINED
    simulator.fail("GET", "/dps/", HTML)
    with pytest.raises(InvalidCredential):
        await issuer.check(account, {"cnpj": CNPJ})


@pytest.mark.parametrize("path", ["/dps/", "/convenio"])
async def test_a_service_that_is_down_is_not_called_ready(issuer, account, simulator, path):
    simulator.cities[account.config["municipality"]] = JOINED
    simulator.fail("GET", path, Fault(status=503, body=b"", content_type=""))
    with pytest.raises(Unavailable):
        await issuer.check(account, {"cnpj": CNPJ})


async def test_the_rate_a_city_charges(issuer, account, simulator):
    simulator.rates["3550308", "01.07.01.000"] = [
        {"Incidencia": "SIM", "Aliq": 2.9, "DtIni": "2022-12-30T00:00:00", "DtFim": None}
    ]
    when = date(2026, 12, 1)
    assert await issuer.iss_rate(account, "3550308", "01.07.01", when) == Decimal("2.9")
    assert await issuer.iss_rate(account, "3550308", "010601", when) is None


async def test_several_items_become_one_note(issuer, account):
    request = make_request(COMPANY, item("A"), item("B"))
    state = await issuer.issue(account, request)
    assert state.status is DocumentStatus.ISSUED
