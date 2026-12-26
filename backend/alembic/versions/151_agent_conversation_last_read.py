"""the last message the person saw in a conversation, to count the agent's
answers they have not read yet (ADR 0068)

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
        sa.Column("last_read_ordinal", sa.Integer(), server_default="0", nullable=False),
    )
    # Everything before this release counts as read: no flood of old answers.
    op.execute(
        "UPDATE agent_conversations c SET last_read_ordinal = COALESCE("
        "(SELECT MAX(m.ordinal) FROM agent_messages m WHERE m.conversation_id = c.id), 0)"
    )


def downgrade() -> None:
    op.drop_column("agent_conversations", "last_read_ordinal")
