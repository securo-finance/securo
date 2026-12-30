"""Finding fiscal documents again: a list, its counts, an archive of its files.

Imported only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). A list is of one
environment: documents issued as a test never sit among the real ones.
"""
from __future__ import annotations

import asyncio
import re
import tempfile
import unicodedata
import uuid
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import IO, Any

from sqlalchemy import ColumnElement, and_, case, exists, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.fiscal_documents.contract import FileFormat
from app.models.fiscal_document import FiscalDocument
from app.models.invoice import Invoice, InvoiceSettings
from app.models.invoice_attachment import InvoiceAttachment
from app.models.workspace import Workspace
from app.services import (
    fiscal_document_service,
    fiscal_need_service,
    invoice_attachment_service,
    invoice_service,
)
from app.services.accountant_export_service import workspace_slug
from app.services.fiscal_issue_service import OVER, UNSETTLED, document_name
from app.services.search_service import SearchHit

#: What a person looks for, and the statuses each one is. Of the refused, only
#: those still to be put right (`_to_put_right`): the rest are history.
GROUPS: dict[str, tuple[str, ...]] = {
    "refused": ("refused",),
    "waiting": UNSETTLED,
    "issued": ("issued",),
    "cancelled": ("cancelled",),
}
#: Only these ever have files.
_FILED = ("issued", "cancelled")

#: Documents in one archive. Past it, a shorter period.
ARCHIVE_LIMIT = 2000
#: A number as it is on a document. Longer digits are the document's key.
_NUMBER_DIGITS = 9


class CannotArchive(Exception):
    """`code` is stable, for the API."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Filters:
    #: Left out, every environment: what one invoice shows.
    environment: str | None = None
    invoice_id: uuid.UUID | None = None
    #: By competence, which is the month an accountant closes.
    start: date | None = None
    end: date | None = None
    group: str | None = None
    query: str = ""


@dataclass(frozen=True)
class Archive:
    file: IO[bytes]
    filename: str
    #: Files that should be in it and aren't: not collected yet, or lost.
    missing: int


async def active_environment(session: AsyncSession, workspace: Workspace) -> str | None:
    """Where the workspace issues now. None when nothing is set up."""
    found = await fiscal_document_service.active_settings(session, workspace)
    return found[1].environment if found else None


@dataclass(frozen=True)
class Scope:
    """What tells which invoices of a workspace still lack a document."""

    environment: str
    settings: InvoiceSettings


async def scope(session: AsyncSession, workspace: Workspace) -> Scope | None:
    """None while the workspace issues none."""
    settings = await invoice_service.get_settings(session, workspace.id)
    if not settings.fiscal_documents_enabled:
        return None
    environment = await active_environment(session, workspace)
    return Scope(environment, settings) if environment else None


async def environments(session: AsyncSession, workspace: Workspace) -> tuple[str, list[str]]:
    """The one to show, and those with any document, the real ones first."""
    rows = await session.scalars(
        select(FiscalDocument.environment)
        .where(FiscalDocument.workspace_id == workspace.id)
        .distinct()
    )
    having = sorted(rows)
    active = await active_environment(session, workspace)
    return active or (having[0] if having else "test"), having


def _bare(char: str) -> str:
    return unicodedata.normalize("NFD", char)[0].lower()


#: Each plain letter and all the ways it is written: "a" to "aAáÁàÀ...".
_WRITTEN = {
    letter: "".join(char for char in map(chr, range(0x41, 0x180)) if _bare(char) == letter)
    for letter in "abcdefghijklmnopqrstuvwxyz"
}


def _named_like(typed: str) -> str:
    """A pattern for a name with this in it, whatever its accents and capitals.

    A pattern and not `unaccent`, an extension a database may not have.
    """
    parts = []
    for char in unicodedata.normalize("NFC", typed):
        if written := _WRITTEN.get(_bare(char)):
            parts.append(f"[{written}]")
        else:
            parts.append(char if char.isalnum() else f"\\{char}")
    return "".join(parts)


def _digits(query: str) -> str:
    """The number or key typed, however it was spaced. Empty when it isn't one."""
    joined = re.sub(r"[\s.\-/]", "", query)
    return joined if joined.isascii() and joined.isdigit() else ""


def _matches(query: str) -> ColumnElement[bool]:
    named = FiscalDocument.customer_name.regexp_match(_named_like(query))
    digits = _digits(query)
    if not digits:
        return named
    if len(digits) > _NUMBER_DIGITS:
        return or_(named, FiscalDocument.external_id.contains(digits))
    return or_(named, FiscalDocument.document_number.startswith(digits))


def _to_put_right() -> ColumnElement[bool]:
    """Refused, for an invoice that still stands, and not tried again since."""
    later = aliased(FiscalDocument)
    return and_(
        FiscalDocument.status == "refused",
        exists().where(Invoice.id == FiscalDocument.invoice_id, Invoice.status != "void"),
        not_(
            exists().where(
                later.invoice_id == FiscalDocument.invoice_id,
                later.environment == FiscalDocument.environment,
                later.requested_at > FiscalDocument.requested_at,
            )
        ),
    )


