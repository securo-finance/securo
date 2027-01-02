import csv
import hashlib
import io
import posixpath
import re
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass
import zipfile
from collections.abc import Awaitable, Callable, Collection
from typing import Optional
import warnings
import xml.etree.ElementTree as ET
from xml.parsers import expat
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from bs4 import XMLParsedAsHTMLWarning
from ofxparse import OfxParser
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.money import as_stored_amount, bounded_conversion
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.rule import Rule
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction, statement_rows_of, with_statement_row
from app.models.user import User
from pydantic import ValidationError

from app.schemas.transaction import FailedRow, ImportCategoryLine, TransactionImport
from app.schemas.transaction_category_line import (
    TransactionCategoryLineInput,
    TransactionCategoryLinesInput,
)
from app.services import (
    asset_income_service,
    category_line_service,
    reconciliation_service,
    recurring_detection_service,
    recurring_match_service,
)
from app.services.connection_service import LOCAL_IMPORT_SOURCES
from app.services.credit_card_service import apply_effective_date
from app.services.category_service import get_assignable_category_ids
from app.services.rule_engine import apply_rule_actions, evaluate_conditions, merge_notes
from app.services.rule_service import (
    apply_rules_to_transaction,
    carry_deferred_actions,
    load_workspace_rules,
    preview_rules_for_transaction,
    settle_rows_by_rule,
)
from app.services.fx_rate_service import stamp_account_amount, stamp_primary_amount
from app.services.payee_service import get_or_create_payee
from app.services.transaction_match_service import find_unique_transaction_match
from app.services.transfer_detection_service import detect_transfer_pairs


# Descriptions used by some Brazilian banks (e.g. Banco do Brasil) for
# balance-summary rows that arrive as <STMTTRN> blocks but are not real
# transactions. Matched case-insensitively against MEMO/NAME.
_OFX_BALANCE_ROW_DESCRIPTIONS = (
    "saldo anterior",
    "saldo do dia",
    "saldo final",
    "s a l d o",
)


def _drop_nul(text: str) -> str:
    """Remove U+0000 from a statement's text.

    A stray NUL byte in a bank export is noise, never data, and Postgres
    refuses it in text: left in, the preview showed it and the import of the
    whole file was refused (#1135).
    """
    return text.replace("\x00", "")


def _decode_ofx_bytes(content: bytes) -> tuple[str, str]:
    """Decode OFX content to text, trying UTF-8 then falling back to Latin-1.

    Returns (text, encoding) so callers can re-encode consistently later.
    """
    try:
        text, encoding = content.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, encoding = content.decode("latin-1"), "latin-1"
    return _drop_nul(text), encoding


def _patch_empty_fitids(text: str) -> str:
    """Synthesize a FITID for STMTTRN blocks that have an empty/missing one.

    Banco do Brasil (and a few other Brazilian banks) emit balance-summary
    rows as <STMTTRN> blocks with empty <FITID> tags, which makes ofxparse
    abort the entire import with "Empty FIT id (a required field)". We patch
    each affected block with a deterministic synthetic FITID so parsing
    succeeds; balance rows are filtered out later by description.
    """
    def _replace(match: re.Match) -> str:
        block = match.group(0)
        fitid_match = re.search(r"<FITID>([^<\r\n]*)", block, re.IGNORECASE)
        has_value = fitid_match and fitid_match.group(1).strip()
        if has_value:
            return block

        seed = hashlib.sha1(block.encode("utf-8", errors="replace")).hexdigest()[:16].upper()
        synthetic = f"SYNTH-{seed}"
        if fitid_match:
            return block[: fitid_match.start(1)] + synthetic + block[fitid_match.end(1):]
        # No FITID tag at all — inject one right after the opening <STMTTRN>
        return re.sub(
            r"(<STMTTRN>)",
            rf"\1\n<FITID>{synthetic}",
            block,
            count=1,
            flags=re.IGNORECASE,
        )

    return re.sub(
        r"<STMTTRN>.*?</STMTTRN>",
        _replace,
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )


_OFX_SGML_ENCODING_RE = re.compile(
    r"(^|\r?\n)\s*ENCODING\s*:\s*([^\r\n]*)", re.IGNORECASE
)

_OFX_SGML_CHARSET_RE = re.compile(
    r"(^|\r?\n)\s*CHARSET\s*:\s*([^\r\n]*)", re.IGNORECASE
)

# Values of ENCODING that ofxparse 0.21 handles without crashing.
_OFX_USASCII_VARIANTS = frozenset({
    "USASCII", "ISO88591", "ISO8859-1", "ISO885915", "ISO8859-15",
    "CP1252", "WINDOWS-1252", "WINDOWS1252",
})
_OFX_UTF8_VARIANTS = frozenset({
    "UNICODE", "UTF8", "UTF-8",
})


def _normalize_ofx_encoding(text: str, encoding: str) -> str:
    """Fix SGML headers with ENCODING values that crash ofxparse.

    ofxparse 0.21 only handles USASCII, UNICODE and UTF-8. Any other value
    (e.g. ISO-8859-1, WINDOWS-1252, or a misspelling) leaves its local
    ``encoding`` variable unbound, raising ``UnboundLocalError`` inside
    ``handle_encoding()``.

    This function normalises **only the preamble** (everything before the
    first ``<``) so transaction memo content is never modified. Latin-1
    decoded files get ``ENCODING:USASCII``; the ``CHARSET`` distinguishes
    the two byte layouts Python's ``latin-1`` codec can represent, so
    ofxparse decodes the same bytes the same way the source declared:
    ``CHARSET:1252`` when the file declared WINDOWS-1252/CP1252 (whose
    0x80-0x9F range holds real typographic characters — em dash, curly
    quotes — that ISO-8859-1 leaves as undefined control codes), and
    ``CHARSET:8859-1`` otherwise. UTF-8 files get ``ENCODING:UTF-8`` with
    ``CHARSET:NONE``.
    """
    preamble, first_tag, body = text.lstrip("\ufeff \t\r\n").partition("<")
    if not first_tag or not preamble.strip():
        return text

    raw_match = _OFX_SGML_ENCODING_RE.search(preamble)
    if not raw_match:
        return text

    raw_value = raw_match.group(2).strip()

    # Only the three exact values that ofxparse 0.21 handles are left alone.
    # It strips the value and compares it as is, case and hyphen included, so
    # "UTF - 8", "UTF8" and "utf-8" crash it like any other unknown value.
    # Everything else — including valid IANA names like ISO-8859-1 — must be
    # rewritten so ofxparse doesn't crash on the UnboundLocalError.
    if raw_value in ("USASCII", "UNICODE", "UTF-8"):
        return text

    raw_value = raw_value.upper().replace("-", "").replace(" ", "")

    # Unknown or unsupported encoding — rewrite to match the actual byte
    # encoding so ofxparse decodes consistently.
    if encoding == "latin-1":
        new_encoding = "USASCII"
        new_charset = "1252" if raw_value in ("CP1252", "WINDOWS1252") else "8859-1"
    else:
        new_encoding = "UTF-8"
        new_charset = "NONE"

    new_preamble = _OFX_SGML_ENCODING_RE.sub(
        lambda m: f"{m.group(1)}ENCODING:{new_encoding}", preamble, count=1,
    )
    new_preamble = _OFX_SGML_CHARSET_RE.sub(
        lambda m: f"{m.group(1)}CHARSET:{new_charset}", new_preamble, count=1,
    )
    return new_preamble + first_tag + body


def _ensure_ofx_sgml_header(text: str, encoding: str) -> str:
    """Prepend a legacy OFX 1.x SGML header for OFX 2.x files that omit it.

    OFX 2.x is plain XML that goes straight into its first tag, with no
    colon-delimited SGML header block (e.g. Erste Bank's "MS Money Sunset
    Deluxe" export). ofxparse only looks for encoding hints in the bytes
    preceding the file's first "<"; when that's empty it silently assumes
    ASCII and crashes on any non-ASCII byte. Prepending a synthetic SGML
    header routes the file through ofxparse's existing, correctly-working
    SGML decode path instead of its broken auto-detection (see
    https://github.com/jseutter/ofxparse/issues/133).

    The trigger is therefore "nothing precedes the first tag", not "starts
    with <?xml": the XML declaration is optional in XML 1.0, so an OFX 2.x
    file may open with just its <?OFX ... ?> instruction, or with <OFX>
    itself, and those hit the same ofxparse bug. Anything else already has a
    legacy header, and a file with no tag at all is left for ofxparse to
    reject on its own terms.

    `encoding` must match whatever the caller will re-encode `text` with,
    so the declared header and the actual bytes stay consistent.
    """
    preamble, first_tag, _ = text.lstrip("\ufeff \t\r\n").partition("<")
    if not first_tag:
        return text
    if preamble.strip():
        # File already has a header — normalise the ENCODING value so
        # ofxparse doesn't crash on values it doesn't handle (e.g.
        # ISO-8859-1, WINDOWS-1252). Only the preamble is touched;
        # transaction body content is preserved verbatim.
        return _normalize_ofx_encoding(text, encoding)
    if encoding == "latin-1":
        enc_lines = "ENCODING:USASCII\r\nCHARSET:8859-1\r\n"
    else:
        enc_lines = "ENCODING:UTF-8\r\nCHARSET:NONE\r\n"
    header = (
        f"OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
        f"{enc_lines}COMPRESSION:NONE\r\nOLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
    )
    return header + text


# ofxparse converts a date with a "[+1:CET]" suffix to UTC, so a midnight
# booking in Europe or Asia lands on the previous day. The bank's day is the
# one printed, so drop the offset from transaction dates.
_OFX_TXN_DATE_OFFSET = re.compile(
    r"(<(?:DTPOSTED|DTUSER)\s*>\s*(?:<!\[CDATA\[)?\s*[0-9.]+)\s*\[[^\]<]*\]",
    re.IGNORECASE,
)


def _preprocess_ofx(content: bytes) -> bytes:
    """Apply text-level fixups ofxparse needs before it can parse the file."""
    text, encoding = _decode_ofx_bytes(content)
    text = _patch_empty_fitids(text)
    text = _OFX_TXN_DATE_OFFSET.sub(r"\1", text)
    text = _ensure_ofx_sgml_header(text, encoding)
    return text.encode(encoding, errors="replace")


def _is_balance_summary_row(description: str | None) -> bool:
    if not description:
        return False
    normalized = description.strip().lower()
    return any(normalized.startswith(prefix) for prefix in _OFX_BALANCE_ROW_DESCRIPTIONS)


_DOCUMENT_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif")


def is_document_file(filename: str, content: bytes) -> bool:
    """A PDF or an image: something to read with a model, not to parse."""
    if (filename or "").lower().endswith(_DOCUMENT_EXTENSIONS):
        return True
    head = content[:16]
    return (
        head.startswith(b"%PDF")
        or head.startswith(b"\x89PNG")
        or head.startswith(b"\xff\xd8\xff")
        or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
    )


#: How a Brazilian statement memo names a transfer before its counterparty
#: ("Transferência recebida pelo Pix - <name> - <document> - <bank>"), folded.
_MEMO_TRANSFER_KINDS = frozenset(
    {
        "transferencia recebida",
        "transferencia enviada",
        "transferencia recebida pelo pix",
        "transferencia enviada pelo pix",
    }
)
#: A CPF, masked or not ("•••.444.777-••", "***.444.777-**", "111.444.777-35"),
#: or a CNPJ ("11.222.333/0001-81"), in ASCII digits.
_MEMO_DOCUMENT = re.compile(
    r"^(?:[0-9•*xX]{3}\.[0-9]{3}\.[0-9]{3}-[0-9•*xX]{2}"
    r"|[0-9]{2}\.[0-9]{3}\.[0-9]{3}/[0-9]{4}-[0-9]{2})$"
)


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return " ".join(
        "".join(c for c in decomposed if not unicodedata.combining(c)).casefold().split()
    )


def _memo_counterparty(memo: str | None) -> Optional[str]:
    """The counterparty a transfer memo names, or None.

    Nubank, and banks with its layout, send no <NAME> on a Pix and write
    "<kind> - <name> - <document> - <bank, branch and account>" in the memo.
    Only that exact shape is read: a known transfer kind first, a CPF or CNPJ
    third and the bank after it, so a name is never guessed out of free text.
    """
    if not memo:
        return None
    parts = [part.strip() for part in memo.split(" - ")]
    if len(parts) < 4 or not parts[3] or _fold(parts[0]) not in _MEMO_TRANSFER_KINDS:
        return None
    name, document = parts[1], parts[2]
    if not name or _MEMO_DOCUMENT.match(name) or not _MEMO_DOCUMENT.match(document):
        return None
    return name


def parse_ofx(content: bytes) -> list[TransactionImport]:
    """Parse OFX file content and return transactions."""
    content = _preprocess_ofx(content)
    # ofxparse 0.21 intentionally parses normalized SGML/XML with html.parser
    # and still calls BeautifulSoup's findAll alias. Keep this compatibility
    # boundary local; remove it when ofxparse adopts the supported soup API.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=(
                r"^Call to deprecated method findAll\. \(Replaced by find_all\) "
                r"-- Deprecated since version 4\.0\.0\.$"
            ),
            category=DeprecationWarning,
            module=r"^ofxparse\.ofxparse$",
        )
        warnings.filterwarnings(
            "ignore",
            category=XMLParsedAsHTMLWarning,
            module=r"^ofxparse\.ofxparse$",
        )
        ofx = OfxParser.parse(io.BytesIO(content))
    transactions = []

    for account in ofx.accounts:
        for txn in account.statement.transactions:
            # Without a <NAME>, a transfer memo may still name the counterparty;
            # as the payee it lets a synced copy of the row be recognised.
            raw_payee = getattr(txn, 'payee', None) or _memo_counterparty(txn.memo)
            description = txn.memo or txn.payee or "Unknown"
            if _is_balance_summary_row(description):
                continue
            external_id = getattr(txn, 'id', None)
            # Synthetic IDs are added only to make ofxparse happy; do not
            # persist them as external_id since they are not stable bank
            # identifiers.
            if external_id and external_id.startswith("SYNTH-"):
                external_id = None
            transactions.append(TransactionImport(
                description=description,
                amount=abs(Decimal(str(txn.amount))),
                date=txn.date.date() if hasattr(txn.date, 'date') else txn.date,
                type="credit" if txn.amount > 0 else "debit",
                external_id=external_id,
                payee_raw=raw_payee,
            ))

    return transactions


# QIF "D" lines carry no format metadata; US-first order is the historical
# default. The Quicken apostrophe variants are always month-first.
_QIF_FALLBACK_DATE_FORMATS = [
    '%m/%d/%Y', '%d/%m/%Y', '%Y-%m-%d',
    "%m/%d'%Y", "%m/%d'%y",
    '%m/%d/%y', '%d/%m/%y',
    '%b %d, %Y', '%B %d, %Y', '%b %d, %y', '%b %d %Y',
]
# Quicken pads a one-digit year with a space: 3/ 1' 8 is 2008-03-01
_QIF_SPACE_PADDED_YEAR = re.compile(r"'\s+(\d)$")


