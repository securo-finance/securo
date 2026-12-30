"""Sefin Nacional and the ADN on this machine, over HTTPS with client certificates.

It does what the published schemas and rules say, not what anyone hopes: a
document off the schema, with a broken signature or with a number already used
is turned down with the code the government uses. `fail` makes the next call
go wrong in a chosen way.

The answers' shapes are the ones in the services' Swagger. Only the rules the
flow depends on are here; the rest are Sefin's.
"""
from __future__ import annotations

import base64
import gzip
import json
import re
import socket
import ssl
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from lxml import etree
from signxml.exceptions import InvalidDigest, InvalidSignature
from signxml.verifier import SignatureConfiguration, XMLVerifier

from app.fiscal_documents.certificate import Certificate, other_name
from app.fiscal_documents.nfse_nacional.certificate import CNPJ_OID
from app.fiscal_documents.nfse_nacional.client import Hosts
from app.fiscal_documents.nfse_nacional.dps import NAMESPACE, VERSION, add
from app.fiscal_documents.nfse_nacional.schemas import SchemaError, check_schema, parser
from app.fiscal_documents.nfse_nacional.signature import sign
from tests import fiscal_certificates

_BRASILIA = timezone(timedelta(hours=-3))
_NS = {"n": NAMESPACE}
_SIGNATURE = "{http://www.w3.org/2000/09/xmldsig#}Signature"


@dataclass(frozen=True)
class Fault:
    """What goes wrong with one call. Without a status the connection drops."""

    #: Whether the simulator does what was asked before failing.
    done: bool = False
    status: int | None = None
    body: bytes = b""
    content_type: str = "application/json"
    #: Seconds before answering.
    wait: float = 0


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    body: dict[str, Any] | None


@dataclass
class _Failure(Exception):
    status: int
    code: str
    message: str


