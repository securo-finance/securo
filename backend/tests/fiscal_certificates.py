"""Certificates made on the spot. Nobody's, signed by nobody, never saved."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import cache

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    NoEncryption,
    PrivateFormat,
    pkcs12,
)
from cryptography.x509.oid import NameOID

CNPJ = "11222333000181"
BRANCH = "11222333000262"
OTHER_CNPJ = "45997418000153"
PASSWORD = "correct horse"

CNPJ_OID = "2.16.76.1.3.3"
CPF_HOLDER_OID = "2.16.76.1.3.1"


@cache
def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_certificate(
    *,
    cnpj: str | None = CNPJ,
    oid: str = CNPJ_OID,
    name: str = "STUDIO AURORA LTDA",
    starts: timedelta = timedelta(days=-30),
    ends: timedelta = timedelta(days=335),
    signs: bool = True,
) -> x509.Certificate:
    now = datetime.now(timezone.utc)
    common_name = f"{name}:{cnpj}" if cnpj else name
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(_key().public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + starts)
        .not_valid_after(now + ends)
        .add_extension(
            x509.KeyUsage(
                digital_signature=signs,
                content_commitment=signs,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
    )
    if cnpj:
        text = cnpj.encode()
        value = bytes([0x13, len(text)]) + text  # a PrintableString
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.OtherName(x509.ObjectIdentifier(oid), value)]),
            critical=False,
        )
    return builder.sign(_key(), hashes.SHA256())


def make_old_pfx(password: str = PASSWORD) -> bytes:
    """Protected as older tools still export it: 3DES and SHA-1."""
    protection = (
        PrivateFormat.PKCS12.encryption_builder()
        .kdf_rounds(2048)
        .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
        .hmac_hash(hashes.SHA1())
        .build(password.encode())
    )
    return pkcs12.serialize_key_and_certificates(
        b"a1", _key(), make_certificate(), None, protection
    )


def make_pfx(password: str = PASSWORD, *, with_key: bool = True, **options) -> bytes:
    protection = BestAvailableEncryption(password.encode()) if password else NoEncryption()
    certificate = make_certificate(**options)
    if with_key:
        return pkcs12.serialize_key_and_certificates(b"a1", _key(), certificate, None, protection)
    return pkcs12.serialize_key_and_certificates(None, None, None, [certificate], protection)
