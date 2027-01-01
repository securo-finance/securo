import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: `use_local` puts the copy in the server's folder in the place of the public one; `disable` goes back.
PluginAction = Literal["install", "update", "remove", "use_local", "disable"]
#: The public catalog, or a folder on the server.
PluginSource = Literal["catalog", "local"]


class PluginFieldOptionRead(BaseModel):
    value: str
    label: dict[str, str]


class PluginFieldRead(BaseModel):
    key: str
    label: dict[str, str]
    secret: bool
    required: bool
    type: Literal["text", "file", "choice"] = "text"
    accept: list[str] = Field(default=[], description="For a file: the extensions it takes; empty for any.")
    max_kb: int = Field(default=512, description="For a file: the largest it takes, in KB.")
    options: list[PluginFieldOptionRead] = Field(default=[], description="For a choice: what it offers, in order.")
    default: str | None = Field(default=None, description="For a choice: the value selected when the form opens.")


class PluginRoutineRead(BaseModel):
    """A routine an integration runs on its own schedule (ADR 0035)."""

    key: str
    name: dict[str, str]
    description: dict[str, str] | None = None
    every_minutes: int
    timeout_seconds: int | None = None


class PluginIntegrationRead(BaseModel):
    key: str
    name: dict[str, str]
    description: dict[str, str] | None = None
    auth: Literal["credentials", "oauth", "none"]
    fields: list[PluginFieldRead] = []
    sync_minutes: int | None = None
    routines: list[PluginRoutineRead] = []
    provides: list[str] | None = Field(
        default=None, description="Records it syncs as a connected bank: accounts, transactions, bills, holdings, trades."
    )


class PluginHostRead(BaseModel):
    host: str
    purpose: dict[str, str]


class PluginScopeRead(BaseModel):
    scope: str
    purpose: dict[str, str]


class PluginThemeRead(BaseModel):
    key: str
    name: dict[str, str]
    light: dict[str, str] = {}
    dark: dict[str, str] = {}
    radius: float | None = None
    font: Literal["sans", "mono", "serif"] | None = None


class PluginReportDefinitionRead(BaseModel):
    """A report a plugin adds to the library: what it adds up and how it's drawn."""

    key: str
    name: dict[str, str]
    description: dict[str, str] | None = None
    code: bool = False
    inputs: list[Literal["transactions", "accounts", "categories", "goals", "assets", "asset_transactions"]] = []
    measure: Literal["expenses", "income", "net"]
    group_by: Literal["category", "category_group", "payee", "account", "month"] | None = None
    chart: Literal["bar", "line", "area", "pie", "table"]


class PluginWidgetDefinitionRead(PluginReportDefinitionRead):
    """A dashboard widget a plugin adds to the library (ADR 0034): a report sized for a card."""

    width: Literal["third", "half", "two_thirds", "full"] = "half"
    period: Literal["month", "year_to_date", "last_12_months"] = "month"


class InstalledPluginRead(BaseModel):
    """A catalog plugin installed in this workspace, as recorded here: no catalog needed."""

    plugin_id: str
    name: dict[str, str]
    version: str
    commit: str
    source: PluginSource = Field(
        default="catalog", description="Where the installed copy came from: the catalog, or a folder on the server."
    )
    enabled: bool = Field(default=True, description="False for a local copy someone disabled: nothing of it runs.")
    public_version: str | None = Field(
        default=None, description="The public version a local copy stands in for; disabling it goes back to that one."
    )
    installed_at: datetime
    integrations: list[PluginIntegrationRead] = Field(default=[], description="For plugins with code.")
    network: list[PluginHostRead] = []
    api_scopes: list[PluginScopeRead] = []
    redirect_uri: str | None = Field(
        default=None, description="For sign-in integrations: the address to register with the service."
    )
    themes: list[PluginThemeRead] = Field(default=[], description="Themes it adds to the library.")
    reports: list[PluginReportDefinitionRead] = Field(default=[], description="Reports it adds to the library.")
    widgets: list[PluginWidgetDefinitionRead] = Field(default=[], description="Dashboard widgets it adds to the library.")


class PluginCatalogRead(BaseModel):
    """A plugin in the catalog and where this workspace stands with it."""

    id: str
    owner: str
    repository: str | None = Field(description="Its GitHub repository; null for a plugin in a folder that names none.")
    release: str
    commit: str
    name: dict[str, str]
    description: dict[str, str]
    version: str
    license: str
    min_securo_version: str
    contributes: dict[str, int] = Field(description="How many items of each kind the plugin brings.")
    locales: list[str]
    topics: list[str]
    stars: int
    stars_7d: int = Field(description="Stars gained in the last 7 days.")
    added_at: datetime | None
    updated_at: datetime | None
    revoked: bool
    revoked_reason: str | None
    compatible: bool = Field(description="This Securo is at least min_securo_version.")
    supported: bool = Field(description="This Securo can apply everything the plugin contributes.")
    workspaces: list[str] = Field(description="The workspace types it's meant for.")
    fits_workspace: bool = Field(description="It's meant for this workspace's type.")
    icon_url: str | None = Field(
        default=None, description="Where Securo serves the plugin's icon; none draws the generated badge."
    )
    source: PluginSource = Field(description="Whether the catalog offers this, or a folder on the server.")
    folder_missing: bool = Field(
        default=False, description="An installed local copy whose folder is gone or can't be used: not for installing."
    )
    installed_version: str | None = Field(description="What the workspace has, whichever source it came from.")
    installed_source: PluginSource | None = Field(default=None, description="Where what the workspace has came from.")
    enabled: bool = Field(default=True, description="False when what the workspace has is turned off.")
    update_available: bool
    newer_version: str | None = Field(default=None, description="A newer release this Securo can't run yet.")
    newer_min_securo_version: str | None = Field(default=None, description="The Securo that newer release needs.")


