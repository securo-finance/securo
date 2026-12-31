"""The official NFS-e schemas, layout 1.02, exactly as published.

https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/esquemas-xsd-v1.02-20261208.zip

A document is held against them right before it leaves, so what Sefin would
refuse for its shape never goes out. Nothing here is fetched: the files import
each other by name.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from lxml import etree

_FOLDER = Path(__file__).parent
_ELEMENT = re.compile(r"Element '(?:\{[^}]*\})?(\w+)'")


class SchemaError(Exception):
    """The document doesn't fit the layout. A bug here, not something to fill in.

    Carries the names of the elements only: what they hold is a client's data.
    """


def parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)


@lru_cache
def _schema(name: str) -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(_FOLDER / f"{name}_v1.02.xsd", parser()))


def check_schema(document: bytes, name: str = "DPS") -> None:
    """`name` is the file's: `DPS`, `NFSe`, `pedRegEvento` or `evento`."""
    schema = _schema(name)
    if schema.validate(etree.fromstring(document, parser())):
        return
    # The log quotes the values, so only the names in it go further than here.
    found = (_ELEMENT.match(error.message) for error in schema.error_log)
    names = dict.fromkeys(match[1] for match in found if match)
    raise SchemaError(f"{name} doesn't fit layout 1.02 at: {', '.join(names)}")
