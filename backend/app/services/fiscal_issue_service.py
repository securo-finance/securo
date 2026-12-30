"""Issuing a fiscal document from an invoice, cancelling it, and finding out what
became of it.

Imported only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). The order is what
keeps one invoice from making two documents (ADR 0109):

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
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import ColumnElement, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.fiscal.registry import TaxIdKind, normalise_and_validate
from app.fiscal_documents.contract import (
    Account,
    CancelRequest,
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
    NotSupported,
    Party,
    Refused,
    Unavailable,
    Withheld,
)
from app.fiscal_documents.registry import get_issuer
from app.models.fiscal_document import (
    FiscalAutomaticRequest,
    FiscalDocument,
    FiscalIssuerSettings,
    FiscalNumberSeries,
)
from app.models.invoice import Invoice, InvoiceDeduction
from app.models.payee import Payee
from app.models.product import Product
from app.models.workspace import Workspace, WorkspaceTaxId
from app.schemas.payee import PayeeUpdate
from app.services import fiscal_document_service as setup_service
from app.services import fiscal_need_service, invoice_service, payee_service
from app.services.workspace_status_service import hold_active, in_active_workspace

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
#: These have files.
_FILED = ("issued", "cancelled")


class CannotDo(Exception):
    """What was asked for doesn't apply. `code` is stable, for the API."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class CannotIssue(CannotDo):
    """This invoice doesn't issue, now or ever."""


class CannotCancel(CannotDo):
    """This document isn't one to cancel now."""


@dataclass(frozen=True)
class Identity:
    """What a person corrected about who is charged. Saved on the client."""

    #: `None` is as it is.
    name: str | None = None
    #: By `TaxIdKind` value. Empty text removes one; the rest stay.
    tax_ids: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Preview:
    """What would be sent, and what stands in its way."""

    issuer: str
    environment: Environment
    document: DocumentData
    missing: tuple[MissingField, ...]
    #: `FiscalIssuer.applied`.
    applied: Mapping[str, str]
    #: What the customer will keep back, in the invoice's currency.
    withheld: tuple[Withheld, ...]
    #: Where a code of what was sold stays once it is given: the "product", the
    #: "settings" or, with `None`, this document alone.
    codes_kept_in: Literal["product", "settings"] | None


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


async def _issuer_party(session: AsyncSession, workspace: Workspace) -> Party:
    kinds = await session.execute(
        select(WorkspaceTaxId.kind, WorkspaceTaxId.value).where(
            WorkspaceTaxId.workspace_id == workspace.id
        )
    )
    return Party(
        name=workspace.name,
        legal_name=workspace.legal_name,
        tax_ids={kind: value for kind, value in kinds},
        address=workspace.address,
    )


