"""Issuing a fiscal document from an invoice, and finding out what became of it.

Imported only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). The order is what
keeps one invoice from making two documents (ADR 0103):

  1. the request is saved with its number, and committed;
  2. it is sent, once;
  3. the answer is saved. When there was none, `resolve` asks the issuer, and
     sends again only what the issuer is certain it never got.

A process that stops at any point leaves a row that `resolve` finishes.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.fiscal_documents.contract import (
    Account,
    DocumentData,
    DocumentReference,
    DocumentState,
    DocumentStatus,
    Environment,
    FiscalIssuer,
    InvalidCredential,
    IssueRequest,
    IssuerError,
    Item,
    MissingData,
    MissingField,
    Party,
    Refused,
    Unavailable,
)
from app.fiscal_documents.registry import get_issuer
from app.models.fiscal_document import FiscalDocument, FiscalIssuerSettings, FiscalNumberSeries
from app.models.invoice import Invoice
from app.models.workspace import Workspace, WorkspaceTaxId
from app.services import fiscal_document_service as setup_service
from app.services import invoice_service
from app.services.workspace_status_service import in_active_workspace

logger = logging.getLogger(__name__)

#: Nobody else touches a document this long after someone started on it. Longer
#: than any issuer takes to answer.
LEASE = timedelta(minutes=5)
#: A document that couldn't be sent for this long goes back to the person.
GIVE_UP = timedelta(hours=24)
#: How many numbers used somewhere else are skipped before asking the person.
MAX_TAKEN_NUMBERS = 10

UNSETTLED = ("pending", "processing", "unknown")
OVER = ("refused", "cancelled")


class CannotIssue(Exception):
    """This invoice doesn't issue, now or ever. `code` is stable, for the API."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Preview:
    """What would be sent, and what stands in its way."""

    issuer: str
    environment: Environment
    document: DocumentData
    missing: tuple[MissingField, ...]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    """SQLite gives back dates with no time zone."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --- The invoice as an issuer sees it ----------------------------------------------


def check_invoice(invoice: Invoice) -> None:
    """Whether an invoice of this kind may ever issue. Raises `CannotIssue`."""
    if invoice.direction != "receivable":
        raise CannotIssue("payable_invoice", "Only an invoice you charge issues a document")
    if invoice.document_type != "invoice":
        raise CannotIssue("not_an_invoice", "A credit note doesn't issue a document")
    if invoice.status == "draft":
        raise CannotIssue("draft_invoice", "Issue the invoice before its fiscal document")
    if invoice.status == "void":
        raise CannotIssue("void_invoice", "A voided invoice doesn't issue a document")


async def document_data(
    session: AsyncSession,
    workspace: Workspace,
    invoice: Invoice,
    details: Mapping[str, Any],
    customer: Mapping[str, Any],
) -> DocumentData:
    """The amounts come from the invoice; who the parties are, from how they are now.

    The invoice keeps the names it was sent with. A fiscal document is written
    today, and correcting the client is how a refusal over it is solved.
    """
    kinds = await session.execute(
        select(WorkspaceTaxId.kind, WorkspaceTaxId.value).where(
            WorkspaceTaxId.workspace_id == workspace.id
        )
    )
    payee = invoice.payee
    frozen = {} if payee else ((invoice.snapshot or {}).get("counterparty") or {})
    return DocumentData(
        issuer=Party(
            name=workspace.name,
            legal_name=workspace.legal_name,
            tax_ids={kind: value for kind, value in kinds},
            address=workspace.address,
        ),
        counterparty=Party(
            name=payee.name if payee else frozen.get("name"),
            tax_ids=(
                {row.kind: row.value for row in payee.tax_ids}
                if payee
                else {row["kind"]: row["value"] for row in frozen.get("tax_ids") or ()}
            ),
            email=payee.email if payee else frozen.get("email"),
            address=payee.address if payee else frozen.get("address"),
            details=dict(customer),
        ),
        items=tuple(
            Item(
                description=line.description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                total=line.total,
                tax_rate=line.tax_rate,
                fiscal_refs=dict(line.fiscal_refs or {}),
            )
            for line in invoice.lines
        ),
        currency=invoice.currency,
        subtotal=invoice.subtotal,
        discount=invoice.discount,
        tax_total=invoice.tax_total,
        total=invoice.total,
        issue_date=invoice.issue_date,
        competence_date=invoice.competence_date,
        details=dict(details),
    )


def _party_json(party: Party) -> dict[str, Any]:
    return {
        "name": party.name,
        "legal_name": party.legal_name,
        "tax_ids": dict(party.tax_ids),
        "email": party.email,
        "address": party.address,
        "details": dict(party.details),
    }


def _to_payload(document: DocumentData, config: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "config": dict(config),
        "document": {
            "issuer": _party_json(document.issuer),
            "counterparty": _party_json(document.counterparty),
            "items": [
                {
                    "description": item.description,
                    "quantity": str(item.quantity),
                    "unit_price": str(item.unit_price),
                    "total": str(item.total),
                    "tax_rate": None if item.tax_rate is None else str(item.tax_rate),
                    "fiscal_refs": dict(item.fiscal_refs),
                }
                for item in document.items
            ],
            "currency": document.currency,
            "subtotal": str(document.subtotal),
            "discount": str(document.discount),
            "tax_total": str(document.tax_total),
            "total": str(document.total),
            "issue_date": document.issue_date.isoformat(),
            "competence_date": (
                document.competence_date.isoformat() if document.competence_date else None
            ),
            "details": dict(document.details),
        },
    }


def _from_payload(payload: Mapping[str, Any]) -> DocumentData:
    saved = payload["document"]
    competence = saved["competence_date"]
    return DocumentData(
        issuer=Party(**saved["issuer"]),
        counterparty=Party(**saved["counterparty"]),
        items=tuple(
            Item(
                description=item["description"],
                quantity=Decimal(item["quantity"]),
                unit_price=Decimal(item["unit_price"]),
                total=Decimal(item["total"]),
                tax_rate=None if item["tax_rate"] is None else Decimal(item["tax_rate"]),
                fiscal_refs=item["fiscal_refs"],
            )
            for item in saved["items"]
        ),
        currency=saved["currency"],
        subtotal=Decimal(saved["subtotal"]),
        discount=Decimal(saved["discount"]),
        tax_total=Decimal(saved["tax_total"]),
        total=Decimal(saved["total"]),
        issue_date=date.fromisoformat(saved["issue_date"]),
        competence_date=date.fromisoformat(competence) if competence else None,
        details=saved["details"],
    )


async def _filled_before(
    session: AsyncSession, invoice: Invoice
) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the person filled in last time, so nobody types it twice: for this
    invoice, and about this client in any invoice."""
    newest = FiscalDocument.requested_at.desc()
    mine = await session.scalar(
        select(FiscalDocument)
        .where(
            FiscalDocument.workspace_id == invoice.workspace_id,
            FiscalDocument.invoice_id == invoice.id,
        )
        .order_by(newest)
        .limit(1)
    )
    about = mine
    if about is None and invoice.payee_id is not None:
        about = await session.scalar(
            select(FiscalDocument)
            .join(Invoice, Invoice.id == FiscalDocument.invoice_id)
            .where(
                FiscalDocument.workspace_id == invoice.workspace_id,
                Invoice.payee_id == invoice.payee_id,
            )
            .order_by(newest)
            .limit(1)
        )

    def saved(row: FiscalDocument | None) -> dict[str, Any]:
        return (row.payload.get("document") or {}) if row else {}

    return (
        dict(saved(mine).get("details") or {}),
        dict((saved(about).get("counterparty") or {}).get("details") or {}),
    )


