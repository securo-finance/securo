import uuid
from datetime import date as _Date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.fiscal.registry import TaxIdKind
from app.schemas.category import CategoryRead

#: A counterparty's legal nature, or null when it is not known. Closed, and
#: closed on *natures* only: a role like "merchant" is something a
#: counterparty does, and belongs nowhere in this list.
PayeeType = Literal["person", "company"]

#: Where a row came from. Never accepted from a request body: the server
#: knows which code path inserted the row, and a client claiming otherwise
#: would defeat the point.
PayeeSource = Literal["manual", "sync", "import"]

#: What a person fills in for a fiscal document, by its issuer's own keys. Here
#: and not with the documents, which are not imported when they are off.
Answers = Annotated[
    dict[
        Annotated[str, StringConstraints(max_length=60)],
        bool | Annotated[str, StringConstraints(max_length=2000)],
    ],
    Field(max_length=50),
]


class TaxIdInput(BaseModel):
    """One fiscal document on the way in.

    `kind` is the closed enum, so an unknown document type is a 422 rather
    than an uninterpretable row. The value arrives however the user typed it
    and is normalised per kind before storage; an empty value means "remove
    this document".
    """

    kind: TaxIdKind
    value: str = Field(..., max_length=120)


class TaxIdRead(BaseModel):
    kind: str
    value: str

    model_config = ConfigDict(from_attributes=True)


class PayeeCreate(BaseModel):
    name: str = Field(..., max_length=255)
    # Unset by default. A caller who does not know the legal nature says so
    # by omitting it, rather than being pushed into picking one.
    type: Optional[PayeeType] = None
    notes: Optional[str] = Field(None, max_length=1000)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    address: Optional[str] = Field(None, max_length=500)
    website: Optional[str] = Field(None, max_length=255)
    fiscal_details: Optional[Answers] = None
    tax_ids: list[TaxIdInput] = []


class PayeeUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    type: Optional[PayeeType] = None
    is_favorite: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=1000)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50)
    address: Optional[str] = Field(None, max_length=500)
    website: Optional[str] = Field(None, max_length=255)
    # What fiscal documents say of the client, replaced as a whole.
    fiscal_details: Optional[Answers] = None
    # Absent leaves the documents alone. Present replaces the whole set, so
    # the caller sends what should remain rather than a diff.
    tax_ids: Optional[list[TaxIdInput]] = None


class PayeeRead(BaseModel):
    id: uuid.UUID
    user_id: Optional[uuid.UUID]
    name: str
    type: Optional[PayeeType] = None

    @field_validator("type", mode="before")
    @classmethod
    def coerce_legacy_type(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in ("person", "company"):
            return None
        return value

    # Read-only. Exposed so a client picker can tell the handful of
    # counterparties somebody entered on purpose from the hundreds sync
    # created from card descriptors.
    source: PayeeSource = "manual"
    is_favorite: bool
    notes: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    website: Optional[str] = None
    fiscal_details: Optional[dict[str, str | bool]] = None
    tax_ids: list[TaxIdRead] = []
    created_at: datetime
    transaction_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class PayeeSummary(BaseModel):
    payee: PayeeRead
    total_spent: Decimal = Decimal("0")
    total_received: Decimal = Decimal("0")
    transaction_count: int = 0
    most_common_category: Optional[CategoryRead] = None
    last_transaction_date: Optional[_Date] = None


class PayeeMergeRequest(BaseModel):
    source_ids: list[uuid.UUID]
    target_id: uuid.UUID


class PayeeBulkDeleteRequest(BaseModel):
    ids: list[uuid.UUID]