class PluginFolderProblemRead(BaseModel):
    """A folder that looks like a plugin and can't be offered."""

    folder: str | None = Field(description="Its name; null when it's the whole directory that can't be read.")
    reason: str


class LocalPluginsRead(BaseModel):
    """The plugins in folders on the server."""

    plugins: list[PluginCatalogRead]
    problems: list[PluginFolderProblemRead] = Field(
        description="Folders left out and why, for an instance administrator; empty for anyone else."
    )


class PluginRefRead(BaseModel):
    """An item a plugin points at: one of its own, or a built-in default."""

    key: str
    name: dict[str, str]
    default: bool


class PluginGroupRead(BaseModel):
    key: str
    name: dict[str, str]
    icon: str
    color: str


class PluginCategoryRead(PluginGroupRead):
    group: PluginRefRead | None
    treat_as_transfer: bool


class PluginRuleActionRead(BaseModel):
    op: str
    value: str | bool | None = None
    category: PluginRefRead | None = Field(description="For set_category: the category it sets.")


class PluginRuleRead(BaseModel):
    key: str
    name: str
    priority: int
    conditions_op: Literal["and", "or"]
    conditions: list[dict[str, Any]] = Field(description="Leaves (field, op, value) and groups (op, conditions).")
    actions: list[PluginRuleActionRead]


class PluginNotificationRead(BaseModel):
    key: str
    name: dict[str, str]
    description: dict[str, str] | None = None
    mode: Literal["event", "condition"] = Field(
        description="event: told once, done once read. condition: holds while the plugin keeps returning it."
    )


class PluginContentsRead(BaseModel):
    category_groups: list[PluginGroupRead]
    categories: list[PluginCategoryRead]
    rules: list[PluginRuleRead]
    integrations: list[PluginIntegrationRead] = []
    mcp_servers: list[dict[str, Any]] = Field(
        default=[], description="MCP servers for the agents (ADR 0069): key, name, description, host."
    )
    network: list[PluginHostRead] = []
    api_scopes: list[PluginScopeRead] = []
    themes: list[PluginThemeRead] = []
    reports: list[PluginReportDefinitionRead] = []
    widgets: list[PluginWidgetDefinitionRead] = []
    notifications: list[PluginNotificationRead] = Field(
        default=[], description="Notifications its integrations can raise (ADR 0098)."
    )


class PluginReleaseNotesRead(BaseModel):
    """What one release of a plugin changed."""

    model_config = ConfigDict(from_attributes=True)

    version: str
    release: str = Field(description="The release's tag.")
    published_at: datetime | None
    notes: str = Field(description="Markdown, from the catalog's verified copy; empty when the author wrote none.")


class PluginDetailRead(BaseModel):
    """One plugin opened from the catalog."""

    plugin: PluginCatalogRead
    readme: str | None = Field(description="Markdown, from the catalog's verified copy.")
    contents: PluginContentsRead | None = Field(description="Null when this Securo can't read what it contains.")
    releases: list[PluginReleaseNotesRead] = Field(description="Every release with its notes, newest first.")
    whats_new: list[str] = Field(description="The versions among them that an update would bring.")


class PluginItemRead(BaseModel):
    kind: Literal["category_groups", "categories", "rules"]
    key: str
    name: str


class PluginPlanRead(BaseModel):
    """What an action on a plugin (install, update, remove...) does in this workspace."""

    action: PluginAction
    plugin_id: str
    version: str | None
    turns_off: bool = Field(
        default=False, description="A disable with no public version to go back to: nothing of the plugin runs after it."
    )
    commit: str | None = Field(description="The commit this plan installs; null when removing.")
    token: str = Field(description="Pass it back to apply; refused if the plan changed since.")
    create: list[PluginItemRead]
    update: list[PluginItemRead]
    delete: list[PluginItemRead]
    keep: list[PluginItemRead] = Field(description="Edited by the user; left as they are.")
    release: list[PluginItemRead] = Field(
        description="No longer the plugin's (edited, or still in use); handed over to the user."
    )
    existing: list[PluginItemRead] = Field(description="Already in the workspace by name; left alone.")
    unresolved: list[PluginItemRead]
    default_categories: list[str] = Field(description="Default categories created first for the plugin's rules.")
    stored: int = Field(default=0, description="On removal: values the plugin keeps in this workspace, deleted with it (ADR 0118).")
    code: "PluginCodeConsentRead | None" = Field(
        default=None, description="For plugins with code: what the owner agrees to let it do."
    )
    themes: "PluginThemeChangesRead | None" = Field(
        default=None, description="Themes the action adds to the library and takes out of it."
    )
    whats_new: list[PluginReleaseNotesRead] = Field(
        default=[], description="The releases it brings, newest first; on an install, only the one installed."
    )
    repository: str | None = Field(default=None, description="The plugin's GitHub repository, in the preview of an install or update.")


