"""The DANFSe: an NFS-e on paper, drawn here since the government's own service ended.

Everything follows Technical Note 008, version 1.03.01, of 2026-12-15: what is
printed, in which words, where and how big. Positions are the note's own, in
centimetres from the top left corner of an A4 page.
https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/rtc/nt-008-se-cgnfse-danfse-20261215-v-1-03-01.pdf

Nothing is printed that isn't in the XML, and a field the XML leaves out shows a
dash. It is always one page (item 2.2): the lines the note lets go make room for
the two long texts, and only what still doesn't fit ends in an ellipsis.

The "special" model (item 3) is for what never was a service subject to ISSQN,
which isn't issued here.
"""
from __future__ import annotations

import io
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from lxml import etree
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import CMYKColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from app.fiscal_documents.nfse_nacional.dps import NAMESPACE
from app.fiscal_documents.nfse_nacional.municipalities import municipalities, state_of
from app.fiscal_documents.nfse_nacional.reform import shows_pis_cofins
from app.fiscal_documents.nfse_nacional.schemas import parser

#: Where the QR code takes whoever reads it (item 2.4.3).
PUBLIC_PAGE = "https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave="

_LOGO = Path(__file__).parent / "assets" / "nfse-logo.png"

# The note asks for Arial and Microsoft Sans Serif. Helvetica has the measures of
# the first, is in every PDF reader and covers all the characters a note may have.
_FONT = "Helvetica"
_BOLD = "Helvetica-Bold"
_BLACK = CMYKColor(0, 0, 0, 1)
_SHADE = CMYKColor(0, 0, 0, 0.05)
_WATERMARK = CMYKColor(0, 0, 0, 0.35)
_RED = CMYKColor(0, 1, 1, 0)

_LEFT = 0.30
_WIDTH = 20.40
_COLUMNS = (0.30, 5.41, 10.51, 15.62)
_COLUMN = 5.09
#: Where the blocks start, under the header, and where they must end.
_TOP = 1.48
_BOTTOM = 29.45
_PADDING = 0.10
_LINE = 0.28
_ROW = 0.645
_TALL_ROW = 0.69

_DASH = "-"
_ELLIPSIS = "..."

# The options of the layout, in its own words (tiposSimples_v1.02.xsd).
_ISSUED_BY = {"1": "Prestador", "2": "Tomador", "3": "Intermediário"}
_SITUATION = {
    "100": "NFS-e Gerada",
    "102": "NFS-e de Decisão Judicial",
    "103": "NFS-e Avulsa",
    "107": "NFS-e MEI",
}
_PURPOSE = {"0": "NFS-e regular"}
_GENERATED_BY = {"1": "Prefeitura", "2": "Sistema Nacional da NFS-e"}
_ENVIRONMENT = {"1": "Produção", "2": "Homologação"}
_SIMPLES = {
    "1": "Não Optante",
    "2": "Optante - Microempreendedor Individual (MEI)",
    "3": "Optante - Microempresa ou Empresa de Pequeno Porte (ME/EPP)",
}
_SIMPLES_REGIME = {
    "1": "Regime de apuração dos tributos federais e municipal pelo SN",
    "2": "Regime de apuração dos tributos federais pelo SN e ISSQN por fora do SN conforme "
    "respectiva legislação municipal do tributo",
    "3": "Regime de apuração dos tributos federais e municipal por fora do SN conforme "
    "respectivas legislações federal e municipal de cada tributo",
}
_SPECIAL_REGIME = {
    "0": "Nenhum",
    "1": "Ato Cooperado (Cooperativa)",
    "2": "Estimativa",
    "3": "Microempresa Municipal",
    "4": "Notário ou Registrador",
    "5": "Profissional Autônomo",
    "6": "Sociedade de Profissionais",
    "9": "Outros",
}
_ISS = {
    "1": "Operação tributável",
    "2": "Imunidade",
    "3": "Exportação de serviço",
    "4": "Não Incidência",
}
_IMMUNITY = {
    "0": "Imunidade (tipo não informado na nota de origem)",
    "1": "Patrimônio, renda ou serviços, uns dos outros",
    "2": "Templos de qualquer culto",
    "3": "Patrimônio, renda ou serviços dos partidos políticos",
    "4": "Livros, jornais, periódicos e o papel destinado a sua impressão",
    "5": "Fonogramas e videofonogramas musicais produzidos no Brasil",
}
_SUSPENSION = {
    "1": "Exigibilidade Suspensa por Decisão Judicial",
    "2": "Exigibilidade Suspensa por Processo Administrativo",
}
_BENEFIT = {
    "1": "Isenção",
    "2": "Redução da BC em percentual",
    "3": "Redução da BC em R$",
    "4": "Alíquota Diferenciada",
}
_ISS_WITHHELD = {"1": "Não Retido", "2": "Retido pelo Tomador", "3": "Retido pelo Intermediário"}
_SOCIAL_WITHHELD = {
    "0": "PIS/COFINS/CSLL Não Retidos",
    "1": "PIS/COFINS Retidos",
    "2": "PIS/COFINS Não Retidos",
    "3": "PIS/COFINS/CSLL Retidos",
    "4": "PIS/COFINS Retidos, CSLL Não Retido",
    "5": "PIS Retido, COFINS/CSLL Não Retido",
    "6": "COFINS Retido, PIS/CSLL Não Retido",
    "7": "PIS Não Retido, COFINS/CSLL Retidos",
    "8": "PIS/COFINS Não Retidos, CSLL Retido",
    "9": "COFINS Não Retido, PIS/CSLL Retidos",
}