def _slash_date_order(raw_dates) -> tuple[bool, bool]:
    """Return (saw_day_first, saw_month_first) for the slash dates in a file.

    A component > 12 can only be a day, so one such date shows the order of
    every ambiguous date in the same file.
    """
    saw_day_first = saw_month_first = False
    for value in raw_dates:
        match = re.match(r"^(\d{1,2})/(\d{1,2})/\d{2,4}(?:[ T]|$)", value.strip())
        if not match:
            continue
        first, second = int(match.group(1)), int(match.group(2))
        if first > 12 >= second:
            saw_day_first = True
        if second > 12 >= first:
            saw_month_first = True
    return saw_day_first, saw_month_first


def _qif_date_formats(date_format: str | None, raw_dates: list[str]) -> list[str]:
    """Decide the strptime formats for a QIF file's dates, once per file.

    An explicit user choice is strict (like parse_csv): only that format and
    its 2-digit-year variant are accepted. Otherwise the order is inferred
    from the whole file — a first component > 12 can only be a day, so the
    file is DD/MM; per-line first-match parsing would silently mix MM/DD and
    DD/MM within a single import for the ambiguous days 1-12.
    """
    if date_format and date_format in DATE_FORMAT_MAP:
        fmt = DATE_FORMAT_MAP[date_format]
        return [fmt, fmt.replace('%Y', '%y')]

    saw_day_first, saw_month_first = _slash_date_order(raw_dates)

    if saw_day_first and not saw_month_first:
        return ['%d/%m/%Y', '%d/%m/%y'] + _QIF_FALLBACK_DATE_FORMATS
    return list(_QIF_FALLBACK_DATE_FORMATS)


# QIF sections whose blocks describe something other than a transaction:
# account headers, category and class lists, memorized entries, securities
# and prices. Their fields reuse transaction tags ("TBank" is an account
# type, not an amount), so reading them as records would report errors for
# rows that were never meant to be imported.
_QIF_NON_TRANSACTION_HEADERS = (
    '!account', '!type:cat', '!type:class', '!type:memorized',
    '!type:security', '!type:prices', '!type:template',
)


def _qif_records(text: str) -> list[tuple[int, list[str]]]:
    """Split QIF text into transaction records, line by line.

    Each record is (1-based line of its first field, its stripped field
    lines). A record ends at a line that starts with "^"; a "^" inside a
    payee or memo is part of that field, not a separator. Header lines
    ("!Type:Bank", "!Option:AutoSwitch") are not fields, and blocks under a
    non-transaction header are left out.
    """
    records: list[tuple[int, list[str]]] = []
    current: list[str] = []
    start = 0
    skip = False

    def close() -> None:
        if current and not skip:
            records.append((start, list(current)))
        current.clear()

    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith('^'):
            close()
            continue
        if line.startswith('!'):
            lower = line.lower()
            if lower.startswith(('!option', '!clear')):
                continue
            close()
            skip = lower.startswith(_QIF_NON_TRANSACTION_HEADERS)
            continue
        if not current:
            start = number
        current.append(line)
    close()
    return records


# A comma-grouped QIF amount: "-1,250", "1,250,000".
_QIF_GROUPED_COMMA = re.compile(r'^[+-]?\d{1,3}(,\d{3})+$')


def _qif_amount(raw: str) -> str:
    """A QIF amount in the separator convention its own value shows.

    QIF has no column types, so a comma is a thousands separator when the
    value is grouped ("-1,250", "-1,250,000") and the decimal separator
    otherwise ("25,50"). With both separators the last one is the decimal,
    which normalize_amount already reads. The minus may arrive as an en dash
    (0x96) from a Windows tool, so it is folded to ASCII before the shape
    is checked.
    """
    value = raw.strip().translate(_UNICODE_MINUS)
    if ',' in value and '.' not in value:
        if _QIF_GROUPED_COMMA.match(value):
            value = value.replace(',', '')
        else:
            value = value.replace(',', '.')
    return normalize_amount(value)


def parse_qif(content: bytes, date_format: str | None = None) -> tuple[list[TransactionImport], list[FailedRow]]:
    """Parse QIF file content and return transactions.

    date_format: optional explicit format (see DATE_FORMAT_MAP keys); when
    omitted, the day/month order is inferred from the whole file.

    Malformed records (missing/unreadable date or amount, or amount fields
    that disagree) are not guessed at: they come back in the second element
    so the preview can show them per line, like the CSV path does.
    """
    text = _decode_text(content)
    transactions = []
    failed_rows = []

    records = _qif_records(text)
    raw_dates = [
        line[1:].strip()
        for _, lines in records
        for line in lines
        if line.startswith('D')
    ]
    date_formats = _qif_date_formats(date_format, raw_dates)

    for record_line, lines in records:
        txn_date = None
        date_raw = None
        amount_raws: list[str] = []
        amounts: list[Decimal] = []
        payee = None
        memo = None

        for line in lines:
            tag, value = line[0], line[1:]
            if tag == 'D':
                date_raw = value.strip()
                date_value = _QIF_SPACE_PADDED_YEAR.sub(r"'0\1", date_raw)
                for fmt in date_formats:
                    try:
                        txn_date = datetime.strptime(date_value, fmt).date()
                        break
                    except ValueError:
                        continue
            elif tag == 'T' or tag == 'U':
                raw = value.strip()
                amount_raws.append(raw)
                try:
                    amounts.append(Decimal(normalize_amount(_qif_amount(raw))))
                except Exception:
                    pass
            elif tag == 'P':
                payee = value.strip()
            elif tag == 'M':
                memo = value.strip()

        # A block with neither an amount field nor a parseable date is not
        # a record (e.g. a "Date:January 2026" preamble line, whose tag is
        # 'D' but whose value is not a date).
        if not amount_raws and txn_date is None:
            continue

        description = payee or memo or ""

        if txn_date is None:
            failed_rows.append(FailedRow(line_number=record_line, description=description, raw_value=date_raw or "", error_reason="invalid_date"))
            continue
        if not amount_raws:
            failed_rows.append(FailedRow(line_number=record_line, description=description, raw_value="", error_reason="no_amount"))
            continue
        if not amounts:
            failed_rows.append(FailedRow(line_number=record_line, description=description, raw_value=amount_raws[-1], error_reason="invalid_amount"))
            continue
        if len(set(amounts)) > 1:
            # Two amount fields that disagree: "the last one that parsed"
            # used to win, which may not be the real value of the record.
            failed_rows.append(FailedRow(line_number=record_line, description=description, raw_value=", ".join(amount_raws), error_reason="conflicting_amount"))
            continue

        amount = amounts[-1]
        transactions.append(TransactionImport(
            description=payee or memo or "Unknown",
            amount=abs(amount),
            date=txn_date,
            type="credit" if amount > 0 else "debit",
            payee_raw=payee,
        ))

    return transactions, failed_rows


def _camt_entry_lines(content: bytes) -> list[int]:
    """1-based source line of every <Ntry> start tag, in document order."""
    lines: list[int] = []
    parser = expat.ParserCreate()

    def start(name: str, _attrs: dict) -> None:
        if name.rsplit(':', 1)[-1] == 'Ntry':
            lines.append(parser.CurrentLineNumber)

    parser.StartElementHandler = start
    try:
        parser.Parse(content, True)
    except expat.ExpatError:
        return []
    return lines


def parse_camt(content: bytes) -> tuple[list[TransactionImport], list[FailedRow]]:
    """Parse CAMT.052/CAMT.053 (ISO 20022) XML file content.

    Returns the parsed transactions plus the entries that had to be
    dropped, each with a reason, so the preview can show them per record
    instead of the file coming back short with no explanation.
    """
    root = ET.fromstring(content)

    # Detect namespace dynamically
    ns_match = re.match(r'\{(.+?)\}', root.tag)
    ns = ns_match.group(1) if ns_match else ''
    nsmap = {'ns': ns} if ns else {}

    def find(element, path):
        """Find element with or without namespace."""
        if nsmap:
            parts = path.split('/')
            ns_path = '/'.join(f'ns:{p}' for p in parts)
            return element.find(ns_path, nsmap)
        return element.find(path)

    def findall(element, path):
        if nsmap:
            parts = path.split('/')
            ns_path = '/'.join(f'ns:{p}' for p in parts)
            return element.findall(ns_path, nsmap)
        return element.findall(path)

    def find_text(element, path):
        el = find(element, path)
        return el.text if el is not None else None

    # Failed rows are labelled "Line" in the preview, so an entry is reported
    # by the line of its opening <Ntry> tag. Only when the raw scan and the
    # parsed tree disagree on the entry count (which should not happen) does
    # it fall back to the entry's position in the file.
    entry_lines = _camt_entry_lines(content)
    entry_total = sum(1 for el in root.iter() if el.tag.rsplit('}', 1)[-1] == 'Ntry')

    def line_of(n: int) -> int:
        if len(entry_lines) == entry_total:
            return entry_lines[n - 1]
        return n

    failed_rows = []
    entry_no = 0
    transactions = []

    # Navigate: Document > BkToCstmrStmt > Stmt > Ntry (CAMT.053, end-of-day statement)
    # Fallback: Document > BkToCstmrAcctRpt > Rpt > Ntry (CAMT.052, intraday report —
    # same Ntry sub-schema, different root/container element). Several European banks,
    # including German Volksbanken/Raiffeisenbanken, only offer CAMT.052 exports.
    stmts = findall(root, 'BkToCstmrStmt/Stmt') or findall(root, 'BkToCstmrAcctRpt/Rpt')
    for stmt in stmts:
        for ntry in findall(stmt, 'Ntry'):
            entry_no += 1

            # Description up front so a dropped entry can carry it in its
            # failure report.
            # The counterparty is the debtor of money coming in and the
            # creditor of money going out; the other one is the account holder.
            # A reversal keeps the parties of the payment it undoes. From
            # version 08 on, the name sits inside a <Pty> wrapper.
            money_in = (find_text(ntry, 'CdtDbtInd') or '').strip().upper() == 'CRDT'
            reversal = (find_text(ntry, 'RvslInd') or '').strip().lower() in ('true', '1')
            party = 'Dbtr' if money_in != reversal else 'Cdtr'
            party_path = f'NtryDtls/TxDtls/RltdPties/{party}'
            description = (
                find_text(ntry, 'NtryDtls/TxDtls/RmtInf/Ustrd')
                or find_text(ntry, f'{party_path}/Pty/Nm')
                or find_text(ntry, f'{party_path}/Nm')
                or find_text(ntry, 'AddtlNtryInf')
                or "Unknown"
            )
            # The name entries got before the direction was looked at, which
            # the account may already hold.
            previous_description = (
                find_text(ntry, 'NtryDtls/TxDtls/RmtInf/Ustrd')
                or find_text(ntry, 'NtryDtls/TxDtls/RltdPties/Cdtr/Nm')
                or find_text(ntry, 'NtryDtls/TxDtls/RltdPties/Dbtr/Nm')
                or find_text(ntry, 'AddtlNtryInf')
                or "Unknown"
            )

            # Entry status: BOOK (final) vs. PDNG/INFO (pending/informational).
            # CAMT.052 intraday reports commonly include PDNG entries for
            # transactions that haven't settled yet; the same transaction is
            # reported again as BOOK once it settles. Skip anything that
            # isn't BOOK to avoid importing it twice. Status is either a
            # plain code (<Sts>BOOK</Sts>) or wrapped (<Sts><Cd>BOOK</Cd></Sts>)
            # depending on the schema version. Check the wrapped form first:
            # in pretty-printed XML the <Sts> element's own text is the
            # whitespace before <Cd>, which would otherwise mask the real code.
            status = find_text(ntry, 'Sts/Cd') or find_text(ntry, 'Sts')
            if status and status.strip().upper() != 'BOOK':
                continue

            # Amount
            amt_el = find(ntry, 'Amt')
            if amt_el is None:
                failed_rows.append(FailedRow(line_number=line_of(entry_no), description=description, raw_value="", error_reason="no_amount"))
                continue
            try:
                amount = Decimal(amt_el.text)
            except Exception:
                failed_rows.append(FailedRow(line_number=line_of(entry_no), description=description, raw_value=(amt_el.text or '').strip(), error_reason="invalid_amount"))
                continue

            # Credit/Debit indicator
            cdt_dbt = (find_text(ntry, 'CdtDbtInd') or '').strip().upper()
            # Anything that is neither CRDT nor DBIT is not a direction:
            # importing it as a debit would flip the amount's sign, so skip
            # the entry like the other malformed ones above.
            if cdt_dbt not in ('CRDT', 'DBIT'):
                failed_rows.append(FailedRow(line_number=line_of(entry_no), description=description, raw_value=cdt_dbt, error_reason="invalid_direction"))
                continue
            txn_type = "credit" if cdt_dbt == "CRDT" else "debit"

            # Date: try BookgDt/Dt then ValDt/Dt
            date_str = find_text(ntry, 'BookgDt/Dt') or find_text(ntry, 'ValDt/Dt')
            if not date_str:
                failed_rows.append(FailedRow(line_number=line_of(entry_no), description=description, raw_value="", error_reason="invalid_date"))
                continue
            try:
                txn_date = datetime.strptime(date_str.strip(), '%Y-%m-%d').date()
            except ValueError:
                failed_rows.append(FailedRow(line_number=line_of(entry_no), description=description, raw_value=date_str.strip(), error_reason="invalid_date"))
                continue

            # Extract currency from Ccy attribute on Amt element
            txn_currency = amt_el.get('Ccy') or None

            transactions.append(TransactionImport(
                description=description,
                amount=abs(amount),
                date=txn_date,
                type=txn_type,
                currency=txn_currency,
                previous_description=(
                    previous_description if previous_description != description else None
                ),
            ))

    return transactions, failed_rows


DATE_FORMAT_MAP = {
    'DD/MM/YYYY': '%d/%m/%Y',
    'DD/MM/YY': '%d/%m/%y',
    'MM/DD/YYYY': '%m/%d/%Y',
    'MM/DD/YY': '%m/%d/%y',
    'M/DD/YYYY': '%m/%d/%Y',
    'M/D/YYYY': '%m/%d/%Y',
    'M/DD/YY': '%m/%d/%y',
    'M/D/YY': '%m/%d/%y',
    'MMM DD, YYYY': '%b %d, %Y',
    'MMM D, YYYY': '%b %d, %Y',
    'MMMM DD, YYYY': '%B %d, %Y',
    'MMMM D, YYYY': '%B %d, %Y',
    'MMM DD, YY': '%b %d, %y',
    'YYYY-MM-DD': '%Y-%m-%d',
}

