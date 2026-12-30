"""One invoice, one fiscal document, whatever happens on the way (ADR 0109)."""
from __future__ import annotations

import io
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pypdf import PdfReader
from sqlalchemy import delete, select, update

from app.core.access_token_scopes import required_scope
from app.core.config import get_settings
from app.fiscal_documents import registry
from app.fiscal_documents.contract import (
    Account,
    CancelRequest,
    ConfigField,
    DocumentReference,
    DocumentState,
    DocumentStatus,
    Environment,
    InvalidCredential,
    IssueRequest,
    IssuerSpec,
    MissingField,
    Refusal,
    Refused,
    Unavailable,
    UnknownOutcome,
    Withheld,
)
from app.fiscal_documents.nfse_nacional.issuer import NfseNacional
from app.models.fiscal_document import (
    FiscalCredential,
    FiscalDocument,
    FiscalIssuerSettings,
    FiscalNumberSeries,
)
from app.models.invoice import Invoice, InvoiceLine
from app.models.invoice_attachment import InvoiceAttachment
from app.models.payee import Payee, PayeeTaxId
from app.models.product import Product
from app.models.transaction import Transaction
from app.models.workspace import Workspace, WorkspaceTaxId
from app.providers import get_storage_provider
from app.services import fiscal_document_service, invoice_service
from app.services import fiscal_issue_service as service
from app.services.fiscal_issue_service import CannotCancel, CannotIssue, Identity
from app.services.invoice_service import InvoiceError
from app.tasks import fiscal_document_tasks
from tests import nfse_simulator
from tests.conftest import TestSessionLocal
from tests.fiscal_certificates import CNPJ, PASSWORD, make_pfx
from tests.fiscal_fakes import InstantIssuer, QueuedIssuer, turn_on
from tests.nfse_simulator import Fault, Simulator
from tests.test_nfse_dps import ADDRESS, OTHER_CNPJ, make_account

URL = "/api/fiscal-documents"
NO = Refused((Refusal("E1", "The city says no"),))
TAKEN = Refused((Refusal("E2", "Number already used"),), number_taken=True)


class ScriptedIssuer(InstantIssuer):
    """Fails as told. `(error, True)` made the document and lost the answer."""

    spec = IssuerSpec(
        key="fake-scripted",
        name="Scripted",
        jurisdiction="XX",
        document_type="service",
        environments=(Environment.TEST, Environment.PRODUCTION),
        config_fields=(
            ConfigField("place", "Place", required=False),
            ConfigField("code", "Code", required=False),
        ),
        item_codes=("code",),
        can_cancel=True,
        series="7",
    )

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[IssueRequest] = []
        self.accounts: list[Account] = []
        self.consulted: list[DocumentReference] = []
        self.issue_script: list = []
        self.consult_script: list = []
        self.files_script: list = []
        self.cancelled: list[CancelRequest] = []
        self.cancel_script: list = []
        self.kept: tuple[Withheld, ...] = ()

    def validate(self, account, request):
        missing = super().validate(account, request)
        if request.document.details.get("incomplete"):
            missing += (MissingField("details.incomplete", "Fill it in"),)
        return missing

    def applied(self, account, request):
        return {"note": request.document.items[0].description}

    def withheld(self, account, request):
        return self.kept

    def _issued(self, slot):
        return replace(super()._issued(slot), withheld=self.kept)

    def locator(self, account, request):
        return f"{account.config.get('place')}-{request.series}-{request.number}"

    async def issue(self, account, request):
        self.sent.append(request)
        self.accounts.append(account)
        error, done = self.issue_script.pop(0) if self.issue_script else (None, True)
        state = await super().issue(account, request) if done else None
        if error:
            raise error
        return state

    async def consult(self, account, reference):
        self.consulted.append(reference)
        self.accounts.append(account)
        if self.consult_script:
            answer = self.consult_script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return await super().consult(account, reference)

    async def cancel(self, account, request):
        self.cancelled.append(request)
        error, done = self.cancel_script.pop(0) if self.cancel_script else (None, True)
        state = await super().cancel(account, request) if done else None
        if error:
            raise error
        return state

    async def files(self, account, reference):
        if self.files_script:
            raise self.files_script.pop(0)
        return await super().files(account, reference)


@pytest.fixture
def issuer():
    made = ScriptedIssuer()
    registry.register_issuer(made)
    yield made
    registry.unregister_issuer(made.spec.key)


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_local_path", str(tmp_path))


@pytest.fixture
async def business(session, test_workspace, issuer):
    test_workspace.kind = "business"
    test_workspace.tax_jurisdiction = "XX"
    session.add_all(
        [
            WorkspaceTaxId(workspace_id=test_workspace.id, kind="cnpj", value=CNPJ),
            FiscalIssuerSettings(
                workspace_id=test_workspace.id,
                issuer=issuer.spec.key,
                document_type="service",
                environment="production",
                config={"place": "here"},
            ),
        ]
    )
    await turn_on(session, test_workspace)
    return test_workspace


async def make_invoice(session, workspace, user, payee=None, **values) -> Invoice:
    values = {
        "status": "open",
        "currency": "BRL",
        "subtotal": Decimal("150.00"),
        "total": Decimal("150.00"),
        "payee_id": payee.id if payee else None,
        **values,
    }
    if values["status"] != "draft":
        values.setdefault("number", int(uuid.uuid4()) % 100000 + 1)
    invoice = Invoice(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        user_id=user.id,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 20),
        **values,
    )
    session.add(invoice)
    await session.flush()
    session.add(
        InvoiceLine(
            invoice_id=invoice.id,
            workspace_id=workspace.id,
            description="Design",
            quantity=Decimal("1.5"),
            unit_price=Decimal("100.00"),
            total=Decimal("150.00"),
        )
    )
    await session.commit()
    session.expunge(invoice)
    return invoice


@pytest.fixture
async def client_payee(session, business, test_user):
    payee = Payee(workspace_id=business.id, user_id=test_user.id, name="Acme", email="a@acme.test")
    session.add(payee)
    await session.flush()
    session.add(
        PayeeTaxId(
            payee_id=payee.id, workspace_id=business.id, kind="cnpj", value=OTHER_CNPJ
        )
    )
    await session.commit()
    await session.refresh(payee, ["tax_ids"])
    return payee


@pytest.fixture
async def invoice(session, business, test_user, client_payee):
    return await make_invoice(session, business, test_user, client_payee)


async def issue(session, workspace, invoice, environment=Environment.PRODUCTION, **answers):
    return await service.issue(session, workspace, invoice.id, environment, **answers)


async def resolve(session, document_id, **asked) -> FiscalDocument:
    document = await service.resolve(session, document_id, **asked)
    assert document is not None
    return document


async def load(session, invoice) -> Invoice:
    loaded = await invoice_service.get_invoice(session, invoice.id, invoice.workspace_id)
    assert loaded is not None
    return loaded


async def chosen(session, workspace) -> FiscalIssuerSettings:
    row = await fiscal_document_service.settings_for(session, workspace.id, "fake-scripted")
    assert row is not None
    return row


async def rows(session) -> list[FiscalDocument]:
    result = await session.scalars(
        select(FiscalDocument)
        .order_by(FiscalDocument.created_at)
        .execution_options(populate_existing=True)
    )
    return list(result)


async def make_due(session, document) -> None:
    document.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()


# --- Issuing --------------------------------------------------------------------------


async def test_an_invoice_becomes_a_document_with_its_file(session, business, invoice, issuer):
    document = await issue(session, business, invoice)
    assert (document.status, document.series, document.number) == ("issued", "7", 1)
    assert document.document_number == "1" and document.external_id and document.issued_at
    assert document.next_check_at is None
    [file] = (await session.scalars(select(InvoiceAttachment))).all()
    assert (file.kind, file.source, file.invoice_id) == ("fiscal", "fake-scripted", invoice.id)


async def test_the_issuer_gets_the_invoice_and_who_the_parties_are_now(
    session, business, invoice, client_payee, issuer
):
    client_payee.name = "Acme Corrected"
    await session.commit()
    await issue(session, business, invoice, details={"a": "b"}, customer={"street": "Main"})
    [sent] = issuer.sent
    data = sent.document
    assert data.issuer.tax_ids == {"cnpj": CNPJ}
    assert data.counterparty.name == "Acme Corrected"
    assert data.counterparty.tax_ids == {"cnpj": OTHER_CNPJ}
    assert data.counterparty.details == {"street": "Main"}
    assert data.details == {"a": "b"}
    [item] = data.items
    assert (item.quantity, item.unit_price, item.total) == (
        Decimal("1.5"),
        Decimal("100.00"),
        Decimal("150.00"),
    )
    assert data.total == Decimal("150.00") and data.issue_date == date(2026, 12, 1)