@dataclass(frozen=True)
class _Field:
    label: str
    value: str | None = None
    column: int = 0
    span: int = 1
    #: A block's title: bigger, shaded, and with no value under it.
    title: bool = False
    #: The label as big as a title's, as the identification and the totals have it.
    strong: bool = False
    shaded: bool = False


@dataclass(frozen=True)
class _Row:
    fields: tuple[_Field, ...]
    height: float = _ROW


@dataclass(frozen=True)
class _Notice:
    """What a whole block comes down to when it doesn't apply."""

    text: str
    height: float = 0.36


@dataclass(frozen=True)
class _Text:
    """Text across the page, on as many lines as it got."""

    label: str | None
    lines: tuple[str, ...]
    title: bool = False

    @property
    def height(self) -> float:
        return _LINE * (len(self.lines) + (self.label is not None)) + 0.12


_Line = _Row | _Notice | _Text
_Block = list[_Line]


class _Group:
    """A part of the XML, read by name. What isn't there is None."""

    def __init__(self, element: etree._Element | None) -> None:
        self._element = element

    def __bool__(self) -> bool:
        return self._element is not None

    def group(self, path: str) -> _Group:
        if self._element is None:
            return self
        steps = "/".join(f"{{{NAMESPACE}}}{name}" for name in path.split("/"))
        return _Group(self._element.find(steps))

    def text(self, path: str) -> str | None:
        element = self.group(path)._element
        value = (element.text or "").strip() if element is not None else ""
        return value or None

    def amount(self, path: str) -> Decimal | None:
        try:
            return Decimal(self.text(path) or "")
        except InvalidOperation:
            return None


def render(document: bytes, watermark: str | None = None) -> bytes:
    """The PDF of an NFS-e, with `watermark` across it when the note no longer stands."""
    info = _Group(etree.fromstring(document, parser())).group("infNFSe")
    key = (info._element.get("Id") or "").removeprefix("NFS") if info._element is not None else ""
    if not key:
        raise ValueError("this isn't an NFS-e")
    buffer = io.BytesIO()
    page = Canvas(buffer, pagesize=A4, invariant=True, pageCompression=1, lang="pt-BR")
    page.setTitle(f"NFS-e {info.text('nNFSe') or ''}".strip())
    page.setSubject("DANFSe v2.1 - Documento Auxiliar da NFS-e")
    _draw(page, info, key, watermark)
    page.showPage()
    page.save()
    return buffer.getvalue()


# --- how things are written ---------------------------------------------------


def _money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return "R$ " + f"{value:,.2f}".translate(str.maketrans(",.", ".,"))


def _percent(value: Decimal | None) -> str | None:
    return None if value is None else f"{value:.2f}%".replace(".", ",")


def _sum(*values: Decimal | None) -> Decimal | None:
    known = [value for value in values if value is not None]
    return sum(known, Decimal(0)) if known else None


def _day(value: str | None) -> str | None:
    return date.fromisoformat(value).strftime("%d/%m/%Y") if value else None


def _moment(value: str | None) -> str | None:
    return datetime.fromisoformat(value).strftime("%d/%m/%Y %H:%M:%S") if value else None


def _joined(separator: str, *values: str | None) -> str | None:
    return separator.join(value for value in values if value) or None


def _grouped(value: str | None, *sizes: int, marks: str) -> str | None:
    """`value` cut in pieces with a mark between each: 010701 as 01.07.01."""
    if value is None or len(value) != sum(sizes):
        return value
    pieces, start = [], 0
    for size, mark in zip(sizes, marks + "\0"):
        pieces.append(value[start : start + size] + mark.strip("\0"))
        start += size
    return "".join(pieces)


def _postal_code(value: str | None) -> str | None:
    return _grouped(value, 2, 3, 3, marks=".-")


def _described(options: dict[str, str], code: str | None) -> str | None:
    return options.get(code, code) if code else None


def _tax_id(party: _Group) -> str | None:
    return (
        _grouped(party.text("CNPJ"), 2, 3, 3, 4, 2, marks="../-")
        or _grouped(party.text("CPF"), 3, 3, 3, 2, marks="..-")
        or party.text("NIF")
    )


def _place(name: str | None, code: str | None, country: str | None = None) -> str | None:
    return _joined(" / ", name or municipalities().get(code or ""), state_of(code), country)


