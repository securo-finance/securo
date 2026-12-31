"""Talking to Sefin Nacional and to the ADN: HTTPS with the company's certificate.

What the services take and answer is in their Swagger pages, linked from
https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/apis-prod-restrita-e-producao

Every failure becomes one of the contract's errors here. The line that matters
runs between a write that certainly wasn't taken (`Unavailable`, `Refused`) and
one nobody can tell about (`UnknownOutcome`): when in doubt, it is the second.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import secrets
import ssl
import tempfile
import zlib
from dataclasses import dataclass
from typing import Any, NoReturn

import httpx
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    PrivateFormat,
)

from app.fiscal_documents.certificate import Certificate
from app.fiscal_documents.contract import (
    Environment,
    InvalidCredential,
    Refusal,
    Refused,
    Unavailable,
    UnknownOutcome,
)

#: Far above any note, far below what would hurt the server.
_MAX_ANSWER = 10 * 1024 * 1024
#: Reading waits longer: Sefin answers a DPS only after it made the note.
_TIMEOUT = httpx.Timeout(30, connect=10, read=60)

#: The connection was never made, so nothing was sent.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
#: How the other side says, in TLS, that it won't talk to this certificate.
_TLS_REFUSAL = re.compile(
    "ALERT_(HANDSHAKE_FAILURE|ACCESS_DENIED|UNKNOWN_CA|.*CERTIFICATE)|CERTIFICATE_REQUIRED"
)
#: What is wrong with the certificate, by Sefin's code. Annex I, sheet
#: "RN_RECEP_DPS": E1200 to E1209 are all about the one that opened the call.
_CREDENTIAL_CODE = re.compile(r"E120[0-9]")
_CREDENTIAL_REASONS = {"E1203": "expired", "E1209": "wrong_kind"}


@dataclass(frozen=True)
class Hosts:
    sefin: str
    parameters: str


#: Constants, so that a certificate is only ever shown to these (ADR 0110).
#: In production each layout has an address: this one is for 1.02.
HOSTS = {
    Environment.TEST: Hosts(
        "https://sefin.producaorestrita.nfse.gov.br/API/SefinNacional",
        "https://adn.producaorestrita.nfse.gov.br/parametrizacao",
    ),
    Environment.PRODUCTION: Hosts(
        "https://sefin.nfse.gov.br/v2", "https://adn.nfse.gov.br/parametrizacao"
    ),
}


class NotFound(Exception):
    """The service answered, and it has no such thing."""


def tls_context(certificate: Certificate, trust: str | None = None) -> ssl.SSLContext:
    """Checks the server as usual and shows it the certificate.

    Python only loads a key from a file. The one written here is encrypted with
    a password that never leaves this function, and is gone before it returns.
    `trust` is a CA file to use instead of the public ones.
    """
    context = ssl.create_default_context(cafile=trust) if trust else httpx.create_ssl_context()
    password = secrets.token_urlsafe(32).encode()
    pem = certificate.key.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(password)
    )
    for each in (certificate.leaf, *certificate.chain):
        pem += each.public_bytes(Encoding.PEM)
    descriptor, path = tempfile.mkstemp(prefix="securo-")  # readable by its owner alone
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(pem)
        context.load_cert_chain(path, password=password)
    except ssl.SSLError:
        raise InvalidCredential(
            "This certificate can't open a connection.", reason="wrong_kind"
        ) from None
    finally:
        os.unlink(path)
    return context


def pack(document: bytes) -> str:
    """How the services take a document: compressed, then as text."""
    compressor = zlib.compressobj(wbits=31)
    return base64.b64encode(compressor.compress(document) + compressor.flush()).decode("ascii")


def unpack(value: Any) -> bytes:
    """The document as it was made, to the byte. Raises `ValueError`."""
    if not isinstance(value, str):
        raise ValueError("no document in the answer")
    unzip = zlib.decompressobj(wbits=31)
    try:
        document = unzip.decompress(base64.b64decode(value, validate=True), _MAX_ANSWER)
    except (binascii.Error, zlib.error) as error:
        raise ValueError("the document in the answer can't be read") from error
    if not unzip.eof:
        raise ValueError("the document in the answer is cut or too large")
    return document


def unpack_event(answer: dict[str, Any]) -> bytes:
    """An event read back. Raises `ValueError`.

    The Swagger page has it as every other document. What Sefin answers
    (2026-12-30) is a list of one, with the document in base64 twice.
    """
    listed = answer.get("eventos")
    if not isinstance(listed, list):
        return unpack(answer.get("eventoXmlGZipB64"))
    value = listed[0].get("arquivoXml") if listed and isinstance(listed[0], dict) else None
    if not isinstance(value, str):
        raise ValueError("no event in the answer")
    try:
        inner = base64.b64decode(value, validate=True)
    except binascii.Error as error:
        raise ValueError("the event in the answer can't be read") from error
    return unpack(value if inner.startswith(b"\x1f\x8b") else inner.decode("ascii"))


def _read_json(response: httpx.Response) -> dict[str, Any] | None:
    """The body, or None: a proxy or a page in front answers in HTML."""
    try:
        body = json.loads(response.content)
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _refusals(body: dict[str, Any] | None) -> tuple[Refusal, ...]:
    """The reasons, in the words received: a list or one, under either name."""
    if body is None:
        return ()
    listed = body.get("erros")
    if not isinstance(listed, list):
        listed = body.get("erro")
    errors = listed if isinstance(listed, list) else [listed]
    found = []
    for error in errors:
        if not isinstance(error, dict):
            continue
        # The names come in either case, depending on the service.
        said = {str(key).lower(): str(value).strip() for key, value in error.items() if value}
        words = [said[key] for key in ("descricao", "mensagem", "complemento") if key in said]
        if words or "codigo" in said:
            code = said.get("codigo", "")
            found.append(Refusal(code or "?", " ".join(dict.fromkeys(words)) or code))
    return tuple(found)


def _tls_refused(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ssl.SSLError) and _TLS_REFUSAL.search(error.reason or ""):
            return True
        error = error.__cause__ or error.__context__
    return False


def _not_accepted(refusals: tuple[Refusal, ...] = ()) -> InvalidCredential:
    for refusal in refusals:
        if _CREDENTIAL_CODE.fullmatch(refusal.code):
            return InvalidCredential(
                f"The certificate was not accepted. {refusal.code}: {refusal.message}",
                reason=_CREDENTIAL_REASONS.get(refusal.code, "rejected"),
                field="certificate",
            )
    return InvalidCredential("The certificate was not accepted.", field="certificate")


class Client:
    """One connection with one certificate, for one operation."""

    def __init__(self, hosts: Hosts, context: ssl.SSLContext) -> None:
        self._hosts = hosts
        # Redirects stay off, httpx's default: nothing leaves for another host.
        self._http = httpx.AsyncClient(
            verify=context, timeout=_TIMEOUT, headers={"Accept": "application/json"}
        )

    async def __aenter__(self) -> Client:
        await self._http.__aenter__()
        return self

    async def __aexit__(self, *error: Any) -> None:
        await self._http.__aexit__(*error)

    async def send(self, path: str, body: dict[str, str]) -> dict[str, Any]:
        """A write to Sefin, once. What it answers when it took it."""
        try:
            response = await self._exchange("POST", self._hosts.sefin + path, body)
        except _NOT_SENT as error:
            self._out_of_reach(error)
        except (httpx.HTTPError, OSError, ValueError) as error:
            if _tls_refused(error):
                raise _not_accepted() from None
            raise UnknownOutcome("The answer was lost.") from error
        answer = _read_json(response)
        status = response.status_code
        if 200 <= status < 300 and answer is not None:
            return answer
        if status < 300 or status == 408 or status >= 500:
            raise UnknownOutcome(f"Sefin's answer doesn't say what happened (HTTP {status}).")
        self._turned_down(status, answer)

    async def find(self, path: str) -> dict[str, Any]:
        """A read from Sefin. Raises `NotFound` when it says it has none."""
        return await self._get(self._hosts.sefin + path)

    async def parameter(self, path: str) -> dict[str, Any]:
        """A read of what a city has set up."""
        return await self._get(self._hosts.parameters + path)

    async def _get(self, url: str) -> dict[str, Any]:
        try:
            response = await self._exchange("GET", url)
        except (httpx.HTTPError, OSError, ValueError) as error:
            self._out_of_reach(error)
        answer = _read_json(response)
        status = response.status_code
        if status == 200 and answer is not None:
            return answer
        # In JSON only: a wrong address or a page in front says 404 as well,
        # and "it was never issued" is a promise.
        if status == 404 and answer is not None:
            raise NotFound
        if status < 400 or status in (404, 408) or status >= 500:
            raise Unavailable(f"The service is out of order (HTTP {status}).")
        self._turned_down(status, answer)

    async def _exchange(
        self, method: str, url: str, body: dict[str, str] | None = None
    ) -> httpx.Response:
        """The whole answer, up to a size."""
        async with self._http.stream(method, url, json=body) as response:
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content += chunk
                if len(content) > _MAX_ANSWER:
                    raise ValueError("the answer is too large")
        return httpx.Response(response.status_code, content=bytes(content))

    def _out_of_reach(self, error: Exception) -> NoReturn:
        if _tls_refused(error):
            raise _not_accepted() from None
        raise Unavailable("The service is out of reach.") from error

    def _turned_down(self, status: int, answer: dict[str, Any] | None) -> NoReturn:
        """A 3xx or a 4xx: whatever was asked for wasn't done."""
        refusals = _refusals(answer)
        if any(_CREDENTIAL_CODE.fullmatch(refusal.code) for refusal in refusals):
            raise _not_accepted(refusals)
        if refusals and status != 429:
            raise Refused(refusals)
        if status in (401, 403):
            raise _not_accepted()
        raise Unavailable(f"The service didn't take the request (HTTP {status}).")
