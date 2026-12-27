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