# --- what each block says -----------------------------------------------------


def _title(text: str) -> _Field:
    return _Field(text, title=True, shaded=True)


def _optional(*fields: _Field) -> list[_Line]:
    """A line that may go when the XML has nothing for any of its fields (note 6)."""
    return [_Row(fields)] if any(field.value for field in fields) else []


def _identification(info: _Group, key: str) -> _Block:
    dps = info.group("DPS/infDPS")

    def row(*fields: tuple[str, str | None], height: float = _TALL_ROW, shaded: bool = False):
        return _Row(
            tuple(
                _Field(label, value, column, strong=True, shaded=shaded and column == 0)
                for column, (label, value) in enumerate(fields)
            ),
            height,
        )

    return [
        _Row((_Field("CHAVE DE ACESSO DA NFS-e", key, span=3, strong=True),), 0.79),
        row(
            ("NÚMERO DA NFS-e", info.text("nNFSe")),
            ("COMPETÊNCIA DA NFS-e", _day(dps.text("dCompet"))),
            ("DATA E HORA DA EMISSÃO DA NFS-e", _moment(info.text("dhProc"))),
        ),
        row(
            ("NÚMERO DA DPS", dps.text("nDPS")),
            ("SÉRIE DA DPS", dps.text("serie")),
            ("DATA E HORA DA EMISSÃO DA DPS", _moment(dps.text("dhEmi"))),
        ),
        row(
            ("EMITENTE DA NFS-e", _described(_ISSUED_BY, dps.text("tpEmit"))),
            ("SITUAÇÃO DA NFS-e", _described(_SITUATION, info.text("cStat"))),
            ("FINALIDADE", _described(_PURPOSE, dps.text("finNFSe"))),
            shaded=True,
        ),
    ]


def _party(title: str, party: _Group, *, registration: bool, contact: bool) -> _Block:
    # The issuer's address comes from its registration, as `enderNac`.
    registered = party.group("enderNac")
    address = registered or party.group("end")
    home = registered or address.group("endNac")
    abroad = address.group("endExt")
    code = home.text("cMun")
    city = (
        _place(None, code)
        if code
        else _joined(" / ", abroad.text("xCidade"), abroad.text("xEstProvReg"))
    )
    first = [_title(title), _Field("CNPJ / CPF / NIF", _tax_id(party), 1)]
    if registration:
        first.append(_Field("Indicador Municipal (Inscrição)", party.text("IM"), 2))
    first.append(_Field("Telefone", party.text("fone"), 3))
    block: _Block = [
        _Row(tuple(first)),
        _Row(
            (
                _Field("Nome / Nome Empresarial", party.text("xNome"), span=2),
                _Field("Município / Sigla UF", city, 2),
                _Field(
                    "Código IBGE / CEP",
                    _joined(
                        " / ", code, _postal_code(home.text("CEP")) or abroad.text("cEndPost")
                    ),
                    3,
                ),
            )
        ),
    ]
    if contact:
        street = _joined(", ", *(address.text(name) for name in ("xLgr", "nro", "xCpl", "xBairro")))
        block.append(
            _Row(
                (
                    _Field("Endereço", street, span=2),
                    _Field("E-mail", party.text("email"), 2, span=2),
                )
            )
        )
    return block


def _provider(info: _Group, contact: bool) -> _Block:
    dps = info.group("DPS/infDPS")
    provider = dps.group("prest")
    # A provider issuing its own note doesn't say its name or address in the DPS:
    # Sefin writes them, from its registration.
    source = provider
    if dps.text("tpEmit") == "1" and not provider.text("xNome"):
        source = info.group("emit")
    regime = provider.group("regTrib")
    return [
        *_party("PRESTADOR / FORNECEDOR", source, registration=True, contact=contact),
        _Row(
            (
                _Field(
                    "Simples Nacional na Data de Competência",
                    _described(_SIMPLES, regime.text("opSimpNac")),
                ),
                _Field(
                    "Regime de Apuração Tributária pelo SN",
                    _described(_SIMPLES_REGIME, regime.text("regApTribSN")),
                    1,
                    span=2,
                ),
                # Not in layout 1.02, though the note already prints it.
                _Field(
                    "Reg. Apur. Tributária pelo SN para IBS/CBS", regime.text("regApIBSCBSSN"), 3
                ),
            )
        ),
    ]