_TRAILING_TIME_RE = re.compile(
    r"[ T]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:\s*(?:AM|PM))?(?:\s*(?:[Zz]|UTC|GMT|[+-]\d{2}:?\d{2}))?$",
    re.IGNORECASE,
)


def _normalize_date_input(date_str: str) -> str:
    """Normalize whitespace, optional trailing time, and month abbrev punctuation."""
    s = re.sub(r"\s+", " ", date_str.strip())
    s = _TRAILING_TIME_RE.sub("", s).strip()
    # Normalize "Sep. 5, 2026" / "Sept 5, 2026" / "Sept. 5, 2026" -> "Sep 5, 2026"
    s = re.sub(r"^([A-Za-z]{3,4})\.\s+", r"\1 ", s)
    s = re.sub(r"^Sept\b", "Sep", s, flags=re.IGNORECASE)
    return s

# Securo fields a CSV column can be mapped to. Used to validate the
# user-supplied column_mapping and to drive the import-UI dropdowns.
CSV_MAPPABLE_FIELDS = (
    'date', 'description', 'amount', 'type',
    'category', 'currency', 'fx_rate', 'inflow', 'outflow',
    'payee', 'external_id', 'notes',
)


def _sniff_csv_dialect(text: str):
    """Detect the CSV dialect (delimiter/quoting), falling back to comma."""
    try:
        return csv.Sniffer().sniff(text[:4096], delimiters=',;\t|')
    except csv.Error:
        return csv.excel


def _decode_text(content: bytes) -> str:
    """UTF-8 (with or without BOM), else Windows-1252, else Latin-1.

    Excel's plain "CSV", broker exports and legacy QIF software are not UTF-8.
    0x80-0x9F are typographic characters (en dash, euro sign) in Windows-1252,
    as in _normalize_ofx_encoding; Latin-1 maps them to C1 controls, which the
    amount parser strips, so a minus sign would be lost. cp1252 leaves 0x81,
    0x8D, 0x8F, 0x90 and 0x9D undefined, so Latin-1 is the last resort.
    A NUL byte is dropped (see _drop_nul).
    """
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = content.decode('cp1252')
        except UnicodeDecodeError:
            text = content.decode('latin-1')
    return _drop_nul(text)


def _decode_csv(content: bytes) -> str:
    """A CSV upload: see _decode_text."""
    return _decode_text(content)


_XLSX_MAX_XML_BYTES = 50 * 1024 * 1024
_XLSX_MAX_COLUMNS = 16_384  # Excel's maximum column count (XFD)
_XLSX_MAX_CELLS = 5_000_000
# Built-in formats that show a date. 18-21 and 45-47 show only a time (h:mm,
# mm:ss, [h]:mm:ss), whose serial is a fraction of a day: read as a date it
# would land on 1899-12-30, so those cells stay plain values.
_XLSX_BUILTIN_DATE_IDS = set(range(14, 18)) | {22} | set(range(27, 37)) | set(range(50, 59))
_XLSX_BUILTIN_TIME_IDS = set(range(18, 22)) | set(range(45, 48))
_XLSX_QUOTED_OR_BRACKETED = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
_XLSX_CELL_REF = re.compile(r'^([A-Za-z]+)')
_XLSX_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_XLSX_DATE_FORMAT_TOKEN = re.compile(r'(?:yy|dd|mm|[ymd]\s*[/.\-]\s*[ymd])')
# Hours or seconds in the format text, once quoted text and brackets are gone.
_XLSX_TIME_TOKEN = re.compile(r'[hs]')
# Elapsed time ([h], [mm], [ss]) lives in brackets. It is turned into an "h"
# before the other brackets go, so the ":mm" after "[h]" still reads as
# minutes and "[mm]" never reads as a month.
_XLSX_ELAPSED_TIME_TOKEN = re.compile(r'\[(?:h+|m+|s+)\]', re.IGNORECASE)
# Excel refuses a number format longer than this; a longer code is no format
# Excel wrote, and the regexes below are not run on it.
_XLSX_MAX_FORMAT_CODE_LEN = 255
_XLSX_FRACTIONAL_SECONDS = re.compile(r's\.0+')
# "m" is minutes right after hours or right before seconds, a month anywhere else.
_XLSX_AM_PM = re.compile(r'am/pm|a/p')
_XLSX_MINUTES_AFTER_HOUR = re.compile(r'(h+[^a-z]*)m+')
_XLSX_MINUTES_BEFORE_SECONDS = re.compile(r'm+([^a-z]*s)')
# A serial this large is no time of day (27 years of elapsed hours); it stays as typed.
_XLSX_MAX_TIME_SERIAL = 10_000


def _xlsx_read_entry(zf: zipfile.ZipFile, name: str) -> bytes:
    """Read an entry from an XLSX zip archive with an uncompressed size cap."""
    info = zf.getinfo(name)
    if info.file_size > _XLSX_MAX_XML_BYTES:
        raise ValueError("XLSX entry exceeds maximum allowed size")
    with zf.open(info, "r") as fh:
        data = fh.read(_XLSX_MAX_XML_BYTES + 1)
    if len(data) > _XLSX_MAX_XML_BYTES:
        raise ValueError("XLSX entry exceeds maximum allowed size")
    return data


def _xlsx_col_index(ref: str) -> int:
    """Convert an Excel cell reference (e.g. 'C5') to a 0-based column index."""
    match = _XLSX_CELL_REF.match(ref)
    if not match:
        return 0
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord('A') + 1)
    return idx - 1


def _xlsx_format_kind(format_code: str) -> str | None:
    """"date", "time" (a time with no year or day: hh:mm, [h]:mm:ss) or None."""
    if len(format_code) > _XLSX_MAX_FORMAT_CODE_LEN:
        return None
    cleaned = _XLSX_QUOTED_OR_BRACKETED.sub("", _XLSX_ELAPSED_TIME_TOKEN.sub("h", format_code)).lower()
    cleaned_no_subsec = _XLSX_FRACTIONAL_SECONDS.sub("s", cleaned)
    if "0" in cleaned_no_subsec or "#" in cleaned_no_subsec:
        return None
    no_minutes = _XLSX_MINUTES_BEFORE_SECONDS.sub(
        r"\1", _XLSX_MINUTES_AFTER_HOUR.sub(r"\1", _XLSX_AM_PM.sub("", cleaned_no_subsec))
    )
    time_only = not re.search(r'[ymd]', no_minutes) and bool(_XLSX_TIME_TOKEN.search(cleaned_no_subsec))
    if time_only:
        return "time"
    return "date" if _XLSX_DATE_FORMAT_TOKEN.search(cleaned_no_subsec) else None


def _xlsx_is_date_format(format_code: str) -> bool:
    """Return True if a custom Excel number format code represents a date."""
    return _xlsx_format_kind(format_code) == "date"


def _xlsx_time_text(raw_num: str) -> str:
    """A time-only cell's serial (a fraction of a day) as the time it shows.

    "hh:mm", or "hh:mm:ss" when it has seconds; a serial of a day or more is
    elapsed time, so the hours go past 24. Anything else stays as it is.
    """
    try:
        serial = Decimal(raw_num)
    except (InvalidOperation, ValueError):
        return raw_num
    if not serial.is_finite() or serial < 0 or serial >= _XLSX_MAX_TIME_SERIAL:
        return raw_num
    total = int((serial * 86400).to_integral_value(rounding=ROUND_HALF_UP))
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if seconds:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}"


def _xlsx_date_style_indices(
    zf: zipfile.ZipFile, name_map: dict[str, str]
) -> tuple[set[int], set[int]]:
    """Return the cellXfs style indices that show a date, and those that show only a time."""
    styles_name = name_map.get("xl/styles.xml")
    if not styles_name:
        return set(), set()
    root = ET.fromstring(_xlsx_read_entry(zf, styles_name))
    custom_date_ids: set[int] = set()
    custom_time_ids: set[int] = set()
    for nf in root.findall(".//{*}numFmts/{*}numFmt"):
        nf_id = nf.attrib.get("numFmtId")
        if not (nf_id and nf_id.isdigit()):
            continue
        kind = _xlsx_format_kind(nf.attrib.get("formatCode", ""))
        if kind == "date":
            custom_date_ids.add(int(nf_id))
        elif kind == "time":
            custom_time_ids.add(int(nf_id))

    style_xf_num_ids: list[int | None] = []
    for xf in root.findall(".//{*}cellStyleXfs/{*}xf"):
        nf_id = xf.attrib.get("numFmtId")
        style_xf_num_ids.append(int(nf_id) if nf_id and nf_id.isdigit() else None)

    date_styles: set[int] = set()
    time_styles: set[int] = set()
    for idx, xf in enumerate(root.findall(".//{*}cellXfs/{*}xf")):
        nf_id = xf.attrib.get("numFmtId")
        num_id: int | None = int(nf_id) if nf_id and nf_id.isdigit() else None
        if num_id is None:
            xf_id = xf.attrib.get("xfId")
            if xf_id and xf_id.isdigit() and int(xf_id) < len(style_xf_num_ids):
                num_id = style_xf_num_ids[int(xf_id)]
        if num_id is None:
            continue
        if num_id in _XLSX_BUILTIN_DATE_IDS or num_id in custom_date_ids:
            date_styles.add(idx)
        elif num_id in _XLSX_BUILTIN_TIME_IDS or num_id in custom_time_ids:
            time_styles.add(idx)
    return date_styles, time_styles


# A high and low surrogate escape stand for one character; any other escape
# stands for itself.
# The marker is a lowercase "_x" (ST_Xstring); the hex digits take either case.
_XLSX_ESCAPE = re.compile(
    r'_x([Dd][89ABab][0-9A-Fa-f]{2})__x([Dd][C-Fc-f][0-9A-Fa-f]{2})_|_x([0-9A-Fa-f]{4})_'
)


def _xlsx_unescape(match: re.Match[str]) -> str:
    high, low, code = match.groups()
    if high:
        return chr(0x10000 + ((int(high, 16) - 0xD800) << 10) + (int(low, 16) - 0xDC00))
    point = int(code, 16)
    if 0xD800 <= point <= 0xDFFF:
        # A lone surrogate has no UTF-8 form: keep the escape as typed.
        return match.group(0)
    return chr(point)


def _xlsx_text(raw: str) -> str:
    """One `<t>` element's text with Excel's `_xHHHH_` escapes read back (ST_Xstring).

    XML cannot hold most control characters, so Excel writes them as
    `_xHHHH_`, and `_x005F_` stands for an underscore that starts a literal
    "_xHHHH_". A U+0000 escape is dropped, as in the other formats. Each
    `<t>` is its own value, so rich-text runs are read one by one and joined
    after.
    """
    if "_x" not in raw:
        return raw
    return _drop_nul(_XLSX_ESCAPE.sub(_xlsx_unescape, raw))


def _xlsx_rich_text(el: ET.Element) -> str:
    """The text of a shared string (`<si>`) or an inline string (`<is>`).

    Only its own `<t>` and the `<t>` of its `<r>` runs count; phonetic runs
    (`<rPh>`) are reading hints, not part of the value.
    """
    parts: list[str] = []
    for child in el:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "t":
            parts.append(_xlsx_text(child.text or ""))
        elif tag == "r":
            parts.extend(_xlsx_text(t_el.text or "") for t_el in child.findall("{*}t"))
    return "".join(parts)


def _xlsx_shared_strings(zf: zipfile.ZipFile, name_map: dict[str, str]) -> list[str]:
    """Read shared strings from xl/sharedStrings.xml if present."""
    ss_name = name_map.get("xl/sharedstrings.xml")
    if not ss_name:
        return []
    root = ET.fromstring(_xlsx_read_entry(zf, ss_name))
    strings: list[str] = []
    for si in root.findall("{*}si"):
        strings.append(_xlsx_rich_text(si))
    return strings


def _xlsx_normalize_target(target: str) -> str:
    clean = target.replace("\\", "/").lstrip("/")
    if not clean.lower().startswith("xl/"):
        clean = posixpath.normpath(posixpath.join("xl", clean))
    else:
        clean = posixpath.normpath(clean)
    return clean


def _xlsx_candidate_sheets_and_epoch(
    zf: zipfile.ZipFile, name_map: dict[str, str]
) -> tuple[list[str], date]:
    """Return ordered worksheet archive paths (visible first) and the workbook date epoch."""
    epoch = date(1899, 12, 30)
    visible_paths: list[str] = []
    hidden_paths: list[str] = []

    wb_name = name_map.get("xl/workbook.xml")
    rels_name = name_map.get("xl/_rels/workbook.xml.rels")
    rel_targets: dict[str, str] = {}
    if rels_name:
        rels = ET.fromstring(_xlsx_read_entry(zf, rels_name))
        for rel in rels.findall("{*}Relationship"):
            rel_id = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if rel_id and target:
                normalized = _xlsx_normalize_target(target)
                actual = name_map.get(normalized.lower())
                if actual:
                    rel_targets[rel_id] = actual

    if wb_name:
        wb = ET.fromstring(_xlsx_read_entry(zf, wb_name))
        wb_pr = wb.find(".//{*}workbookPr")
        if wb_pr is not None and wb_pr.attrib.get("date1904") in ("1", "true", "True"):
            epoch = date(1904, 1, 1)

        for sheet_el in wb.findall(".//{*}sheets/{*}sheet"):
            rel_id = next(
                (v for k, v in sheet_el.attrib.items() if k.endswith("}id") or k == "r:id"),
                None,
            )
            path = rel_targets.get(rel_id) if rel_id else None
            if not path:
                continue
            state = (sheet_el.attrib.get("state") or "").lower()
            if state in ("hidden", "veryhidden"):
                hidden_paths.append(path)
            else:
                visible_paths.append(path)

    seen = set(visible_paths) | set(hidden_paths)
    fallback = sorted(
        actual
        for lower, actual in name_map.items()
        if lower.startswith("xl/worksheets/") and lower.endswith(".xml") and actual not in seen
    )
    candidates = visible_paths + fallback + hidden_paths
    if not candidates:
        raise ValueError("No worksheet found in XLSX file")
    return candidates, epoch


