"""The DPS, layout 1.02: what goes in, what is asked for first and how it is signed.

Every document built here is checked against the official schemas.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any

import pytest
from lxml import etree
from signxml.exceptions import InvalidDigest, InvalidSignature
from signxml.verifier import SignatureConfiguration, XMLVerifier

from app.fiscal_documents.certificate import Certificate
from app.fiscal_documents.contract import (
    Account,
    DocumentData,
    Environment,
    IssueRequest,
    Item,
    MissingData,
    Party,
    Withheld,
)
from app.fiscal_documents.nfse_nacional.certificate import open_company_certificate
from app.fiscal_documents.nfse_nacional.dps import (
    NAMESPACE,
    applied,
    build_dps,
    missing_data,
    withheld,
)
from app.fiscal_documents.nfse_nacional.schemas import SchemaError, check_schema
from app.fiscal_documents.nfse_nacional.signature import sign
from tests.fiscal_certificates import CNPJ, OTHER_CNPJ, PASSWORD, make_pfx

NS = {"n": NAMESPACE}
NOW = datetime(2026, 12, 27, 15, 30, tzinfo=timezone.utc)
CPF = "52998224725"

CODES = {
    "service_code": "01.07.01",
    "nbs": "1.1502.30.00",
    "tax_class": "000001",
    "operation_code": "100301",
}
REGIMES: dict[str, dict[str, Any]] = {
    "mei": {"tax_regime": "mei"},
    "simples": {"tax_regime": "simples", "simples_rate": "6.00"},
    "normal": {
        "tax_regime": "normal",
        "federal_tax_share": "13.45",
        "state_tax_share": "0",
        "municipal_tax_share": "2.5",
    },
}
ADDRESS = {
    "street": "Avenida Paulista",
    "number": "1000",
    "complement": "Sala 12",
    "district": "Bela Vista",
    "municipality": "3550308",
    "postal_code": "01310-100",
}
COMPANY = Party(
    name="Padaria São João", tax_ids={"cnpj": OTHER_CNPJ}, email="ana@example.com", details=ADDRESS
)
PERSON = Party(name="Ana Souza", tax_ids={"cpf": CPF})
ABROAD = Party(
    name="Example Inc.",
    tax_ids={"ein": "123456789"},
    details={
        "country": "US",
        "street": "Market Street",
        "number": "500",
        "city": "San Francisco",
        "region": "CA",
        "postal_code": "94105",
    },
)


@lru_cache
def certificate() -> Certificate:
    """The same in every call: each new one has a key of its own."""
    return open_company_certificate(make_pfx(), PASSWORD, CNPJ)[0]


def make_account(regime: str = "normal", **config: Any) -> Account:
    return Account(
        Environment.TEST, {"municipality": "3550308", **CODES, **REGIMES[regime], **config}
    )


def item(description: str = "Consultoria", total: str = "1000.00", **refs: str) -> Item:
    return Item(description, Decimal(1), Decimal(total), Decimal(total), fiscal_refs=refs)


def make_request(
    counterparty: Party = COMPANY, *items: Item, discount: str = "0", **changes: Any
) -> IssueRequest:
    items = items or (item(),)
    subtotal = sum((each.total for each in items), Decimal(0))
    values: dict[str, Any] = {
        "issuer": Party(name="Studio Aurora", tax_ids={"cnpj": CNPJ, "im": "12345"}),
        "counterparty": counterparty,
        "items": items,
        "currency": "BRL",
        "subtotal": subtotal,
        "discount": Decimal(discount),
        "tax_total": Decimal(0),
        "total": subtotal - Decimal(discount),
        "issue_date": date(2026, 12, 20),
        **changes,
    }
    return IssueRequest("request-1", "1", 42, DocumentData(**values))


def build(account: Account, request: IssueRequest) -> etree._Element:
    """Build it and hold what would be sent against the schema."""
    dps = build_dps(account, request, NOW)
    check_schema(sign(dps, certificate()))
    return dps


def text(dps: etree._Element, path: str) -> str | None:
    return dps.findtext(".//" + "/".join(f"n:{part}" for part in path.split("/")), None, NS)


def export(**details: Any) -> dict[str, Any]:
    """Class 410004 is what is exported, which has no operation code."""
    return {"iss_treatment": "export", "tax_class": "410004", **details}


def fields(account: Account, request: IssueRequest) -> set[str]:
    return {each.field for each in missing_data(account, request, NOW)}


# --- what each regime sends ---------------------------------------------------


@pytest.mark.parametrize("counterparty", [COMPANY, ABROAD], ids=["brazil", "abroad"])
@pytest.mark.parametrize("regime", REGIMES)
def test_each_regime_passes_the_official_schema(regime, counterparty):
    details = export() if counterparty is ABROAD else {}
    dps = build(make_account(regime), make_request(counterparty, details=details))
    assert dps.get("versao") == "1.02"
    assert text(dps, "opSimpNac") == {"normal": "1", "mei": "2", "simples": "3"}[regime]


def test_a_mei_declares_no_tax_figures():
    dps = build(make_account("mei"), make_request())
    assert text(dps, "indTotTrib") == "0"
    assert text(dps, "regApTribSN") is None
    assert text(dps, "regEspTrib") == "0"


def test_a_simples_company_declares_its_own_rate():
    dps = build(make_account("simples"), make_request())
    assert text(dps, "pTotTribSN") == "6.00"
    assert text(dps, "regApTribSN") == "1"


def test_a_company_outside_simples_declares_the_three_shares():
    dps = build(make_account("normal"), make_request())
    shares = [text(dps, f"pTotTrib{level}") for level in ("Fed", "Est", "Mun")]
    assert shares == ["13.45", "0.00", "2.50"]


def test_the_identifier_joins_city_company_series_and_number():
    dps = build(make_account(), make_request())
    assert dps[0].get("Id") == f"DPS35503082{CNPJ}00001000000000000042"
    assert text(dps, "serie") == "1"
    assert text(dps, "nDPS") == "42"


@pytest.mark.parametrize(
    ("environment", "expected"), [(Environment.TEST, "2"), (Environment.PRODUCTION, "1")]
)
def test_the_environment_is_written_in_the_document(environment, expected):
    account = replace(make_account(), environment=environment)
    assert text(build(account, make_request()), "tpAmb") == expected


def test_the_time_is_brasilias_and_the_service_period_the_invoices():
    dps = build(make_account(), make_request(competence_date=date(2026, 11, 30)))
    assert text(dps, "dhEmi") == "2026-12-27T12:30:00-03:00"
    assert text(dps, "dCompet") == "2026-11-30"


def test_what_the_government_already_knows_of_the_company_is_not_sent():
    dps = build(make_account(), make_request())
    assert text(dps, "prest/xNome") is None
    assert text(dps, "prest/end") is None
    assert text(dps, "prest/IM") is None
    dps = build(make_account(send_municipal_registration=True), make_request())
    assert text(dps, "prest/IM") == "12345"


# --- the customer ---------------------------------------------------------------


def test_a_company_is_sent_with_its_address():
    dps = build(make_account(), make_request())
    assert text(dps, "toma/CNPJ") == OTHER_CNPJ
    assert text(dps, "toma/xNome") == "Padaria São João"
    assert text(dps, "toma/end/endNac/CEP") == "01310100"
    assert text(dps, "toma/email") == "ana@example.com"


def test_a_person_needs_an_address_only_when_the_tax_goes_to_where_they_live():
    at_the_shop = make_account(operation_code="030101")
    dps = build(at_the_shop, make_request(PERSON))
    assert text(dps, "toma/CPF") == CPF
    assert text(dps, "toma/end/xLgr") is None

    assert "counterparty.details.street" in fields(make_account(), make_request(PERSON))
    dps = build(make_account(), make_request(replace(PERSON, details=ADDRESS)))
    assert text(dps, "toma/end/xLgr") == "Avenida Paulista"


def test_a_customer_abroad_is_sent_with_the_foreign_trade_group():
    request = make_request(
        ABROAD,
        currency="USD",
        details=export(exchange_rate="5.4321"),
    )
    dps = build(make_account(), request)
    assert text(dps, "toma/NIF") == "123456789"
    assert text(dps, "toma/end/endExt/cPais") == "US"
    assert text(dps, "tribISSQN") == "3"
    assert text(dps, "cPaisResult") == "US"
    assert text(dps, "comExt/tpMoeda") == "220"
    assert text(dps, "comExt/vFatura") == "1000.00"


def test_a_customer_abroad_without_a_tax_number_says_why():
    party = replace(ABROAD, tax_ids={})
    details = export()
    assert "counterparty.tax_ids" in fields(make_account(), make_request(party, details=details))
    party = replace(party, details={**ABROAD.details, "no_tax_id_reason": "2"})
    dps = build(make_account(), make_request(party, details=details))
    assert text(dps, "toma/cNaoNIF") == "2"


def test_the_person_says_whether_work_for_abroad_is_an_export():
    assert "details.iss_treatment" in fields(make_account(), make_request(ABROAD))
    dps = build(make_account(), make_request(ABROAD, details=export(iss_treatment="taxed")))
    assert text(dps, "tribISSQN") == "1"
    assert text(dps, "cPaisResult") is None
    assert text(dps, "comExt/mdPrestacao") == "1"


def test_a_service_done_abroad_names_the_country_and_not_the_result():
    details = export(service_country="PT", service_mode="4")
    dps = build(make_account(), make_request(ABROAD, details=details))
    assert text(dps, "locPrest/cPaisPrestacao") == "PT"
    assert text(dps, "locPrest/cLocPrestacao") is None
    assert text(dps, "cPaisResult") is None


def test_names_keep_their_accents_and_lose_what_the_layout_refuses():
    party = replace(COMPANY, name="  Café “Açaí” — Łódź 🚀 ")
    dps = build(make_account(), make_request(party))
    assert text(dps, "toma/xNome") == 'Café "Açaí" - Lódz'


@pytest.mark.parametrize(
    ("written", "sent"),
    [("1⅓ hour", "1 1/3 hour"), ("⅔ of it", "2/3 of it"), ("1 2⁄3 m²", "1 2/3 m²"), ("1½", "1½")],
)
def test_a_fraction_is_still_the_same_number(written, sent):
    party = replace(COMPANY, name=written)
    assert text(build(make_account(), make_request(party)), "toma/xNome") == sent


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        ("10⁴ units", "10^4 units"),
        ("10⁻³ mol", "10^-3 mol"),
        ("10¹⁰ cells", "10^10 cells"),
        ("1⁵⁄₈ in", "1 5/8 in"),
        ("⁴ of them", "4 of them"),
        ("⁴⁵ units", "45 units"),
        ("⁴⁵⁄₈ in", "45/8 in"),
        ("10⁴⁵ units", "10^45 units"),
        ("20 m² of CO₂", "20 m² of CO2"),
        ("1⅓ hour", "1 1/3 hour"),
    ],
)
def test_a_raised_number_does_not_join_the_one_before_it(written, sent):
    party = replace(COMPANY, name=written)
    assert text(build(make_account(), make_request(party)), "toma/xNome") == sent


def test_characters_xml_cannot_carry_are_dropped():
    party = replace(COMPANY, name="Ana\x01\ud800 & <Filhos>\ufffe")
    assert text(build(make_account(), make_request(party)), "toma/xNome") == "Ana & <Filhos>"


# --- the city and its tax --------------------------------------------------------


def test_the_service_happens_in_the_companys_city_unless_told_otherwise():
    assert text(build(make_account(), make_request()), "cLocPrestacao") == "3550308"
    details = {"service_municipality": "3304557"}
    dps = build(make_account(), make_request(details=details))
    assert text(dps, "cLocPrestacao") == "3304557"
    assert text(dps, "cLocEmi") == "3550308"


def test_tax_withheld_by_the_customer():
    details = {"iss_withheld": True, "iss_rate": "2.01"}
    dps = build(make_account("simples"), make_request(details=details))
    assert text(dps, "tpRetISSQN") == "2"
    assert text(dps, "pAliq") == "2.01"
    dps = build(make_account("simples"), make_request())
    assert text(dps, "tpRetISSQN") == "1"
    assert text(dps, "pAliq") is None


@pytest.mark.parametrize(
    ("regime", "details", "field"),
    [
        ("simples", {"iss_withheld": True}, "details.iss_rate"),
        ("simples", {"iss_withheld": True, "iss_rate": "1.5"}, "details.iss_rate"),
        ("normal", {"iss_rate": "5.01"}, "details.iss_rate"),
        ("normal", {"iss_rate": "free"}, "details.iss_rate"),
        ("mei", {"iss_withheld": True}, "details.iss_withheld"),
        ("normal", {"iss_withheld": True, "iss_treatment": "export"}, "details.iss_withheld"),
    ],
    ids=["no rate", "too low", "too high", "not a number", "mei", "export"],
)
def test_withholding_that_would_be_refused_is_caught_before(regime, details, field):
    assert field in fields(make_account(regime), make_request(details=details))


def withholds(party: Party = COMPANY, **details: Any) -> Party:
    return replace(party, details={**party.details, "federal_withholding": True, **details})


def test_federal_taxes_withheld_by_the_customer():
    customer = withholds(irrf_rate="1.5", social_withheld=True, inss_rate="11")
    dps = build(make_account(), make_request(customer))
    federal = dps.find(".//n:tribFed", NS)
    assert federal is not None
    assert [(child.tag.split("}")[1], child.text) for child in federal.iter()][1:] == [
        ("piscofins", None),
        ("CST", "01"),
        ("tpRetPisCofins", "3"),
        ("vRetCP", "110.00"),
        ("vRetIRRF", "15.00"),
        ("vRetCSLL", "46.50"),
    ]


def test_only_what_the_customer_withholds_is_declared():
    dps = build(make_account(), make_request(withholds(irrf_rate="1")))
    assert text(dps, "vRetIRRF") == "10.00"
    assert text(dps, "vRetCP") is text(dps, "vRetCSLL") is text(dps, "piscofins/CST") is None


def test_no_federal_group_for_who_never_said_it_is_withheld():
    kept = replace(COMPANY, details={**ADDRESS, "irrf_rate": "1.5", "social_withheld": True})
    for customer in (COMPANY, kept):
        assert build(make_account(), make_request(customer)).find(".//n:tribFed", NS) is None


@pytest.mark.parametrize(
    ("competence", "amount", "kind"),
    [(date(2027, 2, 28), "46.50", "3"), (date(2027, 3, 1), "10.00", "8")],
    ids=["last day of pis and cofins", "only csll after"],
)
def test_pis_and_cofins_are_withheld_until_they_end(competence, amount, kind):
    request = make_request(withholds(social_withheld=True), competence_date=competence)
    dps = build_dps(make_account(), request, datetime(2027, 3, 5, 15, tzinfo=timezone.utc))
    check_schema(sign(dps, certificate()))
    assert text(dps, "vRetCSLL") == amount
    assert text(dps, "tpRetPisCofins") == kind


def test_withholding_is_worked_out_on_the_price_after_the_discount():
    customer = withholds(irrf_rate="1.5", social_withheld=True)
    dps = build(make_account(), make_request(customer, item(total="1234.56"), discount="34.56"))
    assert text(dps, "vRetIRRF") == "18.00"
    assert text(dps, "vRetCSLL") == "55.80"


def test_less_than_a_cent_is_not_withheld():
    customer = withholds(irrf_rate="1.5", inss_rate="11")
    dps = build(make_account(), make_request(customer, item(total="0.20")))
    assert text(dps, "vRetIRRF") is None  # E0700
    assert text(dps, "vRetCP") == "0.02"


@pytest.mark.parametrize(
    ("account", "customer", "changes", "field"),
    [
        (make_account("mei"), withholds(inss_rate="11"), {}, "federal_withholding"),
        (make_account("simples"), withholds(irrf_rate="1.5"), {}, "irrf_rate"),
        (make_account("simples"), withholds(social_withheld=True), {}, "social_withheld"),
        (
            make_account("simples", simples_regime="2"),
            withholds(social_withheld=True),
            {},
            "social_withheld",
        ),
        (make_account(), withholds(PERSON, irrf_rate="1.5"), {}, "federal_withholding"),
        (make_account(), withholds(), {}, "federal_withholding"),
        (make_account(), withholds(irrf_rate="1,5"), {}, "irrf_rate"),
        (make_account(), withholds(inss_rate="101"), {}, "inss_rate"),
        (make_account(), withholds(irrf_rate="60", inss_rate="40"), {}, "federal_withholding"),
        (
            make_account(),
            withholds(irrf_rate="1.5"),
            {"currency": "USD", "details": {"exchange_rate": "5"}},
            "federal_withholding",
        ),
    ],
    ids=[
        "mei", "simples irrf", "simples social", "simples iss outside", "person", "nothing chosen",
        "not a number", "too high", "nothing left", "foreign currency",
    ],
)  # fmt: skip
def test_federal_withholding_that_would_be_wrong_is_caught_before(
    account, customer, changes, field
):
    found = fields(account, make_request(customer, **changes))
    assert f"counterparty.details.{field}" in found


def test_a_simples_company_may_have_social_security_withheld():
    dps = build(make_account("simples"), make_request(withholds(inss_rate="11")))
    assert text(dps, "vRetCP") == "110.00"


def test_a_simples_company_over_the_limit_pays_federal_taxes_as_the_others():
    account = make_account("simples", simples_regime="3")
    dps = build(account, make_request(withholds(irrf_rate="1.5", social_withheld=True)))
    assert text(dps, "vRetIRRF") == "15.00"


def test_what_is_withheld_is_known_before_issuing():
    customer = withholds(irrf_rate="1.5", social_withheld=True, inss_rate="11")
    request = make_request(customer, details={"iss_withheld": True, "iss_rate": "5"})
    assert withheld(make_account(), request, NOW) == (
        Withheld("ISS", Decimal("50.00"), "BRL"),
        Withheld("IRRF", Decimal("15.00"), "BRL"),
        Withheld("PIS/COFINS/CSLL", Decimal("46.50"), "BRL"),
        Withheld("INSS", Decimal("110.00"), "BRL"),
    )
    assert withheld(make_account(), make_request(), NOW) == ()


def test_the_city_knows_the_rate_nobody_gave():
    request = make_request(details={"iss_withheld": True})
    assert withheld(make_account(), request, NOW) == (Withheld("ISS", None, "BRL"),)


def test_a_special_regime_leaves_out_the_rate_and_does_not_apply_to_exports():
    account = make_account(special_regime="6")
    dps = build(account, make_request(details={"iss_rate": "3"}))
    assert text(dps, "regEspTrib") == "6"
    assert text(dps, "pAliq") is None
    dps = build(account, make_request(ABROAD, details=export()))
    assert text(dps, "regEspTrib") == "0"


# --- the service ------------------------------------------------------------------


def test_the_items_codes_come_before_the_workspaces():
    own = item(
        service_code="140101",
        nbs="120013100",
        municipal_service_code="123",
        tax_class="000001",
        operation_code="100301",
    )
    dps = build(make_account(), make_request(COMPANY, own))
    assert text(dps, "cTribNac") == "140101"
    assert text(dps, "cNBS") == "120013100"
    assert text(dps, "cTribMun") == "123"
    dps = build(make_account(), make_request())
    assert text(dps, "cTribNac") == "010701"
    assert text(dps, "cTribMun") is None


@pytest.mark.parametrize("answered", [True, False], ids=["for this one", "of the product"])
def test_codes_of_another_service_are_never_borrowed(answered):
    """The usual service's NBS with another service would be a wrong document."""
    another = {"service_code": "010601"}
    request = (
        make_request(details=another) if answered else make_request(COMPANY, item(**another))
    )
    asked = fields(make_account(), request)
    at = "details" if answered else "config"
    assert asked == {f"{at}.nbs", f"{at}.tax_class"}, asked
    same = {"service_code": CODES["service_code"]}
    assert fields(make_account(), make_request(details=same)) == set()


