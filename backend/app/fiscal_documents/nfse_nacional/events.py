"""What happens to an NFS-e after it is issued: events, layout 1.02.

The layout and the rules (E0802 and the like) are in annex II:
https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-ii-sefin-adn-pedregevt-evt-snnfse-v1.02-20261208.xlsx
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from lxml import etree

from app.fiscal_documents.contract import Environment, MissingData, MissingField
from app.fiscal_documents.nfse_nacional.dps import (
    BRASILIA,
    NAMESPACE,
    VERSION,
    add,
)
from app.fiscal_documents.nfse_nacional.text import to_latin

CANCELLATION = "101101"
REPLACEMENT = "105102"
#: Every event that ends a note: asked for by the company, by replacing it, by
#: the city granting it and by the city on its own.
ENDINGS = (CANCELLATION, REPLACEMENT, "105104", "305101")
#: The note already has this event.
SAME_EVENT = "E0802"
#: It has another one that doesn't go with this: it was ended some other way, or
#: it still stands and the city has a request about it to answer (FAQ, 9.4).
OTHER_EVENT = "E0840"

NEEDS_REASON = "fiscalDocuments.cancel.needsReason"
#: An error in the note, a service not provided, something else.
_REASON_CODES = ("1", "2", "9")
_SHORTEST, _LONGEST = 15, 255


def company_of(access_key: str) -> str:
    """The CNPJ in an access key: city, environment, kind of tax id, tax id."""
    return access_key[9:23]


def cancellation(
    access_key: str,
    environment: Environment,
    reason: str,
    reason_code: str | None,
    now: datetime,
) -> etree._Element:
    """The request to cancel a note, unsigned."""
    text, lost = to_latin(re.sub(r"\s+", " ", reason))
    code = reason_code or "9"
    missing = []
    if lost or not _SHORTEST <= len(text) <= _LONGEST:
        missing.append(MissingField("reason", NEEDS_REASON))
    if code not in _REASON_CODES:
        missing.append(MissingField("reason_code", NEEDS_REASON))
    if missing:
        raise MissingData(tuple(missing))

    nsmap: Any = {None: NAMESPACE}  # the stubs know no default namespace
    root = etree.Element(f"{{{NAMESPACE}}}pedRegEvento", nsmap=nsmap, versao=VERSION)
    info = add(root, "infPedReg")
    info.set("Id", f"PRE{access_key}{CANCELLATION}")
    add(info, "tpAmb", "1" if environment is Environment.PRODUCTION else "2")
    add(info, "verAplic", "Securo")
    add(info, "dhEvento", now.astimezone(BRASILIA).isoformat(timespec="seconds"))
    add(info, "CNPJAutor", company_of(access_key))
    add(info, "chNFSe", access_key)
    event = add(info, f"e{CANCELLATION}")
    add(event, "xDesc", "Cancelamento de NFS-e")
    add(event, "cMotivo", code)
    add(event, "xMotivo", text)
    return root