async def test_the_request_is_saved_before_it_goes_out(
    session, business, invoice, issuer, monkeypatch
):
    seen = {}

    async def look(account, request):
        async with TestSessionLocal() as other:
            [row] = await rows(other)
            seen.update(status=row.status, number=row.number, locator=row.locator)
            assert row.sent_at and row.next_check_at and row.payload["config"] == {"place": "here"}
        raise UnknownOutcome("lost")

    monkeypatch.setattr(issuer, "issue", look)
    await issue(session, business, invoice)
    assert seen == {"status": "pending", "number": 1, "locator": "here-7-1"}


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"status": "draft"}, "draft_invoice"),
        ({"status": "void"}, "void_invoice"),
        ({"direction": "payable", "origin": "imported", "number": None}, "payable_invoice"),
        ({"document_type": "credit_note"}, "not_an_invoice"),
    ],
    ids=["draft", "void", "payable", "credit note"],
)
async def test_some_invoices_never_issue(session, business, test_user, issuer, values, code):
    made = await make_invoice(session, business, test_user, **values)
    with pytest.raises(CannotIssue) as raised:
        await issue(session, business, made)
    assert raised.value.code == code
    assert issuer.sent == [] and await rows(session) == []


async def test_what_is_missing_takes_no_number(session, business, invoice, issuer):
    with pytest.raises(service.MissingData):
        await issue(session, business, invoice, details={"incomplete": True})
    await session.rollback()
    assert await rows(session) == []
    assert (await session.scalars(select(FiscalNumberSeries))).all() == []


async def test_a_bad_certificate_takes_no_number(session, business, invoice, issuer, monkeypatch):
    def expired(sealed, tax_ids):
        raise InvalidCredential("Expired", reason="expired")

    monkeypatch.setattr(issuer, "check_credentials", expired)
    with pytest.raises(InvalidCredential):
        await issue(session, business, invoice)
    await session.rollback()
    assert issuer.sent == [] and await rows(session) == []


async def test_a_real_document_never_comes_out_of_a_test_screen(
    session, business, invoice, issuer
):
    with pytest.raises(CannotIssue) as raised:
        await issue(session, business, invoice, Environment.TEST)
    assert raised.value.code == "environment_changed"
    assert issuer.sent == []


async def test_nobody_chosen_to_issue(session, business, invoice):
    settings = await chosen(session, business)
    settings.is_active = False
    await session.commit()
    with pytest.raises(CannotIssue) as raised:
        await issue(session, business, invoice)
    assert raised.value.code == "not_set_up"


# --- One document per invoice -----------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [(None, True), (UnknownOutcome("lost"), False), (Unavailable("down"), False)],
    ids=["issued", "unknown", "waiting"],
)
async def test_asking_twice_sends_once(session, business, invoice, issuer, answer):
    issuer.issue_script = [answer]
    await issue(session, business, invoice)
    with pytest.raises(CannotIssue) as raised:
        await issue(session, business, invoice)
    assert raised.value.code == "already_requested"
    assert len(issuer.sent) == 1 and len(await rows(session)) == 1


async def test_a_test_document_leaves_room_for_the_real_one(session, business, invoice, issuer):
    settings = await chosen(session, business)
    settings.environment = "test"
    await session.commit()
    await issue(session, business, invoice, Environment.TEST)
    settings.environment = "production"
    await session.commit()
    issuer.documents.clear()  # the fake has one shelf for both environments
    real = await issue(session, business, invoice)
    assert (real.status, real.number, real.environment) == ("issued", 1, "production")


# --- Refused ----------------------------------------------------------------------------


@pytest.mark.parametrize("discount", ["0", "10"])
async def test_an_invoice_with_no_lines_declares_its_total(
    client, auth_headers, business, issuer, discount
):
    """One that lost its lines while a draft, and one that never had any."""
    line = {"description": "Work", "quantity": 1, "unit_price": 300}
    new = {"currency": "BRL", "as_draft": True, "discount": discount}
    made = await client.post("/api/invoices", headers=auth_headers, json={**new, "lines": [line]})
    draft = f"/api/invoices/{made.json()['id']}"
    changed = await client.patch(draft, headers=auth_headers, json={"lines": [], "total": 150})
    assert changed.status_code == 200, changed.text
    bare = await client.post("/api/invoices", headers=auth_headers, json={**new, "total": 150})
    for invoice_id in (made.json()["id"], bare.json()["id"]):
        issued = await client.post(f"/api/invoices/{invoice_id}/issue", headers=auth_headers)
        assert issued.status_code == 200, issued.text
        sent = await client.post(
            URL,
            headers=auth_headers,
            json={"invoice_id": invoice_id, "environment": "production"},
        )
        assert sent.status_code == 201, sent.text
        document = issuer.sent[-1].document
        assert document.total == Decimal(150)
        assert document.discount == Decimal(discount)
        assert document.subtotal == Decimal(150) + Decimal(discount)


async def test_a_refusal_is_corrected_with_the_same_number(session, business, invoice, issuer):
    issuer.issue_script = [(NO, False)]
    refused = await issue(session, business, invoice, details={"code": "old"})
    assert refused.status == "refused" and refused.next_check_at is None
    assert refused.refusals == [{"code": "E1", "message": "The city says no"}]

    again = await issue(session, business, invoice, details={"code": "new"})
    assert (again.id, again.number, again.status) == (refused.id, 1, "issued")
    assert again.refusals == []
    first, second = issuer.sent
    assert first.request_id == second.request_id and first.number == second.number == 1
    assert second.document.details == {"code": "new"}


async def test_numbers_have_no_gap_and_no_repetition(
    session, business, test_user, invoice, issuer
):
    other = await make_invoice(session, business, test_user)
    third = await make_invoice(session, business, test_user)
    issuer.issue_script = [(NO, False)]
    await issue(session, business, invoice)
    assert (await issue(session, business, other)).number == 2
    assert (await issue(session, business, invoice)).number == 1
    assert (await issue(session, business, third)).number == 3


async def test_a_number_used_elsewhere_is_skipped(session, business, invoice, issuer):
    issuer.issue_script = [(TAKEN, False), (TAKEN, False)]
    document = await issue(session, business, invoice)
    assert (document.status, document.number, document.locator) == ("issued", 3, "here-7-3")
    assert len(await rows(session)) == 1


async def test_it_stops_skipping_and_says_why(session, business, invoice, issuer):
    issuer.issue_script = [(TAKEN, False)] * service.MAX_TAKEN_NUMBERS
    document = await issue(session, business, invoice)
    assert document.status == "refused" and document.refusals[0]["code"] == "E2"
    again = await issue(session, business, invoice)
    assert (again.status, again.number) == ("issued", service.MAX_TAKEN_NUMBERS + 1)


async def test_a_certificate_the_issuer_turns_down_can_be_changed(
    session, business, invoice, issuer
):
    issuer.issue_script = [(InvalidCredential("Not accepted"), False)]
    document = await issue(session, business, invoice)
    assert document.status == "refused"
    assert document.refusals == [{"code": "invalid_credential", "message": "Not accepted"}]
    assert (await issue(session, business, invoice)).status == "issued"


# --- Lost answers -----------------------------------------------------------------------


async def test_a_crash_after_saving_recovers_alone(
    session, business, test_user, invoice, issuer
):
    """The process died in the middle: nobody caught anything."""
    for number, made in ((1, False), (2, True)):
        current = invoice if number == 1 else await make_invoice(session, business, test_user)
        issuer.issue_script = [(KeyboardInterrupt(), made)]
        with pytest.raises(KeyboardInterrupt):
            await issue(session, business, current)
        await session.rollback()
        document = (await rows(session))[-1]
        assert document.status == "pending" and document.number == number

        # Too early: it may still be on its way.
        assert await fiscal_document_tasks.resolve_due(TestSessionLocal) == 0
        await make_due(session, document)
        assert await fiscal_document_tasks.resolve_due(TestSessionLocal) == 1
        document = (await rows(session))[-1]
        assert (document.status, document.number) == ("issued", number)
    assert len(issuer.documents) == 2
    assert len((await session.scalars(select(InvoiceAttachment))).all()) == 2




async def test_a_lost_answer_is_asked_about_and_not_sent_again(
    session, business, invoice, issuer
):
    issuer.issue_script = [(UnknownOutcome("timeout"), True)]
    document = await issue(session, business, invoice)
    assert document.status == "unknown"
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.status == "issued" and found.external_id
    assert len(issuer.sent) == 1
    assert issuer.consulted[0].locator == "here-7-1"


