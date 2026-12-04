"""What the first-run conversation learned about a workspace

Revision ID: 155
Revises: 154
"""

import sqlalchemy as sa

from alembic import op

revision = "155"
down_revision = "154"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("onboarding", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("workspaces", "onboarding")
