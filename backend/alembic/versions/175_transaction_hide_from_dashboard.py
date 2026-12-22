"""keep selected transactions out of the dashboard's transaction list while
they still count everywhere (issue #2056)

Revision ID: 175
Revises: 174
"""

import sqlalchemy as sa

from alembic import op

revision = "175"
down_revision = "174"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column(
            "hide_from_dashboard",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("transactions", "hide_from_dashboard")