class PluginThemeNameRead(BaseModel):
    key: str
    name: dict[str, str]


class PluginThemeChangesRead(BaseModel):
    added: list[PluginThemeNameRead] = []
    removed: list[PluginThemeNameRead] = Field(
        default=[], description="Members using one of these go back to Securo's own theme."
    )


class PluginCodeIntegrationRead(BaseModel):
    key: str
    name: dict[str, str]
    auth: Literal["credentials", "oauth", "none"]
    provides: list[str] | None = None


class PluginActionNameRead(BaseModel):
    key: str
    name: dict[str, str]
    saves: bool = Field(default=False, description="It keeps what people enter, for the workspace (ADR 0118).")


class PluginActionRequest(BaseModel):
    commit: str = Field(pattern=r"^[0-9a-f]{40}$", description="The release the open widget is from.")
    args: Any = Field(default=None, description="What the widget sends along: any JSON, up to 64 KB.")


class PluginActionResult(BaseModel):
    result: Any = Field(description="What the plugin's code answered: any JSON, up to 256 KB.")


class PluginCodeConsentRead(BaseModel):
    network: list[PluginHostRead]
    api_scopes: list[PluginScopeRead]
    integrations: list[PluginCodeIntegrationRead]
    new_hosts: list[str] = Field(description="On an update: hosts the installed version couldn't reach.")
    new_scopes: list[str]
    connections: int = Field(description="Connections in this workspace; removed along with the plugin.")
    drops_code: bool = Field(default=False, description="An update to a version without code: connections go too.")
    waiting: int = Field(
        default=0,
        description="Connections that stay but don't run: only the other copy, public or local, has their integration.",
    )
    unlinks: int = Field(default=0, description="Bank connections the change ends; their accounts stay, as manual ones.")
    mcp_servers: list[dict[str, Any]] | None = Field(
        default=None, description="MCP servers the agents would call, and on which host (ADR 0069)."
    )
    runs_code: bool = Field(default=True, description="False when the plugin only describes MCP servers.")
    removed_mcp_servers: list[dict[str, Any]] | None = Field(
        default=None, description="On an update: MCP servers the new version no longer brings."
    )
    runs_in_browser: bool = Field(
        default=False, description="It ships scripts that draw its widgets in the viewer's browser (ADR 0114)."
    )
    actions: list[PluginActionNameRead] = Field(
        default=[], description="What its widgets can have its code on the server work out, with what people type in them (ADR 0116)."
    )
    new_actions: list[str] = Field(
        default=[], description="On an update: actions the installed version didn't have, or had without saving."
    )


class PluginConnectionRead(BaseModel):
    """A connection made through a plugin. Its secrets are never returned."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    plugin_id: str
    integration: str
    integration_name: dict[str, str] | None = Field(
        default=None, description="The integration's name, when only the plugin's other copy has it."
    )
    syncs_as_bank: bool = Field(default=False, description="It has a bank connection, whatever the copy in use provides.")
    name: str
    status: Literal["pending", "active", "error", "needs_auth"]
    config: dict[str, Any]
    secret_fields: list[str] = Field(default=[], description="Secret fields that are set (names only).")
    sync_minutes: int | None
    last_sync_at: datetime | None
    last_error: str | None
    created_at: datetime
    routines: list["PluginConnectionRoutineRead"] = []


class PluginConnectionRoutineRead(BaseModel):
    """How one routine of a connection last ran. Its state stays with the plugin."""

    model_config = ConfigDict(from_attributes=True)

    key: str = Field(validation_alias="routine")
    every_minutes: int
    last_run_at: datetime | None
    last_error: str | None
    failures: int


class PluginConnectionCreate(BaseModel):
    plugin_id: str = Field(max_length=120)
    integration: str = Field(max_length=64)
    name: str = Field(default="", max_length=100)
    values: dict[str, Any] = {}


class PluginConnectionUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    values: dict[str, Any] = Field(default={}, description="Fields left out or blank keep their value; a blank choice is cleared.")


class PluginConnectionCreated(BaseModel):
    connection: PluginConnectionRead
    authorize_url: str | None = Field(description="For sign-in integrations: send the browser here.")


class PluginAuthorizeRead(BaseModel):
    authorize_url: str
    redirect_uri: str


class PluginOAuthCallback(BaseModel):
    code: str = Field(min_length=1, max_length=4096)
    state: str = Field(min_length=1, max_length=256)


class PluginApplyRequest(BaseModel):
    action: PluginAction
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    token: str = Field(min_length=64, max_length=64)
    source: PluginSource | None = Field(default=None, description="As it was asked of the plan.")


PluginPlanRead.model_rebuild()
PluginConnectionRead.model_rebuild()