async def test_what_never_arrived_is_sent_again_as_it_was(
    session, business, invoice, client_payee, issuer
):
    issuer.issue_script = [(UnknownOutcome("timeout"), False)]
    document = await issue(session, business, invoice)
    client_payee.name = "Renamed meanwhile"
    settings = await chosen(session, business)
    settings.config = {"place": "elsewhere"}
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.status == "issued" and found.number == 1
    first, second = issuer.sent
    assert first == second
    assert {account.config["place"] for account in issuer.accounts} == {"here"}


async def test_an_error_nobody_foresaw_counts_as_unknown(session, business, invoice, issuer):
    issuer.issue_script = [(RuntimeError("bug"), True)]
    document = await issue(session, business, invoice)
    assert document.status == "unknown"
    assert (await resolve(session, document.id, asked=True)).status == "issued"
    assert len(issuer.sent) == 1


async def test_out_of_reach_waits_and_is_sent_later(session, business, invoice, issuer):
    issuer.issue_script = [(Unavailable("down"), False)]
    document = await issue(session, business, invoice)
    assert document.status == "pending" and document.sent_at is None
    await make_due(session, document)
    assert (await resolve(session, document.id)).status == "issued"


async def test_after_a_day_it_goes_back_to_the_person(session, business, invoice, issuer):
    issuer.issue_script = [(Unavailable("down"), False)]
    document = await issue(session, business, invoice)
    document.requested_at -= service.GIVE_UP + timedelta(minutes=1)
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.status == "refused" and found.refusals[0]["code"] == "unavailable"
    assert len(issuer.sent) == 1
    assert (await issue(session, business, invoice)).status == "issued"


async def test_one_never_sent_goes_back_after_a_day_even_if_nobody_answers(
    session, business, invoice, issuer
):
    issuer.issue_script = [(Unavailable("down"), False)]
    document = await issue(session, business, invoice)
    issuer.consult_script = [Unavailable("down"), InvalidCredential("expired")]
    await make_due(session, document)
    assert (await resolve(session, document.id)).status == "pending"
    document.requested_at -= service.GIVE_UP + timedelta(minutes=1)
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.status == "refused" and found.refusals[0]["code"] == "unavailable"
    assert found.next_check_at is None and len(issuer.sent) == 1


async def test_an_unknown_document_is_never_given_up_on(session, business, invoice, issuer):
    issuer.issue_script = [(UnknownOutcome("lost"), True)]
    document = await issue(session, business, invoice)
    document.requested_at -= timedelta(days=30)
    issuer.consult_script = [Unavailable("down"), InvalidCredential("expired")]
    for _ in range(2):
        await make_due(session, document)
        document = await resolve(session, document.id)
        assert document.status == "unknown"
        assert document.next_check_at is not None
        wait = service._utc(document.next_check_at) - datetime.now(timezone.utc)
        assert timedelta(minutes=50) < wait <= timedelta(hours=1)


async def test_nobody_touches_what_is_being_sent(session, business, invoice, issuer):
    issuer.issue_script = [(KeyboardInterrupt(), True)]
    with pytest.raises(KeyboardInterrupt):
        await issue(session, business, invoice)
    await session.rollback()
    [document] = await rows(session)
    assert (await resolve(session, document.id, asked=True)).status == "pending"
    assert issuer.consulted == []


async def test_a_resend_that_lost_the_race_sends_nothing(
    session, business, invoice, issuer, monkeypatch
):
    """Two checks hear it never arrived. The one that comes second stops."""
    issuer.issue_script = [(UnknownOutcome("lost"), False)]
    document = await issue(session, business, invoice)
    real = issuer.consult

    async def meanwhile(account, reference):
        monkeypatch.setattr(issuer, "consult", real)
        async with TestSessionLocal() as other:
            await service.resolve(other, document.id, asked=True)
        return DocumentState(DocumentStatus.NOT_FOUND)

    monkeypatch.setattr(issuer, "consult", meanwhile)
    found = await resolve(session, document.id, asked=True)
    assert found.status == "issued"
    assert len(issuer.sent) == 2


async def test_a_file_that_failed_comes_later(session, business, invoice, issuer):
    issuer.files_script = [Unavailable("down")]
    document = await issue(session, business, invoice)
    assert document.status == "issued" and document.next_check_at is not None
    assert (await session.scalars(select(InvoiceAttachment))).all() == []
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.next_check_at is None
    assert len((await session.scalars(select(InvoiceAttachment))).all()) == 1


async def test_an_issued_document_never_goes_back(session, business, invoice, issuer):
    await issue(session, business, invoice)
    [document] = await rows(session)
    for state in (DocumentStatus.NOT_FOUND, DocumentStatus.PROCESSING, DocumentStatus.REFUSED):
        issuer.consult_script = [DocumentState(state)]
        found = await resolve(session, document.id, asked=True)
        assert (found.status, found.next_check_at) == ("issued", None)
    assert len(issuer.sent) == 1


async def test_a_document_cancelled_elsewhere_is_noticed(session, business, invoice, issuer):
    document = await issue(session, business, invoice)
    ended = datetime(2026, 12, 5, tzinfo=timezone.utc)
    issuer.consult_script = [DocumentState(DocumentStatus.CANCELLED, cancelled_at=ended)]
    found = await resolve(session, document.id, asked=True)
    assert found.status == "cancelled" and found.external_id
    issuer.documents.clear()
    assert (await issue(session, business, invoice)).number == 2


async def test_one_that_breaks_stops_none_of_the_others(
    session, business, test_user, invoice, issuer, monkeypatch
):
    other = await make_invoice(session, business, test_user)
    issuer.issue_script = [(UnknownOutcome("lost"), True)] * 2
    broken = await issue(session, business, invoice)
    await make_due(session, broken)
    await make_due(session, await issue(session, business, other))
    real = service.resolve

    async def breaks(session, document_id):
        if document_id == broken.id:
            raise RuntimeError("the database went away")
        return await real(session, document_id)

    monkeypatch.setattr(service, "resolve", breaks)
    assert await fiscal_document_tasks.resolve_due(TestSessionLocal) == 2
    assert [row.status for row in await rows(session)] == ["unknown", "issued"]


async def test_a_queue_is_followed_to_its_end(session, business, invoice):
    queued = QueuedIssuer()
    registry.register_issuer(queued)
    try:
        await fiscal_document_service.save_settings(
            session, business, queued, Environment.TEST, {"branch": "main"}
        )
        await fiscal_document_service.save_credentials(session, business, queued, {"access": "k"})
        document = await issue(session, business, invoice, Environment.TEST)
        assert document.status == "processing"
        assert "access" not in str(document.payload)
        for expected in ("processing", "issued"):
            await make_due(session, document)
            document = await resolve(session, document.id)
            assert document.status == expected
    finally:
        registry.unregister_issuer(queued.spec.key)


# --- Suspended on the way (ADR 0052) -------------------------------------------------


async def suspend(workspace_id, status="suspended") -> None:
    async with TestSessionLocal() as own:
        await own.execute(
            update(Workspace).where(Workspace.id == workspace_id).values(status=status)
        )
        await own.commit()


def suspend_during(monkeypatch, issuer, call: str, workspace_id) -> None:
    """The administrator suspends it while the issuer answers, once."""
    real = getattr(issuer, call)

    async def answered(*args):
        monkeypatch.setattr(issuer, call, real)
        try:
            return await real(*args)
        finally:
            await suspend(workspace_id)

    monkeypatch.setattr(issuer, call, answered)


async def test_one_suspended_since_the_list_was_made_is_left_alone(
    session, business, invoice, issuer
):
    issuer.issue_script = [(Unavailable("down"), False)]
    document = await issue(session, business, invoice)
    await make_due(session, document)
    due = document.next_check_at.replace(tzinfo=None)
    await suspend(business.id)
    found = await resolve(session, document.id)
    assert found.status == "pending"
    assert found.next_check_at and found.next_check_at.replace(tzinfo=None) == due
    assert len(issuer.sent) == 1 and issuer.consulted == []
    await suspend(business.id, "active")
    assert (await resolve(session, document.id)).status == "issued"


@pytest.mark.parametrize("answer", [None, Unavailable("down")])
async def test_suspended_while_asking_nothing_is_sent_or_given_up(
    session, business, invoice, issuer, monkeypatch, answer
):
    issuer.issue_script = [(Unavailable("down"), False)]
    document = await issue(session, business, invoice)
    document.requested_at -= service.GIVE_UP - timedelta(minutes=1)
    await make_due(session, document)
    issuer.consult_script = [answer] if answer else []
    suspend_during(monkeypatch, issuer, "consult", business.id)
    found = await resolve(session, document.id)
    assert found.status == "pending" and found.next_check_at is not None
    assert len(issuer.sent) == 1
    await suspend(business.id, "active")
    await make_due(session, found)
    assert (await resolve(session, document.id)).status == "issued"


