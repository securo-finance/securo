"""invoice_deductions: the fiscal document a deduction came from

Revision ID: 183
Revises: 182
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "183"
down_revision = "182"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "invoice_deductions",
        sa.Column("fiscal_document_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "invoice_deductions_fiscal_document_id_fkey",
        "invoice_deductions",
        "fiscal_documents",
        ["fiscal_document_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_invoice_deductions_fiscal_document_id", "invoice_deductions", ["fiscal_document_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_invoice_deductions_fiscal_document_id", table_name="invoice_deductions")
    op.drop_constraint(
        "invoice_deductions_fiscal_document_id_fkey", "invoice_deductions", type_="foreignkey"
    )
    op.drop_column("invoice_deductions", "fiscal_document_id")
