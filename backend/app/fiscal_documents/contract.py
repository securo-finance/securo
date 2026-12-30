"""What an issuer of fiscal documents is, whoever writes it (ADR 0109).

An issuer turns an invoice into one kind of fiscal document for one
jurisdiction. It may be code in this repository, a plugin or a client of an
external API; Securo only sees what is here.

Two rules carry the safety of the whole flow:

  - **An issuer never sends the same request twice on its own.** When it can't
    tell whether a request arrived it raises `UnknownOutcome`, and Securo asks
    with `consult` before anything else is sent.
  - **`Unavailable` means nothing was issued.** An issuer that isn't sure of
    that raises `UnknownOutcome`.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar


class Environment(StrEnum):
    #: Documents here have no legal value.
    TEST = "test"
    PRODUCTION = "production"


class FieldKind(StrEnum):
    TEXT = "text"
    SELECT = "select"
    BOOLEAN = "boolean"
    #: 0 to 100, with up to two decimals.
    PERCENTAGE = "percentage"
    #: A code nobody knows by heart, found by its name with `options`. Text
    #: that isn't among them is still taken: the issuer's list may be behind.
    LOOKUP = "lookup"
    #: A certificate file. Stored sealed, never sent back.
    CERTIFICATE = "certificate"
    #: A password or an API key. Stored sealed, never sent back.
    SECRET = "secret"


@dataclass(frozen=True)
class ConfigField:
    """One thing the issuer asks a workspace for before it can issue."""

    key: str
    #: An i18n key. A plugin or an external issuer may send plain text.
    label: str
    kind: FieldKind = FieldKind.TEXT
    required: bool = True
    choices: tuple[str, ...] = ()

    @property
    def is_sealed(self) -> bool:
        return self.kind in (FieldKind.CERTIFICATE, FieldKind.SECRET)


@dataclass(frozen=True)
class Option:
    """One answer to a `LOOKUP` field."""

    value: str
    label: str
    #: What choosing it makes of other settings, by key. Empty text clears one.
    sets: Mapping[str, str] = field(default_factory=dict)
    #: Of those, the ones filled with the usual answer while there are others.
    review: tuple[str, ...] = ()


@dataclass(frozen=True)
class IssuerSpec:
    """What an issuer says about itself, read without contacting anything."""

    #: Unique and permanent: it is saved with every document it issues.
    key: str
    name: str
    #: A code `app.fiscal.registry` knows, uppercase.
    jurisdiction: str
    #: Which document, in the jurisdiction's own words, lowercase.
    document_type: str
    environments: tuple[Environment, ...]
    #: What people call the document. The issuer's name when left out.
    document_name: str = ""
    #: What it is for: "service", "product" (`PRODUCT_KINDS`) or both.
    kinds: tuple[str, ...] = ("service", "product")
    config_fields: tuple[ConfigField, ...] = ()
    can_cancel: bool = False
    #: Whether `IssueRequest.replaces` is understood.
    can_replace: bool = False
    #: Whether `check` can tell that the workspace is ready.
    can_check: bool = False
    #: Of `details`, the codes that say what was sold. One a person gives is
    #: kept with the product, so it isn't asked for again.
    item_codes: tuple[str, ...] = ()
    #: The series Securo numbers its requests in. One that other software is
    #: unlikely to use for the same company, where that can happen.
    series: str = "1"

    @property
    def shown_document(self) -> str:
        return self.document_name or self.name

    @property
    def first_environment(self) -> Environment:
        """Where a workspace starts: in test, wherever the issuer has one."""
        if Environment.TEST in self.environments:
            return Environment.TEST
        return self.environments[0]


@dataclass(frozen=True)
class Party:
    name: str | None
    legal_name: str | None = None
    #: By `TaxIdKind` value.
    tax_ids: Mapping[str, str] = field(default_factory=dict)
    email: str | None = None
    address: str | None = None
    #: What the issuer asked for beyond this, by its own keys.
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Item:
    description: str
    quantity: Decimal
    unit_price: Decimal
    total: Decimal
    tax_rate: Decimal | None = None
    #: The jurisdiction's codes for it, as `product_fields` names them.
    fiscal_refs: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentData:
    """The invoice as the issuer sees it, frozen when the request is made."""

    issuer: Party
    counterparty: Party
    items: tuple[Item, ...]
    currency: str
    subtotal: Decimal
    discount: Decimal
    tax_total: Decimal
    total: Decimal
    issue_date: date
    competence_date: date | None = None
    #: What the person filled in for this document alone.
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Account:
    """The workspace's side of an issuer: its settings and what it signs with."""

    environment: Environment
    config: Mapping[str, Any] = field(default_factory=dict)
    #: The sealed fields, opened for this call only: `bytes` for a certificate,
    #: `str` for the rest. Kept out of `repr`, so out of the logs.
    sealed: Mapping[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class CredentialInfo:
    """What may be shown of a sealed field, so a person recognizes it."""

    holder: str | None = None
    tax_id: str | None = None
    valid_until: datetime | None = None


@dataclass(frozen=True)
class IssueRequest:
    #: The same for every attempt at the same document, so an issuer that can
    #: deduplicate has something to do it with.
    request_id: str
    series: str
    number: int
    document: DocumentData
    #: `external_id` of the document this one replaces.
    replaces: str | None = None


@dataclass(frozen=True)
class DocumentReference:
    """Enough to find a document again, with or without an answer to its issue."""

    request_id: str
    series: str
    number: int
    #: Missing when the answer that would have carried it was lost.
    external_id: str | None = None
    #: What `FiscalIssuer.locator` gave for the request.
    locator: str | None = None


class DocumentStatus(StrEnum):
    PROCESSING = "processing"
    ISSUED = "issued"
    CANCELLED = "cancelled"
    REFUSED = "refused"
    #: The issuer is certain it never got the request: sending it is safe.
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class Refusal:
    """Why the issuer said no, in its own code and words."""

    code: str
    message: str


@dataclass(frozen=True)
class Withheld:
    """A tax the customer keeps back and pays itself, so doesn't pay the company."""

    #: As people know it, at most 30 characters: `IRRF`.
    tax: str
    #: None when only the issuer can work it out.
    amount: Decimal | None
    currency: str


@dataclass(frozen=True)
class DocumentState:
    status: DocumentStatus
    #: The document's key at the issuer. Set whenever it was issued.
    external_id: str | None = None
    #: The number on its face, which may not be the number of the request.
    document_number: str | None = None
    issued_at: datetime | None = None
    cancelled_at: datetime | None = None
    #: Where anyone can check the document.
    verification_url: str | None = None
    #: What the issued document says the customer keeps back.
    withheld: tuple[Withheld, ...] = ()
    #: With `REFUSED`, as received.
    refusals: tuple[Refusal, ...] = ()


@dataclass(frozen=True)
class CancelRequest:
    reference: DocumentReference
    reason: str
    reason_code: str | None = None


class FileFormat(StrEnum):
    #: The document itself, exactly the bytes the issuer handed over.
    XML = "xml"
    #: Its printable form.
    PDF = "pdf"
    #: What ended it: the event or receipt of its cancellation, as received.
    CANCELLATION = "cancellation"

    @property
    def extension(self) -> str:
        return "xml" if self is FileFormat.CANCELLATION else self.value


@dataclass(frozen=True)
class IssuedFile:
    format: FileFormat
    filename: str
    content_type: str
    content: bytes = field(repr=False)


@dataclass(frozen=True)
class MissingField:
    """One thing to fill in, and where."""

    #: Dotted path: `issuer.tax_ids`, `items.0.fiscal_refs.service_code`,
    #: `config.<key>` for a setting (sealed or not) or `details.<key>`.
    field: str
    #: For the person, naming the field in their words. An i18n key or text.
    message: str


class IssuerError(Exception):
    """Everything an issuer may raise. `code` is stable, for the API."""

    code: ClassVar[str] = "issuer_error"


class MissingData(IssuerError):
    """Nothing was sent: the document isn't complete."""

    code = "missing_data"

    def __init__(self, fields: tuple[MissingField, ...]):
        if not fields:
            raise ValueError("MissingData names at least one field")
        self.fields = fields
        super().__init__(", ".join(item.field for item in fields))


class Refused(IssuerError):
    """The issuer looked at the request and said no. Nothing was changed.

    `number_taken` when the only reason is that another document has its series
    and number: Securo then sends it with the next one.
    """

    code = "refused"

    def __init__(self, refusals: tuple[Refusal, ...], *, number_taken: bool = False):
        if not refusals:
            raise ValueError("Refused carries at least one reason")
        self.refusals = refusals
        self.number_taken = number_taken
        super().__init__("; ".join(f"{item.code}: {item.message}" for item in refusals))


class UnknownOutcome(IssuerError):
    """It may or may not have gone through. Consult; never send again."""

    code = "unknown_outcome"


class Unavailable(IssuerError):
    """The issuer is out of reach and nothing was changed. Try later."""

    code = "unavailable"


class InvalidCredential(IssuerError):
    """The certificate, password or key was not accepted.

    `reason` is stable, for a screen to say it in the person's language:
    `not_a_certificate`, `wrong_password`, `no_private_key`, `expired`,
    `not_yet_valid`, `wrong_kind`, `other_holder`, `missing`, `unreadable` or
    `rejected`. The message never carries what was sent.
    """

    code = "invalid_credential"

    def __init__(self, message: str, *, reason: str = "rejected", field: str | None = None):
        self.reason = reason
        self.field = field
        super().__init__(message)


class NotSupported(IssuerError):
    """The issuer doesn't do this, as its spec already said."""

    code = "not_supported"


class FiscalIssuer(ABC):
    """One issuer. Stateless: everything about a workspace comes in `Account`."""

    spec: ClassVar[IssuerSpec]

    @abstractmethod
    def validate(self, account: Account, request: IssueRequest) -> tuple[MissingField, ...]:
        """All that is missing, at once. Empty when it can be sent.

        Offline and free of side effects, so a screen may call it at any time.
        """

    def check_credentials(
        self, sealed: Mapping[str, Any], tax_ids: Mapping[str, str]
    ) -> Mapping[str, CredentialInfo]:
        """Look at the sealed fields before they are saved, all together.

        `tax_ids` are the workspace's, by `TaxIdKind` value; empty when it has
        none yet. Raises `InvalidCredential`. Offline, as `validate` is.
        """
        return {}

    def lasting(self, codes: Mapping[str, str]) -> Mapping[str, str]:
        """The ones of `item_codes` chosen for a document that go on to the next."""
        return codes

    def options(self, key: str, query: str, config: Mapping[str, Any]) -> tuple[Option, ...]:
        """A few answers to a `LOOKUP` field, the best first. Offline.

        `query` is what the person typed, by name or by code; the value of an
        option finds that option. `config` is what they chose so far, saved or
        not, for an issuer whose answers depend on each other.
        """
        return ()

    def applied(self, account: Account, request: IssueRequest) -> Mapping[str, str]:
        """What goes in the document where the person answered nothing.

        By `details` key, for a screen to show it before anything is sent.
        Offline, and incomplete data is no reason to fail.
        """
        return {}

    def withheld(self, account: Account, request: IssueRequest) -> tuple[Withheld, ...]:
        """What the customer will keep back.

        For a screen to show what is left to receive before anything is sent.
        Offline, and incomplete data is no reason to fail.
        """
        return ()

    async def check(
        self, account: Account, tax_ids: Mapping[str, str]
    ) -> tuple[MissingField, ...]:
        """Contact the issuer, issue nothing, and say what is in the way.

        Empty when documents can be issued in the account's environment.
        `tax_ids` as in `check_credentials`. Raises `InvalidCredential` and
        `Unavailable`.
        """
        raise NotSupported(f"{self.spec.key} has nothing to check")

    def locator(self, account: Account, request: IssueRequest) -> str | None:
        """What the issuer's system will know this request by, if it isn't in it.

        Offline. Securo saves it before `issue` and gives it back in every
        `DocumentReference`, so a document is still found after the workspace
        changes its settings or its certificate. Raises as `issue` does when
        there isn't enough to tell.
        """
        return None

    @abstractmethod
    async def issue(self, account: Account, request: IssueRequest) -> DocumentState:
        """Send it once. `PROCESSING` when the answer comes later.

        Raises `MissingData` for whatever `validate` reports, before sending.
        """

    @abstractmethod
    async def consult(self, account: Account, reference: DocumentReference) -> DocumentState:
        """Where a document stands. Has to work with no `external_id`."""

    async def cancel(self, account: Account, request: CancelRequest) -> DocumentState:
        """Cancel it. Cancelling a cancelled document answers `CANCELLED`.

        So it is sent again after a lost answer. `PROCESSING`, here and in
        `consult`, when the answer comes later. `Refused` leaves it standing.
        """
        raise NotSupported(f"{self.spec.key} does not cancel documents")

    @abstractmethod
    async def files(
        self, account: Account, reference: DocumentReference
    ) -> tuple[IssuedFile, ...]:
        """The issued document: its `XML`, its `PDF` or both.

        Of a cancelled one, the same `XML`, a `PDF` that says so, and the
        `CANCELLATION` if there is one.
        """