def _others(info: _Group, contacts: int) -> Iterator[_Block]:
    """Who else is in it. `contacts` is how many keep their address line, the provider first."""
    dps = info.group("DPS/infDPS")
    customer, recipient, middle = (dps.group(name) for name in ("toma", "dest", "interm"))
    if customer:
        yield _party(
            "TOMADOR / ADQUIRENTE", customer, registration=True, contact=contacts > 1
        )
    else:
        yield [_Notice("TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e")]
    if recipient:
        yield _party(
            "DESTINATÁRIO DA OPERAÇÃO", recipient, registration=False, contact=contacts > 2
        )
    elif customer and dps.text("indDest") == "0":
        yield [_Notice("O DESTINATÁRIO É O PRÓPRIO TOMADOR/ADQUIRENTE DA OPERAÇÃO")]
    else:
        yield [_Notice("DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e")]
    if middle:
        yield _party(
            "INTERMEDIÁRIO DA OPERAÇÃO", middle, registration=True, contact=contacts > 3
        )
    else:
        yield [_Notice("INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e")]


def _service(info: _Group, description: tuple[str, ...]) -> _Block:
    service = info.group("DPS/infDPS/serv")
    code = service.group("cServ")
    where = service.group("locPrest")
    kind = info.text("xTribMun") or info.text("xTribNac") or _DASH
    return [
        _Row(
            (
                _title("SERVIÇO PRESTADO"),
                _Field(
                    "Código de Tributação Nacional / Municipal",
                    _joined(
                        " / ",
                        _grouped(code.text("cTribNac"), 2, 2, 2, marks=".."),
                        code.text("cTribMun"),
                    ),
                    1,
                ),
                _Field("Código da NBS", _grouped(code.text("cNBS"), 1, 4, 2, 2, marks="..."), 2),
                _Field(
                    "Local da Prestação / Sigla UF / País",
                    _place(
                        info.text("xLocPrestacao"),
                        where.text("cLocPrestacao"),
                        where.text("cPaisPrestacao"),
                    ),
                    3,
                ),
            )
        ),
        _Text(None, (_fitted(kind, _WIDTH, 170),)),
        _Text("Descrição do Serviço", description),
    ]


def _iss(info: _Group) -> _Block:
    dps = info.group("DPS/infDPS")
    values, declared = info.group("valores"), dps.group("valores")
    tax = declared.group("trib/tribMun")
    # Item 99 of the national list is what isn't subject to ISSQN.
    outside = (dps.text("serv/cServ/cTribNac") or "").startswith("99")
    if outside or tax.text("tribISSQN") == "4":
        return [_Notice("TRIBUTAÇÃO MUNICIPAL (ISSQN) - OPERAÇÃO NÃO SUJEITA AO ISSQN")]
    benefit = values.amount("vCalcBM")
    if benefit is None:
        benefit = tax.amount("BM/vRedBCBM")
    adjustments = _sum(
        declared.amount("vAjusteBC/vAjusteBCISSQN"), values.amount("vCalcAjusteBCISSQN")
    )
    return [
        _Row(
            (
                _title("TRIBUTAÇÃO MUNICIPAL (ISSQN)"),
                _Field("Tipo de Tributação do ISSQN", _described(_ISS, tax.text("tribISSQN")), 1),
                _Field(
                    "Município / Sigla UF / País da Incidência do ISSQN",
                    _place(
                        info.text("xLocIncid"), info.text("cLocIncid"), tax.text("cPaisResult")
                    ),
                    2,
                    span=2,
                ),
            )
        ),
        *_optional(
            _Field(
                "Regime Especial de Tributação do ISSQN",
                _described(_SPECIAL_REGIME, dps.text("prest/regTrib/regEspTrib")),
            ),
            _Field(
                "Tipo de Imunidade do ISSQN", _described(_IMMUNITY, tax.text("tpImunidade")), 1
            ),
            _Field(
                "Suspensão da Exigibilidade do ISSQN",
                _described(_SUSPENSION, tax.text("exigSusp/tpSusp")),
                2,
            ),
            _Field("Número Processo Suspensão", tax.text("exigSusp/nProcesso"), 3),
        ),
        *_optional(
            _Field("Benefício Municipal", _described(_BENEFIT, values.text("tpBM"))),
            _Field("Cálculo do BM", _money(benefit), 1),
            _Field("Total de Ajustes (Deduções/Reduções)", _money(adjustments), 2),
            _Field(
                "Desconto Incondicionado",
                _money(declared.amount("vDescCondIncond/vDescIncond")),
                3,
            ),
        ),
        _Row(
            (
                _Field("BC ISSQN", _money(values.amount("vBC"))),
                _Field("Alíquota Aplicada", _percent(values.amount("pAliqAplic")), 1),
                _Field("Retenção do ISSQN", _described(_ISS_WITHHELD, tax.text("tpRetISSQN")), 2),
                _Field("ISSQN Apurado", _money(values.amount("vISSQN")), 3),
            )
        ),
    ]