def _xlsx_parse_sheet_rows(
    sheet_xml: bytes,
    shared_strings: list[str],
    date_styles: set[int],
    epoch: date,
    time_styles: set[int],
) -> list[list[str]]:
    """Extract non-empty rows from a single worksheet XML payload."""
    sheet_root = ET.fromstring(sheet_xml)
    raw_rows: list[dict[int, str]] = []
    min_col: int | None = None

    for row_el in sheet_root.findall(".//{*}sheetData/{*}row"):
        cells: dict[int, str] = {}
        next_col = 0
        for c_el in row_el.findall("{*}c"):
            ref = c_el.attrib.get("r", "")
            col_idx = _xlsx_col_index(ref) if ref else next_col
            if col_idx < 0 or col_idx >= _XLSX_MAX_COLUMNS:
                raise ValueError("XLSX cell coordinate exceeds maximum allowed column range")
            next_col = col_idx + 1

            cell_type = c_el.attrib.get("t", "")
            style_attr = c_el.attrib.get("s", "")
            style_idx = int(style_attr) if style_attr.isdigit() else -1

            value = ""
            if cell_type == "s":
                v_el = c_el.find("{*}v")
                if v_el is not None and v_el.text and v_el.text.strip().isdigit():
                    s_idx = int(v_el.text.strip())
                    if 0 <= s_idx < len(shared_strings):
                        value = shared_strings[s_idx]
            elif cell_type == "inlineStr":
                is_el = c_el.find("{*}is")
                if is_el is not None:
                    value = _xlsx_rich_text(is_el)
            elif cell_type == "b":
                v_el = c_el.find("{*}v")
                if v_el is not None and v_el.text is not None:
                    value = "TRUE" if v_el.text.strip() == "1" else "FALSE"
            elif cell_type == "e":
                v_el = c_el.find("{*}v")
                raw_err = (v_el.text or "").strip() if v_el is not None else ""
                value = raw_err if raw_err.startswith("#") else f"#{raw_err or 'ERROR!'}"
            elif cell_type in ("str", "d"):
                v_el = c_el.find("{*}v")
                if v_el is not None and v_el.text is not None:
                    value = v_el.text
            else:
                v_el = c_el.find("{*}v")
                if v_el is not None and v_el.text is not None:
                    raw_num = v_el.text.strip()
                    if style_idx in date_styles:
                        try:
                            serial = float(raw_num)
                            value = (epoch + timedelta(days=int(serial))).isoformat()
                        except (ValueError, OverflowError):
                            value = raw_num
                    elif style_idx in time_styles:
                        value = _xlsx_time_text(raw_num)
                    else:
                        value = raw_num
                else:
                    is_el = c_el.find("{*}is")
                    if is_el is not None:
                        value = _xlsx_rich_text(is_el)

            if value.strip():
                cells[col_idx] = value
                min_col = col_idx if min_col is None else min(min_col, col_idx)

        if cells:
            raw_rows.append(cells)

    if not raw_rows or min_col is None:
        return []

    total_cells = sum(max(cells) - min_col + 1 for cells in raw_rows)
    if total_cells > _XLSX_MAX_CELLS:
        raise ValueError("XLSX worksheet exceeds maximum allowed cell count")

    rows: list[list[str]] = []
    for cells in raw_rows:
        max_col = max(cells)
        rows.append([cells.get(i, "") for i in range(min_col, max_col + 1)])
    return rows


_TABULAR_HEADER_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"date", "data", "dt", "transaction_date", "transaction date", "posting date", "post date", "value date", "booking date", "data_transacao", "data da transacao", "data lancamento"}),
    frozenset({"description", "descricao", "desc", "memo", "historico", "lancamento"}),
    frozenset({"amount", "valor", "value", "quantia", "inflow", "outflow", "credit", "debit", "credito", "debito"}),
    frozenset({"type", "tipo", "transaction type", "transaction_type"}),
    frozenset({"category", "categoria"}),
    frozenset({"currency", "moeda", "currency_code"}),
    frozenset({"payee", "merchant", "beneficiary", "beneficiario", "pagador"}),
    frozenset({"notes", "nota", "observacao"}),
)


def _header_match_score(row: list[str]) -> int:
    folded_cells = {" ".join(_fold_header(cell).split()) for cell in row if cell.strip()}
    return sum(1 for group in _TABULAR_HEADER_GROUPS if folded_cells & group)


def _xlsx_trim_leading_banner_rows(rows: list[list[str]]) -> list[list[str]]:
    """Skip bank-statement title/metadata rows above the tabular header row."""
    if not rows:
        return rows
    scan_limit = min(len(rows), 25)
    if _header_match_score(rows[0]) < 2:
        for idx in range(1, scan_limit):
            non_empty = sum(1 for c in rows[idx] if c.strip())
            if non_empty >= 2 and _header_match_score(rows[idx]) >= 2:
                return rows[idx:]
        if sum(1 for c in rows[0] if c.strip()) == 1:
            for idx in range(1, scan_limit):
                if sum(1 for c in rows[idx] if c.strip()) >= 2:
                    return rows[idx:]
    return rows


def _xlsx_extract_rows(content: bytes) -> list[list[str]]:
    """Extract cleaned tabular rows from the first non-empty worksheet of an XLSX file."""
    if content.startswith(_XLSX_OLE2_MAGIC):
        raise ValueError(
            "Legacy .xls or encrypted Excel files are not supported. "
            "Save the file as an unencrypted .xlsx or .csv."
        )
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid XLSX file") from exc

    with zf_ctx as zf:
        name_map = {name.lower(): name for name in zf.namelist()}
        sheet_paths, epoch = _xlsx_candidate_sheets_and_epoch(zf, name_map)
        shared_strings = _xlsx_shared_strings(zf, name_map)
        date_styles, time_styles = _xlsx_date_style_indices(zf, name_map)

        rows: list[list[str]] = []
        for sheet_path in sheet_paths:
            rows = _xlsx_parse_sheet_rows(
                _xlsx_read_entry(zf, sheet_path),
                shared_strings,
                date_styles,
                epoch,
                time_styles,
            )
            if rows:
                break

    if not rows:
        return []

    rows = _xlsx_trim_leading_banner_rows(rows)
    # Collapse multiline whitespace inside header cells (Excel wrapped headers).
    rows[0] = [" ".join(cell.split()) for cell in rows[0]]
    return rows


def _rows_to_csv_bytes(rows: list[list[str]]) -> bytes:
    if not rows:
        return b""
    buf = io.StringIO()
    writer = csv.writer(buf, dialect=csv.excel)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _xlsx_header_columns(rows: list[list[str]]) -> list[str]:
    if not rows:
        return []
    return [cell.strip() for cell in rows[0] if cell and cell.strip()]


def xlsx_to_csv_bytes(content: bytes) -> bytes:
    """Extract the first non-empty worksheet of an XLSX file into UTF-8 CSV bytes."""
    return _rows_to_csv_bytes(_xlsx_extract_rows(content))


def detect_xlsx_columns(content: bytes) -> list[str]:
    """Return the header column names from the first non-empty worksheet of an XLSX file."""
    return _xlsx_header_columns(_xlsx_extract_rows(content))


def parse_xlsx(
    content: bytes,
    date_format: str | None = None,
    flip_amount: bool = False,
    inflow_column: str | None = None,
    outflow_column: str | None = None,
    column_mapping: dict[str, str] | None = None,
) -> tuple[list[TransactionImport], list[FailedRow]]:
    """Parse an XLSX file's first non-empty worksheet and return transactions."""
    csv_bytes = xlsx_to_csv_bytes(content)
    return parse_csv(
        csv_bytes,
        date_format=date_format,
        flip_amount=flip_amount,
        inflow_column=inflow_column,
        outflow_column=outflow_column,
        column_mapping=column_mapping,
        _dialect=csv.excel,
        _allow_iso_dates=True,
    )


@dataclass(slots=True)
class ParsedImportFile:
    """Result of detecting and parsing an uploaded statement file for preview."""

    transactions: list[TransactionImport]
    failed_rows: list[FailedRow]
    detected_format: str
    csv_columns: list[str]
    parse_error: str | None = None


def _parse_tabular_file(
    content: bytes,
    *,
    is_xlsx: bool,
    date_format: str | None = None,
    flip_amount: bool = False,
    inflow_column: str | None = None,
    outflow_column: str | None = None,
    column_mapping: dict[str, str] | None = None,
) -> ParsedImportFile:
    """Parse CSV or XLSX once, returning both transactions and header columns."""
    fmt = "xlsx" if is_xlsx else "csv"
    if is_xlsx:
        rows = _xlsx_extract_rows(content)
        columns = _xlsx_header_columns(rows)
        csv_bytes = _rows_to_csv_bytes(rows)
        dialect: type[csv.Dialect] | None = csv.excel
    else:
        csv_bytes = content
        dialect = None
        try:
            columns = detect_csv_columns(content)
        except Exception:
            columns = []

    try:
        txns, failed = parse_csv(
            csv_bytes,
            date_format=date_format,
            flip_amount=flip_amount,
            inflow_column=inflow_column,
            outflow_column=outflow_column,
            column_mapping=column_mapping,
            _dialect=dialect,
            _allow_iso_dates=is_xlsx,
        )
        return ParsedImportFile(
            transactions=txns,
            failed_rows=failed,
            detected_format=fmt,
            csv_columns=columns,
        )
    except ValueError as tabular_err:
        # The file's columns couldn't be auto-mapped. As long as we can
        # still read its headers, return a soft failure so the UI can
        # show the column-mapping dropdowns instead of a hard error.
        if not columns:
            raise
        return ParsedImportFile(
            transactions=[],
            failed_rows=[],
            detected_format=fmt,
            csv_columns=columns,
            parse_error=str(tabular_err),
        )


def parse_import_file(
    content: bytes,
    filename: str = "",
    *,
    date_format: str | None = None,
    flip_amount: bool = False,
    inflow_column: str | None = None,
    outflow_column: str | None = None,
    column_mapping: dict[str, str] | None = None,
) -> ParsedImportFile:
    """Detect format (by extension or content) and parse an uploaded statement file."""
    lower = filename.lower()
    if lower.endswith(".ofx") or lower.endswith(".qfx"):
        return ParsedImportFile(
            transactions=parse_ofx(content),
            failed_rows=[],
            detected_format="ofx",
            csv_columns=[],
        )
    if lower.endswith(".qif"):
        txns, failed = parse_qif(content, date_format=date_format)
        return ParsedImportFile(
            transactions=txns,
            failed_rows=failed,
            detected_format="qif",
            csv_columns=[],
        )
    if lower.endswith(".xml") or lower.endswith(".camt"):
        txns, failed = parse_camt(content)
        return ParsedImportFile(
            transactions=txns,
            failed_rows=failed,
            detected_format="camt",
            csv_columns=[],
        )
    if lower.endswith(".csv") or lower.endswith(".xlsx") or lower.endswith(".xls"):
        return _parse_tabular_file(
            content,
            is_xlsx=not lower.endswith(".csv"),
            date_format=date_format,
            flip_amount=flip_amount,
            inflow_column=inflow_column,
            outflow_column=outflow_column,
            column_mapping=column_mapping,
        )

    # Unknown extension: detect by content
    if content[:2] == b"PK" or content.startswith(_XLSX_OLE2_MAGIC):
        return _parse_tabular_file(
            content,
            is_xlsx=True,
            date_format=date_format,
            flip_amount=flip_amount,
            inflow_column=inflow_column,
            outflow_column=outflow_column,
            column_mapping=column_mapping,
        )
    try:
        return ParsedImportFile(
            transactions=parse_ofx(content),
            failed_rows=[],
            detected_format="ofx",
            csv_columns=[],
        )
    except Exception:
        pass
    try:
        txns, failed = parse_qif(content, date_format=date_format)
        return ParsedImportFile(
            transactions=txns,
            failed_rows=failed,
            detected_format="qif",
            csv_columns=[],
        )
    except Exception:
        pass
    try:
        txns, failed = parse_camt(content)
        return ParsedImportFile(
            transactions=txns,
            failed_rows=failed,
            detected_format="camt",
            csv_columns=[],
        )
    except Exception:
        pass
    txns, failed = parse_csv(content)
    try:
        columns = detect_csv_columns(content)
    except Exception:
        columns = []
    return ParsedImportFile(
        transactions=txns,
        failed_rows=failed,
        detected_format="csv",
        csv_columns=columns,
    )


def detect_csv_columns(content: bytes) -> list[str]:
    """Return the CSV header column names exactly as they appear in the file.

    Used by the import preview so the UI can offer accurate column-mapping
    dropdowns instead of guessing headers client-side.
    """
    text = _decode_csv(content)
    dialect = _sniff_csv_dialect(text)
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    return [f.strip() for f in (reader.fieldnames or []) if f and f.strip()]


def _fold_header(name: str) -> str:
    """A lower-cased CSV header with its diacritics stripped ("Descrição" -> "descricao")."""
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


# Words for money in and money out that a type column may hold besides the plain
# "credit" and "debit". A cell has to be one of them whole, compared through
# _fold. The broker lists in asset_import_service do not fit: "c" is a buy there.
# Words for how money moved ("Pix", "Pagamento", "Débito automático") are left
# out on purpose: they say nothing about the direction.
_CREDIT_WORDS = frozenset({
    "credito",  # pt, es
    "credit",   # fr "Crédit"
    "receita",  # pt "income"
    "entrada",  # pt, es "money in"
    "income",
    "ingreso",  # es "income"
    "cr", "c",  # abbreviations; "CR" after an amount is read the same way
})
_DEBIT_WORDS = frozenset({
    "debito",   # pt, es
    "debit",    # fr "Débit"
    "despesa",  # pt "expense"
    "saida",    # pt "Saída", "money out"
    "expense",
    "gasto",    # pt, es "spending"
    "egreso",   # es "money out"
    "dr", "d",  # abbreviations; "DR" after an amount is read the same way
})


def _has_negative_amount(cells, decimal_separator: str | None) -> bool:
    """Whether any readable amount cell of a column is below zero."""
    for cell in cells:
        try:
            if Decimal(normalize_amount(cell, decimal_separator)) < 0:
                return True
        except Exception:
            continue  # Not a number: the row loop reports it.
    return False