@dataclass
class Simulator:
    #: City code to its agreement, and (city, service) to its rates.
    cities: dict[str, dict[str, Any]] = field(default_factory=dict)
    rates: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    highest_tls: ssl.TLSVersion = ssl.TLSVersion.TLSv1_2  # what the real one speaks

    notes: dict[str, bytes] = field(default_factory=dict)
    #: DPS id to access key.
    keys: dict[str, str] = field(default_factory=dict)
    #: (access key, kind) to the event.
    events: dict[tuple[str, str], bytes] = field(default_factory=dict)
    #: What arrived, in order.
    calls: list[Call] = field(default_factory=list)
    _faults: list[tuple[str, str, Fault]] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    # --- for the tests -------------------------------------------------------------

    def __enter__(self) -> Simulator:
        self._folder = tempfile.TemporaryDirectory()
        folder = Path(self._folder.name)
        (folder / "ca.pem").write_bytes(
            fiscal_certificates.pem(fiscal_certificates.authority())
        )
        (folder / "server.pem").write_bytes(
            fiscal_certificates.pem(fiscal_certificates.server_certificate())
            + fiscal_certificates.private_key().private_bytes(
                Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
            )
        )
        self.trust = str(folder / "ca.pem")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.maximum_version = self.highest_tls
        context.load_cert_chain(folder / "server.pem")
        context.load_verify_locations(self.trust)
        context.verify_mode = ssl.CERT_REQUIRED

        self._server = _Server(("127.0.0.1", 0), _handler_for(self))
        self._server.socket = context.wrap_socket(
            self._server.socket, server_side=True, do_handshake_on_connect=False
        )
        address = f"https://127.0.0.1:{self._server.server_address[1]}"
        self.hosts = Hosts(f"{address}/sefin", f"{address}/parametrizacao")
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *error: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._folder.cleanup()

    def fail(self, method: str, path: str, fault: Fault) -> None:
        """The next call with this method whose path matches goes like this."""
        self._faults.append((method, path, fault))

    def sent(self, method: str, path: str = "") -> list[Call]:
        return [call for call in self.calls if call.method == method and path in call.path]

    def end(self, key: str, kind: str) -> None:
        """An event that came from somewhere else: the portal, the city."""
        self.events[key, kind] = self._event(key, kind, None)

    # --- the services ----------------------------------------------------------------

    def fault_for(self, method: str, path: str) -> Fault | None:
        with self._lock:
            for index, (wanted, pattern, fault) in enumerate(self._faults):
                if wanted == method and re.search(pattern, path):
                    del self._faults[index]
                    return fault
        return None

    def answer(self, call: Call, cnpj: str) -> tuple[int, dict[str, Any]]:
        routes: list[tuple[str, str, Callable[..., tuple[int, dict[str, Any]]]]] = [
            ("POST", r"/sefin/nfse", self._issue),
            ("GET", r"/sefin/dps/(\w+)", self._find),
            ("GET", r"/sefin/nfse/(\w+)", self._read),
            ("POST", r"/sefin/nfse/(\w+)/eventos", self._register),
            ("GET", r"/sefin/nfse/(\w+)/eventos/(\d+)/(\d+)", self._read_event),
            ("GET", r"/parametrizacao/(\d+)/convenio", self._agreement),
            ("GET", r"/parametrizacao/(\d+)/([\d.]+)/([^/]+)/aliquota", self._rate),
        ]
        with self._lock:
            for method, pattern, handler in routes:
                match = re.fullmatch(pattern, call.path)
                if match and method == call.method:
                    try:
                        return handler(*match.groups(), body=call.body, cnpj=cnpj)
                    except _Failure as failure:
                        error = {"codigo": failure.code, "descricao": failure.message}
                        # Three services, three shapes, as the test environment has them.
                        if call.path == "/sefin/nfse":
                            said: dict[str, Any] = {"erros": [error]}
                        elif call.path.endswith("/eventos"):
                            said = {"erro": [error]}
                        else:
                            said = {"erro": error}
                        return failure.status, self._stamped(said)
        raise LookupError(call.path)

    @staticmethod
    def _stamped(body: dict[str, Any]) -> dict[str, Any]:
        return {"tipoAmbiente": 2, "versaoAplicativo": "SIMULATOR", "dataHoraProcessamento": _now(),
                **body}  # fmt: skip

    def _issue(self, *, body: Any, cnpj: str) -> tuple[int, dict[str, Any]]:
        xml = _unpacked(body, "dpsXmlGZipB64")
        root = _checked(xml, "DPS", "E1235", "Falha no esquema XML do DF-e.")
        info = root[0]
        identifier = info.get("Id") or ""
        if _text(info, "tpAmb") != "2":
            raise _Failure(400, "E0006", "Ambiente informado diverge do ambiente de recebimento.")
        if datetime.fromisoformat(_text(info, "dhEmi")) > datetime.fromisoformat(_now()):
            raise _Failure(
                400, "E0008", "A data e hora de emissão não pode ser posterior ao processamento."
            )
        own = _text(info, "prest/n:CNPJ")
        if own[:8] != cnpj[:8]:
            raise _Failure(400, "E0716", "O CNPJ base da assinatura difere do emitente.")
        if identifier in self.keys:
            raise _Failure(
                400, "E0014", "O conjunto de série, número e emitente da DPS já existe em uma NFS-e."
            )
        number = len(self.notes) + 1
        key = _access_key(_text(info, "cLocEmi"), own, number, _text(info, "serie"))
        self.notes[key] = _note(key, number, root)
        self.keys[identifier] = key
        return 201, self._stamped(
            {"idDps": identifier, "chaveAcesso": key, "nfseXmlGZipB64": packed(self.notes[key]),
             "alertas": None}
        )  # fmt: skip

    def _find(self, identifier: str, **_: Any) -> tuple[int, dict[str, Any]]:
        # As the test environment answered on 2026-12-30: the id without its prefix.
        if not re.fullmatch(r"[0-9A-Z]{42}", identifier):
            raise _Failure(
                400, "E2400", "Identificador mal formado. O ID da DPS deve conter 42 números."
            )
        if f"DPS{identifier}" not in self.keys:
            raise _Failure(
                404, "E2404", "Não foi gerada uma NFS-e com o identificador de DPS informado"
            )
        key = self.keys[f"DPS{identifier}"]
        return 200, self._stamped({"idDps": f"DPS{identifier}", "chaveAcesso": key})

    def _known(self, key: str) -> bytes:
        if key not in self.notes:
            raise _Failure(404, "E2220", "Chave de acesso não encontrada.")
        return self.notes[key]

    def _read(self, key: str, **_: Any) -> tuple[int, dict[str, Any]]:
        note = self._known(key)
        return 200, self._stamped({"chaveAcesso": key, "nfseXmlGZipB64": packed(note)})

    def _register(self, key: str, *, body: Any, cnpj: str) -> tuple[int, dict[str, Any]]:
        self._known(key)
        xml = _unpacked(body, "pedidoRegistroEventoXmlGZipB64")
        root = _checked(xml, "pedRegEvento", "E1235", "Falha no esquema XML do DF-e.")
        info = root[0]
        if _text(info, "chNFSe") != key or info.get("Id") != f"PRE{key}101101":
            raise _Failure(400, "E0800", "O identificador do pedido difere dos dados informados.")
        if _text(info, "CNPJAutor") != key[9:23] or key[9:17] != cnpj[:8]:
            raise _Failure(400, "E0812", "O CNPJ do autor não é o do emitente da NFS-e.")
        if datetime.fromisoformat(_text(info, "dhEvento")) > datetime.now(timezone.utc):
            raise _Failure(400, "E1843", "A data do evento é posterior à do recebimento.")
        if any(ended == key for ended, _ in self.events):
            raise _Failure(400, "E0840", "Já existe um evento de cancelamento vinculado à NFS-e.")
        self.events[key, "101101"] = self._event(key, "101101", root)
        return 201, self._stamped({"eventoXmlGZipB64": packed(self.events[key, "101101"])})

    def _read_event(self, key: str, kind: str, sequence: str, **_: Any):
        self._known(key)
        if int(sequence) != 1 or (key, kind) not in self.events:
            raise _Failure(404, "E2221", "Nenhum evento encontrado para a NFS-e.")
        # Not what its Swagger says (`eventoXmlGZipB64`): a list, and in base64 twice.
        twice = base64.b64encode(packed(self.events[key, kind]).encode()).decode()
        event = {"chaveAcesso": key, "tipoEvento": int(kind), "numeroPedidoRegistroEvento": 1,
                 "dataHoraRecebimento": _now()[:19], "arquivoXml": twice}  # fmt: skip
        return 200, self._stamped({"eventos": [event]})

    def _agreement(self, city: str, **_: Any) -> tuple[int, dict[str, Any]]:
        if city not in self.cities:
            return 404, {"mensagem": "Município sem convênio.", "parametrosConvenio": None}
        return 200, {"mensagem": "", "parametrosConvenio": self.cities[city]}

    def _rate(self, city: str, service: str, _when: str, **_: Any) -> tuple[int, dict[str, Any]]:
        if (city, service) not in self.rates:
            return 404, {"mensagem": "Alíquota não encontrada.", "aliquotas": None}
        return 200, {"mensagem": "", "aliquotas": {service: self.rates[city, service]}}

    def _event(self, key: str, kind: str, request: etree._Element | None) -> bytes:
        root = _root("evento")
        info = add(root, "infEvento")
        info.set("Id", f"EVT{key}{kind}001")
        for name, value in (
            ("verAplic", "SIMULATOR"), ("ambGer", "2"), ("nSeqEvento", "001"),
            ("dhProc", _now()), ("nDFSe", str(len(self.notes) + len(self.events) + 1)),
        ):  # fmt: skip
            add(info, name, value)
        if request is not None:
            info.append(request)
        event = sign(root, _seal())
        if request is not None:
            check_schema(event, "evento")
        return event


