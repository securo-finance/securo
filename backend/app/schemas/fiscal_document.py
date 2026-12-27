from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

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
    can_check: bool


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


class OptionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    value: str
    label: str
    #: What choosing it makes of other settings, by key. Empty text clears one.
    sets: dict[str, str]
    #: Of those, the ones filled with the usual answer while there are others.
    review: list[str]


_Key = Annotated[str, StringConstraints(max_length=60)]
_Text = Annotated[str, StringConstraints(max_length=2000)]
#: What a person fills in for one document, by the issuer's own keys.
Answers = Annotated[dict[_Key, bool | _Text], Field(max_length=50)]


class OptionsRequest(BaseModel):
    field: _Key
    query: Annotated[str, StringConstraints(max_length=200)] = ""
    #: What was chosen so far, saved or not.
    config: Answers = {}


class CheckRequest(BaseModel):
    #: Left out, the one that is saved.
    environment: Environment | None = None


class PreviewRequest(BaseModel):
    invoice_id: uuid.UUID
    #: Left out, both are as they were filled in last time.
    details: Answers | None = None
    customer: Answers | None = None


class IssueDocumentRequest(PreviewRequest):
    #: The one the person was shown. Another by now, and nothing is sent.
    environment: Environment


class MissingFieldRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    field: str
    message: str


class CheckRead(BaseModel):
    environment: Environment
    #: What is in the way. Empty when documents can be issued.
    problems: list[MissingFieldRead]


class PreviewRead(BaseModel):
    issuer: str
    environment: Environment
    customer_name: str | None
    currency: str
    total: Decimal
    details: dict[str, str | bool]
    customer: dict[str, str | bool]
    #: Empty when it can be issued.
    missing: list[MissingFieldRead]


class RefusalRead(BaseModel):
    #: In the issuer's own code and words.
    code: str
    message: str


class FiscalDocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID | None
    issuer: str
    document_type: str
    environment: Environment
    status: str
    series: str
    number: int
    external_id: str | None
    document_number: str | None
    verification_url: str | None
    refusals: list[RefusalRead]
    #: As they were when the document was asked for.
    customer_name: str | None
    currency: str | None
    total: Decimal | None
    created_at: datetime
    requested_at: datetime
    issued_at: datetime | None
    cancelled_at: datetime | None


class FiscalDocumentPage(BaseModel):
    items: list[FiscalDocumentRead]
    total: int
