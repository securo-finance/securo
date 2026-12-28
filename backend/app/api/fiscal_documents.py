"""Fiscal documents issued from invoices.

Imported and mounted only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). Part of
the invoices module, so a workspace without it gets a 404 here too. Closed to
access tokens: no scope maps this prefix (ADR 0012).
"""
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile

from app.core.content_disposition import content_disposition
from app.core.database import get_async_session
from app.core.module_gate import require_module, require_module_write
from app.core.workspace_context import WorkspaceContext
from app.fiscal_documents.contract import (
    Environment,
    FieldKind,
    FiscalIssuer,
    InvalidCredential,
    MissingData,
    NotSupported,
    Unavailable,
)
from app.fiscal_documents.registry import issuers_for
from app.models.fiscal_document import FiscalDocument
from app.models.invoice_attachment import InvoiceAttachment
from app.schemas.fiscal_document import (
    AutomaticRead,
    CancelDocumentRequest,
    CheckRead,
    CheckRequest,
    ClientCheckRead,
    CredentialRead,
    CustomerTaxId,
    FiscalDocumentCounts,
    FiscalDocumentFacets,
    FiscalDocumentPage,
    FiscalDocumentRead,
    FiscalFileRead,
    FiscalSettingsRead,
    FiscalSettingsWrite,
    InvoiceNeedRead,
    InvoiceNeedWrite,
    IssueDocumentRequest,
    IssuerRead,
    IssuerSetupRead,
    IssuerSetupWrite,
    IssuingModeWrite,
    MissingFieldRead,
    OptionRead,
    OptionsRequest,
    PreviewRead,
    PreviewRequest,
    RefusalRead,
    WithheldRead,
)
from app.services import fiscal_document_service as service
from app.services import (
    fiscal_automatic_service,
    fiscal_issue_service,
    fiscal_listing_service,
    fiscal_need_service,
    invoice_service,
    payee_service,
)
from app.services.fiscal_document_service import CannotAutomate, InvalidConfig
from app.services.fiscal_issue_service import CannotCancel, CannotDo, CannotIssue, Identity
from app.services.fiscal_listing_service import CannotArchive, Filters
from app.services.module_service import ModuleId

router = APIRouter(prefix="/api/fiscal-documents", tags=["fiscal-documents"])

read_ctx = require_module(ModuleId.INVOICES)
write_ctx = require_module_write(ModuleId.INVOICES)

#: How many files an archive should have and doesn't.
FILES_MISSING_HEADER = "X-Files-Missing"

#: A certificate with its whole chain is well under this.
MAX_CREDENTIALS_BYTES = 256 * 1024


def _issuer(ctx: WorkspaceContext, key: str) -> FiscalIssuer:
    try:
        return service.issuer_of(ctx.workspace, key)
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Issuer not found") from None


def _bad_config(error: InvalidConfig) -> HTTPException:
    return HTTPException(
        status.HTTP_400_BAD_REQUEST,
        {"code": "invalid_config", "field": error.field, "message": str(error)},
    )


def _bad_credential(error: InvalidCredential) -> HTTPException:
    return HTTPException(
        status.HTTP_400_BAD_REQUEST,
        {"code": error.code, "reason": error.reason, "field": error.field, "message": str(error)},
    )


def _cannot(error: CannotDo) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT, {"code": error.code, "message": str(error)}
    )


async def _setup(
    session: AsyncSession, ctx: WorkspaceContext, issuer: FiscalIssuer
) -> IssuerSetupRead:
    saved = await service.settings_for(session, ctx.workspace.id, issuer.spec.key)
    credentials = await service.credentials_for(session, ctx.workspace.id, issuer.spec.key)
    config = saved.config if saved else {}
    filled = {row.key for row in credentials} | {k for k, v in config.items() if v != ""}
    return IssuerSetupRead(
        issuer=issuer.spec.key,
        is_active=bool(saved and saved.is_active),
        automatic=bool(saved and saved.automatic),
        environment=Environment(saved.environment) if saved else issuer.spec.first_environment,
        config=config,
        credentials=[CredentialRead.model_validate(row) for row in credentials],
        missing=[
            field.key
            for field in issuer.spec.config_fields
            if field.required and field.key not in filled
        ],
    )