async def test_suspended_while_it_is_sent_it_is_found_later_and_not_sent_again(
    session, business, invoice, issuer, monkeypatch
):
    suspend_during(monkeypatch, issuer, "issue", business.id)
    document = await issue(session, business, invoice)
    # Sent and not known to be issued: never one to give up on or to send blindly.
    assert document.status == "pending" and document.sent_at is not None
    assert await file_names(session) == []
    await suspend(business.id, "active")
    document.requested_at -= timedelta(days=30)
    await make_due(session, document)
    assert (await resolve(session, document.id)).status == "issued"
    assert len(issuer.sent) == 1 and len(await file_names(session)) == 1


async def test_suspended_while_it_is_cancelled_it_is_finished_later(
    session, business, invoice, issuer, monkeypatch
):
    issued = await issue(session, business, invoice)
    suspend_during(monkeypatch, issuer, "cancel", business.id)
    document = await cancel(session, issued)
    assert document.status == "issued" and document.cancel_requested_at
    await suspend(business.id, "active")
    await make_due(session, document)
    assert (await resolve(session, document.id)).status == "cancelled"
    assert len(issuer.cancelled) == 1


async def test_suspended_while_its_files_come_they_are_filed_later(
    session, business, invoice, issuer, monkeypatch
):
    workspace_id = business.id
    suspend_during(monkeypatch, issuer, "files", workspace_id)
    document = await issue(session, business, invoice)
    assert document.status == "issued" and document.next_check_at is not None
    assert await file_names(session) == []
    await suspend(workspace_id, "active")
    await make_due(session, document)
    assert (await resolve(session, document.id)).next_check_at is None
    assert len(await file_names(session)) == 1


# --- Cancelling ------------------------------------------------------------------------


WHY = "The service was not provided"


async def cancel(session, document) -> FiscalDocument:
    return await service.cancel(session, document.workspace_id, document.id, WHY, "2")


async def file_names(session) -> list[str]:
    return sorted((await session.scalars(select(InvoiceAttachment.filename))).all())


async def test_a_document_is_cancelled_and_its_event_kept(session, business, invoice, issuer):
    document = await cancel(session, await issue(session, business, invoice))
    assert document.status == "cancelled" and document.cancelled_at
    assert (document.cancel_reason, document.cancel_reason_code) == (WHY, "2")
    assert document.next_check_at is None
    [asked] = issuer.cancelled
    assert (asked.reason, asked.reason_code) == (WHY, "2")
    assert asked.reference.external_id == document.external_id
    key = document.external_id
    assert await file_names(session) == [f"{key}-cancelled.xml", f"{key}.xml"]


async def test_another_is_issued_after_and_both_stay(session, business, invoice, issuer):
    first = await cancel(session, await issue(session, business, invoice))
    second = await issue(session, business, invoice)
    assert (first.number, second.number) == (1, 2)
    assert [row.status for row in await rows(session)] == ["cancelled", "issued"]


async def test_a_refused_cancellation_leaves_it_standing(session, business, invoice, issuer):
    issuer.cancel_script = [(NO, False)]
    document = await cancel(session, await issue(session, business, invoice))
    assert document.status == "issued" and document.cancel_requested_at is None
    assert document.cancel_refusals == [{"code": "E1", "message": "The city says no"}]
    assert document.next_check_at is None
    again = await cancel(session, document)
    assert again.status == "cancelled" and again.cancel_refusals == []


@pytest.mark.parametrize("arrived", [True, False], ids=["arrived", "never arrived"])
async def test_a_cancellation_whose_answer_was_lost(session, business, invoice, issuer, arrived):
    issuer.cancel_script = [(UnknownOutcome("timeout"), arrived)]
    document = await cancel(session, await issue(session, business, invoice))
    assert document.status == "issued" and document.cancel_requested_at
    assert document.next_check_at is not None
    with pytest.raises(CannotCancel) as raised:
        await cancel(session, document)
    assert raised.value.code == "already_requested"
    await session.rollback()
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.status == "cancelled" and found.next_check_at is None
    assert len(issuer.cancelled) == (1 if arrived else 2)
    assert len(await file_names(session)) == 2


async def test_a_cancellation_is_saved_before_it_goes_out(session, business, invoice, issuer):
    issued = await issue(session, business, invoice)
    issuer.cancel_script = [(KeyboardInterrupt(), True)]
    with pytest.raises(KeyboardInterrupt):
        await cancel(session, issued)
    await session.rollback()
    [document] = await rows(session)
    assert document.cancel_requested_at and document.cancel_reason == WHY
    await make_due(session, document)
    assert (await resolve(session, document.id)).status == "cancelled"


async def test_looking_while_it_is_being_cancelled_sends_nothing(
    session, business, invoice, issuer
):
    issued = await issue(session, business, invoice)
    issuer.cancel_script = [(KeyboardInterrupt(), False)]
    with pytest.raises(KeyboardInterrupt):
        await cancel(session, issued)
    await session.rollback()
    [document] = await rows(session)
    found = await resolve(session, document.id, asked=True)
    assert found.status == "issued" and found.cancel_requested_at
    assert len(issuer.cancelled) == 1


async def test_after_a_day_a_cancellation_goes_back_to_the_person(
    session, business, invoice, issuer
):
    issuer.cancel_script = [(Unavailable("down"), False)]
    document = await cancel(session, await issue(session, business, invoice))
    assert document.cancel_requested_at is not None
    document.cancel_requested_at -= service.GIVE_UP + timedelta(minutes=1)
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.status == "issued" and found.cancel_requested_at is None
    assert found.cancel_refusals[0]["code"] == "unavailable"
    assert len(issuer.cancelled) == 1


async def test_a_cancellation_nobody_can_ask_about_is_not_given_up_on(
    session, business, invoice, issuer
):
    issuer.cancel_script = [(UnknownOutcome("lost"), True)]
    document = await cancel(session, await issue(session, business, invoice))
    assert document.cancel_requested_at is not None
    document.cancel_requested_at -= timedelta(days=30)
    issuer.consult_script = [Unavailable("down")]
    await make_due(session, document)
    waiting = await resolve(session, document.id)
    assert waiting.cancel_requested_at and waiting.next_check_at
    await make_due(session, waiting)
    assert (await resolve(session, document.id)).status == "cancelled"


async def test_a_cancellation_that_takes_its_time(session, business, invoice, issuer):
    issued = await issue(session, business, invoice)
    issuer.cancel_script = [(None, False)]
    # No answer at all counts as one still to come.
    document = await cancel(session, issued)
    issuer.consult_script = [DocumentState(DocumentStatus.PROCESSING)]
    await make_due(session, document)
    document = await resolve(session, document.id)
    assert document.status == "issued" and document.cancel_requested_at
    assert len(issuer.cancelled) == 1


async def test_the_files_of_a_cancelled_one_come_later(session, business, invoice, issuer):
    issued = await issue(session, business, invoice)
    issuer.files_script = [Unavailable("down")]
    document = await cancel(session, issued)
    assert document.status == "cancelled" and document.next_check_at is not None
    assert len(await file_names(session)) == 1
    await make_due(session, document)
    found = await resolve(session, document.id)
    assert found.next_check_at is None and len(await file_names(session)) == 2


async def test_only_what_was_issued_is_cancelled(session, business, invoice, issuer):
    issuer.issue_script = [(NO, False)]
    refused = await issue(session, business, invoice)
    with pytest.raises(CannotCancel) as raised:
        await cancel(session, refused)
    assert raised.value.code == "not_issued"
    assert issuer.cancelled == []


async def test_an_issuer_that_does_not_cancel(session, business, invoice, issuer, monkeypatch):
    document = await issue(session, business, invoice)
    assert service.can_cancel(document)
    monkeypatch.setattr(issuer, "spec", replace(issuer.spec, can_cancel=False))
    assert not service.can_cancel(document)
    with pytest.raises(CannotCancel) as raised:
        await cancel(session, document)
    assert raised.value.code == "not_supported"
    document.issuer = "gone"
    assert not service.can_cancel(document)


async def test_a_bad_certificate_cancels_nothing(session, business, invoice, issuer, monkeypatch):
    document = await issue(session, business, invoice)

    def expired(sealed, tax_ids):
        raise InvalidCredential("Expired", reason="expired")

    monkeypatch.setattr(issuer, "check_credentials", expired)
    with pytest.raises(InvalidCredential):
        await cancel(session, document)
    await session.rollback()
    [row] = await rows(session)
    assert row.cancel_requested_at is None and issuer.cancelled == []