def test_what_applies_is_told_before_anything_is_sent():
    request = make_request(COMPANY, item("Site"), item("Logo", nbs=CODES["nbs"]))
    told = applied(make_account(), make_request(details={"tax_class": "200028"}), NOW)
    assert told["service_code"] == "010701"
    assert told["tax_class"] == "200028"
    assert told["service_municipality"] == "3550308"
    assert applied(make_account(), request, NOW)["description"] == "Site\nLogo"
    # Nothing set up yet: nothing to tell, and nothing breaks.
    empty = applied(Account(Environment.TEST), make_request(), NOW)
    assert "service_code" not in empty and "service_municipality" not in empty


def test_consumption_taxes():
    dps = build(make_account(), make_request())
    assert text(dps, "IBSCBS/cIndOp") == "100301"
    assert text(dps, "gIBSCBS/CST") is None
    assert text(dps, "IBSCBS/valores/trib/CST") == "000"
    assert text(dps, "IBSCBS/valores/trib/cClassTrib") == "000001"


def test_untaxed_operations_have_no_operation_code():
    dps = build(make_account(tax_class="410003"), make_request())
    assert text(dps, "IBSCBS/cIndOp") is None
    assert text(dps, "IBSCBS/valores/trib/CST") == "410"


def test_an_operation_taxed_at_the_customers_address_does_not_fit_one_abroad():
    details = {"iss_treatment": "export"}
    found = fields(make_account(), make_request(ABROAD, details=details))
    assert found == {"details.tax_class"}