def packed(document: bytes) -> str:
    return base64.b64encode(gzip.compress(document)).decode()


def _now() -> str:
    return datetime.now(_BRASILIA).isoformat(timespec="seconds")


def _root(name: str) -> etree._Element:
    nsmap: Any = {None: NAMESPACE}
    return etree.Element(f"{{{NAMESPACE}}}{name}", nsmap=nsmap, versao=VERSION)


def _text(info: etree._Element, path: str) -> str:
    return info.findtext(f"n:{path}", "", _NS)


def _unpacked(body: Any, name: str) -> bytes:
    try:
        return gzip.decompress(base64.b64decode(body[name], validate=True))
    except (KeyError, TypeError, ValueError, OSError):
        raise _Failure(400, "E1226", "O conteúdo não está compactado no padrão GZip.") from None


def _checked(xml: bytes, schema: str, code: str, message: str) -> etree._Element:
    """On the schema and signed by whoever it says signed it."""
    try:
        check_schema(xml, schema)
    except (SchemaError, etree.XMLSyntaxError):
        raise _Failure(400, code, message) from None
    root = etree.fromstring(xml, parser())
    held = root.findtext(f"{_SIGNATURE}//{{*}}X509Certificate")
    try:
        leaf = x509.load_der_x509_certificate(base64.b64decode(held or ""))
        leaf.verify_directly_issued_by(fiscal_certificates.authority())
        XMLVerifier().verify(
            xml,
            x509_cert=leaf,
            id_attribute="Id",
            expect_config=SignatureConfiguration(location="./"),
        )
    except (InvalidDigest, InvalidSignature, ValueError, TypeError):
        raise _Failure(400, "E0714", "Arquivo enviado com erro na assinatura.") from None
    return root


