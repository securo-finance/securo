"""Whether an invoice needs a fiscal document, and which. The one place that says.

The button, the issue that runs by itself, the preview and the list of invoices
with no document all come here (ADR 0109). It knows no country and no issuer,
and imports none, so the ledger may call it with FISCAL_DOCUMENTS_ENABLED off.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import ColumnElement, String, case, exists, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.fiscal_document import FiscalAutomaticRequest, FiscalIssuerSettings
from app.models.invoice import Invoice, InvoiceLine, InvoiceSettings
from app.models.product import Product

#: Said in place of a document type: this one generates no document.
NONE = "none"


@dataclass(frozen=True)
class Need:
    #: Null when none is needed, or when the lines ask for different ones.
    document_type: str | None
    #: Parts of it go in different documents, or in none. One document for the
    #: total would be wrong, so nothing is issued until it is split.
    mixed: bool = False


def _default(settings: InvoiceSettings, kind: str | None) -> str:
    chosen = (
        settings.fiscal_product_document if kind == "product" else settings.fiscal_service_document
    )
    return chosen or NONE


async def _line_types(
    session: AsyncSession, invoice: Invoice, settings: InvoiceSettings
) -> list[str]:
    """What each line generates. One typed by hand is a service."""
    ids = {
        line.product_id
        for line in invoice.lines
        if line.product_id and line.fiscal_document_type is None
    }
    kinds = {}
    if ids:
        rows = await session.execute(
            select(Product.id, Product.kind).where(
                Product.id.in_(ids), Product.workspace_id == invoice.workspace_id
            )
        )
        kinds = {product_id: kind for product_id, kind in rows}
    return [
        line.fiscal_document_type or _default(settings, kinds.get(line.product_id))
        for line in invoice.lines
    ]


async def of_invoice(session: AsyncSession, invoice: Invoice, settings: InvoiceSettings) -> Need:
    """The invoice's `lines` must be loaded."""
    if invoice.fiscal_document_type == NONE:
        return Need(None)
    types = set(await _line_types(session, invoice, settings))
    if len(types) > 1:
        return Need(None, mixed=True)
    said = invoice.fiscal_document_type or (
        types.pop() if types else _default(settings, "service")
    )
    return Need(None if said == NONE else said)


def needs_document(settings: InvoiceSettings) -> ColumnElement[bool]:
    """`of_invoice`, in SQL. A mixed one counts: it still waits for the person."""

    def text(value: str) -> ColumnElement[str]:
        return literal(value, String(40))

    line_type = case(
        (InvoiceLine.fiscal_document_type.is_not(None), InvoiceLine.fiscal_document_type),
        (Product.kind == "product", text(_default(settings, "product"))),
        else_=text(_default(settings, "service")),
    )
    lines = select(InvoiceLine.id).where(InvoiceLine.invoice_id == Invoice.id)
    asking = lines.outerjoin(Product, Product.id == InvoiceLine.product_id).where(
        line_type != text(NONE)
    )
    return case(
        (Invoice.fiscal_document_type.is_not(None), Invoice.fiscal_document_type != text(NONE)),
        (exists(lines.correlate(Invoice)), exists(asking.correlate(Invoice))),
        else_=text(_default(settings, "service")) != text(NONE),
    )


async def on_issue(session: AsyncSession, invoice: Invoice, settings: InvoiceSettings) -> None:
    """An invoice of ours was just issued, in this same transaction.

    What it generates is written down, so changing a product or a default later
    leaves it alone. Where its document is issued by itself, that is queued:
    the invoice waits for nobody, and is never stopped by it.
    """
    if (
        not get_settings().fiscal_documents_enabled
        or not settings.fiscal_documents_enabled
        or invoice.origin != "local"
        or invoice.direction != "receivable"
        or invoice.document_type != "invoice"
    ):
        return
    for line, line_type in zip(
        invoice.lines, await _line_types(session, invoice, settings), strict=True
    ):
        line.fiscal_document_type = line_type
    if not invoice.lines and invoice.fiscal_document_type is None:
        invoice.fiscal_document_type = _default(settings, "service")

    need = await of_invoice(session, invoice, settings)
    if need.document_type is None:
        return
    environment = await session.scalar(
        select(FiscalIssuerSettings.environment).where(
            FiscalIssuerSettings.workspace_id == invoice.workspace_id,
            FiscalIssuerSettings.document_type == need.document_type,
            FiscalIssuerSettings.is_active.is_(True),
            FiscalIssuerSettings.automatic.is_(True),
        )
    )
    if environment is not None:
        session.add(
            FiscalAutomaticRequest(
                workspace_id=invoice.workspace_id, invoice_id=invoice.id, environment=environment
            )
        )
