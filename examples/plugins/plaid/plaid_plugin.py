"""Plaid bank sync provider plugin for Securo (ADR 0023, ADR 0080).

Connects institutions through Plaid Hosted Link (`oauth_url` / `oauth_exchange`)
and syncs accounts, incremental `/transactions/sync` deltas, credit/loan
`/liabilities/get` terms and statement bills, and `/investments/holdings/get` +
`/investments/transactions/get` positions and trades.

Standard library only: requires no third-party wheels or lockfile. All outbound
requests go strictly to `production.plaid.com` or `sandbox.plaid.com`, honoring
the plugin runner's `HTTPS_PROXY` egress proxy automatically.
"""
from __future__ import annotations

import datetime as dt
import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

PLAID_ENVIRONMENTS: dict[str, str] = {
    "production": "https://production.plaid.com",
    "sandbox": "https://sandbox.plaid.com",
}
_PLAID_API_HOSTS = frozenset(
    (urllib.parse.urlsplit(url).hostname or "").lower() for url in PLAID_ENVIRONMENTS.values()
)
PLAID_API_VERSION = "2020-09-14"
HTTP_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
DEFAULT_DAYS_REQUESTED = 730
MAX_DAYS_REQUESTED = 730
SYNC_PAGE_COUNT = 500
MAX_SYNC_PAGES = 100
MAX_SYNC_TRANSACTIONS = 20_000
MAX_SYNC_REMOVED = 20_000
MAX_SYNC_HOLDINGS = 5_000
MAX_SYNC_TRADES = 20_000
MAX_MUTATION_RETRIES = 3
# Seconds between tries when Plaid rate limits the end of a sign-in.
SIGN_IN_RETRY_WAITS = (1.0, 2.0, 4.0)

# Column bounds matching Securo's contract.py (_fits(whole, places))
_MONEY_LIMIT = Decimal(10) ** 13
_UNITS_LIMIT = Decimal(10) ** 9
_TRADE_LIMIT = Decimal(10) ** 12
_QUANTITY_STEP = Decimal("0.00000001")

# Plaid error codes that require the user to re-authenticate via Hosted Link
# Update Mode or fix their Plaid credentials.
_AUTH_ERROR_CODES = frozenset({
    "ITEM_LOGIN_REQUIRED",
    "ITEM_LOCKED",
    "INVALID_CREDENTIALS",
    "USER_SETUP_REQUIRED",
    "PASSWORD_RESET_REQUIRED",
    "MFA_NOT_SUPPORTED",
    "INSUFFICIENT_CREDENTIALS",
    "ADDITIONAL_CONSENT_REQUIRED",
    "INVALID_ACCESS_TOKEN",
    "USER_PERMISSION_REVOKED",
    "INVALID_API_KEYS",
    "INVALID_CLIENT_ID",
    "ITEM_NOT_FOUND",
    "ITEM_CONCURRENTLY_DELETED",
})

# Plaid error codes indicating an optional product is unavailable or not
# consented for this item/institution — safe to skip when allow_unsupported=True.
_UNSUPPORTED_PRODUCT_CODES = frozenset({
    "PRODUCTS_NOT_SUPPORTED",
    "PRODUCT_NOT_ENABLED",
    "NO_INVESTMENT_ACCOUNTS",
    "NO_LIABILITY_ACCOUNTS",
    "NO_ACCOUNTS",
    "ACCESS_NOT_GRANTED",
    "ADDITIONAL_CONSENT_REQUIRED",
    "INVALID_PRODUCT",
})

# Errors when an existing access_token cannot initialize Update Mode and must
# fall back to creating a fresh Item via Hosted Link.
_UPDATE_MODE_RESET_CODES = frozenset({
    "INVALID_ACCESS_TOKEN",
    "ITEM_NOT_FOUND",
    "ITEM_CONCURRENTLY_DELETED",
    "USER_PERMISSION_REVOKED",
})

# Plaid error codes returned by /item/remove when the Item is definitively gone
# or revoked — treat as already removed (idempotent). INVALID_ACCESS_TOKEN is
# intentionally excluded because Plaid also returns it when a token is sent to
# the wrong environment (e.g. a production token sent to sandbox).
_REMOVED_OK_CODES = frozenset({
    "ITEM_NOT_FOUND",
    "ITEM_CONCURRENTLY_DELETED",
    "USER_PERMISSION_REVOKED",
})

# Plaid error codes when Update Mode rejects additional_consented_products
# (e.g. unsupported region or non-DTM institution); retry Update Mode without it.
_UPDATE_CONSENT_REJECT_CODES = frozenset({
    "INVALID_PRODUCT",
    "INVALID_FIELD",
    "PRODUCTS_NOT_SUPPORTED",
    "PRODUCT_NOT_ENABLED",
})

# Priority order when picking a payee from Plaid's `counterparties` array
# (lower wins; ties preserve Plaid's returned order; unknown types rank last).
_COUNTERPARTY_PRIORITY: dict[str, int] = {
    "merchant": 0,
    "income_source": 1,
    "marketplace": 2,
    "payment_app": 3,
    "payment_terminal": 4,
    "financial_institution": 5,
    "delivery_service": 6,
    "other": 7,
}

_EXPIRED_LINK_CODES = frozenset({
    "INVALID_LINK_TOKEN",
    "LINK_TOKEN_EXPIRED",
    "INVALID_PUBLIC_TOKEN",
})

_VALID_PRODUCTS = frozenset({"transactions", "investments", "liabilities"})
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_LOAN_TERM_RE = re.compile(r"(\d+)[\s-]*(year|yr|month|mo)", re.IGNORECASE)
_PLAID_TOKEN_RE = re.compile(
    r"\b(?:access|public|link)-(?:production|sandbox|development)-[A-Za-z0-9_-]+\b"
)
_SSL_CONTEXT = ssl.create_default_context()

Requester = Callable[[str, dict[str, Any]], dict[str, Any]]