# --- The invoice around it ----------------------------------------------------------------


@pytest.mark.parametrize("status", ["pending", "processing", "unknown", "issued"])
async def test_an_invoice_with_a_real_document_is_not_voided(
    session, business, invoice, issuer, status
):
    document = await issue(session, business, invoice)
    document.status = status
    await session.commit()
    loaded = await load(session, invoice)
    with pytest.raises(InvoiceError) as raised:
        await invoice_service.void_invoice(session, loaded)
    assert raised.value.code == "void_with_fiscal_document"


@pytest.mark.parametrize(
    ("status", "environment"),
    [("refused", "production"), ("cancelled", "production"), ("issued", "test")],
)
async def test_a_document_that_does_not_count_lets_it_be_voided(
    session, business, invoice, issuer, status, environment
):
    document = await issue(session, business, invoice)
    document.status, document.environment = status, environment
    await session.commit()
    loaded = await load(session, invoice)
    assert (await invoice_service.void_invoice(session, loaded)).status == "void"


async def test_notes_change_and_amounts_do_not_once_issued(
    client, auth_headers, business, invoice, issuer, session
):
    await issue(session, business, invoice)
    url = f"/api/invoices/{invoice.id}"
    kept = await client.patch(url, headers=auth_headers, json={"internal_notes": "sent"})
    assert kept.status_code == 200
    refused = await client.patch(url, headers=auth_headers, json={"issue_date": "2026-11-01"})
    assert refused.status_code >= 400
    assert (await client.delete(url, headers=auth_headers)).status_code >= 400
    voided = await client.post(f"{url}/void", headers=auth_headers)
    assert voided.json()["detail"]["code"] == "void_with_fiscal_document"


# --- Preview ------------------------------------------------------------------------------


