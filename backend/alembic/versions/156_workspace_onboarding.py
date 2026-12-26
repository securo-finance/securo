"""What the first-run conversation learned about a workspace

Revision ID: 156
Revises: 155
"""

import sqlalchemy as sa

from alembic import op

revision = "156"
down_revision = "155"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("onboarding", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("workspaces", "onboarding")
