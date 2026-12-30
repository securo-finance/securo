"""The Brazilian NFS-e in the national standard, issued straight from Sefin Nacional.

Sefin has no queue: the answer to a DPS is the note or the reasons there is
none. It never makes two notes from one DPS (E0014), and tells which note came
from a DPS, so a lost answer is always recovered by asking (ADR 0105).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, ClassVar

from lxml import etree

from app.fiscal_documents.certificate import Certificate
from app.fiscal_documents.contract import (
    Account,
    CancelRequest,
    ConfigField,
    CredentialInfo,
    DocumentReference,
    DocumentState,
    DocumentStatus,
    Environment,
    FieldKind,
    FileFormat,
    FiscalIssuer,
    InvalidCredential,
    IssuedFile,
    IssueRequest,
    IssuerSpec,
    MissingData,
    MissingField,
    Option,
    Refusal,
    Refused,
    Unavailable,
    UnknownOutcome,
    Withheld,
)
from app.fiscal_documents.nfse_nacional.certificate import open_company_certificate
from app.fiscal_documents.nfse_nacional.client import (
    HOSTS,
    Client,
    Hosts,
    NotFound,
    pack,
    tls_context,
    unpack,
    unpack_event,
)
from app.fiscal_documents.nfse_nacional.codes import EXPORT_CLASSES
from app.fiscal_documents.nfse_nacional.codes import options as code_options
from app.fiscal_documents.nfse_nacional.danfse import PUBLIC_PAGE, render
from app.fiscal_documents.nfse_nacional.dps import (
    MESSAGES,
    NAMESPACE,
    applied,
    build_dps,
    dps_id,
    missing_data,
    withheld,
    written_by,
)
from app.fiscal_documents.nfse_nacional.events import (
    CANCELLATION,
    ENDINGS,
    OTHER_EVENT,
    REPLACEMENT,
    SAME_EVENT,
    cancellation,
)
from app.fiscal_documents.nfse_nacional.schemas import check_schema, parser
from app.fiscal_documents.nfse_nacional.signature import sign
from app.fiscal_documents.nfse_nacional.withholding import social_name

_ACCESS_KEY = re.compile(r"[0-9]{9}[0-9A-Z]{14}[0-9]{22}[0-9A-Z]{4}[0-9]")
_DPS_ID = re.compile(r"DPS[0-9]{7}2[0-9A-Z]{14}[0-9]{20}")
#: This DPS already made a note.
_ALREADY_ISSUED = "E0014"
#: What goes across the DANFSe of a note that an event ended (NT 008, item 2.5).
_WATERMARKS = {kind: "CANCELADA" for kind in ENDINGS} | {REPLACEMENT: "SUBSTITUÍDA"}
#: A document from the future is refused (E0008, E1843), and clocks disagree.
_CLOCK_SKEW = timedelta(seconds=30)


def _label(key: str) -> str:
    return f"fiscalDocuments.nfse.config.{key}"


def _fields() -> tuple[ConfigField, ...]:
    def text(key: str) -> ConfigField:
        return ConfigField(key, _label(key), required=False)

    def lookup(key: str, required: bool = False) -> ConfigField:
        return ConfigField(key, _label(key), FieldKind.LOOKUP, required)

    def percentage(key: str) -> ConfigField:
        return ConfigField(key, _label(key), FieldKind.PERCENTAGE, required=False)

    def choice(key: str, *choices: str, required: bool = False) -> ConfigField:
        return ConfigField(key, _label(key), FieldKind.SELECT, required, choices)

    return (
        ConfigField("certificate", _label("certificate"), FieldKind.CERTIFICATE),
        ConfigField("password", _label("password"), FieldKind.SECRET),
        lookup("municipality", required=True),
        choice("tax_regime", "mei", "simples", "normal", required=True),
        choice("simples_regime", "1", "2", "3"),
        percentage("simples_rate"),
        percentage("federal_tax_share"),
        percentage("state_tax_share"),
        percentage("municipal_tax_share"),
        choice("special_regime", "0", "1", "2", "3", "4", "5", "6", "9"),
        ConfigField(
            "send_municipal_registration",
            _label("send_municipal_registration"),
            FieldKind.BOOLEAN,
            required=False,
        ),
        lookup("service_code"),
        text("municipal_service_code"),
        lookup("nbs"),
        lookup("tax_class"),
        lookup("operation_code"),
    )


@dataclass(frozen=True)
class City:
    """What a city agreed with the national system."""

    #: Its notes are in the national repository.
    joined: bool
    #: Its companies issue in the national system, so from here.
    issues_here: bool


@dataclass(frozen=True)
class _Note:
    """An NFS-e as received. Nothing in it is ever written again."""

    key: str
    content: bytes
    root: etree._Element

    def text(self, name: str) -> str | None:
        return self.root.findtext(f"{{{NAMESPACE}}}infNFSe/{{{NAMESPACE}}}{name}")

    @property
    def dps(self) -> etree._Element | None:
        path = "/".join(f"{{{NAMESPACE}}}{name}" for name in ("infNFSe", "DPS", "infDPS"))
        return self.root.find(path)

    def is_from(self, request_id: str) -> bool:
        said = None if self.dps is None else self.dps.findtext(f"{{{NAMESPACE}}}verAplic")
        return said == written_by(request_id)

    def state(self, environment: Environment) -> DocumentState:
        return DocumentState(
            DocumentStatus.ISSUED,
            external_id=self.key,
            document_number=self.text("nNFSe"),
            issued_at=_moment(self.text("dhProc")),
            # No official document gives such a page for notes of the test environment.
            verification_url=(
                PUBLIC_PAGE + self.key if environment is Environment.PRODUCTION else None
            ),
            withheld=self.withheld(),
        )

    def withheld(self) -> tuple[Withheld, ...]:
        """What the note says the customer keeps back, in Sefin's own numbers."""
        if self.dps is None:
            return ()

        def amount(element: etree._Element, path: str) -> Decimal:
            path = "/".join(f"{{{NAMESPACE}}}{name}" for name in path.split("/"))
            return Decimal(element.findtext(path) or 0)

        taxes = "valores/trib/tribFed/"
        competence = date.fromisoformat(self.dps.findtext(f"{{{NAMESPACE}}}dCompet") or "")
        federal = (
            ("IRRF", amount(self.dps, taxes + "vRetIRRF")),
            (social_name(competence), amount(self.dps, taxes + "vRetCSLL")),
            ("INSS", amount(self.dps, taxes + "vRetCP")),
        )
        # The total has the federal ones and, when it is withheld, the ISS.
        total = amount(self.root, "infNFSe/valores/vTotalRet")
        city = total - sum(each for _, each in federal)
        return tuple(
            Withheld(tax, each, "BRL") for tax, each in (("ISS", city), *federal) if each > 0
        )


