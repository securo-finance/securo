"""Issuing fiscal documents at the same moment, against real PostgreSQL (ADR 0109).

SQLite runs one write at a time and ignores FOR UPDATE, so it can't show what
two clicks, two tabs or a click and the recovery job do to each other.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from app.fiscal_documents.contract import Environment, UnknownOutcome
from app.models.fiscal_document import FiscalAutomaticRequest, FiscalIssuerSettings
from app.models.invoice import Invoice
from app.models.workspace import Workspace
from app.services import fiscal_issue_service as service
from app.services import fiscal_need_service, invoice_service
from app.services.fiscal_issue_service import CannotIssue
from app.services.invoice_service import InvoiceError
from app.tasks import fiscal_document_tasks
from tests.test_fiscal_issuing import (  # noqa: F401
    business,
    client_payee,
    invoice,
    issuer,
    make_invoice,
    rows,
    storage,
)

pytestmark = pytest.mark.usefixtures("client_payee")


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest.fixture(autouse=True)
def slow(issuer, monkeypatch):  # noqa: F811
    """An issuer that takes a while, so that the others get there meanwhile."""
    real = issuer.issue

    async def issue(account, request):
        await asyncio.sleep(0.05)
        return await real(account, request)

    monkeypatch.setattr(issuer, "issue", issue)


async def _issue(postgres_sessions, workspace_id, invoice_id):
    async with postgres_sessions() as own:
        workspace = await own.get(Workspace, workspace_id)
        try:
            return await service.issue(own, workspace, invoice_id, Environment.PRODUCTION)
        except CannotIssue as error:
            return error.code


async def _void(postgres_sessions, workspace_id, invoice_id):
    async with postgres_sessions() as own:
        loaded = await invoice_service.get_invoice(own, invoice_id, workspace_id)
        assert loaded is not None
        try:
            status = (await invoice_service.void_invoice(own, loaded)).status
            await own.commit()
            return status
        except InvoiceError as error:
            return error.code


async def _together(*calls):
    return await asyncio.wait_for(asyncio.gather(*calls), timeout=60)


async def test_many_clicks_at_once_make_one_document(
    session, postgres_sessions, business, test_user, issuer  # noqa: F811
):
    for round_ in range(1, 6):
        made = await make_invoice(session, business, test_user)
        results = await _together(
            *(_issue(postgres_sessions, business.id, made.id) for _ in range(5))
        )
        assert [r for r in results if isinstance(r, str)] == ["already_requested"] * 4
        assert len(issuer.sent) == len(issuer.documents) == round_
    assert [row.number for row in await rows(session)] == [1, 2, 3, 4, 5]


async def test_invoices_issued_at_once_get_a_number_each(
    session, postgres_sessions, business, test_user, issuer  # noqa: F811
):
    """The first of a series included, which has no row to lock yet."""
    invoices = [await make_invoice(session, business, test_user) for _ in range(8)]
    await _together(*(_issue(postgres_sessions, business.id, made.id) for made in invoices))
    made = await rows(session)
    assert sorted(row.number for row in made) == list(range(1, 9))
    assert {row.status for row in made} == {"issued"}


async def test_an_invoice_is_voided_or_issued_never_both(
    session, postgres_sessions, business, test_user, issuer  # noqa: F811
):
    for round_ in range(10):
        made = await make_invoice(session, business, test_user)
        calls = [
            _issue(postgres_sessions, business.id, made.id),
            _void(postgres_sessions, business.id, made.id),
        ]
        if round_ % 2:
            calls.reverse()
        results = await _together(*calls)
        voided = "void" in results
        assert ("void_with_fiscal_document" in results) is not voided
        assert ("void_invoice" in results) is voided
        issued = [row for row in await rows(session) if row.invoice_id == made.id]
        assert len(issued) == (0 if voided else 1)


async def test_checks_at_once_send_a_lost_request_again_only_once(
    session, postgres_sessions, business, invoice, issuer  # noqa: F811
):
    issuer.issue_script = [(UnknownOutcome("lost"), False)]
    document = await _issue(postgres_sessions, business.id, invoice.id)
    [row] = await rows(session)
    row.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await session.commit()

    async def refresh():
        async with postgres_sessions() as own:
            return await service.resolve(own, document.id, asked=True)

    await _together(
        *(fiscal_document_tasks.resolve_due(postgres_sessions) for _ in range(3)),
        *(refresh() for _ in range(3)),
    )
    [row] = await rows(session)
    assert (row.status, row.number) == ("issued", 1)
    assert len(issuer.sent) == 2 and len(issuer.documents) == 1


async def test_a_click_and_the_automatic_issue_make_one_document(
    session, postgres_sessions, business, test_user, issuer  # noqa: F811
):
    await session.execute(update(FiscalIssuerSettings).values(automatic=True))
    await session.commit()
    for round_ in range(1, 6):
        made = await invoice_service.create_invoice(
            session,
            business.id,
            test_user.id,
            {"currency": "BRL", "lines": [{"description": "Design", "unit_price": "150"}]},
        )
        await session.commit()
        assert await session.scalar(select(func.count(FiscalAutomaticRequest.id))) == 1
        calls = [
            fiscal_document_tasks.issue_due(postgres_sessions),
            _issue(postgres_sessions, business.id, made.id),
            fiscal_document_tasks.issue_due(postgres_sessions),
        ]
        await _together(*(calls if round_ % 2 else reversed(calls)))
        assert len(issuer.sent) == len(issuer.documents) == round_
        assert await session.scalar(select(func.count(FiscalAutomaticRequest.id))) == 0
    assert {row.status for row in await rows(session)} == {"issued"}


async def test_the_list_knows_which_need_a_document(
    session, business, test_user  # noqa: F811
):
    """`needs_document` in the database the app runs on."""
    settings = await invoice_service.get_settings(session, business.id)
    for said in (None, "none", "service"):
        await make_invoice(session, business, test_user, fiscal_document_type=said)
    needing = await session.scalars(
        select(Invoice.fiscal_document_type).where(fiscal_need_service.needs_document(settings))
    )
    assert set(needing) == {None, "service"}