# --- Preview -------------------------------------------------------------------------


async def _active(session: AsyncSession, workspace: Workspace) -> FiscalIssuer:
    rows = await session.scalars(
        select(FiscalIssuerSettings)
        .where(
            FiscalIssuerSettings.workspace_id == workspace.id,
            FiscalIssuerSettings.is_active.is_(True),
        )
        .order_by(FiscalIssuerSettings.document_type)
    )
    for row in rows:
        try:
            return setup_service.issuer_of(workspace, row.issuer)
        except LookupError:
            continue
    raise CannotIssue("not_set_up", "Choose and set up who issues your fiscal documents")


async def _prepare(
    session: AsyncSession,
    workspace: Workspace,
    invoice: Invoice,
    details: Mapping[str, Any] | None,
    customer: Mapping[str, Any] | None,
) -> tuple[FiscalIssuer, Account, DocumentData]:
    check_invoice(invoice)
    issuer = await _active(session, workspace)
    before = await _filled_before(session, invoice)
    data = await document_data(
        session,
        workspace,
        invoice,
        before[0] if details is None else details,
        before[1] if customer is None else customer,
    )
    return issuer, await setup_service.account_for(session, workspace.id, issuer), data


def _draft_request(issuer: FiscalIssuer, data: DocumentData) -> IssueRequest:
    """To check what is there before a number is taken for it."""
    return IssueRequest("", issuer.spec.series, 1, data)


