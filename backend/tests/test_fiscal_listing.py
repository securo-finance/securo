"""Finding fiscal documents again: the list, the invoices without one, the archive."""
from __future__ import annotations

import io
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from app.core.access_token_scopes import required_scope
from app.core.config import get_settings
from app.fiscal_documents import registry
from app.fiscal_documents.contract import FileFormat, IssuedFile
from app.models.fiscal_document import FiscalDocument, FiscalIssuerSettings
from app.models.invoice import Invoice
from app.models.invoice_attachment import InvoiceAttachment
from app.models.workspace import Workspace, WorkspaceMember
from app.providers import get_storage_provider
from app.services import fiscal_listing_service as listing
from app.services import fiscal_document_service, invoice_attachment_service
from tests.fiscal_fakes import InstantIssuer, turn_on

URL = "/api/fiscal-documents"
KEY = "3550308" + "1" * 43
NOON = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_local_path", str(tmp_path))


@pytest.fixture
def issuer():
    made = InstantIssuer()
    registry.register_issuer(made)
    yield made
    registry.unregister_issuer(made.spec.key)


@pytest.fixture
async def business(session, test_workspace, issuer):
    """Set up to issue, still in the test environment."""
    test_workspace.kind = "business"
    test_workspace.tax_jurisdiction = issuer.spec.jurisdiction
    session.add(
        FiscalIssuerSettings(
            workspace_id=test_workspace.id,
            issuer=issuer.spec.key,
            document_type=issuer.spec.document_type,
            is_active=True,
            environment="test",
            config={},
        )
    )
    await turn_on(session, test_workspace)
    return test_workspace


@pytest.fixture
def add(session, business, test_user, issuer):
    """An invoice, and its document unless `status` is None."""
    count = 0

    async def make(status: str | None = "issued", *, invoice: dict | None = None, **values):
        nonlocal count
        count += 1
        asked = invoice or {}
        made = Invoice(
            id=uuid.uuid4(),
            **{
                "workspace_id": business.id,
                "user_id": test_user.id,
                "status": "open",
                "total": Decimal("100.00"),
                "currency": "BRL",
                "issue_date": date(2026, 12, 1),
                "due_date": date(2027, 1, 20),
                "number": None if asked.get("status") == "draft" else count,
                **asked,
            },
        )
        session.add(made)
        await session.flush()
        document = None
        if status is not None:
            document = FiscalDocument(
                **{
                    "workspace_id": business.id,
                    "invoice_id": made.id,
                    "issuer": issuer.spec.key,
                    "document_type": issuer.spec.document_type,
                    "environment": "test",
                    "series": "1",
                    "number": count,
                    "request_id": uuid.uuid4(),
                    "status": status,
                    "customer_name": f"Client {count}",
                    "currency": "BRL",
                    "total": Decimal("100.00"),
                    "competence_date": date(2026, 12, 1),
                    "requested_at": NOON + timedelta(minutes=count),
                    **values,
                }
            )
            session.add(document)
        await session.commit()
        return document or made

    return make


async def names(client, headers, path=URL, **params) -> list[str]:
    response = await client.get(path, headers=headers, params=params)
    assert response.status_code == 200, response.text
    return [item["customer_name"] for item in response.json()["items"]]


async def file(session, document, *formats: str) -> None:
    for each in formats:
        await invoice_attachment_service.upload(
            session,
            document.workspace_id,
            None,
            document.invoice_id,
            filename=f"{document.external_id}.{each}",
            data=b"%PDF-1.4 pdf" if each == "pdf" else b"<a/>",
            kind="fiscal",
            source=document.issuer,
            external_id=f"{document.request_id}:{each}",
        )
    await session.commit()


# --- The list -------------------------------------------------------------------------


async def test_what_needs_the_person_comes_first(client, auth_headers, add):
    await add("refused", customer_name="Refused")
    await add("unknown", customer_name="Lost")
    await add("issued", customer_name="Old")
    await add("cancelled", customer_name="Cancelled")
    await add("issued", customer_name="New")
    # Nothing to do about these two any more.
    await add("refused", customer_name="Voided", invoice={"status": "void"})
    assert await names(client, auth_headers) == [
        "Refused", "Lost", "Voided", "New", "Cancelled", "Old",
    ]


