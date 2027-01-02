"""Files attached to a chat message (ADR 0067): what the model reads, what the
message keeps, and what is refused before anything is sent."""
from __future__ import annotations

import base64
import uuid
from copy import deepcopy
from typing import AsyncIterator
from unittest.mock import patch

import pytest

from app.agents.models.agent import Agent
from app.agents.models.conversation import Conversation
from app.agents.providers.base import ChatChunk, LLMProvider, LLMUnavailableError
from app.agents.runtime.executor import VISION_REQUIRED, AgentExecutor
from app.agents.schemas.conversation import ChatAttachment, SendMessageRequest
from app.agents.services import chat_attachments
from app.agents.services.chat_attachments import AttachmentRefused, prepare
from tests.test_agents_executor import _FakeMCP
from tests.test_document_ai import png_bytes, scanned_pdf, text_pdf


def _file(name: str, content: bytes, media_type: str = "application/octet-stream") -> ChatAttachment:
    return ChatAttachment(name=name, media_type=media_type, data=base64.b64encode(content).decode())


class _Recorder(LLMProvider):
    name = "openai"

    def __init__(self, *, fail: Exception | None = None):
        super().__init__(api_key="x")
        self.requests: list = []
        self.fail = fail

    async def chat_stream(  # type: ignore[override]
        self, messages, *, model, tools=None, temperature=0.4, max_tokens=None
    ) -> AsyncIterator[ChatChunk]:
        self.requests.append(deepcopy(messages))
        if self.fail:
            raise self.fail
        yield ChatChunk(type="text_delta", text="Got it.")
        yield ChatChunk(type="finish", finish_reason="stop")

    async def embed(self, texts, *, model):
        return [[0.0] * 4 for _ in texts]


# --- prepare ---------------------------------------------------------------


def test_a_photo_goes_as_an_image():
    out = prepare([_file("receipt.png", png_bytes(), "image/png")])
    assert len(out.images) == 1 and out.images[0].media_type == "image/jpeg"
    assert out.meta == [{"name": "receipt.png", "kind": "image", "size": len(png_bytes())}]
    assert '<attached_image name="receipt.png" />' in out.text


def test_a_pdf_goes_as_its_text():
    pdf = text_pdf(["Mercado Exemplo 05/03/2026", "Total 123,45 BRL"] * 3)
    out = prepare([_file("nota.pdf", pdf)])
    assert out.images == []
    assert "Total 123,45 BRL" in out.text
    assert out.meta[0]["kind"] == "pdf"


def test_a_scanned_pdf_goes_as_page_images():
    out = prepare([_file("scan.pdf", scanned_pdf())])
    assert len(out.images) == 1
    assert "page(s) 1: sent as images" in out.text


def test_a_pdf_mixing_text_and_scans_keeps_both():
    import io

    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for pdf in (text_pdf(["Extrato 05/03/2026", "Saldo 1.234,56 BRL"] * 3), scanned_pdf()):
        for page in PdfReader(io.BytesIO(pdf)).pages:
            writer.add_page(page)
    buf = io.BytesIO()
    writer.write(buf)

    out = prepare([_file("mixed.pdf", buf.getvalue())])
    assert "Saldo 1.234,56 BRL" in out.text
    assert len(out.images) == 1
    assert "page(s) 2: sent as images" in out.text


def test_the_browser_id_of_a_file_is_kept_with_it():
    f = ChatAttachment(name="r.png", media_type="image/png", data=base64.b64encode(png_bytes()).decode(), id="a1")
    assert prepare([f]).meta[0]["id"] == "a1"
    assert "id" not in prepare([_file("r.png", png_bytes())]).meta[0]


def test_the_bytes_decide_what_a_file_is():
    with pytest.raises(AttachmentRefused, match="Only photos"):
        prepare([_file("evil.png", b"#!/bin/sh\necho hi", "image/png")])


def test_too_many_bytes_is_refused_as_too_large(monkeypatch):
    monkeypatch.setattr(chat_attachments, "MAX_TOTAL_BYTES", 10)
    with pytest.raises(AttachmentRefused) as exc:
        prepare([_file("receipt.png", png_bytes())])
    assert exc.value.too_large


def test_a_message_needs_text_or_a_file():
    with pytest.raises(ValueError, match="Write a message or attach a file"):
        SendMessageRequest(content="   ")
    assert SendMessageRequest(content="", attachments=[_file("r.png", png_bytes())]).content == ""
    with pytest.raises(ValueError):
        SendMessageRequest(content="hi", attachments=[_file(f"{i}.png", png_bytes()) for i in range(4)])


# --- executor --------------------------------------------------------------


