"""category suggestions keep the category the person chose (ADR 0076)

Revision ID: 161
Revises: 160
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "161"
down_revision: Union[str, None] = "160"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "category_suggestions",
        sa.Column(
            "final_category_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "categories.id",
                ondelete="SET NULL",
                name="category_suggestions_final_category_id_fkey",
            ),
            nullable=True,
        ),
    )
    # What was accepted before this column existed was the agent's category.
    op.execute(
        "UPDATE category_suggestions SET final_category_id = category_id "
        "WHERE status IN ('accepted', 'applied')"
    )


def downgrade() -> None:
    op.drop_column("category_suggestions", "final_category_id")