@router.get("/settings", response_model=FiscalSettingsRead)
async def read_settings(
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Whether this workspace issues fiscal documents, and which by default."""
    return await service.choices(session, ctx.workspace)


@router.put("/settings", response_model=FiscalSettingsRead)
async def save_settings(
    body: FiscalSettingsWrite,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Off, nothing new is issued; what was issued stays with its invoices."""
    try:
        return await service.save_choices(
            session,
            ctx.workspace,
            enabled=body.enabled,
            service_document=body.service_document,
            product_document=body.product_document,
        )
    except InvalidConfig as exc:
        raise _bad_config(exc) from None


@router.get("/issuers", response_model=list[IssuerRead])
async def list_issuers(ctx: WorkspaceContext = Depends(read_ctx)):
    """The issuers for this workspace's jurisdiction. Contacts none of them."""
    return [
        IssuerRead.model_validate(issuer.spec)
        for issuer in issuers_for(ctx.workspace.tax_jurisdiction)
    ]


@router.get("/issuers/{key}/setup", response_model=IssuerSetupRead)
async def read_setup(
    key: str,
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    return await _setup(session, ctx, _issuer(ctx, key))


@router.put("/issuers/{key}/setup", response_model=IssuerSetupRead)
async def save_setup(
    key: str,
    body: IssuerSetupWrite,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Save the settings, complete or not, and use this issuer from now on."""
    issuer = _issuer(ctx, key)
    try:
        await service.save_settings(session, ctx.workspace, issuer, body.environment, body.config)
    except InvalidConfig as exc:
        raise _bad_config(exc) from None
    return await _setup(session, ctx, issuer)


@router.put("/issuers/{key}/mode", response_model=IssuerSetupRead)
async def save_mode(
    key: str,
    body: IssuingModeWrite,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Issue as each invoice is issued from now on, or only when asked."""
    issuer = _issuer(ctx, key)
    try:
        await service.set_automatic(
            session, ctx.workspace, issuer, body.automatic, body.environment, body.confirmed
        )
    except CannotAutomate as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": exc.code, "message": str(exc)}
        ) from None
    return await _setup(session, ctx, issuer)


@router.put(
    "/issuers/{key}/credentials",
    response_model=IssuerSetupRead,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "description": (
                            "The issuer's sealed fields by key: a certificate as a file,"
                            " the rest as text."
                        ),
                        "additionalProperties": {"type": "string"},
                    }
                }
            },
        }
    },
)
async def save_credentials(
    key: str,
    request: Request,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Check and seal what the issuer signs with. None of it is ever sent back.

    The form is read here and not declared: a declared body that doesn't fit is
    answered with its own content, and here that is a password.
    """
    issuer = _issuer(ctx, key)
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, "Content-Length is required")
    if int(length) > MAX_CREDENTIALS_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "The file is too large")
    values: dict[str, bytes | str] = {}
    async with request.form(max_files=5, max_fields=10) as form:
        for name, value in form.items():
            values[name] = await value.read() if isinstance(value, UploadFile) else value
    try:
        await service.save_credentials(session, ctx.workspace, issuer, values)
    except InvalidConfig as exc:
        raise _bad_config(exc) from None
    except InvalidCredential as exc:
        raise _bad_credential(exc) from None
    return await _setup(session, ctx, issuer)


@router.delete("/issuers/{key}/credentials", status_code=status.HTTP_204_NO_CONTENT)
async def remove_credentials(
    key: str,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    await service.remove_credentials(session, ctx.workspace, _issuer(ctx, key))


@router.post("/issuers/{key}/options", response_model=list[OptionRead])
async def find_options(
    key: str,
    body: OptionsRequest,
    ctx: WorkspaceContext = Depends(read_ctx),
):
    """Answers to a lookup field, by name or code. Saves and contacts nothing."""
    issuer = _issuer(ctx, key)
    fields = {f.key for f in issuer.spec.config_fields if f.kind is FieldKind.LOOKUP}
    if body.field not in fields:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Field not found")
    return [
        OptionRead.model_validate(option)
        for option in issuer.options(body.field, body.query, body.config)
    ]


@router.post("/issuers/{key}/check", response_model=CheckRead)
async def check_issuer(
    key: str,
    body: CheckRequest,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Contact the issuer with what is saved. Issues nothing."""
    issuer = _issuer(ctx, key)
    try:
        environment, problems = await service.check(
            session, ctx.workspace, issuer, body.environment
        )
    except InvalidConfig as exc:
        raise _bad_config(exc) from None
    except InvalidCredential as exc:
        raise _bad_credential(exc) from None
    except NotSupported as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": exc.code, "message": str(exc)}
        ) from None
    except Unavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, {"code": exc.code, "message": str(exc)}
        ) from None
    return CheckRead(
        environment=environment,
        problems=[MissingFieldRead.model_validate(item) for item in problems],
    )