def _in_group(group: str) -> ColumnElement[bool]:
    if group == "refused":
        return _to_put_right()
    return FiscalDocument.status.in_(GROUPS[group])


def _where(workspace_id: uuid.UUID, filters: Filters) -> list[ColumnElement[bool]]:
    where = [FiscalDocument.workspace_id == workspace_id]
    if filters.environment is not None:
        where.append(FiscalDocument.environment == filters.environment)
    if filters.invoice_id is not None:
        where.append(FiscalDocument.invoice_id == filters.invoice_id)
    if filters.start is not None:
        where.append(FiscalDocument.competence_date >= filters.start)
    if filters.end is not None:
        where.append(FiscalDocument.competence_date <= filters.end)
    if filters.group is not None:
        where.append(_in_group(filters.group))
    if query := filters.query.strip():
        where.append(_matches(query))
    return where


def _order(filters: Filters) -> list[ColumnElement[Any]]:
    """The very number asked for, then what waits for the person, then the newest."""
    if filters.invoice_id is not None:
        return [FiscalDocument.created_at.desc(), FiscalDocument.id.asc()]
    needs_action = case(
        (_to_put_right(), 0), (FiscalDocument.status.in_(UNSETTLED), 1), else_=2
    )
    order: list[ColumnElement[Any]] = [
        needs_action,
        func.coalesce(FiscalDocument.issued_at, FiscalDocument.requested_at).desc(),
        FiscalDocument.id.asc(),
    ]
    if digits := _digits(filters.query):
        order.insert(0, case((FiscalDocument.document_number == digits, 0), else_=1))
    return order


async def list_documents(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    filters: Filters = Filters(),
    *,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[FiscalDocument], int]:
    """A page of them and how many there are."""
    where = _where(workspace_id, filters)
    rows = await session.scalars(
        select(FiscalDocument)
        .where(*where)
        .order_by(*_order(filters))
        .limit(limit)
        .offset(offset)
    )
    total = await session.scalar(select(func.count(FiscalDocument.id)).where(*where))
    return list(rows), total or 0


async def search_hits(
    session: AsyncSession, workspace: Workspace, query: str, limit: int
) -> list[dict[str, Any]]:
    """What the search over everything shows of them. Nothing while they are off."""
    if not (await invoice_service.get_settings(session, workspace.id)).fiscal_documents_enabled:
        return []
    environment, _ = await environments(session, workspace)
    documents, _ = await list_documents(
        session, workspace.id, Filters(environment=environment, query=query), limit=limit
    )
    return [
        SearchHit(
            type="fiscal_document",
            id=str(document.id),
            label=document.document_number or "",
            subtitle=document.customer_name,
            amount=document.total,
            currency=document.currency,
            date=(document.competence_date.isoformat() if document.competence_date else None),
            meta={
                "invoice_id": str(document.invoice_id) if document.invoice_id else None,
                "status": document.status,
                "environment": document.environment,
                "document_name": document_name(document),
            },
        ).to_dict()
        for document in documents
    ]


async def counts(
    session: AsyncSession, workspace_id: uuid.UUID, filters: Filters
) -> dict[str, int]:
    """How many each group would list."""
    groups = [func.count(case((_in_group(group), FiscalDocument.id))) for group in GROUPS]
    row = (
        await session.execute(
            select(func.count(FiscalDocument.id), *groups).where(*_where(workspace_id, filters))
        )
    ).one()
    return dict(zip(("all", *GROUPS), row, strict=True))


async def files_of(
    session: AsyncSession, documents: Sequence[FiscalDocument]
) -> dict[uuid.UUID, list[InvoiceAttachment]]:
    """The files each document has, by its id."""
    if not documents:
        return {}
    # Anyone who writes here can attach a file and call it fiscal: only what the
    # issuer's own files are called makes it one of the document's.
    by_name = {
        (document.issuer, f"{document.request_id}:{each}"): document.id
        for document in documents
        for each in FileFormat
    }
    rows = await session.scalars(
        select(InvoiceAttachment)
        .where(
            InvoiceAttachment.invoice_id.in_({each.invoice_id for each in documents}),
            InvoiceAttachment.workspace_id.in_({each.workspace_id for each in documents}),
            InvoiceAttachment.kind == "fiscal",
        )
        .order_by(InvoiceAttachment.external_id)
    )
    found: dict[uuid.UUID, list[InvoiceAttachment]] = {}
    for row in rows:
        document_id = by_name.get((row.source or "", row.external_id or ""))
        if document_id is not None:
            found.setdefault(document_id, []).append(row)
    return found


def file_format(file: InvoiceAttachment) -> FileFormat:
    """Of one that `files_of` found."""
    return FileFormat((file.external_id or "").rpartition(":")[2])


# --- The archive ----------------------------------------------------------------------


