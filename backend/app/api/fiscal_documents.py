"""Fiscal documents issued from invoices.

Imported and mounted only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). Part of
the invoices module, so a workspace without it gets a 404 here too. Closed to
access tokens: no scope maps this prefix (ADR 0012).
"""
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.core.database import get_async_session
from app.core.module_gate import require_module, require_module_write
from app.core.workspace_context import WorkspaceContext
from app.fiscal_documents.contract import Environment, FiscalIssuer, InvalidCredential
from app.fiscal_documents.registry import issuers_for
from app.schemas.fiscal_document import (
    CredentialRead,
    IssuerRead,
    IssuerSetupRead,
    IssuerSetupWrite,
)
from app.services import fiscal_document_service as service
from app.services.fiscal_document_service import InvalidConfig
from app.services.module_service import ModuleId

router = APIRouter(prefix="/api/fiscal-documents", tags=["fiscal-documents"])

read_ctx = require_module(ModuleId.INVOICES)
write_ctx = require_module_write(ModuleId.INVOICES)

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
        environment=Environment(saved.environment) if saved else Environment.TEST,
        config=config,
        credentials=[CredentialRead.model_validate(row) for row in credentials],
        missing=[
            field.key
            for field in issuer.spec.config_fields
            if field.required and field.key not in filled
        ],
    )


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
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": exc.code, "reason": exc.reason, "field": exc.field, "message": str(exc)},
        ) from None
    return await _setup(session, ctx, issuer)


@router.delete("/issuers/{key}/credentials", status_code=status.HTTP_204_NO_CONTENT)
async def remove_credentials(
    key: str,
    ctx: WorkspaceContext = Depends(write_ctx),
    session: AsyncSession = Depends(get_async_session),
):
    await service.remove_credentials(session, ctx.workspace, _issuer(ctx, key))