def _payee_party(payee: Payee, details: Mapping[str, Any]) -> Party:
    return Party(
        name=payee.name,
        tax_ids={row.kind: row.value for row in payee.tax_ids},
        email=payee.email,
        address=payee.address,
        details=dict(details),
    )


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
    if invoice.payee:
        client = _payee_party(invoice.payee, customer)
    else:
        frozen = (invoice.snapshot or {}).get("counterparty") or {}
        client = Party(
            name=frozen.get("name"),
            tax_ids={row["kind"]: row["value"] for row in frozen.get("tax_ids") or ()},
            email=frozen.get("email"),
            address=frozen.get("address"),
            details=dict(customer),
        )
    subtotal = invoice.subtotal
    if not invoice.lines:
        # Only the total is kept up to date on an invoice without lines.
        subtotal = invoice.total + (invoice.discount or 0) - (invoice.tax_total or 0)
    return DocumentData(
        issuer=await _issuer_party(session, workspace),
        counterparty=client,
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
        subtotal=subtotal,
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


async def _filled_before(session: AsyncSession, invoice: Invoice) -> tuple[dict[str, Any], Party]:
    """What the person filled in last time, so nobody types it twice: for this
    invoice, and about this client in any invoice."""

    mine = await _newest(session, invoice.workspace_id, Invoice.id == invoice.id)
    details = dict(mine.get("details") or {})
    if invoice.payee:
        return details, Party(None, details=await client_details(session, invoice.payee))
    client: dict[str, Any] = mine.get("counterparty") or {"name": None}
    return details, Party(**client)


async def _newest(
    session: AsyncSession, workspace_id: uuid.UUID, where: ColumnElement[bool]
) -> dict[str, Any]:
    payload = await session.scalar(
        select(FiscalDocument.payload)
        .join(Invoice, Invoice.id == FiscalDocument.invoice_id)
        .where(FiscalDocument.workspace_id == workspace_id, where)
        .order_by(FiscalDocument.requested_at.desc())
        .limit(1)
    )
    return (payload or {}).get("document") or {}


async def client_details(session: AsyncSession, payee: Payee) -> dict[str, Any]:
    """What the client's record says, or its last document while it says nothing."""
    if payee.fiscal_details is not None:
        return dict(payee.fiscal_details)
    last = await _newest(session, payee.workspace_id, Invoice.payee_id == payee.id)
    return dict((last.get("counterparty") or {}).get("details") or {})


async def _corrected(
    session: AsyncSession, invoice: Invoice, party: Party, identity: Identity
) -> tuple[Party, tuple[MissingField, ...]]:
    """The client with what the person corrected, and what can't be taken."""
    wrong: dict[str, MissingField] = {}
    if identity.name is not None:
        party = replace(party, name=identity.name.strip() or None)
        if (
            party.name
            and invoice.payee
            and await payee_service.name_is_taken(session, invoice.payee, party.name)
        ):
            at = "counterparty.name"
            wrong[at] = MissingField(at, "payees.duplicateName")
    tax_ids = dict(party.tax_ids)
    for kind, typed in identity.tax_ids.items():
        try:
            value, error = normalise_and_validate(TaxIdKind(kind), typed)
        except ValueError:
            value, error = typed, "unknown_kind"
        if error == "empty":
            tax_ids.pop(kind, None)
            continue
        tax_ids[kind] = value
        if error:
            at = "counterparty.tax_ids"
            wrong[at] = MissingField(at, "payees.invalidTaxId")
    return replace(party, tax_ids=tax_ids), tuple(wrong.values())


async def _save_corrected(
    session: AsyncSession, invoice: Invoice, party: Party, identity: Identity
) -> None:
    changes: dict[str, Any] = {}
    if party.details:
        changes["fiscal_details"] = dict(party.details)
    if identity.name is not None and party.name:
        changes["name"] = party.name
    if identity.tax_ids:
        changes["tax_ids"] = [{"kind": k, "value": v} for k, v in party.tax_ids.items()]
    if invoice.payee and changes:
        await payee_service.apply_update(session, invoice.payee, PayeeUpdate(**changes))


async def _codes_place(
    session: AsyncSession, invoice: Invoice, issuer: FiscalIssuer
) -> list[Product] | FiscalIssuerSettings | None:
    """What keeps the codes of what was sold: products, the usual ones or nothing.

    The one product of an invoice takes what the person says. With several, or
    with a line that has none, only the ones with no codes yet: the answer was
    for all of it together.
    """
    codes = issuer.spec.item_codes
    if not codes:
        return None
    in_lines = {line.product_id for line in invoice.lines}
    ids = {product_id for product_id in in_lines if product_id}
    if ids:
        products = await session.scalars(
            select(Product).where(
                Product.id.in_(ids), Product.workspace_id == invoice.workspace_id
            )
        )
        return [
            product
            for product in products
            if len(in_lines) == 1
            or not any((product.fiscal_refs or {}).get(code) for code in codes)
        ] or None
    settings = await setup_service.settings_for(session, invoice.workspace_id, issuer.spec.key)
    if settings is None or any(settings.config.get(code) for code in codes):
        return None
    return settings


async def _keep_codes(
    session: AsyncSession, invoice: Invoice, issuer: FiscalIssuer, details: Mapping[str, Any]
) -> None:
    given = issuer.lasting(
        {
            code: value
            for code in issuer.spec.item_codes
            if isinstance(details.get(code), str) and (value := details[code].strip())
        }
    )
    if not given:
        return
    place = await _codes_place(session, invoice, issuer)
    if isinstance(place, FiscalIssuerSettings):
        place.config = {**place.config, **given}
        return
    for product in place or ():
        if given.items() <= (product.fiscal_refs or {}).items():
            continue  # Nothing new, and it may have more.
        # They go together: what is left of another answer would be wrong.
        others = {
            key: value
            for key, value in (product.fiscal_refs or {}).items()
            if key not in issuer.spec.item_codes
        }
        product.fiscal_refs = {**others, **given}


# --- Preview -------------------------------------------------------------------------


async def _issuer_for(
    session: AsyncSession, workspace: Workspace, invoice: Invoice
) -> FiscalIssuer:
    """Who issues what this invoice generates. Raises `CannotIssue` when nobody does."""
    settings = await invoice_service.get_settings(session, workspace.id)
    if not settings.fiscal_documents_enabled:
        raise CannotIssue("turned_off", "Fiscal documents are off in this workspace")
    need = await fiscal_need_service.of_invoice(session, invoice, settings)
    if need.mixed:
        raise CannotIssue(
            "mixed_invoice",
            "Parts of this invoice go in different documents. Charge them in separate invoices.",
        )
    if need.document_type is None:
        raise CannotIssue("not_needed", "This invoice needs no fiscal document")
    found = await setup_service.active_settings(session, workspace, need.document_type)
    if found is None:
        raise CannotIssue("not_set_up", "Choose and set up who issues your fiscal documents")
    return found[0]


async def _prepare(
    session: AsyncSession,
    workspace: Workspace,
    invoice: Invoice,
    details: Mapping[str, Any] | None,
    customer: Mapping[str, Any] | None,
    identity: Identity,
) -> tuple[FiscalIssuer, Account, DocumentData, tuple[MissingField, ...]]:
    check_invoice(invoice)
    issuer = await _issuer_for(session, workspace, invoice)
    filled, client = await _filled_before(session, invoice)
    data = await document_data(
        session,
        workspace,
        invoice,
        filled if details is None else details,
        client.details if customer is None else customer,
    )
    party = data.counterparty
    if invoice.payee is None:
        # With no client to save it on, it is only in the last document.
        party = replace(
            party, name=client.name or party.name, tax_ids=client.tax_ids or party.tax_ids
        )
    party, wrong = await _corrected(session, invoice, party, identity)
    data = replace(data, counterparty=party)
    account = await setup_service.account_for(session, workspace.id, issuer)
    said = {each.field for each in wrong}
    missing = issuer.validate(account, _draft_request(issuer, data))
    return issuer, account, data, wrong + tuple(m for m in missing if m.field not in said)


def _draft_request(issuer: FiscalIssuer, data: DocumentData) -> IssueRequest:
    """To check what is there before a number is taken for it."""
    return IssueRequest("", issuer.spec.series, 1, data)


async def preview(
    session: AsyncSession,
    workspace: Workspace,
    invoice: Invoice,
    details: Mapping[str, Any] | None = None,
    customer: Mapping[str, Any] | None = None,
    identity: Identity = Identity(),
) -> Preview:
    """Everything a person checks before issuing. Saves and contacts nothing.

    `None` means as last time.
    """
    issuer, account, data, missing = await _prepare(
        session, workspace, invoice, details, customer, identity
    )
    place = await _codes_place(session, invoice, issuer)
    return Preview(
        issuer=issuer.spec.key,
        environment=account.environment,
        document=data,
        missing=missing,
        applied=issuer.applied(account, _draft_request(issuer, data)),
        withheld=tuple(
            each
            for each in issuer.withheld(account, _draft_request(issuer, data))
            if each.currency == data.currency
        ),
        codes_kept_in=(
            "settings" if isinstance(place, FiscalIssuerSettings) else "product" if place else None
        ),
    )


async def client_missing(
    session: AsyncSession, workspace: Workspace, payee: Payee, document_type: str | None
) -> tuple[MissingField, ...]:
    """What a client's record still needs for a document of this type.

    Asked before there is an invoice, so it is about who is charged and nothing
    else. Empty as well when nobody issues that document here.
    """
    settings = await invoice_service.get_settings(session, workspace.id)
    if not settings.fiscal_documents_enabled:
        return ()
    found = await setup_service.active_settings(session, workspace, document_type)
    if found is None:
        return ()
    issuer = found[0]
    # Any sale does: only what is said of the client is looked at.
    one = Decimal("1.00")
    data = DocumentData(
        issuer=await _issuer_party(session, workspace),
        counterparty=_payee_party(payee, await client_details(session, payee)),
        items=(Item(description="-", quantity=one, unit_price=one, total=one),),
        currency=workspace.default_currency,
        subtotal=one,
        discount=Decimal("0.00"),
        tax_total=Decimal("0.00"),
        total=one,
        issue_date=app_today(),
    )
    account = await setup_service.account_for(session, workspace.id, issuer)
    missing = issuer.validate(account, _draft_request(issuer, data))
    return tuple(each for each in missing if each.field.startswith("counterparty."))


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


async def _may_write(session: AsyncSession, document: FiscalDocument) -> bool:
    """Whether its workspace is active, held so until the next commit (ADR 0052).

    One suspended meanwhile keeps its documents as they are: what was sent stays
    saved as sent, and `resolve` asks about it once the workspace is back.
    """
    return document.workspace_id in await hold_active(session, [document.workspace_id])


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


async def _forget_automatic(session: AsyncSession, invoice_id: uuid.UUID) -> None:
    await session.execute(
        delete(FiscalAutomaticRequest).where(FiscalAutomaticRequest.invoice_id == invoice_id)
    )


async def _held(session: AsyncSession, workspace: Workspace, invoice_id: uuid.UUID) -> Invoice:
    """The invoice, held until the next commit: two clicks, or a click and a
    void, wait for each other here."""
    await session.execute(
        select(Invoice.id)
        .where(Invoice.id == invoice_id, Invoice.workspace_id == workspace.id)
        .with_for_update()
    )
    invoice = await invoice_service.get_invoice(session, invoice_id, workspace.id)
    if invoice is None:
        raise LookupError("Invoice not found")
    return invoice


async def has_real_document(session: AsyncSession, invoice: Invoice) -> bool:
    """Whether one with legal value stands, or may."""
    found = await session.scalar(
        select(FiscalDocument.id)
        .where(
            FiscalDocument.workspace_id == invoice.workspace_id,
            FiscalDocument.invoice_id == invoice.id,
            FiscalDocument.environment == Environment.PRODUCTION.value,
            FiscalDocument.status.not_in(OVER),
        )
        .limit(1)
    )
    return found is not None


async def choose_type(
    session: AsyncSession, workspace: Workspace, invoice_id: uuid.UUID, document_type: str | None
) -> Invoice:
    """Say what an invoice generates, over what its lines say. `None` is as they say."""
    if document_type not in (
        None,
        fiscal_need_service.NONE,
        *setup_service.document_types(workspace),
    ):
        raise setup_service.InvalidConfig("document_type", "No issuer makes this document")
    invoice = await _held(session, workspace, invoice_id)
    if await has_real_document(session, invoice):
        raise CannotIssue("already_requested", "This invoice already has a fiscal document")
    invoice.fiscal_document_type = document_type
    await _forget_automatic(session, invoice.id)
    await session.commit()
    return invoice


async def issue(
    session: AsyncSession,
    workspace: Workspace,
    invoice_id: uuid.UUID,
    environment: Environment,
    details: Mapping[str, Any] | None = None,
    customer: Mapping[str, Any] | None = None,
    identity: Identity = Identity(),
) -> FiscalDocument:
    """Issue the document of an invoice, or send a refused one again, corrected.

    `environment` is the one the person was looking at: a real document never
    comes out of a screen that said it was a test. Raises `CannotIssue`,
    `MissingData` or `InvalidCredential`, and then nothing was saved or sent.
    """
    invoice = await _held(session, workspace, invoice_id)
    issuer, account, data, missing = await _prepare(
        session, workspace, invoice, details, customer, identity
    )
    if account.environment is not environment:
        raise CannotIssue(
            "environment_changed", "The environment changed since this was opened. Check it again."
        )
    if await standing_document(session, invoice, issuer.spec.document_type, environment):
        raise CannotIssue("already_requested", "This invoice already has a fiscal document")
    if missing:
        raise MissingData(missing)
    issuer.check_credentials(account.sealed, data.issuer.tax_ids)

    # Kept whatever the answer is: a refusal is corrected starting from it.
    await _save_corrected(session, invoice, data.counterparty, identity)
    await _keep_codes(session, invoice, issuer, data.details)
    try:
        document = await _row_for(session, invoice, issuer, environment)
        document.payload = _to_payload(data, account.config)
        document.customer_name = data.counterparty.name
        document.currency, document.total = data.currency, data.total
        document.competence_date = data.competence_date or data.issue_date
        document.refusals = []
        document.locator = issuer.locator(account, _request(document))
        document.requested_at = _now()
        _start(document)
        # Whoever asked for it, nothing is left to be asked for by itself.
        await _forget_automatic(session, invoice.id)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise CannotIssue(
            "already_requested", "This invoice already has a fiscal document"
        ) from None
    return await _send(session, document, issuer, account)


def _next_check(document: FiscalDocument) -> datetime:
    """Soon at first, then every hour."""
    moments = (document.requested_at, document.cancel_requested_at, document.cancelled_at)
    waited = _now() - max(_utc(moment) for moment in moments if moment is not None)
    return _now() + min(max(waited / 4, timedelta(minutes=1)), timedelta(hours=1))


_NEVER_SENT = [{"code": Unavailable.code, "message": "It couldn't be sent. Nothing was issued."}]


def _waited_too_long(document: FiscalDocument) -> bool:
    return _now() - _utc(document.requested_at) > GIVE_UP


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


def _link(url: str | None) -> str | None:
    """An address a page may link to. Any other is an issuer's mistake, and is left out."""
    fits = url is not None and url.startswith("https://") and len(url) <= 500
    return url if fits else None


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
    document.verification_url = _link(state.verification_url) or document.verification_url
    document.issued_at = state.issued_at or document.issued_at
    document.cancelled_at = state.cancelled_at or document.cancelled_at
    # Processing: ask again. Issued: its files are still to come. Cancelled: the
    # ones that say so are.
    over = filed and state.status is DocumentStatus.ISSUED
    document.next_check_at = None if over else _next_check(document)


async def _settle_both(
    session: AsyncSession, document: FiscalDocument, state: DocumentState
) -> None:
    """The document as `_settle` has it, and what it changes in its invoice.

    What the customer keeps back is never received, so the invoice is settled by
    the rest. Only while a document with legal value says so.
    """
    before = document.status
    _settle(document, state)
    if document.status == before or document.environment != Environment.PRODUCTION.value:
        return
    if document.status == "cancelled":
        await session.execute(
            delete(InvoiceDeduction).where(InvoiceDeduction.fiscal_document_id == document.id)
        )
    elif document.status == "issued":
        await _keep_withheld(session, document, state.withheld)


async def _keep_withheld(
    session: AsyncSession, document: FiscalDocument, withheld: tuple[Withheld, ...]
) -> None:
    held = [
        (each.tax, each.amount)
        for each in withheld
        if each.amount and each.currency == document.currency
    ]
    if not held or document.invoice_id is None:
        return
    await session.execute(
        select(Invoice.id).where(Invoice.id == document.invoice_id).with_for_update()
    )
    invoice = await invoice_service.get_invoice(
        session, document.invoice_id, document.workspace_id
    )
    if invoice is None:
        return
    await session.refresh(invoice, ["status", "allocations", "deductions"])
    if invoice.status != "open":
        return
    if any(deduction.kind == "withholding_tax" for deduction in invoice.deductions):
        return  # The person wrote it down before the document did.
    if sum(amount for _, amount in held) > invoice_service.balance(invoice):
        return  # Paid in full: this customer kept nothing.
    for tax, amount in held:
        await invoice_service.deduct(
            session,
            invoice,
            "withholding_tax",
            amount,
            tax_kind=tax[:30],
            fiscal_document_id=document.id,
        )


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
        if not await _may_write(session, document):
            await session.commit()
            return document
        if state is not None:
            await _settle_both(session, document, state)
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
    status = document.status
    if status not in _FILED or document.next_check_at is None or _being_cancelled(document):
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
        if isinstance(exc, setup_service.Suspended):
            logger.info("The files of %s wait for its workspace", document_id)
        elif isinstance(exc, IssuerError):
            logger.warning("The files of %s didn't come: %s", document_id, exc.code)
        else:
            logger.exception("Filing %s failed", document_id)
    row = await _locked(session, document_id)
    assert row is not None
    unchanged = row.status == status and not _being_cancelled(row)
    if unchanged and await _may_write(session, row):
        row.next_check_at = None if done else _next_check(row)
    await session.commit()
    return row


# --- Cancel --------------------------------------------------------------------------


def _being_cancelled(document: FiscalDocument) -> bool:
    return document.status == "issued" and document.cancel_requested_at is not None


def can_cancel(document: FiscalDocument) -> bool:
    """Whether its issuer cancels at all. Of a plugin that is gone, nothing does."""
    try:
        return get_issuer(document.issuer).spec.can_cancel
    except LookupError:
        return False


def document_name(document: FiscalDocument) -> str | None:
    """What people call it, in its issuer's words. Of a plugin that is gone, unknown."""
    try:
        return get_issuer(document.issuer).spec.shown_document
    except LookupError:
        return None


async def cancel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    document_id: uuid.UUID,
    reason: str,
    reason_code: str | None = None,
) -> FiscalDocument:
    """Ask the issuer to cancel an issued document. The invoice stays as it is.

    Saved before it goes out, as an issue is: `resolve` finishes it when the
    answer is lost. Raises `LookupError`, `CannotCancel` or `InvalidCredential`,
    and then nothing was saved or sent.
    """
    document = await _locked(session, document_id)
    if document is None or document.workspace_id != workspace_id:
        raise LookupError("Fiscal document not found")
    if document.status != "issued":
        raise CannotCancel("not_issued", "Only an issued document is cancelled")
    if _being_cancelled(document):
        raise CannotCancel("already_requested", "This document is already being cancelled")
    if not can_cancel(document):
        raise CannotCancel("not_supported", "This issuer doesn't cancel documents")
    issuer = get_issuer(document.issuer)
    account = await _account_of(session, document, issuer)
    issuer.check_credentials(account.sealed, _from_payload(document.payload).issuer.tax_ids)

    now = _now()
    document.cancel_requested_at = now
    document.cancel_reason, document.cancel_reason_code = reason, reason_code
    document.cancel_refusals = []
    document.next_check_at = now + LEASE
    await session.commit()
    return await _send_cancellation(session, document, issuer, account)


