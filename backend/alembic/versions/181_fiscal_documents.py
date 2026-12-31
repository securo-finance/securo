"""fiscal documents: what each workspace, product and invoice asks for, and the documents

Revision ID: 181
Revises: 180
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "181"
down_revision = "180"
branch_labels = None
depends_on = None

_ENVIRONMENTS = "environment IN ('test', 'production')"


def _id() -> sa.Column:
    return sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True)


def _workspace() -> sa.Column:
    return sa.Column(
        "workspace_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )


def _moment(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


#: Where the type of document each one generates is said.
_WITH_A_TYPE = ("products", "invoice_lines", "invoices")


def upgrade() -> None:
    op.add_column(
        "invoice_settings",
        sa.Column(
            "fiscal_documents_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    for name in ("fiscal_service_document", "fiscal_product_document"):
        op.add_column("invoice_settings", sa.Column(name, sa.String(40), nullable=True))
    for table in _WITH_A_TYPE:
        op.add_column(table, sa.Column("fiscal_document_type", sa.String(40), nullable=True))

    op.create_table(
        "fiscal_issuer_settings",
        _id(),
        _workspace(),
        sa.Column("issuer", sa.String(60), nullable=False),
        sa.Column("document_type", sa.String(40), nullable=False),
        sa.Column("environment", sa.String(12), nullable=False, server_default="test"),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("automatic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        _moment("created_at"),
        _moment("updated_at"),
        sa.UniqueConstraint("workspace_id", "issuer", name="uq_fiscal_issuer_settings_issuer"),
        sa.CheckConstraint(_ENVIRONMENTS, name="ck_fiscal_issuer_settings_environment"),
    )
    op.create_index(
        "uq_fiscal_issuer_settings_active",
        "fiscal_issuer_settings",
        ["workspace_id", "document_type"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )

    op.create_table(
        "fiscal_credentials",
        _id(),
        _workspace(),
        sa.Column("issuer", sa.String(60), nullable=False),
        sa.Column("key", sa.String(60), nullable=False),
        sa.Column("sealed", sa.Text(), nullable=False),
        sa.Column("holder", sa.String(255), nullable=True),
        sa.Column("tax_id", sa.String(60), nullable=True),
        _moment("valid_until", nullable=True),
        _moment("created_at"),
        sa.UniqueConstraint("workspace_id", "issuer", "key", name="uq_fiscal_credentials_key"),
    )

    op.create_table(
        "fiscal_number_series",
        _id(),
        _workspace(),
        sa.Column("issuer", sa.String(60), nullable=False),
        sa.Column("environment", sa.String(12), nullable=False),
        sa.Column("series", sa.String(20), nullable=False),
        sa.Column("next_number", sa.Integer(), nullable=False, server_default="1"),
        sa.UniqueConstraint(
            "workspace_id", "issuer", "environment", "series", name="uq_fiscal_number_series"
        ),
        sa.CheckConstraint("next_number > 0", name="ck_fiscal_number_series_next_number"),
        sa.CheckConstraint(_ENVIRONMENTS, name="ck_fiscal_number_series_environment"),
    )

    op.create_table(
        "fiscal_documents",
        _id(),
        _workspace(),
        sa.Column(
            "invoice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("invoices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("issuer", sa.String(60), nullable=False),
        sa.Column("document_type", sa.String(40), nullable=False),
        sa.Column("environment", sa.String(12), nullable=False),
        sa.Column("series", sa.String(20), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("locator", sa.String(255), nullable=True),
        sa.Column("external_id", sa.String(255), nullable=True),
        sa.Column("document_number", sa.String(120), nullable=True),
        sa.Column("verification_url", sa.String(500), nullable=True),
        sa.Column("refusals", sa.JSON(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("customer_name", sa.String(255), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("total", sa.Numeric(15, 2), nullable=True),
        sa.Column("competence_date", sa.Date(), nullable=True),
        _moment("created_at"),
        _moment("updated_at"),
        _moment("requested_at"),
        _moment("sent_at", nullable=True),
        _moment("next_check_at", nullable=True),
        _moment("issued_at", nullable=True),
        _moment("cancel_requested_at", nullable=True),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column("cancel_reason_code", sa.String(20), nullable=True),
        sa.Column("cancel_refusals", sa.JSON(), nullable=False),
        _moment("cancelled_at", nullable=True),
        sa.UniqueConstraint(
            "workspace_id",
            "issuer",
            "environment",
            "series",
            "number",
            name="uq_fiscal_documents_number",
        ),
        sa.UniqueConstraint("workspace_id", "request_id", name="uq_fiscal_documents_request"),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'unknown', 'issued', 'refused', 'cancelled')",
            name="ck_fiscal_documents_status",
        ),
        sa.CheckConstraint(_ENVIRONMENTS, name="ck_fiscal_documents_environment"),
        sa.CheckConstraint("number > 0", name="ck_fiscal_documents_number"),
    )
    op.create_index("ix_fiscal_documents_invoice_id", "fiscal_documents", ["invoice_id"])
    op.create_index(
        "ix_fiscal_documents_workspace_created", "fiscal_documents", ["workspace_id", "created_at"]
    )
    op.create_index(
        "ix_fiscal_documents_next_check",
        "fiscal_documents",
        ["next_check_at"],
        postgresql_where=sa.text("next_check_at IS NOT NULL"),
    )
    op.create_index(
        "uq_fiscal_documents_standing",
        "fiscal_documents",
        ["invoice_id", "document_type", "environment"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('refused', 'cancelled')"),
    )

    op.create_table(
        "fiscal_automatic_requests",
        _id(),
        _workspace(),
        sa.Column(
            "invoice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("invoices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("environment", sa.String(12), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="queued"),
        sa.Column("code", sa.String(40), nullable=True),
        sa.Column("missing", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _moment("created_at"),
        _moment("next_try_at"),
        sa.UniqueConstraint("invoice_id", name="uq_fiscal_automatic_requests_invoice"),
        sa.CheckConstraint(
            "status IN ('queued', 'blocked')", name="ck_fiscal_automatic_requests_status"
        ),
        sa.CheckConstraint(_ENVIRONMENTS, name="ck_fiscal_automatic_requests_environment"),
    )
    op.create_index(
        "ix_fiscal_automatic_requests_workspace_id", "fiscal_automatic_requests", ["workspace_id"]
    )
    op.create_index(
        "ix_fiscal_automatic_requests_queued",
        "fiscal_automatic_requests",
        ["next_try_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )


def downgrade() -> None:
    op.drop_table("fiscal_automatic_requests")
    op.drop_table("fiscal_documents")
    op.drop_table("fiscal_number_series")
    op.drop_table("fiscal_credentials")
    op.drop_table("fiscal_issuer_settings")
    for table in _WITH_A_TYPE:
        op.drop_column(table, "fiscal_document_type")
    for name in (
        "fiscal_product_document",
        "fiscal_service_document",
        "fiscal_documents_enabled",
    ):
        op.drop_column("invoice_settings", name)