def parse_csv(
    content: bytes,
    date_format: str | None = None,
    flip_amount: bool = False,
    inflow_column: str | None = None,
    outflow_column: str | None = None,
    column_mapping: dict[str, str] | None = None,
    _dialect: type[csv.Dialect] | csv.Dialect | None = None,
    _allow_iso_dates: bool = False,
    ) -> tuple[list[TransactionImport], list[FailedRow]]:
    """Parse CSV file content and return transactions.

    Attempts to detect common column formats:
    - date, description, amount
    - data, descricao, valor (Portuguese)

    Options:
    - date_format: explicit date format (DD/MM/YYYY, MM/DD/YYYY, YYYY-MM-DD)
    - flip_amount: negate all parsed amounts
    - inflow_column/outflow_column: use split columns instead of single amount
    - column_mapping: explicit Securo-field -> CSV-header map. Any field
      present here overrides auto-detection; unmapped fields still auto-detect.
    """
    text = _decode_csv(content)
    dialect = _dialect or _sniff_csv_dialect(text)
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)

    # Normalize field names
    fieldnames = [f.lower().strip() if f is not None else "" for f in (reader.fieldnames or [])]

    # Map common column names
    date_cols = [
        'date', 'data', 'dt', 'transaction_date', 'transaction date',
        'posting date', 'post date', 'value date', 'booking date',
        'data_transacao', 'data da transacao', 'data lancamento',
    ]
    desc_cols = ['description', 'descricao', 'desc', 'memo', 'historico', 'lancamento']
    amount_cols = ['amount', 'valor', 'value', 'quantia']
    type_cols = ['type', 'tipo', 'transaction type', 'transaction_type']
    category_cols = ['category', 'categoria']
    currency_cols = ['currency', 'moeda', 'currency_code']
    fx_rate_cols = ['fx_rate', 'fx_rate_used', 'taxa_cambio', 'exchange_rate', 'taxa']
    payee_cols = ['payee', 'merchant', 'beneficiary', 'beneficiario', 'pagador']
    external_id_cols = [] # External ID must be mapped explicitly
    notes_cols = ['notes', 'nota', 'observacao']
    # Written by our own export for a transaction split across categories.
    # Detected only by these exact names: a bank file never has them.
    split_group_col = 'split_group' if 'split_group' in fieldnames else None
    split_index_col = 'split_index' if 'split_index' in fieldnames else None

    # Normalize the user-supplied column mapping (Securo field -> CSV header).
    mapping = {
        field: value.lower().strip()
        for field, value in (column_mapping or {}).items()
        if field in CSV_MAPPABLE_FIELDS and value and value.strip()
    }

    # Bank exports write the Portuguese headers with accents ("Descrição",
    # "Histórico", "Lançamento"); the candidates are plain ASCII, so fall back
    # to the header with its diacritics stripped, keeping the header as is.
    # An exact name wins: a file holding both "Descrição" and "descricao" must
    # keep reading the plain column, as it did before the folded match.
    folded_fieldnames = {_fold_header(f): f for f in reversed(fieldnames)}

    def find_col(candidates):
        for c in candidates:
            if c in fieldnames:
                return c
        for c in candidates:
            if c in folded_fieldnames:
                return folded_fieldnames[c]
        return None

    def resolve_col(field, candidates):
        """Resolve a CSV column for a Securo field.

        An explicit user mapping always wins; otherwise fall back to
        auto-detection against the known column-name candidates.
        """
        mapped = mapping.get(field)
        if mapped:
            if mapped not in fieldnames:
                raise ValueError(
                    f"Mapped column '{mapped}' for field '{field}' not found in CSV. "
                    f"Available columns: {', '.join(fieldnames)}"
                )
            return mapped
        return find_col(candidates)

    date_col = resolve_col('date', date_cols)
    desc_col = resolve_col('description', desc_cols)

    # In split mode, we don't require a single amount column. The inflow/outflow
    # columns may come from the explicit args or from the column mapping.
    inflow_col = (inflow_column or mapping.get('inflow') or '').lower().strip() or None
    outflow_col = (outflow_column or mapping.get('outflow') or '').lower().strip() or None
    use_split = bool(inflow_col and outflow_col)

    if use_split:
        if inflow_col not in fieldnames or outflow_col not in fieldnames:
            raise ValueError(f"Inflow/outflow columns not found in CSV. Available columns: {', '.join(fieldnames)}")
        amount_col = None
    else:
        amount_col = resolve_col('amount', amount_cols)

    type_col = resolve_col('type', type_cols)
    category_col = resolve_col('category', category_cols)
    currency_col = resolve_col('currency', currency_cols)
    fx_rate_col = resolve_col('fx_rate', fx_rate_cols)
    payee_col = resolve_col('payee', payee_cols)
    external_id_col = resolve_col('external_id', external_id_cols)
    notes_col = resolve_col('notes', notes_cols)

    if not date_col or not desc_col:
        raise ValueError(
            f"Could not detect the date and description columns. Found: {', '.join(fieldnames)}. "
            f"Expected columns like: date, description, amount (or Portuguese equivalents: data, descricao, valor)"
        )
    if not use_split and not amount_col:
        raise ValueError(
            f"Could not detect amount column. Found: {', '.join(fieldnames)}. "
            f"Expected a column named: {', '.join(amount_cols)}"
        )

    # Determine date formats to try
    if date_format and date_format in DATE_FORMAT_MAP:
        date_formats = [DATE_FORMAT_MAP[date_format]]
        if _allow_iso_dates and '%Y-%m-%d' not in date_formats:
            date_formats.append('%Y-%m-%d')
    else:
        date_formats = [
            '%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%d/%m/%y', '%d-%m-%Y',
            '%m/%d/%Y', '%m/%d/%y', '%d.%m.%Y',
            '%b %d, %Y', '%B %d, %Y', '%b %d, %y', '%b %d %Y',
        ]
        # Pick the slash order once per file, as for QIF: trying each row on
        # its own reads MM/DD dates with a day <= 12 as DD/MM.
        saw_day_first, saw_month_first = _slash_date_order(
            v
            for r in csv.DictReader(io.StringIO(text), dialect=dialect)
            for k, v in r.items()
            if k is not None and v is not None and k.lower().strip() == date_col
        )
        if saw_month_first and not saw_day_first:
            date_formats = [
                '%Y-%m-%d', '%Y/%m/%d', '%m/%d/%Y', '%m/%d/%y', '%d-%m-%Y',
                '%d/%m/%Y', '%d/%m/%y', '%d.%m.%Y',
                '%b %d, %Y', '%B %d, %Y', '%b %d, %y', '%b %d %Y',
            ]

    # Decide the decimal separator once per file from every amount cell, so
    # "25,000" next to "1,500.50" reads as twenty-five thousand rather than
    # being guessed in isolation.
    amount_fields = [c for c in (inflow_col, outflow_col) if c] if use_split else [amount_col]
    decimal_separator = infer_decimal_separator(
        v
        for r in csv.DictReader(io.StringIO(text), dialect=dialect)
        for k, v in r.items()
        if k is not None and k.lower().strip() in amount_fields
    )

    # "Crédito" and "Débito" can also name how a purchase was paid. When the
    # amounts carry signs, or the user asked to negate them, the sign is the
    # direction, so _CREDIT_WORDS and _DEBIT_WORDS are only read without either.
    read_type_words = bool(type_col) and not flip_amount and not _has_negative_amount(
        (
            v
            for r in csv.DictReader(io.StringIO(text), dialect=dialect)
            for k, v in r.items()
            if k is not None and k.lower().strip() == amount_col
        ),
        decimal_separator,
    )

    transactions = []
    # Index in `transactions` -> (split_group, split_index) for exported parts.
    split_keys: dict[int, tuple[str, int]] = {}
    failed_rows = []
    for row in reader:
        # Normalize row keys, and missing cells along with them. A row with
        # fewer cells than the header leaves the rest as None, which every
        # .strip() below raises on and which FailedRow.raw_value rejects. That
        # turned a single short row into a 400 for the whole file, which is
        # exactly the case this parser is meant to report row by row. An
        # absent cell reads as an empty one.
        row = {
            k.lower().strip() if k is not None else "": ("" if v is None else v)
            for k, v in row.items()
        }

        # Parse date. Bank exports like Revolut's add a time ("2024-01-16 09:12:40"),
        # which _normalize_date_input strips without breaking space-separated month names
        # like "Dec 05, 2026". If that normalized value still doesn't parse (e.g.
        # "2024-01-16 Tue" or "2024-01-16 09:12:40 CET"), fall back to the first token.
        date_str = row[date_col].strip()
        date_part = _normalize_date_input(date_str)
        candidates = [date_part]
        first_token = re.split(r"[ T]", date_str, maxsplit=1)[0]
        if first_token and first_token != date_part:
            candidates.append(first_token)
        txn_date = None
        for candidate in candidates:
            for fmt in date_formats:
                try:
                    txn_date = datetime.strptime(candidate, fmt).date()
                    break
                except ValueError:
                    continue
            if txn_date:
                break

        if not txn_date:
            failed_rows.append(FailedRow(line_number=reader.line_num, description=row.get(desc_col, "").strip(), raw_value=date_str, error_reason="invalid_date"))
            continue  # Skip invalid dates

        # Parse amount
        if use_split:
            inflow_raw = (row.get(inflow_col, "") or "").strip()
            outflow_raw = (row.get(outflow_col, "") or "").strip()
            inflow_str = normalize_amount(inflow_raw, decimal_separator)
            outflow_str = normalize_amount(outflow_raw, decimal_separator)

            # A filled cell that survives no normalization is garbage, not
            # zero: report it like the single-amount path does for
            # invalid_amount instead of silently importing it as nothing.
            inflow = outflow = None
            bad_cell = None
            if inflow_raw:
                try:
                    inflow = Decimal(inflow_str) if inflow_str else None
                except Exception:
                    inflow = None
                if inflow is None:
                    bad_cell = f"inflow: {inflow_raw}"
            if bad_cell is None and outflow_raw:
                try:
                    outflow = Decimal(outflow_str) if outflow_str else None
                except Exception:
                    outflow = None
                if outflow is None:
                    bad_cell = f"outflow: {outflow_raw}"
            if bad_cell is not None:
                failed_rows.append(FailedRow(line_number=reader.line_num, description=row.get(desc_col, "").strip(), raw_value=bad_cell, error_reason="invalid_amount"))
                continue  # Skip invalid amounts
            if inflow and inflow > 0 and outflow and outflow > 0:
                # Both columns positive cannot be read as credit-versus-debit
                # without guessing; make the user fix the file instead of
                # importing the wrong direction.
                raw_val = f"inflow: {inflow_raw}, outflow: {outflow_raw}"
                failed_rows.append(FailedRow(line_number=reader.line_num, description=row.get(desc_col, "").strip(), raw_value=raw_val, error_reason="ambiguous_amount"))
                continue
            if inflow and inflow > 0:
                amount = inflow
                txn_type = "credit"
            elif outflow and outflow > 0:
                amount = outflow
                txn_type = "debit"
            else:
                raw_val = f"inflow: {inflow_raw}, outflow: {outflow_raw}"
                failed_rows.append(FailedRow(line_number=reader.line_num, description=row.get(desc_col, "").strip(), raw_value=raw_val, error_reason="no_amount"))
                continue  # Skip rows with no amount
        else:
            amount_str = normalize_amount(row[amount_col], decimal_separator)

            try:
                amount = Decimal(amount_str)
            except Exception:
                failed_rows.append(FailedRow(line_number=reader.line_num, description=row.get(desc_col, "").strip(), raw_value=row[amount_col], error_reason="invalid_amount"))
                continue  # Skip invalid amounts

            if flip_amount:
                amount = -amount

            raw_type = row.get(type_col, '').strip().lower() if type_col else ''
            if raw_type in ('credit', 'debit'):
                txn_type = raw_type
            elif read_type_words and _fold(raw_type) in _CREDIT_WORDS:
                txn_type = "credit"
            elif read_type_words and _fold(raw_type) in _DEBIT_WORDS:
                txn_type = "debit"
            else:
                txn_type = "credit" if amount > 0 else "debit"
            amount = abs(amount)

        # Extract optional category, currency and fx_rate from CSV columns
        category_name = row[category_col].strip() if category_col and row.get(category_col) else None
        txn_currency = None
        txn_fx_rate = None
        if currency_col and row.get(currency_col):
            txn_currency = row[currency_col].strip().upper() or None
        fx_raw = (row.get(fx_rate_col) or "").strip() if fx_rate_col else ""
        if fx_raw:
            fx_str = normalize_amount(fx_raw)
            # A rate the user typed has to be a rate: an unparseable or
            # negative cell used to be dropped silently, importing the row as
            # if it were already in the account's currency. A blank cell or a
            # zero still means "no rate given" (files often fill the column
            # with 0 on rows in the account's own currency), which is how a
            # zero rate was already treated at import time.
            try:
                rate = Decimal(fx_str) if fx_str else None
            except Exception:
                rate = None
            if rate is None or rate < 0:
                failed_rows.append(FailedRow(line_number=reader.line_num, description=row.get(desc_col, "").strip(), raw_value=fx_raw, error_reason="invalid_fx_rate"))
                continue
            txn_fx_rate = rate or None

        txn_payee = row[payee_col].strip() if payee_col and row.get(payee_col) else None
        txn_external_id = row[external_id_col].strip() if external_id_col and row.get(external_id_col) else None
        txn_notes = row[notes_col].strip() if notes_col and row.get(notes_col) else None

        split_group = (row.get(split_group_col) or "").strip() if split_group_col else ""
        split_index_raw = (row.get(split_index_col) or "").strip() if split_index_col else ""
        if split_group and split_index_raw.isdigit():
            split_keys[len(transactions)] = (split_group, int(split_index_raw))

        transactions.append(TransactionImport(
            description=row[desc_col].strip(),
            amount=abs(amount),
            date=txn_date,
            type=txn_type,
            currency=txn_currency,
            fx_rate=txn_fx_rate,
            category_name=category_name,
            payee_raw=txn_payee,
            external_id=txn_external_id,
            notes=txn_notes,
        ))

    return _collapse_split_groups(transactions, split_keys), failed_rows


def _collapse_split_groups(
    transactions: list[TransactionImport],
    split_keys: dict[int, tuple[str, int]],
) -> list[TransactionImport]:
    """Put a split exported as one row per part back into one transaction.

    A group collapses only when it is unambiguous: two or more rows with the
    same `split_group`, distinct indexes, the same date, type, currency and
    description, and a category on every part. Anything else imports row by
    row, exactly as a file without the columns would, so a hand-edited CSV
    never fails because of them.
    """
    if not split_keys:
        return transactions
    groups: dict[str, list[int]] = {}
    for position, (group, _) in split_keys.items():
        groups.setdefault(group, []).append(position)

    merged_into: dict[int, TransactionImport] = {}
    absorbed: set[int] = set()
    for positions in groups.values():
        rows = [transactions[p] for p in positions]
        first = rows[0]
        indexes = [split_keys[p][1] for p in positions]
        if (
            len(rows) < 2
            or len(set(indexes)) != len(indexes)
            # Everything but the category and amount is the transaction's
            # own, so the parts of one export agree on it; rows that differ
            # (a rate, a payee, a note, an id) are not one transaction.
            or any(
                (r.date, r.type, r.currency, r.description, r.fx_rate, r.payee_raw,
                 r.notes, r.external_id)
                != (first.date, first.type, first.currency, first.description, first.fx_rate,
                    first.payee_raw, first.notes, first.external_id)
                for r in rows
            )
            or any(not r.category_name for r in rows)
        ):
            continue
        ordered = [p for _, p in sorted(zip(indexes, positions))]
        parts = [transactions[p] for p in ordered]
        try:
            lines = [
                ImportCategoryLine(category_name=part.category_name or "", amount=part.amount)
                for part in parts
            ]
        except ValidationError:
            # A part that is not a valid line (a zero amount): import the rows
            # one by one instead of failing the whole preview.
            continue
        merged_into[ordered[0]] = first.model_copy(update={
            "amount": sum((part.amount for part in parts), Decimal("0")),
            "category_name": None,
            "category_lines": lines,
        })
        absorbed.update(ordered[1:])

    return [
        merged_into.get(i, txn)
        for i, txn in enumerate(transactions)
        if i not in absorbed
    ]


