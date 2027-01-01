import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PluginStoreEntry(Base):
    """One value a plugin keeps in one workspace (ADR 0118): in `value`, or encrypted in `sealed`.

    Keyed by the plugin's id, not by its installed row: an update, switching
    it off and going between a local copy and the public version keep it.
    Removing the plugin deletes it (`app.plugins.storage.drop`).
    """

    __tablename__ = "plugin_store"
    __table_args__ = (UniqueConstraint("workspace_id", "plugin_id", "key", name="uq_plugin_store_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    plugin_id: Mapped[str] = mapped_column(String(120))
    key: Mapped[str] = mapped_column(String(200))
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    sealed: Mapped[str | None] = mapped_column(Text, nullable=True)
    # New and random with each save, so no number an old screen holds ever comes back.
    version: Mapped[str] = mapped_column(String(32))
    # Of the value as JSON, encrypted or not: what the limits count.
    size: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
