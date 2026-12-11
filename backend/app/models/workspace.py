import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, Optional, get_args

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.user import User


# Allowed values for Workspace.kind. Drives template defaults + module
# visibility. New kinds get added here; the data model is identical.
#
# Two values, both describing what the container holds: a household's
# money or a work's money. `kind` never describes how a workspace is
# accessed; operating one on someone else's behalf is the separate
# `managed_by_user_id` primitive below.
#
# Set once, at creation, and never edited: it is the premise the
# workspace's accounts and categories were built on, not a label. A
# workspace that turns out to be the wrong kind is a new workspace.
WorkspaceKind = Literal["personal", "business"]
WORKSPACE_KINDS: tuple[str, ...] = get_args(WorkspaceKind)

# Whether a workspace can be written to (ADR 0052). Set by an instance
# administrator; unrelated to `is_archived`, which is the owner's own choice
# and hides the workspace.
WorkspaceStatus = Literal["active", "suspended"]
WORKSPACE_ACTIVE: WorkspaceStatus = "active"

# Roles a member can hold inside a workspace. `owner` is the
# member-management + workspace-config role; `editor` can read/write
# financial data; `viewer` is read-only.
WORKSPACE_ROLES = ("owner", "editor", "viewer")

# Virtual role surfaced when a user accesses a workspace via
# `managed_by_user_id` rather than via a `workspace_members` row. They
# get effective owner rights but aren't part of the member roster.
MANAGER_VIRTUAL_ROLE = "manager"


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(30), default="personal", server_default="personal")
    # The human who originally created the workspace. Distinct from
    # `owner` role membership — ownership can transfer via the members
    # table, but this field records the creator for audit.
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Soft-delete. Cascading hard delete across all financial entities
    # is too aggressive; archived workspaces stay in the DB until an
    # admin purge.
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # See `WorkspaceStatus`. A suspended workspace is read and exported, never
    # written: `WorkspaceContext.require_write` and the scheduled jobs check it.
    status: Mapped[str] = mapped_column(
        String(20), default=WORKSPACE_ACTIVE, server_default=WORKSPACE_ACTIVE
    )
    status_changed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Set while the operator of a managed instance has suspended the account
    # that created this workspace (#1970). Kept apart from `status`, the
    # administrator's, so lifting one never lifts the other; either one holds
    # every write, through the same checks (`workspace_status_service`).
    account_suspended_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Optional external administrator. When set, this user has effective
    # owner rights in the workspace without being a member. Use case:
    # one user provisions and operates a workspace on behalf of another
    # (or operates several distinct workspaces side by side without
    # being a "member" of each). Distinct from `created_by_user_id`
    # because management can transfer while creation history stays.
    managed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Workspace-level defaults. Individual members can still override via
    # their own user preferences for display, but new accounts inherit
    # `default_currency` etc. from here.
    default_currency: Mapped[str] = mapped_column(String(3), default="USD", server_default="USD")
    locale: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # The calendar this workspace keeps its books in, as an IANA name. Null
    # means "follow the application timezone", which is what every workspace
    # did before the column existed. See `core.app_clock`.
    timezone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The financial month rule (ADR 0086): which span this workspace groups and
    # totals as one month. All four null is the default, the calendar month.
    # `financial_month_day` and `financial_month_shift_to_banking_day` belong to the
    # `fixed_day` mode; the holiday calendar applies to a shift and to the
    # working-day modes.
    financial_month_mode: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    financial_month_day: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    financial_month_shift_to_banking_day: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    financial_month_holiday_calendar: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Where this workspace operates fiscally. Selects the jurisdiction pack
    # that names and validates fiscal documents, and the axis any future
    # threshold or tax date keys on.
    #
    # Emphatically NOT `locale`. A Brazilian who reads the interface in
    # English still files in Brazil, and a German who prefers Portuguese
    # does not inherit Brazilian invoicing. Anything fiscal that branches on
    # `locale` is a bug.
    #
    # Nullable, and null is a working configuration: the pack registry falls
    # back to free-text documents with no mask, so a country nobody has
    # contributed a pack for is usable on day one.
    # The workspace describing itself, for the issuer block on a document
    # and for the fiscal documents that will want the same two fields.
    # Null forever in a personal workspace, which is the expected end
    # state and not an incomplete row.
    legal_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    tax_jurisdiction: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    icon: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    color: Mapped[Optional[str]] = mapped_column(String(7), nullable=True)
    # The modules this workspace may use on a managed instance, copied from
    # its creator's `user_module_limits` row (ADR 0054). Null means every
    # module, and with MANAGED_INSTANCE off it is never read.
    module_allowlist: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    # What the person told the first-run conversation they want from this
    # workspace: who it is for, up to two intents and the answer to one
    # follow-up question (`onboarding_service`). Null until they answer or
    # skip it. Shapes the first steps on the dashboard and the assistant's
    # context; never a permission.
    onboarding: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)
    # Per built-in rule pack id, the version and checksum of the pack last
    # brought into this workspace, by installing it or by a refresh (ADR
    # 0079). Rules the pack added after that version are created once; a
    # rule the person deletes later is not brought back.
    rule_packs_applied: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    members: Mapped[list["WorkspaceMember"]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )


class WorkspaceTaxId(Base):
    """A fiscal document the workspace itself holds.

    The issuer side of the same pack that describes counterparties. A
    separate table from `payee_tax_ids` on purpose: the cardinality
    differs by orders of magnitude, and one table with a discriminator
    would put a filter on every read to save a `CREATE TABLE`.

    Which kinds a workspace is *offered* comes from its own
    `tax_jurisdiction`; which kinds it may *store* is not restricted,
    because a company can legitimately hold a document its country's
    pack never anticipated.
    """

    __tablename__ = "workspace_tax_ids"
    __table_args__ = (
        UniqueConstraint("workspace_id", "kind", name="uq_workspace_tax_id_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(30))
    #: Normalised per kind on write by the same validators the payee side
    #: uses. Display formatting is the frontend's job, from the pack mask.
    value: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_member"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(String(20), default="owner", server_default="owner")
    # Tracks the user who last invited or modified this membership.
    # Useful for audit when the invite flow gains an "invited_by"
    # surface; nullable for the bootstrap rows created by the migration.
    invited_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    workspace: Mapped["Workspace"] = relationship(back_populates="members")
    user: Mapped["User"] = relationship(foreign_keys=[user_id])