class NeedsAuth(Exception):
    """Credentials or item login require user action in Plaid Link Update Mode."""

    def __init__(self, message: str, *, error_code: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code


class RateLimited(Exception):
    """Plaid rate-limited this request; Securo keeps the connection active and retries later."""


class PlaidAPIError(Exception):
    """Structured error returned by a Plaid API endpoint (never carries secrets)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        error_type: str = "",
        error_code: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.error_code = error_code


def _redact(text: str, *sensitive: Any) -> str:
    cleaned = _PLAID_TOKEN_RE.sub("[REDACTED]", text)
    values = [
        str(val).strip()
        for val in sensitive
        if isinstance(val, str) and len(val.strip()) >= 4
    ]
    for value in sorted(set(values), key=len, reverse=True):
        cleaned = cleaned.replace(value, "[REDACTED]")
    return cleaned


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _quantize_fit(value: Decimal, quantum: Decimal, limit: Decimal) -> Decimal | None:
    try:
        quantized = value.quantize(quantum, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    if not quantized.is_finite() or abs(quantized) >= limit:
        return None
    if quantized == 0:
        return Decimal(0).quantize(quantum)
    return quantized


def _format_decimal_trim(quantized: Decimal) -> str:
    text = f"{quantized:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _money_fit(value: Decimal | None) -> str | None:
    if value is None:
        return None
    quantized = _quantize_fit(value, Decimal("0.01"), _MONEY_LIMIT)
    return f"{quantized:f}" if quantized is not None else None


def _money_str(value: Decimal) -> str:
    formatted = _money_fit(value)
    if formatted is None:
        raise ValueError("monetary value exceeds Securo contract limits")
    return formatted


def _units_fit(
    value: Decimal | None,
    *,
    limit: Decimal = _UNITS_LIMIT,
    step: Decimal = Decimal("0.000001"),
) -> str | None:
    if value is None:
        return None
    quantized = _quantize_fit(value, step, limit)
    return _format_decimal_trim(quantized) if quantized is not None else None


def _units_str(value: Decimal) -> str:
    formatted = _units_fit(value, limit=_UNITS_LIMIT)
    if formatted is None:
        raise ValueError("unit value exceeds Securo contract limits")
    return formatted


def _rate_str(value: Decimal) -> str:
    quantized = _quantize_fit(value, Decimal("0.000001"), Decimal(1000))
    if quantized is None:
        raise ValueError("interest rate exceeds Securo contract limits")
    return _format_decimal_trim(quantized)


def _iso_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()[:10]
    try:
        return dt.date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


_ISO_FRAC_RE = re.compile(r"(\.\d{6})\d+")


def _parse_iso_timestamp(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    raw = _ISO_FRAC_RE.sub(r"\1", raw)
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _day_of_month(value: Any) -> int | None:
    iso = _iso_date(value)
    if not iso:
        return None
    return int(iso[8:10])


def _valid_currency(value: Any) -> str | None:
    if isinstance(value, str):
        code = value.strip().upper()
        if len(code) == 3 and code.isascii() and code.isalpha():
            return code
    return None


def _balances_currency(balances: Any) -> str | None:
    """The currency a Plaid `balances` object states, or None without a usable one."""
    if not isinstance(balances, dict):
        return None
    return _valid_currency(
        balances.get("iso_currency_code") or balances.get("unofficial_currency_code")
    )


def _mask_last4(value: Any) -> str | None:
    if not value:
        return None
    cleaned = "".join(ch for ch in str(value) if ch.isalnum())
    if not cleaned:
        return None
    return cleaned[-4:]


def _valid_isin(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    return cleaned if _ISIN_RE.fullmatch(cleaned) else None


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _bool_config(config: Any, key: str, default: bool = False) -> bool:
    raw = config.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ValueError(f"{key} must be a boolean value (true/false)")


def _parse_csv(raw: Any, default: list[str]) -> list[str]:
    if not raw or not str(raw).strip():
        return list(default)
    items = [part.strip() for part in str(raw).split(",") if part.strip()]
    return items or list(default)


def _country_codes(config: Any) -> list[str]:
    codes = list(dict.fromkeys(c.upper() for c in _parse_csv(config.get("country_codes"), ["US"])))
    invalid = [c for c in codes if not (len(c) == 2 and c.isascii() and c.isalpha())]
    if invalid:
        raise ValueError(
            f"country_codes must be 2-letter ISO country codes (invalid: {', '.join(invalid)})"
        )
    return codes


def _days_requested(config: Any) -> int:
    raw = config.get("days_requested")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_DAYS_REQUESTED
    try:
        days = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError("days_requested must be an integer between 1 and 730") from exc
    return max(1, min(MAX_DAYS_REQUESTED, days))


def _base_url(config: Any) -> str:
    env = str(config.get("environment") or "production").strip().lower()
    if env not in PLAID_ENVIRONMENTS:
        raise ValueError("environment must be 'production' or 'sandbox'")
    return PLAID_ENVIRONMENTS[env]


_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _has_control_or_space(text: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 0x7F for ch in text)


def _validate_api_url(url: str) -> None:
    if not isinstance(url, str) or not url or _has_control_or_space(url):
        raise ValueError("Invalid Plaid API URL")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("Invalid Plaid API URL") from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or "\\" in parts.netloc
        or host not in _PLAID_API_HOSTS
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("Plaid API URL must use https on an allowed Plaid host")


def _is_valid_hosted_link_url(url: Any) -> bool:
    if not isinstance(url, str) or not url or _has_control_or_space(url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and "\\" not in parts.netloc
        and bool(_HOSTNAME_RE.fullmatch(host))
        and (host == "plaid.com" or host.endswith(".plaid.com"))
        and port in (None, 443)
        and parts.username is None
        and parts.password is None
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable HTTP 3xx redirects so POST bodies carrying secrets are never forwarded."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        _NoRedirectHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _default_requester(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    _validate_api_url(url)
    sensitive = (
        payload.get("client_id"),
        payload.get("secret"),
        payload.get("access_token"),
        payload.get("public_token"),
        payload.get("link_token"),
    )
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Plaid-Version": PLAID_API_VERSION,
        },
    )
    opener = _build_opener()
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise RuntimeError("Plaid API response exceeded size limit")
            if not raw_bytes:
                return {}
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise RuntimeError("Plaid API returned an invalid JSON response") from None
            if not isinstance(parsed, dict):
                raise RuntimeError("Plaid API returned a non-object JSON response")
            return parsed
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        raw_body = ""
        try:
            raw_body = exc.read(MAX_ERROR_BYTES).decode("utf-8", errors="replace")
        except OSError:
            pass
        finally:
            try:
                exc.close()
            except OSError:
                pass
        if 300 <= status_code < 400:
            raise RuntimeError(
                f"Plaid API returned an unexpected HTTP {status_code} redirect"
            ) from None
        error_type = ""
        error_code = ""
        display = f"Plaid HTTP {status_code}"
        try:
            parsed = json.loads(raw_body) if raw_body else {}
            if isinstance(parsed, dict):
                error_type = str(parsed.get("error_type") or "")
                error_code = str(parsed.get("error_code") or "")
                msg = parsed.get("display_message") or parsed.get("error_message")
                if msg:
                    display = f"{error_code or f'HTTP {status_code}'}: {msg}"
        except ValueError:
            pass
        raise PlaidAPIError(
            _redact(display, *sensitive),
            status_code=status_code,
            error_type=error_type,
            error_code=error_code,
        ) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(
            _redact(f"Could not reach Plaid API: {exc.reason}", *sensitive)
        ) from None
    except (TimeoutError, http.client.HTTPException, OSError) as exc:
        raise RuntimeError(
            _redact(f"Plaid API network error: {type(exc).__name__}", *sensitive)
        ) from None


def _map_account_type(plaid_type: Any, plaid_subtype: Any) -> str:
    ptype = str(plaid_type or "").strip().lower()
    subtype = str(plaid_subtype or "").strip().lower()
    if ptype == "credit":
        return "credit_card"
    if ptype == "loan":
        return "loan"
    if ptype in ("investment", "brokerage"):
        return "investment"
    if ptype == "depository":
        if subtype in ("savings", "money market", "cd", "hsa"):
            return "savings"
        if subtype in ("paypal", "prepaid", "ebt"):
            return "wallet"
        return "checking"
    return "checking"


def _map_loan_kind(subtype: Any) -> str:
    sub = str(subtype or "").strip().lower()
    if "student" in sub:
        return "student"
    if "mortgage" in sub or "home equity" in sub:
        return "mortgage"
    if "auto" in sub:
        return "auto"
    if "personal" in sub or "consumer" in sub or "line of credit" in sub:
        return "personal"
    return "other"


def _parse_loan_term_months(raw_term: Any) -> int | None:
    if not isinstance(raw_term, str):
        return None
    match = _LOAN_TERM_RE.search(raw_term)
    if not match:
        return None
    count = int(match.group(1))
    unit = match.group(2).lower()
    months = count * 12 if unit.startswith(("year", "yr")) else count
    return months if 1 <= months <= 600 else None



def _map_holding_type(security_type: Any) -> str:
    kind = str(security_type or "").strip().lower()
    if kind == "equity":
        return "stock"
    if kind == "etf":
        return "etf"
    if kind == "mutual fund":
        return "fund"
    if kind == "cryptocurrency":
        return "crypto"
    return "investment"


def _format_provider_category(txn: dict[str, Any]) -> str | None:
    pfc = txn.get("personal_finance_category")
    if isinstance(pfc, dict):
        primary = str(pfc.get("primary") or "").strip()
        detailed = str(pfc.get("detailed") or "").strip()
        if detailed and primary and detailed.startswith(f"{primary}_"):
            detail = detailed[len(primary) + 1 :].strip("_").replace("_", " ").title()
            primary_label = primary.replace("_", " ").title()
            label = f"{primary_label} - {detail}" if detail else primary_label
        elif primary:
            label = primary.replace("_", " ").title()
        elif detailed:
            label = detailed.replace("_", " ").title()
        else:
            label = ""
        if label:
            return label[:100]
    legacy = txn.get("category")
    if isinstance(legacy, list) and legacy:
        label = " - ".join(str(part).strip() for part in legacy if part and str(part).strip())
        if label:
            return label[:100]
    return None


def _pick_counterparty_name(counterparties: Any) -> str:
    if not isinstance(counterparties, list):
        return ""
    best_name = ""
    best_rank = len(_COUNTERPARTY_PRIORITY) + 1
    for cp in counterparties:
        if not isinstance(cp, dict):
            continue
        cp_name = str(cp.get("name") or "").strip()
        if not cp_name:
            continue
        cp_type = str(cp.get("type") or "").strip().lower()
        rank = _COUNTERPARTY_PRIORITY.get(cp_type, len(_COUNTERPARTY_PRIORITY))
        if rank < best_rank:
            best_rank = rank
            best_name = cp_name
            if rank == 0:
                break
    return best_name


def _build_transaction(txn: dict[str, Any]) -> dict[str, Any] | None:
    ext_id = str(txn.get("transaction_id") or "").strip()[:255]
    if not ext_id:
        return None
    raw_amount = _decimal(txn.get("amount"))
    if raw_amount is None:
        return None
    # Plaid sign convention: positive = outflow (debit), negative = inflow (credit).
    txn_type = "credit" if raw_amount < 0 else "debit"
    formatted_amount = _money_fit(raw_amount.copy_abs())
    if formatted_amount is None:
        return None
    txn_date = _iso_date(txn.get("date")) or _iso_date(txn.get("authorized_date"))
    if not txn_date:
        return None

    merchant = str(txn.get("merchant_name") or "").strip()
    name = str(txn.get("name") or "").strip()
    original = str(txn.get("original_description") or "").strip()
    description = ((merchant or name or original or "Transaction")[:500]).strip() or "Transaction"

    counterparty_name = _pick_counterparty_name(txn.get("counterparties"))
    payee = (merchant or counterparty_name or None)
    if payee:
        payee = payee[:200].strip() or None

    # Put the fuller bank statement text in notes when merchant_name shortened description.
    note_source = original or name
    notes = (
        note_source[:1000]
        if note_source and note_source.casefold() != description.casefold()
        else None
    )

    is_pending = bool(txn.get("pending"))
    status = "pending" if is_pending else "posted"
    replaces = str(txn.get("pending_transaction_id") or "").strip()[:255] or None
    if is_pending or replaces == ext_id:
        replaces = None

    record: dict[str, Any] = {
        "external_id": ext_id,
        "description": description,
        "amount": formatted_amount,
        "date": txn_date,
        "type": txn_type,
        "status": status,
    }
    currency = _valid_currency(txn.get("iso_currency_code")) or _valid_currency(
        txn.get("unofficial_currency_code")
    )
    if currency:
        record["currency"] = currency
    if payee:
        record["payee"] = payee
    if notes:
        record["notes"] = notes
    category = _format_provider_category(txn)
    if category:
        record["provider_category"] = category
    if replaces:
        record["replaces_external_id"] = replaces
    return record


class PlaidPlugin:
    """Securo provider plugin for the Plaid API."""

    def __init__(self, requester: Requester | None = None) -> None:
        self._requester: Requester = requester or _default_requester

    def _call_plaid(
        self,
        context: Any,
        endpoint: str,
        body: dict[str, Any],
        *,
        allow_unsupported: bool = False,
    ) -> dict[str, Any] | None:
        client_id = str(context.config.get("client_id") or "").strip()
        secret = str(context.secrets.get("secret") or "").strip()
        if not client_id or not secret:
            raise NeedsAuth("Plaid client_id and secret are required")
        url = f"{_base_url(context.config)}{endpoint}"
        payload = {"client_id": client_id, "secret": secret, **body}
        sensitive = (
            client_id,
            secret,
            body.get("access_token"),
            body.get("public_token"),
            body.get("link_token"),
        )
        try:
            return self._requester(url, payload)
        except PlaidAPIError as exc:
            if exc.status_code == 429 or exc.error_type == "RATE_LIMIT_EXCEEDED":
                raise RateLimited(f"Plaid rate limit reached on {endpoint}") from None
            if allow_unsupported and exc.error_code in _UNSUPPORTED_PRODUCT_CODES:
                return None
            if exc.error_code in _AUTH_ERROR_CODES:
                raise NeedsAuth(
                    f"Plaid sign-in needed ({exc.error_code}); reconnect your institution.",
                    error_code=exc.error_code,
                ) from None
            redacted = _redact(str(exc), *sensitive)
            if redacted != str(exc):
                raise PlaidAPIError(
                    redacted,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                    error_code=exc.error_code,
                ) from None
            raise
        except RuntimeError as exc:
            redacted = _redact(str(exc), *sensitive)
            if redacted != str(exc):
                raise RuntimeError(redacted) from None
            raise

    def _call_sign_in(self, context: Any, endpoint: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """`_call_plaid`, waiting out a rate limit: a sign-in has no next run to retry
        it, and failing here makes the person go through Plaid again."""
        for wait in SIGN_IN_RETRY_WAITS:
            try:
                return self._call_plaid(context, endpoint, body)
            except RateLimited:
                time.sleep(wait)
        return self._call_plaid(context, endpoint, body)

    def _remove_item_best_effort(self, context: Any, access_token: str) -> bool:
        """Best-effort `POST /item/remove` so disconnected or replaced Items stop billing.

        Returns True when Plaid confirms removal or reports the Item is already
        gone/revoked; returns False on transient/auth/network errors without raising.
        """
        token = access_token.strip()
        if not token:
            return False
        try:
            self._call_plaid(context, "/item/remove", {"access_token": token})
            return True
        except NeedsAuth as exc:
            return exc.error_code in _REMOVED_OK_CODES
        except PlaidAPIError as exc:
            return exc.error_code in _REMOVED_OK_CODES
        except (RateLimited, RuntimeError, ValueError):
            return False

    def disconnect(self, params: dict[str, Any], context: Any) -> dict[str, Any]:
        """Remove the Plaid Item best-effort when a connection is deleted in Securo."""
        _ = params
        access_token = str(context.secrets.get("access_token") or "").strip()
        if not access_token:
            return {"removed": False, "skipped": True}
        return {"removed": self._remove_item_best_effort(context, access_token)}

    # ------------------------------------------------------------------
    # Hosted Link sign-in & Update Mode
    # ------------------------------------------------------------------

    @staticmethod
    def _primary_products(config: Any) -> list[str]:
        raw_products = list(
            dict.fromkeys(p.lower() for p in _parse_csv(config.get("products"), ["transactions"]))
        )
        unknown = [p for p in raw_products if p not in _VALID_PRODUCTS]
        if unknown:
            raise ValueError(
                f"Unsupported Plaid product(s): {', '.join(unknown)} "
                "(allowed: investments, liabilities, transactions)"
            )
        return raw_products or ["transactions"]

    @staticmethod
    def _product_enabled(
        config: Any, key: str, product: str, primary_products: list[str]
    ) -> bool:
        return _bool_config(config, key, default=product in primary_products)

    @classmethod
    def _create_products_body(cls, config: Any) -> dict[str, Any]:
        primary_products = cls._primary_products(config)
        enable_investments = cls._product_enabled(
            config, "enable_investments", "investments", primary_products
        )
        enable_liabilities = cls._product_enabled(
            config, "enable_liabilities", "liabilities", primary_products
        )
        if "investments" in primary_products and not enable_investments:
            raise ValueError("products includes 'investments' while enable_investments is false")
        if "liabilities" in primary_products and not enable_liabilities:
            raise ValueError("products includes 'liabilities' while enable_liabilities is false")
        optional_products: list[str] = []
        if enable_investments and "investments" not in primary_products:
            optional_products.append("investments")
        if enable_liabilities and "liabilities" not in primary_products:
            optional_products.append("liabilities")
        extra: dict[str, Any] = {"products": primary_products}
        if optional_products:
            extra["optional_products"] = optional_products
        if "transactions" in primary_products:
            extra["transactions"] = {"days_requested": _days_requested(config)}
        return extra

    @classmethod
    def _update_additional_consented_products(cls, config: Any) -> list[str]:
        primary_products = cls._primary_products(config)
        enable_investments = cls._product_enabled(
            config, "enable_investments", "investments", primary_products
        )
        enable_liabilities = cls._product_enabled(
            config, "enable_liabilities", "liabilities", primary_products
        )
        if "investments" in primary_products and not enable_investments:
            raise ValueError("products includes 'investments' while enable_investments is false")
        if "liabilities" in primary_products and not enable_liabilities:
            raise ValueError("products includes 'liabilities' while enable_liabilities is false")
        consented: list[str] = []
        if enable_investments:
            consented.append("investments")
        if enable_liabilities:
            consented.append("liabilities")
        return consented

    def oauth_url(self, params: dict[str, Any], context: Any) -> dict[str, Any]:
        """Create a Plaid Hosted Link session (new item or Update Mode reconnect)."""
        redirect_uri = str(params.get("redirect_uri") or "").strip()
        oauth_state = str(params.get("state") or "").strip()
        if redirect_uri and oauth_state:
            parts = urllib.parse.urlsplit(redirect_uri)
            query_items = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                if k != "state"
            ]
            query_items.append(("state", oauth_state))
            redirect_uri = urllib.parse.urlunsplit(
                (
                    parts.scheme,
                    parts.netloc,
                    parts.path,
                    urllib.parse.urlencode(query_items),
                    parts.fragment,
                )
            )
        client_user_id = str(context.securo.get("connection_id") or "securo-user")
        client_name = str(context.config.get("client_name") or "Securo").strip() or "Securo"
        country_codes = _country_codes(context.config)

        base_body: dict[str, Any] = {
            "client_name": client_name[:30],
            "language": "en",
            "country_codes": country_codes,
            "user": {"client_user_id": client_user_id},
            "hosted_link": {"completion_redirect_uri": redirect_uri} if redirect_uri else {},
        }

        existing_access_token = str(context.secrets.get("access_token") or "").strip()
        fell_back_to_create = False
        if existing_access_token:
            # Update Mode: fixes ITEM_LOGIN_REQUIRED without creating a new Item.
            # When optional add-ons are opted in, request consent via
            # additional_consented_products so existing Items can unlock them on
            # reconnect without passing `products` (which Plaid rejects in Update Mode).
            additional_consented = self._update_additional_consented_products(context.config)
            update_body: dict[str, Any] = {
                **base_body,
                "access_token": existing_access_token,
            }
            if additional_consented:
                update_body["additional_consented_products"] = additional_consented
            try:
                try:
                    response = self._call_plaid(context, "/link/token/create", update_body) or {}
                except PlaidAPIError as exc:
                    if (
                        "additional_consented_products" not in update_body
                        or exc.error_code not in _UPDATE_CONSENT_REJECT_CODES
                    ):
                        raise
                    plain_update_body = {**base_body, "access_token": existing_access_token}
                    response = (
                        self._call_plaid(context, "/link/token/create", plain_update_body) or {}
                    )
            except NeedsAuth as exc:
                if exc.error_code not in _UPDATE_MODE_RESET_CODES:
                    raise
                if exc.error_code == "USER_PERMISSION_REVOKED":
                    # Per Plaid docs, delete a revoked Item best-effort before a fresh Link flow.
                    self._remove_item_best_effort(context, existing_access_token)
                # The stored access_token is gone, revoked, or from a different Plaid environment;
                # fall back to a fresh Hosted Link session so reconnect isn't deadlocked.
                fell_back_to_create = True
                create_body = {**base_body, **self._create_products_body(context.config)}
                response = self._call_plaid(context, "/link/token/create", create_body) or {}
        else:
            create_body = {**base_body, **self._create_products_body(context.config)}
            response = self._call_plaid(context, "/link/token/create", create_body) or {}

        hosted_url = response.get("hosted_link_url")
        raw_link_token = response.get("link_token")
        link_token = raw_link_token.strip() if isinstance(raw_link_token, str) else ""
        if not _is_valid_hosted_link_url(hosted_url) or not link_token:
            raise RuntimeError("Plaid did not return a valid Hosted Link URL")
        secrets_out: dict[str, Any] = {"pending_link_token": link_token}
        if fell_back_to_create:
            secrets_out["pending_link_mode"] = "create"
        elif "pending_link_mode" in context.secrets:
            secrets_out["pending_link_mode"] = None
        return {
            "url": hosted_url,
            "secrets": secrets_out,
        }

    def oauth_exchange(self, params: dict[str, Any], context: Any) -> dict[str, Any]:
        """Finish a Plaid Hosted Link session via `/link/token/get` and token exchange."""
        raw_params = params.get("params")
        callback_params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if str(callback_params.get("status") or "").lower() == "exited":
            raise RuntimeError("Plaid Link was closed before finishing")

        existing_access_token = str(context.secrets.get("access_token") or "").strip()
        existing_item_id = str(context.secrets.get("item_id") or "").strip()
        pending_link_token = str(context.secrets.get("pending_link_token") or "").strip()
        has_pending_mode = "pending_link_mode" in context.secrets
        pending_link_mode = str(context.secrets.get("pending_link_mode") or "").strip().lower()
        allow_update_completion = bool(existing_access_token) and pending_link_mode != "create"

        sensitive = (
            context.config.get("client_id"),
            context.secrets.get("secret"),
            existing_access_token,
            pending_link_token,
        )

        # When pending_link_token is present, /link/token/get is authoritative so
        # untrusted query parameters cannot bypass an incomplete Hosted Link session.
        public_token = (
            ""
            if pending_link_token
            else str(params.get("code") or callback_params.get("public_token") or "").strip()
        )
        institution_name: str | None = None
        institution_id: str | None = None

        if pending_link_token:
            try:
                token_info = self._call_sign_in(
                    context, "/link/token/get", {"link_token": pending_link_token}
                ) or {}
            except PlaidAPIError as exc:
                if exc.error_code in _EXPIRED_LINK_CODES:
                    raise RuntimeError(
                        "Plaid Hosted Link session expired; start sign-in again."
                    ) from None
                raise
            raw_sessions = token_info.get("link_sessions")
            sessions = raw_sessions if isinstance(raw_sessions, list) else []
            if not sessions:
                raise RuntimeError("Plaid Hosted Link session has not completed yet")
            dict_sessions = [s for s in sessions if isinstance(s, dict)]
            finished_sessions = [
                (idx, s)
                for idx, s in enumerate(dict_sessions)
                if s.get("finished_at")
                or s.get("exit") is not None
                or s.get("on_exit") is not None
                or (
                    isinstance(s.get("results"), dict)
                    and bool(s["results"].get("item_add_results"))
                )
                or isinstance(s.get("on_success"), dict)
            ]
            if finished_sessions:
                min_utc = dt.datetime.min.replace(tzinfo=dt.timezone.utc)

                def _session_sort_key(item: tuple[int, dict[str, Any]]) -> tuple[bool, dt.datetime, int]:
                    idx, sess = item
                    parsed_ts = _parse_iso_timestamp(sess.get("finished_at"))
                    return (parsed_ts is not None, parsed_ts or min_utc, idx)

                finished_sessions.sort(key=_session_sort_key)
                latest = finished_sessions[-1][1]
            else:
                latest = dict_sessions[-1] if dict_sessions else {}
            exit_info = (
                latest.get("exit")
                if latest.get("exit") is not None
                else latest.get("on_exit")
            )
            if exit_info is not None:
                err = exit_info.get("error") if isinstance(exit_info, dict) else None
                if isinstance(err, dict) and err:
                    msg = (
                        err.get("display_message")
                        or err.get("error_message")
                        or "Link exited with error"
                    )
                    raise RuntimeError(_redact(f"Plaid Link failed: {msg}", *sensitive))
                raise RuntimeError("Plaid Link was closed before finishing")

            raw_results = latest.get("results")
            results = raw_results if isinstance(raw_results, dict) else {}
            raw_item_adds = results.get("item_add_results")
            item_adds = raw_item_adds if isinstance(raw_item_adds, list) else []
            if item_adds and isinstance(item_adds[0], dict):
                first = item_adds[0]
                public_token = str(first.get("public_token") or "").strip()
                inst = first.get("institution")
                if isinstance(inst, dict):
                    institution_name = str(inst.get("name") or "").strip() or None
                    institution_id = str(inst.get("institution_id") or "").strip() or None
            elif isinstance(latest.get("on_success"), dict):
                on_success = latest["on_success"]
                public_token = str(on_success.get("public_token") or "").strip()
                meta = on_success.get("metadata")
                inst = meta.get("institution") if isinstance(meta, dict) else None
                if isinstance(inst, dict):
                    institution_name = str(inst.get("name") or "").strip() or None
                    institution_id = str(inst.get("institution_id") or "").strip() or None
            elif allow_update_completion:
                # Update Mode completes without issuing a new public_token.
                if not latest.get("finished_at"):
                    raise RuntimeError("Plaid Update Mode session did not finish")
                secrets_out: dict[str, Any] = {
                    "access_token": existing_access_token,
                    "pending_link_token": None,
                }
                if has_pending_mode:
                    secrets_out["pending_link_mode"] = None
                return {"secrets": secrets_out}

        if not public_token:
            if allow_update_completion:
                raise RuntimeError("Plaid Update Mode could not be verified")
            raise RuntimeError("Plaid Hosted Link did not return a public token")

        try:
            exchanged = self._call_sign_in(
                context, "/item/public_token/exchange", {"public_token": public_token}
            ) or {}
        except PlaidAPIError as exc:
            if exc.error_code in _EXPIRED_LINK_CODES:
                raise RuntimeError(
                    "Plaid Hosted Link session expired; start sign-in again."
                ) from None
            raise
        access_token = str(exchanged.get("access_token") or "").strip()
        item_id = str(exchanged.get("item_id") or "").strip()
        if not access_token:
            raise RuntimeError("Plaid did not return an access token")

        next_state = dict(params.get("connection_state") or {})
        item_replaced = bool(
            (existing_access_token and access_token != existing_access_token)
            or (existing_item_id and item_id and item_id != existing_item_id)
        )
        retire_previous = False
        if item_replaced:
            # Ask Securo to invoke `disconnect` on the previous Item AFTER the
            # replacement secrets commit, so a commit failure keeps the old Item
            # usable instead of revoking it prematurely.
            if existing_access_token and existing_access_token != access_token:
                retire_previous = True
            # A /transactions/sync cursor and cached card balances belong strictly to the previous Item.
            next_state.pop("transactions_cursor", None)
            next_state.pop("credit_card_balances", None)
            next_state.pop("institution_name", None)
            next_state.pop("institution_id", None)
        if institution_name:
            next_state["institution_name"] = institution_name
        if institution_id:
            next_state["institution_id"] = institution_id

        secrets_out = {
            "access_token": access_token,
            "item_id": item_id or None,
            "pending_link_token": None,
        }
        if has_pending_mode:
            secrets_out["pending_link_mode"] = None

        response: dict[str, Any] = {
            "secrets": secrets_out,
            "state": next_state,
        }
        if retire_previous:
            response["retire_previous"] = True
        return response

    # ------------------------------------------------------------------
    # Sync pipeline
    # ------------------------------------------------------------------

    def _resolve_institution(
        self, context: Any, item: dict[str, Any], state: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        inst_id = str(item.get("institution_id") or state.get("institution_id") or "").strip() or None
        inst_name = str(state.get("institution_name") or "").strip() or None
        if inst_id and not inst_name:
            country_codes = _country_codes(context.config)
            try:
                resp = self._call_plaid(
                    context,
                    "/institutions/get_by_id",
                    {"institution_id": inst_id, "country_codes": country_codes},
                    allow_unsupported=True,
                )
                inst = (resp or {}).get("institution")
                if isinstance(inst, dict) and inst.get("name"):
                    inst_name = str(inst["name"]).strip()
            except PlaidAPIError:
                pass
        return inst_id, inst_name

    def _sync_transactions(
        self,
        context: Any,
        access_token: str,
        initial_cursor: str | None,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[str]], str | None, str]:
        """Pull incremental transaction updates from `/transactions/sync`.

        Returns ``(txns_by_account, removed_by_account, next_cursor, status)``
        where ``status`` is ``"ready"``, ``"not_ready"``, or ``"unsupported"``.
        """
        for _attempt in range(MAX_MUTATION_RETRIES):
            cursor = initial_cursor
            txns_by_account: dict[str, dict[str, dict[str, Any]]] = {}
            removed_by_account: dict[str, set[str]] = {}
            total_txns = 0
            total_removed = 0
            pages = 0
            mutation_restarted = False

            while True:
                req: dict[str, Any] = {
                    "access_token": access_token,
                    "count": SYNC_PAGE_COUNT,
                    "options": {
                        "include_original_description": True,
                        "include_personal_finance_category": True,
                    },
                }
                if cursor:
                    req["cursor"] = cursor
                try:
                    resp = self._call_plaid(
                        context, "/transactions/sync", req, allow_unsupported=True
                    )
                except PlaidAPIError as exc:
                    if exc.error_code == "PRODUCT_NOT_READY":
                        return {}, {}, initial_cursor, "not_ready"
                    if exc.error_code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                        mutation_restarted = True
                        break
                    raise
                if resp is None:
                    return {}, {}, initial_cursor, "unsupported"

                pages += 1
                raw_added = resp.get("added")
                raw_modified = resp.get("modified")
                raw_removed = resp.get("removed")
                # A collection that is there but is not a list would read as
                # empty and the cursor would move past what it carried.
                for name, value in (
                    ("added", raw_added),
                    ("modified", raw_modified),
                    ("removed", raw_removed),
                ):
                    if value is not None and not isinstance(value, list):
                        raise RuntimeError(
                            f"Plaid /transactions/sync returned a malformed '{name}' page"
                        )
                page_added = (raw_added if isinstance(raw_added, list) else []) + (
                    raw_modified if isinstance(raw_modified, list) else []
                )
                page_removed = raw_removed if isinstance(raw_removed, list) else []
                next_page_cursor = str(resp.get("next_cursor") or "")
                has_more = bool(resp.get("has_more"))

                if (
                    resp.get("transactions_update_status") == "NOT_READY"
                    and pages == 1
                    and total_txns == 0
                    and total_removed == 0
                    and not page_added
                    and not page_removed
                    and not has_more
                    and not next_page_cursor
                ):
                    return {}, {}, initial_cursor, "not_ready"

                for raw_txn in page_added:
                    if not isinstance(raw_txn, dict):
                        continue
                    acc_id = str(raw_txn.get("account_id") or "").strip()[:255]
                    built = _build_transaction(raw_txn)
                    if not acc_id or built is None:
                        continue
                    ext_id = built["external_id"]
                    bucket = txns_by_account.setdefault(acc_id, {})
                    if ext_id not in bucket:
                        total_txns += 1
                        if total_txns > MAX_SYNC_TRANSACTIONS:
                            raise RuntimeError(
                                f"Plaid /transactions/sync exceeded {MAX_SYNC_TRANSACTIONS} transactions "
                                "in a single sync; keeping previous cursor"
                            )
                    bucket[ext_id] = built
                    for rem_key in (acc_id, "*"):
                        rem_set = removed_by_account.get(rem_key)
                        if rem_set is not None and ext_id in rem_set:
                            rem_set.discard(ext_id)
                            total_removed -= 1

                for rem in page_removed:
                    if not isinstance(rem, dict):
                        continue
                    rem_id = str(rem.get("transaction_id") or "").strip()[:255]
                    if not rem_id:
                        continue
                    acc_id = str(rem.get("account_id") or "").strip()[:255] or "*"
                    if acc_id == "*":
                        for bucket in txns_by_account.values():
                            if rem_id in bucket:
                                del bucket[rem_id]
                                total_txns -= 1
                    elif acc_id in txns_by_account and rem_id in txns_by_account[acc_id]:
                        del txns_by_account[acc_id][rem_id]
                        total_txns -= 1
                    rem_bucket = removed_by_account.setdefault(acc_id, set())
                    if rem_id not in rem_bucket:
                        rem_bucket.add(rem_id)
                        total_removed += 1
                        if total_removed > MAX_SYNC_REMOVED:
                            raise RuntimeError(
                                f"Plaid /transactions/sync exceeded {MAX_SYNC_REMOVED} removed "
                                "transactions in a single sync; keeping previous cursor"
                            )

                if has_more and (not next_page_cursor or next_page_cursor == cursor):
                    raise RuntimeError(
                        "Plaid /transactions/sync returned has_more=True without advancing next_cursor"
                    )
                if has_more and pages >= MAX_SYNC_PAGES:
                    # Never save a mid-pagination cursor: Plaid requires pulling through
                    # has_more=False so the saved cursor remains stable across mutations.
                    raise RuntimeError(
                        f"Plaid /transactions/sync exceeded {MAX_SYNC_PAGES} pages without finishing; "
                        "keeping previous cursor"
                    )
                cursor = next_page_cursor or cursor
                if not has_more:
                    break

            if not mutation_restarted:
                deduped_txns: dict[str, list[dict[str, Any]]] = {}
                for acc_id, rows in txns_by_account.items():
                    posted_ids = {
                        row["external_id"]
                        for row in rows.values()
                        if row.get("status") == "posted"
                    }
                    seen_replaces: set[str] = set()
                    acc_rows: list[dict[str, Any]] = []
                    for row in rows.values():
                        rep = row.get("replaces_external_id")
                        if rep:
                            if rep in seen_replaces or rep in posted_ids:
                                row = {k: v for k, v in row.items() if k != "replaces_external_id"}
                            else:
                                seen_replaces.add(rep)
                        acc_rows.append(row)
                    deduped_txns[acc_id] = acc_rows
                return (
                    deduped_txns,
                    {acc: sorted(ids) for acc, ids in removed_by_account.items()},
                    cursor,
                    "ready",
                )

        raise RuntimeError("Plaid transactions changed repeatedly during pagination; retry on next sync")

    def _fetch_liabilities(
        self, context: Any, access_token: str
    ) -> dict[str, dict[str, Any]]:
        """Fetch `/liabilities/get`, returning ``{account_id: {"kind": ..., "data": ...}}``."""
        try:
            resp = self._call_plaid(
                context,
                "/liabilities/get",
                {"access_token": access_token},
                allow_unsupported=True,
            )
        except PlaidAPIError as exc:
            if exc.error_code == "PRODUCT_NOT_READY":
                return {}
            raise
        if not resp:
            return {}
        raw_liabilities = resp.get("liabilities")
        liabilities = raw_liabilities if isinstance(raw_liabilities, dict) else {}
        by_account: dict[str, dict[str, Any]] = {}
        for kind in ("credit", "student", "mortgage", "loan", "line_of_credit"):
            entries = liabilities.get(kind)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                acc_id = str(entry.get("account_id") or "").strip()[:255]
                if acc_id:
                    by_account[acc_id] = {"kind": kind, "data": entry}
        return by_account

    def _fetch_investments(
        self,
        context: Any,
        access_token: str,
        accounts_by_id: dict[str, dict[str, Any]],
    ) -> tuple[
        list[dict[str, Any]] | None,
        dict[str, Decimal],
        set[str],
        dict[str, dict[str, Any]],
    ]:
        """Fetch investment holdings and trades, returning
        ``(holdings, auto_invested_by_account, incomplete_accounts, balances_by_account)``."""
        try:
            resp = self._call_plaid(
                context,
                "/investments/holdings/get",
                {"access_token": access_token},
                allow_unsupported=True,
            )
        except PlaidAPIError as exc:
            if exc.error_code == "PRODUCT_NOT_READY":
                return None, {}, set(), {}
            raise
        if resp is None:
            return None, {}, set(), {}

        raw_holdings_accounts = resp.get("accounts")
        holdings_balances_by_account: dict[str, dict[str, Any]] = {}
        if isinstance(raw_holdings_accounts, list):
            for raw_acc in raw_holdings_accounts:
                if not isinstance(raw_acc, dict):
                    continue
                h_acc_id = str(raw_acc.get("account_id") or "").strip()[:255]
                h_balances = raw_acc.get("balances")
                # /accounts/get can omit a currency this response has. Take it
                # before reading the holdings: the balance and the check of
                # each holding's currency both depend on it.
                h_info = accounts_by_id.get(h_acc_id)
                h_currency = _balances_currency(h_balances)
                if h_info is not None and h_currency and not h_info["currency_reported"]:
                    h_info["currency"] = h_currency
                    h_info["currency_reported"] = True
                if h_acc_id and isinstance(h_balances, dict) and (
                    _decimal(h_balances.get("current")) is not None
                    or _decimal(h_balances.get("available")) is not None
                ):
                    holdings_balances_by_account[h_acc_id] = h_balances

        raw_securities = resp.get("securities")
        securities: dict[str, dict[str, Any]] = {
            str(s["security_id"]).strip(): s
            for s in (raw_securities if isinstance(raw_securities, list) else [])
            if isinstance(s, dict) and str(s.get("security_id") or "").strip()
        }

        holdings: list[dict[str, Any]] = []
        holding_keys: list[tuple[str, str]] = []
        auto_invested: dict[str, Decimal] = {}
        seen_holding_ids: set[str] = set()
        incomplete_accounts: set[str] = set()
        investment_account_ids = {
            acc_id
            for acc_id, info in accounts_by_id.items()
            if info.get("type") == "investment"
        }

        raw_holdings = resp.get("holdings")
        if not isinstance(raw_holdings, list):
            # Missing or malformed `holdings` (e.g. `holdings: null`) must omit
            # the snapshot instead of emitting `[]` and archiving live positions.
            return None, {}, set(), {}
        for raw in raw_holdings:
            if not isinstance(raw, dict):
                # A malformed row cannot be attributed to an account; omit the
                # snapshot instead of publishing an incomplete or empty list.
                return None, {}, set(), {}
            acc_id = str(raw.get("account_id") or "").strip()[:255]
            if not acc_id:
                return None, {}, set(), {}
            sec_id = str(raw.get("security_id") or "").strip()
            if not sec_id:
                incomplete_accounts.add(acc_id)
                continue
            if acc_id in incomplete_accounts:
                continue
            sec = securities.get(sec_id) or {}
            # Leave cash-equivalent sweep funds inside the investment account's
            # cash balance rather than duplicating them as securities.
            if sec.get("is_cash_equivalent") or str(sec.get("type") or "").strip().lower() == "cash":
                continue

            current_value = _decimal(raw.get("institution_value"))
            formatted_value = _units_fit(current_value, limit=_MONEY_LIMIT)
            if current_value is None or formatted_value is None:
                # A live position without a representable valuation cannot be omitted
                # from that account's snapshot without Securo archiving its existing asset.
                # Mark only this account incomplete so other brokerages on the Item still sync.
                incomplete_accounts.add(acc_id)
                continue
            ext_id = f"{acc_id}:{sec_id}"[:255]
            if ext_id in seen_holding_ids:
                continue
            seen_holding_ids.add(ext_id)

            acc_info = accounts_by_id.get(acc_id) or {}
            acc_currency = acc_info.get("currency") or "USD"
            raw_currency = (
                raw.get("iso_currency_code")
                or raw.get("unofficial_currency_code")
                or sec.get("iso_currency_code")
                or sec.get("unofficial_currency_code")
            )
            if isinstance(raw_currency, str) and raw_currency.strip():
                currency = _valid_currency(raw_currency)
                if currency is None:
                    # Non-ISO 4+ char unofficial codes (e.g. USDT) cannot be
                    # represented by Securo's 3-letter Currency contract; mark
                    # this account incomplete so its live positions are not archived
                    # while complete sibling accounts still sync.
                    incomplete_accounts.add(acc_id)
                    continue
            else:
                currency = acc_currency

            if current_value > 0 and currency != acc_currency:
                # The holding is valued in a different currency from its owning
                # account's gross balance, and the plugin has no FX access to
                # compute an account-currency deduction without double-counting.
                # Isolate the fallback to this account so other brokerages on the
                # same Item keep syncing their holdings and trades.
                incomplete_accounts.add(acc_id)
                continue

            holding_name = (
                str(sec.get("name") or "").strip()
                or str(sec.get("ticker_symbol") or "").strip()
                or sec_id
            )[:255]
            holding: dict[str, Any] = {
                "external_id": ext_id,
                "name": holding_name,
                "type": _map_holding_type(sec.get("type")),
                "currency": currency,
                "current_value": formatted_value,
                "account_external_id": acc_id,
            }
            acc_name = str(acc_info.get("name") or "").strip()
            if acc_name:
                holding["account_name"] = acc_name[:255]
            qty_str = _units_fit(_decimal(raw.get("quantity")), step=_QUANTITY_STEP)
            if qty_str is not None:
                holding["quantity"] = qty_str
            price = _decimal(raw.get("institution_price"))
            if price is not None and price >= 0:
                price_str = _units_fit(price, limit=_TRADE_LIMIT)
                if price_str is not None:
                    holding["unit_price"] = price_str
            cost_basis = _decimal(raw.get("cost_basis"))
            if cost_basis is not None and cost_basis >= 0:
                cost_str = _money_fit(cost_basis)
                if cost_str is not None:
                    holding["purchase_price"] = cost_str
            ticker = str(sec.get("ticker_symbol") or "").strip().upper()[:32]
            if ticker:
                holding["ticker"] = ticker
            isin = _valid_isin(sec.get("isin"))
            if isin:
                holding["isin"] = isin

            holdings.append(holding)
            holding_keys.append((acc_id, sec_id))
            if current_value > 0 and currency == acc_currency:
                auto_invested[acc_id] = auto_invested.get(acc_id, Decimal(0)) + current_value

        accounts_with_holdings = {acc_id for acc_id, _ in holding_keys}
        for acc_id in investment_account_ids:
            if acc_id in holdings_balances_by_account:
                continue
            if acc_id not in accounts_with_holdings:
                # An empty holdings list for this account leaves its positions
                # authoritative (so liquidated positions can be archived) instead
                # of marking the account incomplete.
                continue
            fallback_balances = (accounts_by_id.get(acc_id) or {}).get("balances") or {}
            if _decimal(fallback_balances.get("current")) is not None:
                # /investments/holdings/get reported positions for this account
                # without a usable balance, so do not combine /accounts/get's
                # older gross balance with this response's holdings total; fall
                # back to an explicit incomplete snapshot while preserving
                # available-only cash.
                incomplete_accounts.add(acc_id)

        # Positions that fit one by one can add up past what a deduction can carry.
        # Publishing them without it would count them twice, in the balance too.
        # Only a gross `current` balance gets a deduction; `available` is cash only.
        def _gross_current(acc_id: str) -> bool:
            selected = holdings_balances_by_account.get(acc_id)
            if selected is None:
                selected = (accounts_by_id.get(acc_id) or {}).get("balances") or {}
            return _decimal(selected.get("current")) is not None

        incomplete_accounts.update(
            acc_id
            for acc_id, total in auto_invested.items()
            if _money_fit(total) is None and _gross_current(acc_id)
        )

        if incomplete_accounts:
            if incomplete_accounts - set(accounts_by_id):
                # An incomplete holding belongs to an account absent from /accounts/get,
                # so it cannot be flagged per-account; omit the Item snapshot safely.
                return None, {}, set(), {}
            filtered_holdings: list[dict[str, Any]] = []
            filtered_keys: list[tuple[str, str]] = []
            for holding, key in zip(holdings, holding_keys, strict=True):
                if key[0] not in incomplete_accounts:
                    filtered_holdings.append(holding)
                    filtered_keys.append(key)
            holdings = filtered_holdings
            holding_keys = filtered_keys
            for bad_acc in incomplete_accounts:
                auto_invested.pop(bad_acc, None)

        if len(holdings) > MAX_SYNC_HOLDINGS:
            # Publishing a truncated snapshot would archive positions beyond the cap.
            return None, {}, set(), {}

        if incomplete_accounts and not holdings and investment_account_ids.issubset(incomplete_accounts):
            # Every investment account on the Item has an incomplete snapshot: omit
            # `holdings` completely so Securo retains stored positions across the Item.
            # The balances from the same response are still the freshest known.
            return None, {}, set(), holdings_balances_by_account

        if holdings:
            trades_by_key = self._fetch_investment_trades(
                context, access_token, set(holding_keys)
            )
            if trades_by_key is not None:
                for holding, key in zip(holdings, holding_keys, strict=True):
                    holding["trades"] = trades_by_key.get(key, [])

        return holdings, auto_invested, incomplete_accounts, holdings_balances_by_account

    def _fetch_investment_trades(
        self,
        context: Any,
        access_token: str,
        active_keys: set[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], list[dict[str, Any]]] | None:
        end_date = dt.datetime.now(dt.timezone.utc).date()
        start_date = end_date - dt.timedelta(days=_days_requested(context.config))
        trades_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        seen_ids: set[str] = set()
        offset = 0
        total_trades = 0
        pages = 0

        while True:
            try:
                resp = self._call_plaid(
                    context,
                    "/investments/transactions/get",
                    {
                        "access_token": access_token,
                        "start_date": start_date.isoformat(),
                        "end_date": end_date.isoformat(),
                        "options": {"count": SYNC_PAGE_COUNT, "offset": offset},
                    },
                    allow_unsupported=True,
                )
            except PlaidAPIError as exc:
                if exc.error_code == "PRODUCT_NOT_READY":
                    return None
                raise
            if resp is None:
                return None

            pages += 1
            raw_rows = resp.get("investment_transactions")
            rows = raw_rows if isinstance(raw_rows, list) else []
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                tx_type = str(raw.get("type") or "").strip().lower()
                if tx_type not in ("buy", "sell"):
                    continue
                acc_id = str(raw.get("account_id") or "").strip()[:255]
                sec_id = str(raw.get("security_id") or "").strip()
                ext_id = str(raw.get("investment_transaction_id") or "").strip()[:255]
                trade_date = _iso_date(raw.get("date"))
                if not acc_id or not sec_id or not ext_id or not trade_date:
                    continue
                if active_keys is not None and (acc_id, sec_id) not in active_keys:
                    continue
                if ext_id in seen_ids:
                    continue
                qty = _decimal(raw.get("quantity"))
                price = _decimal(raw.get("price"))
                if qty is None or price is None or price < 0:
                    continue
                qty_quantized = _quantize_fit(qty.copy_abs(), _QUANTITY_STEP, _TRADE_LIMIT)
                price_str = _units_fit(price, limit=_TRADE_LIMIT)
                if qty_quantized is None or qty_quantized <= 0 or price_str is None:
                    continue
                if total_trades >= MAX_SYNC_TRADES:
                    # Omit trades instead of publishing a half-truncated trade ledger.
                    return None
                seen_ids.add(ext_id)
                fee = _decimal(raw.get("fees"))
                trade: dict[str, Any] = {
                    "external_id": ext_id,
                    "kind": tx_type,
                    "date": trade_date,
                    "quantity": _format_decimal_trim(qty_quantized),
                    "price": price_str,
                }
                if fee is not None and fee != 0:
                    fee_str = _money_fit(fee.copy_abs())
                    if fee_str is not None and fee_str != "0.00":
                        trade["fee"] = fee_str
                trades_by_key.setdefault((acc_id, sec_id), []).append(trade)
                total_trades += 1

            offset += len(rows)
            raw_total = resp.get("total_investment_transactions")
            try:
                total_available = int(raw_total) if raw_total is not None else 0
            except (TypeError, ValueError):
                total_available = 0
            if not rows or offset >= total_available:
                break
            if pages >= MAX_SYNC_PAGES:
                return None

        return trades_by_key

    def _apply_liability(
        self,
        account_payload: dict[str, Any],
        liability_entry: dict[str, Any],
        currency: str,
    ) -> None:
        kind = liability_entry["kind"]
        data = liability_entry["data"]

        if kind == "credit" and account_payload["type"] == "credit_card":
            min_pay = _decimal(data.get("minimum_payment_amount"))
            min_pay_str = _money_fit(min_pay) if min_pay is not None and min_pay >= 0 else None
            if min_pay_str is not None:
                account_payload["minimum_payment"] = min_pay_str
            due_day = _day_of_month(data.get("next_payment_due_date"))
            if due_day is not None:
                account_payload["payment_due_day"] = due_day
            close_day = _day_of_month(data.get("last_statement_issue_date"))
            if close_day is not None:
                account_payload["statement_close_day"] = close_day
            stmt_date = _iso_date(data.get("last_statement_issue_date"))
            stmt_balance_str = _money_fit(_decimal(data.get("last_statement_balance")))
            due_date = _iso_date(data.get("next_payment_due_date"))
            if stmt_date and stmt_balance_str is not None and due_date:
                bill: dict[str, Any] = {
                    "external_id": f"plaid-stmt-{account_payload['external_id'][:230]}-{stmt_date}",
                    "due_date": due_date,
                    "total_amount": stmt_balance_str,
                    "currency": currency,
                }
                if min_pay_str is not None:
                    bill["minimum_payment"] = min_pay_str
                account_payload["bills"] = [bill]

        elif kind == "student" and account_payload["type"] == "loan":
            account_payload["loan_kind"] = "student"
            repayment = data.get("repayment_plan")
            plan_type = (
                str(repayment.get("type") or "").strip().lower() or None
                if isinstance(repayment, dict)
                else None
            )
            if plan_type in (None, "standard", "extended standard"):
                account_payload["loan_amortization"] = "price"
            orig_amt = _decimal(data.get("origination_principal_amount"))
            if orig_amt is not None and orig_amt > 0:
                orig_str = _money_fit(orig_amt)
                if orig_str is not None and orig_str != "0.00":
                    account_payload["loan_original_amount"] = orig_str
            rate = _decimal(data.get("interest_rate_percentage"))
            if rate is not None and Decimal(0) <= rate <= Decimal(100):
                account_payload["loan_interest_rate"] = _rate_str(rate)
                account_payload["loan_rate_period"] = "yearly_nominal"
            # Plaid StudentLoan exposes origination/disbursement and expected payoff
            # dates, which include in-school deferment and do not establish first
            # payment date or repayment term; leave those for the user to set.
            due_day = _day_of_month(data.get("next_payment_due_date"))
            if due_day is not None:
                account_payload["payment_due_day"] = due_day
            min_pay = _decimal(data.get("minimum_payment_amount"))
            if min_pay is not None and min_pay >= 0:
                min_pay_str = _money_fit(min_pay)
                if min_pay_str is not None:
                    account_payload["minimum_payment"] = min_pay_str

        elif kind == "mortgage" and account_payload["type"] == "loan":
            account_payload["loan_kind"] = "mortgage"
            account_payload["loan_amortization"] = "price"
            orig_amt = _decimal(data.get("origination_principal_amount"))
            if orig_amt is not None and orig_amt > 0:
                orig_str = _money_fit(orig_amt)
                if orig_str is not None and orig_str != "0.00":
                    account_payload["loan_original_amount"] = orig_str
            interest = data.get("interest_rate") if isinstance(data.get("interest_rate"), dict) else {}
            rate = _decimal(interest.get("percentage"))
            if rate is not None and Decimal(0) <= rate <= Decimal(100):
                account_payload["loan_interest_rate"] = _rate_str(rate)
                account_payload["loan_rate_period"] = "yearly_nominal"
            term = _parse_loan_term_months(data.get("loan_term"))
            if term is not None:
                account_payload["loan_term_months"] = term
            due_day = _day_of_month(data.get("next_payment_due_date"))
            if due_day is not None:
                account_payload["payment_due_day"] = due_day
            next_pmt = _decimal(data.get("next_monthly_payment"))
            if next_pmt is not None and next_pmt >= 0:
                pmt_str = _money_fit(next_pmt)
                if pmt_str is not None:
                    account_payload["minimum_payment"] = pmt_str

        elif kind == "loan" and account_payload["type"] == "loan":
            freq = str(data.get("payment_frequency") or "").strip().lower() or None
            if freq in (None, "monthly"):
                account_payload["loan_amortization"] = "price"
            orig_amt = _decimal(data.get("origination_principal_amount"))
            if orig_amt is not None and orig_amt > 0:
                orig_str = _money_fit(orig_amt)
                if orig_str is not None and orig_str != "0.00":
                    account_payload["loan_original_amount"] = orig_str
            interest = data.get("interest_rate") if isinstance(data.get("interest_rate"), dict) else {}
            rate = _decimal(interest.get("percentage"))
            if rate is not None and Decimal(0) <= rate <= Decimal(100):
                account_payload["loan_interest_rate"] = _rate_str(rate)
                account_payload["loan_rate_period"] = "yearly_nominal"
            raw_term = data.get("loan_term_months")
            term: int | None = (
                int(raw_term)
                if isinstance(raw_term, int) and not isinstance(raw_term, bool) and 1 <= raw_term <= 600
                else None
            )
            if term is not None:
                account_payload["loan_term_months"] = term
            due_day = _day_of_month(data.get("next_payment_due_date"))
            if due_day is not None:
                account_payload["payment_due_day"] = due_day
            next_pmt = _decimal(data.get("next_payment_amount"))
            if next_pmt is not None and next_pmt >= 0:
                pmt_str = _money_fit(next_pmt)
                if pmt_str is not None:
                    account_payload["minimum_payment"] = pmt_str

        elif kind == "line_of_credit":
            due_day = _day_of_month(data.get("next_payment_due_date"))
            if due_day is not None:
                account_payload["payment_due_day"] = due_day
            min_pay = _decimal(data.get("minimum_payment_amount"))
            if min_pay is None:
                min_pay = _decimal(data.get("next_payment_amount"))
            min_pay_str = _money_fit(min_pay) if min_pay is not None and min_pay >= 0 else None
            if min_pay_str is not None:
                account_payload["minimum_payment"] = min_pay_str
            if account_payload["type"] == "loan":
                interest = data.get("interest_rate") if isinstance(data.get("interest_rate"), dict) else {}
                rate = _decimal(interest.get("percentage"))
                if rate is not None and Decimal(0) <= rate <= Decimal(100):
                    account_payload["loan_interest_rate"] = _rate_str(rate)
                    account_payload["loan_rate_period"] = "yearly_nominal"
            elif account_payload["type"] == "credit_card":
                limit = _decimal(data.get("credit_limit"))
                if limit is not None and limit >= 0 and "credit_limit" not in account_payload:
                    limit_str = _money_fit(limit)
                    if limit_str is not None:
                        account_payload["credit_limit"] = limit_str
                close_day = _day_of_month(data.get("last_statement_issue_date"))
                if close_day is not None:
                    account_payload["statement_close_day"] = close_day
                stmt_date = _iso_date(data.get("last_statement_issue_date"))
                stmt_balance_str = _money_fit(_decimal(data.get("last_statement_balance")))
                due_date = _iso_date(data.get("next_payment_due_date"))
                if stmt_date and stmt_balance_str is not None and due_date:
                    bill = {
                        "external_id": f"plaid-stmt-{account_payload['external_id'][:230]}-{stmt_date}",
                        "due_date": due_date,
                        "total_amount": stmt_balance_str,
                        "currency": currency,
                    }
                    if min_pay_str is not None:
                        bill["minimum_payment"] = min_pay_str
                    account_payload["bills"] = [bill]

    @staticmethod
    def _parse_accounts(
        raw_accounts: list[Any],
    ) -> tuple[dict[str, dict[str, Any]], bool, bool, bool]:
        accounts_by_id: dict[str, dict[str, Any]] = {}
        has_txn_accounts = False
        has_liability_accounts = False
        has_investment_accounts = False

        for raw in raw_accounts:
            if not isinstance(raw, dict):
                continue
            acc_id = str(raw.get("account_id") or "").strip()[:255]
            if not acc_id:
                continue
            acc_type = _map_account_type(raw.get("type"), raw.get("subtype"))
            balances = raw.get("balances") if isinstance(raw.get("balances"), dict) else {}
            reported_currency = _balances_currency(balances)
            name = (
                str(raw.get("name") or "").strip()
                or str(raw.get("official_name") or "").strip()
                or "Account"
            )[:255]
            accounts_by_id[acc_id] = {
                "raw": raw,
                "type": acc_type,
                "currency": reported_currency or "USD",
                "currency_reported": reported_currency is not None,
                "name": name,
                "balances": balances,
            }
            if acc_type in ("checking", "savings", "credit_card", "wallet", "loan"):
                has_txn_accounts = True
            if acc_type in ("credit_card", "loan"):
                has_liability_accounts = True
            if acc_type == "investment":
                has_investment_accounts = True

        return accounts_by_id, has_txn_accounts, has_liability_accounts, has_investment_accounts

    def sync(self, params: dict[str, Any], context: Any) -> dict[str, Any]:
        """Run one incremental Plaid sync and return contract v1 records."""
        access_token = str(context.secrets.get("access_token") or "").strip()
        if not access_token:
            raise NeedsAuth("Complete Plaid Hosted Link sign-in before syncing")

        primary_products = self._primary_products(context.config)
        want_liabilities = self._product_enabled(
            context.config, "enable_liabilities", "liabilities", primary_products
        )
        want_investments = self._product_enabled(
            context.config, "enable_investments", "investments", primary_products
        )

        state = dict(params.get("state") or {})
        accounts_resp = self._call_plaid(context, "/accounts/get", {"access_token": access_token}) or {}
        raw_accounts_field = accounts_resp.get("accounts")
        raw_accounts = raw_accounts_field if isinstance(raw_accounts_field, list) else []
        raw_item = accounts_resp.get("item")
        item: dict[str, Any] = raw_item if isinstance(raw_item, dict) else {}
        inst_id, inst_name = self._resolve_institution(context, item, state)
        if inst_id:
            state["institution_id"] = inst_id
        if inst_name:
            state["institution_name"] = inst_name

        (
            accounts_by_id,
            has_txn_accounts,
            has_liability_accounts,
            has_investment_accounts,
        ) = self._parse_accounts(raw_accounts)

        # 1. Incremental transactions via /transactions/sync
        txns_by_account: dict[str, list[dict[str, Any]]] = {}
        removed_by_account: dict[str, list[str]] = {}
        txns_status = "unsupported"
        if has_txn_accounts and "transactions" in primary_products:
            txns_by_account, removed_by_account, next_cursor, txns_status = self._sync_transactions(
                context, access_token, state.get("transactions_cursor")
            )
            delta_account_ids = {
                acc_id for acc_id, rows in txns_by_account.items() if rows
            } | {
                acc_id for acc_id, ids in removed_by_account.items() if acc_id != "*" and ids
            }
            if delta_account_ids - set(accounts_by_id):
                # Refetch /accounts/get once if /transactions/sync surfaced an account
                # not yet present in the earlier snapshot; fail without advancing cursor
                # if any delta account is still absent so rows are never silently lost.
                refetch_resp = (
                    self._call_plaid(context, "/accounts/get", {"access_token": access_token}) or {}
                )
                refetch_raw = refetch_resp.get("accounts")
                (
                    accounts_by_id,
                    has_txn_accounts,
                    has_liability_accounts,
                    has_investment_accounts,
                ) = self._parse_accounts(refetch_raw if isinstance(refetch_raw, list) else [])
                refetch_item = refetch_resp.get("item")
                if isinstance(refetch_item, dict):
                    inst_id, inst_name = self._resolve_institution(context, refetch_item, state)
                    if inst_id:
                        state["institution_id"] = inst_id
                    if inst_name:
                        state["institution_name"] = inst_name
                if delta_account_ids - set(accounts_by_id):
                    raise RuntimeError(
                        "Plaid /transactions/sync referenced account(s) absent from /accounts/get; "
                        "keeping previous cursor"
                    )
            if next_cursor:
                state["transactions_cursor"] = next_cursor
            elif (
                txns_status == "not_ready"
                and not state.get("transactions_cursor")
                and not (has_liability_accounts and want_liabilities)
                and not (has_investment_accounts and want_investments)
            ):
                # Initial history is still being prepared by Plaid; retry next run.
                return {"state": state, "data": None}

        # 2. Credit & loan liabilities (opt-in unless liabilities is a primary product)
        liabilities_by_account: dict[str, dict[str, Any]] = {}
        if has_liability_accounts and want_liabilities:
            liabilities_by_account = self._fetch_liabilities(context, access_token)

        # 3. Investment holdings & trades (opt-in unless investments is a primary product)
        holdings_payload: list[dict[str, Any]] | None = None
        auto_invested_by_account: dict[str, Decimal] = {}
        incomplete_holdings_accounts: set[str] = set()
        holdings_balances_by_account: dict[str, dict[str, Any]] = {}
        if has_investment_accounts and want_investments:
            (
                holdings_payload,
                auto_invested_by_account,
                incomplete_holdings_accounts,
                holdings_balances_by_account,
            ) = self._fetch_investments(context, access_token, accounts_by_id)

        raw_cc_balances = state.get("credit_card_balances")
        prev_cc_balances: dict[str, str] = (
            {str(k): str(v) for k, v in raw_cc_balances.items()}
            if isinstance(raw_cc_balances, dict)
            else {}
        )
        next_cc_balances: dict[str, str] = {}

        wildcard_removed = removed_by_account.get("*", [])
        accounts_payload: list[dict[str, Any]] = []
        total_emitted_removed = 0

        for acc_id, info in accounts_by_id.items():
            raw = info["raw"]
            acc_type = info["type"]
            # Prefer the account balance from /investments/holdings/get for
            # investment accounts so gross balance and holdings total reflect
            # the same Plaid Item snapshot when computing cash residual.
            balances = (
                holdings_balances_by_account[acc_id]
                if acc_type == "investment" and acc_id in holdings_balances_by_account
                else info["balances"]
            )
            currency = info["currency"]
            current_balance = _decimal(balances.get("current"))
            available_balance = _decimal(balances.get("available"))
            balance_unpublished = False
            if acc_type == "credit_card":
                # Never fall back a credit card's debt balance to `available` (free credit).
                if current_balance is not None:
                    balance = current_balance
                    next_cc_balances[acc_id] = _money_str(current_balance)
                else:
                    saved_cc_balance = _decimal(prev_cc_balances.get(acc_id))
                    if saved_cc_balance is not None:
                        balance = saved_cc_balance
                        next_cc_balances[acc_id] = _money_str(saved_cc_balance)
                    else:
                        # Nothing known yet: a published zero would read as no debt.
                        balance = Decimal(0)
                        balance_unpublished = True
            elif acc_type == "investment":
                acc_holdings_incomplete = acc_id in incomplete_holdings_accounts
                if (
                    holdings_payload is not None
                    and not acc_holdings_incomplete
                    and acc_id not in holdings_balances_by_account
                ):
                    # /investments/holdings/get returned an authoritative empty
                    # holdings set for this account without a usable balance;
                    # prefer available cash when reported, else /accounts/get's
                    # known balance, and defer overwriting Securo's stored
                    # balance when Plaid omits both.
                    known_balance = (
                        available_balance
                        if available_balance is not None
                        else current_balance
                    )
                else:
                    known_balance = (
                        current_balance
                        if current_balance is not None
                        else available_balance
                    )
                if known_balance is not None:
                    balance = known_balance
                else:
                    balance = Decimal(0)
                    balance_unpublished = True
            elif current_balance is not None:
                balance = current_balance
            elif available_balance is not None:
                balance = available_balance
            else:
                # Plaid sent no balance at all: a published zero would
                # overwrite the stored one with a figure nobody reported.
                balance = Decimal(0)
                balance_unpublished = True

            entry: dict[str, Any] = {
                "external_id": acc_id,
                "name": info["name"],
                "type": acc_type,
                "balance": _money_str(balance),
                "currency": currency,
            }
            if balance_unpublished:
                entry["balance_published"] = False
            persistent_id = str(raw.get("persistent_account_id") or "").strip()
            if persistent_id:
                entry["stable_external_id"] = persistent_id[:255]
            mask = _mask_last4(raw.get("mask"))
            if mask:
                entry["masked_number"] = mask
            if inst_id:
                entry["institution_external_id"] = inst_id[:255]
            if inst_name:
                entry["institution_name"] = inst_name[:255]

            if acc_type == "credit_card":
                limit = _decimal(balances.get("limit"))
                if limit is not None and limit >= 0:
                    limit_str = _money_fit(limit)
                    if limit_str is not None:
                        entry["credit_limit"] = limit_str
            elif acc_type == "loan":
                entry["loan_kind"] = _map_loan_kind(raw.get("subtype"))
            elif acc_type == "investment":
                acc_holdings_incomplete = acc_id in incomplete_holdings_accounts
                if acc_holdings_incomplete and holdings_payload is not None:
                    entry["holdings_incomplete"] = True
                if current_balance is not None:
                    auto_inv = auto_invested_by_account.get(acc_id)
                    if auto_inv is not None and auto_inv > 0:
                        auto_str = _money_fit(auto_inv)
                        if auto_str is not None:
                            entry["auto_invested_balance"] = auto_str
                    elif (
                        (holdings_payload is None or acc_holdings_incomplete)
                        and current_balance > 0
                    ):
                        # Plaid investment account balances include securities when `current`
                        # is present (`available` is cash only, so never deduct when `current`
                        # is null). When the holdings snapshot is omitted (Item-wide or for
                        # this account due to incomplete valuation or a cross-currency holding),
                        # cap auto_invested_balance at `current` so Securo deducts retained live
                        # holdings without double-counting net worth or pushing cash negative.
                        auto_str = _money_fit(current_balance)
                        if auto_str is not None:
                            entry["auto_invested_balance"] = auto_str

            liability = liabilities_by_account.get(acc_id)
            if liability is not None:
                self._apply_liability(entry, liability, currency)

            # Only report available_credit when current balance is absent AND this
            # response supplies credit_limit (never let Securo subtract a fresh
            # available_credit from a stale stored limit). Also cache the derived
            # debt (`credit_limit - available_credit`) so a later missing-limit
            # response does not revert to an older cached balance.
            if (
                acc_type == "credit_card"
                and current_balance is None
                and "credit_limit" in entry
                and available_balance is not None
                and available_balance >= 0
            ):
                avail_str = _money_fit(available_balance)
                if avail_str is not None:
                    entry["available_credit"] = avail_str
                    derived_str = _money_fit(Decimal(entry["credit_limit"]) - Decimal(avail_str))
                    if derived_str is not None:
                        entry["balance"] = derived_str
                        entry.pop("balance_published", None)
                        next_cc_balances[acc_id] = derived_str

            if acc_type in ("checking", "savings", "credit_card", "wallet", "loan"):
                if txns_status == "ready":
                    acc_txns = txns_by_account.get(acc_id, [])
                    tx_ext_ids = {t["external_id"] for t in acc_txns}
                    acc_removed = [
                        rid
                        for rid in dict.fromkeys([*removed_by_account.get(acc_id, []), *wildcard_removed])
                        if rid not in tx_ext_ids
                    ]
                    total_emitted_removed += len(acc_removed)
                    if total_emitted_removed > MAX_SYNC_REMOVED:
                        raise RuntimeError(
                            f"Plaid /transactions/sync exceeded {MAX_SYNC_REMOVED} removed "
                            "transactions across accounts; keeping previous cursor"
                        )
                    entry["incremental"] = True
                    entry["transactions"] = acc_txns
                    if acc_removed:
                        entry["removed_transaction_ids"] = acc_removed
                elif txns_status == "unsupported":
                    # Transactions not chosen, or not supported by the institution; mark an empty
                    # incremental list so balances/liabilities sync and last_sync_at advances.
                    entry["incremental"] = True
                    entry["transactions"] = []
            else:
                # Investment accounts do not use /transactions/sync (trades travel
                # under holdings); mark an empty incremental list so Securo advances
                # last_sync_at normally.
                entry["incremental"] = True
                entry["transactions"] = []

            accounts_payload.append(entry)

        if next_cc_balances:
            state["credit_card_balances"] = next_cc_balances
        else:
            state.pop("credit_card_balances", None)
        state.pop("investment_balances", None)

        data: dict[str, Any] = {
            "contract": 1,
            "accounts": accounts_payload,
        }
        if holdings_payload is not None:
            data["holdings"] = holdings_payload

        return {"state": state, "data": data}


plugin = PlaidPlugin()