async def preview(
    session: AsyncSession,
    workspace: Workspace,
    invoice: Invoice,
    details: Mapping[str, Any] | None = None,
    customer: Mapping[str, Any] | None = None,
) -> Preview:
    """Everything a person checks before issuing. Saves and contacts nothing.

    `None` means as last time.
    """
    issuer, account, data = await _prepare(session, workspace, invoice, details, customer)
    return Preview(
        issuer=issuer.spec.key,
        environment=account.environment,
        document=data,
        missing=issuer.validate(account, _draft_request(issuer, data)),
    )


# --- Issue ---------------------------------------------------------------------------


async def _reserve_number(session: AsyncSession, document: FiscalDocument) -> int:
    """The next number of the document's series. Two requests never get the same."""
    mine = (
        FiscalNumberSeries.workspace_id == document.workspace_id,
        FiscalNumberSeries.issuer == document.issuer,
        FiscalNumberSeries.environment == document.environment,
        FiscalNumberSeries.series == document.series,
    )
    take = (
        update(FiscalNumberSeries)
        .where(*mine)
        .values(next_number=FiscalNumberSeries.next_number + 1)
        .returning(FiscalNumberSeries.next_number)
        .execution_options(synchronize_session=False)
    )
    after = await session.scalar(take)
    if after is None:
        try:
            async with session.begin_nested():
                session.add(
                    FiscalNumberSeries(
                        workspace_id=document.workspace_id,
                        issuer=document.issuer,
                        environment=document.environment,
                        series=document.series,
                    )
                )
        except IntegrityError:
            pass  # another request started the series first
        after = await session.scalar(take)
    assert after is not None
    return after - 1


