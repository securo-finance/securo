import uuid
from datetime import datetime

from sqlalchemy import DateTime, LargeBinary, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PluginScript(Base):
    """A script a plugin ships for its widgets, kept per installed commit.

    Extracted from the package on install, as its logos are (see
    `app.plugins.scripts`), and served at `/api/plugins/scripts/<sha256>`.
    """

    __tablename__ = "plugin_scripts"
    __table_args__ = (UniqueConstraint("plugin_id", "commit", "key", name="uq_plugin_scripts_plugin_commit_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plugin_id: Mapped[str] = mapped_column(String(120))
    commit: Mapped[str] = mapped_column(String(40))
    key: Mapped[str] = mapped_column(String(64))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