@pytest.mark.parametrize(
    ("kept", "counterparty", "asked"),
    [
        ("000001", COMPANY, False),
        ("410004", COMPANY, True),
        ("410027", COMPANY, True),
        ("410004", ABROAD, False),
        ("000001", ABROAD, True),
    ],
)
def test_a_class_kept_from_other_sales_never_crosses_the_border(kept, counterparty, asked):
    # 01.07 with an operation that isn't taxed at the customer's: nothing else asks.
    account = make_account(tax_class=kept, operation_code="050101")
    treatment = {"iss_treatment": "export"} if counterparty is ABROAD else {}
    found = fields(account, make_request(counterparty, details=treatment))
    assert found == ({"details.tax_class"} if asked else set())
    # Said for this sale, it is the person's answer.
    said = make_request(counterparty, details={**treatment, "tax_class": kept})
    assert fields(account, said) == set()


@pytest.mark.parametrize(
    ("competence", "sent"),
    [(date(2025, 12, 31), False), (date(2026, 1, 1), True)],
    ids=["before", "from the start"],
)
def test_consumption_taxes_are_declared_from_2026(competence, sent):
    dps = build(make_account(), make_request(competence_date=competence))
    assert (text(dps, "IBSCBS/cIndOp") is not None) is sent


def test_consumption_taxes_are_optional_until_october_2026():
    account = make_account(tax_class="", operation_code="", nbs="")
    assert not fields(account, make_request(competence_date=date(2026, 9, 30)))
    assert fields(account, make_request(competence_date=date(2026, 10, 1))) == {
        "config.tax_class",
        "config.nbs",
    }


