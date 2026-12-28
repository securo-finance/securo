"""The codes a note asks for, searched the way a person who doesn't know them would.

From the portal's own tables, read on 2026-12-27: Annex B v1.01 (national
service codes and NBS), Annex C (operation codes) and Annex VIII v01.02.00 (which
of them go together):
https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica

They help to choose and never decide what is valid: Sefin's own tables may be
newer, so a code typed by hand is still accepted.
"""
from __future__ import annotations

import csv
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.fiscal_documents.contract import Option
from app.fiscal_documents.nfse_nacional.municipalities import municipalities, state_of

LIMIT = 20

_ASSETS = Path(__file__).parent / "assets"
_FILLERS = frozenset("a as o os e de da das do dos em no na nos nas para por com um uma ou".split())
#: Words people use that the tables, some of them from 2003, do not.
_SAME = {
    "advogada": "advocacia",
    "advogado": "advocacia",
    "aluguel": "locacao",
    "app": "aplicativos",
    "apps": "aplicativos",
    "arquiteta": "arquitetura urbanismo",
    "arquiteto": "arquitetura urbanismo",
    "arquitetura": "arquitetura urbanismo",
    "aula": "instrucao",
    "aulas": "instrucao",
    "buffet": "bufe",
    "cabeleireira": "cabeleireiros",
    "cabeleireiro": "cabeleireiros",
    "coach": "treinamento",
    "computador": "informatica",
    "computadores": "informatica",
    "contador": "contabilidade",
    "contadora": "contabilidade",
    "copywriter": "redacao",
    "dentista": "odontologia",
    "design": "comunicacao visual",
    "designer": "comunicacao visual",
    "diarista": "limpeza manutencao e conservacao de imoveis",
    "eletricista": "instalacao eletrica",
    "faxina": "limpeza manutencao e conservacao de imoveis",
    "faxineira": "limpeza manutencao e conservacao de imoveis",
    "frete": "outros servicos de transporte",
    "influenciador": "propaganda",
    "influenciadora": "propaganda",
    "manicure": "manicuros",
    "marcenaria": "carpintaria",
    "marceneiro": "carpintaria",
    "marketing": "propaganda e publicidade",
    "motoboy": "coleta remessa",
    "notebook": "informatica",
    "nutricionista": "nutricao",
    "pedicure": "pedicuros",
    "pedreiro": "construcao civil",
    "personal": "ginastica",
    "professor": "instrucao",
    "professora": "instrucao",
    "redator": "redacao",
    "redatora": "redacao",
    "site": "atualizacao de paginas eletronicas",
    "sites": "atualizacao de paginas eletronicas",
    "software": "programas",
    "ti": "informatica",
    "video": "cinematografia",
    "videos": "cinematografia",
}
#: The same for words that only mean it together.
_PHRASES = {
    "professor particular": "professor",
    "professora particular": "professora",
    "redes sociais": "marketing",
    "social media": "marketing",
    "trafego pago": "marketing",
    "web design": "site",
    "web designer": "site",
}
#: Enough of a long word to find its relatives: `programador`, `programacao`.
_STEM = 6

_Row = tuple[str, str]
_LINKED = ("nbs", "operation_code", "tax_class")
#: Where the customer is and where the service was done.
_COUNTRIES = ("customer_country", "service_country")
#: Taxed in full. Every other class has conditions only the company knows it meets.
_FULL_TAX = "000001"
_REDUCED = "200"
#: What is sold abroad: articles 8 and 80 of LC 214. Annex VIII leaves them out.
#: https://dfe-portal.svrs.rs.gov.br/DFE/ClassificacaoTributaria
EXPORT_CLASSES = ("410004", "410027")


def _rows(name: str) -> list[list[str]]:
    with (_ASSETS / f"{name}.csv").open(encoding="utf-8", newline="") as file:
        return list(csv.reader(file))


@lru_cache
def _table(name: str) -> dict[str, str]:
    return {code: label for code, label in _rows(name)}


@lru_cache
def _links() -> dict[str, list[dict[str, str]]]:
    """By item of LC 116, the codes that go together."""
    links: dict[str, list[dict[str, str]]] = {}
    for item, *codes in _rows("service_links"):
        links.setdefault(item, []).append(dict(zip(_LINKED, codes, strict=True)))
    return links


def _digits(value: Any) -> str:
    return re.sub(r"[^0-9]", "", value) if isinstance(value, str) else ""


def _linked(config: Mapping[str, Any], *given: str) -> list[dict[str, str]]:
    """What goes with the service chosen, narrowed by the other codes given."""
    links = _links().get(_digits(config.get("service_code"))[:4], [])
    for key in given:
        code = _digits(config.get(key))
        links = [link for link in links if link[key] == code] or links
    return links


def _settled(links: Iterable[Mapping[str, str]], *keys: str) -> dict[str, str]:
    """The codes nobody has to be asked for: the only one there is, or full tax.

    Paying less is a right the company has to know it has, so it is never
    filled in. Paying in full needs none, so it is wherever it is possible.
    """
    links = list(links)
    found = {key: {link[key] for link in links} for key in keys}
    return {
        key: code
        for key, codes in found.items()
        for code in (codes & {_FULL_TAX} if key == "tax_class" else codes)
        if key == "tax_class" or len(codes) == 1
    }


def _plain(text: str) -> str:
    bare = unicodedata.normalize("NFKD", text.lower())
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in bare if not unicodedata.combining(c)))


def _words(query: str) -> list[str]:
    plain = f" {_plain(query).strip()} "
    for phrase, meaning in _PHRASES.items():
        plain = plain.replace(f" {phrase} ", f" {meaning} ")
    return [word for word in plain.split() if word not in _FILLERS]


def _score(words: list[str], text: str) -> int:
    """How well a text answers a search: whole words over their relatives."""
    text = f" {text}"
    total = 0
    for word in words:
        if word in _SAME and f" {_SAME[word]}" in text:
            total += 4  # Said on purpose, so over a word that happens to be there.
        elif f" {word}" in text:
            total += 3
        elif len(word) > _STEM and f" {word[:_STEM]}" in text:
            total += 1
    return total


def _search(rows: Iterable[_Row], query: str, texts: Mapping[str, str]) -> list[_Row]:
    """The rows that answer it, the best first. All of them with no query."""
    rows = list(rows)
    # `1.07` is how the law itself writes 01.07.
    digits = re.sub(r"[\s./-]", "", re.sub(r"^\s*(\d)\.(?=\d{2}\b)", r"0\1.", query))
    if digits.isdigit():
        exact = [row for row in rows if row[0] == digits]
        return exact or [row for row in rows if row[0].startswith(digits)]
    words = _words(query)
    if not words:
        return rows if not query.strip() else []
    scored = [(_score(words, texts[code]), (code, label)) for code, label in rows]
    return [row for score, row in sorted(scored, key=lambda each: -each[0]) if score]


@lru_cache
def _plain_table(name: str) -> dict[str, str]:
    return {code: _plain(label) for code, label in _table(name).items()}


@lru_cache
def _cities() -> dict[str, str]:
    return {code: f"{name}, {state_of(code)}" for code, name in municipalities().items()}


@lru_cache
def _plain_cities() -> dict[str, str]:
    return {code: _plain(label) for code, label in _cities().items()}


def _municipality(query: str, _config: Mapping[str, Any]) -> list[Option]:
    name = _plain(query).strip()
    if not name:
        return []
    found = _search(_cities().items(), query, _plain_cities())
    # São Paulo before São Paulo de Olivença, and both before Paulo Afonso.
    texts = _plain_cities()
    found.sort(
        key=lambda row: (
            name not in (texts[row[0]], texts[row[0]][:-3]),
            not texts[row[0]].startswith(name),
        )
    )
    return [Option(code, label) for code, label in found]


@lru_cache
def _service_texts() -> dict[str, str]:
    """A service also answers to the names of what the NBS files under it."""
    nbs = _plain_table("nbs")
    return {
        code: " ".join(
            [label, *sorted({nbs[link["nbs"]] for link in _links().get(code[:4], ())})]
        )
        for code, label in _plain_table("services").items()
    }


def _pays_in_simples(config: Mapping[str, Any]) -> bool:
    """Whether IBS and CBS are part of the monthly Simples or MEI payment.

    Their rates come from that regime then (technical note 009, section 2.4), so
    a reduced class takes nothing off them and full tax gives no right away:
    https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica
    """
    regime = config.get("tax_regime")
    return regime == "mei" or (
        regime == "simples" and config.get("simples_regime") in (None, "", "1")
    )


def _service_code(query: str, config: Mapping[str, Any]) -> list[Option]:
    names = _plain_table("services")
    abroad = _is_abroad(config)
    in_simples = _pays_in_simples(config) and not abroad

    def follow(code: str) -> dict[str, str]:
        if abroad:  # Whether an export pays is never a guess.
            return _follow(code) | {"tax_class": ""}
        if in_simples and _full_tax_fits(_classes(code)):
            return _follow(code) | {"tax_class": _FULL_TAX}
        return _follow(code)

    found = _search(_table("services").items(), query, _service_texts())
    words = _words(query)
    if words and not words[0].isdigit():
        # Its own name says more than what is filed under it.
        texts = _service_texts()
        found.sort(key=lambda row: -(_score(words, texts[row[0]]) + _score(words, names[row[0]])))
    return [
        Option(
            code,
            f"{code[:2]}.{code[2:4]}.{code[4:]} {label}",
            follow(code),
            () if in_simples else _to_review(code),
        )
        for code, label in found
    ]


def _follow(service: str) -> dict[str, str]:
    """The other codes go with the service: empty where there is still a choice."""
    return dict.fromkeys(_LINKED, "") | _settled(_linked({"service_code": service}), *_LINKED)


def _classes(service: str) -> set[str]:
    return {link["tax_class"] for link in _linked({"service_code": service})}


def _full_tax_fits(classes: Iterable[str]) -> bool:
    """Not where the service has a class of its own, as banks and health plans do."""
    classes = set(classes)
    return _FULL_TAX in classes or (
        bool(classes) and all(code.startswith(_REDUCED) for code in classes)
    )


def _to_review(service: str) -> tuple[str, ...]:
    """Filled in with full tax while some companies have a right to pay less."""
    classes = _classes(service)
    return ("tax_class",) if _FULL_TAX in classes and len(classes) > 1 else ()


def _is_abroad(config: Mapping[str, Any]) -> bool:
    return any(config.get(key) not in (None, "", "BR") for key in _COUNTRIES)


def _of_the_service(
    key: str, table: str, narrowed_by: tuple[str, ...], settles: tuple[str, ...]
) -> Callable[[str, Mapping[str, Any]], list[Option]]:
    def options(query: str, config: Mapping[str, Any]) -> list[Option]:
        links = _linked(config, *narrowed_by)
        fitting = dict.fromkeys(link[key] for link in links)
        if key == "tax_class" and _full_tax_fits(fitting):
            fitting.setdefault(_FULL_TAX)
        if key == "tax_class" and _is_abroad(config):
            fitting = dict.fromkeys(EXPORT_CLASSES) | fitting
        rows, texts = _table(table), _plain_table(table)
        found = _search([(code, rows[code]) for code in fitting], query, texts) if links else []
        # What goes with the service comes from the usual cases, not from all of them.
        found = found or _search(rows.items(), query, texts)
        return [
            Option(
                code,
                f"{code} {label}",
                _settled([link for link in links if link[key] == code], *settles),
            )
            for code, label in found
        ]

    return options


_FIELDS: dict[str, Callable[[str, Mapping[str, Any]], list[Option]]] = {
    "municipality": _municipality,
    "service_code": _service_code,
    "nbs": _of_the_service("nbs", "nbs", (), ("operation_code", "tax_class")),
    "tax_class": _of_the_service("tax_class", "tax_classes", ("nbs",), ("operation_code",)),
    "operation_code": _of_the_service("operation_code", "operations", ("nbs", "tax_class"), ()),
}


def options(field: str, query: str, config: Mapping[str, Any]) -> tuple[Option, ...]:
    search = _FIELDS.get(field)
    return tuple(search(query, config)[:LIMIT]) if search else ()
