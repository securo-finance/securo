from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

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
    item_codes: list[str]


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


class CustomerTaxId(BaseModel):
    kind: _Key
    #: Empty removes it.
    value: Annotated[str, StringConstraints(max_length=60)]


class PreviewRequest(BaseModel):
    invoice_id: uuid.UUID
    #: Left out, both are as they were filled in last time.
    details: Answers | None = None
    customer: Answers | None = None
    #: Corrections to the client, saved on it when the document is asked for.
    customer_name: Annotated[str, StringConstraints(max_length=255)] | None = None
    customer_tax_ids: Annotated[list[CustomerTaxId], Field(max_length=20)] = []


class IssueDocumentRequest(PreviewRequest):
    #: The one the person was shown. Another by now, and nothing is sent.
    environment: Environment


class CancelDocumentRequest(BaseModel):
    #: Goes to the issuer, and stays on the document's record.
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    reason_code: Annotated[str, StringConstraints(max_length=20)] | None = None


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
    customer_tax_ids: list[CustomerTaxId]
    #: As the client has it, in one text, to fill in the parts from.
    customer_address: str | None
    #: Whether there is a client for the corrections to be saved on.
    customer_saved: bool
    currency: str
    subtotal: Decimal
    discount: Decimal
    total: Decimal
    details: dict[str, str | bool]
    customer: dict[str, str | bool]
    #: What goes in the document where `details` says nothing.
    applied: dict[str, str]
    #: Where a code given now is kept, or null for in this document alone.
    codes_kept_in: Literal["product", "settings"] | None
    #: Empty when it can be issued.
    missing: list[MissingFieldRead]


class RefusalRead(BaseModel):
    #: In the issuer's own code and words.
    code: str
    message: str


class FiscalFileRead(BaseModel):
    #: The invoice's attachment, downloaded as any other.
    id: uuid.UUID
    format: str
    filename: str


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
    files: list[FiscalFileRead]
    #: As they were when the document was asked for.
    customer_name: str | None
    currency: str | None
    total: Decimal | None
    competence_date: date | None
    created_at: datetime
    requested_at: datetime
    issued_at: datetime | None
    cancelled_at: datetime | None
    #: Whether its issuer cancels documents.
    can_cancel: bool
    #: Set while it is `issued`: a cancellation is on its way.
    cancel_requested_at: datetime | None
    cancel_reason: str | None
    #: Why the last cancellation asked for didn't go through.
    cancel_refusals: list[RefusalRead]


class FiscalDocumentPage(BaseModel):
    items: list[FiscalDocumentRead]
    total: int


class FiscalDocumentCounts(BaseModel):
    all: int
    refused: int
    waiting: int
    issued: int
    cancelled: int


class FiscalDocumentFacets(BaseModel):
    #: The one the list shows when none is asked for.
    environment: Environment
    #: Those with any document in them.
    environments: list[Environment]
    counts: FiscalDocumentCounts
