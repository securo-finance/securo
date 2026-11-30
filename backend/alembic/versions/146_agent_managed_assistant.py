"""one managed assistant per workspace

On a managed instance each workspace gets one assistant the app creates on
first use (ADR 0064). `is_managed` marks it, and the partial unique index
keeps it to one row per workspace when two first requests race.

Revision ID: 146
Revises: 145
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "146"
down_revision: Union[str, None] = "145"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("is_managed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index(
        "uq_agents_one_managed_per_workspace",
        "agents",
        ["workspace_id"],
        unique=True,
        postgresql_where=sa.text("is_managed"),
    )


def downgrade() -> None:
    op.drop_index("uq_agents_one_managed_per_workspace", table_name="agents")
    op.drop_column("agents", "is_managed")
