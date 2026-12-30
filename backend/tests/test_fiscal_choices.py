"""Which invoices generate a fiscal document, and those issued by themselves (ADR 0109)."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.fiscal_documents import registry
from app.fiscal_documents.contract import MissingField, Refusal, Refused, Unavailable
from app.models.fiscal_document import (
    FiscalAutomaticRequest,
    FiscalDocument,
    FiscalIssuerSettings,
)
from app.models.invoice import Invoice, InvoiceLine, InvoiceSettings
from app.models.workspace import Workspace
from app.services import (
    fiscal_automatic_service,
    fiscal_issue_service,
    invoice_service,
)
from app.services import fiscal_listing_service as listing
from app.services import fiscal_need_service as needs
from app.services.fiscal_issue_service import CannotIssue
from app.tasks import fiscal_document_tasks, invoice_schedule_tasks
from tests.conftest import TestSessionLocal
from tests.fiscal_fakes import GoodsIssuer, turn_on
from tests.test_fiscal_issuing import (  # noqa: F401
    ScriptedIssuer,
    business,
    issuer,
    storage,
)

URL = "/api/fiscal-documents"
MODE = f"{URL}/issuers/fake-scripted/mode"


@pytest.fixture
def goods():
    made = GoodsIssuer()
    registry.register_issuer(made)
    yield made
    registry.unregister_issuer(made.spec.key)


@pytest.fixture
async def shop(session, business, goods):  # noqa: F811
    """Sells services and products, each with an issuer of its own."""
    session.add(
        FiscalIssuerSettings(
            workspace_id=business.id,
            issuer=goods.spec.key,
            document_type="goods",
            environment="production",
            config={},
        )
    )
    await turn_on(session, business, product_document="goods")
    return business


@pytest.fixture
async def automatic(session, business):  # noqa: F811
    await session.execute(update(FiscalIssuerSettings).values(automatic=True))
    await session.commit()
    return business


async def make_product(client, headers, **values) -> dict:
    values = {"name": f"Thing {values}", "kind": "service", **values}
    response = await client.post("/api/products", headers=headers, json=values)
    assert response.status_code == 201, response.text
    return response.json()


async def charge(client, headers, *products, **values) -> dict:
    """An invoice as the screen makes it. A product left as None is typed by hand."""
    lines = [
        {
            "description": "Work",
            "quantity": 1,
            "unit_price": 100,
            **({"product_id": product["id"]} if product else {}),
        }
        for product in products
    ]
    values = {"currency": "BRL", "lines": lines, **values}
    response = await client.post("/api/invoices", headers=headers, json=values)
    assert response.status_code == 201, response.text
    return response.json()


async def need(client, headers, invoice) -> dict:
    response = await client.get(f"{URL}/invoices/{invoice['id']}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def missing(client, headers) -> set[str]:
    response = await client.get("/api/invoices", headers=headers, params={"fiscal": "missing"})
    facets = (await client.get("/api/invoices/facets", headers=headers)).json()
    found = {row["id"] for row in response.json()}
    assert (facets["counts"].get("no_document") or 0) == len(found)
    return found


async def ask(client, headers, invoice, environment="production"):
    return await client.post(
        URL, headers=headers, json={"invoice_id": invoice["id"], "environment": environment}
    )


async def run_job() -> None:
    await fiscal_document_tasks.issue_due(TestSessionLocal)


async def documents(session) -> list[FiscalDocument]:
    session.expire_all()
    return list(await session.scalars(select(FiscalDocument)))


async def queued(session) -> int:
    return await session.scalar(select(func.count(FiscalAutomaticRequest.id)))


# --- The workspace's switch -----------------------------------------------------------


async def test_a_new_workspace_issues_nothing_until_it_says_so(
    client, auth_headers, session, business, issuer  # noqa: F811
):
    await session.execute(
        update(InvoiceSettings).values(
            fiscal_documents_enabled=False, fiscal_service_document=None
        )
    )
    await session.commit()
    settings = (await client.get(f"{URL}/settings", headers=auth_headers)).json()
    assert settings == {
        "enabled": False,
        "service_document": "service",
        "product_document": "none",
    }
    invoice = await charge(client, auth_headers, None)
    assert (await client.get("/api/invoices", headers=auth_headers)).json()[0][
        "fiscal_status"
    ] is None
    assert await missing(client, auth_headers) == set()
    refused = await ask(client, auth_headers, invoice)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "turned_off")
    preview = await client.post(
        f"{URL}/preview", headers=auth_headers, json={"invoice_id": invoice["id"]}
    )
    assert preview.json()["detail"]["code"] == "turned_off"
    assert issuer.sent == []

    on = await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": True})
    assert on.json() == {**settings, "enabled": True}
    assert await missing(client, auth_headers) == {invoice["id"]}
    assert (await ask(client, auth_headers, invoice)).status_code == 201


async def test_off_keeps_what_was_issued(client, auth_headers, session, business):  # noqa: F811
    invoice = await charge(client, auth_headers, None)
    issued = (await ask(client, auth_headers, invoice)).json()
    assert issued["status"] == "issued" and issued["files"]
    await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": False})

    found = await client.get(URL, headers=auth_headers, params={"invoice_id": invoice["id"]})
    assert [row["id"] for row in found.json()["items"]] == [issued["id"]]
    file = issued["files"][0]["id"]
    path = f"/api/invoices/{invoice['id']}/attachments/{file}"
    assert (await client.get(path, headers=auth_headers)).status_code == 200
    cancelled = await client.post(
        f"{URL}/{issued['id']}/cancel", headers=auth_headers, json={"reason": "Wrong"}
    )
    assert cancelled.json()["status"] == "cancelled"
    assert await listing.search_hits(session, business, "1", 5) == []
    assert (await ask(client, auth_headers, invoice)).json()["detail"]["code"] == "turned_off"


async def test_off_still_finds_out_about_one_on_its_way(
    client, auth_headers, session, business, issuer  # noqa: F811
):
    issuer.issue_script = [(Unavailable("Away"), False)]
    invoice = await charge(client, auth_headers, None)
    assert (await ask(client, auth_headers, invoice)).json()["status"] != "issued"
    await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": False})
    [document] = await documents(session)
    fresh = await client.post(f"{URL}/{document.id}/refresh", headers=auth_headers)
    assert fresh.json()["status"] == "issued"


async def test_a_default_leaves_the_switch_as_it_is(client, auth_headers, shop):
    """Changed on a page opened before somebody turned it all off, or on."""
    for enabled in (False, True):
        await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": enabled})
        saved = await client.put(
            f"{URL}/settings", headers=auth_headers, json={"service_document": "none"}
        )
        assert saved.status_code == 200, saved.text
        assert (saved.json()["enabled"], saved.json()["service_document"]) == (enabled, "none")


async def test_a_country_with_no_issuer_cannot_turn_it_on(
    client, auth_headers, session, test_workspace
):
    test_workspace.kind, test_workspace.tax_jurisdiction = "business", "ZZ"
    await session.commit()
    response = await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": True})
    assert response.status_code == 400


@pytest.mark.parametrize(
    "defaults",
    [{"product_document": "service2"}, {"service_document": "goods"}, {"service_document": "A B"}],
)
async def test_a_default_is_one_somebody_issues(client, auth_headers, shop, defaults):
    response = await client.put(
        f"{URL}/settings", headers=auth_headers, json={"enabled": True, **defaults}
    )
    assert response.status_code in (400, 422)


# --- What each invoice generates ------------------------------------------------------


async def test_types_come_from_the_issuers(client, auth_headers, shop):
    found = (await client.get(f"{URL}/issuers", headers=auth_headers)).json()
    types = {row["document_type"]: (row["document_name"], row["kinds"]) for row in found}
    assert types == {
        "service": ("Scripted", ["service", "product"]),
        "goods": ("Goods note", ["product"]),
    }


async def test_the_python_and_the_sql_agree(client, auth_headers, session, shop):
    """Every way a line may say it, alone and in pairs, against each invoice's word."""
    products: list[dict | None] = [None]
    for kind in ("service", "product"):
        for said in (None, "none", "service", "goods"):
            products.append(
                await make_product(client, auth_headers, kind=kind, fiscal_document_type=said)
            )
    made = [await charge(client, auth_headers, currency="BRL", total=50, subtotal=50)]
    for one in products:
        for other in (None, products[2], products[5]):
            for said in (None, "none", "goods"):
                made.append(
                    await charge(
                        client, auth_headers, one, other, fiscal_document_type=said
                    )
                )
    # As if issued before any of this was turned on: nothing written down.
    await turn_on(session, shop)
    for frozen in (True, False):
        if not frozen:
            await session.execute(
                update(InvoiceLine)
                .where(InvoiceLine.product_id.is_(None))
                .values(fiscal_document_type=None)
            )
            await session.commit()
        lacking = await missing(client, auth_headers)
        for invoice in made:
            found = await need(client, auth_headers, invoice)
            expected = found["mixed"] or found["document_type"] is not None
            assert (invoice["id"] in lacking) is expected, (invoice, found)