@pytest.mark.parametrize("regime", ["normal", "simples", "mei"])
@pytest.mark.parametrize(
    "competence",
    [date(2026, 12, 31), date(2027, 1, 1), date(2027, 2, 28), date(2027, 3, 1)],
    ids=str,
)
def test_every_regime_declares_consumption_taxes_while_the_validator_asks(regime, competence):
    """The act spares Simples until March 2027; rule E0855 refuses the note anyway."""
    request = make_request(issue_date=competence, competence_date=competence)
    later = datetime(2027, 3, 2, 15, tzinfo=timezone.utc)
    dps = build_dps(make_account(regime), request, later)
    check_schema(sign(dps, certificate()))
    assert text(dps, "IBSCBS/valores/trib/cClassTrib") == "000001"
    without = make_account(regime, tax_class="")
    missing = {each.field for each in missing_data(without, request, later)}
    assert missing == {"config.tax_class"}


@pytest.mark.parametrize("code", ["070201", "120101", "171001", "990101", "990401"])
def test_services_that_need_more_than_an_invoice_has_are_turned_down(code):
    account = make_account(service_code=code)
    assert "config.service_code" in fields(account, make_request())


# --- money --------------------------------------------------------------------------


def test_several_items_become_one_service():
    items = (item("Desenho", "100.10"), item("Montagem", "200.20"), item("Ajustes", "0.03"))
    dps = build(make_account(), make_request(COMPANY, *items))
    assert text(dps, "vServ") == "300.33"
    assert text(dps, "xDescServ") == "Desenho\nMontagem\nAjustes"


