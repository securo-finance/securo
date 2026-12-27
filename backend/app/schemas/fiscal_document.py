from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.fiscal_documents.contract import Environment, FieldKind


class ConfigFieldRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    kind: FieldKind
    required: bool
    choices: list[str]


class IssuerRead(BaseModel):
    """An issuer the workspace may choose. What it is, never what was saved."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    name: str
    jurisdiction: str
    document_type: str
    environments: list[Environment]
    config_fields: list[ConfigFieldRead]
    can_cancel: bool
    can_replace: bool


class CredentialRead(BaseModel):
    """That something is saved, and what a person recognizes it by. Never the thing."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    holder: str | None
    tax_id: str | None
    valid_until: datetime | None


class IssuerSetupRead(BaseModel):
    issuer: str
    is_active: bool
    environment: Environment
    config: dict[str, str | bool]
    credentials: list[CredentialRead]
    #: Required fields, sealed or not, with nothing saved.
    missing: list[str]


class IssuerSetupWrite(BaseModel):
    environment: Environment = Environment.TEST
    config: dict[str, str | bool] = {}