@dataclass(frozen=True)
class _Ending:
    """The event that ended a note, as received."""

    kind: str
    at: datetime
    content: bytes


def _parsed(document: bytes) -> etree._Element:
    try:
        return etree.fromstring(document, parser())
    except etree.XMLSyntaxError as error:
        raise ValueError("the document in the answer isn't XML") from error


def _dps_path(identifier: str) -> str:
    """Where to ask about a DPS: by its id without the prefix, or it is E2400."""
    return f"/dps/{identifier.removeprefix('DPS')}"


def _moment(value: str | None) -> datetime:
    if not value:
        raise ValueError("no date in the answer")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("a date with no time zone in the answer")
    return moment


def _note(answer: Mapping[str, Any], key: str | None = None) -> _Note:
    """The note in an answer, held to what was asked for. Raises `ValueError`."""
    found = answer.get("chaveAcesso") or key
    if not isinstance(found, str) or not _ACCESS_KEY.fullmatch(found) or key not in (None, found):
        raise ValueError("not the note asked for")
    content = unpack(answer.get("nfseXmlGZipB64"))
    root = _parsed(content)
    note = _Note(found, content, root)
    info = root.find(f"{{{NAMESPACE}}}infNFSe")
    if info is None or info.get("Id") != f"NFS{found}":
        raise ValueError("not the note asked for")
    note.state(Environment.TEST)  # it has a date to show
    return note


def _event_time(content: bytes, key: str) -> datetime:
    info = _parsed(content).find(f"{{{NAMESPACE}}}infEvento")
    if info is None or not (info.get("Id") or "").startswith(f"EVT{key}"):
        raise ValueError("not an event of this note")
    return _moment(info.findtext(f"{{{NAMESPACE}}}dhProc"))


