"""Public shared-invoice endpoints (/api/public/invoices/{token}*).

Archiving a workspace soft-deletes it from every authenticated route, so its
previously shared invoice links (JSON, logo, PDF) must stop resolving too and
answer 404 indistinguishable from an unknown token. Suspending a workspace
keeps reads and exports open (ADR 0052), so shared links stay readable until
the workspace is archived or the token is revoked.
"""
import io
import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from fastapi import HTTPException
from httpx import AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.workspace import Workspace
from app.services import invoice_service


def _png_bytes(colour: tuple[int, int, int] = (20, 90, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), colour).save(buf, format="PNG")
    return buf.getvalue()


async def _create_business_workspace(client: AsyncClient, auth_headers: dict, name: str) -> dict:
    resp = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": name, "kind": "business", "self_membership": True},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _setup_shared_invoice(
    client: AsyncClient, ws_headers: dict, *, with_logo: bool = True
) -> tuple[dict, str]:
    if with_logo:
        logo_resp = await client.post(
            "/api/invoices/settings/logo",
            headers=ws_headers,
            files={"file": ("logo.png", _png_bytes(), "image/png")},
        )
        assert logo_resp.status_code == 200, logo_resp.text

    inv_resp = await client.post(
        "/api/invoices",
        headers=ws_headers,
        json={
            "total": "1500.00",
            "due_date": str(app_today() + timedelta(days=10)),
            "lines": [
                {"description": "Advisory", "quantity": "5", "unit_price": "300.00"}
            ],
        },
    )
    assert inv_resp.status_code == 201, inv_resp.text
    invoice = inv_resp.json()

    share_resp = await client.post(
        f"/api/invoices/{invoice['id']}/share",
        headers=ws_headers,
    )
    assert share_resp.status_code == 201, share_resp.text
    return invoice, share_resp.json()["token"]


@pytest_asyncio.fixture
async def business_ws(client: AsyncClient, auth_headers: dict) -> dict:
    return await _create_business_workspace(client, auth_headers, "Consultoria Public")


@pytest_asyncio.fixture
async def biz_headers(auth_headers: dict, business_ws: dict) -> dict:
    return {**auth_headers, "X-Workspace-Id": business_ws["id"]}


@pytest.mark.asyncio
async def test_active_workspace_serves_public_invoice_json_logo_and_pdf(
    client: AsyncClient, biz_headers: dict
):
    _, token = await _setup_shared_invoice(client, biz_headers, with_logo=True)

    doc_resp = await client.get(f"/api/public/invoices/{token}")
    assert doc_resp.status_code == 200, doc_resp.text
    body = doc_resp.json()
    assert body["logo_url"] == f"/api/public/invoices/{token}/logo"
    assert "logo_id" not in body

    logo_resp = await client.get(f"/api/public/invoices/{token}/logo")
    assert logo_resp.status_code == 200
    assert logo_resp.headers["content-type"] == "image/png"
    assert len(logo_resp.content) > 0

    pdf_resp = await client.get(f"/api/public/invoices/{token}/pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert pdf_resp.content.startswith(b"%PDF-")


@pytest.mark.asyncio
async def test_archiving_workspace_returns_404_on_public_invoice_json_logo_and_pdf(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    business_ws: dict,
    biz_headers: dict,
):
    _, archived_token = await _setup_shared_invoice(client, biz_headers, with_logo=True)

    # A second active workspace's shared invoice must stay unaffected.
    other_ws = await _create_business_workspace(client, auth_headers, "Still Active")
    other_headers = {**auth_headers, "X-Workspace-Id": other_ws["id"]}
    _, active_token = await _setup_shared_invoice(client, other_headers, with_logo=True)

    # Baseline: all three public endpoints serve the active workspace's invoice.
    for suffix in ("", "/logo", "/pdf"):
        resp = await client.get(f"/api/public/invoices/{archived_token}{suffix}")
        assert resp.status_code == 200, (suffix, resp.text)

    # Archive the workspace through the API.
    arch_resp = await client.post(
        f"/api/workspaces/{business_ws['id']}/archive",
        headers=auth_headers,
    )
    assert arch_resp.status_code == 200, arch_resp.text
    assert arch_resp.json()["is_archived"] is True

    # Every public endpoint for the archived workspace now answers 404,
    # indistinguishable from an unknown token.
    unknown_detail = (await client.get("/api/public/invoices/nonexistent-token")).json()
    for suffix in ("", "/logo", "/pdf"):
        resp = await client.get(f"/api/public/invoices/{archived_token}{suffix}")
        assert resp.status_code == 404, (suffix, resp.text)
        assert resp.json() == unknown_detail

    # Service-level lookup also refuses archived workspaces.
    assert await invoice_service.get_invoice_by_share_token(session, archived_token) is None

    # The sibling active workspace's shared invoice still serves cleanly.
    for suffix in ("", "/logo", "/pdf"):
        resp = await client.get(f"/api/public/invoices/{active_token}{suffix}")
        assert resp.status_code == 200, (suffix, resp.text)


@pytest.mark.asyncio
async def test_suspended_workspace_keeps_public_invoice_readable_until_archived(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    business_ws: dict,
    biz_headers: dict,
):
    """ADR 0052: suspending a workspace pauses writes while reads and exports
    keep working; archiving later takes the shared links down."""
    _, token = await _setup_shared_invoice(client, biz_headers, with_logo=True)

    ws = await session.get(Workspace, uuid.UUID(business_ws["id"]))
    assert ws is not None
    ws.status = "suspended"
    await session.commit()

    for suffix in ("", "/logo", "/pdf"):
        resp = await client.get(f"/api/public/invoices/{token}{suffix}")
        assert resp.status_code == 200, (suffix, resp.text)

    # Archiving the suspended workspace (explicitly allowed by ADR 0052) hides its links.
    arch_resp = await client.post(
        f"/api/workspaces/{business_ws['id']}/archive",
        headers=auth_headers,
    )
    assert arch_resp.status_code == 200, arch_resp.text

    for suffix in ("", "/logo", "/pdf"):
        resp = await client.get(f"/api/public/invoices/{token}{suffix}")
        assert resp.status_code == 404, (suffix, resp.text)


@pytest.mark.asyncio
async def test_resolve_guards_archived_workspace_even_if_lookup_returns_invoice(
    client: AsyncClient,
    session: AsyncSession,
    business_ws: dict,
    biz_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """Defense in depth: `_resolve` itself refuses archived workspaces with 404."""
    from app.api.public_invoices import _resolve

    invoice_dict, token = await _setup_shared_invoice(client, biz_headers, with_logo=False)
    invoice = await invoice_service.get_invoice_by_share_token(session, token)
    assert invoice is not None
    assert str(invoice.id) == invoice_dict["id"]

    ws = await session.get(Workspace, uuid.UUID(business_ws["id"]))
    assert ws is not None
    ws.is_archived = True
    await session.commit()

    async def _return_invoice(_session: AsyncSession, _token: str):
        return invoice

    monkeypatch.setattr(invoice_service, "get_invoice_by_share_token", _return_invoice)
    with pytest.raises(HTTPException) as exc:
        await _resolve(session, token)
    assert exc.value.status_code == 404
    assert exc.value.detail == "Not found"