async def test_a_product_says_what_it_generates(client, auth_headers, shop):
    service = await make_product(client, auth_headers)
    goods = await make_product(client, auth_headers, kind="product")
    nothing = await make_product(client, auth_headers, fiscal_document_type="none")
    assert nothing["fiscal_document_type"] == "none"
    for product, expected in ((service, "service"), (goods, "goods"), (nothing, None)):
        invoice = await charge(client, auth_headers, product)
        assert (await need(client, auth_headers, invoice))["document_type"] == expected


async def test_an_issued_invoice_stays_as_it_was(client, auth_headers, session, shop):
    product = await make_product(client, auth_headers)
    invoice = await charge(client, auth_headers, product)
    assert invoice["lines"][0]["fiscal_document_type"] == "service"
    changed = await client.patch(
        f"/api/products/{product['id']}", headers=auth_headers, json={"fiscal_document_type": "none"}
    )
    assert changed.json()["fiscal_document_type"] == "none"
    await client.put(
        f"{URL}/settings",
        headers=auth_headers,
        json={"enabled": True, "service_document": "none", "product_document": "none"},
    )
    assert (await need(client, auth_headers, invoice))["document_type"] == "service"
    later = await charge(client, auth_headers, product)
    assert (await need(client, auth_headers, later))["document_type"] is None