async def _run(session, test_user, agent, conversation, provider, *, message, attachments=None):
    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        return [
            ev async for ev in executor.run(
                session=session, agent=agent, user_id=test_user.id,
                conversation_id=conversation.id, user_message=message, attachments=attachments,
            )
        ]


@pytest.mark.asyncio
async def test_the_model_sees_the_file_and_the_message_keeps_only_its_name(
    session, test_user, test_agent: Agent, test_conversation: Conversation,
):
    from app.agents.services import conversation_service

    provider = _Recorder()
    prepared = prepare([_file("receipt.png", png_bytes())])
    await _run(session, test_user, test_agent, test_conversation, provider,
               message="Record this", attachments=prepared)

    user_turn = [m for m in provider.requests[0] if m.role == "user"][-1]
    assert user_turn.content.startswith("Record this")
    assert "receipt.png" in user_turn.content
    assert len(user_turn.images) == 1

    stored = [m for m in await conversation_service.list_messages(session, test_conversation.id) if m.role == "user"]
    assert stored[-1].content == "Record this"
    assert stored[-1].attachments == [{"name": "receipt.png", "kind": "image", "size": len(png_bytes())}]

    # The next turn no longer has the file, only a note that it was there.
    provider2 = _Recorder()
    await _run(session, test_user, test_agent, test_conversation, provider2, message="And the total?")
    earlier = [m for m in provider2.requests[0] if m.role == "user"][0]
    assert earlier.images == []
    assert "Attached earlier, no longer available: receipt.png" in earlier.content


@pytest.mark.asyncio
async def test_a_model_that_reads_no_images_says_so(
    session, test_user, test_agent: Agent, test_conversation: Conversation,
):
    provider = _Recorder(fail=LLMUnavailableError("400: this model does not support image input", status=400))
    events = await _run(session, test_user, test_agent, test_conversation, provider,
                        message="What is this?", attachments=prepare([_file("r.png", png_bytes())]))
    errors = [e for e in events if e.type == "error"]
    assert errors and errors[0].error_code == "vision_required"
    assert errors[0].error_message == VISION_REQUIRED


# --- API -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_file_answers_before_the_stream(client, auth_headers, test_agent: Agent):
    r = await client.post(
        f"/api/agents/{test_agent.id}/chat",
        json={"content": "hi", "attachments": [{"name": "x.png", "media_type": "image/png",
                                                 "data": base64.b64encode(b"not an image").decode()}]},
        headers=auth_headers,
    )
    assert r.status_code == 422
    assert r.json()["detail"] == "Only photos (PNG, JPEG, WebP) and PDFs can be attached."


@pytest.mark.asyncio
async def test_an_empty_message_without_files_is_refused(client, auth_headers):
    r = await client.post(f"/api/agents/{uuid.uuid4()}/chat", json={"content": ""}, headers=auth_headers)
    assert r.status_code == 422


def test_a_text_page_without_digits_is_read_as_text():
    pdf = text_pdf(["Notes about the trip to the coast", "We split the dinner between friends"] * 3)
    out = prepare([_file("notes.pdf", pdf)])
    assert out.images == []
    assert "We split the dinner between friends" in out.text


def test_pdfium_is_never_entered_by_two_threads_at_once(monkeypatch):
    import threading
    import time

    from app.services import document_reader

    inside = 0
    overlap = False
    guard = threading.Lock()

    def slow_render(content, indexes):
        nonlocal inside, overlap
        with guard:
            inside += 1
            overlap = overlap or inside > 1
        time.sleep(0.05)
        with guard:
            inside -= 1
        return []

    monkeypatch.setattr(document_reader, "_render_pdf_pages", slow_render)
    threads = [threading.Thread(target=document_reader.render_pdf_pages, args=(b"", [0])) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not overlap


@pytest.mark.parametrize("in_form", [False, True], ids=["image", "image-in-form"])
def test_a_scan_with_a_selectable_header_still_goes_as_an_image(in_form):
    import io

    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    photo = io.BytesIO()
    Image.new("RGB", (300, 400), "white").save(photo, format="PNG")
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(40, 800, "Scanned by Office Scanner for the accounts team")
    image = ImageReader(io.BytesIO(photo.getvalue()))
    if in_form:
        # Some scanners wrap the page image in a Form XObject.
        pdf.beginForm("scan")
        pdf.drawImage(image, 40, 300, width=300, height=400)
        pdf.endForm()
        pdf.doForm("scan")
    else:
        pdf.drawImage(image, 40, 300, width=300, height=400)
    pdf.showPage()
    pdf.save()

    out = prepare([_file("scan.pdf", buf.getvalue())])
    assert len(out.images) == 1
    assert "Scanned by Office Scanner" in out.text
    assert "page(s) 1: sent as images" in out.text
