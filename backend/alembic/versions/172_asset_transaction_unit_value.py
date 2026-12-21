"""asset transaction unit value, and finer asset value prices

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
    # A total over many units is a price below a millionth (ADR 0095).
    op.alter_column(
        "asset_values", "price",
        existing_type=sa.Numeric(precision=18, scale=6),
        type_=sa.Numeric(precision=24, scale=12),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "asset_values", "price",
        existing_type=sa.Numeric(precision=24, scale=12),
        type_=sa.Numeric(precision=18, scale=6),
        existing_nullable=True,
        # A price just under a trillion would round past the narrower column.
        # LEAST skips NULLs, so a total without a price is left alone by name.
        postgresql_using=(
            "CASE WHEN price IS NULL THEN NULL "
            "ELSE LEAST(round(price, 6), 999999999999.999999) END"
        ),
    )
    op.drop_column("asset_transactions", "unit_value")