async def test_one_that_needs_none_stays_out_of_everything(
    client, auth_headers, session, automatic, issuer  # noqa: F811
):
    nothing = await make_product(client, auth_headers, fiscal_document_type="none")
    invoice = await charge(client, auth_headers, nothing)
    assert await missing(client, auth_headers) == set()
    refused = await ask(client, auth_headers, invoice)
    assert refused.json()["detail"]["code"] == "not_needed"
    await run_job()
    assert issuer.sent == [] and await queued(session) == 0

    # The person may still say otherwise, for this one.
    said = await client.put(
        f"{URL}/invoices/{invoice['id']}", headers=auth_headers, json={"document_type": "service"}
    )
    assert said.json()["document_type"] == "service"
    assert (await ask(client, auth_headers, invoice)).status_code == 201


async def test_a_mixed_invoice_issues_nothing_for_the_total(
    client, auth_headers, session, shop, issuer, goods  # noqa: F811
):
    await session.execute(update(FiscalIssuerSettings).values(automatic=True))
    await session.commit()
    service = await make_product(client, auth_headers)
    thing = await make_product(client, auth_headers, kind="product")
    nothing = await make_product(client, auth_headers, fiscal_document_type="none")
    for other in (thing, nothing):
        invoice = await charge(client, auth_headers, service, other)
        found = await need(client, auth_headers, invoice)
        assert (found["mixed"], found["document_type"]) == (True, None)
        assert invoice["id"] in await missing(client, auth_headers)
        # Not even when a person says one type for all of it.
        await client.put(
            f"{URL}/invoices/{invoice['id']}",
            headers=auth_headers,
            json={"document_type": "service"},
        )
        refused = await ask(client, auth_headers, invoice)
        assert refused.json()["detail"]["code"] == "mixed_invoice"
        none = await client.put(
            f"{URL}/invoices/{invoice['id']}", headers=auth_headers, json={"document_type": "none"}
        )
        assert none.json()["mixed"] is False
        assert invoice["id"] not in await missing(client, auth_headers)
    await run_job()
    assert issuer.sent == [] and goods.documents == {}


