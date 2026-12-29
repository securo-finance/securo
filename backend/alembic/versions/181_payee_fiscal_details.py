"""payees: what a fiscal document says of a client

Revision ID: 181
Revises: 180
"""

import sqlalchemy as sa

from alembic import op

revision = "181"
down_revision = "180"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payees", sa.Column("fiscal_details", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("payees", "fiscal_details")
