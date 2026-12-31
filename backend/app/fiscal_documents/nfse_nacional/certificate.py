"""The company certificate that signs a DPS and opens the connection to Sefin.

The rules are the ones Sefin Nacional applies, in annex I of layout 1.02,
sheets "RN_RECEP_DPS" (E1200 to E1209) and "RN DPS_NFS-e 1.02" (E0715, E0716
and the one on who may sign):
https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo-i-sefin-adn-dps-nfse-snnfse-v1-02-20261210.xlsx

The chain up to ICP-Brasil and revocation are left to Sefin, which checks both
on every call. Checking them here would mean one more outbound call.
"""
from __future__ import annotations

from datetime import datetime

from cryptography import x509

from app.fiscal.validators import normalise_upper_alnum
from app.fiscal_documents.certificate import Certificate, other_name, read_certificate
from app.fiscal_documents.contract import CredentialInfo, InvalidCredential

#: Where an ICP-Brasil certificate carries its company's CNPJ (E1209, E0716).
CNPJ_OID = "2.16.76.1.3.3"
#: A head office signs for its branches and the other way round: what has to
#: match is the CNPJ's base, its first eight characters.
_BASE = 8


def _signs(certificate: x509.Certificate) -> bool:
    try:
        usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        return False
    return usage.digital_signature


def open_company_certificate(
    data: bytes, password: str, cnpj: str | None, now: datetime | None = None
) -> tuple[Certificate, CredentialInfo]:
    """The certificate, if `cnpj` may issue with it. Any company's when it is None."""
    certificate = read_certificate(data, password, now)
    held = normalise_upper_alnum(other_name(certificate.leaf, CNPJ_OID) or "")
    if not held or not _signs(certificate.leaf):
        raise InvalidCredential(
            "This is not a company certificate. Use the company's e-CNPJ, type A1.",
            reason="wrong_kind",
        )
    if cnpj and held[:_BASE] != normalise_upper_alnum(cnpj)[:_BASE]:
        raise InvalidCredential(
            f"This certificate belongs to CNPJ {held}, not to this workspace's company.",
            reason="other_holder",
        )
    # The common name of an e-CNPJ is the company's name and its CNPJ.
    holder = (certificate.holder or "").removesuffix(f":{held}") or None
    return certificate, CredentialInfo(holder, held, certificate.valid_until)
