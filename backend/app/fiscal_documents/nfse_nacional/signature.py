"""The XML signature the NFS-e layouts ask for: enveloped, over one element.

RSA with SHA-256 and inclusive canonicalization. The layout only says where
the signature goes, not the algorithm, so this choice and what is still to be
confirmed about it are in ADR 0111.
"""
from __future__ import annotations

import base64
import copy
import hashlib
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding
from lxml import etree

from app.fiscal_documents.certificate import Certificate
from app.fiscal_documents.contract import InvalidCredential
from app.fiscal_documents.nfse_nacional.schemas import parser

NAMESPACE = "http://www.w3.org/2000/09/xmldsig#"
_C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
_ENVELOPED = f"{NAMESPACE}enveloped-signature"
_RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
_SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"


def _add(parent: etree._Element, name: str, text: str | None = None, **attributes: str):
    child = etree.SubElement(parent, f"{{{NAMESPACE}}}{name}", attributes)
    child.text = text
    return child


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _canonical(element: etree._Element) -> bytes:
    # As a document of its own. Asked for part of a tree, lxml writes a stray
    # xmlns="" below the second level, and no one else gets the same digest.
    alone = etree.fromstring(etree.tostring(element, with_tail=False), parser())
    return etree.tostring(alone, method="c14n")


def sign(document: etree._Element, certificate: Certificate) -> bytes:
    """The bytes to send: `document` with its first child signed.

    They are final. Parsing and writing them again could break the signature.
    """
    key = certificate.key
    if not isinstance(key, rsa.RSAPrivateKey):
        raise InvalidCredential("This certificate can't sign an NFS-e.", reason="wrong_kind")
    root = copy.deepcopy(document)
    signed = root[0]

    # In place before anything is canonicalized: the namespaces around an
    # element are part of its canonical form.
    nsmap: Any = {None: NAMESPACE}
    signature = etree.SubElement(root, f"{{{NAMESPACE}}}Signature", nsmap=nsmap)
    info = _add(signature, "SignedInfo")
    _add(info, "CanonicalizationMethod", Algorithm=_C14N)
    _add(info, "SignatureMethod", Algorithm=_RSA_SHA256)
    reference = _add(info, "Reference", URI=f"#{signed.attrib['Id']}")
    transforms = _add(reference, "Transforms")
    _add(transforms, "Transform", Algorithm=_ENVELOPED)
    _add(transforms, "Transform", Algorithm=_C14N)
    _add(reference, "DigestMethod", Algorithm=_SHA256)
    _add(reference, "DigestValue", _encode(hashlib.sha256(_canonical(signed)).digest()))

    value = key.sign(_canonical(info), padding.PKCS1v15(), hashes.SHA256())
    _add(signature, "SignatureValue", _encode(value))
    holder = _add(_add(signature, "KeyInfo"), "X509Data")
    _add(holder, "X509Certificate", _encode(certificate.leaf.public_bytes(Encoding.DER)))
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True)
