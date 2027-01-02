import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base


class AgentMcpServer(Base):
    """An MCP server a workspace's agents may use (ADR 0069).

    Added by hand (`source="manual"`: a URL and, optionally, a header to
    send) or brought by a plugin (`source="plugin"`: the plugin's manifest
    says where and how; the person fills in its fields). Either way it is
    sent only what was configured for it, never Securo's own tokens.
    """

    __tablename__ = "agent_mcp_servers"
    __table_args__ = (UniqueConstraint("workspace_id", "name", name="uq_agent_mcp_servers_workspace_name"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    # Its name in tool calls (`<name>__<tool>`) and in agents' tool lists.
    name: Mapped[str] = mapped_column(String(60))
    label: Mapped[str] = mapped_column(String(120))
    source: Mapped[str] = mapped_column(String(20), default="manual")
    # A plugin's server: which plugin and which of its `mcp_servers`.
    plugin_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    plugin_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # A manual server's address; a plugin's comes from its manifest.
    url: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    # A manual server's header to send (e.g. Authorization); its value is secret.
    header_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # Encrypted JSON: the header's value, or a plugin server's field values.
    secrets: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # What the last check found.
    tool_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