def _readable(text: str) -> str:
    """Fit for a file name on any system, with its accents."""
    kept = "".join(
        " " if char in '\\/:*?"<>|' or unicodedata.category(char).startswith("C") else char
        for char in unicodedata.normalize("NFC", text)
    )
    return " ".join(kept.split())[:80].strip(" .")


def _names(documents: Iterable[FiscalDocument]) -> dict[uuid.UUID, str]:
    """What each one's files are called: its date, its number, its client."""
    names: dict[uuid.UUID, str] = {}
    taken: set[str] = set()
    for document in documents:
        parts = (
            document.competence_date.isoformat() if document.competence_date else "",
            document.document_number or f"{document.series}-{document.number}",
            document.customer_name or "",
        )
        name = base = " - ".join(filter(None, map(_readable, parts)))
        copy = 1
        while name.casefold() in taken:
            copy += 1
            name = f"{base} ({copy})"
        taken.add(name.casefold())
        names[document.id] = name
    return names


#: The cancellation's folder, in the workspace's language where it has a
#: word of its own. "XML" and "PDF" read the same everywhere.
_CANCELLATION_FOLDER = {"pt": "CANCELAMENTO"}


def _folder(workspace: Workspace, kind: FileFormat) -> str:
    if kind is FileFormat.CANCELLATION:
        language = (workspace.locale or "").replace("_", "-").split("-")[0].lower()
        return _CANCELLATION_FOLDER.get(language, "CANCELLATION")
    return kind.upper()


def _archive_name(workspace: Workspace, filters: Filters) -> str:
    parts = [workspace_slug(workspace.name), "fiscal-documents"]
    if filters.environment == "test":
        parts.append("test")
    if filters.start or filters.end:
        parts.append(
            "_".join(day.isoformat() if day else "" for day in (filters.start, filters.end))
        )
    return "-".join(parts) + ".zip"


async def archive(session: AsyncSession, workspace: Workspace, filters: Filters) -> Archive:
    """The files of everything the list shows, by kind, under names people read.

    Raises `CannotArchive`. The caller closes the file.
    """
    where = [*_where(workspace.id, filters), FiscalDocument.status.in_(_FILED)]
    documents = list(
        await session.scalars(
            select(FiscalDocument)
            .where(*where)
            .order_by(FiscalDocument.competence_date, FiscalDocument.number, FiscalDocument.id)
            .limit(ARCHIVE_LIMIT + 1)
        )
    )
    if len(documents) > ARCHIVE_LIMIT:
        raise CannotArchive("too_many", "Too many documents for one file. Choose a shorter period.")
    files = await files_of(session, documents)
    if not files:
        raise CannotArchive("nothing_to_download", "None of these documents has a file")
    names = _names(documents)
    missing = sum(1 for document in documents if document.id not in files)

    held = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as packed:
            for document in documents:
                for file in files.get(document.id, ()):
                    try:
                        content = await invoice_attachment_service.read_bytes(session, file)
                    except FileNotFoundError:
                        missing += 1
                        continue
                    kind = file_format(file)
                    path = f"{_folder(workspace, kind)}/{names[document.id]}.{kind.extension}"
                    await asyncio.to_thread(packed.writestr, path, content)
    except BaseException:
        held.close()
        raise
    held.seek(0)
    return Archive(held, _archive_name(workspace, filters), missing)


# --- For the invoices -----------------------------------------------------------------


def lacks_document(scope: Scope) -> ColumnElement[bool]:
    """An invoice that needs a document there and has none that stands."""
    return and_(
        _needs_one(scope),
        ~exists().where(
            FiscalDocument.invoice_id == Invoice.id,
            FiscalDocument.environment == scope.environment,
            FiscalDocument.status.not_in(OVER),
        ),
    )


def _needs_one(scope: Scope) -> ColumnElement[bool]:
    """`fiscal_issue_service.check_invoice`, in SQL, and what the invoice generates."""
    return and_(
        Invoice.direction == "receivable",
        Invoice.document_type == "invoice",
        Invoice.status.not_in(("draft", "void")),
        fiscal_need_service.needs_document(scope.settings),
    )


async def statuses_of(
    session: AsyncSession, invoice_ids: Sequence[uuid.UUID], scope: Scope
) -> dict[uuid.UUID, str]:
    """What each invoice's document came to, or `missing` where one is needed."""
    if not invoice_ids:
        return {}
    needing = await session.scalars(
        select(Invoice.id).where(Invoice.id.in_(invoice_ids), _needs_one(scope))
    )
    found = {invoice_id: "missing" for invoice_id in needing}
    rows = await session.execute(
        select(FiscalDocument.invoice_id, FiscalDocument.status)
        .where(
            FiscalDocument.invoice_id.in_(invoice_ids),
            FiscalDocument.environment == scope.environment,
        )
        # The last one written wins: the one that stands, then the newest.
        .order_by(
            case((FiscalDocument.status.in_(OVER), 0), else_=1), FiscalDocument.requested_at
        )
    )
    found.update({invoice_id: status for invoice_id, status in rows if invoice_id is not None})
    return found