def _declared(info: etree._Element) -> bytes:
    """What a DPS says and which request it is, apart from when it was written."""
    alone = etree.fromstring(etree.tostring(info, with_tail=False), parser())
    for moment in alone.findall(f"{{{NAMESPACE}}}dhEmi"):
        alone.remove(moment)
    return etree.tostring(alone, method="c14n")


class NfseNacional(FiscalIssuer):
    spec: ClassVar[IssuerSpec] = IssuerSpec(
        key="nfse-nacional",
        name="NFS-e nacional",
        jurisdiction="BR",
        document_type="nfse",
        document_name="NFS-e",
        kinds=("service",),
        environments=(Environment.TEST, Environment.PRODUCTION),
        config_fields=_fields(),
        can_cancel=True,
        can_check=True,
        item_codes=(
            "service_code",
            "municipal_service_code",
            "nbs",
            "tax_class",
            "operation_code",
        ),
        # Up to 49999 is for a company's own software (E0010), and series 1 is
        # what the one it used before most likely had.
        series="900",
    )

    def __init__(
        self, hosts: Mapping[Environment, Hosts] | None = None, trust: str | None = None
    ) -> None:
        """Both are for the tests' simulator: no setting reaches them."""
        self._hosts = hosts or HOSTS
        self._trust = trust

    # --- offline -----------------------------------------------------------------

    def validate(self, account: Account, request: IssueRequest) -> tuple[MissingField, ...]:
        unsealed = tuple(
            MissingField(f"config.{field.key}", MESSAGES + field.key)
            for field in self.spec.config_fields
            if field.is_sealed and not account.sealed.get(field.key)
        )
        return unsealed + missing_data(account, request, self._now())

    def check_credentials(
        self, sealed: Mapping[str, Any], tax_ids: Mapping[str, str]
    ) -> Mapping[str, CredentialInfo]:
        _, info = self._open(sealed, tax_ids.get("cnpj"))
        return {"certificate": info}

    def options(self, key: str, query: str, config: Mapping[str, Any]) -> tuple[Option, ...]:
        return code_options(key, query, config)

    def lasting(self, codes: Mapping[str, str]) -> Mapping[str, str]:
        if codes.get("tax_class") not in EXPORT_CLASSES:
            return codes
        # What one customer abroad doesn't pay, the next one here does.
        return {k: v for k, v in codes.items() if k not in ("tax_class", "operation_code")}

    def applied(self, account: Account, request: IssueRequest) -> Mapping[str, str]:
        return applied(account, request, self._now())

    def withheld(self, account: Account, request: IssueRequest) -> tuple[Withheld, ...]:
        return withheld(account, request, self._now())

    def locator(self, account: Account, request: IssueRequest) -> str | None:
        return build_dps(account, request, self._now())[0].get("Id")

    # --- online ------------------------------------------------------------------

    async def issue(self, account: Account, request: IssueRequest) -> DocumentState:
        if missing := self.validate(account, request):
            raise MissingData(missing)
        cnpj = request.document.issuer.tax_ids.get("cnpj")
        certificate, _ = self._open(account.sealed, cnpj)
        dps = build_dps(account, request, self._now())
        signed = sign(dps, certificate)
        check_schema(signed)
        async with self._client(account, certificate) as client:
            try:
                answer = await client.send("/nfse", {"dpsXmlGZipB64": pack(signed)})
            except Refused as refused:
                if _ALREADY_ISSUED not in {each.code for each in refused.refusals}:
                    raise
                # An attempt that did arrive, or a number someone else used.
                state = await self._made_from(client, dps[0], account.environment)
                if state is None:
                    raise Refused(refused.refusals, number_taken=True) from None
                return state
        try:
            note = _note(answer)
            if note.dps is None or note.dps.get("Id") != dps[0].get("Id"):
                raise ValueError("a note of another document")
        except ValueError as error:
            # It was issued. Asking again reads it from the other end.
            raise UnknownOutcome("Sefin's answer can't be read.") from error
        return note.state(account.environment)

    async def consult(self, account: Account, reference: DocumentReference) -> DocumentState:
        async with self._client(account) as client:
            try:
                key = await self._key(client, reference)
            except NotFound:
                return DocumentState(DocumentStatus.NOT_FOUND)
            note = await self._read(client, key)
            if not reference.external_id and not note.is_from(reference.request_id):
                # Something else used the number, so this one never arrived.
                return DocumentState(DocumentStatus.NOT_FOUND)
            return await self._standing(client, note, account.environment)

    async def cancel(self, account: Account, request: CancelRequest) -> DocumentState:
        certificate, _ = self._open(account.sealed, None)
        async with self._client(account, certificate) as client:
            try:
                key = await self._key(client, request.reference)
            except NotFound:
                raise Refused((Refusal("404", "This NFS-e doesn't exist."),)) from None
            event = cancellation(
                key, account.environment, request.reason, request.reason_code, self._now()
            )
            signed = sign(event, certificate)
            check_schema(signed, "pedRegEvento")
            refusal: Refused | None = None
            try:
                await client.send(
                    f"/nfse/{key}/eventos", {"pedidoRegistroEventoXmlGZipB64": pack(signed)}
                )
            except Refused as refused:
                codes = {each.code for each in refused.refusals}
                if not codes & {SAME_EVENT, OTHER_EVENT}:
                    raise
                refusal = refused if SAME_EVENT not in codes else None
            # Some event is in. What the note is now comes from Sefin as well.
            try:
                state = await self._standing(
                    client, await self._read(client, key), account.environment
                )
            except (Unavailable, Refused, InvalidCredential) as error:
                raise UnknownOutcome("The cancellation wasn't confirmed.") from error
        if state.status is not DocumentStatus.CANCELLED:
            if refusal is not None:
                raise refusal
            raise UnknownOutcome("The cancellation wasn't confirmed.")
        return state

    async def files(
        self, account: Account, reference: DocumentReference
    ) -> tuple[IssuedFile, ...]:
        async with self._client(account) as client:
            try:
                note = await self._read(client, await self._key(client, reference))
                ended = await self._ending(client, note)
            except NotFound:
                raise Refused((Refusal("404", "This NFS-e doesn't exist."),)) from None
        try:
            pdf = render(note.content, _WATERMARKS[ended.kind] if ended else None)
        except ValueError as error:
            raise Unavailable("The note can't be read.") from error
        files = (
            IssuedFile(FileFormat.XML, f"{note.key}.xml", "application/xml", note.content),
            IssuedFile(FileFormat.PDF, f"{note.key}.pdf", "application/pdf", pdf),
        )
        if ended is None:
            return files
        name = f"{note.key}-cancelamento.xml"
        event = IssuedFile(FileFormat.CANCELLATION, name, "application/xml", ended.content)
        return (*files, event)

    async def check(
        self, account: Account, tax_ids: Mapping[str, str]
    ) -> tuple[MissingField, ...]:
        """Whether Sefin takes the certificate and the city's companies issue here."""
        municipality = str(account.config.get("municipality") or "")
        if not re.fullmatch(r"[0-9]{7}", municipality):
            return (MissingField("config.municipality", MESSAGES + "municipality"),)
        cnpj = tax_ids.get("cnpj")
        if not cnpj:
            return (MissingField("issuer.tax_ids", MESSAGES + "ownCnpj"),)
        certificate, _ = self._open(account.sealed, cnpj)
        # A DPS that can't exist: only who has an accepted certificate is told so.
        nothing = dps_id(municipality, cnpj, "0", 0)
        async with self._client(account, certificate) as client:
            try:
                await client.find(_dps_path(nothing))
            except (NotFound, Refused):
                pass  # Either way the certificate was taken.
        city = await self.city(account, municipality)
        if city.issues_here:
            return ()
        message = "cityIssuesElsewhere" if city.joined else "cityNotJoined"
        return (MissingField("config.municipality", MESSAGES + message),)

    async def city(self, account: Account, municipality: str) -> City:
        """Whether the companies of a city issue here. A city with no agreement doesn't."""
        async with self._client(account) as client:
            try:
                answer = await client.parameter(f"/{int(municipality):07d}/convenio")
            except NotFound:
                return City(joined=False, issues_here=False)
        agreed = answer.get("parametrosConvenio")
        if not isinstance(agreed, dict):
            raise Unavailable("The city's parameters can't be read.")
        return City(
            joined=agreed.get("aderenteAmbienteNacional") == 1,
            issues_here=agreed.get("aderenteEmissorNacional") == 1,
        )

    async def iss_rate(
        self,
        account: Account,
        municipality: str,
        service_code: str,
        competence: date,
        municipal_service_code: str = "000",
    ) -> Decimal | None:
        """The ISS rate a city charges for a service in a period, if it set one."""
        digits = re.sub(r"[^0-9]", "", service_code)
        if not re.fullmatch(r"[0-9]{6}", digits) or not re.fullmatch(
            r"[0-9]{3}", municipal_service_code
        ):
            raise ValueError("not a service code")
        code = ".".join((digits[:2], digits[2:4], digits[4:], municipal_service_code))
        path = f"/{int(municipality):07d}/{code}/{competence.isoformat()}T00:00:00/aliquota"
        async with self._client(account) as client:
            try:
                answer = await client.parameter(path)
            except NotFound:
                return None
        rates = answer.get("aliquotas")
        found = rates.get(code) if isinstance(rates, dict) else None
        for rate in found if isinstance(found, list) else ():
            if isinstance(rate, dict) and rate.get("Aliq") is not None:
                return Decimal(str(rate["Aliq"]))
        return None

    # --- shared ------------------------------------------------------------------

    def _now(self) -> datetime:
        return datetime.now(timezone.utc) - _CLOCK_SKEW

    def _open(
        self, sealed: Mapping[str, Any], cnpj: str | None
    ) -> tuple[Certificate, CredentialInfo]:
        for key in ("certificate", "password"):
            if not sealed.get(key):
                raise InvalidCredential("This is missing.", reason="missing", field=key)
        try:
            return open_company_certificate(sealed["certificate"], sealed["password"], cnpj)
        except InvalidCredential as error:
            wrong_password = error.reason == "wrong_password"
            error.field = "password" if wrong_password else "certificate"
            raise

    def _client(self, account: Account, certificate: Certificate | None = None) -> Client:
        if certificate is None:
            certificate, _ = self._open(account.sealed, None)
        return Client(self._hosts[account.environment], tls_context(certificate, self._trust))

    async def _key(self, client: Client, reference: DocumentReference) -> str:
        """The note's access key. Raises `NotFound` when there is no note."""
        if reference.external_id:
            if not _ACCESS_KEY.fullmatch(reference.external_id):
                raise ValueError("not an access key")
            return reference.external_id
        if not _DPS_ID.fullmatch(reference.locator or ""):
            raise ValueError("an NFS-e is found by its access key or by the DPS it came from")
        key = (await client.find(_dps_path(reference.locator or ""))).get("chaveAcesso")
        if not isinstance(key, str) or not _ACCESS_KEY.fullmatch(key):
            raise Unavailable("Sefin's answer can't be read.")
        return key

    async def _read(self, client: Client, key: str) -> _Note:
        try:
            return _note(await client.find(f"/nfse/{key}"), key)
        except NotFound:
            # It was issued: its key exists. Never to be taken for the opposite.
            raise Unavailable("Sefin doesn't show this NFS-e.") from None
        except ValueError as error:
            raise Unavailable("Sefin's answer can't be read.") from error

    async def _standing(
        self, client: Client, note: _Note, environment: Environment
    ) -> DocumentState:
        """The note's own state: issued, unless an event ended it."""
        state = note.state(environment)
        ended = await self._ending(client, note)
        if ended is None:
            return state
        return replace(state, status=DocumentStatus.CANCELLED, cancelled_at=ended.at)

    async def _ending(self, client: Client, note: _Note) -> _Ending | None:
        """The event that ended the note. None if none did."""
        for kind in ENDINGS:
            try:
                answer = await client.find(f"/nfse/{note.key}/eventos/{kind}/1")
                content = unpack_event(answer)
                return _Ending(kind, _event_time(content, note.key), content)
            except NotFound:
                continue
            except Refused:
                # A kind a company may not ask about isn't a reason to know nothing.
                if kind == CANCELLATION:
                    raise
                continue
            except ValueError as error:
                raise Unavailable("Sefin's answer can't be read.") from error
        return None

    async def _made_from(
        self, client: Client, declared: etree._Element, environment: Environment
    ) -> DocumentState | None:
        """The note a DPS already made. None if that one says something else."""
        reference = DocumentReference("", "", 0, locator=declared.get("Id"))
        try:
            note = await self._read(client, await self._key(client, reference))
            if note.dps is None or _declared(note.dps) != _declared(declared):
                return None
            return await self._standing(client, note, environment)
        except (NotFound, Unavailable, InvalidCredential, Refused) as error:
            raise UnknownOutcome("Which note this DPS made isn't known.") from error
