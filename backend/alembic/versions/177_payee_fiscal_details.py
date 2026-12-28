"""payees: what a fiscal document says of a client

Revision ID: 177
Revises: 176
"""

import sqlalchemy as sa

from alembic import op

revision = "177"
down_revision = "176"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payees", sa.Column("fiscal_details", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("payees", "fiscal_details")
