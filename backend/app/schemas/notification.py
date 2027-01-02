import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

NotificationKind = Literal[
    "connection_error",
    "recurring_failed",
    "budget_threshold",
    "flag_overdue",
    "reconciliation_pending",
    "category_suggestions",
    "invoice_overdue",
    "group_expense",
    "group_settlement",
    "backup_failed",
    "quota_excess",
    "account_closing",
    "agent_routine",
    "recurring_detected",
]

#: A notification a plugin declares, as `plugin:<plugin id>:<key>` (ADR 0098).
PluginNotificationKind = Annotated[
    str,
    StringConstraints(
        pattern=r"^plugin:[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9-]{0,63}:[a-z0-9][a-z0-9_-]{0,63}$"
    ),
]
AnyNotificationKind = NotificationKind | PluginNotificationKind

#: `open` holds now, `unread` is open and not read yet, `all` adds what was resolved.
NotificationStatus = Literal["open", "unread", "all"]


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: AnyNotificationKind
    data: dict[str, Any]
    notified_at: datetime
    read_at: Optional[datetime] = None
    # What it said stopped being true.
    resolved_at: Optional[datetime] = None

    @field_validator("data")
    @classmethod
    def _only_what_is_shown(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Without what the server keeps for itself (a batch's ids, the newest one told, the plugin call that raised it)."""
        return {key: value for key, value in data.items() if key not in ("transaction_ids", "newest", "source")}


class NotificationList(BaseModel):
    items: list[NotificationRead]
    # How many the filter matches, past this page.
    total: int
    # Open and unread, whatever the filter: the bell's number.
    unread_count: int


class NotificationPreferenceRead(BaseModel):
    kind: AnyNotificationKind
    #: Each channel that reaches the person, and whether they want the kind there.
    channels: dict[str, bool]
    plugin_id: Optional[str] = Field(default=None, description="For a plugin's own kind: the plugin that declares it.")
    plugin: Optional[dict[str, str]] = Field(default=None, description="The plugin's name, per language.")
    name: Optional[dict[str, str]] = Field(default=None, description="What the plugin calls the kind, per language.")
    description: Optional[dict[str, str]] = Field(default=None, description="What the plugin says of it, per language.")


class NotificationPreferenceUpdate(BaseModel):
    enabled: bool
