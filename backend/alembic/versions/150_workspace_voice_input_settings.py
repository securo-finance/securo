"""which LLM connection transcribes the chat's voice input, per workspace
(ADR 0066)

Revision ID: 150
Revises: 149
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "150"
down_revision = "149"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workspace_voice_input_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("connection_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("model", sa.String(120), nullable=True),
        sa.Column(
            "updated_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_workspace_voice_input_settings_workspace_id",
        "workspace_voice_input_settings",
        ["workspace_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_workspace_voice_input_settings_workspace_id", table_name="workspace_voice_input_settings")
    op.drop_table("workspace_voice_input_settings")