# --- Documents -----------------------------------------------------------------------


async def _read(
    session: AsyncSession, documents: Sequence[FiscalDocument]
) -> list[FiscalDocumentRead]:
    files = await fiscal_listing_service.files_of(session, documents)
    return [_shown(document, files.get(document.id, [])) for document in documents]


def _shown(document: FiscalDocument, files: list[InvoiceAttachment]) -> FiscalDocumentRead:
    return FiscalDocumentRead(
        id=document.id,
        invoice_id=document.invoice_id,
        issuer=document.issuer,
        document_type=document.document_type,
        environment=Environment(document.environment),
        status=document.status,
        series=document.series,
        number=document.number,
        external_id=document.external_id,
        document_number=document.document_number,
        verification_url=document.verification_url,
        refusals=[RefusalRead(**refusal) for refusal in document.refusals],
        files=[
            FiscalFileRead(
                id=file.id,
                format=fiscal_listing_service.file_format(file),
                filename=file.filename,
            )
            for file in files
        ],
        customer_name=document.customer_name,
        currency=document.currency,
        total=document.total,
        competence_date=document.competence_date,
        created_at=document.created_at,
        requested_at=document.requested_at,
        issued_at=document.issued_at,
        cancelled_at=document.cancelled_at,
        document_name=fiscal_issue_service.document_name(document),
        can_cancel=fiscal_issue_service.can_cancel(document),
        cancel_requested_at=document.cancel_requested_at,
        cancel_reason=document.cancel_reason,
        cancel_refusals=[RefusalRead(**refusal) for refusal in document.cancel_refusals],
    )


async def _document(
    session: AsyncSession, ctx: WorkspaceContext, document_id: uuid.UUID
) -> FiscalDocument:
    document = await fiscal_issue_service.get_document(session, ctx.workspace.id, document_id)
    if document is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Fiscal document not found")
    return document


async def _filters(
    environment: Environment | None = Query(
        None, description="Left out, the one the workspace issues in now"
    ),
    start: date | None = Query(None, description="First day, by competence"),
    end: date | None = Query(None, description="Last day, by competence"),
    q: str = Query("", max_length=100, description="Client, number or key"),
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
) -> Filters:
    if environment is None:
        chosen, _ = await fiscal_listing_service.environments(session, ctx.workspace)
    else:
        chosen = environment.value
    return Filters(environment=chosen, start=start, end=end, query=q)


Group = Literal["refused", "waiting", "issued", "cancelled"]