async def _locked(session: AsyncSession, document_id: uuid.UUID) -> FiscalDocument | None:
    """The row as it is now, held until the next commit."""
    return await session.scalar(
        select(FiscalDocument)
        .where(FiscalDocument.id == document_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _start(document: FiscalDocument) -> None:
    """From here on it may have been sent."""
    document.status = "pending"
    now = _now()
    document.sent_at = now
    document.next_check_at = now + LEASE


def _request(document: FiscalDocument) -> IssueRequest:
    return IssueRequest(
        request_id=str(document.request_id),
        series=document.series,
        number=document.number,
        document=_from_payload(document.payload),
    )


async def standing_document(
    session: AsyncSession, invoice: Invoice, document_type: str, environment: Environment
) -> FiscalDocument | None:
    return await session.scalar(
        select(FiscalDocument).where(
            FiscalDocument.workspace_id == invoice.workspace_id,
            FiscalDocument.invoice_id == invoice.id,
            FiscalDocument.document_type == document_type,
            FiscalDocument.environment == environment.value,
            FiscalDocument.status.not_in(OVER),
        )
    )


async def _row_for(
    session: AsyncSession, invoice: Invoice, issuer: FiscalIssuer, environment: Environment
) -> FiscalDocument:
    """The refused document being corrected, with the number it has, or a new one."""
    spec = issuer.spec
    refused = await session.scalar(
        select(FiscalDocument)
        .where(
            FiscalDocument.workspace_id == invoice.workspace_id,
            FiscalDocument.invoice_id == invoice.id,
            FiscalDocument.issuer == spec.key,
            FiscalDocument.document_type == spec.document_type,
            FiscalDocument.environment == environment.value,
            FiscalDocument.status == "refused",
        )
        .order_by(FiscalDocument.requested_at.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if refused is not None:
        return refused
    document = FiscalDocument(
        workspace_id=invoice.workspace_id,
        invoice_id=invoice.id,
        issuer=spec.key,
        document_type=spec.document_type,
        environment=environment.value,
        series=spec.series,
        request_id=uuid.uuid4(),
    )
    document.number = await _reserve_number(session, document)
    session.add(document)
    return document


async def issue(
    session: AsyncSession,
    workspace: Workspace,
    invoice_id: uuid.UUID,
    environment: Environment,
    details: Mapping[str, Any] | None = None,
    customer: Mapping[str, Any] | None = None,
) -> FiscalDocument:
    """Issue the document of an invoice, or send a refused one again, corrected.

    `environment` is the one the person was looking at: a real document never
    comes out of a screen that said it was a test. Raises `CannotIssue`,
    `MissingData` or `InvalidCredential`, and then nothing was saved or sent.
    """
    # Two clicks, or a click and a void, wait for each other here.
    await session.execute(
        select(Invoice.id)
        .where(Invoice.id == invoice_id, Invoice.workspace_id == workspace.id)
        .with_for_update()
    )
    invoice = await invoice_service.get_invoice(session, invoice_id, workspace.id)
    if invoice is None:
        raise LookupError("Invoice not found")
    issuer, account, data = await _prepare(session, workspace, invoice, details, customer)
    if account.environment is not environment:
        raise CannotIssue(
            "environment_changed", "The environment changed since this was opened. Check it again."
        )
    if await standing_document(session, invoice, issuer.spec.document_type, environment):
        raise CannotIssue("already_requested", "This invoice already has a fiscal document")
    if missing := issuer.validate(account, _draft_request(issuer, data)):
        raise MissingData(missing)
    issuer.check_credentials(account.sealed, data.issuer.tax_ids)

    try:
        document = await _row_for(session, invoice, issuer, environment)
        document.payload = _to_payload(data, account.config)
        document.refusals = []
        document.locator = issuer.locator(account, _request(document))
        document.requested_at = _now()
        _start(document)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise CannotIssue(
            "already_requested", "This invoice already has a fiscal document"
        ) from None
    return await _send(session, document, issuer, account)


def _next_check(document: FiscalDocument) -> datetime:
    """Soon at first, then every hour."""
    waited = _now() - _utc(document.requested_at)
    return _now() + min(max(waited / 4, timedelta(minutes=1)), timedelta(hours=1))


def _refuse(document: FiscalDocument, refusals: list[dict[str, str]]) -> None:
    document.status = "refused"
    document.refusals = refusals
    document.next_check_at = None


def _refused_by(error: IssuerError) -> list[dict[str, str]]:
    if isinstance(error, Refused):
        return [{"code": each.code, "message": each.message} for each in error.refusals]
    if isinstance(error, MissingData):
        return [{"code": error.code, "message": field.message} for field in error.fields]
    return [{"code": error.code, "message": str(error)}]


def _settle(document: FiscalDocument, state: DocumentState) -> None:
    """Write down the issuer's answer. What was issued never goes back."""
    if state.status is DocumentStatus.NOT_FOUND:
        return
    if document.status == "cancelled" or (
        document.status == "issued"
        and state.status not in (DocumentStatus.ISSUED, DocumentStatus.CANCELLED)
    ):
        return
    if state.status is DocumentStatus.REFUSED:
        _refuse(document, [{"code": r.code, "message": r.message} for r in state.refusals])
        return
    filed = document.status == "issued" and document.next_check_at is None
    document.status = state.status.value
    document.external_id = state.external_id or document.external_id
    document.document_number = state.document_number or document.document_number
    document.verification_url = state.verification_url or document.verification_url
    document.issued_at = state.issued_at or document.issued_at
    document.cancelled_at = state.cancelled_at or document.cancelled_at
    # Processing: ask again. Issued: its files are still to come.
    over = state.status is DocumentStatus.CANCELLED or filed
    document.next_check_at = None if over else _next_check(document)


async def _send(
    session: AsyncSession, document: FiscalDocument, issuer: FiscalIssuer, account: Account
) -> FiscalDocument:
    """Send what is saved, once, and save the answer. Holds no lock meanwhile."""
    for attempt in range(MAX_TAKEN_NUMBERS):
        state: DocumentState | None = None
        error: Exception | None = None
        try:
            state = await issuer.issue(account, _request(document))
        except Exception as exc:
            error = exc

        row = await _locked(session, document.id)
        assert row is not None
        document = row
        if document.status in ("issued", "cancelled"):
            # A check found it while this answer was on its way.
            await session.commit()
            break
        if state is not None:
            _settle(document, state)
        elif isinstance(error, Refused) and error.number_taken:
            # Whoever used the number, this document needs another one.
            document.number = await _reserve_number(session, document)
            document.locator = issuer.locator(account, _request(document))
            if attempt + 1 < MAX_TAKEN_NUMBERS:
                _start(document)
                await session.commit()
                continue
            _refuse(document, _refused_by(error))
        elif isinstance(error, (Refused, MissingData, InvalidCredential)):
            _refuse(document, _refused_by(error))
        elif isinstance(error, Unavailable):
            # Nothing was issued, so it is sent again by itself.
            document.sent_at = None
            document.next_check_at = _next_check(document)
        else:
            if not isinstance(error, IssuerError):
                logger.error("Issuing %s failed", document.id, exc_info=error)
            document.status = "unknown"
            document.next_check_at = _next_check(document)
        await session.commit()
        break
    return await _collect(session, document, issuer, account)


async def _collect(
    session: AsyncSession, document: FiscalDocument, issuer: FiscalIssuer, account: Account
) -> FiscalDocument:
    """File what was issued with its invoice. What fails now is tried again later."""
    if document.status != "issued" or document.next_check_at is None:
        return document
    document_id = document.id
    try:
        if document.invoice_id is not None:
            files = await issuer.files(account, _reference(document))
            await setup_service.file_documents(session, document, files)
        done = True
    except Exception as exc:
        await session.rollback()
        done = False
        if isinstance(exc, IssuerError):
            logger.warning("The files of %s didn't come: %s", document_id, exc.code)
        else:
            logger.exception("Filing %s failed", document_id)
    row = await _locked(session, document_id)
    assert row is not None
    if row.status == "issued":
        row.next_check_at = None if done else _next_check(row)
    await session.commit()
    return row


# --- Finding out ---------------------------------------------------------------------


def _reference(document: FiscalDocument) -> DocumentReference:
    return DocumentReference(
        request_id=str(document.request_id),
        series=document.series,
        number=document.number,
        external_id=document.external_id,
        locator=document.locator,
    )


async def _account_of(
    session: AsyncSession, document: FiscalDocument, issuer: FiscalIssuer
) -> Account:
    """As it was when the document was asked for, with what signs today."""
    account = await setup_service.account_for(
        session, document.workspace_id, issuer, Environment(document.environment)
    )
    return replace(account, config=document.payload.get("config") or account.config)


async def due_ids(session: AsyncSession, limit: int = 200) -> list[uuid.UUID]:
    """The documents with something left to find out, the longest waiting first."""
    rows = await session.scalars(
        select(FiscalDocument.id)
        .where(
            FiscalDocument.next_check_at <= _now(),
            in_active_workspace(FiscalDocument.workspace_id),
        )
        .order_by(FiscalDocument.next_check_at)
        .limit(limit)
    )
    return list(rows)


async def resolve(
    session: AsyncSession, document_id: uuid.UUID, *, asked: bool = False
) -> FiscalDocument | None:
    """Ask the issuer where a document stands, and finish what was left halfway.

    `asked` is a person wanting to know now, also about one already issued,
    which may have been cancelled somewhere else. Otherwise only what is due.
    """
    document = await _locked(session, document_id)
    if document is None:
        return None
    due = document.next_check_at is not None and _utc(document.next_check_at) <= _now()
    being_sent = document.status == "pending" and document.sent_at is not None and not due
    if document.status in OVER or being_sent or not (due or asked):
        await session.commit()
        return document
    seen = document.sent_at
    was_due = document.next_check_at
    if document.status in UNSETTLED or due:
        document.next_check_at = _now() + LEASE
    await session.commit()

    try:
        issuer = get_issuer(document.issuer)
        account = await _account_of(session, document, issuer)
        await session.commit()  # hold no connection while the issuer thinks
        state = await issuer.consult(account, _reference(document))
    except Exception as exc:
        if isinstance(exc, IssuerError):
            logger.warning("Asking about %s failed: %s", document_id, exc.code)
        else:
            logger.exception("Asking about %s failed", document_id)
        document = await _locked(session, document_id)
        if document is not None and was_due is not None and document.sent_at == seen:
            document.next_check_at = _next_check(document)
        await session.commit()
        return document

    document = await _locked(session, document_id)
    assert document is not None
    if state.status is not DocumentStatus.NOT_FOUND:
        _settle(document, state)
        await session.commit()
        return await _collect(session, document, issuer, account)

    # It never arrived. Send it, unless someone did while we asked.
    if document.status not in UNSETTLED or document.sent_at != seen:
        await session.commit()
        return document
    if _now() - _utc(document.requested_at) > GIVE_UP:
        _refuse(
            document,
            [{"code": Unavailable.code, "message": "It couldn't be sent. Nothing was issued."}],
        )
        await session.commit()
        return document
    _start(document)
    await session.commit()
    return await _send(session, document, issuer, account)


# --- Reading ---------------------------------------------------------------------------


async def get_document(
    session: AsyncSession, workspace_id: uuid.UUID, document_id: uuid.UUID
) -> FiscalDocument | None:
    return await session.scalar(
        select(FiscalDocument).where(
            FiscalDocument.id == document_id, FiscalDocument.workspace_id == workspace_id
        )
    )


async def list_documents(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    invoice_id: uuid.UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[FiscalDocument], int]:
    """A page of them, newest first, and how many there are."""
    where = [FiscalDocument.workspace_id == workspace_id]
    if invoice_id is not None:
        where.append(FiscalDocument.invoice_id == invoice_id)
    rows = await session.scalars(
        select(FiscalDocument)
        .where(*where)
        .order_by(FiscalDocument.created_at.desc(), FiscalDocument.id)
        .limit(limit)
        .offset(offset)
    )
    total = await session.scalar(select(func.count(FiscalDocument.id)).where(*where))
    return list(rows), total or 0