def test_items_with_different_codes_do_not_fit_one_document():
    items = (item(), item("Curso", service_code="080201"))
    assert fields(make_account(), make_request(COMPANY, *items)) == {
        "items.1.fiscal_refs.service_code"
    }


def test_an_invoice_without_items_uses_what_the_person_wrote():
    request = make_request()
    document = replace(request.document, items=())
    assert fields(make_account(), replace(request, document=document)) == {"details.description"}
    document = replace(document, details={"description": "Consultoria\nde dezembro"})
    dps = build(make_account(), replace(request, document=document))
    assert text(dps, "xDescServ") == "Consultoria\nde dezembro"


def test_the_discount_is_declared_and_not_taken_from_the_price():
    dps = build(make_account(), make_request(discount="150.00"))
    assert text(dps, "vServ") == "1000.00"
    assert text(dps, "vDescIncond") == "150.00"
    assert text(build(make_account(), make_request()), "vDescCondIncond") is None


@pytest.mark.parametrize(
    ("rate", "price", "off"),
    [("5.4321", "543.21", "54.32"), ("1", "100.00", "10.00"), ("0.00725", "0.72", "0.07")],
    ids=["dollar", "same", "yen"],
)
def test_a_foreign_currency_is_converted_and_rounded_to_even(rate, price, off):
    request = make_request(
        COMPANY,
        item(total="100.00"),
        discount="10.00",
        currency="USD",
        details={"exchange_rate": rate},
    )
    dps = build(make_account(), request)
    expected = (Decimal("100.00") * Decimal(rate)).quantize(Decimal("0.01"))
    assert text(dps, "vServ") == str(expected)
    assert text(dps, "vDescIncond") == str((Decimal(10) * Decimal(rate)).quantize(Decimal("0.01")))
    assert (text(dps, "vServ"), text(dps, "vDescIncond")) == (price, off)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"currency": "USD"}, "details.exchange_rate"),
        ({"currency": "USD", "details": {"exchange_rate": "0"}}, "details.exchange_rate"),
        ({"currency": "USD", "details": {"exchange_rate": "NaN"}}, "details.exchange_rate"),
        ({"currency": "USD", "details": {"exchange_rate": "9e40"}}, "total"),
        ({"currency": "USD", "details": {"exchange_rate": "1e999999"}}, "total"),
        ({"currency": "USD", "details": {"exchange_rate": "1e-999999"}}, "total"),
        ({"discount": "1000.00"}, "discount"),
        ({"tax_total": Decimal("10.00")}, "tax_total"),
        ({"subtotal": Decimal(0)}, "total"),
    ],
    ids="no,zero,nan,huge,too huge,too small,all discount,tax on top,nothing".split(","),
)
def test_amounts_that_have_no_translation_are_asked_about(changes, field):
    assert field in fields(make_account(), make_request(**changes))


