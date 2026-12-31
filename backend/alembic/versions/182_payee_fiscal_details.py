"""payees: what a fiscal document says of a client

Revision ID: 182
Revises: 181
"""

import sqlalchemy as sa

from alembic import op

revision = "182"
down_revision = "181"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payees", sa.Column("fiscal_details", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("payees", "fiscal_details")
