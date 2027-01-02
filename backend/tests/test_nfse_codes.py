"""Finding a city and the codes of a service without knowing any of them."""
import pytest

from app.fiscal_documents.nfse_nacional.codes import LIMIT, options


def labels(field, query, **config):
    return [option.label for option in options(field, query, config)]


def values(field, query, **config):
    return [option.value for option in options(field, query, config)]


def chosen(field, code, **config):
    (option,) = options(field, code, config)
    assert option.value == code
    return option


@pytest.mark.parametrize(
    ("query", "first"),
    [
        ("sao paulo", "São Paulo, SP"),
        ("São Paulo", "São Paulo, SP"),
        ("rio de janeiro", "Rio de Janeiro, RJ"),
        ("campinas", "Campinas, SP"),
        ("bom jesus pi", "Bom Jesus, PI"),
        ("Bom Jesus, RS", "Bom Jesus, RS"),
        ("3550308", "São Paulo, SP"),
        ("florianop", "Florianópolis, SC"),
    ],
)
def test_a_city_is_found_by_name(query, first):
    assert labels("municipality", query)[0] == first


def test_cities_are_not_listed_until_something_is_typed():
    assert labels("municipality", "") == labels("municipality", "de") == []
    assert labels("municipality", "xyzw") == []


@pytest.mark.parametrize(
    ("query", "code"),
    [
        ("programação", "010201"),
        ("programador", "010201"),
        ("desenvolvimento de software", "010101"),
        ("site", "010801"),
        ("criação de sites", "010801"),
        ("suporte técnico", "010701"),
        ("consultoria", "170101"),
        ("contador", "171901"),
        ("contabilidade", "171901"),
        ("fotografia", "130301"),
        ("fotógrafo", "130301"),
        ("tradução", "170202"),
        ("propaganda", "170601"),
        ("aulas de inglês", "080201"),
        ("advogado", "171401"),
        ("arquiteto", "070104"),
        ("psicóloga", "041601"),
        ("designer", "230101"),
        ("marketing", "170601"),
        ("palestra", "172401"),
        ("dentista", "041201"),
        ("frete", "160201"),
        ("personal trainer", "060401"),
        ("design", "230101"),
        ("design gráfico", "230101"),
        ("web designer", "010801"),
        ("marketing digital", "170601"),
        ("social media", "170601"),
        ("gestão de redes sociais", "170601"),
        ("tráfego pago", "170601"),
        ("professor particular", "080201"),
        ("consultoria em ti", "010601"),
        ("manutenção de computador", "010701"),
        ("edição de vídeo", "130301"),
        ("arquitetura", "070104"),
        ("nutricionista", "041001"),
        ("cabeleireira", "060101"),
        ("manicure", "060101"),
        ("faxina", "071002"),
        ("diarista", "071002"),
    ],
)
def test_a_service_is_among_the_first_for_an_everyday_word(query, code):
    assert code in values("service_code", query)[:5], labels("service_code", query)[:5]


@pytest.mark.parametrize(
    ("query", "code"),
    [
        ("design", "230101"),
        ("web designer", "010801"),
        ("social media", "170601"),
        ("consultoria em TI", "010601"),
        ("arquiteta", "070104"),
        ("faxina", "071002"),
    ],
)
def test_a_word_the_tables_lack_still_brings_its_service_first(query, code):
    assert values("service_code", query)[0] == code


@pytest.mark.parametrize("query", ["010701", "01.07.01", "1.07.01"])
def test_a_service_is_found_by_its_code_however_it_is_written(query):
    assert values("service_code", query) == ["010701"]


def test_part_of_a_code_lists_what_is_under_it():
    assert values("service_code", "1.07") == ["010701"]
    assert set(values("service_code", "01.03")) == {"010301", "010302"}


def test_the_service_settles_the_codes_that_leave_no_choice():
    # Annex VIII: 01.07 has four NBS codes, one tax class and three operation codes.
    service = chosen("service_code", "010701")
    assert service.sets == {"nbs": "", "tax_class": "000001", "operation_code": ""}
    nbs = options("nbs", "", {"service_code": "010701"})
    assert {o.value for o in nbs} == {"115013000", "115080000", "115021000", "115022000"}
    assert chosen("nbs", "115022000", service_code="010701").sets == {
        "operation_code": "100301",
        "tax_class": "000001",
    }
    assert "operation_code" not in chosen("nbs", "115013000", service_code="010701").sets
    left = values("operation_code", "", service_code="010701", nbs="115013000")
    assert left == ["050101", "050102", "100301"]