def test_an_unknown_currency_is_named_when_the_document_is_foreign_trade():
    details = export(exchange_rate="2")
    request = make_request(ABROAD, currency="XXX", details=details)
    assert "currency" in fields(make_account(), request)


# --- what is missing ----------------------------------------------------------------


def test_everything_missing_is_said_at_once_and_where():
    document = replace(
        make_request().document,
        issuer=Party(name="Studio"),
        counterparty=Party(name=None, tax_ids={"cnpj": OTHER_CNPJ}),
    )
    request = replace(make_request(), document=document)
    found = missing_data(Account(Environment.TEST), request, NOW)
    assert {each.field for each in found} == {
        "issuer.tax_ids",
        "config.municipality",
        "config.tax_regime",
        "config.service_code",
        "config.nbs",
        "config.tax_class",
        "counterparty.name",
        "counterparty.details.street",
        "counterparty.details.district",
        "counterparty.details.municipality",
        "counterparty.details.postal_code",
    }
    assert len(found) == len({each.field for each in found})
    assert all(each.message.startswith("fiscalDocuments.nfse.missing.") for each in found)
    with pytest.raises(MissingData) as caught:
        build_dps(Account(Environment.TEST), request, NOW)
    assert caught.value.fields == found


@pytest.mark.parametrize("name", ["municipality", "tax_regime", *CODES])
def test_each_setting_is_asked_for(name):
    assert f"config.{name}" in fields(make_account(**{name: ""}), make_request())


