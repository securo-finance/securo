"""Two issuers that exist only for tests, as unlike each other as the contract
allows: one answers at once and cancels, the other takes its time, asks for a
key and can't cancel."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from app.fiscal_documents.contract import (
    Account,
    CancelRequest,
    ConfigField,
    DocumentData,
    DocumentReference,
    DocumentState,
    DocumentStatus,
    Environment,
    FieldKind,
    FileFormat,
    FiscalIssuer,
    IssuedFile,
    IssueRequest,
    IssuerSpec,
    Item,
    MissingData,
    MissingField,
    Party,
    Refusal,
    Refused,
)
from app.services import fiscal_document_service


async def turn_on(session, workspace, **defaults):
    """What a person does first: say this workspace issues fiscal documents."""
    return await fiscal_document_service.save_choices(session, workspace, enabled=True, **defaults)


def make_document() -> DocumentData:
    return DocumentData(
        issuer=Party(name="Studio", tax_ids={"vat": "XX123"}),
        counterparty=Party(name="Client"),
        items=(Item("Design", Decimal("2"), Decimal("50.00"), Decimal("100.00")),),
        currency="EUR",
        subtotal=Decimal("100.00"),
        discount=Decimal("0.00"),
        tax_total=Decimal("0.00"),
        total=Decimal("100.00"),
        issue_date=date(2026, 12, 1),
    )


class _FakeIssuer(FiscalIssuer):
    def __init__(self) -> None:
        self.documents: dict[tuple[str, int], DocumentState] = {}

    def validate(self, account: Account, request: IssueRequest) -> tuple[MissingField, ...]:
        missing = []
        if not request.document.issuer.tax_ids:
            missing.append(MissingField("issuer.tax_ids", "Your tax number"))
        for item in self.spec.config_fields:
            saved = account.sealed if item.is_sealed else account.config
            if item.required and not saved.get(item.key):
                missing.append(MissingField(f"config.{item.key}", item.label))
        return tuple(missing)

    def _accept(self, account: Account, request: IssueRequest) -> tuple[str, int]:
        if missing := self.validate(account, request):
            raise MissingData(missing)
        slot = (request.series, request.number)
        if slot in self.documents:
            raise Refused((Refusal("DUP", "This number was already used"),))
        return slot

    def _issued(self, slot: tuple[str, int]) -> DocumentState:
        series, number = slot
        return DocumentState(
            DocumentStatus.ISSUED,
            external_id=f"{self.spec.key}-{series}-{number}",
            document_number=str(number),
            issued_at=datetime.now(timezone.utc),
        )

    async def consult(self, account: Account, reference: DocumentReference) -> DocumentState:
        return self.documents.get(
            (reference.series, reference.number), DocumentState(DocumentStatus.NOT_FOUND)
        )

    async def files(
        self, account: Account, reference: DocumentReference
    ) -> tuple[IssuedFile, ...]:
        filename = f"{reference.external_id}.xml"
        xml = IssuedFile(FileFormat.XML, filename, "application/xml", b"<document/>")
        state = self.documents.get((reference.series, reference.number))
        if state is None or state.status is not DocumentStatus.CANCELLED:
            return (xml,)
        filename = f"{reference.external_id}-cancelled.xml"
        event = IssuedFile(FileFormat.CANCELLATION, filename, "application/xml", b"<event/>")
        return (xml, event)


class InstantIssuer(_FakeIssuer):
    spec = IssuerSpec(
        key="fake-instant",
        name="Instant",
        jurisdiction="XX",
        document_type="service",
        environments=(Environment.TEST, Environment.PRODUCTION),
        can_cancel=True,
    )

    async def issue(self, account: Account, request: IssueRequest) -> DocumentState:
        slot = self._accept(account, request)
        self.documents[slot] = self._issued(slot)
        return self.documents[slot]

    async def cancel(self, account: Account, request: CancelRequest) -> DocumentState:
        slot = (request.reference.series, request.reference.number)
        issued = self.documents[slot]
        self.documents[slot] = DocumentState(
            DocumentStatus.CANCELLED,
            external_id=issued.external_id,
            issued_at=issued.issued_at,
            cancelled_at=datetime.now(timezone.utc),
        )
        return self.documents[slot]


class GoodsIssuer(InstantIssuer):
    """For what is sold as a product, so that one invoice may need two documents."""

    spec = IssuerSpec(
        key="fake-goods",
        name="Goods",
        jurisdiction="XX",
        document_type="goods",
        document_name="Goods note",
        kinds=("product",),
        environments=(Environment.TEST, Environment.PRODUCTION),
    )


class QueuedIssuer(_FakeIssuer):
    """Answers on the second consult, as a service with a queue does."""

    spec = IssuerSpec(
        key="fake-queued",
        name="Queued",
        jurisdiction="XX",
        document_type="service",
        environments=(Environment.TEST,),
        config_fields=(
            ConfigField("branch", "Branch"),
            ConfigField("access", "Access key", FieldKind.SECRET),
        ),
    )

    async def issue(self, account: Account, request: IssueRequest) -> DocumentState:
        slot = self._accept(account, request)
        self.documents[slot] = DocumentState(DocumentStatus.PROCESSING)
        return self.documents[slot]

    async def consult(self, account: Account, reference: DocumentReference) -> DocumentState:
        state = await super().consult(account, reference)
        if state.status is DocumentStatus.PROCESSING:
            slot = (reference.series, reference.number)
            self.documents[slot] = self._issued(slot)
        return state