@router.get("", response_model=FiscalDocumentPage)
async def list_documents(
    invoice_id: uuid.UUID | None = None,
    group: Group | None = Query(
        None, alias="status", description="`refused` is those still to be put right"
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    filters: Filters = Depends(_filters),
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Those that need something first. Of one invoice, every environment, newest first."""
    if invoice_id is not None:
        filters = Filters(invoice_id=invoice_id)
    rows, total = await fiscal_listing_service.list_documents(
        session, ctx.workspace.id, replace(filters, group=group), limit=limit, offset=offset
    )
    return FiscalDocumentPage(items=await _read(session, rows), total=total)


@router.get("/facets", response_model=FiscalDocumentFacets)
async def read_facets(
    filters: Filters = Depends(_filters),
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """How many the same filters list in each status, and where there are any."""
    current, having = await fiscal_listing_service.environments(session, ctx.workspace)
    found = await fiscal_listing_service.counts(session, ctx.workspace.id, filters)
    return FiscalDocumentFacets(
        environment=Environment(current),
        environments=[Environment(each) for each in having],
        counts=FiscalDocumentCounts(**found),
    )


@router.get("/archive", response_class=StreamingResponse)
async def download_archive(
    group: Group | None = Query(None, alias="status"),
    filters: Filters = Depends(_filters),
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """A zip with the files of what the same filters list."""
    try:
        made = await fiscal_listing_service.archive(
            session, ctx.workspace, replace(filters, group=group)
        )
    except CannotArchive as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "code": exc.code,
                "message": str(exc),
                "limit": fiscal_listing_service.ARCHIVE_LIMIT,
            },
        ) from None
    return StreamingResponse(
        iter(lambda: made.file.read(64 * 1024), b""),
        media_type="application/zip",
        headers={
            "Content-Disposition": content_disposition("attachment", made.filename),
            FILES_MISSING_HEADER: str(made.missing),
        },
        background=BackgroundTask(made.file.close),
    )


# --- What an invoice generates ---------------------------------------------------------


async def _need(
    session: AsyncSession, ctx: WorkspaceContext, invoice_id: uuid.UUID
) -> InvoiceNeedRead:
    invoice = await invoice_service.get_invoice(session, invoice_id, ctx.workspace.id)
    if invoice is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found")
    settings = await invoice_service.get_settings(session, ctx.workspace.id)
    need = await fiscal_need_service.of_invoice(session, invoice, settings)
    request = await fiscal_automatic_service.of_invoice(session, ctx.workspace.id, invoice.id)
    return InvoiceNeedRead(
        chosen=invoice.fiscal_document_type,
        document_type=need.document_type,
        mixed=need.mixed,
        can_change=not await fiscal_issue_service.has_real_document(session, invoice),
        automatic=AutomaticRead.model_validate(request) if request else None,
    )


@router.get("/invoices/{invoice_id}", response_model=InvoiceNeedRead)
async def read_invoice_need(
    invoice_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Which document an invoice generates, and what became of one issued by itself."""
    return await _need(session, ctx, invoice_id)


@router.put("/invoices/{invoice_id}", response_model=InvoiceNeedRead)
async def save_invoice_need(
    invoice_id: uuid.UUID,
    body: InvoiceNeedWrite,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Say it for the whole invoice, over what its products say. Issues nothing."""
    try:
        await fiscal_issue_service.choose_type(
            session, ctx.workspace, invoice_id, body.document_type
        )
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found") from None
    except InvalidConfig as exc:
        raise _bad_config(exc) from None
    except CannotIssue as exc:
        raise _cannot(exc) from None
    return await _need(session, ctx, invoice_id)


@router.get("/clients/{payee_id}", response_model=ClientCheckRead)
async def check_client(
    payee_id: uuid.UUID,
    document_type: Annotated[str | None, Query(max_length=40)] = None,
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """What a client's record says and still needs for a document. Contacts nothing."""
    payee = await payee_service.get_payee(session, payee_id, ctx.workspace.id)
    if payee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payee not found")
    missing = await fiscal_issue_service.client_missing(
        session, ctx.workspace, payee, document_type
    )
    settings = await invoice_service.get_settings(session, ctx.workspace.id)
    known = settings.fiscal_documents_enabled
    return ClientCheckRead(
        missing=[MissingFieldRead.model_validate(each) for each in missing],
        details=await fiscal_issue_service.client_details(session, payee) if known else {},
    )


def _identity(body: PreviewRequest) -> Identity:
    return Identity(body.customer_name, {each.kind: each.value for each in body.customer_tax_ids})


@router.post("/preview", response_model=PreviewRead)
async def preview_document(
    body: PreviewRequest,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """What would be issued and what is still missing. Saves and contacts nothing."""
    invoice = await invoice_service.get_invoice(session, body.invoice_id, ctx.workspace.id)
    if invoice is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found")
    try:
        found = await fiscal_issue_service.preview(
            session, ctx.workspace, invoice, body.details, body.customer, _identity(body)
        )
    except CannotIssue as exc:
        raise _cannot(exc) from None
    except InvalidCredential as exc:
        raise _bad_credential(exc) from None
    party = found.document.counterparty
    return PreviewRead(
        issuer=found.issuer,
        environment=found.environment,
        customer_name=party.name,
        customer_tax_ids=[CustomerTaxId(kind=k, value=v) for k, v in party.tax_ids.items()],
        customer_address=party.address,
        customer_saved=invoice.payee_id is not None,
        currency=found.document.currency,
        subtotal=found.document.subtotal,
        discount=found.document.discount,
        total=found.document.total,
        details=dict(found.document.details),
        customer=dict(party.details),
        applied=dict(found.applied),
        withheld=[WithheldRead.model_validate(each) for each in found.withheld],
        codes_kept_in=found.codes_kept_in,
        missing=[MissingFieldRead.model_validate(item) for item in found.missing],
    )


@router.post("", response_model=FiscalDocumentRead, status_code=status.HTTP_201_CREATED)
async def issue_document(
    body: IssueDocumentRequest,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Issue an invoice's document, or send a refused one again.

    A 201 means it was asked for, not that it was issued: `status` says which.
    """
    try:
        document = await fiscal_issue_service.issue(
            session,
            ctx.workspace,
            body.invoice_id,
            body.environment,
            body.details,
            body.customer,
            _identity(body),
        )
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found") from None
    except CannotIssue as exc:
        raise _cannot(exc) from None
    except MissingData as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "code": exc.code,
                "message": "Something is missing. Nothing was sent.",
                "fields": [{"field": f.field, "message": f.message} for f in exc.fields],
            },
        ) from None
    except InvalidCredential as exc:
        raise _bad_credential(exc) from None
    return (await _read(session, [document]))[0]


@router.get("/{document_id}", response_model=FiscalDocumentRead)
async def read_document(
    document_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(read_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """What is saved. Contacts nothing."""
    return (await _read(session, [await _document(session, ctx, document_id)]))[0]


@router.post("/{document_id}/refresh", response_model=FiscalDocumentRead)
async def refresh_document(
    document_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Ask the issuer now, instead of waiting for the job that does it."""
    document = await _document(session, ctx, document_id)
    fresh = await fiscal_issue_service.resolve(session, document.id, asked=True)
    return (await _read(session, [fresh or document]))[0]


@router.post("/{document_id}/cancel", response_model=FiscalDocumentRead)
async def cancel_document(
    document_id: uuid.UUID,
    body: CancelDocumentRequest,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    """Ask the issuer to cancel an issued document. Its invoice stays as it is.

    A 200 means it was asked for, not that it was cancelled: `status` says so,
    and `cancel_refusals` why not.
    """
    document = await _document(session, ctx, document_id)
    try:
        document = await fiscal_issue_service.cancel(
            session, ctx.workspace.id, document.id, body.reason, body.reason_code
        )
    except CannotCancel as exc:
        raise _cannot(exc) from None
    except InvalidCredential as exc:
        raise _bad_credential(exc) from None
    return (await _read(session, [document]))[0]