def _federal(info: _Group) -> _Block:
    dps = info.group("DPS/infDPS")
    tax = dps.group("valores/trib/tribFed")
    social = tax.group("piscofins")
    withheld = social.text("tpRetPisCofins")
    pis, cofins, csll = social.amount("vPis"), social.amount("vCofins"), tax.amount("vRetCSLL")
    contributions = _sum(csll, pis, cofins) if withheld == "1" else csll
    if withheld == "1":
        pis = cofins = Decimal(0)
    block: _Block = [
        _Row(
            (
                _title("TRIBUTAÇÃO FEDERAL (EXCETO CBS)"),
                _Field("IRRF", _money(tax.amount("vRetIRRF")), 1),
                _Field("Contribuição Previdenciária - Retida", _money(tax.amount("vRetCP")), 2),
                _Field("Contribuições Sociais - Retidas", _money(contributions), 3),
            )
        )
    ]
    competence = date.fromisoformat(dps.text("dCompet") or "")
    if shows_pis_cofins(competence, declared=bool(social)):
        block.append(
            _Row(
                (
                    _Field("PIS - Débito Apuração Própria", _money(pis)),
                    _Field("COFINS - Débito Apuração Própria", _money(cofins), 1),
                    _Field(
                        "Descrição Contrib. Sociais - Retidas",
                        _described(_SOCIAL_WITHHELD, withheld),
                        2,
                        span=2,
                    ),
                )
            )
        )
    return block


def _consumption(info: _Group) -> _Block:
    """IBS and CBS."""
    dps = info.group("DPS/infDPS")
    declared, result = dps.group("IBSCBS"), info.group("IBSCBS")
    values, totals = result.group("valores"), result.group("totCIBS")
    state, city, federal = (values.group(name) for name in ("uf", "mun", "fed"))
    adjustments = None
    if result:
        adjustments = _sum(
            dps.amount("valores/vDescCondIncond/vDescIncond"),
            values.amount("vCalcAjusteBCIBSCBS"),
            info.amount("valores/vISSQN"),
            dps.amount("valores/trib/tribFed/piscofins/vPis"),
            dps.amount("valores/trib/tribFed/piscofins/vCofins"),
            dps.amount("valores/vAjusteBC/vAjusteBCIBSCBSComExt"),
        )
    reductions = (
        state.amount("pRedAliqUF"),
        city.amount("pRedAliqMun"),
        federal.amount("pRedAliqCBS"),
    )
    reduced = None
    if any(value is not None for value in reductions):
        reduced = " / ".join(_percent(value) or _DASH for value in reductions)
    place = result.text("cLocalidadeIncid")
    return [
        _Row(
            (
                _title("TRIBUTAÇÃO IBS / CBS"),
                _Field(
                    "CST / cClassTrib",
                    _joined(
                        " / ",
                        declared.text("valores/trib/CST"),
                        declared.text("valores/trib/cClassTrib"),
                    ),
                    1,
                ),
                _Field(
                    "Indicador de Operação / Código IBGE Incidência / Município Incidência / "
                    "Sigla UF",
                    _joined(
                        " / ",
                        declared.text("cIndOp"),
                        place,
                        _place(result.text("xLocalidadeIncid"), place),
                    ),
                    2,
                    span=2,
                ),
            )
        ),
        _Row(
            (
                _Field(
                    "Ajustes da Base de Cálculo",
                    _money(None if adjustments is None else abs(adjustments)),
                ),
                _Field("Base de Cálculo Após Ajustes", _money(values.amount("vBC")), 1),
                _Field("Red. Alíquota IBS / Red. Alíquota CBS", reduced, 2),
                _Field(
                    "Alíquota - IBS UF / IBS Mun",
                    _joined(
                        " / ",
                        _percent(state.amount("pIBSUF")),
                        _percent(city.amount("pIBSMun")),
                    ),
                    3,
                ),
            )
        ),
        _Row(
            (
                _Field("Alíq. Efetiva Municipal - IBS", _percent(city.amount("pAliqEfetMun"))),
                _Field(
                    "Valor Apurado Municipal - IBS",
                    _money(totals.amount("gIBS/gIBSMunTot/vIBSMun")),
                    1,
                ),
                _Field("Alíq. Efetiva Estadual - IBS", _percent(state.amount("pAliqEfetUF")), 2),
                _Field(
                    "Valor Apurado Estadual - IBS",
                    _money(totals.amount("gIBS/gIBSUFTot/vIBSUF")),
                    3,
                ),
            )
        ),
        _Row(
            (
                _Field("Valor Total Apurado - IBS", _money(totals.amount("gIBS/vIBSTot"))),
                _Field("Alíquota - CBS", _percent(federal.amount("pCBS")), 1),
                _Field("Alíquota Efetiva - CBS", _percent(federal.amount("pAliqEfetCBS")), 2),
                _Field("Valor Total Apurado - CBS", _money(totals.amount("gCBS/vCBS")), 3),
            )
        ),
    ]


