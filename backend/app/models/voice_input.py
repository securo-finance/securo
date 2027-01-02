import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base


class WorkspaceVoiceInputSettings(Base):
    """Which LLM connection transcribes the chat's voice input in a workspace.

    The connection is one of the agents module's (`agent_llm_connections`),
    picked by a workspace owner from their own, as for document reading: the
    provider, URL and key live there and nowhere else. No row, or no
    connection, means voice input is off in the workspace. `model` is the
    transcription model (`whisper-1` when empty), since a connection's default
    model is a chat model.
    """

    __tablename__ = "workspace_voice_input_settings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), unique=True, index=True
    )
    # No foreign key on purpose, as in workspace_document_ai_settings: the
    # agents models are imported only while that module is on. A connection
    # deleted since reads as no connection: voice input is off.
    connection_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    updated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