@pytest.mark.parametrize(
    "name", ["federal_tax_share", "state_tax_share", "municipal_tax_share"]
)
def test_each_share_is_asked_for(name):
    assert fields(make_account(**{name: ""}), make_request()) == {f"config.{name}"}


@pytest.mark.parametrize("name", ["street", "district", "municipality", "postal_code"])
def test_each_part_of_the_address_is_asked_for(name):
    party = replace(COMPANY, details={**ADDRESS, name: ""})
    expected = {f"counterparty.details.{name}"}
    assert fields(make_account(), make_request(party)) == expected


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"counterparty": Party(name="Ana")}, "counterparty.tax_ids"),
        ({"counterparty": replace(COMPANY, tax_ids={"cnpj": "123"})}, "counterparty.tax_ids"),
        ({"counterparty": replace(COMPANY, tax_ids={"cnpj": CNPJ})}, "counterparty.tax_ids"),
        ({"counterparty": replace(COMPANY, name="株式会社")}, "counterparty.name"),
        ({"issue_date": date(2026, 12, 28)}, "competence_date"),
        ({"items": (item("x" * 2001),)}, "details.description"),
    ],
    ids=["no document", "bad document", "itself", "unwritable", "future", "long"],
)
def test_what_would_be_refused_is_caught_before(changes, field):
    assert field in fields(make_account(), replace_document(changes))


