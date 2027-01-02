"""Files attached to a chat message (ADR 0067).

A photo goes to the model as an image. A PDF goes as its text, page by page;
a scanned one, with no text to read, goes as images of its first pages. The
agent then reads the file like the person would, and anything it drafts from
it (a receipt's transaction, say) goes through the `propose_*` tools, which
the person confirms. Nothing is stored: the files live in memory for the one
request, and the message keeps only their names, kinds and sizes.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any

from app.agents.providers.base import ImagePart

MAX_FILES = 3
# The proxy in front of the API takes 15 MB per request; base64 makes 10 MB
# of files about 13.4 MB on the wire.
MAX_TOTAL_BYTES = 10 * 1024 * 1024
# Enough for a few pages of statement; past it the model gets the start and a
# note that the rest was cut.
MAX_PDF_CHARS = 30_000
# A scanned PDF is rendered page by page; more would only cost tokens.
MAX_SCANNED_PAGES = 4
# Below this many non-space characters a page is taken to be a scan.
MIN_TEXT_CHARS = 20


class AttachmentRefused(ValueError):
    """A file refused before anything is sent: the message says why."""

    def __init__(self, message: str, *, too_large: bool = False):
        super().__init__(message)
        self.too_large = too_large


@dataclass
class PreparedAttachments:
    images: list[ImagePart] = field(default_factory=list)
    # Text appended to the person's message for the model only.
    text: str = ""
    # What the message keeps: name, kind ("image" | "pdf") and size.
    meta: list[dict[str, Any]] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.meta


def _has_text(page: str) -> bool:
    """A page with text the model can read. Looser than document reading's
    test, which also wants digits (a statement): any page here may matter."""
    return len("".join((page or "").split())) >= MIN_TEXT_CHARS


def _decode(data: str) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AttachmentRefused("An attached file could not be read.") from exc


def prepare(files: list[Any]) -> PreparedAttachments:
    """Turn the request's files into what the model reads.

    `files` are `ChatAttachment` objects (name, media_type, data).
    """
    from app.services.document_reader import (
        ReaderError,
        normalize_image,
        pdf_pages_with_images,
        pdf_text_pages,
        render_pdf_pages,
        sniff,
    )

    out = PreparedAttachments()
    if not files:
        return out
    if len(files) > MAX_FILES:
        raise AttachmentRefused("Attach up to 3 files at a time.")

    decoded = [(f.name.strip()[:200] or "file", _decode(f.data), f.id) for f in files]
    if sum(len(b) for _, b, _ in decoded) > MAX_TOTAL_BYTES:
        raise AttachmentRefused("The attached files are too large. Keep them under 10 MB together.", too_large=True)

    blocks: list[str] = []
    for name, content, client_id in decoded:
        # The bytes decide what a file is, not the name or the type the
        # browser claimed.
        kind = sniff(content)
        if kind is None:
            raise AttachmentRefused("Only photos (PNG, JPEG, WebP) and PDFs can be attached.")
        try:
            if kind == "pdf":
                # Page by page: a statement can mix pages with text and scanned
                # ones, and each is read the way it can be.
                pages = pdf_text_pages(content)
                with_images = pdf_pages_with_images(content)
                parts: list[str] = []
                scanned: list[int] = []
                for i, page in enumerate(pages):
                    # A page that draws an image is sent as one, with whatever
                    # text it has too (a scan with a selectable header); a
                    # page with text and no image goes as text; a page with
                    # neither (drawn shapes) goes as an image.
                    if _has_text(page):
                        parts.append(f"--- page {i + 1} ---\n{page.strip()}")
                    if i in with_images or not _has_text(page):
                        scanned.append(i)
                shown = scanned[:MAX_SCANNED_PAGES]
                if shown:
                    out.images.extend(render_pdf_pages(content, shown))
                    numbers = ", ".join(str(i + 1) for i in shown)
                    left = len(scanned) - len(shown)
                    more = f"; {left} more scanned page(s) not sent" if left else ""
                    parts.append(f"--- page(s) {numbers}: sent as images{more} ---")
                text = "\n\n".join(parts)
                if len(text) > MAX_PDF_CHARS:
                    text = text[:MAX_PDF_CHARS] + "\n[the rest of the document was cut]"
                blocks.append(f'<attached_document name="{name}" pages="{len(pages)}">\n{text}\n</attached_document>')
            else:
                out.images.append(normalize_image(content))
                blocks.append(f'<attached_image name="{name}" />')
        except ReaderError as exc:
            raise AttachmentRefused(
                "A PDF is password protected." if exc.code == "encrypted_pdf" else "An attached file could not be read."
            ) from exc
        meta: dict[str, Any] = {"name": name, "kind": "pdf" if kind == "pdf" else "image", "size": len(content)}
        if client_id:
            meta["id"] = client_id
        out.meta.append(meta)

    out.text = (
        "\n\n[The person attached these files. Read them to answer. If one is a "
        "receipt or an invoice, offer to record it with the propose tools; if it "
        "is a bank statement with many lines, suggest importing it from the "
        "Import page instead of proposing each line.]\n" + "\n".join(blocks)
    )
    return out


def history_note(meta: list[dict[str, Any]] | None) -> str:
    """How an earlier message's files read in the history the model sees:
    the files themselves are gone, so the model knows they were there."""
    if not meta:
        return ""
    names = ", ".join(str(m.get("name")) for m in meta)
    return f"\n\n[Attached earlier, no longer available: {names}]"