async def enrich_with_category_suggestions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transactions: list[TransactionImport],
) -> list[TransactionImport]:
    result = await session.execute(
        select(Rule)
        .where(Rule.workspace_id == workspace_id, Rule.is_active == True)
        .order_by(Rule.priority, Rule.id)
    )
    rules = result.scalars().all()

    category_result = await session.execute(
        select(Category).where(Category.workspace_id == workspace_id)
    )
    categories = category_result.scalars().all()
    assignable_categories = await get_assignable_category_ids(session, workspace_id)
    category_name_map = {str(c.id): c.name for c in categories}
    category_group_map = {c.id: c.group_id for c in categories}
    category_name_to_id = {
        c.name.strip().lower(): c.id
        for c in categories
        if c.id in assignable_categories
    }

    if not rules and not category_name_to_id:
        return transactions

    for txn in transactions:
        if txn.category_lines:
            # A split from an export keeps its own categories.
            continue
        csv_cat_id = (
            category_name_to_id.get(txn.category_name.strip().lower())
            if txn.category_name
            else None
        )
        # Seed the proxy with the file's own category so category and
        # category-group conditions see it (e.g. "category is not Rent"
        # skips a row the CSV already labels Rent), while keeping
        # `category_set=False` so a matching `set_category` rule still wins.
        proxy: Transaction = Transaction(
            description=txn.description,
            amount=txn.amount,
            date=txn.date,
            type=txn.type,
            status="posted",
            account_id=None,
            payee_id=None,
            notes=None,
            category_id=csv_cat_id,
        )
        category_set = False

        for rule in rules:
            conditions = rule.conditions or []
            actions = rule.actions or []
            if evaluate_conditions(
                rule.conditions_op,
                conditions,
                proxy,
                category_group_map=category_group_map,
            ):
                category_set = apply_rule_actions(
                    actions,
                    proxy,
                    category_set,
                    assignable_category_ids=assignable_categories,
                )

        if proxy.category_id:
            txn.suggested_category_id = proxy.category_id
            txn.suggested_category_name = category_name_map.get(str(proxy.category_id))

    return transactions


def _cents(value: Decimal) -> Decimal:
    """A conversion as `Numeric(15, 2)` stores it, rounded before it is bounded:
    9999999999999.9918 fits as 9999999999999.99 (issue #1795)."""
    return as_stored_amount(value)


class ImportCategoryNotFound(ValueError):
    """A row names a category the workspace does not have."""

    def __init__(self) -> None:
        super().__init__("Category not found")


async def _ensure_categories_in_workspace(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    rows: list[TransactionImport],
) -> None:
    """Refuse the batch when a row's `category_id` or `suggested_category_id`
    is not a category of this workspace.

    Both ids come from the request body and are written as they are, so one
    from another workspace would file the row under that workspace's category
    and show its name to whoever imported. An id from another workspace and
    one that does not exist get the same answer, so the refusal does not tell
    which ids exist elsewhere. Hidden categories of the workspace are still
    accepted, as on a hand-made transaction.
    """
    named = {
        category_id
        for row in rows
        for category_id in (row.category_id, row.suggested_category_id)
        if category_id is not None
    }
    if not named:
        return
    found = await session.execute(
        select(Category.id).where(
            Category.workspace_id == workspace_id,
            Category.id.in_(named),
        )
    )
    if named - set(found.scalars()):
        raise ImportCategoryNotFound()


# A row a connection already brought in is a duplicate of a file row a few
# days apart (`find_unique_transaction_match` and its default tolerance).
_SYNCED_SOURCES = frozenset({"sync"})


def _records_statement_row(
    recorded: dict,
    txn_data: TransactionImport,
    utc_dated_import_ids: Collection[uuid.UUID],
    *,
    exact: bool = False,
) -> bool:
    """Whether a statement row a stored row records (STATEMENT_ROWS_KEY) is
    this file row: its FITID, text and counterparty (when both name one, in
    any letter case; `exact`, also when one names no one), on its date, or a
    day off for a row a UTC-dated import stored."""
    if not txn_data.external_id or (recorded.get("external_id"), recorded.get("description")) != (
        txn_data.external_id,
        txn_data.description,
    ):
        return False
    payees = (str(recorded.get("payee") or "").casefold(), (txn_data.payee_raw or "").casefold())
    if payees[0] != payees[1] and (exact or all(payees)):
        return False
    try:
        on = date.fromisoformat(str(recorded.get("date")))
    except ValueError:
        return False
    return on == txn_data.date or (
        recorded.get("import_id") in {str(i) for i in utc_dated_import_ids}
        and abs((on - txn_data.date).days) <= 1
    )

def _fitid_identity(
    row: Transaction, txn_data: TransactionImport, utc_dated_import_ids: Collection[uuid.UUID]
) -> Optional[bool]:
    """Whether a stored row is a file row's by its FITID: True when they name
    the same counterparty, False when one side names none, None when it is
    not. Ownership and lookup both ask this, so they never disagree.

    A row that records the statement rows it stands for is matched by those
    records. A row still carrying the FITID it was imported with (a placeholder
    an import upgraded among them) is matched by it, with the counterparty
    its records name when it kept another payee. A synced row's or an adopted
    row's id is the provider's, not a FITID.
    """
    if (
        not txn_data.external_id
        or row.type != txn_data.type
        or _cents(row.amount) != _cents(txn_data.amount)
    ):
        return None
    recorded = statement_rows_of(row.raw_data)
    identity: Optional[bool] = None
    for r in recorded:
        if _records_statement_row(r, txn_data, utc_dated_import_ids, exact=True):
            return True
        if identity is None and _records_statement_row(r, txn_data, utc_dated_import_ids):
            identity = False
    if identity is not None:
        return identity
    if (
        row.external_id != txn_data.external_id
        or row.source in _SYNCED_SOURCES and recorded
        or row.source in LOCAL_IMPORT_SOURCES and row.import_id is None
    ):
        return None
    if not (
        row.date == txn_data.date
        or (row.import_id in utc_dated_import_ids and abs((row.date - txn_data.date).days) <= 1)
    ):
        return None
    named = {
        str(r.get("payee")).casefold()
        for r in recorded
        if r.get("external_id") == txn_data.external_id and r.get("payee")
    } or ({row.payee.casefold()} if row.payee else set())
    payee = (txn_data.payee_raw or "").casefold()
    if payee and payee in named:
        return True
    if not named and not payee:
        # Nothing names either side: a record of this FITID under another
        # memo is another entry, which the record already stands for.
        if any(r.get("external_id") == txn_data.external_id for r in recorded):
            return None
        return True
    if not named or not payee:
        return False
    return None


_MATCH_REACH_DAYS = 3


class _StatementRows:
    """The account's rows around the file's dates.

    Duplicate detection asks, for every file row, whether the account
    already holds it. Loaded once, before any row lands, the rows answer
    that in memory, on the terms the per-row query used.
    """

    def __init__(self, rows: list[Transaction]):
        # In the order the query read them: first written first.
        self.rows = rows

    @classmethod
    async def load(
        cls, session: AsyncSession, account_id: uuid.UUID, first_date: date, last_date: date
    ) -> "_StatementRows":
        result = await session.execute(
            select(Transaction)
            .where(
                Transaction.account_id == account_id,
                Transaction.date >= first_date - timedelta(days=_MATCH_REACH_DAYS),
                Transaction.date <= last_date + timedelta(days=_MATCH_REACH_DAYS),
            )
            .order_by(Transaction.created_at, Transaction.id)
        )
        return cls(list(result.scalars().all()))

    def duplicate_of(
        self,
        txn_data: TransactionImport,
        utc_dated_import_ids: Collection[uuid.UUID],
        matched_existing_ids: Collection[uuid.UUID],
        owned_by_file: Collection[uuid.UUID] = (),
        exact_owners: Collection[uuid.UUID] = (),
    ) -> Optional[Transaction]:
        """The first row the file row repeats, or None.

        Prefer an external ID (OFX FITID), with date retained because some
        Brazilian cards reuse one purchase FITID across monthly installments,
        and amount and type retained because some banks reuse one FITID for
        several distinct entries posted on the same day. The date may differ
        by one day only for rows of imports parsed before OFX offsets were
        dropped, which can sit on the neighbouring day. Any other row a day
        apart is a distinct entry (a recurring fee under one FITID), whether
        this run or an overlapping earlier statement added it. Formats
        without unique IDs fall back to transaction fields; compare both
        descriptions because rules may have changed the displayed one, and
        a row already matched is not matched again.

        The first match rather than the only one: the key can legitimately
        match more than one row (a prior sync/import race left a duplicate,
        or a bank reuses one FITID across statements), and any match is a
        duplicate. Amounts compare as the column stores them, on both sides:
        the query rounded the file's amount to the column's scale, and a row
        this import added matches as it will be written.
        """
        # A stored row that records the statement rows it stands for (a row a
        # sync adopted from an import, a synced row a statement row was
        # skipped against) is that FITID's row on the same day and text, and
        # no other FITID's. A row a sync adopted before that was recorded has
        # lost its FITID: it is recognised by its fields, and only when no
        # row has the FITID itself, since it may be another entry's.
        statement_key = txn_data.external_id or None
        # A match where one side names no counterparty (a row imported before
        # names were read, a record of an unnamed row) is taken only when no
        # row matches with the same counterparty, stands for one entry, and is
        # never a row some file row matches with its own counterparty.
        def lenient_free(row: Transaction) -> bool:
            return row.id not in matched_existing_ids and row.id not in exact_owners

        lenient_match: Optional[Transaction] = None
        adopted_match: Optional[Transaction] = None
        for row in self.rows:
            if row.type != txn_data.type or _cents(row.amount) != _cents(txn_data.amount):
                continue
            fields_match = (
                row.date == txn_data.date
                and row.id not in matched_existing_ids
                and txn_data.description in (row.description, row.original_description)
            )
            if statement_key:
                if (
                    row.source in LOCAL_IMPORT_SOURCES
                    and row.import_id is None
                    and not statement_rows_of(row.raw_data)
                ):
                    if adopted_match is None and fields_match:
                        adopted_match = row
                    continue
                identity = _fitid_identity(row, txn_data, utc_dated_import_ids)
                if identity:
                    return row
                if identity is False and lenient_match is None and lenient_free(row):
                    lenient_match = row
            elif fields_match and row.id not in owned_by_file:
                # A row recording a statement row this file lists is that
                # row's; recording another, it is any format's match.
                return row
        return lenient_match or adopted_match