def _seal() -> Certificate:
    key = fiscal_certificates.private_key()
    return Certificate(key, fiscal_certificates.server_certificate(), ())


def _access_key(city: str, cnpj: str, number: int, series: str) -> str:
    month = datetime.now(_BRASILIA).strftime("%y%m")
    return f"{city}22{cnpj}{number:013d}{month}{series.zfill(5)}{number % 10000:04d}0"


def _consumption_taxes(info: etree._Element, base: Decimal, net: Decimal, competence: str) -> None:
    """IBS and CBS as Sefin works them out, for a sale taxed in full.

    The rates are the ones of the joint notice of 2026-12-23. From 2027 they are
    added to vTotNF (E1555), even while nothing is due. What the customer
    withholds lowers what is left to pay, not the base.
    """
    from_2027 = competence >= "2027"
    state, city, federal = (
        (Decimal("0.05"), Decimal("0.05"), Decimal("10.40"))
        if from_2027
        else (Decimal("0.10"), Decimal("0.00"), Decimal("0.90"))
    )
    due = [(base * rate / 100).quantize(Decimal("0.01")) for rate in (state, city, federal)]
    group = add(info, "IBSCBS")
    add(group, "cLocalidadeIncid", "3550308")
    add(group, "xLocalidadeIncid", "São Paulo")
    values = add(group, "valores")
    add(values, "vBC", f"{base:.2f}")
    for level, of, rate in (
        ("uf", "IBSUF", state),
        ("mun", "IBSMun", city),
        ("fed", "CBS", federal),
    ):
        rates = add(values, level)
        add(rates, f"p{of}", f"{rate:.2f}")
        add(rates, f"pAliqEfet{of.removeprefix('IBS')}", f"{rate:.2f}")
    totals = add(group, "totCIBS")
    add(totals, "vTotNF", f"{net + sum(due) if from_2027 else net:.2f}")
    ibs = add(totals, "gIBS")
    add(ibs, "vIBSTot", f"{due[0] + due[1]:.2f}")
    add(add(ibs, "gIBSUFTot"), "vIBSUF", f"{due[0]:.2f}")
    add(add(ibs, "gIBSMunTot"), "vIBSMun", f"{due[1]:.2f}")
    add(add(totals, "gCBS"), "vCBS", f"{due[2]:.2f}")