def _simples(info: _Group) -> _Block:
    """Asked for by the note, though layout 1.02 has none of these fields yet."""
    if info.text("DPS/infDPS/prest/regTrib/opSimpNac") in (None, "1"):
        return []
    result = info.group("IBSCBS")
    totals = result.group("totCIBS/gTribSN")
    return [
        _Row(
            (
                _title("SIMPLES NACIONAL"),
                _Field(
                    "Receita Bruta no Simples Nacional",
                    _money(result.amount("valores/vReceitaBrutaSN")),
                    1,
                ),
            )
        ),
        *_optional(
            _Field("Alíq. Total do IBS no Simples Nacional", _percent(totals.amount("pIBSSN"))),
            _Field("Valor Apurado do IBS no Simples Nacional", _money(totals.amount("vIBSSN")), 1),
            _Field("Alíq. da CBS no Simples Nacional", _percent(totals.amount("pCBSSN")), 2),
            _Field("Valor Apurado da CBS no Simples Nacional", _money(totals.amount("vCBSSN")), 3),
        ),
    ]


def _totals(info: _Group) -> _Block:
    declared, values = info.group("DPS/infDPS/valores"), info.group("valores")
    totals = info.group("IBSCBS/totCIBS")
    net = values.amount("vLiq")
    final = totals.amount("vTotNF") if info.group("DPS/infDPS/IBSCBS") else net
    return [
        _Row(
            (
                _title("VALOR TOTAL DA NFS-e"),
                _Field(
                    "VALOR DA OPERAÇÃO / SERVIÇO",
                    _money(declared.amount("vServPrest/vServ")),
                    1,
                    strong=True,
                ),
                _Field(
                    "Desconto Incondicionado",
                    _money(declared.amount("vDescCondIncond/vDescIncond")),
                    2,
                ),
                _Field(
                    "Desconto Condicionado",
                    _money(declared.amount("vDescCondIncond/vDescCond")),
                    3,
                ),
            ),
            _TALL_ROW,
        ),
        _Row(
            (
                _Field("Total das Retenções (ISSQN / Federais)", _money(values.amount("vTotalRet"))),
                _Field("VALOR LÍQUIDO DA NFS-e", _money(net), 1, strong=True),
                _Field(
                    "Total do IBS/CBS",
                    _money(_sum(totals.amount("gIBS/vIBSTot"), totals.amount("gCBS/vCBS"))),
                    2,
                ),
                _Field(
                    "VALOR LÍQUIDO DA NFS-e + IBS/CBS", _money(final), 3, strong=True, shaded=True
                ),
            ),
            _TALL_ROW,
        ),
    ]


def _further(info: _Group) -> list[tuple[str, str]]:
    """What else the note says, in the order the technical note gives."""
    dps = info.group("DPS/infDPS")
    extra, works = dps.group("serv/infoCompl"), dps.group("serv/obra")
    units = dps.group("IBSCBS/imovel/gUnidImob")
    event = dps.group("serv/atvEvento")
    found = (
        ("NFS-e Subst.", dps.text("subst/chSubstda")),
        ("Doc. Ref.", extra.text("docRef")),
        ("Inf. Obra - Cód. Obra", works.text("cObra")),
        ("Inf. Obra - CIB", works.text("cCIB")),
        ("Inf. Obra - CEP", _postal_code(works.text("end/CEP"))),
        ("Inf. Obra - CEP Ext.", works.text("end/endExt/cEndPost")),
        ("Insc. Imob.", works.text("inscImobFisc")),
        ("Inf. Imóvel - CIB", units.text("cCIB")),
        ("Inf. Imóvel - CEP", _postal_code(units.text("end/CEP"))),
        ("Insc. Imob.", units.text("inscImobFisc")),
        ("Cod. Evt.", event.text("idAtvEvt")),
        ("Doc. Tec.", extra.text("idDocTec")),
        ("Núm. Ped.", extra.text("xPed")),
        ("Item Ped.", extra.text("gItemPed/xItemPed")),
        ("Inf. A. T. Mun.", info.text("xOutInf")),
    )
    return [(label, value) for label, value in found if value]


def _approximate_taxes(info: _Group) -> str:
    """The totals Law 12.741/2012 asks to be told. Always there (note 12)."""
    taxes = info.group("DPS/infDPS/valores/trib/totTrib")
    simples = taxes.amount("pTotTribSN")
    if simples is not None:
        return f"Alíquota no Simples Nacional: {_percent(simples)}"

    def share(name: str) -> str:
        return (
            _money(taxes.amount(f"vTotTrib/vTotTrib{name}"))
            or _percent(taxes.amount(f"pTotTrib/pTotTrib{name}"))
            or _DASH
        )

    return (
        "Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: "
        f"Federais: {share('Fed')}; Estaduais: {share('Est')}; Municipais: {share('Mun')}"
    )


# --- making it fit one page ---------------------------------------------------


def _width(text: str, font: str = _FONT, size: float = 7) -> float:
    return stringWidth(text, font, size) / cm