async def test_the_preview_says_what_is_missing_and_saves_nothing(
    client, auth_headers, invoice, issuer, session
):
    response = await client.post(
        f"{URL}/preview",
        headers=auth_headers,
        json={"invoice_id": str(invoice.id), "details": {"incomplete": True}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["missing"] == [{"field": "details.incomplete", "message": "Fill it in"}]
    assert (body["environment"], body["customer_name"], body["total"]) == (
        "production",
        "Acme",
        "150.00",
    )
    assert issuer.sent == [] and await rows(session) == []


async def test_the_preview_takes_a_tax_id_as_long_as_a_client_may_have(
    client, auth_headers, invoice, client_payee, issuer, session
):
    long = "X" * 120
    saved = await client.patch(
        f"/api/payees/{client_payee.id}",
        headers=auth_headers,
        json={"tax_ids": [{"kind": "other", "value": long}]},
    )
    assert saved.status_code == 200, saved.text
    response = await client.post(
        f"{URL}/preview", headers=auth_headers, json={"invoice_id": str(invoice.id)}
    )
    assert response.status_code == 200, response.text
    assert response.json()["customer_tax_ids"] == [{"kind": "other", "value": long}]


async def test_what_was_filled_in_is_there_next_time(
    session, business, test_user, client_payee, invoice, issuer
):
    issuer.issue_script = [(NO, False)]
    await issue(session, business, invoice, details={"code": "1"}, customer={"street": "Main"})
    loaded = await load(session, invoice)
    same = (await service.preview(session, business, loaded)).document
    assert (same.details, same.counterparty.details) == ({"code": "1"}, {"street": "Main"})

    # Another invoice of the same client: who they are, not what was done.
    other = await make_invoice(session, business, test_user, client_payee)
    loaded = await load(session, other)
    new = (await service.preview(session, business, loaded)).document
    assert (new.details, new.counterparty.details) == ({}, {"street": "Main"})


async def test_what_was_filled_in_for_the_client_is_the_newest(
    session, business, test_user, client_payee, invoice, issuer
):
    issuer.issue_script = [(NO, False)]
    await issue(session, business, invoice, customer={"street": "Old"})
    other = await make_invoice(session, business, test_user, client_payee)
    await issue(session, business, other, customer={"street": "New"})
    loaded = await load(session, invoice)
    again = (await service.preview(session, business, loaded)).document
    assert again.counterparty.details == {"street": "New"}


async def details_of(session, payee) -> dict | None:
    return await session.scalar(select(Payee.fiscal_details).where(Payee.id == payee.id))


async def test_the_client_record_is_what_goes_in_the_document(
    session, business, client_payee, invoice, issuer
):
    client_payee.fiscal_details = {"street": "Main"}
    await session.commit()
    await issue(session, business, invoice)
    assert issuer.sent[0].document.counterparty.details == {"street": "Main"}


async def test_what_is_filled_in_while_issuing_stays_on_the_client(
    session, business, client_payee, invoice, issuer
):
    client_payee.address = "Rua A, 1 - as typed"
    client_payee.fiscal_details = {"street": "Old", "complement": "2"}
    await session.commit()
    typed = {"street": " New ", "complement": "", "country": ""}
    loaded = await load(session, invoice)
    await service.preview(session, business, loaded, customer=typed)
    assert await details_of(session, client_payee) == {"street": "Old", "complement": "2"}
    await issue(session, business, invoice, customer=typed)
    assert await details_of(session, client_payee) == {"street": "New"}
    assert await session.scalar(select(Payee.address)) == "Rua A, 1 - as typed"


async def test_a_correction_on_the_record_beats_the_last_document(
    session, business, test_user, client_payee, invoice, issuer
):
    await issue(session, business, invoice, customer={"street": "Old"})
    client_payee.fiscal_details = {"street": "New"}
    await session.commit()
    other = await make_invoice(session, business, test_user, client_payee)
    seen = await service.preview(session, business, await load(session, other))
    assert seen.document.counterparty.details == {"street": "New"}


async def test_a_client_from_before_the_record_had_them_loses_nothing(
    session, business, test_user, client_payee, invoice, issuer
):
    """Filled in when only the document kept it: read from there, then kept."""
    await issue(session, business, invoice, customer={"street": "Main"})
    client_payee.fiscal_details = None
    await session.commit()
    other = await make_invoice(session, business, test_user, client_payee)
    seen = await service.preview(session, business, await load(session, other))
    assert seen.document.counterparty.details == {"street": "Main"}
    await issue(session, business, other)
    assert await details_of(session, client_payee) == {"street": "Main"}


async def test_details_cleared_on_the_record_do_not_come_back(
    session, business, test_user, client_payee, invoice, issuer
):
    await issue(session, business, invoice, customer={"street": "Main"})
    client_payee.fiscal_details = {}
    await session.commit()
    other = await make_invoice(session, business, test_user, client_payee)
    seen = await service.preview(session, business, await load(session, other))
    assert seen.document.counterparty.details == {}


# --- Corrected on the way ----------------------------------------------------------------


CPF = "52998224725"


async def payee_as_saved(session, payee) -> tuple[str, dict[str, str]]:
    name = await session.scalar(select(Payee.name).where(Payee.id == payee.id))
    ids = await session.execute(
        select(PayeeTaxId.kind, PayeeTaxId.value).where(PayeeTaxId.payee_id == payee.id)
    )
    return name, {kind: value for kind, value in ids}


async def test_a_client_is_corrected_with_the_document(
    session, business, invoice, client_payee, issuer
):
    fixed = Identity("  Acme Ltda ", {"cnpj": "", "cpf": "529.982.247-25"})
    loaded = await load(session, invoice)
    seen = await service.preview(session, business, loaded, identity=fixed)
    assert (seen.document.counterparty.name, seen.missing) == ("Acme Ltda", ())
    assert seen.document.counterparty.tax_ids == {"cpf": CPF}
    await session.rollback()
    await session.refresh(business)
    await session.refresh(client_payee)
    assert await payee_as_saved(session, client_payee) == ("Acme", {"cnpj": OTHER_CNPJ})

    await issue(session, business, invoice, identity=fixed)
    assert issuer.sent[0].document.counterparty.tax_ids == {"cpf": CPF}
    assert await payee_as_saved(session, client_payee) == ("Acme Ltda", {"cpf": CPF})


async def test_a_client_keeps_what_was_not_corrected(
    session, business, invoice, client_payee, issuer
):
    await issue(session, business, invoice, identity=Identity(tax_ids={"cpf": CPF}))
    assert await payee_as_saved(session, client_payee) == ("Acme", {"cnpj": OTHER_CNPJ, "cpf": CPF})


@pytest.mark.parametrize(
    ("identity", "field"),
    [
        (Identity(tax_ids={"cpf": "11111111111"}), "counterparty.tax_ids"),
        (Identity(tax_ids={"nonsense": "1"}), "counterparty.tax_ids"),
        (Identity(name="Beta"), "counterparty.name"),
    ],
    ids=["wrong number", "unknown kind", "name of another client"],
)
async def test_a_wrong_correction_saves_and_sends_nothing(
    session, business, test_user, invoice, client_payee, issuer, identity, field
):
    session.add(Payee(workspace_id=business.id, user_id=test_user.id, name="beta"))
    await session.commit()
    loaded = await load(session, invoice)
    seen = await service.preview(session, business, loaded, identity=identity)
    assert [each.field for each in seen.missing] == [field]
    with pytest.raises(service.MissingData) as raised:
        await issue(session, business, invoice, identity=identity)
    assert [each.field for each in raised.value.fields] == [field]
    await session.rollback()
    await session.refresh(client_payee)
    assert issuer.sent == [] and await rows(session) == []
    assert await payee_as_saved(session, client_payee) == ("Acme", {"cnpj": OTHER_CNPJ})


async def test_who_is_charged_with_no_client_saved_is_there_next_time(
    session, business, test_user, issuer
):
    issuer.issue_script = [(NO, False)]
    made = await make_invoice(session, business, test_user)
    await issue(session, business, made, identity=Identity("Ana", {"cpf": CPF}))
    again = (await service.preview(session, business, await load(session, made))).document
    assert (again.counterparty.name, again.counterparty.tax_ids) == ("Ana", {"cpf": CPF})


async def with_product(session, business, test_user, invoice, **refs) -> Product:
    """A product on the invoice's lines that have none yet."""
    product = Product(
        workspace_id=business.id, user_id=test_user.id, name=str(uuid.uuid4()), fiscal_refs=refs
    )
    session.add(product)
    await session.flush()
    await session.execute(
        update(InvoiceLine)
        .where(InvoiceLine.invoice_id == invoice.id, InvoiceLine.product_id.is_(None))
        .values(product_id=product.id)
    )
    await session.commit()
    return product


async def refs_of(session, product) -> dict[str, str]:
    refs = await session.scalar(select(Product.fiscal_refs).where(Product.id == product.id))
    return refs or {}


async def test_a_code_chosen_stays_with_the_product(
    session, business, test_user, invoice, issuer
):
    product = await with_product(session, business, test_user, invoice, code="1", gtin="9")
    seen = await service.preview(session, business, await load(session, invoice))
    assert seen.codes_kept_in == "product"
    await issue(session, business, invoice, details={"code": " 2 ", "note": "x"})
    assert await refs_of(session, product) == {"code": "2", "gtin": "9"}
    assert (await chosen(session, business)).config == {"place": "here"}


async def test_a_code_of_one_sale_alone_is_not_kept(
    session, business, test_user, invoice, issuer, monkeypatch
):
    monkeypatch.setattr(issuer, "lasting", lambda codes: {})
    product = await with_product(session, business, test_user, invoice, code="1", gtin="9")
    await issue(session, business, invoice, details={"code": "2"})
    assert await refs_of(session, product) == {"code": "1", "gtin": "9"}


async def test_a_code_for_several_products_never_changes_the_one_they_have(
    session, business, test_user, invoice, issuer
):
    has = await with_product(session, business, test_user, invoice, code="1")
    session.add(
        InvoiceLine(
            invoice_id=invoice.id,
            workspace_id=business.id,
            description="Hosting",
            quantity=Decimal(1),
            unit_price=Decimal(0),
            total=Decimal(0),
        )
    )
    await session.commit()
    without = await with_product(session, business, test_user, invoice)
    await issue(session, business, invoice, details={"code": "2"})
    assert await refs_of(session, has) == {"code": "1"}
    assert await refs_of(session, without) == {"code": "2"}


async def test_the_first_code_with_no_product_is_the_usual_one(
    session, business, test_user, client_payee, invoice, issuer
):
    seen = await service.preview(session, business, await load(session, invoice))
    assert seen.codes_kept_in == "settings"
    await issue(session, business, invoice, details={"code": "2"})
    assert (await chosen(session, business)).config == {"place": "here", "code": "2"}

    # From then on, another one is for that document alone.
    other = await make_invoice(session, business, test_user, client_payee)
    seen = await service.preview(session, business, await load(session, other))
    assert seen.codes_kept_in is None
    await issue(session, business, other, details={"code": "3"})
    assert (await chosen(session, business)).config == {"place": "here", "code": "2"}


async def test_a_code_is_not_kept_when_nothing_was_sent(session, business, invoice, issuer):
    with pytest.raises(service.MissingData):
        await issue(session, business, invoice, details={"code": "2", "incomplete": True})
    await session.commit()
    assert (await chosen(session, business)).config == {"place": "here"}


# --- The API ------------------------------------------------------------------------------


def body_for(invoice, **values) -> dict:
    return {"invoice_id": str(invoice.id), "environment": "production", **values}


async def test_the_whole_way_through_the_api(client, auth_headers, invoice, issuer):
    issuer.issue_script = [(UnknownOutcome("lost"), True)]
    made = await client.post(URL, headers=auth_headers, json=body_for(invoice))
    assert made.status_code == 201
    document = made.json()
    assert (document["status"], document["customer_name"]) == ("unknown", "Acme")
    one = f"{URL}/{document['id']}"
    assert (await client.get(one, headers=auth_headers)).json()["status"] == "unknown"
    fresh = await client.post(f"{one}/refresh", headers=auth_headers)
    assert fresh.json()["status"] == "issued"
    listed = await client.get(URL, headers=auth_headers, params={"invoice_id": str(invoice.id)})
    assert listed.json() == {"items": [fresh.json()], "total": 1}
    nothing = await client.get(URL, headers=auth_headers, params={"invoice_id": str(uuid.uuid4())})
    assert nothing.json() == {"items": [], "total": 0}


async def test_the_screen_gets_and_sends_all_of_it(client, auth_headers, invoice, issuer):
    asked = {
        "invoice_id": str(invoice.id),
        "customer_name": "Acme Ltda",
        "customer_tax_ids": [{"kind": "cnpj", "value": ""}, {"kind": "cpf", "value": CPF}],
    }
    seen = (await client.post(f"{URL}/preview", headers=auth_headers, json=asked)).json()
    assert seen["customer_name"] == "Acme Ltda"
    assert seen["customer_tax_ids"] == [{"kind": "cpf", "value": CPF}]
    assert (seen["customer_address"], seen["customer_saved"]) == (None, True)
    assert (seen["subtotal"], seen["discount"]) == ("150.00", "0.00")
    assert (seen["applied"], seen["codes_kept_in"]) == ({"note": "Design"}, "settings")
    made = await client.post(
        URL, headers=auth_headers, json={**asked, "environment": "production"}
    )
    assert (made.status_code, made.json()["customer_name"]) == (201, "Acme Ltda")
    assert made.json()["competence_date"] == invoice.issue_date.isoformat()


async def test_a_document_says_which_files_it_has(
    client, auth_headers, viewer_auth_headers, invoice, issuer
):
    made = (await client.post(URL, headers=auth_headers, json=body_for(invoice))).json()
    [file] = made["files"]
    assert (file["format"], file["filename"].endswith(".xml")) == ("xml", True)
    [listed] = (await client.get(URL, headers=viewer_auth_headers)).json()["items"]
    assert listed["files"] == [file]
    got = await client.get(
        f"/api/invoices/{invoice.id}/attachments/{file['id']}", headers=viewer_auth_headers
    )
    assert got.status_code == 200 and got.content


async def test_the_api_names_what_is_missing(client, auth_headers, invoice, issuer):
    response = await client.post(
        URL, headers=auth_headers, json=body_for(invoice, details={"incomplete": True})
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "missing_data"
    assert detail["fields"] == [{"field": "details.incomplete", "message": "Fill it in"}]


async def test_the_api_says_it_was_already_asked_for(client, auth_headers, invoice, issuer):
    await client.post(URL, headers=auth_headers, json=body_for(invoice))
    again = await client.post(URL, headers=auth_headers, json=body_for(invoice))
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_requested")


async def test_cancelling_through_the_api(client, auth_headers, invoice, issuer):
    made = (await client.post(URL, headers=auth_headers, json=body_for(invoice))).json()
    assert made["can_cancel"] and made["cancel_requested_at"] is None
    assert made["document_name"] == "Scripted"
    url = f"{URL}/{made['id']}/cancel"
    blank = await client.post(url, headers=auth_headers, json={"reason": "  "})
    assert blank.status_code == 422
    issuer.cancel_script = [(NO, False)]
    refused = await client.post(url, headers=auth_headers, json={"reason": WHY})
    assert (refused.status_code, refused.json()["status"]) == (200, "issued")
    assert refused.json()["cancel_refusals"] == [{"code": "E1", "message": "The city says no"}]
    done = (await client.post(url, headers=auth_headers, json={"reason": f" {WHY} "})).json()
    assert (done["status"], done["cancel_reason"]) == ("cancelled", WHY)
    assert {file["format"] for file in done["files"]} == {"xml", "cancellation"}
    again = await client.post(url, headers=auth_headers, json={"reason": WHY})
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "not_issued")


async def test_a_viewer_sees_and_does_not_issue(
    client, auth_headers, viewer_auth_headers, invoice, issuer
):
    made = (await client.post(URL, headers=auth_headers, json=body_for(invoice))).json()
    one = f"{URL}/{made['id']}"
    assert (await client.get(URL, headers=viewer_auth_headers)).json()["total"] == 1
    assert (await client.get(one, headers=viewer_auth_headers)).status_code == 200
    for url, body in (
        (URL, body_for(invoice)),
        (f"{URL}/preview", {"invoice_id": str(invoice.id)}),
        (f"{one}/refresh", None),
        (f"{one}/cancel", {"reason": WHY}),
    ):
        response = await client.post(url, headers=viewer_auth_headers, json=body)
        assert response.status_code == 403
    assert len(issuer.sent) == 1


async def test_another_workspace_knows_nothing_of_it(
    client, auth_headers, session, business, test_user, invoice, issuer
):
    """A document and an invoice of a workspace the person isn't looking at."""
    from app.models.workspace import Workspace, WorkspaceMember

    other = Workspace(
        name="Other", kind="business", tax_jurisdiction="XX", created_by_user_id=test_user.id
    )
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()
    document = await issue(session, business, invoice)
    headers = {**auth_headers, "X-Workspace-Id": str(other.id)}
    one = f"{URL}/{document.id}"
    assert (await client.get(URL, headers=headers)).json() == {"items": [], "total": 0}
    assert (await client.get(one, headers=headers)).status_code == 404
    assert (await client.post(f"{one}/refresh", headers=headers)).status_code == 404
    assert (
        await client.get(f"{URL}/clients/{invoice.payee_id}", headers=headers)
    ).status_code == 404
    gone = await client.post(f"{one}/cancel", headers=headers, json={"reason": WHY})
    assert gone.status_code == 404 and issuer.cancelled == []
    for url, body in (
        (URL, body_for(invoice)),
        (f"{URL}/preview", {"invoice_id": str(invoice.id)}),
    ):
        assert (await client.post(url, headers=headers, json=body)).status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", URL),
        ("POST", URL),
        ("POST", f"{URL}/preview"),
        ("GET", f"{URL}/{uuid.UUID(int=1)}"),
        ("GET", f"{URL}/clients/{uuid.UUID(int=1)}"),
        ("POST", f"{URL}/{uuid.UUID(int=1)}/refresh"),
        ("POST", f"{URL}/{uuid.UUID(int=1)}/cancel"),
    ],
    ids=["list", "issue", "preview", "read", "client", "refresh", "cancel"],
)
def test_no_access_token_reaches_them(method, path):
    assert required_scope(method, path) is None


# --- With the national NFS-e ----------------------------------------------------------------


@pytest.fixture
def simulator(monkeypatch):
    with Simulator() as running:
        made = NfseNacional({Environment.TEST: running.hosts}, running.trust)
        monkeypatch.setattr(registry, "_load", lambda key: made)
        yield running


@pytest.fixture
async def brazilian(session, business, simulator):
    business.tax_jurisdiction = "BR"
    settings = await chosen(session, business)
    settings.issuer, settings.document_type = "nfse-nacional", "nfse"
    settings.environment, settings.config = "test", dict(make_account().config)
    await session.commit()
    issuer = registry.get_issuer("nfse-nacional")
    await fiscal_document_service.save_credentials(
        session, business, issuer, {"certificate": make_pfx(), "password": PASSWORD}
    )
    assert (await session.scalars(select(FiscalCredential))).all()
    await turn_on(session, business, service_document="nfse")
    return business


async def test_a_note_from_an_invoice(session, brazilian, invoice, simulator):
    document = await issue(session, brazilian, invoice, Environment.TEST, customer=ADDRESS)
    assert (document.status, document.series) == ("issued", "900"), document.refusals
    files = (await session.scalars(select(InvoiceAttachment))).all()
    names = {f"{document.external_id}.{kind}" for kind in ("xml", "pdf")}
    assert {file.filename for file in files} == names
    assert list(simulator.notes) == [document.external_id]


@pytest.mark.parametrize(
    ("competence", "with_taxes"),
    [
        (date(2026, 12, 31), "R$ 150,00"),
        (date(2027, 1, 1), "R$ 165,76"),
        (date(2027, 2, 28), "R$ 165,76"),
    ],
    ids=str,
)
async def test_consumption_taxes_on_the_note_never_change_what_is_charged(
    session, brazilian, invoice, simulator, monkeypatch, competence, with_taxes
):
    """In January and February 2027 the note adds them to its total and nobody owes them."""
    now = datetime(2027, 3, 1, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(NfseNacional, "_now", lambda self: now)
    monkeypatch.setattr(nfse_simulator, "_now", now.isoformat)
    before = await load(session, invoice)
    before.issue_date = before.competence_date = competence
    await session.commit()
    charged = (before.subtotal, before.tax_total, before.total)
    document = await issue(session, brazilian, invoice, Environment.TEST, customer=ADDRESS)
    assert document.status == "issued", document.refusals
    file = await session.scalar(
        select(InvoiceAttachment).where(InvoiceAttachment.filename.endswith(".pdf"))
    )
    content = await get_storage_provider().download(file.storage_key)
    text = PdfReader(io.BytesIO(content)).pages[0].extract_text()
    net = text[text.index("VALOR LÍQUIDO DA NFS-e") :]
    assert "R$ 150,00" in net and with_taxes in net
    await session.refresh(before)
    assert (before.subtotal, before.tax_total, before.total) == charged
    assert document.total == charged[2]


async def test_a_complete_client_needs_nothing_typed(
    session, brazilian, client_payee, invoice, simulator
):
    assert {each.field for each in await service.client_missing(
        session, brazilian, client_payee, "nfse"
    )} >= {"counterparty.details.street", "counterparty.details.municipality"}
    client_payee.fiscal_details = ADDRESS
    await session.commit()
    assert await service.client_missing(session, brazilian, client_payee, "nfse") == ()
    document = await issue(session, brazilian, invoice, Environment.TEST)
    assert document.status == "issued", document.refusals


async def test_only_what_is_about_the_client_is_said(session, brazilian, client_payee, simulator):
    """The service, and what a sale abroad declares, are of the invoice."""
    client_payee.fiscal_details = {"country": "PT", "city": "Lisboa", "street": "Rua X"}
    await session.commit()
    missing = await service.client_missing(session, brazilian, client_payee, "nfse")
    assert [each.field for each in missing] == ["counterparty.tax_ids"]


async def test_a_client_is_checked_through_the_api(
    client, auth_headers, viewer_auth_headers, session, brazilian, client_payee, simulator
):
    url = f"{URL}/clients/{client_payee.id}"
    for headers in (auth_headers, viewer_auth_headers):
        found = await client.get(url, headers=headers, params={"document_type": "nfse"})
        assert found.status_code == 200
        assert "counterparty.details.street" in {each["field"] for each in found.json()["missing"]}
    # Nobody issues that one here, and nothing when it is all turned off.
    other = await client.get(url, headers=auth_headers, params={"document_type": "other"})
    assert other.json()["missing"] == []
    await fiscal_document_service.save_choices(session, brazilian, enabled=False)
    assert (await client.get(url, headers=auth_headers)).json() == {"missing": [], "details": {}}


async def test_a_check_tells_what_is_known_of_a_client(
    client, auth_headers, session, brazilian, invoice, client_payee, simulator
):
    """From its last document while the record says nothing, so opening the record loses nothing."""
    url = f"{URL}/clients/{client_payee.id}"
    await issue(session, brazilian, invoice, Environment.TEST, customer=ADDRESS)
    client_payee.fiscal_details = None
    await session.commit()
    assert (await client.get(url, headers=auth_headers)).json() == {
        "missing": [],
        "details": ADDRESS,
    }
    client_payee.fiscal_details = {"street": "Rua Nova"}
    await session.commit()
    found = (await client.get(url, headers=auth_headers)).json()
    assert found["details"] == {"street": "Rua Nova"} and found["missing"]


async def test_a_cancelled_note_is_marked_in_its_pdf(session, brazilian, invoice, simulator):
    document = await issue(session, brazilian, invoice, Environment.TEST, customer=ADDRESS)

    async def pdf() -> tuple[uuid.UUID, str]:
        file = await session.scalar(
            select(InvoiceAttachment)
            .where(InvoiceAttachment.filename.endswith(".pdf"))
            .execution_options(populate_existing=True)
        )
        content = await get_storage_provider().download(file.storage_key)
        assert file.size == len(content)
        return file.id, PdfReader(io.BytesIO(content)).pages[0].extract_text()

    standing, text = await pdf()
    assert "CANCELADA" not in text
    done = await cancel(session, document)
    assert done.status == "cancelled", done.cancel_refusals
    marked, text = await pdf()
    assert marked == standing and "CANCELADA" in text
    key = document.external_id
    names = [f"{key}-cancelamento.xml", f"{key}.pdf", f"{key}.xml"]
    assert await file_names(session) == names


async def test_a_note_whose_answer_was_lost(session, brazilian, invoice, simulator):
    simulator.fail("POST", "/nfse$", Fault(done=True, status=502, body=b"", content_type=""))
    document = await issue(session, brazilian, invoice, Environment.TEST, customer=ADDRESS)
    assert document.status == "unknown"
    found = await resolve(session, document.id, asked=True)
    assert found.status == "issued" and list(simulator.notes) == [found.external_id]


async def test_a_number_another_program_used(
    session, brazilian, test_user, client_payee, invoice, simulator
):
    """A backup restored, or the same company in two places: the series starts over."""
    first = await issue(session, brazilian, invoice, Environment.TEST, customer=ADDRESS)
    await session.delete(first)
    await session.execute(delete(FiscalNumberSeries))
    await session.commit()
    other = await make_invoice(
        session,
        brazilian,
        test_user,
        client_payee,
        subtotal=Decimal("90.00"),
        total=Decimal("90.00"),
    )
    document = await issue(session, brazilian, other, Environment.TEST, customer=ADDRESS)
    assert (document.status, document.number) == ("issued", 2), document.refusals
    assert len(simulator.notes) == 2


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://example.gov/note/1", True),
        ("javascript:alert(1)", False),
        ("https://example.gov/" + "1" * 500, False),
        (None, False),
    ],
)
def test_only_a_web_address_becomes_a_link(url, kept):
    document = FiscalDocument(status="pending", requested_at=datetime.now(timezone.utc))
    service._settle(document, DocumentState(DocumentStatus.ISSUED, verification_url=url))
    assert document.verification_url == (url if kept else None)


# --- What the customer keeps back ---------------------------------------------------------


KEPT = (
    Withheld("IRRF", Decimal("2.25"), "BRL"),
    Withheld("PIS/COFINS/CSLL", Decimal("6.98"), "BRL"),
)


async def deductions(session, invoice) -> list[tuple[str | None, Decimal]]:
    loaded = await load(session, invoice)
    await session.refresh(loaded, ["deductions"])
    return sorted((d.tax_kind, d.amount) for d in loaded.deductions)


async def pay(session, invoice, account, amount: str) -> Invoice:
    credit = Transaction(
        id=uuid.uuid4(),
        user_id=invoice.user_id,
        workspace_id=invoice.workspace_id,
        account_id=account.id,
        description="PIX",
        amount=Decimal(amount),
        currency="BRL",
        date=date(2026, 12, 15),
        type="credit",
        source="manual",
    )
    session.add(credit)
    await session.commit()
    loaded = await load(session, invoice)
    await invoice_service.allocate(session, loaded, credit.id, Decimal(amount))
    await session.commit()
    return loaded


async def test_what_is_withheld_is_written_on_the_invoice(session, business, invoice, issuer):
    issuer.kept = KEPT
    await issue(session, business, invoice)
    assert await deductions(session, invoice) == [
        ("irrf", Decimal("2.25")),
        ("pis/cofins/csll", Decimal("6.98")),
    ]
    loaded = await load(session, invoice)
    assert invoice_service.balance(loaded) == Decimal("140.77")
    assert invoice_service.allocated_total(loaded) == 0
    # Nobody paid anything yet.
    assert invoice_service.derive_state(loaded, date(2026, 12, 10)) == "open"


async def test_receiving_the_rest_settles_the_invoice(
    session, business, invoice, issuer, test_account
):
    issuer.kept = KEPT
    await issue(session, business, invoice)
    loaded = await pay(session, invoice, test_account, "140.77")
    assert invoice_service.derive_state(loaded, date(2026, 12, 30)) == "paid"
    # Only what arrived counts as received.
    assert invoice_service.allocated_total(loaded) == Decimal("140.77")
    summary = await invoice_service.aging_summary(session, business.id, today=date(2026, 12, 30))
    assert summary["received_this_month"] == Decimal("140.77")


async def test_part_of_the_rest_is_a_part_payment(
    session, business, invoice, issuer, test_account
):
    issuer.kept = KEPT
    await issue(session, business, invoice)
    loaded = await pay(session, invoice, test_account, "40.00")
    assert invoice_service.derive_state(loaded, date(2026, 12, 16)) == "partial"


async def test_what_is_withheld_is_written_once(session, business, invoice, issuer):
    issuer.kept = KEPT
    issuer.issue_script = [(UnknownOutcome("lost"), True)]
    document = await issue(session, business, invoice)
    assert await deductions(session, invoice) == []
    await make_due(session, document)
    assert (await resolve(session, document.id)).status == "issued"
    await make_due(session, document)
    await resolve(session, document.id)
    assert len(await deductions(session, invoice)) == 2


async def test_cancelling_gives_back_what_was_withheld(session, business, invoice, issuer):
    issuer.kept = KEPT
    document = await issue(session, business, invoice)
    await cancel(session, document)
    assert await deductions(session, invoice) == []


async def test_cancelling_leaves_what_a_person_wrote(session, business, invoice, issuer):
    issuer.kept = KEPT
    document = await issue(session, business, invoice)
    await invoice_service.deduct(
        session, await load(session, invoice), "gateway_fee", Decimal("1.00")
    )
    await session.commit()
    await cancel(session, document)
    assert await deductions(session, invoice) == [(None, Decimal("1.00"))]


async def test_a_withholding_already_written_by_hand_is_not_doubled(
    session, business, invoice, issuer
):
    issuer.kept = KEPT
    await invoice_service.deduct(
        session,
        await load(session, invoice),
        "withholding_tax",
        Decimal("9.23"),
        tax_kind="federal",
    )
    await session.commit()
    await issue(session, business, invoice)
    assert await deductions(session, invoice) == [("federal", Decimal("9.23"))]


async def test_an_invoice_paid_in_full_had_nothing_kept_back(
    session, business, invoice, issuer, test_account
):
    issuer.kept = KEPT
    await pay(session, invoice, test_account, "150.00")
    document = await issue(session, business, invoice)
    assert document.status == "issued"
    assert await deductions(session, invoice) == []


@pytest.mark.parametrize(
    "kept",
    [
        (Withheld("IRRF", Decimal("2.25"), "USD"),),
        (Withheld("ISS", None, "BRL"),),
    ],
    ids=["another currency", "unknown amount"],
)
async def test_what_cant_be_told_is_not_written(session, business, invoice, issuer, kept):
    issuer.kept = kept
    assert (await issue(session, business, invoice)).status == "issued"
    assert await deductions(session, invoice) == []


async def test_a_test_document_changes_nothing_on_the_invoice(session, business, invoice, issuer):
    issuer.kept = KEPT
    (await chosen(session, business)).environment = "test"
    await session.commit()
    await issue(session, business, invoice, Environment.TEST)
    assert await deductions(session, invoice) == []


async def test_what_the_document_withheld_does_not_hide_why_it_is_not_voided(
    session, business, invoice, issuer
):
    issuer.kept = KEPT
    document = await issue(session, business, invoice)
    with pytest.raises(InvoiceError) as raised:
        await invoice_service.void_invoice(session, await load(session, invoice))
    assert raised.value.code == "void_with_fiscal_document"
    await cancel(session, document)
    voided = await invoice_service.void_invoice(session, await load(session, invoice))
    assert voided.status == "void"


async def test_what_will_be_left_to_receive_is_shown_before_issuing(
    session, business, invoice, issuer
):
    issuer.kept = (*KEPT, Withheld("ISS", None, "BRL"), Withheld("X", Decimal("1"), "USD"))
    found = await service.preview(session, business, await load(session, invoice))
    assert found.withheld == issuer.kept[:3]