async def test_a_refusal_solved_since_asks_for_nothing(client, auth_headers, session, add):
    first = await add("refused", customer_name="First try")
    again = await add("refused", customer_name="Second try")
    solved = await add("refused", customer_name="Solved")
    issued = await add("issued", customer_name="Issued after")
    await add("refused", customer_name="Voided", invoice={"status": "void"})
    for later, before in ((again, first), (issued, solved)):
        await session.execute(
            update(FiscalDocument)
            .where(FiscalDocument.id == later.id)
            .values(invoice_id=before.invoice_id)
        )
    await session.commit()
    assert await names(client, auth_headers, status="refused") == ["Second try"]
    assert (await names(client, auth_headers))[0] == "Second try"
    counts = (await client.get(f"{URL}/facets", headers=auth_headers)).json()["counts"]
    assert (counts["all"], counts["refused"], counts["issued"]) == (5, 1, 1)


async def test_found_by_client_number_or_key(client, auth_headers, add):
    await add(customer_name="Padaria do Zé", document_number="12", external_id=KEY)
    await add(customer_name="Estúdio 12", document_number="7")
    await add(customer_name="100% Suco", document_number="120")
    assert await names(client, auth_headers, q="padaria") == ["Padaria do Zé"]
    # The number itself before a name or a number that only has it inside.
    assert await names(client, auth_headers, q="12") == [
        "Padaria do Zé", "100% Suco", "Estúdio 12",
    ]
    spaced = " ".join(KEY[i : i + 4] for i in range(0, len(KEY), 4))
    assert await names(client, auth_headers, q=KEY) == ["Padaria do Zé"]
    assert await names(client, auth_headers, q=spaced) == ["Padaria do Zé"]
    assert await names(client, auth_headers, q="0% S") == ["100% Suco"]
    assert await names(client, auth_headers, q="_") == []


@pytest.mark.parametrize("typed", ["bistro", "BISTRÔ", "bistró sao", "o sao joao (matriz)"])
async def test_accents_and_capitals_dont_matter(client, auth_headers, add, typed):
    await add(customer_name="Bistrô São João (Matriz)")
    await add(customer_name="Bistra Sul")
    assert await names(client, auth_headers, q=typed) == ["Bistrô São João (Matriz)"]


@pytest.mark.parametrize("typed", [".*", "[a-z]", "ana|", "(", "\\", "^a", "a{1}"])
async def test_what_is_typed_is_never_a_pattern(client, auth_headers, add, typed):
    await add(customer_name="Ana")
    assert await names(client, auth_headers, q=typed) == []


async def test_filtered_by_period_and_status(client, auth_headers, add):
    await add(customer_name="November", competence_date=date(2026, 11, 30))
    await add(customer_name="First", competence_date=date(2026, 12, 1))
    await add("refused", customer_name="Last", competence_date=date(2026, 12, 31))
    december = {"start": "2026-12-01", "end": "2026-12-31"}
    assert await names(client, auth_headers, **december) == ["Last", "First"]
    assert await names(client, auth_headers, **december, status="issued") == ["First"]
    assert await names(client, auth_headers, status="refused") == ["Last"]


async def test_the_counts_are_of_the_same_list(client, auth_headers, add):
    await add("refused")
    await add("pending")
    await add("unknown")
    await add("cancelled")
    await add(competence_date=date(2026, 11, 1))
    await add()
    facets = (await client.get(f"{URL}/facets", headers=auth_headers)).json()
    assert facets["counts"] == {
        "all": 6, "refused": 1, "waiting": 2, "issued": 2, "cancelled": 1,
    }
    facets = (
        await client.get(f"{URL}/facets", headers=auth_headers, params={"start": "2026-12-01"})
    ).json()
    assert facets["counts"]["all"] == 5
    for status, count in facets["counts"].items():
        params = {"start": "2026-12-01"} | ({} if status == "all" else {"status": status})
        page = (await client.get(URL, headers=auth_headers, params=params)).json()
        assert page["total"] == len(page["items"]) == count


async def test_tests_never_mix_with_the_real_ones(client, auth_headers, session, business, add):
    await add(customer_name="Trial")
    facets = (await client.get(f"{URL}/facets", headers=auth_headers)).json()
    assert (facets["environment"], facets["environments"]) == ("test", ["test"])

    await add(customer_name="Real", environment="production")
    assert await names(client, auth_headers) == ["Trial"]
    assert await names(client, auth_headers, environment="production") == ["Real"]

    settings = await listing.active_environment(session, business)
    assert settings == "test"
    await session.execute(update(FiscalIssuerSettings).values(environment="production"))
    await session.commit()
    assert await names(client, auth_headers) == ["Real"]
    facets = (await client.get(f"{URL}/facets", headers=auth_headers)).json()
    assert (facets["environment"], facets["environments"]) == ("production", ["production", "test"])
    assert facets["counts"]["all"] == 1


