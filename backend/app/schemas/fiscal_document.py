from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.fiscal_documents.contract import Environment, FieldKind
from app.schemas.payee import Answers
from app.schemas.product import FiscalDocumentType


class MissingFieldRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    field: str
    message: str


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
    #: What people call that document.
    document_name: str = Field(validation_alias="shown_document")
    #: "service", "product" or both.
    kinds: list[str]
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
    #: Whether each invoice asks for its document as it is issued.
    automatic: bool
    environment: Environment
    config: dict[str, str | bool]
    credentials: list[CredentialRead]
    #: Required fields, sealed or not, with nothing saved.
    missing: list[str]


class IssuerSetupWrite(BaseModel):
    environment: Environment = Environment.TEST
    config: dict[str, str | bool] = {}


class IssuingModeWrite(BaseModel):
    automatic: bool
    #: The one the person was shown.
    environment: Environment
    #: That real documents will be issued with nobody checking them.
    confirmed: bool = False


class FiscalSettingsRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    enabled: bool
    #: What each generates when the product doesn't say. "none" is no document.
    service_document: str
    product_document: str


class FiscalSettingsWrite(BaseModel):
    #: What is left out stays as it is.
    enabled: bool | None = None
    service_document: FiscalDocumentType | None = None
    product_document: FiscalDocumentType | None = None


class AutomaticRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    status: Literal["queued", "blocked"]
    environment: Environment
    #: What stopped it, as issuing it by hand would say.
    code: str | None
    missing: list[MissingFieldRead]


class InvoiceNeedWrite(BaseModel):
    #: Null is as the lines say, "none" is no document.
    document_type: FiscalDocumentType | None


class InvoiceNeedRead(BaseModel):
    #: What the person said for the whole invoice, if anything.
    chosen: str | None
    #: What it generates. Null for nothing, or when it is mixed.
    document_type: str | None
    #: Its lines go in different documents, so none is issued for the total.
    mixed: bool
    can_change: bool
    #: One being issued by itself, or that couldn't be.
    automatic: AutomaticRead | None


class OptionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    value: str
    label: str
    #: What choosing it makes of other settings, by key. Empty text clears one.
    sets: dict[str, str]
    #: Of those, the ones filled with the usual answer while there are others.
    review: list[str]


_Key = Annotated[str, StringConstraints(max_length=60)]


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
    value: Annotated[str, StringConstraints(max_length=120)]


class ClientCheckRead(BaseModel):
    #: What a client's record still needs, by the issuer's field names.
    missing: list[MissingFieldRead]
    #: What a document would say of it: its record, or its last document
    #: while the record says nothing.
    details: Answers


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


class CheckRead(BaseModel):
    environment: Environment
    #: What is in the way. Empty when documents can be issued.
    problems: list[MissingFieldRead]


class WithheldRead(BaseModel):
    #: As people know the tax: `IRRF`.
    tax: str
    #: Null when only the issuer can work it out.
    amount: Decimal | None

    model_config = ConfigDict(from_attributes=True)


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
    #: What the customer keeps back for the tax office, in `currency`.
    withheld: list[WithheldRead]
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
    #: Null once whoever issued it is no longer registered.
    document_name: str | None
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