async def import_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    account_id: uuid.UUID,
    transactions: list[TransactionImport],
    source: str,
    filename: str = "",
    detected_format: str = "",
    detect_duplicates: bool = True,
    before_commit: Optional[Callable[[uuid.UUID], Awaitable[None]]] = None,
) -> tuple[int, int, int, uuid.UUID]:
    """Import transactions into an account in the given workspace.

    `workspace_id` scopes tenant filters + stamps new rows. `user_id`
    is the creator/author recorded on Transaction + ImportLog.
    Returns (imported, skipped, excluded, import_log_id)."""
    from app.models.import_log import ImportLog

    included = [t for t in transactions if not t.excluded]
    excluded_count = len(transactions) - len(included)
    await _ensure_categories_in_workspace(session, workspace_id, included)

    # Calculate summaries from included transactions only
    total_credit = sum(t.amount for t in included if t.type == "credit")
    total_debit = sum(t.amount for t in included if t.type == "debit")

    # Lock the connection, then the account, before writing anything that
    # points at the account. Inserting the import log takes a key-share lock
    # on the account row (its foreign key); two imports that both held that
    # share and then asked for the update lock deadlocked, and Postgres
    # aborted one of them with a 500 (#613). Locked first, a second import
    # of the same account waits here for the first to commit.
    account_result = await session.execute(select(Account).where(Account.id == account_id))
    account = account_result.scalar_one_or_none()
    if account and account.connection_id:
        await session.execute(
            select(BankConnection.id)
            .where(BankConnection.id == account.connection_id)
            .with_for_update()
        )
    if account:
        account_result = await session.execute(
            select(Account)
            .where(Account.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        account = account_result.scalar_one()
    account_currency = account.currency if account else get_settings().default_currency

    import_log = ImportLog(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        filename=filename,
        format=detected_format,
        transaction_count=len(included),
        total_credit=total_credit,
        total_debit=total_debit,
    )
    session.add(import_log)
    await session.flush()  # Get the import_log.id

    # Build category name → id map scoped to the workspace, on the same terms
    # the preview used: hidden categories excluded, names matched
    # case-insensitively. Diverging here meant a CSV category the preview
    # deliberately withheld was still persisted on the imported row, and that
    # "Food" matched in the preview but not on import.
    category_result = await session.execute(
        select(Category).where(Category.workspace_id == workspace_id)
    )
    assignable_categories = await get_assignable_category_ids(session, workspace_id)
    assignable = [c for c in category_result.scalars() if c.id in assignable_categories]
    category_map = {c.name.strip().lower(): c.id for c in assignable}
    # Two categories sharing a name cannot be told apart from a CSV, so a
    # split part naming one of them is not resolved (the row imports unsplit
    # rather than putting money in a category the user did not mean).
    seen_names: set[str] = set()
    ambiguous_names: set[str] = set()
    for c in assignable:
        name = c.name.strip().lower()
        (ambiguous_names if name in seen_names else seen_names).add(name)

    imported = 0
    landed: list[Transaction] = []
    # Recurring placeholders a row of the file filled, shared with the new rows.
    upgraded: list[Transaction] = []
    skipped = 0
    effective_format = (detected_format or source or "").lower()
    should_detect_duplicates = detect_duplicates if effective_format in ("csv", "xlsx") else True
    # Imports parsed before OFX offsets were dropped: only their rows may sit
    # one day off the bank's date (see the FITID lookup below).
    utc_dated_import_ids: list[uuid.UUID] = []
    if should_detect_duplicates:
        utc_dated_import_ids = list(
            (
                await session.execute(
                    select(ImportLog.id).where(
                        ImportLog.account_id == account_id,
                        ImportLog.ofx_utc_dates.is_(True),
                    )
                )
            ).scalars()
        )

    # What every row asks about is read once for the batch: the rules and
    # what they check, the recurring rule with the account's bills and
    # placeholders, and the account's rows a row may duplicate. Asked per
    # row, these were most of an import's queries, and an import of a few
    # hundred rows took seconds (#1919). Each lookup below judges in memory
    # on the terms its own query used.
    workspace_rules = await load_workspace_rules(session, workspace_id)
    incoming_pool = None
    statement_rows = _StatementRows([])
    if included:
        first_date = min(t.date for t in included)
        last_date = max(t.date for t in included)
        if account is not None:
            incoming_pool = await recurring_match_service.load_incoming_pool(
                session, user_id, account, first_date, last_date
            )
        if should_detect_duplicates:
            statement_rows = await _StatementRows.load(
                session, account_id, first_date, last_date
            )
    # The currency stamps below read the importing user by id. The session
    # holds its objects weakly, so with nothing referencing the user it was
    # loaded again, flushing the pending rows, for every row.
    importing_user = await session.get(User, user_id)  # noqa: F841
    payee_ids: dict[str, uuid.UUID] = {}

    # What each file row is, decided for the whole file before any row lands,
    # so that no row's outcome depends on what an earlier row did on its way
    # in (a copy it took, a placeholder it upgraded). Every skipped row maps
    # to the row it repeats; the loop below only carries the decisions out.
    #
    # 1. Rows the account already holds: `duplicate_of` against the stored
    #    rows, in file order, a row matched by its fields matched once.
    #    Then the rows it holds under the name an entry got before.
    # 2. Repeats within the file. A row with a FITID repeats an earlier one
    #    with the same FITID, date, type, amount and counterparty (some banks
    #    reuse a FITID for entries of one day to different people). A row without one repeats, by its fields, an earlier file row
    #    with a FITID the account does not hold, each such row repeated once;
    #    identical rows without a FITID are distinct entries.
    # 3. Synced rows the rest repeat, paired as many as can be, nearest day
    #    first: matched row by row, the first row reached took any synced row
    #    in reach, so with one counterparty and amount on nearby days it could
    #    take another day's copy and leave that day's row to land twice. A
    #    synced row recording a statement row this file lists is that row's
    #    (step 1 gives it to that row, and no row without a FITID takes it by
    #    its fields first); one recording any other FITID is no FITID row's.
    # 4. Anything left lands.
    skip_against: dict[int, Transaction] = {}
    in_file_repeat: set[int] = set()
    recorded_by: dict[int, Transaction] = {}
    if should_detect_duplicates:
        by_fitid: dict[str, list[TransactionImport]] = {}
        for txn_data in included:
            if txn_data.external_id:
                by_fitid.setdefault(txn_data.external_id, []).append(txn_data)
        # Stored rows a file row is by its FITID (a record, the FITID it
        # still carries) are that row's: no row takes them by its fields
        # first; and those it is with the same counterparty, no row takes by
        # a FITID match where one side names no one.
        owned_here: set[uuid.UUID] = set()
        exact_owners: set[uuid.UUID] = set()
        for row in statement_rows.rows:
            fitids = {row.external_id} | {
                str(r.get("external_id")) for r in statement_rows_of(row.raw_data)
            }
            identities = {
                _fitid_identity(row, txn_data, utc_dated_import_ids)
                for fitid in fitids
                for txn_data in by_fitid.get(fitid or "", ())
            }
            if True in identities:
                exact_owners.add(row.id)
            if identities - {None}:
                owned_here.add(row.id)

        def same_counterparty(a: TransactionImport, b: TransactionImport) -> bool:
            # One parser read both rows: a name on one and none on the other
            # is a difference, not a gap. With no name on either, the text is
            # all that tells two merchants apart.
            if not (a.payee_raw or b.payee_raw):
                return a.description == b.description
            return (a.payee_raw or "").casefold() == (b.payee_raw or "").casefold()

        def fields_of(txn_data: TransactionImport) -> tuple:
            return (txn_data.date, txn_data.type, _cents(txn_data.amount), txn_data.description)

        claimed: set[uuid.UUID] = set()
        entries: list[int] = []  # rows neither held nor repeats, in file order
        repeatable: dict[tuple, int] = {}  # FITID entries not yet repeated, by fields
        fitid_entries: dict[tuple, list[int]] = {}  # every FITID entry, by fields
        pending_repeats: list[int] = []  # rows without a FITID that may repeat one
        seen_fitids: dict[str, list[TransactionImport]] = {}
        for index, txn_data in enumerate(included):
            if txn_data.external_id:
                # A repeat of an earlier row of the file is that row, whatever
                # the account holds (an adopted row matched by its fields, say).
                earlier_rows = seen_fitids.setdefault(txn_data.external_id, [])
                repeats = any(
                    earlier.date == txn_data.date
                    and earlier.type == txn_data.type
                    and _cents(earlier.amount) == _cents(txn_data.amount)
                    and same_counterparty(earlier, txn_data)
                    for earlier in earlier_rows
                )
                earlier_rows.append(txn_data)
                if repeats:
                    in_file_repeat.add(index)
                    continue
            held = statement_rows.duplicate_of(
                txn_data, utc_dated_import_ids, claimed, owned_here, exact_owners
            )
            if held is not None:
                skip_against[index] = held
                claimed.add(held.id)
                continue
            if not txn_data.external_id and repeatable.get(fields_of(txn_data)):
                repeatable[fields_of(txn_data)] -= 1
                pending_repeats.append(index)
                in_file_repeat.add(index)
                continue
            entries.append(index)
            if txn_data.external_id:
                repeatable[fields_of(txn_data)] = repeatable.get(fields_of(txn_data), 0) + 1
                fitid_entries.setdefault(fields_of(txn_data), []).append(index)

        # Entries the account holds under the name they got before. The name of
        # one before can be the name of another now, which then took its row
        # above: that one moves to another row under one of its own names,
        # along the shortest way to a free row. A name that leads to none is
        # not tried again.
        def names_of(txn_data: TransactionImport) -> list[tuple]:
            if txn_data.external_id:
                return []
            names = {txn_data.description, txn_data.previous_description or txn_data.description}
            return [(*fields_of(txn_data)[:3], name) for name in sorted(names)]

        renamed = any(txn_data.previous_description for txn_data in included)
        held_as: dict[tuple, list[Transaction]] = {}
        for row in statement_rows.rows if renamed else ():
            if row.id not in owned_here:
                # Rows from before the original description was kept have only
                # the displayed one.
                for name in {row.description, row.original_description or row.description}:
                    held_as.setdefault((row.date, row.type, _cents(row.amount), name), []).append(row)
        holder_of = {row.id: index for index, row in skip_against.items()}
        dead_ends: set[tuple] = set()
        for index in entries if renamed else ():
            reached: dict[tuple, Optional[tuple[tuple, Transaction]]] = {
                key: None for key in names_of(included[index]) if key not in dead_ends
            }
            queue = deque(reached)
            free_row: Optional[Transaction] = None
            while queue and free_row is None:
                key = queue.popleft()
                for row in held_as.get(key, ()):
                    if row.id not in holder_of:
                        free_row = row
                        break
                    for other in names_of(included[holder_of[row.id]]):
                        if other not in reached and other not in dead_ends:
                            reached[other] = (key, row)
                            queue.append(other)
            if free_row is None:
                dead_ends.update(reached)
                continue
            claimed.add(free_row.id)
            while (step := reached[key]) is not None:
                key, taken = step
                mover = holder_of[taken.id]
                skip_against[mover], holder_of[free_row.id] = free_row, mover
                free_row = taken
            skip_against[index], holder_of[free_row.id] = free_row, index
        entries = [index for index in entries if index not in skip_against]

        synced_pool = [
            row
            for row in statement_rows.rows
            if row.source in _SYNCED_SOURCES and row.id not in claimed
        ]
        candidates: dict[int, list[tuple[int, Transaction]]] = {}
        is_card = account is not None and account.type == "credit_card"

        async def find_candidates(index: int) -> None:
            txn_data = included[index]
            found = candidates[index] = []
            for row in synced_pool:
                if row.type != txn_data.type or _cents(row.amount) != _cents(txn_data.amount):
                    continue
                distance = abs((row.date - txn_data.date).days)
                if distance > _MATCH_REACH_DAYS:
                    continue
                if txn_data.external_id and statement_rows_of(row.raw_data):
                    continue
                if await find_unique_transaction_match(
                    session,
                    account_id,
                    txn_data,
                    _SYNCED_SOURCES,
                    candidates=[row],
                    card=is_card,
                ):
                    found.append((distance, row))
            found.sort(key=lambda pair: pair[0])

        for index in entries:
            await find_candidates(index)

        # Shortest augmenting paths, breadth first and without recursion: a
        # row takes a free copy in reach before it displaces another row onto
        # a farther one.
        copy_of: dict[int, Transaction] = {}
        owner: dict[uuid.UUID, int] = {}

        def pair(starts: list[int]) -> None:
            for reach in range(_MATCH_REACH_DAYS + 1):
                for start in starts:
                    if start in copy_of:
                        continue
                    came: dict[uuid.UUID, int] = {}
                    queue = deque([start])
                    while queue:
                        index = queue.popleft()
                        free = None
                        for distance, row in candidates[index]:
                            if distance > reach:
                                break
                            if row.id in came:
                                continue
                            came[row.id] = index
                            holder = owner.get(row.id)
                            if holder is None:
                                free = row
                                break
                            queue.append(holder)
                        if free is not None:
                            row = free
                            while True:
                                index = came[row.id]
                                previous = copy_of.get(index)
                                owner[row.id] = index
                                copy_of[index] = row
                                if previous is None:
                                    break
                                row = previous
                            break

        # A row without a FITID repeats an earlier FITID entry with its
        # fields that lands, each such entry standing for one repeat. One that
        # takes a synced copy lands nothing to repeat. A row left without an
        # entry to repeat is an entry of its own, and the pairing is redone
        # with it from scratch, so the nearer copy still wins across rows.
        promoted: list[int] = []
        while True:
            copy_of.clear()
            owner.clear()
            pair(sorted(entries + promoted))
            used: set[int] = set()
            fresh: list[int] = []
            for index in pending_repeats:
                if index in promoted:
                    continue
                entry = next(
                    (
                        e
                        for e in fitid_entries.get(fields_of(included[index]), ())
                        if e < index and e not in copy_of and e not in used
                    ),
                    None,
                )
                if entry is None:
                    fresh.append(index)
                else:
                    used.add(entry)
            if not fresh:
                break
            for index in fresh:
                in_file_repeat.discard(index)
                await find_candidates(index)
            promoted += fresh
        skip_against.update(copy_of)
        recorded_by = {i: c for i, c in copy_of.items() if included[i].external_id}
    # A placeholder a row is skipped against stands for that row: a row that
    # lands does not upgrade it, and looks for the next placeholder instead.
    reserved_ids = {row.id for row in skip_against.values()}
    if incoming_pool is not None and reserved_ids:
        incoming_pool.placeholders = [
            pair for pair in incoming_pool.placeholders if pair[0].id not in reserved_ids
        ]

    for index, txn_data in enumerate(included):
        # Resolve currency: CSV value > account currency
        txn_currency = txn_data.currency or account_currency

        if index in in_file_repeat:
            skipped += 1
            continue
        duplicate = skip_against.get(index)
        if duplicate is not None:
            copy = recorded_by.get(index)
            if copy is not None and txn_data.external_id:
                # The synced row now stands for this statement row.
                copy.raw_data = with_statement_row(
                    copy.raw_data,
                    txn_data.external_id,
                    txn_data.date,
                    txn_data.description,
                    payee=txn_data.payee_raw,
                )
            skipped += 1
            continue

        import_payee_id = None
        import_payee_raw = getattr(txn_data, "payee_raw", None)
        if import_payee_raw:
            # The same name finds the same payee: rows of one file repeat
            # their counterparties.
            import_payee_id = payee_ids.get(import_payee_raw)
            if import_payee_id is None:
                import_payee_entity = await get_or_create_payee(
                    session, user_id, import_payee_raw, workspace_id=workspace_id,
                    source="import",
                )
                import_payee_id = payee_ids[import_payee_raw] = import_payee_entity.id

        split_payload = _import_split_payload(txn_data, category_map, ambiguous_names)
        split_category_ids = (
            frozenset(line.category_id for line in split_payload.lines)
            if split_payload is not None
            else None
        )
        user_category_id = txn_data.category_id
        suggested_category_id = txn_data.suggested_category_id
        csv_category_id = (
            category_map.get(txn_data.category_name.strip().lower())
            if txn_data.category_name
            else None
        )
        category_id = (
            None
            if txn_data.force_uncategorized
            else user_category_id or suggested_category_id
        )
        # Seed rules with the file's own category (matching preview in
        # `enrich_with_category_suggestions`) when no explicit/suggested
        # category is set and the row is not split. If no rule sets a category,
        # `incoming.category_id` returns to None so a split recurring bill
        # still takes precedence over the CSV fallback.
        seed_csv_category_id = (
            csv_category_id
            if category_id is None
            and not txn_data.force_uncategorized
            and split_payload is None
            else None
        )

        incoming = Transaction(
            user_id=user_id,
            workspace_id=workspace_id,
            account_id=account_id,
            description=txn_data.description,
            original_description=txn_data.description,
            amount=txn_data.amount,
            date=txn_data.date,
            type=txn_data.type,
            status="posted",
            source=source,
            # Imported rows are new to the person until they review them
            # (issue #636).
            is_read=False,
            import_id=import_log.id,
            external_id=txn_data.external_id,
            currency=txn_currency,
            payee=import_payee_raw,
            payee_id=import_payee_id,
            category_id=category_id,
            notes=getattr(txn_data, "notes", None),
        )
        apply_effective_date(incoming, account)
        preview = await preview_rules_for_transaction(
            session,
            user_id,
            incoming,
            skip_category_rules=txn_data.force_uncategorized or split_payload is not None,
            seed_category_id=seed_csv_category_id,
            split_category_ids=split_category_ids,
            workspace_rules=workspace_rules,
        )
        if preview.category_id is None and not txn_data.force_uncategorized:
            preview.category_id = csv_category_id

        # Normalize a detached candidate before either recurring match. If a
        # generated placeholder already represents this occurrence, upgrade it
        # in place; otherwise link the new row to an active recurring definition.
        placeholder = await recurring_match_service.find_placeholder_for_incoming(
            session,
            account_id,
            txn_data.amount,
            txn_currency,
            txn_data.type,
            txn_data.date,
            preview.description,
            pool=incoming_pool,
            payee_id=preview.payee_id,
        )
        if placeholder and not placeholder.is_ignored:
            from app.services import goal_allocation_service

            if placeholder.goal_allocations:
                await goal_allocation_service.validate_transaction_allocations(
                    session, workspace_id, placeholder
                )
            placeholder.source = source
            placeholder.external_id = txn_data.external_id
            placeholder.import_id = import_log.id
            placeholder.status = "posted"
            # The bill's charge is on the statement file (#15).
            placeholder.is_paid = True
            # The placeholder was generated for the person; the imported charge
            # that replaced it was not reviewed yet (issue #636). Duplicates
            # above are skipped before this point, so they keep their state.
            placeholder.is_read = False
            # The rules already ran, against the incoming charge, to build
            # `preview`. Fold that result in rather than re-running them
            # against the placeholder: its description is the recurring
            # definition's own wording, so conditions written for the bank's
            # text would no longer match. Everything the user can already see
            # wins, the charge only fills what is still empty, and only its
            # provenance is recorded outright.
            placeholder.original_description = txn_data.description
            if txn_data.external_id:
                # It keeps the bill's payee: the statement row it now stands
                # for is recorded, so importing the file again finds it.
                placeholder.raw_data = with_statement_row(
                    placeholder.raw_data,
                    txn_data.external_id,
                    txn_data.date,
                    txn_data.description,
                    payee=txn_data.payee_raw,
                )
            # A bill kept in a foreign currency is answered by a charge in
            # the account's own (#1073): the row takes the charged currency.
            expected_currency = placeholder.currency
            currency_changed = placeholder.currency != txn_currency
            placeholder.currency = txn_currency
            amount_changed = (
                as_stored_amount(Decimal(str(placeholder.amount)))
                != as_stored_amount(Decimal(str(txn_data.amount)))
            )
            if amount_changed or txn_data.fx_rate or currency_changed:
                # Matched under a tolerance, or the file says what the charge
                # cost in the primary currency: the row now stands for what was
                # actually charged, not for what the bill expected.
                expected_amount = placeholder.amount
                placeholder.amount = txn_data.amount
                # A conversion typed for the placeholder's expected amount or
                # currency no longer holds once the imported charge replaces it
                # (ADR 0031, #1796).
                placeholder.amount_primary_typed = None
                placeholder.amount_primary_typed_currency = None
                if currency_changed:
                    # The stamp on the row was made from the bill's currency.
                    # Keeping it through a rate lookup that finds nothing
                    # would publish a conversion of an amount that never
                    # moved (#1073); clearing it leaves an honest "not
                    # converted" until a rate lands.
                    placeholder.amount_primary = None
                    placeholder.fx_rate_used = None
                    placeholder.amount_account = None
                    placeholder.amount_account_source = None
                # The file's rate is a reporting value: the account amount
                # moves only with the charge itself.
                charge_changed = amount_changed or currency_changed
                if txn_data.fx_rate:
                    placeholder.fx_rate_used = txn_data.fx_rate
                    placeholder.amount_primary = bounded_conversion(
                        _cents(txn_data.amount * txn_data.fx_rate)
                    )
                    await stamp_account_amount(
                        session, placeholder, recompute=charge_changed
                    )
                else:
                    await stamp_primary_amount(
                        session, user_id, placeholder, restamp_account=charge_changed
                    )
                # A split placeholder keeps its split, resized, and a linked
                # one its payouts.
                await category_line_service.rescale_lines(session, placeholder, expected_amount)
                await asset_income_service.follow_takeover(
                    session, placeholder, expected_amount, expected_currency
                )
            placeholder_split = (
                _import_split_payload(txn_data, category_map, ambiguous_names)
                if placeholder.category_id is None and not placeholder.has_category_lines
                else None
            )
            if placeholder_split is not None:
                # An uncategorized placeholder takes the split the file
                # carries, as a new row would.
                try:
                    async with session.begin_nested():
                        await category_line_service.replace_lines(
                            session, placeholder, placeholder_split
                        )
                except ValueError:
                    await session.refresh(placeholder)
            if placeholder.category_id is None and not placeholder.has_category_lines:
                placeholder.category_id = preview.category_id
            if import_payee_raw and not placeholder.payee:
                placeholder.payee = import_payee_raw
            if placeholder.payee_id is None:
                placeholder.payee_id = preview.payee_id
            placeholder.notes = merge_notes(placeholder.notes, preview.notes)
            if preview.is_ignored:
                placeholder.is_ignored = True
            if preview.hide_from_dashboard:
                placeholder.hide_from_dashboard = True
            if placeholder.goal_allocations:
                try:
                    await goal_allocation_service.validate_transaction_allocations(
                        session, workspace_id, placeholder
                    )
                except ValueError:
                    await goal_allocation_service.clear_transaction_allocations(
                        session, workspace_id, placeholder
                    )
            if placeholder.recurring_transaction_id:
                bill = await session.scalar(select(RecurringTransaction).where(
                    RecurringTransaction.id == placeholder.recurring_transaction_id,
                    RecurringTransaction.workspace_id == workspace_id,
                ))
                if bill is not None:
                    await recurring_match_service.follow_last_amount(
                        session, bill, placeholder, matched_payee_id=preview.payee_id,
                        paid_on=txn_data.date,
                    )
            carry_deferred_actions(preview, placeholder)
            upgraded.append(placeholder)
            imported += 1
            continue

        recurring_link = await recurring_match_service.find_bill_for_incoming(
            session,
            user_id,
            account_id,
            txn_data.amount,
            txn_currency,
            txn_data.type,
            txn_data.date,
            preview.description,
            pool=incoming_pool,
            payee_id=preview.payee_id,
        )
        incoming.recurring_transaction_id = (
            recurring_link.id if recurring_link else None
        )
        if txn_data.fx_rate:
            incoming.fx_rate_used = txn_data.fx_rate
            incoming.amount_primary = bounded_conversion(
                _cents(txn_data.amount * txn_data.fx_rate)
            )

        # Written with the rest of the batch at the next flush rather than
        # one INSERT per row; the id is set here, since the lookups below
        # read it.
        incoming.id = uuid.uuid4()
        session.add(incoming)
        if recurring_link is not None:
            recurring_match_service.advance_past(recurring_link, txn_data.date)

        await apply_rules_to_transaction(
            session,
            user_id,
            incoming,
            # A split brought back from an export keeps its categories; rules
            # never categorize a split row.
            skip_category_rules=txn_data.force_uncategorized or split_payload is not None,
            seed_category_id=seed_csv_category_id,
            split_category_ids=split_category_ids,
            workspace_rules=workspace_rules,
        )
        if split_payload is not None:
            try:
                async with session.begin_nested():
                    await category_line_service.replace_lines(session, incoming, split_payload)
            except ValueError:
                # The parts no longer fit (an ignored category, a rule that
                # ignored the row): keep the transaction, uncategorized.
                await session.refresh(incoming)
        elif incoming.category_id is None and not txn_data.force_uncategorized:
            if recurring_link is not None:
                # A split bill hands its parts to the charge it claims.
                await category_line_service.apply_template_split(session, incoming, recurring_link)
            if incoming.category_id is None and not incoming.has_category_lines:
                incoming.category_id = csv_category_id

        if recurring_link is not None:
            await recurring_match_service.follow_last_amount(session, recurring_link, incoming)

        if txn_data.fx_rate:
            await stamp_account_amount(session, incoming)
        else:
            await stamp_primary_amount(session, user_id, incoming)

        imported += 1
        landed.append(incoming)

    # Update import log with actual imported count
    import_log.transaction_count = imported

    # Invoices last, and as one batch. Unlike the recurring match above:
    # which upgrades a placeholder in place and so must happen before the
    # row is written: settling an invoice creates an allocation pointing
    # at a transaction, which has to exist first.
    await reconciliation_service.match_incoming(session, workspace_id, landed)

    # Two files that carry the two legs of one transfer land as a pair, just
    # as rows from a connection do (#1802). Every row this import created is
    # a candidate, so the rule still holds: a pair needs one leg that just
    # arrived, and two rows already in the books are never linked on the
    # strength of a third one being imported.
    if landed or upgraded:
        await detect_transfer_pairs(
            session, workspace_id, candidate_ids=[tx.id for tx in (*landed, *upgraded)]
        )
    # Shared only now, so a row the step above paired as a transfer is not.
    await settle_rows_by_rule(session, [*landed, *upgraded])

    # Anything that has to land with the rows (a document read marked as
    # imported) is written into this same commit.
    if before_commit is not None:
        await before_commit(import_log.id)
    import_log_id = import_log.id
    await session.commit()
    # After the commit, so the run reads what this import wrote (ADR 0077).
    if imported:
        recurring_detection_service.queue_detection(
            workspace_id, [account_id], "import", import_log_id
        )
    return imported, skipped, excluded_count, import_log_id

# Excel error tokens (#DIV/0!, #N/A, #VALUE!, #REF!, #NAME?, #NUM!, #NULL!, etc.)
# must not be stripped by _AMOUNT_EDGE_LEADING/_TRAILING into a number like "0".
_EXCEL_ERROR_VALUE = re.compile(r"^#[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9_/]*[!?]?$")
# Currency symbols and ISO codes around a number ("R$", "$", "NGN ", " EUR").
_AMOUNT_EDGE_LEADING = re.compile(r'^[^\d\-+(),.]+')
_AMOUNT_EDGE_TRAILING = re.compile(r'[^\d\-+(),.]+$')
_COMMA_DECIMAL_TAIL = re.compile(r',\d{1,2}$')
_DOT_DECIMAL_TAIL = re.compile(r'\.\d{1,2}$')
_COMMA_THOUSANDS = re.compile(r'^\d{1,3}(,\d{3})+$')
_ZERO_COMMA_DECIMAL = re.compile(r'^0,\d+$')
_DR_CR_SUFFIX = re.compile(r'(?i)(?<![a-z])(dr|cr)\.?$')
# U+2212 minus, U+2012 figure dash, U+2013 en dash, U+FE63 small and
# U+FF0D fullwidth hyphen-minus: spreadsheet exports use them as a minus.
_UNICODE_MINUS = str.maketrans({c: '-' for c in '\u2212\u2012\u2013\ufe63\uff0d'})


def _strip_amount_decorations(amount_str: str) -> tuple[str, bool]:
    """Remove currency symbols, codes, whitespace and sign markers.

    Returns the bare number and whether it was negative. A leading minus
    (ASCII or a Unicode minus sign), accounting parentheses, e.g. "(12.50)",
    or a trailing "DR" mark a negative amount; a trailing "CR" marks a
    positive one.
    """
    s = re.sub(r"[\s'\u00a0\u202f]", "", amount_str).translate(_UNICODE_MINUS)
    if _EXCEL_ERROR_VALUE.match(s):
        return "", False
    # A standalone DR/CR suffix carries the sign, so read it before the edge
    # strip below would drop it as a currency code. Codes such as "XDR" or
    # "CRC" do not match.
    marker = _DR_CR_SUFFIX.search(s)
    if marker:
        s = s[: marker.start()]
    negative = False
    while True:
        before = s
        s = _AMOUNT_EDGE_LEADING.sub("", s)
        s = _AMOUNT_EDGE_TRAILING.sub("", s)
        if len(s) >= 2 and s[0] == "(" and s[-1] == ")":
            negative = not negative
            s = s[1:-1]
        elif s[:1] == "-":
            negative = not negative
            s = s[1:]
        elif s[:1] == "+":
            s = s[1:]
        if s == before:
            if marker:
                negative = marker.group(1).lower() == "dr"
            return s, negative


def infer_decimal_separator(values) -> str | None:
    """Infer the decimal separator used by a whole column of amounts.

    Returns "." or ",", or None when the values give no clear signal, in
    which case normalize_amount falls back to deciding cell by cell.
    """
    votes: set[str] = set()
    comma_thousands = False
    # "0,125" is never a grouped number, so a column with one cannot be read
    # as comma-thousands, even if its other cells look like it ("1,125").
    zero_comma = False
    for raw in values:
        if not raw:
            continue
        s, _ = _strip_amount_decorations(str(raw))
        if not s:
            continue
        if ',' in s and '.' in s:
            votes.add(',' if s.rfind(',') > s.rfind('.') else '.')
        elif _COMMA_DECIMAL_TAIL.search(s):
            votes.add(',')
        elif _DOT_DECIMAL_TAIL.search(s):
            votes.add('.')
        elif _ZERO_COMMA_DECIMAL.match(s):
            zero_comma = True
        elif _COMMA_THOUSANDS.match(s):
            comma_thousands = True
    if len(votes) == 1:
        return votes.pop()
    if not votes and comma_thousands and not zero_comma:
        return '.'
    return None


def normalize_amount(amount_str: str | None, decimal_separator: str | None = None) -> str:
    """
    Normalize monetary string into a standard decimal format compatible with Decimal.

    Currency symbols and codes around the number are dropped, and accounting
    parentheses read as a negative amount. When decimal_separator is known
    for the column ("." or ","), the other separator is treated as grouping;
    otherwise the separator is guessed from the cell alone.

    Example:
        1.442,20 -> 1442.20
        1,442.20 -> 1442.20
        $40.00 -> 40.00
        25,000 (decimal_separator=".") -> 25000
    """
    if not amount_str:
        return ""

    amount_str, negative = _strip_amount_decorations(str(amount_str))
    if not amount_str:
        return ""

    if decimal_separator == ',':
        amount_str = amount_str.replace('.', '').replace(',', '.')
    elif decimal_separator == '.':
        if _ZERO_COMMA_DECIMAL.match(amount_str):
            amount_str = amount_str.replace(',', '.')
        else:
            amount_str = amount_str.replace(',', '')
    elif ',' in amount_str and '.' in amount_str:
        if amount_str.rfind(',') > amount_str.rfind('.'):
            amount_str = amount_str.replace('.', '').replace(',', '.')
        else:
            amount_str = amount_str.replace(',', '')
    elif amount_str.count(',') > 1 and _COMMA_THOUSANDS.match(amount_str):
        # Two or more comma groups and no dot can only be grouping.
        amount_str = amount_str.replace(',', '')
    elif ',' in amount_str:
        amount_str = amount_str.replace(',', '.')

    return f"-{amount_str}" if negative else amount_str


def _import_split_payload(
    txn_data: TransactionImport,
    category_map: dict[str, uuid.UUID],
    ambiguous_names: set[str],
) -> TransactionCategoryLinesInput | None:
    """The category split a CSV row carries, with categories resolved by
    name, or None when it has none, or a category is missing here or shares
    its name with another (the row then imports unsplit rather than
    half-split or split into the wrong category)."""
    lines: list[ImportCategoryLine] = txn_data.category_lines or []
    if len(lines) < 2 or txn_data.force_uncategorized:
        return None
    names = [line.category_name.strip().lower() for line in lines]
    if any(name in ambiguous_names for name in names):
        return None
    resolved = [category_map.get(name) for name in names]
    if any(category_id is None for category_id in resolved):
        return None
    if len(set(resolved)) != len(resolved):
        # Two parts in one category ("Food" and "food"): a split holds each
        # category once.
        return None
    return TransactionCategoryLinesInput(
        share_type="exact",
        lines=[
            TransactionCategoryLineInput(category_id=category_id, amount=line.amount)
            for category_id, line in zip(resolved, lines)
            if category_id is not None
        ],
    )
