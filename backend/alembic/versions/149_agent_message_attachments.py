"""what was attached to a chat message (names and types, never the files)

Revision ID: 149
Revises: 148
"""

import sqlalchemy as sa

from alembic import op

revision = "149"
down_revision = "148"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_messages", sa.Column("attachments", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_messages", "attachments")
