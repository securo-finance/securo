"""remember which trading day a holding's last price is from, and since when a
market prices a synced holding (issue #2675, ADR 0104)

Revision ID: 180
Revises: 179
"""

import sqlalchemy as sa

from alembic import op

revision = "180"
down_revision = "179"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("last_price_on", sa.Date(), nullable=True))
    op.add_column("assets", sa.Column("market_priced_since", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("assets", "market_priced_since")
    op.drop_column("assets", "last_price_on")