async def test_an_invoice_shows_every_document_it_has(client, auth_headers, add):
    trial = await add(customer_name="Trial")
    await add(customer_name="Other")
    shown = await names(client, auth_headers, invoice_id=str(trial.invoice_id))
    assert shown == ["Trial"]


async def test_pages_hold_together_with_thousands(client, auth_headers, session, business, issuer):
    session.add_all(
        FiscalDocument(
            workspace_id=business.id,
            issuer=issuer.spec.key,
            document_type=issuer.spec.document_type,
            environment="test",
            series="1",
            number=n,
            document_number=str(n),
            request_id=uuid.uuid4(),
            status="issued",
            customer_name=f"Client {n % 50}",
            competence_date=date(2026, 1 + n % 12, 1),
            requested_at=NOON,
        )
        for n in range(1, 3001)
    )
    await session.commit()
    seen: list[str] = []
    for offset in range(0, 3000, 200):
        page = (
            await client.get(URL, headers=auth_headers, params={"limit": 200, "offset": offset})
        ).json()
        assert page["total"] == 3000
        seen += [item["id"] for item in page["items"]]
    assert len(set(seen)) == 3000
    first = (await client.get(URL, headers=auth_headers, params={"q": "2999"})).json()
    assert (first["total"], first["items"][0]["document_number"]) == (1, "2999")


# --- The archive ----------------------------------------------------------------------


