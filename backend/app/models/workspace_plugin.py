import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, String, UniqueConstraint, func, true
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WorkspacePlugin(Base):
    """A plugin installed in a workspace, from the catalog or a folder on the server, and at which commit.

    The items it created carry their own origin (`PluginOrigin`); this row is
    what tells an update apart and what the catalog shows as installed.
    Built-in rule packs ship with Securo and have no row here.
    """

    __tablename__ = "workspace_plugins"
    __table_args__ = (UniqueConstraint("workspace_id", "plugin_id", name="uq_workspace_plugins_workspace_plugin"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    plugin_id: Mapped[str] = mapped_column(String(120))
    # The plugin's name per locale, kept so the installed list needs no catalog.
    name: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    version: Mapped[str] = mapped_column(String(32))
    commit: Mapped[str] = mapped_column(String(40))
    # For a plugin with code: the manifest that was consented to (integrations,
    # hosts, scopes), so connections can be set up without the catalog.
    manifest: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Where the copy above came from: `catalog`, or `local` for a folder on the
    # server (its `commit` is then a hash of the folder's contents).
    source: Mapped[str] = mapped_column(String(16), default="catalog", server_default="catalog")
    # Off: a local plugin someone disabled, with no public version to go back to.
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # The public version a local copy stands in for, to go back to. Only while one does.
    public_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    public_commit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    public_manifest: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    installed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