def _shortened(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + _ELLIPSIS


def _fitted(text: str, width: float, limit: int = 2000, font: str = _FONT, size: float = 7) -> str:
    """The text on one line, ending in an ellipsis when it goes past the edge."""
    room = width - 2 * _PADDING
    text = _shortened(text, limit)
    if _width(text, font, size) <= room:
        return text
    kept = _largest(len(text), lambda n: _width(text[:n].rstrip() + _ELLIPSIS, font, size) <= room)
    return text[:kept].rstrip() + _ELLIPSIS


def _largest(limit: int, fits: Callable[[int], bool]) -> int:
    """The largest number up to `limit` that fits, or 0."""
    low, high = 0, limit
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def _wrapped(text: str) -> tuple[str, ...]:
    """Lines across the page. A word longer than one is cut where it ends."""
    room = _WIDTH - 2 * _PADDING
    lines: list[str] = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            longer = f"{line} {word}" if line else word
            if _width(longer) <= room:
                line = longer
                continue
            if line:
                lines.append(line)
            while _width(word) > room:
                size = max(1, _largest(len(word), lambda n: _width(word[:n]) <= room))
                lines.append(word[:size])
                word = word[size:]
            line = word
        lines.append(line)
    return tuple(lines) or (_DASH,)


def _blocks(info: _Group, key: str) -> list[_Block]:
    """Every block, with as much of the long texts as a page takes."""
    description = info.text("DPS/infDPS/serv/cServ/xDescServ") or _DASH
    comments = info.text("DPS/infDPS/serv/infoCompl/xInfComp") or ""
    further = [f"{label}: {value}" for label, value in _further(info)]
    fixed = [
        _identification(info, key), _iss(info), _federal(info), _consumption(info),
        _simples(info), _totals(info),
    ]  # fmt: skip

    def layout(contacts: int, service: str, comment: str) -> list[_Block]:
        """`contacts`: how many of the four address lines stay (note 1), the provider's last."""
        notes = " | ".join([*([f"Inf. Cont.: {comment}"] if comment else []), *further])
        identification, iss, federal, consumption, simples, totals = fixed
        return [
            identification,
            _provider(info, contacts > 0),
            *_others(info, contacts),
            _service(info, _wrapped(service)),
            iss,
            federal,
            consumption,
            simples,
            totals,
            [
                _Text("INFORMAÇÕES COMPLEMENTARES", _wrapped(notes) if notes else (), title=True),
                _Text(None, _wrapped(_approximate_taxes(info))),
            ],
        ]

    def fits(blocks: list[_Block]) -> bool:
        return _TOP + sum(line.height for block in blocks for line in block) <= _BOTTOM

    flat, flat_comments = " ".join(description.split()), " ".join(comments.split())
    for contacts, service, comment in (
        (4, description, comments),
        (4, flat, flat_comments),
        (3, flat, flat_comments),
        (2, flat, flat_comments),
        (1, flat, flat_comments),
        (0, flat, flat_comments),
    ):
        blocks = layout(contacts, service, comment)
        if fits(blocks):
            return blocks

    # The comments give way first, down to nothing if it takes that.
    service = _shortened(flat, 1300)

    def commented(size: int) -> list[_Block]:
        return layout(0, service, _shortened(flat_comments, size) if size > 3 else "")

    kept = _largest(len(flat_comments), lambda size: fits(commented(size)))
    if kept or fits(commented(0)):
        return commented(kept)
    kept = _largest(len(service), lambda size: fits(layout(0, _shortened(service, max(size, 4)), "")))
    return layout(0, _shortened(service, max(kept, 4)), "")


# --- drawing ------------------------------------------------------------------


class _Pen:
    """The canvas, measured from the top of the page in centimetres."""

    def __init__(self, page: Canvas) -> None:
        self.page = page

    def text(
        self,
        x: float,
        y: float,
        text: str,
        font: str = _FONT,
        size: float = 7,
        color: CMYKColor = _BLACK,
        centred: bool = False,
    ) -> None:
        """`y` is the baseline."""
        self.page.setFont(font, size)
        self.page.setFillColor(color)
        draw = self.page.drawCentredString if centred else self.page.drawString
        draw(x * cm, A4[1] - y * cm, text)

    def shade(self, x: float, y: float, width: float, height: float) -> None:
        self.page.setFillColor(_SHADE)
        self.page.rect(x * cm, A4[1] - (y + height) * cm, width * cm, height * cm, 0, 1)

    def rule(self, y: float) -> None:
        self.page.setStrokeColor(_BLACK)
        self.page.setLineWidth(0.5)
        self.page.line(_LEFT * cm, A4[1] - y * cm, (_LEFT + _WIDTH) * cm, A4[1] - y * cm)


def _span(field: _Field) -> float:
    last = _COLUMNS[field.column + field.span - 1]
    return last + _COLUMN - _COLUMNS[field.column]


def _draw(page: Canvas, info: _Group, key: str, watermark: str | None) -> None:
    pen = _Pen(page)
    blocks = [block for block in _blocks(info, key) if block]

    # The shades and the watermark go under every text.
    pen.shade(_LEFT, 0.30, _WIDTH, 1.16)
    y = _TOP
    for line in (line for block in blocks for line in block):
        for field in line.fields if isinstance(line, _Row) else ():
            if field.shaded:
                pen.shade(_COLUMNS[field.column], y + 0.02, _span(field), line.height - 0.04)
        if isinstance(line, _Text) and line.title:
            pen.shade(_LEFT, y + 0.02, _WIDTH, 0.34)
        if isinstance(line, _Notice):
            pen.shade(_LEFT, y + 0.01, _WIDTH, line.height - 0.02)
        y += line.height
    if watermark:
        _write_across(page, watermark)

    page.setStrokeColor(_BLACK)
    page.setLineWidth(1)
    page.rect(0.18 * cm, 0.18 * cm, A4[0] - 0.36 * cm, A4[1] - 0.36 * cm)
    _header(pen, info)
    y = _TOP
    for block in blocks:
        pen.rule(y - 0.01)
        for line in block:
            _draw_line(pen, line, y)
            y += line.height
    _qr_code(pen, key)


def _draw_line(pen: _Pen, line: _Line, y: float) -> None:
    if isinstance(line, _Notice):
        pen.text(_LEFT + _PADDING, y + 0.26, line.text, _BOLD)
    elif isinstance(line, _Text):
        y += 0.26
        if line.label is not None:
            pen.text(_LEFT + _PADDING, y, line.label, _BOLD, 7 if line.title else 6)
            y += _LINE + (0.04 if line.title else 0)
        for text in line.lines:
            pen.text(_LEFT + _PADDING, y, text)
            y += _LINE
    else:
        for field in line.fields:
            x, width = _COLUMNS[field.column] + _PADDING, _span(field)
            size = 7 if field.title or field.strong else 6
            pen.text(x, y + 0.26, _fitted(field.label, width, font=_BOLD, size=size), _BOLD, size)
            if not field.title:
                limit = 80 if field.span > 1 else 40
                pen.text(x, y + 0.54, _fitted(field.value or _DASH, width, limit))


def _header(pen: _Pen, info: _Group) -> None:
    pen.page.drawImage(
        str(_LOGO), 0.49 * cm, A4[1] - 1.29 * cm, 4.0 * cm, 0.85 * cm,
        mask="auto", preserveAspectRatio=True,
    )  # fmt: skip
    middle = 5.41 + 10.19 / 2
    pen.text(middle, 0.68, "DANFSe v2.1", _BOLD, 9, centred=True)
    pen.text(middle, 1.03, "Documento Auxiliar da NFS-e", _BOLD, 9, centred=True)
    dps = info.group("DPS/infDPS")
    if dps.text("tpAmb") != "1":
        pen.text(middle, 1.38, "NFS-e SEM VALIDADE JURÍDICA", _BOLD, 9, _RED, centred=True)
    x = _COLUMNS[3] + _PADDING
    if not (dps.text("serv/cServ/cTribNac") or "").startswith("99"):
        city = _joined(" / ", info.text("xLocEmi"), info.text("emit/enderNac/UF")) or _DASH
        for number, line in enumerate(_in_two(f"Município: {city}")):
            pen.text(x, 0.60 + number * 0.30, line, size=8)
    for y, label, options, value in (
        (1.14, "Ambiente Gerador", _GENERATED_BY, info.text("ambGer")),
        (1.38, "Tipo de Ambiente", _ENVIRONMENT, dps.text("tpAmb")),
    ):
        pen.text(x, y, f"{label}: {_described(options, value) or _DASH}", size=6)


def _in_two(text: str) -> Iterable[str]:
    """On one line, or two at a space when the city's name is long."""
    if _width(text, size=8) <= _COLUMN - 2 * _PADDING:
        return (text,)
    words, first = text.split(), ""
    while words and _width(f"{first} {words[0]}", size=8) <= _COLUMN - 2 * _PADDING:
        first = f"{first} {words.pop(0)}".strip()
    return (first, _fitted(" ".join(words), _COLUMN, size=8))


def _qr_code(pen: _Pen, key: str) -> None:
    side = 1.52 * cm
    code = QrCodeWidget(PUBLIC_PAGE + key, barWidth=side, barHeight=side, barBorder=0)
    drawing = Drawing(side, side)
    drawing.add(code)
    renderPDF.draw(drawing, pen.page, 17.48 * cm, A4[1] - 1.67 * cm - side)
    for number, line in enumerate(
        (
            "A autenticidade desta NFS-e pode ser verificada",
            "pela leitura deste código QR ou pela consulta da",
            "chave de acesso no portal nacional da NFS-e",
        )
    ):
        pen.text(15.80, 3.55 + number * 0.25, line, size=6)


def _write_across(page: Canvas, word: str) -> None:
    page.saveState()
    page.setFillColor(_WATERMARK)
    page.setFont(_FONT, 90)
    page.translate(A4[0] / 2, A4[1] / 2)
    page.rotate(52)
    page.drawCentredString(0, -30, word)
    page.restoreState()
