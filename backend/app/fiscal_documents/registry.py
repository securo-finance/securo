"""Where Securo finds an issuer (ADR 0109).

Every issuer comes through here, whatever is behind it. Those in this
repository are listed in `_BUILT_IN` and imported when first asked for; a
plugin or an external one calls `register_issuer`.
"""
from __future__ import annotations

from importlib import import_module

from app.fiscal_documents.contract import FiscalIssuer, IssuerSpec
from app.models.product import PRODUCT_KINDS
from app.services.fiscal_need_service import NONE

#: Issuer key to (module, class).
_BUILT_IN: dict[str, tuple[str, str]] = {
    "nfse-nacional": ("app.fiscal_documents.nfse_nacional.issuer", "NfseNacional"),
}

_REGISTERED: dict[str, FiscalIssuer] = {}


class UnknownIssuer(LookupError):
    """No issuer answers by this key."""


def _check(spec: IssuerSpec) -> None:
    if not spec.key or not spec.jurisdiction or not spec.document_type:
        raise ValueError("An issuer needs a key, a jurisdiction and a document type")
    if spec.jurisdiction != spec.jurisdiction.upper():
        raise ValueError(f"Jurisdiction {spec.jurisdiction!r} must be uppercase")
    if spec.document_type != spec.document_type.lower():
        raise ValueError(f"Document type {spec.document_type!r} must be lowercase")
    if not spec.environments:
        raise ValueError(f"Issuer {spec.key!r} has no environment")
    if spec.document_type == NONE:
        raise ValueError(f"{NONE!r} means no document")
    if not spec.kinds or not set(spec.kinds) <= set(PRODUCT_KINDS):
        raise ValueError(f"Issuer {spec.key!r} must be for one of {PRODUCT_KINDS}")
    keys = [item.key for item in spec.config_fields]
    if len(keys) != len(set(keys)):
        raise ValueError(f"Issuer {spec.key!r} repeats a config field")


def register_issuer(issuer: FiscalIssuer) -> None:
    """Add an issuer. A key belongs to one issuer: documents are saved with it."""
    _check(issuer.spec)
    key = issuer.spec.key
    if key in _BUILT_IN or key in _REGISTERED:
        raise ValueError(f"An issuer is already registered as {key!r}")
    _REGISTERED[key] = issuer


def unregister_issuer(key: str) -> None:
    """Take out an issuer that was registered. Built-in ones stay."""
    _REGISTERED.pop(key, None)


def _load(key: str) -> FiscalIssuer:
    module, name = _BUILT_IN[key]
    return getattr(import_module(module), name)()


def get_issuer(key: str) -> FiscalIssuer:
    if key in _REGISTERED:
        return _REGISTERED[key]
    if key in _BUILT_IN:
        return _load(key)
    raise UnknownIssuer(key)


def issuers_for(jurisdiction: str | None, document_type: str | None = None) -> list[FiscalIssuer]:
    """The issuers a workspace may choose from, built-in first.

    A workspace with no jurisdiction has none: there is no document to issue.
    """
    if not jurisdiction:
        return []
    everyone = [*(_load(key) for key in _BUILT_IN), *_REGISTERED.values()]
    return [
        issuer
        for issuer in everyone
        if issuer.spec.jurisdiction == jurisdiction.upper()
        and document_type in (None, issuer.spec.document_type)
    ]
