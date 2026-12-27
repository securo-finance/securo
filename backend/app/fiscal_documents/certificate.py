"""Reading a certificate file (PKCS #12, `.pfx` or `.p12`).

What any issuer that signs with one needs. What a country writes inside its
certificates belongs to the issuer.
"""
from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from app.fiscal_documents.contract import InvalidCredential

# version 3, then a pkcs7-data content: how every PKCS #12 file starts,
# readable without its password.
_VERSION = b"\x02\x01\x03"
_PKCS7_DATA = bytes.fromhex("06092a864886f70d010701")

#: Any real file opens in a fraction of this.
OPENING_SECONDS = 10.0
#: Its input: the password's length in 4 bytes, the password, the file. Says nothing.
_OPEN_ONCE = """
import sys
from cryptography.hazmat.primitives.serialization import pkcs12
given = sys.stdin.buffer.read()
end = 4 + int.from_bytes(given[:4], "big")
try:
    pkcs12.load_key_and_certificates(given[end:], given[4:end])
except Exception:
    pass
"""


@dataclass(frozen=True)
class Certificate:
    key: PrivateKeyTypes = field(repr=False)
    leaf: x509.Certificate
    chain: tuple[x509.Certificate, ...]

    @property
    def holder(self) -> str | None:
        names = self.leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        return str(names[0].value) if names else None

    @property
    def valid_until(self) -> datetime:
        return self.leaf.not_valid_after_utc


def _is_pkcs12(data: bytes) -> bool:
    head = data[:64]
    return data[:1] == b"\x30" and _VERSION in head and _PKCS7_DATA in head


async def check_opening_time(data: bytes, passwords: Iterable[str]) -> None:
    """Refuse a file made to take minutes to open. For one that just arrived.

    How long it takes is written in the file, some of it under its password, and
    opening it stops everything else in the process. So it is tried in another
    one first, which can be stopped. Whether it opens is for `read_certificate`.
    """
    if not _is_pkcs12(data):
        return
    for password in passwords:
        word = password.encode("utf-8")
        trial = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            _OPEN_ONCE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(
                trial.communicate(len(word).to_bytes(4, "big") + word + data), OPENING_SECONDS
            )
        except TimeoutError:
            raise InvalidCredential(
                "This file takes too long to open. Export the certificate again.",
                reason="not_a_certificate",
            ) from None
        finally:
            if trial.returncode is None:
                trial.kill()
                await trial.wait()


def read_certificate(data: bytes, password: str, now: datetime | None = None) -> Certificate:
    """Open it, and refuse one that can't sign today."""
    now = now or datetime.now(timezone.utc)
    if not _is_pkcs12(data):
        raise InvalidCredential(
            "This is not a certificate file. Send the .pfx or .p12 file.",
            reason="not_a_certificate",
        )
    try:
        key, leaf, chain = pkcs12.load_key_and_certificates(data, password.encode("utf-8"))
    except ValueError:
        # The library's message is dropped, and so is its traceback.
        raise InvalidCredential(
            "The password doesn't open this certificate.", reason="wrong_password"
        ) from None
    if key is None or leaf is None:
        raise InvalidCredential(
            "This file has no private key, so it can't sign. Export it again with the key.",
            reason="no_private_key",
        )
    if now > leaf.not_valid_after_utc:
        raise InvalidCredential(
            f"This certificate expired on {leaf.not_valid_after_utc:%Y-%m-%d}.", reason="expired"
        )
    if now < leaf.not_valid_before_utc:
        raise InvalidCredential(
            f"This certificate is only valid from {leaf.not_valid_before_utc:%Y-%m-%d}.",
            reason="not_yet_valid",
        )
    return Certificate(key, leaf, tuple(chain))


def other_name(certificate: x509.Certificate, oid: str) -> str | None:
    """The text a certificate carries under `oid` in its alternative names."""
    try:
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return None
    for name in names.get_values_for_type(x509.OtherName):
        if name.type_id.dotted_string == oid:
            # A DER string, whichever type it is: tag, length, characters.
            value = name.value
            if len(value) < 2 or value[1] >= 0x80:
                return None
            return value[2 : 2 + value[1]].decode("latin-1").strip()
    return None