async def archive(client, headers, **params):
    response = await client.get(f"{URL}/archive", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response, zipfile.ZipFile(io.BytesIO(response.content))


async def test_the_archive_has_what_the_list_shows(client, auth_headers, session, add):
    one = await add(customer_name="Padaria do Zé / Filial", document_number="12", external_id="k1")
    two = await add(customer_name="Ana: Design.", document_number="13", external_id="k2")
    out = await add(
        customer_name="November", document_number="11", external_id="k0",
        competence_date=date(2026, 11, 30),
    )
    await add("refused", customer_name="Refused")
    for each in (one, two, out):
        await file(session, each, "xml", "pdf")
    period = {"start": "2026-12-01", "end": "2026-12-31"}
    response, found = await archive(client, auth_headers, **period)
    assert sorted(found.namelist()) == [
        "PDF/2026-12-01 - 12 - Padaria do Zé Filial.pdf",
        "PDF/2026-12-01 - 13 - Ana Design.pdf",
        "XML/2026-12-01 - 12 - Padaria do Zé Filial.xml",
        "XML/2026-12-01 - 13 - Ana Design.xml",
    ]
    assert found.read("PDF/2026-12-01 - 12 - Padaria do Zé Filial.pdf") == b"%PDF-1.4 pdf"
    assert response.headers["x-files-missing"] == "0"
    # Nobody hands tests to an accountant thinking they are real.
    assert "test" in response.headers["content-disposition"]

    _, only = await archive(client, auth_headers, **period, q="ana")
    assert len(only.namelist()) == 2


@pytest.mark.parametrize("locale, folder", [
    ("pt-BR", "CANCELAMENTO"), ("en-US", "CANCELLATION"), (None, "CANCELLATION"),
])
async def test_the_archive_has_what_cancelled_it(
    client, auth_headers, session, test_workspace, add, locale, folder
):
    test_workspace.locale = locale
    await session.commit()
    ended = await add("cancelled", customer_name="Ana", document_number="5", external_id="k5")
    await fiscal_document_service.file_documents(
        session,
        ended,
        [
            IssuedFile(FileFormat.XML, "k5.xml", "application/xml", b"<nfse/>"),
            IssuedFile(FileFormat.CANCELLATION, "k5-c.xml", "application/xml", b"<event/>"),
        ],
    )
    _, found = await archive(client, auth_headers)
    assert sorted(found.namelist()) == [
        f"{folder}/2026-12-01 - 5 - Ana.xml", "XML/2026-12-01 - 5 - Ana.xml",
    ]


async def test_the_archive_says_when_a_file_is_not_there(client, auth_headers, session, add):
    whole = await add(document_number="1", external_id="k1")
    await add(document_number="2", external_id="k2")
    lost = await add(document_number="3", external_id="k3")
    await file(session, whole, "xml", "pdf")
    await file(session, lost, "xml", "pdf")
    row = await session.scalar(
        select(InvoiceAttachment).where(InvoiceAttachment.external_id == f"{lost.request_id}:pdf")
    )
    await get_storage_provider().delete(row.storage_key)
    response, found = await archive(client, auth_headers)
    assert response.headers["x-files-missing"] == "2"
    assert len(found.namelist()) == 3


@pytest.mark.parametrize(
    ("source", "form", "filename"),
    [
        (None, "/../../evil", "a.xml"),
        (None, "xml", "a.xml"),
        ("somebody-else", "xml", "a.xml"),
    ],
)
async def test_an_upload_does_not_pass_for_the_documents_file(
    client, auth_headers, session, add, source, form, filename
):
    made = await add(customer_name="Ana", document_number="5", external_id="k5")
    await file(session, made, "pdf")
    sent = await client.post(
        f"/api/invoices/{made.invoice_id}/attachments",
        headers=auth_headers,
        files={"file": (filename, b"<a/>", "application/xml")},
        data={
            "kind": "fiscal",
            "external_id": f"{made.request_id}:{form}",
            **({"source": made.issuer if source == "own" else source} if source else {}),
        },
    )
    assert sent.status_code == 201, sent.text
    _, found = await archive(client, auth_headers)
    assert found.namelist() == ["PDF/2026-12-01 - 5 - Ana.pdf"]


@pytest.mark.parametrize("form", ["cancellation", "pdf", "zip", "/../../evil"])
async def test_nobody_takes_the_place_of_a_file_still_to_come(
    client, auth_headers, session, add, form
):
    made = await add(customer_name="Ana", document_number="5", external_id="k5")
    url = f"/api/invoices/{made.invoice_id}/attachments"

    async def upload(**said):
        return await client.post(
            url,
            headers=auth_headers,
            files={"file": ("a.xml", b"<fake/>", "application/xml")},
            data={"kind": "fiscal", "external_id": f"{made.request_id}:{form}", **said},
        )

    assert (await upload(source=made.issuer)).status_code == 400
    # Nor in two steps: uploaded as nobody's, then said to be the issuer's.
    other = await upload()
    assert other.status_code == 201
    renamed = await client.patch(
        f"{url}/{other.json()['id']}", headers=auth_headers, json={"source": made.issuer}
    )
    assert renamed.status_code == 400
    await fiscal_document_service.file_documents(
        session,
        made,
        [IssuedFile(FileFormat.CANCELLATION, "k5-c.xml", "application/xml", b"<event/>")],
    )
    _, found = await archive(client, auth_headers)
    assert [found.read(name) for name in found.namelist()] == [b"<event/>"]


async def test_same_name_twice_keeps_both(client, auth_headers, session, add):
    for series in ("1", "2"):
        made = await add(
            customer_name="Ana", document_number="1", series=series, external_id=f"k{series}"
        )
        await file(session, made, "xml")
    _, found = await archive(client, auth_headers)
    assert sorted(found.namelist()) == [
        "XML/2026-12-01 - 1 - Ana (2).xml", "XML/2026-12-01 - 1 - Ana.xml",
    ]


async def test_an_archive_that_cannot_be_made_says_why(client, auth_headers, add, monkeypatch):
    empty = await client.get(f"{URL}/archive", headers=auth_headers)
    assert (empty.status_code, empty.json()["detail"]["code"]) == (409, "nothing_to_download")
    monkeypatch.setattr(listing, "ARCHIVE_LIMIT", 1)
    await add()
    await add()
    many = await client.get(f"{URL}/archive", headers=auth_headers)
    assert (many.status_code, many.json()["detail"]["code"]) == (409, "too_many")
    assert many.json()["detail"]["limit"] == 1


# --- The invoices ---------------------------------------------------------------------


async def test_invoices_without_a_document(client, auth_headers, session, add):
    missing = await add(None)
    refused = await add("refused")
    cancelled = await add("cancelled")
    issued = await add("issued")
    waiting = await add("unknown")
    real_only = await add("issued", environment="production")
    for state in ("draft", "void"):
        await add(None, invoice={"status": state})
    await add(None, invoice={"direction": "payable"})
    lacking = {str(x) for x in (
        missing.id, refused.invoice_id, cancelled.invoice_id, real_only.invoice_id
    )}
    url = "/api/invoices"
    rows = (await client.get(url, headers=auth_headers, params={"fiscal": "missing"})).json()
    assert {row["id"] for row in rows} == lacking
    facets = (await client.get(f"{url}/facets", headers=auth_headers)).json()
    assert facets["counts"]["no_document"] == 4

    paged = []
    for offset in range(5):
        paged += (
            await client.get(
                url, headers=auth_headers, params={"fiscal": "missing", "limit": 1, "offset": offset}
            )
        ).json()
    assert [row["id"] for row in paged] == [row["id"] for row in rows]

    shown = {
        row["id"]: row["fiscal_status"]
        for row in (await client.get(url, headers=auth_headers)).json()
    }
    assert shown.pop(str(missing.id)) == "missing"
    assert shown.pop(str(refused.invoice_id)) == "refused"
    assert shown.pop(str(cancelled.invoice_id)) == "cancelled"
    assert shown.pop(str(issued.invoice_id)) == "issued"
    assert shown.pop(str(waiting.invoice_id)) == "unknown"
    assert shown.pop(str(real_only.invoice_id)) == "missing"
    assert set(shown.values()) == {None}


async def test_invoices_still_to_be_paid_come_in_pages(client, auth_headers, session, add):
    for day in (1, 2, 3):
        await add(None, invoice={"issue_date": date(2026, 12, day)})
    await add(None, invoice={"issue_date": date(2026, 12, 4), "status": "draft"})
    late = {"issue_date": date(2026, 11, 1), "due_date": date(2026, 11, 2)}
    await add(None, invoice=late)
    counts = (await client.get("/api/invoices/facets", headers=auth_headers)).json()["counts"]
    seen = []
    for offset in (0, 2, 4):
        page = await client.get(
            "/api/invoices",
            headers=auth_headers,
            params={"state": "outstanding", "limit": 2, "offset": offset},
        )
        seen += [row["issue_date"] for row in page.json()]
    assert seen == ["2026-12-03", "2026-12-02", "2026-12-01", "2026-11-01"]
    assert counts["open"] == len(seen)


async def test_nothing_is_missing_before_it_is_set_up(client, auth_headers, session, add):
    await add(None)
    await session.execute(delete(FiscalIssuerSettings))
    await session.commit()
    rows = (await client.get("/api/invoices", headers=auth_headers)).json()
    assert [row["fiscal_status"] for row in rows] == [None]
    facets = (await client.get("/api/invoices/facets", headers=auth_headers)).json()
    assert facets["counts"]["no_document"] is None
    rows = await client.get("/api/invoices", headers=auth_headers, params={"fiscal": "missing"})
    assert rows.json() == []


async def test_nothing_is_said_with_the_switch_off(client, auth_headers, add, monkeypatch):
    await add("issued", customer_name="Ana")
    monkeypatch.setattr(get_settings(), "fiscal_documents_enabled", False)
    rows = (await client.get("/api/invoices", headers=auth_headers)).json()
    assert [row["fiscal_status"] for row in rows] == [None]
    found = (await client.get("/api/search", headers=auth_headers, params={"q": "Ana"})).json()
    assert found["results"] == []


# --- The global search ----------------------------------------------------------------


async def test_the_global_search_finds_them(client, auth_headers, business, session, add):
    made = await add(customer_name="Padaria do Zé", document_number="12", external_id=KEY)
    for q in ("padaria", "12", KEY):
        found = (await client.get("/api/search", headers=auth_headers, params={"q": q})).json()
        [hit] = [each for each in found["results"] if each["type"] == "fiscal_document"]
        assert (hit["id"], hit["label"], hit["subtitle"]) == (str(made.id), "12", "Padaria do Zé")
        assert hit["meta"] == {
            "invoice_id": str(made.invoice_id),
            "status": "issued",
            "environment": "test",
            "document_name": "Instant",
        }
    # Without the module there is no page to open them in.
    business.kind = "personal"
    await session.commit()
    found = (await client.get("/api/search", headers=auth_headers, params={"q": "12"})).json()
    assert not [each for each in found["results"] if each["type"] == "fiscal_document"]


# --- Who may --------------------------------------------------------------------------


async def test_each_workspace_finds_its_own(client, auth_headers, session, test_user, add):
    made = await add(customer_name="Ana", document_number="12", external_id="k1")
    await file(session, made, "xml")
    other = Workspace(
        name="Other", kind="business", tax_jurisdiction="XX", created_by_user_id=test_user.id
    )
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()
    headers = {**auth_headers, "X-Workspace-Id": str(other.id)}
    assert await names(client, headers, q="ana") == []
    facets = (await client.get(f"{URL}/facets", headers=headers)).json()
    assert (facets["counts"]["all"], facets["environments"]) == (0, [])
    assert (await client.get(f"{URL}/archive", headers=headers)).status_code == 409
    found = (await client.get("/api/search", headers=headers, params={"q": "ana"})).json()
    assert not [each for each in found["results"] if each["type"] == "fiscal_document"]


async def test_a_viewer_finds_and_downloads(client, viewer_auth_headers, session, add):
    made = await add(customer_name="Ana", document_number="12", external_id="k1")
    await file(session, made, "xml")
    assert await names(client, viewer_auth_headers) == ["Ana"]
    await archive(client, viewer_auth_headers)


@pytest.mark.parametrize("path", ["facets", "archive"])
def test_no_access_token_reaches_them(path):
    assert required_scope("GET", f"{URL}/{path}") is None