def _still_stands(document: FiscalDocument, refusals: list[dict[str, str]]) -> None:
    """The cancellation didn't go through. Its files may still be to come."""
    document.cancel_requested_at = None
    document.cancel_refusals = refusals
    document.next_check_at = _next_check(document)


async def _send_cancellation(
    session: AsyncSession, document: FiscalDocument, issuer: FiscalIssuer, account: Account
) -> FiscalDocument:
    """Send what is saved and save the answer. Holds no lock meanwhile."""
    seen = document.cancel_requested_at
    assert seen is not None
    request = CancelRequest(
        _reference(document), document.cancel_reason or "", document.cancel_reason_code
    )
    state: DocumentState | None = None
    error: Exception | None = None
    try:
        state = await issuer.cancel(account, request)
    except Exception as exc:
        error = exc

    row = await _locked(session, document.id)
    assert row is not None
    document = row
    asked = document.cancel_requested_at
    if not _being_cancelled(document) or asked is None or _utc(asked) != _utc(seen):
        # A check settled it while this answer was on its way.
        await session.commit()
        return document
    if not await _may_write(session, document):
        await session.commit()
        return document
    if state is not None and state.status is DocumentStatus.CANCELLED:
        await _settle_both(session, document, state)
    elif isinstance(error, (Refused, MissingData, InvalidCredential, NotSupported)):
        _still_stands(document, _refused_by(error))
    else:
        if error is not None and not isinstance(error, IssuerError):
            logger.error("Cancelling %s failed", document.id, exc_info=error)
        document.next_check_at = _next_check(document)
    await session.commit()
    return await _collect(session, document, issuer, account)