async def test_the_type_of_a_real_document_is_settled(client, auth_headers, business):  # noqa: F811
    invoice = await charge(client, auth_headers, None)
    url = f"{URL}/invoices/{invoice['id']}"
    unknown = await client.put(url, headers=auth_headers, json={"document_type": "other"})
    assert unknown.status_code == 400
    await ask(client, auth_headers, invoice)
    assert (await need(client, auth_headers, invoice))["can_change"] is False
    refused = await client.put(url, headers=auth_headers, json={"document_type": "none"})
    assert refused.status_code == 409


async def test_a_draft_says_it_in_the_invoice_itself(client, auth_headers, business):  # noqa: F811
    draft = await charge(client, auth_headers, None, as_draft=True, fiscal_document_type="none")
    assert draft["fiscal_document_type"] == "none"
    url = f"/api/invoices/{draft['id']}"
    cleared = await client.patch(url, headers=auth_headers, json={"fiscal_document_type": None})
    assert cleared.json()["fiscal_document_type"] is None
    await client.post(f"{url}/issue", headers=auth_headers)
    late = await client.patch(url, headers=auth_headers, json={"fiscal_document_type": "none"})
    assert late.status_code == 400


# --- Issued by themselves -------------------------------------------------------------


async def turn_automatic(client, headers, **values):
    values = {"automatic": True, "environment": "production", **values}
    return await client.put(MODE, headers=headers, json=values)


async def test_it_starts_by_hand_and_real_ones_ask_first(client, auth_headers, business):  # noqa: F811
    setup = await client.get(f"{URL}/issuers/fake-scripted/setup", headers=auth_headers)
    assert setup.json()["automatic"] is False
    refused = await turn_automatic(client, auth_headers)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "needs_confirmation")
    wrong = await turn_automatic(client, auth_headers, environment="test", confirmed=True)
    assert wrong.json()["detail"]["code"] == "environment_changed"
    done = await turn_automatic(client, auth_headers, confirmed=True)
    assert done.json()["automatic"] is True
    off = await turn_automatic(client, auth_headers, automatic=False)
    assert off.json()["automatic"] is False


async def test_going_to_production_goes_back_to_by_hand(client, auth_headers, business):  # noqa: F811
    setup = f"{URL}/issuers/fake-scripted/setup"

    async def save(environment):
        body = {"environment": environment, "config": {}}
        return (await client.put(setup, headers=auth_headers, json=body)).json()

    await save("test")
    assert (await turn_automatic(client, auth_headers, environment="test")).json()["automatic"]
    assert (await save("test"))["automatic"] is True
    assert (await save("production"))["automatic"] is False
    await turn_automatic(client, auth_headers, confirmed=True)
    assert (await save("production"))["automatic"] is True
    assert (await save("test"))["automatic"] is True


async def test_turning_it_all_off_ends_it(client, auth_headers, session, automatic, issuer):  # noqa: F811
    await charge(client, auth_headers, None)
    await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": False})
    await client.put(f"{URL}/settings", headers=auth_headers, json={"enabled": True})
    await run_job()
    assert issuer.sent == [] and await queued(session) == 0
    setup = await client.get(f"{URL}/issuers/fake-scripted/setup", headers=auth_headers)
    assert setup.json()["automatic"] is False


async def test_each_way_of_issuing_asks_for_exactly_one(
    client, auth_headers, session, automatic, issuer, fiscal_documents_queue  # noqa: F811
):
    made = [await charge(client, auth_headers, None)]
    draft = await charge(client, auth_headers, None, as_draft=True)
    assert await queued(session) == 1
    await client.post(f"/api/invoices/{draft['id']}/issue", headers=auth_headers)
    made.append(draft)
    assert fiscal_documents_queue.call_count == 3
    await run_job()
    await run_job()
    found = await documents(session)
    assert {str(row.invoice_id) for row in found} == {row["id"] for row in made}
    assert len(found) == len(issuer.sent) == 2
    assert {row.status for row in found} == {"issued"}
    assert await queued(session) == 0


