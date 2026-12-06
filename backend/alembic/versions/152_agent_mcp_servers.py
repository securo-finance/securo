"""MCP servers a workspace's agents may use, added by hand or by a plugin
(ADR 0069)

Revision ID: 152
Revises: 151
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "152"
down_revision = "151"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_mcp_servers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("plugin_id", sa.String(120), nullable=True),
        sa.Column("plugin_key", sa.String(64), nullable=True),
        sa.Column("url", sa.String(2000), nullable=True),
        sa.Column("header_name", sa.String(100), nullable=True),
        sa.Column("secrets", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("tool_count", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("workspace_id", "name", name="uq_agent_mcp_servers_workspace_name"),
    )
    op.create_index("ix_agent_mcp_servers_workspace_id", "agent_mcp_servers", ["workspace_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_mcp_servers_workspace_id", table_name="agent_mcp_servers")
    op.drop_table("agent_mcp_servers")
