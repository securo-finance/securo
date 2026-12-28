"""The printed NFS-e against Technical Note 008: every field, the QR code, the marks, one page."""
from __future__ import annotations

import io
from collections import defaultdict
from typing import Any

import pypdfium2
import pytest
import zxingcpp
from pypdf import PdfReader

from app.fiscal_documents.nfse_nacional.danfse import render
from app.fiscal_documents.nfse_nacional.municipalities import STATES, municipalities, state_of
from tests.fiscal_certificates import CNPJ, OTHER_CNPJ
from tests.nfse_notes import KEY, REPLACED_KEY, SERVICE, note, xml

CM = 72 / 2.54


def tax_id(cnpj: str) -> str:
    return f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}"


class Printed:
    """What a PDF shows and where, each text as it was drawn."""

    def __init__(self, pdf: bytes) -> None:
        self.pdf = pdf
        self.pages = PdfReader(io.BytesIO(pdf)).pages
        self.drawn: list[tuple[float, float, str, float]] = []

        def visit(text: str, _cm: Any, tm: Any, _font: Any, size: float) -> None:
            if text.strip():
                self.drawn.append((tm[4] / CM, 29.7 - tm[5] / CM, text.strip(), size))

        self.pages[0].extract_text(visitor_text=visit)
        self.text = " ".join(text for *_, text, _ in self.drawn)

    def under(self, label: str) -> list[str]:
        """What each field with this label says, from the top of the page down."""
        by_place = defaultdict(list)
        for x, y, text, _ in self.drawn:
            by_place[round(x, 1)].append((y, text))
        return [
            next(text for below, text in sorted(by_place[round(x, 1)]) if below > y + 0.1)
            for x, y, found, _ in sorted(self.drawn, key=lambda each: each[1])
            if found == label
        ]

    def picture(self, scale: float = 3) -> Any:
        return pypdfium2.PdfDocument(self.pdf)[0].render(scale=scale).to_pil().convert("RGB")


def printed(tree: dict[str, Any], *, watermark: str | None = None, checked: bool = True) -> Printed:
    return Printed(render(xml(tree, checked=checked), watermark))


@pytest.fixture(scope="module")
def full() -> Printed:
    return printed(note())