async def test_a_recurring_invoice_asks_for_one_each_period(
    client, auth_headers, session, automatic, issuer, monkeypatch, fiscal_documents_queue  # noqa: F811
):
    response = await client.post(
        "/api/invoice-schedules",
        headers=auth_headers,
        json={
            "name": "Retainer",
            "currency": "BRL",
            "frequency": "monthly",
            "start_date": date.today().isoformat(),
            "lines": [{"description": "Retainer", "quantity": 1, "unit_price": 100}],
        },
    )
    assert response.status_code == 201, response.text
    schedule = response.json()["id"]
    await session.commit()
    await invoice_schedule_tasks._generate_one(TestSessionLocal, uuid.UUID(schedule))
    first = await queued(session)
    generated = await client.post(
        f"/api/invoice-schedules/{schedule}/generate", headers=auth_headers
    )
    assert generated.status_code == 201, generated.text
    assert fiscal_documents_queue.called
    await run_job()
    invoices = await session.scalar(select(func.count(Invoice.id)))
    assert first >= 1 and invoices == len(issuer.sent) == len(await documents(session)) == first + 1


async def test_one_made_recurring_keeps_what_was_said(client, auth_headers, automatic, session):
    invoice = await charge(client, auth_headers, None, fiscal_document_type="none")
    response = await client.post(
        f"/api/invoices/{invoice['id']}/make-recurring",
        headers=auth_headers,
        json={"frequency": "monthly", "start_date": invoice["issue_date"]},
    )
    assert response.status_code == 201, response.text
    generated = await client.post(
        f"/api/invoice-schedules/{response.json()['id']}/generate", headers=auth_headers
    )
    [later] = generated.json()
    assert (await need(client, auth_headers, later))["document_type"] is None


async def test_a_mixed_one_made_recurring_stays_mixed(
    client, auth_headers, automatic, session, issuer  # noqa: F811
):
    nothing = await make_product(client, auth_headers, fiscal_document_type="none")
    invoice = await charge(client, auth_headers, None, nothing, fiscal_document_type="service")
    assert (await need(client, auth_headers, invoice))["mixed"] is True
    response = await client.post(
        f"/api/invoices/{invoice['id']}/make-recurring",
        headers=auth_headers,
        json={"frequency": "monthly", "start_date": invoice["issue_date"]},
    )
    assert response.status_code == 201, response.text
    generated = await client.post(
        f"/api/invoice-schedules/{response.json()['id']}/generate", headers=auth_headers
    )
    [later] = generated.json()
    found = await need(client, auth_headers, later)
    assert (found["mixed"], found["document_type"]) == (True, None)
    await run_job()
    assert issuer.sent == []


async def test_old_invoices_are_left_alone(client, auth_headers, session, business, issuer):  # noqa: F811
    old = await charge(client, auth_headers, None)
    await turn_automatic(client, auth_headers, confirmed=True)
    await run_job()
    assert issuer.sent == []
    assert await missing(client, auth_headers) == {old["id"]}


async def test_what_is_missing_stops_the_document_and_not_the_invoice(
    client, auth_headers, session, automatic, issuer, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(
        issuer, "validate", lambda *_: (MissingField("counterparty.name", "Who it is for"),)
    )
    invoice = await charge(client, auth_headers, None)
    assert invoice["status"] == "open"
    assert (await need(client, auth_headers, invoice))["automatic"]["status"] == "queued"
    await run_job()
    shown = (await need(client, auth_headers, invoice))["automatic"]
    assert shown == {
        "status": "blocked",
        "environment": "production",
        "code": "missing_data",
        "missing": [{"field": "counterparty.name", "message": "Who it is for"}],
    }
    monkeypatch.undo()
    await run_job()  # It waits for the person now.
    assert issuer.sent == []


async def test_a_blocked_one_is_over_once_issued_by_hand(
    client, auth_headers, session, automatic, issuer  # noqa: F811
):
    invoice = await charge(client, auth_headers, None)
    await session.execute(
        update(FiscalAutomaticRequest).values(status="blocked", code="not_set_up")
    )
    await session.commit()
    assert (await ask(client, auth_headers, invoice)).status_code == 201
    assert (await need(client, auth_headers, invoice))["automatic"] is None


@pytest.mark.parametrize("failure", [Unavailable("Away"), Refused((Refusal("E1", "No"),))])
async def test_the_government_failing_leaves_the_invoice_issued(
    client, auth_headers, session, automatic, issuer, failure  # noqa: F811
):
    issuer.issue_script = [(failure, False)]
    invoice = await charge(client, auth_headers, None)
    await run_job()
    await run_job()
    assert len(issuer.sent) == 1 and await queued(session) == 0
    shown = await client.get(f"/api/invoices/{invoice['id']}", headers=auth_headers)
    assert shown.json()["status"] == "open"
    [document] = await documents(session)
    assert document.status == ("refused" if isinstance(failure, Refused) else "pending")


async def test_an_unexpected_failure_is_tried_again_and_then_shown(
    client, auth_headers, session, automatic, monkeypatch
):
    async def broken(*_, **__):
        raise RuntimeError("bug")

    monkeypatch.setattr(fiscal_issue_service, "issue", broken)
    invoice = await charge(client, auth_headers, None)
    for _ in range(fiscal_automatic_service.MAX_ATTEMPTS):
        assert (await need(client, auth_headers, invoice))["automatic"]["status"] == "queued"
        await session.execute(
            update(FiscalAutomaticRequest).values(
                next_try_at=datetime.now(timezone.utc) - timedelta(minutes=1)
            )
        )
        await session.commit()
        await run_job()
    shown = (await need(client, auth_headers, invoice))["automatic"]
    assert (shown["status"], shown["code"]) == ("blocked", "failed")


@pytest.mark.parametrize("failing", [False, True])
async def test_one_of_a_workspace_suspended_since_waits_for_it(
    client, auth_headers, session, automatic, issuer, monkeypatch, failing  # noqa: F811
):
    """Before its turn came, or while it was being asked for."""
    await charge(client, auth_headers, None)
    [request_id] = (await session.scalars(select(FiscalAutomaticRequest.id))).all()

    async def become(status):
        async with TestSessionLocal() as own:
            await own.execute(
                update(Workspace).where(Workspace.id == automatic.id).values(status=status)
            )
            await own.commit()

    real = fiscal_issue_service.issue

    async def broken(session, *_):
        await session.rollback()
        await become("suspended")
        raise CannotIssue("mixed_documents", "It can't")

    if failing:
        monkeypatch.setattr(fiscal_issue_service, "issue", broken)
    else:
        await become("suspended")
    async with TestSessionLocal() as own:
        await fiscal_automatic_service.process(own, request_id)
    row = await session.scalar(
        select(FiscalAutomaticRequest).execution_options(populate_existing=True)
    )
    assert (row.status, row.attempts) == ("queued", 0) and issuer.sent == []

    monkeypatch.setattr(fiscal_issue_service, "issue", real)
    await become("active")
    await run_job()
    assert len(issuer.sent) == 1 and await queued(session) == 0


async def test_a_voided_invoice_asks_for_nothing(
    client, auth_headers, session, automatic, issuer  # noqa: F811
):
    invoice = await charge(client, auth_headers, None)
    await client.post(f"/api/invoices/{invoice['id']}/void", headers=auth_headers)
    await run_job()
    assert issuer.sent == [] and await queued(session) == 0


async def test_another_environment_by_now_issues_nothing(
    client, auth_headers, session, automatic, issuer  # noqa: F811
):
    await charge(client, auth_headers, None)
    await session.execute(update(FiscalIssuerSettings).values(environment="test"))
    await session.commit()
    await run_job()
    assert issuer.sent == [] and await queued(session) == 0


async def test_a_broker_that_is_down_stops_no_invoice(
    client, auth_headers, automatic, fiscal_documents_queue
):
    fiscal_documents_queue.side_effect = OSError("no broker")
    assert (await charge(client, auth_headers, None))["status"] == "open"


async def test_with_the_instance_switch_off_nothing_is_written(
    client, auth_headers, session, automatic, monkeypatch
):
    monkeypatch.setattr(get_settings(), "fiscal_documents_enabled", False)
    invoice = await charge(client, auth_headers, None)
    assert invoice["lines"][0]["fiscal_document_type"] is None
    assert await queued(session) == 0


async def test_an_import_or_a_bill_to_pay_asks_for_nothing(
    client, auth_headers, session, automatic
):
    await charge(client, auth_headers, None, direction="payable")
    await charge(
        client, auth_headers, None, origin="imported", external_source="x", external_id="1"
    )
    assert await queued(session) == 0


async def test_an_invoice_with_no_lines_is_a_service(session, business):  # noqa: F811
    settings = await invoice_service.get_settings(session, business.id)
    bare = Invoice(workspace_id=business.id, lines=[], total=Decimal("1"))
    assert await needs.of_invoice(session, bare, settings) == needs.Need("service")