async def _go_on_cancelling(
    session: AsyncSession,
    document: FiscalDocument,
    issuer: FiscalIssuer,
    account: Account,
    state: DocumentState,
) -> FiscalDocument:
    """It is due, and the issuer says it isn't cancelled. Holds the row's lock."""
    assert document.cancel_requested_at is not None
    if state.status is DocumentStatus.PROCESSING:
        document.next_check_at = _next_check(document)
        await session.commit()
        return document
    if _now() - _utc(document.cancel_requested_at) > GIVE_UP:
        _still_stands(
            document,
            [{"code": Unavailable.code, "message": "It couldn't be cancelled. It still stands."}],
        )
        await session.commit()
        return await _collect(session, document, issuer, account)
    document.next_check_at = _now() + LEASE
    await session.commit()
    return await _send_cancellation(session, document, issuer, account)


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
    only_files = document.status == "cancelled"
    over = document.status == "refused" or (only_files and not due)
    if over or being_sent or not (due or asked) or not await _may_write(session, document):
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
        if only_files:
            return await _collect(session, document, issuer, account)
        state = await issuer.consult(account, _reference(document))
    except Exception as exc:
        if isinstance(exc, IssuerError):
            logger.warning("Asking about %s failed: %s", document_id, exc.code)
        else:
            logger.exception("Asking about %s failed", document_id)
        document = await _locked(session, document_id)
        if (
            document is not None
            and was_due is not None
            and document.sent_at == seen
            and await _may_write(session, document)
        ):
            never_sent = document.status == "pending" and document.sent_at is None
            if never_sent and _waited_too_long(document):
                _refuse(document, _NEVER_SENT)
            else:
                document.next_check_at = _next_check(document)
        await session.commit()
        return document

    document = await _locked(session, document_id)
    assert document is not None
    # Held until the commit that comes before anything is sent again.
    if not await _may_write(session, document):
        await session.commit()
        return document
    if _being_cancelled(document) and state.status is not DocumentStatus.CANCELLED:
        if due:
            return await _go_on_cancelling(session, document, issuer, account, state)
        await session.commit()  # It may still be on its way.
        return document
    if state.status is not DocumentStatus.NOT_FOUND:
        await _settle_both(session, document, state)
        await session.commit()
        return await _collect(session, document, issuer, account)

    # It never arrived. Send it, unless someone did while we asked.
    if document.status not in UNSETTLED or document.sent_at != seen:
        await session.commit()
        return document
    if _waited_too_long(document):
        _refuse(document, _NEVER_SENT)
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