FIELDS = {
    "CHAVE DE ACESSO DA NFS-e": [KEY],
    "NÚMERO DA NFS-e": ["14"],
    "COMPETÊNCIA DA NFS-e": ["20/12/2026"],
    "DATA E HORA DA EMISSÃO DA NFS-e": ["27/12/2026 14:05:09"],
    "NÚMERO DA DPS": ["42"],
    "SÉRIE DA DPS": ["900"],
    "DATA E HORA DA EMISSÃO DA DPS": ["27/12/2026 14:04:58"],
    "EMITENTE DA NFS-e": ["Prestador"],
    "SITUAÇÃO DA NFS-e": ["NFS-e Gerada"],
    "FINALIDADE": ["NFS-e regular"],
    "CNPJ / CPF / NIF": [tax_id(CNPJ), tax_id(OTHER_CNPJ), "529.982.247-25", "XY-123456"],
    "Indicador Municipal (Inscrição)": ["12345", "998877", "-"],
    "Telefone": ["1133334444", "1155556666", "85977778888", "-"],
    "Nome / Nome Empresarial": ["STUDIO AURORA LTDA", "Padaria São João", "Ana Conceição Muñoz", "Broker Größe GmbH"],
    "Município / Sigla UF": ["São Paulo / SP", "São Paulo / SP", "Fortaleza / CE", "Berlin / BE"],
    "Código IBGE / CEP": ["3550308 / 01.304-000", "3550308 / 01.310-100", "2304400 / 60.125-151", "10115"],
    "Endereço": ["Rua Augusta, 100, Consolação", "Avenida Paulista, 1000, Sala 12, Bela Vista", "Avenida Paulista, 1000, Sala 12, Bela Vista", "Invalidenstraße, 7, Mitte"],
    "E-mail": ["oi@example.com", "ana@example.com", "dest@example.com", "broker@example.com"],
    "Simples Nacional na Data de Competência": ["Optante - Microempresa ou Empresa de..."],
    "Regime de Apuração Tributária pelo SN": ["Regime de apuração dos tributos federais e municipal pelo SN"],
    "Reg. Apur. Tributária pelo SN para IBS/CBS": ["-"],
    "Código de Tributação Nacional / Municipal": ["01.07.01 / 001"],
    "Código da NBS": ["1.1502.30.00"],
    "Local da Prestação / Sigla UF / País": ["São José dos Campos / SP"],
    "Tipo de Tributação do ISSQN": ["Operação tributável"],
    "Município / Sigla UF / País da Incidência do ISSQN": ["São José dos Campos / SP"],
    "Regime Especial de Tributação do ISSQN": ["Sociedade de Profissionais"],
    "Tipo de Imunidade do ISSQN": ["-"],
    "Suspensão da Exigibilidade do ISSQN": ["Exigibilidade Suspensa por Decisão Ju..."],
    "Número Processo Suspensão": ["000000000000000000000000000123"],
    "Benefício Municipal": ["Redução da BC em R$"],
    "Cálculo do BM": ["R$ 12,00"],
    "Total de Ajustes (Deduções/Reduções)": ["R$ 31,00"],
    "Desconto Incondicionado": ["R$ 100,00", "R$ 100,00"],
    "BC ISSQN": ["R$ 12.345,67"],
    "Alíquota Aplicada": ["2,50%"],
    "Retenção do ISSQN": ["Não Retido"],
    "ISSQN Apurado": ["R$ 308,64"],
    "IRRF": ["R$ 62,00"],
    "Contribuição Previdenciária - Retida": ["R$ 61,00"],
    "Contribuições Sociais - Retidas": ["R$ 62,19"],
    "PIS - Débito Apuração Própria": ["R$ 80,25"],
    "COFINS - Débito Apuração Própria": ["R$ 370,37"],
    "Descrição Contrib. Sociais - Retidas": ["PIS/COFINS Não Retidos, CSLL Retido"],
    "CST / cClassTrib": ["000 / 000001"],
    "Indicador de Operação / Código IBGE Incidência / Município Incidência / Sigla UF": ["100301 / 3304557 / Rio de Janeiro / RJ"],
    # 100.00 + 13.00 + 308.64 + 80.25 + 370.37
    "Ajustes da Base de Cálculo": ["R$ 872,26"],
    "Base de Cálculo Após Ajustes": ["R$ 12.000,01"],
    "Red. Alíquota IBS / Red. Alíquota CBS": ["60,00% / 61,00% / 62,00%"],
    "Alíquota - IBS UF / IBS Mun": ["0,10% / 0,05%"],
    "Alíq. Efetiva Municipal - IBS": ["0,02%"],
    "Valor Apurado Municipal - IBS": ["R$ 2,40"],
    "Alíq. Efetiva Estadual - IBS": ["0,04%"],
    "Valor Apurado Estadual - IBS": ["R$ 4,80"],
    "Valor Total Apurado - IBS": ["R$ 7,20"],
    "Alíquota - CBS": ["0,90%"],
    "Alíquota Efetiva - CBS": ["0,36%"],
    "Valor Total Apurado - CBS": ["R$ 43,20"],
    "Receita Bruta no Simples Nacional": ["-"],
    "VALOR DA OPERAÇÃO / SERVIÇO": ["R$ 12.500,00"],
    "Desconto Condicionado": ["R$ 50,00"],
    "Total das Retenções (ISSQN / Federais)": ["R$ 185,19"],
    "VALOR LÍQUIDO DA NFS-e": ["R$ 12.100,48"],
    "Total do IBS/CBS": ["R$ 50,40"],
    "VALOR LÍQUIDO DA NFS-e + IBS/CBS": ["R$ 12.151,24"],
}


@pytest.mark.parametrize("label", FIELDS)
def test_every_field_shows_what_the_xml_says(full, label):
    assert full.under(label) == FIELDS[label]


@pytest.mark.parametrize(
    "text",
    [
        "DANFSe v2.1",
        "Documento Auxiliar da NFS-e",
        "Município: São Paulo / SP",
        "Ambiente Gerador: Sistema Nacional da NFS-e",
        "Tipo de Ambiente: Produção",
        "Análise de sistemas (código do município)",
        SERVICE,
        f"Inf. Cont.: Pagamento em 30 dias | NFS-e Subst.: {REPLACED_KEY} | Doc. Ref.: Contrato 8/2026"
        " | Inf. Obra - Cód. Obra: OBRA-9 | Doc. Tec.: ART-5 | Núm. Ped.: PED-3 | Item Ped.: 4"
        " | Inf. A. T. Mun.: Aviso da prefeitura",
        "Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: Federais: R$ 1.681,25; "
        "Estaduais: R$ 0,00; Municipais: R$ 308,64",
        "chave de acesso no portal nacional da NFS-e",
    ],
)
def test_the_rest_of_the_page_is_there(full, text):
    assert text in full.text


