"""asset transaction unit value

Revision ID: 172
Revises: 171
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "172"
down_revision: Union[str, None] = "171"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "asset_transactions",
        sa.Column("unit_value", sa.Numeric(precision=28, scale=12), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("asset_transactions", "unit_value")
