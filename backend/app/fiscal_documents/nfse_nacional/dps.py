"""The DPS, layout 1.02: the declaration an NFS-e is issued from.

One pass reads the invoice and writes the document. What it can't find or knows
Sefin would refuse becomes a `MissingField`, so a person sees everything at once
and before anything is sent. The codes in the comments (E0162) are Sefin's
refusals, from sheet "RN DPS_NFS-e 1.02" of annex I:
https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-i-sefin-adn-dps-nfse-snnfse-v1-02-20261210.xlsx

What depends on a city's parameters or on tables kept by the government is left
to Sefin. The choices made here are in ADR 0111. Another layout gets a module
of its own: this one never learns a second version.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from lxml import etree

from app.fiscal.validators import normalise_upper_alnum, validate_br_cnpj, validate_br_cpf
from app.fiscal_documents.contract import (
    Account,
    Environment,
    IssueRequest,
    MissingData,
    MissingField,
    NotSupported,
    Party,
    Withheld,
)
from app.fiscal_documents.nfse_nacional.codes import EXPORT_CLASSES
from app.fiscal_documents.nfse_nacional.currencies import CURRENCY_CODES
from app.fiscal_documents.nfse_nacional.reform import (
    consumption_tax_allowed,
    consumption_tax_required,
)
from app.fiscal_documents.nfse_nacional.text import to_latin
from app.fiscal_documents.nfse_nacional.withholding import social_codes, social_name, social_rate

NAMESPACE = "http://www.sped.fazenda.gov.br/nfse"
VERSION = "1.02"

#: Brazil has had no daylight saving since 2019. The layout takes whole hours.
BRASILIA = timezone(timedelta(hours=-3))
_CENTS = Decimal("0.01")
_TOO_MUCH = 10**15
MESSAGES = "fiscalDocuments.nfse.missing."

_EMAIL = re.compile(r"[!-?A-~]+@[!-?A-~]+\.[!-?A-~]+")
#: Characters XML has no way to carry.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_COUNTRY = re.compile(r"[A-Z]{2}")
_SERIES = re.compile(r"[0-9]{1,5}")
_LAST_SERIES = 49999  # E0010
_LAST_NUMBER = 10**15 - 1

#: Tax situations with no tax to work out, so with no operation code (E0859, E0860).
#: https://dfe-portal.svrs.rs.gov.br/DFE/ClassificacaoTributaria
_UNTAXED = ("400", "410", "820")
#: Operations taxed where the customer is, so they need a national address
#: (E0239, E0243). From annex C.
_AT_THE_CUSTOMERS = frozenset(
    "010103 010106 030102 030103 050102 050103 100101 100102 100201 100301 "
    "100302 100401 100501 100502 100601".split()
)
#: Services that need a construction site (E0370) or an event (E0390), or that
#: carry no ISS (E0532, E0309). An invoice has nowhere to say any of it.
_UNSUPPORTED_SERVICES = (
    "070201", "070202", "070401", "070501", "070502", "070601", "070602", "070701",
    "070801", "071701", "071901", "141403", "141404", "12", "1710", "99",
)  # fmt: skip

_REGIMES = {"normal": "1", "mei": "2", "simples": "3"}
_TAXED, _EXPORT = "1", "3"
#: Tax ids that aren't a foreign customer's own.
_BRAZILIAN_IDS = ("cnpj", "cpf", "ie", "im")


def missing_data(
    account: Account, request: IssueRequest, now: datetime
) -> tuple[MissingField, ...]:
    """Everything still to fill in, without building anything to send."""
    draft = _Draft(account, request, now)
    draft.write()
    return tuple(draft.missing.values())


def build_dps(account: Account, request: IssueRequest, now: datetime) -> etree._Element:
    """The document, unsigned. Raises `MissingData` if anything is missing."""
    draft = _Draft(account, request, now)
    root = draft.write()
    if draft.missing:
        raise MissingData(tuple(draft.missing.values()))
    return root


def dps_id(municipality: str, cnpj: str, series: str, number: int) -> str:
    """What Sefin knows the document by, before and after it is issued (E0004)."""
    return f"DPS{municipality}2{cnpj}{series.zfill(5)}{number:015d}"


def written_by(request_id: str) -> str:
    """`verAplic`, free text: Securo, and which of its requests this one is.

    The number alone doesn't tell: the company's other workspace, or Securo
    installed again, may have used it, even for a document that says the same.
    """
    return f"Securo-{hashlib.sha256(request_id.encode()).hexdigest()[:13]}"


def add(parent: etree._Element, name: str, text: str | None = None) -> etree._Element:
    child = etree.SubElement(parent, f"{{{NAMESPACE}}}{name}")
    child.text = text
    return child


def _digits(value: Any) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def _written(value: Any) -> str:
    return "" if value is None else _NOT_XML.sub("", str(value)).strip()


def _number(value: Any) -> Decimal | None:
    try:
        number = Decimal(_written(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _valid_cnpj(value: str) -> bool:
    try:
        return validate_br_cnpj(value) is None
    except ValueError:
        # Letters, allowed since July 2026: its check digits are Sefin's to check.
        return re.fullmatch(r"[0-9A-Z]{12}[0-9]{2}", value) is not None


def applied(account: Account, request: IssueRequest, now: datetime) -> dict[str, str]:
    """What the document says by itself, by `details` key."""
    draft = _Draft(account, request, now)
    draft.write()
    return {key: value for key, value in draft.used.items() if value}


def withheld(account: Account, request: IssueRequest, now: datetime) -> tuple[Withheld, ...]:
    """What the customer keeps back."""
    draft = _Draft(account, request, now)
    draft.write()
    return tuple(draft.kept_back)


class _Draft:
    def __init__(self, account: Account, request: IssueRequest, now: datetime):
        if request.replaces:
            raise NotSupported("Replacing an NFS-e is not supported.")
        if not _SERIES.fullmatch(request.series) or int(request.series) > _LAST_SERIES:
            raise ValueError(f"not a DPS series: {request.series!r}")
        if not 1 <= request.number <= _LAST_NUMBER:
            raise ValueError(f"not a DPS number: {request.number}")
        self.account = account
        self.request = request
        self.document = request.document
        self.config = account.config
        self.details = request.document.details
        self.now = now.astimezone(BRASILIA)
        self.missing: dict[str, MissingField] = {}
        self.used: dict[str, str | None] = {}
        self.kept_back: list[Withheld] = []

        # What more than one group depends on.
        self.competence = self.document.competence_date or self.document.issue_date
        self.regime = self._choice("config.tax_regime", _written(self.config.get("tax_regime")))
        self.simples_regime = _written(self.config.get("simples_regime")) or "1"
        self.city = self._city("config.municipality", self.config)
        self.customer_country = self._country("counterparty.details.country") or "BR"
        self.service_country = self._country("details.service_country")
        self.treatment = self._treatment()
        self.withheld = self.details.get("iss_withheld") is True
        self.special_regime = self._special_regime()
        self.tax_class, self.operation = self._consumption_tax()

    # --- reading ---------------------------------------------------------------

    def _miss(self, field: str, message: str) -> None:
        self.missing.setdefault(field, MissingField(field, MESSAGES + message))

    def _choice(self, field: str, value: str) -> str | None:
        if value in _REGIMES:
            return value
        self._miss(field, "taxRegime")
        return None

    def _city(self, field: str, source: Mapping[str, Any]) -> str:
        code = _written(source.get("municipality"))
        if not re.fullmatch(r"[0-9]{7}", code):
            self._miss(field, "municipality")
        return code

    def _country(self, field: str) -> str | None:
        party = field.startswith("counterparty")
        source = self.document.counterparty.details if party else self.details
        code = _written(source.get(field.rsplit(".", 1)[1])).upper()
        if not code or code == "BR":
            return None
        if not _COUNTRY.fullmatch(code):
            self._miss(field, "country")
        return code

    def _treatment(self) -> str:
        choice = _written(self.details.get("iss_treatment"))
        if choice in ("taxed", "export"):
            return _TAXED if choice == "taxed" else _EXPORT
        # Only the person knows where the result of the work shows up.
        if choice or self.is_abroad:
            self._miss("details.iss_treatment", "issTreatment")
        return _TAXED

    @property
    def is_abroad(self) -> bool:
        return self.customer_country != "BR" or self.service_country is not None

    def _special_regime(self) -> str:
        chosen = _written(self.config.get("special_regime")) or "0"
        if not re.fullmatch(r"[0-69]", chosen):
            self._miss("config.special_regime", "specialRegime")
        # E0174, E0175, E0172
        in_das = self.regime == "simples" and self.simples_regime == "1"
        return "0" if self.regime == "mei" or in_das or self.treatment != _TAXED else chosen

    def _belongs(self, codes: Mapping[str, Any]) -> bool:
        """Whether codes kept somewhere are of the service being declared.

        The ones of another service would make a valid document that is wrong.
        """
        firsts = [item.fiscal_refs for item in self.document.items[:1]]
        for source in (self.details, *firsts, self.config):
            if declared := _digits(source.get("service_code")):
                return _digits(codes.get("service_code")) in ("", declared)
        return True

    def _code(self, key: str, length: int, message: str, required: bool = True) -> str | None:
        """A code of the service: this document's, the item's or the workspace's."""
        field, value = f"details.{key}", _written(self.details.get(key))
        if not value:
            answered = key != "service_code" and _written(self.details.get("service_code"))
            found = [
                _written(item.fiscal_refs.get(key))
                if not answered or self._belongs(item.fiscal_refs)
                else ""
                for item in self.document.items
            ]
            default = _written(self.config.get(key)) if self._belongs(self.config) else ""
            codes = [_digits(each) or _digits(default) for each in found]
            for index, code in enumerate(codes):
                # One document declares one service.
                if code != codes[0]:
                    self._miss(f"items.{index}.fiscal_refs.{key}", "oneService")
            if found and found[0]:
                field, value = f"items.0.fiscal_refs.{key}", found[0]
            elif default or not answered:
                field, value = f"config.{key}", default
        code = _digits(value)
        if len(code) == length:
            self.used[key] = code
            return code
        if value or required:
            self._miss(field, message)
        return None

    def _consumption_tax(self) -> tuple[str | None, str | None]:
        """The class and the operation code for IBS and CBS, where they apply."""
        if not consumption_tax_allowed(self.competence):
            return None, None
        required = consumption_tax_required(self.competence)
        tax_class = self._code("tax_class", 6, "taxClass", required)
        said = bool(_digits(self.details.get("tax_class")))
        if tax_class and not said and (tax_class in EXPORT_CLASSES) is not self.is_abroad:
            # Kept from a sale on the other side of the border: a valid
            # document that pays the wrong tax.
            self._miss("details.tax_class", "taxClassAbroad" if self.is_abroad else "taxClass")
        if tax_class is None or tax_class.startswith(_UNTAXED):
            return tax_class, None
        operation = self._code("operation_code", 6, "operationCode")
        if operation in _AT_THE_CUSTOMERS and self.customer_country != "BR":
            self._miss("details.tax_class", "taxClassAbroad")
        return tax_class, operation

    def _text(
        self, field: str, value: Any, limit: int, message: str, default: str | None = None
    ) -> str | None:
        text, lost = to_latin(_written(value))
        text = text if field == "details.description" else text.replace("\n", " ")
        if lost:
            self._miss(field, "unreadableText")
        elif len(text) > limit:
            self._miss(field, "tooLong")
        elif not text and default is None:
            self._miss(field, message)
        return text or default

    def _percentage(self, field: str, message: str, highest: str = "100") -> str | None:
        """Two decimals, as written: rounding a rate would change the tax."""
        at, key = field.rsplit(".", 1)
        sources = {"config": self.config, "details": self.details}
        rate = _number(sources.get(at, self.document.counterparty.details).get(key))
        if rate is None or not 0 <= rate <= Decimal(highest) or rate != rate.quantize(_CENTS):
            self._miss(field, message)
            return None
        return f"{rate:.2f}"

    # --- writing ---------------------------------------------------------------

    def write(self) -> etree._Element:
        request = self.request
        cnpj = self._own_cnpj()
        nsmap: Any = {None: NAMESPACE}
        root = etree.Element(f"{{{NAMESPACE}}}DPS", nsmap=nsmap, versao=VERSION)
        info = add(root, "infDPS")
        info.set("Id", dps_id(self.city, cnpj, request.series, request.number))
        add(info, "tpAmb", "1" if self.account.environment is Environment.PRODUCTION else "2")
        add(info, "dhEmi", self.now.isoformat(timespec="seconds"))
        add(info, "verAplic", written_by(request.request_id))
        add(info, "serie", request.series)
        add(info, "nDPS", str(request.number))
        if self.competence > self.now.date():  # E0015
            self._miss("competence_date", "futureDate")
        add(info, "dCompet", self.competence.isoformat())
        add(info, "tpEmit", "1")
        add(info, "finNFSe", "0")
        add(info, "cLocEmi", self.city)
        self._provider(info, cnpj)
        self._customer(info, cnpj)
        add(info, "indDest", "0")
        self._service(info)
        price, discount = self._amounts()
        values = add(info, "valores")
        add(add(values, "vServPrest"), "vServ", str(price))
        if discount:
            add(add(values, "vDescCondIncond"), "vDescIncond", str(discount))
        self._taxes(add(values, "trib"), price - discount)
        if self.tax_class:
            group = add(info, "IBSCBS")
            if self.operation:
                add(group, "cIndOp", self.operation)
            tax = add(add(group, "valores"), "trib")
            add(tax, "CST", self.tax_class[:3])  # E0959
            add(tax, "cClassTrib", self.tax_class)
        return root

    def _own_cnpj(self) -> str:
        cnpj = normalise_upper_alnum(self.document.issuer.tax_ids.get("cnpj") or "")
        if not _valid_cnpj(cnpj):
            self._miss("issuer.tax_ids", "ownCnpj")
        return cnpj

    def _provider(self, info: etree._Element, cnpj: str) -> None:
        # Its name and address come from the government's registry: sending
        # them is refused (E0121, E0128).
        issuer = self.document.issuer
        provider = add(info, "prest")
        add(provider, "CNPJ", cnpj)
        # Only for a company in the city's registry of taxpayers (E0116, E0120).
        if self.config.get("send_municipal_registration") is True:
            registration = normalise_upper_alnum(issuer.tax_ids.get("im") or "")
            if not 1 <= len(registration) <= 15:
                self._miss("issuer.tax_ids", "ownRegistration")
            add(provider, "IM", registration)
        self._contact(provider, issuer)
        regime = add(provider, "regTrib")
        add(regime, "opSimpNac", _REGIMES.get(self.regime or "", ""))
        if self.regime == "simples":  # E0162, E0166
            if self.simples_regime not in ("1", "2", "3"):
                self._miss("config.simples_regime", "simplesRegime")
            add(regime, "regApTribSN", self.simples_regime)
        add(regime, "regEspTrib", self.special_regime)

    def _contact(self, parent: etree._Element, party: Party) -> None:
        """Optional in the layout, so one it would refuse is left out."""
        phone = _digits(party.details.get("phone"))
        if 6 <= len(phone) <= 20:
            add(parent, "fone", phone)
        email = _written(party.email)
        if len(email) <= 80 and _EMAIL.fullmatch(email):  # E0247
            add(parent, "email", email)

    def _customer(self, info: etree._Element, own_cnpj: str) -> None:
        party = self.document.counterparty
        customer = add(info, "toma")
        if self.customer_country != "BR":
            self._foreign_id(customer, party)
            needs_address = True
        else:
            needs_address = self._brazilian_id(customer, party, own_cnpj)
        # E0233
        name = self._text("counterparty.name", party.legal_name or party.name, 300, "customerName")
        add(customer, "xNome", name)
        details = party.details
        parts = ("street", "district", "municipality", "postal_code")
        complete = all(_written(details.get(part)) for part in parts)
        if needs_address or complete:
            self._address(add(customer, "end"), details)
        self._contact(customer, party)

    def _brazilian_id(self, customer: etree._Element, party: Party, own_cnpj: str) -> bool:
        """Writes it and says whether the address is needed too."""
        cnpj = normalise_upper_alnum(party.tax_ids.get("cnpj") or "")
        cpf = _digits(party.tax_ids.get("cpf"))
        if cnpj:
            if not _valid_cnpj(cnpj):
                self._miss("counterparty.tax_ids", "customerTaxId")
            elif cnpj == own_cnpj:  # E0202
                self._miss("counterparty.tax_ids", "customerIsYou")
            add(customer, "CNPJ", cnpj)
            return True  # E0235
        if not cpf or validate_br_cpf(cpf) is not None:  # E0206
            self._miss("counterparty.tax_ids", "customerTaxId")
        add(customer, "CPF", cpf)
        # E0237, E0241 and E0239, E0243
        return self.withheld or self.operation in _AT_THE_CUSTOMERS

    def _foreign_id(self, customer: etree._Element, party: Party) -> None:
        own = (value for kind, value in party.tax_ids.items() if kind not in _BRAZILIAN_IDS)
        number = _written(party.details.get("foreign_tax_id")) or next(own, "")
        reason = _written(party.details.get("no_tax_id_reason"))
        if number:
            field = "counterparty.tax_ids"
            add(customer, "NIF", self._text(field, number, 40, "foreignTaxId"))
            return
        # 1, the country exempts this customer; 2, it has no such number (E0226).
        if reason not in ("1", "2"):
            self._miss("counterparty.tax_ids", "foreignTaxId")
        add(customer, "cNaoNIF", reason)

    def _address(self, address: etree._Element, details: Mapping[str, Any]) -> None:
        at = "counterparty.details."

        def part(name: str, limit: int, message: str, default: str | None = None) -> str | None:
            return self._text(at + name, details.get(name), limit, message, default)

        # The layout has no optional parts: what an address abroad doesn't have
        # goes as a dash.
        gap = None
        if self.customer_country == "BR":
            national = add(address, "endNac")
            add(national, "cMun", self._city(at + "municipality", details))
            postal_code = _digits(details.get("postal_code"))
            if len(postal_code) != 8:
                self._miss(at + "postal_code", "postalCode")
            add(national, "CEP", postal_code)
        else:
            gap = "-"
            foreign = add(address, "endExt")
            add(foreign, "cPais", self.customer_country)
            add(foreign, "cEndPost", part("postal_code", 11, "postalCode", gap))
            add(foreign, "xCidade", part("city", 60, "city"))
            add(foreign, "xEstProvReg", part("region", 60, "region", gap))
        add(address, "xLgr", part("street", 255, "street"))
        add(address, "nro", part("number", 60, "number", "S/N"))
        complement = part("complement", 156, "complement", "")
        if complement:
            add(address, "xCpl", complement)
        add(address, "xBairro", part("district", 60, "district", gap))

    def _service(self, info: etree._Element) -> None:
        service = add(info, "serv")
        place = add(service, "locPrest")
        if self.service_country:
            add(place, "cPaisPrestacao", self.service_country)
            self.used["service_country"] = self.service_country
        else:
            here = _written(self.details.get("service_municipality")) or self.city
            if here != self.city and not re.fullmatch(r"[0-9]{7}", here):
                self._miss("details.service_municipality", "municipality")
            self.used["service_municipality"] = here
            add(place, "cLocPrestacao", here)
        codes = add(service, "cServ")
        national = self._code("service_code", 6, "serviceCode")
        if national and national.startswith(_UNSUPPORTED_SERVICES):
            self._miss(self._source("service_code"), "serviceNotSupported")
        add(codes, "cTribNac", national)
        municipal = self._code("municipal_service_code", 3, "municipalServiceCode", False)
        if municipal:
            add(codes, "cTribMun", municipal)
        # E0316, E0318, E0322
        needs_nbs = self.tax_class is not None or self.treatment == _EXPORT
        required = needs_nbs or consumption_tax_required(self.competence)
        nbs = self._code("nbs", 9, "nbs", required)
        if nbs:
            add(codes, "cNBS", nbs)
        add(codes, "xDescServ", self._description())
        if self.is_abroad or self.treatment == _EXPORT:  # E0330
            self._foreign_trade(add(service, "comExt"))

    def _source(self, key: str) -> str:
        """Where the code in use was written."""
        if _written(self.details.get(key)):
            return f"details.{key}"
        items = self.document.items
        if items and _written(items[0].fiscal_refs.get(key)):
            return f"items.0.fiscal_refs.{key}"
        return f"config.{key}"

    def _description(self) -> str | None:
        written = _written(self.details.get("description"))
        joined = "\n".join(item.description for item in self.document.items)
        text = self._text("details.description", written or joined, 2000, "description")
        self.used["description"] = text
        return text

    def _foreign_trade(self, trade: etree._Element) -> None:
        # Across the border, unless told otherwise. Work done abroad has several
        # answers, so there it is asked.
        mode = _written(self.details.get("service_mode"))
        if not mode and not self.service_country:
            mode = "1"
        if mode not in ("1", "2", "3", "4", "5"):
            self._miss("details.service_mode", "serviceMode")
        add(trade, "mdPrestacao", mode)
        relationship = _written(self.details.get("relationship")) or "0"
        if relationship not in ("0", "1", "2", "3", "4", "5", "6"):
            self._miss("details.relationship", "relationship")
        add(trade, "vincPrest", relationship)
        currency = CURRENCY_CODES.get(self.document.currency.upper())
        if currency is None:
            self._miss("currency", "currency")
        add(trade, "tpMoeda", currency)
        add(trade, "vFatura", str(self.document.total.quantize(_CENTS)))
        # No support program, no goods crossing the border, nothing to report
        # to the trade ministry.
        add(trade, "mecAFComexP", "01")
        add(trade, "mecAFComexT", "01")
        add(trade, "movTempBens", "1")
        add(trade, "mdic", "0")

    def _amounts(self) -> tuple[Decimal, Decimal]:
        """Price and discount in reais, to the cent, half to even."""
        document = self.document
        rate: Decimal | None = Decimal(1)
        if document.currency.upper() != "BRL":
            rate = _number(self.details.get("exchange_rate"))
            if rate is None or rate <= 0:
                self._miss("details.exchange_rate", "exchangeRate")
                rate = Decimal(1)
        # The rate alone first: one with a huge exponent can't even be multiplied.
        if rate >= _TOO_MUCH or document.subtotal * rate >= _TOO_MUCH:
            self._miss("total", "tooLarge")
            rate = Decimal(0)
        price = (document.subtotal * rate).quantize(_CENTS)
        discount = (document.discount * rate).quantize(_CENTS)
        if price <= 0:
            self._miss("total", "nothingToDeclare")
        elif not 0 <= discount < price:
            self._miss("discount", "discount")
        # ISS is inside the price. A tax added on top has no place in here.
        if document.tax_total:
            self._miss("tax_total", "taxOnTop")
        return price, discount

    def _taxes(self, taxes: etree._Element, base: Decimal) -> None:
        city = add(taxes, "tribMun")
        add(city, "tribISSQN", self.treatment)
        if self.treatment == _EXPORT and not self.service_country:  # E0590, E0591
            result = _written(self.details.get("result_country")).upper() or self.customer_country
            if not _COUNTRY.fullmatch(result) or result == "BR":
                self._miss("details.result_country", "resultCountry")
            add(city, "cPaisResult", result)
        rate = self._withholding()
        add(city, "tpRetISSQN", "2" if self.withheld else "1")
        if rate:
            add(city, "pAliq", rate)
        if self.withheld:
            self._keep_back("ISS", self._share(base, Decimal(rate)) if rate else None)
        self._federal(taxes, base)
        if base > 0 and sum(each.amount or 0 for each in self.kept_back) >= base:  # E0428
            self._miss("counterparty.details.federal_withholding", "nothingLeft")

        total = add(taxes, "totTrib")
        if self.regime == "mei":  # E0710
            add(total, "indTotTrib", "0")
        elif self.regime == "simples":  # E0712
            add(total, "pTotTribSN", self._percentage("config.simples_rate", "taxShare", "99.99"))
        elif self.regime == "normal":  # E0713
            shares = add(total, "pTotTrib")
            for name, key in (("Fed", "federal"), ("Est", "state"), ("Mun", "municipal")):
                share = self._percentage(f"config.{key}_tax_share", "taxShare")
                add(shares, f"pTotTrib{name}", share)

    @staticmethod
    def _share(base: Decimal, rate: Decimal) -> Decimal:
        return (base * rate / 100).quantize(_CENTS)

    def _keep_back(self, tax: str, amount: Decimal | None) -> None:
        self.kept_back.append(Withheld(tax, amount, "BRL"))

    def _federal(self, taxes: etree._Element, base: Decimal) -> None:
        """What the customer withholds of the federal taxes, if the person said so."""
        at = "counterparty.details."
        party = self.document.counterparty
        said = party.details
        if said.get("federal_withholding") is not True:
            return
        has_income = bool(_written(said.get("irrf_rate")))
        has_security = bool(_written(said.get("inss_rate")))
        has_social = said.get("social_withheld") is True
        if not (has_income or has_security or has_social):
            self._miss(at + "federal_withholding", "chooseWithheld")
            return
        if self.regime == "mei":  # E0676
            self._miss(at + "federal_withholding", "meiNotWithheld")
        elif self.customer_country != "BR" or not party.tax_ids.get("cnpj"):
            self._miss(at + "federal_withholding", "onlyCompaniesWithhold")
        elif self.document.currency.upper() != "BRL":
            self._miss(at + "federal_withholding", "withheldInReais")
        if self.regime == "simples" and self.simples_regime != "3":
            # They are in the one payment of Simples. Law 10833, article 32, III.
            for key, chosen in (("irrf_rate", has_income), ("social_withheld", has_social)):
                if chosen:
                    self._miss(at + key, "simplesNotWithheld")

        def amount(chosen: bool, key: str) -> Decimal:
            rate = self._percentage(at + key, "withheldRate") if chosen else None
            return self._share(base, Decimal(rate or 0))

        income, security = amount(has_income, "irrf_rate"), amount(has_security, "inss_rate")
        social = self._share(base, social_rate(self.competence)) if has_social else Decimal(0)
        # Nothing is written of what comes to less than a cent (E0699 to E0701).
        if not (income > 0 or security > 0 or social > 0):
            return
        federal = add(taxes, "tribFed")
        if social > 0:
            situation, kind = social_codes(self.competence)
            group = add(federal, "piscofins")
            add(group, "CST", situation)
            add(group, "tpRetPisCofins", kind)
        if security > 0:
            add(federal, "vRetCP", str(security))
        if income > 0:
            add(federal, "vRetIRRF", str(income))
            self._keep_back("IRRF", income)
        if social > 0:
            add(federal, "vRetCSLL", str(social))  # E0724
            self._keep_back(social_name(self.competence), social)
        if security > 0:
            self._keep_back("INSS", security)

    def _withholding(self) -> str | None:
        """Checks what is withheld and gives the rate to send, if any."""
        field = "details.iss_rate"
        fixed = self.regime == "mei" or self.treatment != _TAXED or self.special_regime != "0"
        # E0583, E0580, E0588; and only a Brazilian customer withholds (E0204).
        if self.withheld and (fixed or self.customer_country != "BR"):
            self._miss("details.iss_withheld", "cannotWithhold")
        if fixed:  # E0600, E0602, E0604
            return None
        in_das = self.regime == "simples" and self.simples_regime == "1"
        if in_das and not self.withheld:  # E0625, E0631
            return None
        if not _written(self.details.get("iss_rate")):
            # Outside the DAS it depends on the city: whether it has to be sent
            # is known only with its parameters (E0617, E0619, E0635, E0640).
            if in_das:  # E0621
                self._miss(field, "issRate")
            return None
        rate = self._percentage(field, "issRate", "5")  # E0595
        if in_das and rate and Decimal(rate) < Decimal("1.8"):  # E0628
            self._miss(field, "issRate")
        return rate
