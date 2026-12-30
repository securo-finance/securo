"""Fiscal documents issued from invoices, and what issuing them needs.

Nothing here names a country or an issuer (ADR 0109). The tables exist on every
install; with `FISCAL_DOCUMENTS_ENABLED` off nothing writes to them.
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: pending: saved with its number, not sent yet. unknown: sent, and the answer
#: was lost; only the issuer can say. The others are the issuer's words.
FISCAL_DOCUMENT_STATUSES = ("pending", "processing", "unknown", "issued", "refused", "cancelled")

_ONE_ACTIVE = text("is_active")
_STANDING = text("status NOT IN ('refused', 'cancelled')")
_WAITING = text("next_check_at IS NOT NULL")
_QUEUED = text("status = 'queued'")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FiscalIssuerSettings(Base):
    """How a workspace uses one issuer. What it signs with is in `FiscalCredential`."""

    __tablename__ = "fiscal_issuer_settings"
    __table_args__ = (
        UniqueConstraint("workspace_id", "issuer", name="uq_fiscal_issuer_settings_issuer"),
        # One issuer answers for each type of document. The settings of the
        # others stay, so going back to one asks for nothing again.
        Index(
            "uq_fiscal_issuer_settings_active",
            "workspace_id",
            "document_type",
            unique=True,
            postgresql_where=_ONE_ACTIVE,
            sqlite_where=_ONE_ACTIVE,
        ),
        CheckConstraint(
            "environment IN ('test', 'production')", name="ck_fiscal_issuer_settings_environment"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    issuer: Mapped[str] = mapped_column(String(60))
    document_type: Mapped[str] = mapped_column(String(40))
    environment: Mapped[str] = mapped_column(String(12), default="test", server_default="test")
    #: The issuer's fields that aren't sealed, by key.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    #: Ask for the document as soon as an invoice is issued, with nobody looking.
    automatic: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class FiscalCredential(Base):
    """One sealed field of an issuer: a certificate, a password or an API key.

    Sealed with a key of its own derived from SECRET_KEY, never returned, never
    in a backup. The columns in clear are what a person needs to recognize a
    certificate and to know when to replace it.
    """

    __tablename__ = "fiscal_credentials"
    __table_args__ = (
        UniqueConstraint("workspace_id", "issuer", "key", name="uq_fiscal_credentials_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    issuer: Mapped[str] = mapped_column(String(60))
    #: The `ConfigField` it answers.
    key: Mapped[str] = mapped_column(String(60))
    sealed: Mapped[str] = mapped_column(Text)
    holder: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    tax_id: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    valid_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class FiscalNumberSeries(Base):
    """The next number to use in a series, which each environment counts apart."""

    __tablename__ = "fiscal_number_series"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "issuer", "environment", "series", name="uq_fiscal_number_series"
        ),
        CheckConstraint("next_number > 0", name="ck_fiscal_number_series_next_number"),
        CheckConstraint(
            "environment IN ('test', 'production')", name="ck_fiscal_number_series_environment"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    issuer: Mapped[str] = mapped_column(String(60))
    environment: Mapped[str] = mapped_column(String(12))
    series: Mapped[str] = mapped_column(String(20))
    next_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class FiscalDocument(Base):
    """One document asked for from one invoice.

    Its status is its own: an invoice stays open, paid or void whatever happens
    here. The XML and the PDF are `fiscal` attachments of the invoice, with the
    issuer as their source and `request_id` in their external id.
    """

    __tablename__ = "fiscal_documents"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "issuer",
            "environment",
            "series",
            "number",
            name="uq_fiscal_documents_number",
        ),
        UniqueConstraint("workspace_id", "request_id", name="uq_fiscal_documents_request"),
        # What stops a second document for an invoice that has one, or has one
        # on the way. Each environment apart: a test never takes the place of
        # the real document.
        Index(
            "uq_fiscal_documents_standing",
            "invoice_id",
            "document_type",
            "environment",
            unique=True,
            postgresql_where=_STANDING,
            sqlite_where=_STANDING,
        ),
        Index("ix_fiscal_documents_workspace_created", "workspace_id", "created_at"),
        # Read every minute by the job, and nearly always empty.
        Index(
            "ix_fiscal_documents_next_check",
            "next_check_at",
            postgresql_where=_WAITING,
            sqlite_where=_WAITING,
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'unknown', 'issued', 'refused', 'cancelled')",
            name="ck_fiscal_documents_status",
        ),
        CheckConstraint(
            "environment IN ('test', 'production')", name="ck_fiscal_documents_environment"
        ),
        CheckConstraint("number > 0", name="ck_fiscal_documents_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    #: SET NULL, because a document the government holds outlives our row.
    invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="SET NULL"), nullable=True, index=True
    )
    issuer: Mapped[str] = mapped_column(String(60))
    document_type: Mapped[str] = mapped_column(String(40))
    environment: Mapped[str] = mapped_column(String(12))
    series: Mapped[str] = mapped_column(String(20))
    number: Mapped[int] = mapped_column(Integer)
    #: The same for every attempt at this document.
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), default=uuid.uuid4)
    status: Mapped[str] = mapped_column(String(12), default="pending", server_default="pending")

    #: `FiscalIssuer.locator`, saved before the request goes out.
    locator: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    #: The document's key at the issuer, and the number on its face.
    external_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    document_number: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    verification_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    #: `[{"code", "message"}]`, as the issuer said it.
    refusals: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    #: The invoice as it was when the document was asked for, and the settings
    #: used. Never a sealed field.
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: Of the payload, what a list shows and filters by.
    customer_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    total: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    competence_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
    #: When a person last asked for it: a refused one is asked for again.
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    #: The last time it may have gone out. Null while it is certain it didn't.
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When to ask the issuer about it. Null when nothing is left to find out.
    next_check_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    #: While it is still `issued`, a cancellation is on its way. Null again when
    #: the issuer turns it down, and why is in `cancel_refusals`.
    cancel_requested_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancel_reason_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    cancel_refusals: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class FiscalAutomaticRequest(Base):
    """An issued invoice whose document is asked for with nobody looking.

    Written with the invoice itself, so neither exists without the other, and
    deleted when the document is asked for. What stops it stays here as
    `blocked`, for the invoice to say what to complete. Never in a backup: a
    restored one would issue documents.
    """

    __tablename__ = "fiscal_automatic_requests"
    __table_args__ = (
        UniqueConstraint("invoice_id", name="uq_fiscal_automatic_requests_invoice"),
        Index("ix_fiscal_automatic_requests_workspace_id", "workspace_id"),
        # Read every minute by the job, and nearly always empty.
        Index(
            "ix_fiscal_automatic_requests_queued",
            "next_try_at",
            postgresql_where=_QUEUED,
            sqlite_where=_QUEUED,
        ),
        CheckConstraint(
            "status IN ('queued', 'blocked')", name="ck_fiscal_automatic_requests_status"
        ),
        CheckConstraint(
            "environment IN ('test', 'production')",
            name="ck_fiscal_automatic_requests_environment",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE")
    )
    #: Where the workspace issued when the invoice was. A change drops the row.
    environment: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(12), default="queued", server_default="queued")
    #: Why it is blocked, as `CannotIssue` and the issuer's errors name it.
    code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    #: `[{"field", "message"}]`, when something is missing.
    missing: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    next_try_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
