"""when the person last saw a conversation, to count the agent's answers they
have not read yet (ADR 0068)

Revision ID: 151
Revises: 150
"""

import sqlalchemy as sa

from alembic import op

revision = "151"
down_revision = "150"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_conversations",
        sa.Column("last_read_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
    )
    # Everything before this release counts as read: no flood of old answers.
    op.execute("UPDATE agent_conversations SET last_read_at = now()")


def downgrade() -> None:
    op.drop_column("agent_conversations", "last_read_at")