def replace_document(changes: dict[str, Any]) -> IssueRequest:
    request = make_request()
    return replace(request, document=replace(request.document, **changes))


def test_a_complete_request_misses_nothing():
    assert missing_data(make_account(), make_request(), NOW) == ()


# --- signature -----------------------------------------------------------------------


def signed_dps() -> bytes:
    return sign(build_dps(make_account(), make_request(), NOW), certificate())


def verify(xml: bytes) -> etree._Element:
    """With signxml, which had no part in signing."""
    result = XMLVerifier().verify(
        xml,
        x509_cert=certificate().leaf,
        id_attribute="Id",
        expect_config=SignatureConfiguration(location="./"),
    )
    assert not isinstance(result, list)
    assert result.signed_xml is not None
    return result.signed_xml


def test_the_signature_covers_the_document_and_verifies_elsewhere():
    covered = verify(signed_dps())
    assert etree.QName(covered).localname == "infDPS"
    assert text(covered, "xDescServ") == "Consultoria"


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (b"<vServ>1000.00<", b"<vServ>9000.00<", InvalidDigest),
        (b"enveloped-signature", b"enveloped-signaturE", Exception),
        (b"<SignatureValue>", b"<SignatureValue>AAAA", InvalidSignature),
    ],
    ids=["amount", "transform", "value"],
)
def test_a_change_after_signing_shows(old, new, error):
    xml = signed_dps()
    assert old in xml
    with pytest.raises(error):
        verify(xml.replace(old, new))


def test_the_schema_check_refuses_what_is_out_of_place():
    with pytest.raises(SchemaError):
        check_schema(signed_dps().replace(b"<tpAmb>2<", b"<tpAmb>7<"))