def test_a_reduced_tax_class_is_never_chosen_for_the_person():
    # 17.14, legal services: the table has only the class of the regulated professions.
    service = chosen("service_code", "171401")
    assert service.sets["tax_class"] == ""
    assert values("tax_class", "", service_code="171401") == ["200052", "000001"]
    assert "tax_class" not in options("nbs", "", {"service_code": "171401"})[0].sets


def test_paying_in_full_is_filled_in_and_the_other_classes_are_offered():
    # Annex VIII: 01.08 has full tax, and a class only for what the government buys.
    service = chosen("service_code", "010801")
    assert service.sets["tax_class"] == "000001"
    assert service.review == ("tax_class",)
    assert values("tax_class", "", service_code="010801") == ["000001", "200040"]
    nbs = options("nbs", "", {"service_code": "010801"})
    assert all(each.sets.get("tax_class") in (None, "000001") for each in nbs)


@pytest.mark.parametrize("abroad", [{"customer_country": "PT"}, {"service_country": "PT"}])
def test_a_sale_abroad_is_offered_the_export_classes_first(abroad):
    offered = values("tax_class", "", service_code="010801", **abroad)
    assert offered == ["410004", "410027", "000001", "200040"]
    assert values("tax_class", "", service_code="010801", customer_country="BR")[0] == "000001"
    # Full tax is not taken for granted there either.
    assert chosen("service_code", "010801", **abroad).sets["tax_class"] == ""
    # Its short name says any service, and the law only those of exported goods.
    assert "exportação de bens materiais" in chosen("tax_class", "410027").label


def test_what_leaves_no_choice_needs_no_second_look():
    assert chosen("service_code", "010701").review == ()
    assert chosen("service_code", "171401").review == ()


@pytest.mark.parametrize(
    "regime",
    [
        {"tax_regime": "mei"},
        {"tax_regime": "simples"},
        {"tax_regime": "simples", "simples_regime": "1"},
    ],
)
def test_who_pays_inside_the_simples_is_never_asked_for_a_tax_class(regime):
    from app.fiscal_documents.nfse_nacional import codes

    asked = set()
    for code in codes._table("services"):
        service = chosen("service_code", code, **regime)
        assert service.review == ()
        if not service.sets["tax_class"]:
            asked.add(code[:4])
    # Health, pet and funeral plans, toll roads, banks and what isn't a service:
    # full tax is not one of their classes.
    assert {item for item in asked if item[:2] != "15"} == {
        "0422", "0423", "0509", "2201", "2503", "9901",
    }  # fmt: skip
    # 17.14 has only a reduced class, 01.08 has one beside full tax.
    for code in ("171401", "010801"):
        assert chosen("service_code", code, **regime).sets["tax_class"] == "000001"
    # Still there for who wants another one.
    assert values("tax_class", "", service_code="171401", **regime) == ["200052", "000001"]


@pytest.mark.parametrize(
    "regime",
    [
        {"tax_regime": "normal"},
        {"tax_regime": "simples", "simples_regime": "2"},
        {"tax_regime": "simples", "simples_regime": "3"},
        {"tax_regime": "mei", "customer_country": "PT"},
    ],
)
def test_a_tax_class_that_changes_what_is_paid_is_still_asked(regime):
    assert chosen("service_code", "171401", **regime).sets["tax_class"] == ""


def test_without_a_service_every_code_can_be_searched():
    assert len(options("nbs", "", {})) == LIMIT
    assert values("tax_class", "200052") == ["200052"]
    assert values("operation_code", "100301") == ["100301"]


def test_a_search_can_leave_the_codes_of_the_service():
    """The table links the usual ones: another code is still found by its number."""
    assert "115022000" not in {o.value for o in options("nbs", "", {"service_code": "171401"})}
    assert values("nbs", "115022000", service_code="171401") == ["115022000"]


def test_odd_input_finds_nothing_and_breaks_nothing():
    for field in ("municipality", "service_code", "nbs", "tax_class", "operation_code"):
        for query in ("%%", "---", "\x00", "ª", "🙂", "٣", "a" * 200):
            options(field, query, {"service_code": True, "nbs": "??", "tax_class": ""})
    assert options("tax_regime", "mei", {}) == ()


def test_every_link_points_to_a_code_that_is_in_the_tables():
    from app.fiscal_documents.nfse_nacional import codes

    for links in codes._links().values():
        for link in links:
            assert link["nbs"] in codes._table("nbs")
            assert link["tax_class"] in codes._table("tax_classes")
            assert link["operation_code"] in codes._table("operations")
    services = codes._table("services")
    assert {code for code in services if code[:4] not in codes._links()} == {"990101"}
