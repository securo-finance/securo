import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.workspace import WorkspaceKind
from app.schemas.recurring_transaction import HolidayCalendar


class WorkspaceRead(BaseModel):
    id: uuid.UUID
    name: str
    # Deliberately a bare `str` on the way out: reads must not blow up on
    # a row that predates the current kind list. Writes are validated.
    kind: str
    is_archived: bool
    # `active` or `suspended`; see `models.workspace.WorkspaceStatus`.
    status: str
    default_currency: str
    locale: Optional[str] = None
    # The workspace's own calendar, or None to follow the application
    # timezone. See `core.app_clock`.
    timezone: Optional[str] = None
    # The financial month rule (ADR 0086). All null is the calendar month.
    financial_month_mode: Optional[str] = None
    financial_month_day: Optional[int] = None
    financial_month_shift_to_banking_day: Optional[bool] = None
    financial_month_holiday_calendar: Optional[str] = None
    # Where the workspace operates fiscally. Never the UI language: see
    # `models.workspace.Workspace.tax_jurisdiction`.
    tax_jurisdiction: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    created_at: datetime
    created_by_user_id: Optional[uuid.UUID] = None
    managed_by_user_id: Optional[uuid.UUID] = None
    # The current user's role inside this workspace, when surfaced via
    # /api/workspaces (the listing endpoint). Omitted from per-workspace
    # detail responses since the membership row is fetched alongside.
    role: Optional[str] = None
    # Which modules this workspace shows, resolved server-side by
    # `services.module_service`. The frontend consumes this list; it must
    # never re-derive it from `kind`, or the two copies drift and a user
    # sees a module the server thinks is off.
    enabled_modules: list[str] = []

    model_config = ConfigDict(from_attributes=True)


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: WorkspaceKind = "personal"
    default_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    locale: Optional[str] = Field(default=None, max_length=10)
    # Configuration, unlike `kind`: a business can move, and a workspace set
    # up before packs existed needs a way to say where it files.
    tax_jurisdiction: Optional[str] = Field(default=None, max_length=10)
    icon: Optional[str] = Field(default=None, max_length=50)
    color: Optional[str] = Field(default=None, max_length=7)
    # When True, also add the creator as an `owner` member. When False
    # (default), the creator is only the external manager — useful when
    # the workspace will be handed off to someone else as the day-to-day
    # owner.
    self_membership: bool = False


class WorkspaceUpdate(BaseModel):
    # No `kind` here on purpose: it is fixed at creation. See
    # `models.workspace.WorkspaceKind`.
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    icon: Optional[str] = Field(default=None, max_length=50)
    color: Optional[str] = Field(default=None, max_length=7)
    default_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    locale: Optional[str] = Field(default=None, max_length=10)
    # An IANA name to keep this workspace's calendar in, or null to follow
    # the application timezone again. Validated by the route.
    timezone: Optional[str] = Field(default=None, max_length=64)
    # The financial month rule (ADR 0086). Sending all three as null restores
    # the calendar month.
    financial_month_mode: Optional[
        Literal["fixed_day", "first_working_day", "last_working_day"]
    ] = None
    financial_month_day: Optional[int] = Field(default=None, ge=1, le=31)
    financial_month_shift_to_banking_day: Optional[bool] = None
    # A country or country-subdivision code (`FI`, `BR-SP`) whose public holidays
    # the shift treats like weekends, picked explicitly. Null: weekends only.
    financial_month_holiday_calendar: Optional[HolidayCalendar] = None
    # Editable, unlike `kind`: a business relocates, and every workspace that
    # existed before jurisdictions did needs a way to say where it files.
    tax_jurisdiction: Optional[str] = Field(default=None, max_length=10)


class MemberRead(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    email: str
    display_name: Optional[str] = None
    role: str
    joined_at: datetime

    model_config = ConfigDict(from_attributes=True)


class InvitationCreate(BaseModel):
    email: EmailStr
    role: str = "editor"


class InvitationRead(BaseModel):
    """A pending invitation, as its workspace's owner sees it (ADR 0062).

    Says nothing about the account behind the address, if there is one: the
    answer is the same for a known and an unknown address. `link` is only
    filled when the instance cannot send email, so the owner can pass it on.
    """

    id: uuid.UUID
    email: str
    role: str
    created_at: datetime
    expires_at: datetime
    link: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class InvitationPreview(BaseModel):
    """What the holder of an invitation link sees before accepting."""

    workspace_name: str
    invited_by: Optional[str] = None
    email: str
    role: str
    expires_at: datetime


class InvitationToken(BaseModel):
    token: str = Field(min_length=1, max_length=200)


class InvitationAcceptWithNewAccount(InvitationToken):
    password: str = Field(min_length=8, max_length=128)
    language: Optional[str] = Field(default=None, max_length=16)


class MemberRoleUpdate(BaseModel):
    role: str