def test_the_page_is_one_a4_with_every_text_inside(full):
    assert len(full.pages) == 1
    assert [round(float(each) / CM, 1) for each in full.pages[0].mediabox] == [0, 0, 21.0, 29.7]
    assert all(0.3 <= x <= 20.7 and 0.3 <= y <= 29.5 for x, y, *_ in full.drawn)


def test_a_phone_reads_the_qr_code(full):
    (code,) = zxingcpp.read_barcodes(full.picture())
    assert code.text == f"https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave={KEY}"


# --- what the page says about the note itself ---------------------------------------------------


def red(page: Printed) -> int:
    picture = page.picture(1)
    return sum(1 for r, g, b in picture.get_flattened_data() if r > 200 and g < 80 and b < 80)


def test_a_test_note_says_in_red_that_it_is_worth_nothing(full):
    test = printed(note("2"))
    assert "NFS-e SEM VALIDADE JURÍDICA" in test.text
    assert red(test) > 20
    assert "SEM VALIDADE" not in full.text
    assert red(full) == 0


@pytest.mark.parametrize("word", ["CANCELADA", "SUBSTITUÍDA"])
def test_a_note_that_ended_has_it_across_the_page(full, word):
    page = printed(note(), watermark=word)
    assert word in page.pages[0].extract_text()
    assert word not in full.pages[0].extract_text()
    # The rest can still be read.
    assert page.under("NÚMERO DA NFS-e") == ["14"]
    (code,) = zxingcpp.read_barcodes(page.picture())
    assert code.text.endswith(KEY)


# --- what a simple note leaves out ----------------------------------------------------------------


def simple() -> dict[str, Any]:
    """A note as most are: one customer, no discounts, not yet IBS and CBS."""
    tree = note()
    for name in ("cLocIncid", "xLocIncid", "xTribMun", "xOutInf", "IBSCBS"):
        del tree[name]
    tree["valores"] = {"vLiq": "12500.00"}
    dps = tree["DPS"]["infDPS"]
    for name in ("subst", "dest", "interm", "IBSCBS"):
        del dps[name]
    dps["indDest"] = "0"
    dps["prest"]["regTrib"] = {"opSimpNac": "1", "regEspTrib": "0"}
    del dps["serv"]["infoCompl"], dps["serv"]["obra"]
    dps["valores"] = {
        "vServPrest": {"vServ": "12500.00"},
        "trib": {"tribMun": {"tribISSQN": "1", "tpRetISSQN": "1"}, "totTrib": {"indTotTrib": "0"}},
    }
    return tree


def test_what_does_not_apply_takes_one_line():
    page = printed(simple())
    assert "O DESTINATÁRIO É O PRÓPRIO TOMADOR/ADQUIRENTE DA OPERAÇÃO" in page.text
    assert "SIMPLES NACIONAL" not in page.text
    assert "Benefício Municipal" not in page.text
    assert "INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e" in page.text


def test_what_the_xml_leaves_out_is_a_dash():
    page = printed(simple())
    for label in ("BC ISSQN", "IRRF", "CST / cClassTrib", "Valor Total Apurado - CBS"):
        assert page.under(label) == ["-"]
    assert "Federais: -; Estaduais: -; Municipais: -" in page.text
    assert "Análise e desenvolvimento de sistemas." in page.text
    assert page.under("VALOR LÍQUIDO DA NFS-e + IBS/CBS") == ["R$ 12.500,00"]


def test_a_service_outside_iss_has_no_iss_block():
    tree = simple()
    tree["DPS"]["infDPS"]["serv"]["cServ"]["cTribNac"] = "990101"
    page = printed(tree)
    assert "TRIBUTAÇÃO MUNICIPAL (ISSQN) - OPERAÇÃO NÃO SUJEITA AO ISSQN" in page.text
    assert "ISSQN Apurado" not in page.text
    assert "Município: " not in page.text


def test_pis_and_cofins_withheld_are_among_the_social_contributions():
    tree = note()
    tree["DPS"]["infDPS"]["valores"]["trib"]["tribFed"]["piscofins"]["tpRetPisCofins"] = "1"
    page = printed(tree)
    # 62.19 + 80.25 + 370.37
    assert page.under("Contribuições Sociais - Retidas") == ["R$ 512,81"]
    assert page.under("PIS - Débito Apuração Própria") == ["R$ 0,00"]
    assert page.under("COFINS - Débito Apuração Própria") == ["R$ 0,00"]