def _note(key: str, number: int, dps: etree._Element) -> bytes:
    declared = dps[0]
    price = _text(declared, "valores/n:vServPrest/n:vServ")
    root = _root("NFSe")
    info = add(root, "infNFSe")
    info.set("Id", f"NFS{key}")
    for name, value in (
        ("xLocEmi", "São Paulo"), ("xLocPrestacao", "São Paulo"), ("nNFSe", str(number)),
        ("xTribNac", "Suporte técnico em informática"), ("verAplic", "SIMULATOR"),
        ("ambGer", "2"), ("tpEmis", "1"), ("cStat", "100"), ("dhProc", _now()),
        ("nDFSe", str(number)),
    ):  # fmt: skip
        add(info, name, value)
    company = add(info, "emit")
    add(company, "CNPJ", _text(declared, "prest/n:CNPJ"))
    add(company, "xNome", "STUDIO AURORA LTDA")
    address = add(company, "enderNac")
    for name, value in (
        ("xLgr", "Rua Augusta"), ("nro", "100"), ("xBairro", "Consolação"),
        ("cMun", _text(declared, "cLocEmi")), ("UF", "SP"), ("CEP", "01304000"),
    ):  # fmt: skip
        add(address, name, value)
    values = add(info, "valores")
    net = Decimal(price)
    if off := declared.findtext("n:valores/n:vDescCondIncond/n:vDescIncond", None, _NS):
        net -= Decimal(off)
    taxes = declared.find("n:valores/n:trib", _NS)
    assert taxes is not None
    withheld = [
        Decimal(taxes.findtext(f"n:tribFed/n:{name}", None, _NS) or 0)
        for name in ("vRetCP", "vRetIRRF", "vRetCSLL")
    ]
    if taxes.findtext("n:tribMun/n:tpRetISSQN", None, _NS) == "2":
        # The city's rate, when the note doesn't give one.
        rate = Decimal(taxes.findtext("n:tribMun/n:pAliq", None, _NS) or 5)
        withheld.append((net * rate / 100).quantize(Decimal("0.01")))
    if kept := sum(withheld):
        add(values, "vTotalRet", f"{kept:.2f}")
    base, net = net, net - kept
    add(values, "vLiq", f"{net:.2f}")
    if declared.find("n:IBSCBS", _NS) is not None:
        _consumption_taxes(info, base, net, _text(declared, "dCompet"))
    info.append(dps)
    note = sign(root, _seal())
    check_schema(note, "NFSe")
    return note


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that gives up, or whose certificate isn't taken, is expected."""

    def shutdown_request(self, request: Any) -> None:
        """Lets the client read why. In TLS 1.3 it has already sent its request by
        the time its certificate is turned down, and closing on what wasn't read
        resets the connection.
        """
        try:
            request.settimeout(1)
            request.shutdown(socket.SHUT_WR)
            while request.recv(65536):
                pass
        except OSError:
            pass
        self.close_request(request)


def _handler_for(simulator: Simulator) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        connection: ssl.SSLSocket

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def _handle(self) -> None:
            content = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            call = Call(self.command, self.path, json.loads(content) if content else None)
            simulator.calls.append(call)
            leaf = x509.load_der_x509_certificate(self.connection.getpeercert(True) or b"")
            cnpj = other_name(leaf, CNPJ_OID) or ""
            fault = simulator.fault_for(self.command, self.path)
            if fault is None or fault.done:
                try:
                    status, body = simulator.answer(call, cnpj)
                except LookupError:
                    return self._send(404, b"<html>Not Found</html>", "text/html")
                if fault is None:
                    return self._send(status, json.dumps(body).encode(), "application/json")
            time.sleep(fault.wait)
            if fault.status is None:
                self.close_connection = True
                self.connection.close()
                return None
            return self._send(fault.status, fault.body, fault.content_type)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler
