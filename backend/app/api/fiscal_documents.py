"""Fiscal documents issued from invoices.

Imported and mounted only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). Part of
the invoices module, so a workspace without it gets a 404 here too. Closed to
access tokens: no scope maps this prefix (ADR 0012).
"""
from fastapi import APIRouter, Depends

from app.core.module_gate import require_module
from app.core.workspace_context import WorkspaceContext
from app.fiscal_documents.registry import issuers_for
from app.schemas.fiscal_document import IssuerRead
from app.services.module_service import ModuleId

router = APIRouter(prefix="/api/fiscal-documents", tags=["fiscal-documents"])

read_ctx = require_module(ModuleId.INVOICES)


@router.get("/issuers", response_model=list[IssuerRead])
async def list_issuers(ctx: WorkspaceContext = Depends(read_ctx)):
    """The issuers for this workspace's jurisdiction. Contacts none of them."""
    return [
        IssuerRead.model_validate(issuer.spec)
        for issuer in issuers_for(ctx.workspace.tax_jurisdiction)
    ]