def test_the_simples_rate_replaces_the_approximate_totals():
    tree = simple()
    tree["DPS"]["infDPS"]["valores"]["trib"]["totTrib"] = {"pTotTribSN": "6.00"}
    page = printed(tree)
    assert "Alíquota no Simples Nacional: 6,00%" in page.text
    assert "Totais Aproximados" not in page.text


def test_a_note_to_nobody_says_so():
    tree = simple()
    del tree["DPS"]["infDPS"]["toma"]
    page = printed(tree)
    assert "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e" in page.text


@pytest.mark.parametrize(
    ("competence", "declared", "shown"),
    [
        ("2026-12-31", True, True),
        ("2026-12-31", False, True),
        ("2027-01-01", True, True),
        ("2027-01-01", False, False),
        ("2027-02-28", True, True),
        ("2027-02-28", False, False),
        ("2027-03-01", True, False),
    ],
)
def test_the_pis_and_cofins_line_lasts_while_they_are_due(competence, declared, shown):
    """The note ends it with 2026. The taxes go on until February, so what was
    declared in those two months isn't hidden."""
    tree = note()
    dps = tree["DPS"]["infDPS"]
    dps["dCompet"] = competence
    if not declared:
        del dps["valores"]["trib"]["tribFed"]["piscofins"]
    assert ("PIS - Débito" in printed(tree).text) is shown


# --- long texts -----------------------------------------------------------------------------------

WORDS = "Manutenção corretiva e evolução do módulo de cobrança, homologação às sextas; "


def joined(page: Printed) -> str:
    return " ".join(page.text.split())


def test_a_long_description_and_comments_are_whole():
    tree = simple()
    service, comments = ((WORDS * 30)[:size].rstrip() for size in (1950, 1900))
    dps = tree["DPS"]["infDPS"]
    dps["serv"]["cServ"]["xDescServ"] = service
    dps["serv"]["infoCompl"] = {"xInfComp": comments}
    page = printed(tree)
    assert service in joined(page)
    assert comments in joined(page)
    assert len(page.pages) == 1
    assert max(y for _, y, *_ in page.drawn) < 29.5


@pytest.mark.parametrize("filling", [WORDS, "W", "W " * 3, "ÇÃÕ"], ids=["words", "W", "WWW", "ÇÃÕ"])
def test_the_fullest_note_stays_on_one_page(filling):
    tree = note()
    dps = tree["DPS"]["infDPS"]
    dps["serv"]["cServ"]["xDescServ"] = (filling * 2000)[:2000].strip()
    dps["serv"]["infoCompl"]["xInfComp"] = (filling * 2000)[:2000].strip()
    page = printed(tree)
    assert len(page.pages) == 1
    assert max(y for _, y, *_ in page.drawn) < 29.5
    assert max(x for x, *_ in page.drawn) < 20.7
    # What gives way is the free text: the rest is told whole, and the totals always.
    for text in ("Inf. A. T. Mun.: Aviso da prefeitura", REPLACED_KEY, "Totais Aproximados"):
        assert text in joined(page)


def test_lines_of_the_description_stay_lines():
    tree = simple()
    tree["DPS"]["infDPS"]["serv"]["cServ"]["xDescServ"] = "1x Consultoria\n2x Suporte"
    page = printed(tree, checked=False)
    lines = [text for *_, text, _ in page.drawn]
    assert lines.index("2x Suporte") == lines.index("1x Consultoria") + 1


def test_long_names_end_before_the_next_column():
    tree = note()
    for party in ("toma", "dest", "interm"):
        tree["DPS"]["infDPS"][party]["xNome"] = "W" * 150
    names = printed(tree).under("Nome / Nome Empresarial")[1:]
    assert all(name.endswith("...") and len(name) < 60 for name in names)


def test_every_character_of_the_layout_is_printed():
    letters = "".join(chr(code) for code in (*range(0x21, 0x7F), *range(0xA1, 0x100)) if code != 0xAD)
    tree = simple()
    tree["DPS"]["infDPS"]["serv"]["cServ"]["xDescServ"] = letters
    page = printed(tree)
    assert letters in page.text.replace(" ", "")


def test_something_that_is_no_note_is_refused():
    with pytest.raises(ValueError):
        render(b"<html/>")


# --- municipalities -------------------------------------------------------------------------------


def test_every_municipality_has_a_name_and_a_state():
    assert len(municipalities()) == 5571
    assert all(name and len(code) == 7 for code, name in municipalities().items())
    assert {state_of(code) for code in municipalities()} == set(STATES.values())
    assert state_of(None) is None
