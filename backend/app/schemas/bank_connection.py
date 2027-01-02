import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict


class BankConnectionBase(BaseModel):
    provider: str
    institution_name: str


class ConnectionInstitutionRead(BaseModel):
    """One institution reached through a connection (issue #345). Distinct
    from InstitutionRead below, which is a provider's connectable-bank
    catalog entry, not a linked institution."""

    name: str
    logo_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class SyncFailureRead(BaseModel):
    """Why the connection's last sync failed (issue #1405). `code` picks the
    message and the action the user is offered; `detail` is the provider's
    own code or HTTP status, never its free text."""

    code: Literal[
        "psu_present_required",
        "consent_expired",
        "reauthorize_at_provider",
        "rate_limited",
        "provider_error",
        "partial_sync",
    ]
    at: datetime
    detail: Optional[str] = None


class AccountConnectionLinkRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    connection_id: uuid.UUID
    external_id: str
    is_primary_feed: bool
    status: str
    last_synced_at: Optional[datetime] = None
    created_at: datetime
    account_name: Optional[str] = None
    account_masked_number: Optional[str] = None
    account_currency: Optional[str] = None
    connection_name: Optional[str] = None
    institution_name: Optional[str] = None
    provider: Optional[str] = None
    connection_status: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class AccountLinkActionRequest(BaseModel):
    action: Literal["confirm", "reject"]


class BankConnectionRead(BankConnectionBase):
    id: uuid.UUID
    user_id: uuid.UUID
    external_id: str
    display_name: Optional[str] = None
    logo_url: Optional[str] = None
    settings: Optional[dict] = None
    status: str
    last_sync_at: Optional[datetime] = None
    last_sync_failure: Optional[SyncFailureRead] = None
    created_at: datetime
    # Institutions this link spans. Empty for providers that are one
    # institution per connection — institution_name above covers those.
    institutions: list[ConnectionInstitutionRead] = []
    account_links: list[AccountConnectionLinkRead] = []
    # Set when a plugin syncs this connection: manage it through the plugin connection.
    plugin_connection_id: Optional[uuid.UUID] = None
    plugin_id: Optional[str] = None
    integration: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class OAuthUrlRequest(BaseModel):
    provider: str = "pluggy"
    flow_params: Optional[dict] = None


class OAuthUrlResponse(BaseModel):
    url: str


class OAuthCallbackRequest(BaseModel):
    code: str
    state: Optional[str] = None
    provider: Optional[str] = None
    sync_assets: Optional[bool] = None
    reconnect_connection_id: Optional[uuid.UUID] = None


class ReauthUrlResponse(BaseModel):
    url: str


class InstitutionRead(BaseModel):
    name: str
    display_name: str
    country: str
    logo: Optional[str] = None
    bic: Optional[str] = None
    psu_types: list[str] = []
    max_consent_days: Optional[int] = None
    max_history_days: Optional[int] = None


class InstitutionListResponse(BaseModel):
    countries: list[str]
    institutions: list[InstitutionRead]


class ConnectTokenRequest(BaseModel):
    provider: str = "pluggy"
    # A native app's return address for banks that authorize on their own page
    # (Open Finance); must be one of PLUGGY_APP_OAUTH_REDIRECT_URIS.
    oauth_redirect_uri: Optional[str] = None


class ReconnectTokenRequest(BaseModel):
    oauth_redirect_uri: Optional[str] = None


class ConnectTokenResponse(BaseModel):
    access_token: str


class ReconnectTokenResponse(BaseModel):
    access_token: str


class ConnectionSettingsUpdate(BaseModel):
    display_name: Optional[str] = None
    payee_source: Optional[Literal["auto", "merchant", "payment_data", "description", "none"]] = None
    import_pending: Optional[bool] = None
    sync_assets: Optional[bool] = None
    # Count the connection's reserved balances as assets (ADR 0093).
    reserves_as_assets: Optional[bool] = None
