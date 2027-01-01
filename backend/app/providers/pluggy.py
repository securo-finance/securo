import asyncio
import calendar
import dataclasses
import hashlib
import json
import logging
import re
import time
import unicodedata
from datetime import date, datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal, NamedTuple, Optional
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx

from app.core.config import Settings, get_settings
from app.providers.base import (
    ACCOUNT_READ_KEY,
    AccountData,
    AccountHolder,
    AccrualRate,
    BankProvider,
    BillData,
    BillPaymentData,
    ConnectionData,
    ConnectTokenData,
    HoldingData,
    HoldingTradeData,
    RefreshOutcome,
    ReservedBalanceData,
    TransactionData,
    hash_account_identifier_with_fallbacks,
    mask_last4,
)
from app.providers.pluggy_constants import pluggy_icon_for_compe

logger = logging.getLogger(__name__)

# How long to wait for Pluggy to finish syncing with the bank before giving up
# and reading whatever Pluggy already has. Pluggy docs describe credential
# connectors completing in tens of seconds; we cap at 90s to keep manual sync
# requests bounded.
PLUGGY_REFRESH_TIMEOUT_SECONDS = 90
PLUGGY_REFRESH_POLL_INTERVAL = 3.0

# Item statuses we treat as terminal when polling /items/{id}.
# https://docs.pluggy.ai/docs/item-lifecycle
_PLUGGY_TERMINAL_STATUSES = {
    "UPDATED",
    "LOGIN_ERROR",
    "OUTDATED",
    "WAITING_USER_INPUT",
}

# Pluggy 400 ``codeDescription`` values that genuinely require the user to
# re-authenticate through the widget (MFA path). Every other 400 — items
# under MeuPluggy that can't be PATCHed, transient rate limits, etc. — is
# treated as a soft failure: we fall back to reading whatever Pluggy
# already has rather than punishing the user with a reconnect prompt.
_PLUGGY_REFRESH_USER_ACTION_CODES = {
    "MFA_PARAMERTER_WAS_ALREADY_USED_ERROR",
    "CONNECTOR_REQUIRED_PARAMETER_VALIDATION_ERROR",
}

PLUGGY_API_BASE = "https://api.pluggy.ai"

# Products in an item's ``statusDetail`` whose staleness leaves rows out of
# the sync: transactions for every account, card data for credit cards.
_PARTIAL_PRODUCTS = ("transactions", "creditCards")

# Products an item has to have updated for its read to count as a full one:
# the holdings and the accounts their money goes to.
_FULL_READ_PRODUCTS = ("accounts", "transactions", "investments")


class PartialProducts(NamedTuple):
    """What an item that finished with only part of its data left out
    (issue #2481): the products Pluggy did not update and the warning codes
    it gave for them. Codes only, never Pluggy's messages."""

    products: frozenset[str]
    warning_codes: tuple[str, ...]


def _partial_products(item: object) -> Optional[PartialProducts]:
    """The products an Open Finance item did not update, or None when it
    updated them all. Pluggy marks such an item UPDATED with executionStatus
    PARTIAL_SUCCESS, and ``statusDetail.<product>.isUpdated`` false for each
    product left behind (warning 004: the monthly Open Finance limit)."""
    if not isinstance(item, dict):
        return None
    detail = item.get("statusDetail")
    if not isinstance(detail, dict):
        return None
    products: set[str] = set()
    codes: list[str] = []
    for product in _PARTIAL_PRODUCTS:
        status = detail.get(product)
        if not isinstance(status, dict) or status.get("isUpdated") is not False:
            continue
        products.add(product)
        for warning in status.get("warnings") or []:
            code = warning.get("code") if isinstance(warning, dict) else None
            if isinstance(code, str) and code.strip() and code.strip() not in codes:
                codes.append(code.strip()[:32])
    if not products:
        return None
    return PartialProducts(frozenset(products), tuple(codes))


def _compe_from_transfer_number(transfer_number) -> Optional[str]:
    """Extract the 3-digit COMPE bank code from a Pluggy ``transferNumber``.

    Format is ``"<compe>/<branch>/<account>"`` (e.g. ``"260/0001/06809695-5"``).
    Returns the zero-padded code, or None when absent/unparseable.
    """
    if not isinstance(transfer_number, str) or "/" not in transfer_number:
        return None
    code = transfer_number.split("/", 1)[0].strip()
    return code.zfill(3) if code.isdigit() else None


def _add_months(d: date, months: int) -> date:
    """Advance a date by N months, clamping the day to the target month's length."""
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


# Public, community-maintained mirror of the Bacen (Central Bank) COMPE
# participant registry — free, no API key, no rate limits seen in practice.
# https://brasilapi.com.br/api/banks/v1/{code}
BRASIL_API_BANKS_URL = "https://brasilapi.com.br/api/banks/v1"
_BANK_INFO_CACHE_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days — COMPE codes are static


async def _lookup_bank_info(compe: str) -> Optional[dict]:
    """Best-effort ``{"name", "logo_url"}`` for a COMPE code via BrasilAPI.

    Cached in Redis since a bank's registered name/logo effectively never
    change. A lookup failure (network, cache, anything) must never break
    sync — it just means the affected accounts fall back to the connection's
    own institution fields, same as any Pluggy connection without this hint.

    Gated by ``brasilapi_institution_lookup_enabled``: this is the only place
    a COMPE code leaves the server, so deploys must opt in before any call
    to BrasilAPI is made.
    """
    if not get_settings().brasilapi_institution_lookup_enabled:
        return None

    from app.core.redis import get_redis

    cache_key = f"pluggy:bank_info:{compe}"
    redis_client = None
    try:
        redis_client = await get_redis()
        cached = await redis_client.get(cache_key)
        if cached is not None:
            return json.loads(cached) if cached else None
    except Exception:
        redis_client = None

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{BRASIL_API_BANKS_URL}/{int(compe)}")
            resp.raise_for_status()
            payload = resp.json()
            # `name` (e.g. "BCO XP S.A.") is short, matching the style Pluggy
            # itself uses for account names — `fullName` is the full legal
            # razão social and too long for an institution label.
            name = payload.get("name") or None
            logo_url = payload.get("logo_url") or None
            info = {"name": name, "logo_url": logo_url} if name else None
    except Exception:
        logger.warning(
            "BrasilAPI bank-info lookup failed for COMPE %s", compe, exc_info=True
        )
        return None

    if redis_client is not None:
        try:
            await redis_client.set(
                cache_key, json.dumps(info) if info else "", ex=_BANK_INFO_CACHE_TTL_SECONDS
            )
        except Exception:
            pass
    return info


async def _annotate_institutions(
    raw_accounts: list[dict], accounts: list[AccountData]
) -> None:
    """Tell apart same-subtype accounts that belong to different legal
    institutions under one Pluggy connection.

    Pluggy is normally one institution per connection, but a banking group
    with a brokerage arm (e.g. XP) reports both the bank's checking account
    and the brokerage's settlement account as BANK/CHECKING_ACCOUNT — same
    `type`, no field distinguishes them except the COMPE code embedded in
    `bankData.transferNumber`. When every account of a given `type` in this
    connection shares one COMPE code (the common case: one checking + one
    savings, same bank), nothing is ambiguous and no account is touched.
    Only when a `type` collides across more than one COMPE code do we
    resolve and set the institution_* hint fields — which `_resolve_institution`
    (connection_service.py) turns into an `Institution` row, same mechanism
    SimpleFIN already uses for its own multi-institution connections
    (issue #345).
    """
    codes_by_external_id: dict[str, str] = {}
    codes_by_type: dict[str, set[str]] = {}
    for raw, acc in zip(raw_accounts, accounts):
        code = _compe_from_transfer_number((raw.get("bankData") or {}).get("transferNumber"))
        if not code:
            continue
        codes_by_external_id[acc.external_id] = code
        codes_by_type.setdefault(acc.type, set()).add(code)

    ambiguous_types = {t for t, codes in codes_by_type.items() if len(codes) > 1}
    if not ambiguous_types:
        return

    for acc in accounts:
        if acc.type not in ambiguous_types:
            continue
        code = codes_by_external_id.get(acc.external_id)
        if not code:
            continue
        info = await _lookup_bank_info(code)
        if info:
            acc.institution_external_id = code
            acc.institution_name = info["name"]
            acc.institution_logo_url = info["logo_url"]


def _resolve_connector_logo(connector: dict, accounts: list[dict]) -> Optional[str]:
    """Institution logo URL for a Pluggy connection, or None.

    Real connectors expose the bank logo directly in ``imageUrl`` (e.g.
    Nubank -> ``.../212.svg``). The demo "MeuPluggy" connector returns the
    generic ``sandbox.svg`` placeholder instead — in that case fall back to
    the real bank's icon resolved from an account's COMPE code. If neither is
    available, return None so the frontend shows the account-type icon.
    """
    image = connector.get("imageUrl")
    if image and not image.rstrip("/").endswith("/sandbox.svg"):
        return image
    for acc in accounts:
        compe = _compe_from_transfer_number((acc.get("bankData") or {}).get("transferNumber"))
        icon = pluggy_icon_for_compe(compe)
        if icon:
            return icon
    return None


def _parse_day(value) -> Optional[int]:
    """Extract day-of-month from a Pluggy ISO date string (yyyy-mm-dd or datetime)."""
    if not value:
        return None
    try:
        return int(str(value)[8:10])
    except (ValueError, IndexError):
        return None


def _upper_text(value) -> str:
    """An enum-like payload field, upper-cased. A missing or non-string value
    reads as "" (unknown), so an unexpected field type never aborts the
    holdings refresh."""
    return value.upper() if isinstance(value, str) else ""


_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")


def _holding_currency(inv: dict) -> str:
    """The holding's ISO currency code, or BRL when it is missing or unreadable.

    `Asset.currency` holds three characters, so a non-string or malformed
    code (123, "REAIS") would fail the write and take the sync down with
    it. It reads as missing instead; `_b3_market_ticker` sees the same raw
    value as unknown, so such a holding is not taken as B3-listed and keeps
    the provider's valuation.
    """
    code = inv.get("currencyCode")
    if isinstance(code, str) and _CURRENCY_CODE.match(code.strip().upper()):
        return code.strip().upper()
    return "BRL"


def _decimal_or_none(value) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ValueError, TypeError, InvalidOperation):
        return None


# `AssetValue.gross_amount` is Numeric(15, 6): at most 9 integer digits.
_GROSS_LIMIT = Decimal("1000000000")


def _storable_gross(value) -> Optional[Decimal]:
    """The gross amount, or None when the column can't hold it (even once
    rounded to its 6 decimals); the net amount still records the value."""
    gross = _decimal_or_none(value)
    if gross is None or not gross.is_finite() or abs(gross) >= _GROSS_LIMIT:
        return None
    if abs(gross.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)) >= _GROSS_LIMIT:
        return None
    return gross


def _consolidated_credit_balance_group(
    credit_data: dict, account_balance, currency: str,
) -> Optional[str]:
    balance = _decimal_or_none(account_balance)
    if balance is None:
        return None

    for line in credit_data.get("disaggregatedCreditLimits") or []:
        if not isinstance(line, dict):
            continue
        if str(line.get("consolidationType") or "").upper() != "CONSOLIDADO":
            continue
        if str(line.get("creditLineLimitType") or "").upper() != "LIMITE_CREDITO_TOTAL":
            continue
        used = _decimal_or_none(line.get("usedAmount"))
        if used is None or used != balance:
            continue

        limit = _decimal_or_none(line.get("customizedLimitAmount"))
        if limit is None:
            limit = _decimal_or_none(line.get("limitAmount"))
        if limit is None:
            continue
        identity = {
            "currency": currency,
            "line_name": str(line.get("lineName") or "").upper(),
            "limit": str(limit.normalize()),
            "used": str(used.normalize()),
        }
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()
    return None


def _date_or_none(value) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


_BRAZIL = ZoneInfo("America/Sao_Paulo")


def transaction_day(value: str) -> date:
    """The day a transaction happened in Brazil, from Pluggy's UTC timestamp.

    A purchase at 22:00 in Brasília arrives as 01:00Z of the next day (#2717).
    Midnight UTC stands for a day without a time, so it stays that day.
    """
    day = date.fromisoformat(value[:10])
    if len(value) <= 10:
        return day
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return day
    if moment.tzinfo is None or moment.time().replace(microsecond=0) == datetime.min.time():
        return day
    return moment.astimezone(_BRAZIL).date()


# Fields from Pluggy /investments we promote to HoldingData top-level.
# Everything else is preserved verbatim in `metadata` so we don't lose
# information we might want later (status, rates, issuer, institution,
# nested `metadata` for pensions, etc.) without tying our schema to Pluggy.
_HOLDING_PROMOTED_KEYS = {
    "id", "balance", "currencyCode", "quantity", "value",
    "amountOriginal", "dueDate", "isin", "issueDate",
}

# Pluggy `type` values where `issueDate` equals the user's purchase date.
# For EQUITY/MUTUAL_FUND/ETF, issueDate is when the fund/stock was created
# — potentially years before the user bought in. Using it as purchase_date
# would produce badly-wrong evolution charts, so we skip it for those.
_ISSUE_DATE_IS_PURCHASE_DATE = {"FIXED_INCOME", "COE"}

# Pluggy `subtype` values of the fixed income that grows at its rate until it
# matures: the deposits and notes a bank or a finance company issues. The
# market prices the rest (TREASURY, DEBENTURES, CRI, CRA).
_ACCRUING_SUBTYPES = {"CDB", "LC", "LCI", "LCA", "LF", "LIG"}
# How their interest is counted (`accrual_model.CONVENTIONS`).
_ACCRUAL_CONVENTION = "BR"

# Pluggy `type` values of exchange-traded positions (stocks, units, FIIs,
# BDRs and ETFs): their `quantity` is a share count, their trades replay
# onto it and their `code` is a B3 trading symbol. Fixed income, funds and
# pensions reuse `code` for other identifiers (contract numbers, CNPJs), so
# they are left out.
_EXCHANGE_TRADED_TYPES = {"EQUITY", "ETF"}

# A B3 symbol: a four-character root (letters, or alphanumeric for some ETFs
# such as "B5P2") plus a one- or two-digit class, optionally followed by the
# odd-lot "F" suffix ("PETR4F" trades the same share as "PETR4").
_B3_SYMBOL = re.compile(r"^([A-Z][A-Z0-9]{3}\d{1,2})F?$")


def _asset_type(inv: dict) -> Optional[str]:
    """Securo asset type for an exchange-traded position, else None.

    Stocks, units and BDRs are `stock`, FIIs `fund` and ETFs `etf`, so they
    get their own icon and the market-ticker actions. Every other position
    (fixed income, pensions, mutual funds) keeps the generic `investment`.
    The sync only replaces the generic type, never one the user picked.
    """
    pluggy_type = _upper_text(inv.get("type"))
    if pluggy_type == "ETF":
        return "etf"
    if pluggy_type == "EQUITY":
        # An unexpected (non-string) subtype reads as unknown: a plain stock.
        subtype = inv.get("subtype")
        is_fii = isinstance(subtype, str) and subtype.upper() == "REAL_ESTATE_FUND"
        return "fund" if is_fii else "stock"
    return None


def _b3_market_ticker(inv: dict) -> Optional[str]:
    """Yahoo Finance symbol ("PSSA3.SA") for an exchange-traded B3 holding.

    Returns None whenever the payload does not clearly describe a B3-listed
    position, so a wrong guess never reaches the market-data lookup: the
    holding then stays valued by the provider and the user can link a ticker
    by hand.
    """
    if _upper_text(inv.get("type")) not in _EXCHANGE_TRADED_TYPES:
        return None
    # A non-string currency is unreadable, so the position is not taken as
    # B3-listed: it stays provider-valued instead of failing the refresh.
    currency = inv.get("currencyCode")
    if currency not in (None, "") and _upper_text(currency).strip() != "BRL":
        return None
    code = inv.get("code")
    if not isinstance(code, str):
        return None
    match = _B3_SYMBOL.match(code.strip().upper())
    if match is None:
        return None
    return f"{match.group(1)}.SA"


# Pluggy investment transaction types that move the position. INTEREST
# (dividends, JCP), TAX, TRANSFER and AMORTIZATION rows carry no quantity
# change the ledger can replay, so they stay out of it.
_TRADE_KINDS: dict[str, Literal["buy", "sell"]] = {"BUY": "buy", "SELL": "sell"}


def _finite_decimal_or_none(value) -> Optional[Decimal]:
    """A trade figure as a Decimal, or None when it is missing or unusable.

    NaN and infinities parse (JSON accepts them too) but break comparisons
    and arithmetic: `Decimal("NaN") <= 0` raises. They read as missing, as
    do booleans.
    """
    if isinstance(value, bool):
        return None
    parsed = _decimal_or_none(value)
    return parsed if parsed is not None and parsed.is_finite() else None


# Execution costs in Pluggy's `expenses` breakdown. Income tax and IOF
# withheld are left out: performance is measured on gross (pre-tax) values,
# so a tax is not an investment loss. custodyFee is left out too: custody
# is charged by the period, not by the trade, and BTG fills that entry
# with the brokerage note's net cash (the traded amount plus or minus the
# settlement fee).
_TRADE_FEE_KEYS = (
    "serviceTax",
    "brokerageFee",
    "tradingAssetsNoticeFee",
    "maintenanceFee",
    "settlementFee",
    "clearingFee",
    "stockExchangeFee",
    "operatingFee",
    "other",
)


def _sum_expenses(expenses) -> Decimal:
    """Total fee of a trade from Pluggy's `expenses` breakdown.

    Connectors sign the costs either way (most report them positive, BTG
    negative), so the fee is the size of their sum: a block in either sign
    reads the same, and an entry in the other sign (a rebate) still nets
    out. Only `_TRADE_FEE_KEYS` count; null or unreadable entries and an
    absent block count as zero.
    """
    if not isinstance(expenses, dict):
        return Decimal("0")
    total = Decimal("0")
    for key in _TRADE_FEE_KEYS:
        amount = _finite_decimal_or_none(expenses.get(key))
        if amount is not None:
            total += amount
    return abs(total)


def _build_trade_data(tx: dict) -> Optional[HoldingTradeData]:
    """Map one row of /investments/{id}/transactions to a ledger trade.

    Returns None for rows that are not a buy or a sell, or that lack what a
    trade needs (id, date, a positive quantity, a price). `movementType` is
    not used: Pluggy reports it inverted on some rows.
    """
    tx_type = tx.get("type")
    kind = _TRADE_KINDS.get(tx_type.upper()) if isinstance(tx_type, str) else None
    tx_id = tx.get("id")
    if kind is None or not tx_id:
        return None
    quantity = _finite_decimal_or_none(tx.get("quantity"))
    if quantity is None or quantity <= 0:
        return None
    price = _finite_decimal_or_none(tx.get("value"))
    if price is None:
        amount = _finite_decimal_or_none(tx.get("amount"))
        price = abs(amount) / quantity if amount is not None else None
    if price is None or price < 0:
        return None
    trade_date = _date_or_none(tx.get("tradeDate") or tx.get("date"))
    if trade_date is None:
        return None
    return HoldingTradeData(
        external_id=str(tx_id),
        kind=kind,
        date=trade_date,
        quantity=quantity,
        price=price,
        fee=_sum_expenses(tx.get("expenses")),
    )


def _note_key(trade: HoldingTradeData, expenses) -> Optional[tuple]:
    """Which brokerage note a row's `expenses` block belongs to.

    Pluggy repeats the note's fee total on every execution row of that note,
    across tickers, so rows of one trade date that carry the very same block
    are one note. None when the row has no fee to share.
    """
    if not isinstance(expenses, dict) or _sum_expenses(expenses) == 0:
        return None
    block = tuple(sorted((str(k), str(v)) for k, v in expenses.items()))
    return (trade.date, block)


def _split_note_fees(rows: list[tuple[HoldingTradeData, object]]) -> None:
    """Spread each brokerage note's fee over its rows by traded amount.

    `rows` pairs each trade with the `expenses` block it came with, for every
    exchange-traded position of the item, since one note covers all tickers
    traded that day. Summing the block per row would charge the note once per
    execution. Shares are whole cents (the ledger stores two places): each
    row first gets its exact share rounded down, then the cents left over go
    one each to the rows that lost the most to that rounding, so a note's
    shares add up to exactly its total and none is negative. A total finer
    than a cent leaves its sub-cent residue on the largest row. A note whose
    rows all have a zero price is split by quantity instead, so it is still
    charged once. A row alone in its note keeps its fee.
    """
    notes: dict[tuple, list[HoldingTradeData]] = {}
    for trade, expenses in rows:
        key = _note_key(trade, expenses)
        if key is not None:
            notes.setdefault(key, []).append(trade)

    cent = Decimal("0.01")
    for trades in notes.values():
        if len(trades) < 2:
            continue
        total_fee = trades[0].fee
        weights = [t.quantity * t.price for t in trades]
        total_weight = sum(weights, Decimal("0"))
        if total_weight <= 0:
            # Every row traded at zero price: amounts cannot weigh the note,
            # but quantities (always positive) can.
            weights = [t.quantity for t in trades]
            total_weight = sum(weights, Decimal("0"))
        exact = [total_fee * weight / total_weight for weight in weights]
        shares = [value.quantize(cent, rounding=ROUND_DOWN) for value in exact]
        leftover_cents = int(
            ((total_fee - sum(shares, Decimal("0"))) / cent).to_integral_value(rounding=ROUND_DOWN)
        )
        # Largest rounding loss first; the sort is stable, so ties keep row order.
        order = sorted(range(len(trades)), key=lambda i: exact[i] - shares[i], reverse=True)
        for i in order[:leftover_cents]:
            shares[i] += cent
        largest = max(range(len(trades)), key=lambda i: weights[i])
        shares[largest] += total_fee - sum(shares, Decimal("0"))
        for trade, share in zip(trades, shares):
            trade.fee = share


def _accrual_rate(inv: dict) -> Optional[AccrualRate]:
    """The rate a fixed-income position's own terms state, else None.

    `rateType` is the index, none for a fixed rate, `rate` the percentage of
    it and `fixedAnnualRate` the rate on top, or the whole rate without one.
    One sent but not readable leaves the rate unknown: read as zero, a part of
    it would pass for the whole.
    """
    for sent in (inv.get("rate"), inv.get("fixedAnnualRate")):
        if sent not in (None, "") and _finite_decimal_or_none(sent) is None:
            return None
    rate_type = inv.get("rateType")
    if rate_type is not None and not isinstance(rate_type, str):
        return None
    index = _upper_text(rate_type).strip()
    percent = _finite_decimal_or_none(inv.get("rate")) or Decimal("0")
    annual_rate = _finite_decimal_or_none(inv.get("fixedAnnualRate")) or Decimal("0")
    if not index:
        return AccrualRate(annual_rate) if percent == 0 and annual_rate > 0 else None
    if index in ("CDI", "SELIC"):
        return AccrualRate(annual_rate, index, percent) if percent > 0 else None
    # On a price index `rate` can be the rate on top: only 100 is a percentage of it.
    return AccrualRate(annual_rate, index) if percent == 100 or (percent == 0 and annual_rate > 0) else None


def _build_holding_data(inv: dict) -> HoldingData:
    """Map a Pluggy investment payload to HoldingData.

    `balance` is chosen over `amount` for current value: Pluggy documents
    balance as net of taxes/fees (what a user could actually withdraw),
    while amount is gross. The gross figure is kept in metadata for users
    who care about the distinction.
    """
    current_value = _decimal_or_none(inv.get("balance")) or Decimal("0")
    quantity = _decimal_or_none(inv.get("quantity"))
    pluggy_status = _upper_text(inv.get("status"))
    pluggy_type = _upper_text(inv.get("type"))

    purchase_date: Optional[date] = None
    if pluggy_type in _ISSUE_DATE_IS_PURCHASE_DATE:
        purchase_date = _date_or_none(inv.get("issueDate"))

    metadata = {k: v for k, v in inv.items() if k not in _HOLDING_PROMOTED_KEYS}

    # A fully withdrawn position reports zero (or absent) balance and
    # quantity. When the status is TOTAL_WITHDRAWAL but the same payload
    # still carries a nonzero balance or quantity, the status is stale or
    # transient and the position is still open, so it must not be marked
    # as sold (issue #819). Negative figures count as open too: hiding them
    # would drop a real balance from the user's view.
    position_has_value = current_value != 0 or (quantity is not None and quantity != 0)
    is_withdrawn = pluggy_status == "TOTAL_WITHDRAWAL" and not position_has_value
    ticker = _b3_market_ticker(inv)
    asset_type = _asset_type(inv)
    accrues = pluggy_type == "FIXED_INCOME" and _upper_text(inv.get("subtype")) in _ACCRUING_SUBTYPES

    return HoldingData(
        external_id=str(inv["id"]),
        name=inv.get("name") or "Investment",
        currency=_holding_currency(inv),
        current_value=current_value,
        gross_value=_storable_gross(inv.get("amount")),
        quantity=quantity,
        unit_price=_decimal_or_none(inv.get("value")),
        purchase_price=_decimal_or_none(inv.get("amountOriginal")),
        purchase_date=purchase_date,
        isin=inv.get("isin") or None,
        ticker=ticker,
        ticker_quotable=ticker is not None,
        asset_type=asset_type,
        maturity_date=_date_or_none(inv.get("dueDate")),
        value_date=_date_or_none(inv.get("date")),
        is_withdrawn=is_withdrawn,
        # Pluggy also reports it for investments it could not read.
        withdrawal_needs_proof=is_withdrawn,
        metadata=metadata or None,
        accrual_convention=_ACCRUAL_CONVENTION if accrues else None,
        accrual_rate=_accrual_rate(inv) if accrues else None,
    )


def _build_holding_trade_data(raw: dict) -> Optional[HoldingTradeData]:
    """Map a Pluggy investment transaction to a trade for the on-request
    import (`get_holding_trades`), or None for rows that do not change the
    position (interest, dividends, taxes) or lack what a trade needs.

    Unlike `_build_trade_data` (exchange-traded positions read with the
    holdings), the price comes from the trade's cash `amount`. The fee is
    read the same way (`_sum_expenses`)."""
    trade_id = raw.get("id")
    kind = _TRADE_KINDS.get(str(raw.get("type") or "").upper())
    trade_date = _date_or_none(raw.get("tradeDate") or raw.get("date"))
    quantity = _decimal_or_none(raw.get("quantity"))
    amount = _decimal_or_none(raw.get("amount"))
    if not trade_id or kind is None or trade_date is None or not quantity or quantity <= 0:
        return None
    price = _decimal_or_none(raw.get("value"))
    if amount is not None and amount > 0:
        # `amount` is the exact cash value of the trade; derive the unit
        # price from it so quantity * price reproduces it.
        price = amount / quantity
    if price is None or price <= 0:
        return None
    fee = _sum_expenses(raw.get("expenses"))
    return HoldingTradeData(
        external_id=str(trade_id),
        kind=kind,
        date=trade_date,
        quantity=quantity,
        price=price,
        fee=fee,
    )


def _bill_payments(raw: dict, currency: str) -> Optional[list[BillPaymentData]]:
    """The payments listed on a bill, or None when the bank doesn't send them
    or one can't be read: an incomplete list would replace the stored one."""
    listed = raw.get("payments")
    if not isinstance(listed, list):
        return None
    payments = []
    for item in listed:
        if not isinstance(item, dict):
            return None
        amount = _decimal_or_none(item.get("amount"))
        paid_on = _date_or_none(item.get("paymentDate"))
        if amount is None or not amount.is_finite() or paid_on is None:
            return None
        if amount <= 0:
            continue
        payments.append(
            BillPaymentData(
                amount=amount,
                date=paid_on,
                currency=item.get("currencyCode") or currency,
                external_id=str(item["id"]) if item.get("id") else None,
            )
        )
    return payments


def _build_bill_data(raw: dict) -> Optional[BillData]:
    """Map a Pluggy bill payload to BillData.

    Returns None when required anchors (id, dueDate, totalAmount) are missing
    or unparseable — the caller drops those rows rather than failing the whole
    sync. Negative `totalAmount` is preserved (not abs'd): a negative bill
    means the bank owes the user money, and silently flipping the sign would
    hide that fact in reports.

    Provider-specific extras (financeCharges, allowsInstallments, etc.) survive in `raw_data` and can be promoted to first-class columns
    later if/when the read path actually needs them.
    """
    bill_id = raw.get("id")
    due_date = _date_or_none(raw.get("dueDate"))
    total_amount = _decimal_or_none(raw.get("totalAmount"))
    if not bill_id or due_date is None or total_amount is None:
        return None

    currency = raw.get("totalAmountCurrencyCode") or "BRL"
    return BillData(
        external_id=str(bill_id),
        due_date=due_date,
        total_amount=total_amount,
        currency=currency,
        minimum_payment=_decimal_or_none(raw.get("minimumPaymentAmount")),
        raw_data=raw,
        payments=_bill_payments(raw, currency),
    )


def _reserved_balances(account: dict) -> Optional[list[ReservedBalanceData]]:
    """Reserved/earmarked funds the account holds, or None when unreported.

    Pluggy exposes Mercado Pago cofrinhos and other "saldo reservado" in
    ``bankData.reservedBalances`` without documenting whether they are inside
    ``balance``. They are stored and shown separately, never added to a total
    (ADR 0022).

    None means the collection is unreported or cannot be read in full, so
    stored rows stay as they are. Only an explicitly empty collection means
    there are no active reservations. ``availableAmounts`` carries one entry
    per remuneration band, summed per currency; any unreadable entry or band
    makes the entire collection unknown rather than silently dropping money.
    """
    bank_data = account.get("bankData")
    if not isinstance(bank_data, dict):
        return None
    if bank_data.get("hasReservedBalance") is False:
        return []
    raw = bank_data.get("reservedBalances")
    if not isinstance(raw, list):
        return None
    if not raw:
        return []

    rows: list[ReservedBalanceData] = []
    complete = True
    for entry in raw:
        if not isinstance(entry, dict):
            complete = False
            continue
        identification = entry.get("identification")
        if not isinstance(identification, (str, int)) or isinstance(identification, bool):
            complete = False
            continue
        external_id = str(identification).strip()
        if not external_id:
            complete = False
            continue
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        # One entry per remuneration band: sum them per currency. `remuneration`
        # is display metadata and never adjusts the amount.
        totals: dict[str, Decimal] = {}
        bands = entry.get("availableAmounts")
        if not isinstance(bands, list) or not bands:
            complete = False
            continue
        for band in bands:
            if not isinstance(band, dict):
                complete = False
                continue
            currency = band.get("currencyCode")
            if not isinstance(currency, str) or not currency:
                complete = False
                continue
            amount = _decimal_or_none(band.get("amount"))
            if amount is None or not amount.is_finite() or amount < 0:
                complete = False
                continue
            totals[currency] = totals.get(currency, Decimal(0)) + amount
        for currency, amount in totals.items():
            rows.append(
                ReservedBalanceData(
                    external_id=external_id, name=name, currency=currency, amount=amount
                )
            )

    if not complete or not rows:
        logger.warning(
            "Pluggy reported incomplete reserved balances for account %s; "
            "keeping stored rows",
            account.get("id"),
        )
        return None
    rows.sort(key=lambda r: (r.external_id, r.currency))
    return rows


def _auto_invested_balance(account: dict) -> Decimal:
    """Amount of the account balance that Pluggy has auto-invested.

    Pluggy reports this in ``bankData.automaticallyInvestedBalance`` (for
    example a checking account whose free slot is auto-applied to a CDB).
    The same money is also listed by the provider's investments endpoint,
    so counting it in the cash balance too would count it twice
    (issue #843).
    """
    bank_data = account.get("bankData")
    if not isinstance(bank_data, dict):
        return Decimal(0)
    raw = bank_data.get("automaticallyInvestedBalance")
    if raw is None or isinstance(raw, bool):
        return Decimal(0)
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return Decimal(0)
    return value if value.is_finite() and value >= 0 else Decimal(0)


def _auto_invested_portion(account: dict) -> Decimal:
    """Part of the reported balance that is auto-invested, clamped to [0, balance].

    Pluggy's ``balance`` includes ``bankData.automaticallyInvestedBalance``.
    The provider only reports the portion here; the sync decides whether to
    subtract it (only when a live holding is counted for the account). A malformed
    payload or a non-positive balance yields zero, so the cash balance can
    never turn negative because of this field.
    """
    balance = Decimal(str(account.get("balance", 0)))
    if balance <= 0:
        return Decimal(0)
    return min(_auto_invested_balance(account), balance)


def _usable_connector_id(value: object) -> Optional[str]:
    """Return a stripped non-empty Pluggy connector id string, or None when unusable."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    cid = str(value).strip()
    return cid or None


def _pluggy_institution_scope(
    connector_id: object = None,
    connector_name: object = None,
    acc: Optional[dict] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(institution, sub_institution)`` scope for Pluggy fingerprints.

    Pluggy's ``number`` is a branch/account string with no bank code, so two
    different banks (e.g. Itaú ``1234-56789`` and Bradesco ``1234/5678-9``)
    normalize to identical digits. The primary scope binds the stable Pluggy
    connector identity; when ``bankData.transferNumber`` exposes a COMPE code,
    it is bound as ``sub_institution`` so two distinct COMPE institutions under
    the same connector never share a fingerprint across feeds while a feed that
    omits optional ``transferNumber`` still matches a feed that includes it.
    Falls back to COMPE as the primary scope only when connector metadata is
    unavailable.
    """
    compe = (
        _compe_from_transfer_number((acc.get("bankData") or {}).get("transferNumber"))
        if isinstance(acc, dict)
        else None
    )
    sub_inst = f"compe:{compe}" if compe else None
    cid = _usable_connector_id(connector_id)
    if cid is not None:
        return f"connector:{cid}", sub_inst
    if isinstance(connector_name, str) and connector_name.strip():
        cname = " ".join(connector_name.strip().lower().split())
        if cname and cname != "unknown bank":
            return f"connector_name:{cname}", sub_inst
    if sub_inst:
        return sub_inst, None
    return None, None


def _pluggy_name_fallback_scope(
    connector_id: object = None,
    connector_name: object = None,
) -> Optional[str]:
    """Legacy connector-name scope emitted as a fallback digest when a usable
    ``connector_id`` is also known, allowing accounts initially stored without
    ``connector_id`` to match and upgrade without equating different known IDs."""
    if _usable_connector_id(connector_id) is None:
        return None
    if isinstance(connector_name, str) and connector_name.strip():
        cname = " ".join(connector_name.strip().lower().split())
        if cname and cname != "unknown bank":
            return f"connector_name:{cname}"
    return None


def _credit_card_balance_confirmed_zero(credit_data: dict) -> bool:
    """Whether Pluggy's creditData explicitly confirms zero utilized credit.

    Connectors that publish live card balances also publish ``creditLimit``
    and ``availableCreditLimit``. When the card genuinely owes nothing
    (including after an early payoff whose payment row has not landed in
    /transactions yet), ``availableCreditLimit`` is at least ``creditLimit``.

    Connectors that omit current card balance (e.g. Santander Open Finance,
    issue #1254) send ``balance: 0`` with null limit fields, so this returns
    False and lets sync derive the unpaid card debt from bills and transactions.
    """
    if not isinstance(credit_data, dict):
        return False
    limit = _finite_decimal_or_none(credit_data.get("creditLimit"))
    available = _finite_decimal_or_none(credit_data.get("availableCreditLimit"))
    return (
        limit is not None
        and limit > 0
        and available is not None
        and available >= limit
    )


def _build_account_data(
    acc: dict,
    type_mapper,
    *,
    connector_id: object = None,
    connector_name: object = None,
) -> AccountData:
    """Map a Pluggy account payload to AccountData, including creditData when present."""
    account_type = type_mapper(acc.get("type", ""), acc.get("subtype"))
    raw_credit_data = acc.get("creditData")
    credit_data = raw_credit_data if isinstance(raw_credit_data, dict) else {}

    credit_limit: Optional[Decimal] = None
    statement_close_day: Optional[int] = None
    payment_due_day: Optional[int] = None
    minimum_payment: Optional[Decimal] = None
    card_brand: Optional[str] = None
    card_level: Optional[str] = None
    shared_balance_group: Optional[str] = None

    if account_type == "credit_card" and credit_data:
        raw_limit = credit_data.get("creditLimit")
        if raw_limit is not None:
            credit_limit = Decimal(str(raw_limit))
        statement_close_day = _parse_day(credit_data.get("balanceCloseDate"))
        payment_due_day = _parse_day(credit_data.get("balanceDueDate"))
        raw_min = credit_data.get("minimumPayment")
        if raw_min is not None:
            minimum_payment = Decimal(str(raw_min))
        card_brand = credit_data.get("brand") or None
        card_level = credit_data.get("level") or None
        shared_balance_group = _consolidated_credit_balance_group(
            credit_data, acc.get("balance"), acc.get("currencyCode") or "USD"
        )

    account_currency = acc.get("currencyCode", "USD")
    raw_number = acc.get("number")
    raw_number_str = raw_number if isinstance(raw_number, str) else None
    institution_key, sub_institution_key = _pluggy_institution_scope(
        connector_id=connector_id,
        connector_name=connector_name,
        acc=acc,
    )
    account_fingerprint, fallback_fingerprints = hash_account_identifier_with_fallbacks(
        "pluggy",
        raw_number_str,
        institution=institution_key,
        sub_institution=sub_institution_key,
    )
    fallback_scopes: list[tuple[str, Optional[str]]] = []
    name_fallback_scope = _pluggy_name_fallback_scope(
        connector_id=connector_id,
        connector_name=connector_name,
    )
    if name_fallback_scope:
        fallback_scopes.append((name_fallback_scope, sub_institution_key))
    if sub_institution_key and institution_key != sub_institution_key:
        fallback_scopes.append((sub_institution_key, None))
    for fb_inst, fb_sub in fallback_scopes:
        fb_fp, fb_fallbacks = hash_account_identifier_with_fallbacks(
            "pluggy",
            raw_number_str,
            institution=fb_inst,
            sub_institution=fb_sub,
        )
        extra_fallbacks = tuple(
            fp
            for fp in (fb_fp, *fb_fallbacks)
            if fp and fp != account_fingerprint and fp not in fallback_fingerprints
        )
        if extra_fallbacks:
            fallback_fingerprints = (*fallback_fingerprints, *extra_fallbacks)

    raw_balance = _finite_decimal_or_none(acc.get("balance"))
    balance = raw_balance if raw_balance is not None else Decimal("0")
    balance_published = True
    if account_type == "credit_card" and (
        raw_balance is None
        or (balance == 0 and not _credit_card_balance_confirmed_zero(credit_data))
    ):
        balance_published = False

    return AccountData(
        external_id=acc["id"],
        name=acc["name"],
        type=account_type,
        balance=balance,
        currency=account_currency,
        credit_limit=credit_limit,
        statement_close_day=statement_close_day,
        payment_due_day=payment_due_day,
        minimum_payment=minimum_payment,
        card_brand=card_brand,
        card_level=card_level,
        # Brazil has no IBAN; Pluggy's `number` is the branch/account number
        # (or the card number for credit cards), which serves the same purpose.
        masked_number=mask_last4(raw_number),
        shared_balance_group=shared_balance_group,
        account_fingerprint=account_fingerprint,
        fallback_account_fingerprints=fallback_fingerprints,
        auto_invested_balance=(
            Decimal(0) if account_type == "credit_card" else _auto_invested_portion(acc)
        ),
        reserved_balances=_reserved_balances(acc),
        balance_published=balance_published,
        holder=_account_holder(acc),
    )


def _account_holder(acc: dict) -> Optional[AccountHolder]:
    """Who holds a Pluggy account: its ``owner`` name and ``taxNumber``."""
    name, document = acc.get("owner"), acc.get("taxNumber")
    name = name.strip() if isinstance(name, str) and name.strip() else None
    document = document.strip() if isinstance(document, str) and document.strip() else None
    if name is None and document is None:
        return None
    return AccountHolder(name=name, document=document)


class _PayeeChoice(NamedTuple):
    """A payee name and the document of the same party, when Pluggy sent one."""

    name: Optional[str]
    tax_id_kind: Optional[str] = None
    tax_id_value: Optional[str] = None
    legacy_aliases: tuple[str, ...] = ()


def _merchant_name(txn: dict) -> Optional[str]:
    merchant = txn.get("merchant")
    if not isinstance(merchant, dict):
        return None
    return merchant.get("name") or merchant.get("businessName")


def _fold(text: str) -> str:
    """Lower case without accents: banks write "TRANSFERENCIA" and "Transferência"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


#: Description prefixes before "|" that name the counterparty after it, by the
#: direction they describe. A prefix of the other direction names someone
#: else (or nothing useful), so it is not read.
_TRANSFER_DESCRIPTION_PREFIXES = {
    "credit": frozenset({"transferencia recebida"}),
    "debit": frozenset({"transferencia enviada"}),
}


def _transfer_description_payee(description: object, txn_type: str) -> Optional[str]:
    if not isinstance(description, str) or "|" not in description:
        return None
    prefix, name = description.split("|", 1)
    prefix = " ".join(_fold(prefix).split())
    if prefix not in _TRANSFER_DESCRIPTION_PREFIXES.get(txn_type, frozenset()):
        return None
    name = " ".join(name.split())
    return name or None


#: ``operationTypeAdditionalInfo`` as some banks fill it: the day, the time
#: when there is one, the counterparty, sometimes after its bare CPF or CNPJ,
#: and, on a scheduled transfer, the installment ("06/12 10:08 NAME",
#: "05/12 NAME  003/003", "06/12 10:08 12345678909 NAME").
_OPERATION_INFO_PATTERN = re.compile(
    r"^\d{2}/\d{2}(?:\s+\d{2}:\d{2})?\s+(?:(?:\d{11}|\d{14})\s+)?"
    r"(?P<name>.+?)(?:\s+\d{3}/\d{3})?$"
)


def _operation_info_payee(info: object) -> Optional[str]:
    """The counterparty named in ``operationTypeAdditionalInfo``, if any.

    Banks that leave ``paymentData`` without a name and ``merchant`` empty
    still write who was paid there, for PIX and card purchases alike. Only
    the dated layout above is read: a value in another shape says nothing
    known about whom it names.
    """
    if not isinstance(info, str):
        return None
    match = _OPERATION_INFO_PATTERN.match(" ".join(info.split()))
    if match is None:
        return None
    name = match.group("name")
    return name if any(c.isalpha() for c in name) else None


#: Pluggy's ``paymentMethod`` and ``operationType`` values of a transfer
#: between people.
_TRANSFER_METHODS = frozenset({"PIX", "TED", "DOC", "TEF", "TRANSFERENCIA_MESMA_INSTITUICAO"})
#: The ``operationType`` of a card purchase: its description names a shop,
#: whatever word it starts with ("PIX BURGER").
_CARD_OPERATION = "CARTAO"
#: The first word of a bank's description of a transfer.
_TRANSFER_DESCRIPTION_WORDS = frozenset({"pix", "transferencia"})
#: Words a shop may also start with ("TED BAKER"): they describe a transfer
#: only when the next word says it was sent or received ("TED ENVIADA").
_TRANSFER_DESCRIPTION_CODES = frozenset({"ted", "doc", "tef"})
_TRANSFER_DIRECTION_PREFIXES = ("enviad", "recebid")


def _is_transfer(txn: dict) -> bool:
    """Whether the transaction is a PIX, TED or similar transfer.

    Only then is the ``paymentData`` document the person named in
    ``operationTypeAdditionalInfo``; on a card purchase it is often the
    acquirer, shared by every shop it serves. Pluggy's ``paymentMethod``
    and ``operationType`` decide first; the description only when neither
    does.
    """
    payment_data = txn.get("paymentData")
    operation = txn.get("operationType")
    for method in (
        payment_data.get("paymentMethod") if isinstance(payment_data, dict) else None,
        operation,
    ):
        if isinstance(method, str) and method.strip().upper() in _TRANSFER_METHODS:
            return True
    if isinstance(operation, str) and operation.strip().upper() == _CARD_OPERATION:
        return False
    description = txn.get("description")
    if not isinstance(description, str):
        return False
    words = _fold(description).replace("-", " ").replace("|", " ").split()
    if not words:
        return False
    if words[0] in _TRANSFER_DESCRIPTION_WORDS:
        return True
    return (
        words[0] in _TRANSFER_DESCRIPTION_CODES
        and len(words) > 1
        and words[1].startswith(_TRANSFER_DIRECTION_PREFIXES)
    )


#: Pluggy's document types the payee tax ids store.
_PAYEE_TAX_ID_KINDS = {"CPF": "cpf", "CNPJ": "cnpj"}


def _counterparty_tax_id(document: object) -> tuple[Optional[str], Optional[str]]:
    """The CPF or CNPJ of a ``documentNumber``, unvalidated.

    The payee service checks the digits; a masked value ("***.456.789-**")
    fails there and links by name only. A missing ``type`` is read from the
    digit count, which tells the two apart.
    """
    if not isinstance(document, dict):
        return None, None
    value = document.get("value")
    if not isinstance(value, str) or not value.strip():
        return None, None
    raw_kind = document.get("type")
    if isinstance(raw_kind, str) and raw_kind.strip():
        kind = _PAYEE_TAX_ID_KINDS.get(raw_kind.strip().upper())
    else:
        digits = sum(c.isdigit() for c in value)
        kind = {11: "cpf", 14: "cnpj"}.get(digits)
    if kind is None:
        return None, None
    return kind, value.strip()


#: Pluggy categories that only say money moved, not whose account it reached.
#: Banks file a salary or a Pix from a friend under them as readily as a move
#: between the person's own accounts.
_GENERIC_TRANSFER_CATEGORIES = frozenset({"transfer", "transfers", "wire transfers"})


#: What a written CPF or CNPJ is made of: ASCII digits and its punctuation.
#: Anything else (a letter, a mask, a non-ASCII digit) means the value is not
#: a document, even when stripping it would leave the right number of digits.
_DOCUMENT_CHARACTERS = frozenset("0123456789.-/")


def _full_document_digits(document: object) -> Optional[str]:
    """The digits of an unmasked CPF or CNPJ, or None when they can't be compared."""
    if not isinstance(document, dict):
        return None
    return _document_value_digits(document.get("value"))


def _document_value_digits(value: object) -> Optional[str]:
    """The digits of a written CPF or CNPJ, or None when it is masked or not one."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or not set(value) <= _DOCUMENT_CHARACTERS:
        return None
    digits = "".join(c for c in value if c in "0123456789")
    return digits if len(digits) in (11, 14) else None


#: Particles Brazilian names carry between the given name and the surnames,
#: which banks keep or drop as they please.
_NAME_PARTICLES = frozenset({"de", "da", "do", "das", "dos", "e"})


def _name_words(name: object) -> list[str]:
    if not isinstance(name, str):
        return []
    words = "".join(c if c.isalnum() else " " for c in _fold(name)).split()
    return [w for w in words if w not in _NAME_PARTICLES and not w.isdigit()]


def _same_person_name(left: object, right: object) -> bool:
    """Whether two written names are one person's.

    Banks cut a long name short ("JOANA PEREIRA DA COS"), so the shorter
    name matches when the longer one starts with it, its last word possibly
    cut. Two words at least on each side: a first name alone is anyone's.
    """
    a, b = _name_words(left), _name_words(right)
    if len(a) < 2 or len(b) < 2:
        return False
    # With as many words on each side, the cut one is the shorter text.
    short, long_ = sorted((a, b), key=lambda words: (len(words), len("".join(words))))
    head = len(short) - 1
    return short[:head] == long_[:head] and long_[head].startswith(short[head])


#: Statement lines that name the other side of a Pix after a fixed lead, for
#: banks that leave ``paymentData`` empty (Inter): "PIX ENVIADO - Cp
#: :12345678-NAME" and "PIX ENVIADO INTERNO - 00001 123456789 NAME".
_PIX_DESCRIPTION_COUNTERPARTY = (
    re.compile(r"^\s*pix\s+(?:enviado|recebido)\s*-\s*cp\s*:\s*\d*\s*-\s*(?P<name>.+?)\s*$", re.I),
    re.compile(r"^\s*pix\s+(?:enviado|recebido)\s+interno\s*-\s*\d+\s+\d+\s+(?P<name>.+?)\s*$", re.I),
)


def _counterparty_name(txn: dict, txn_type: str) -> Optional[str]:
    """The name of the party across from the account, without its document."""
    payment = txn.get("paymentData")
    party = (
        payment.get("receiver" if txn_type == "debit" else "payer")
        if isinstance(payment, dict)
        else None
    )
    name = party.get("name") if isinstance(party, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    description = txn.get("description")
    name = _transfer_description_payee(description, txn_type)
    if name:
        return name
    if isinstance(description, str):
        for pattern in _PIX_DESCRIPTION_COUNTERPARTY:
            match = pattern.match(description)
            if match:
                return match.group("name")
    return None


#: A card purchase some banks (Inter) list under a generic transfer category:
#: "COMPRA CARTAO - No estabelecimento SHOP", "COMPRA NO DEBITO SHOP".
_CARD_PURCHASE_DESCRIPTION = re.compile(r"^\s*compra\s+(?:no\s+)?(?:cartao|debito)\b", re.I)


def _transfer_category(
    txn: dict, txn_type: Optional[str] = None, holder: Optional[AccountHolder] = None
) -> Optional[str]:
    """Pluggy's category, made specific when it is a generic transfer.

    Pluggy files every Pix as a transfer, the pizza paid by Pix as much as a
    move to the person's own account at another bank. So a generic transfer
    is read by who is on the other side: the account's own holder makes it a
    move between their accounts ("Same person transfer"); anyone else makes
    it money to or from someone else ("Third party transfers"), which counts
    as income or expense and is categorized like any other entry.

    The other side is known by document when the entry carries two full
    ones, or one that can be compared with the holder's; otherwise by name,
    from ``paymentData`` or the description, against the holder's name.
    Without a party to compare (a bill payment, a move to investments) the
    bank's category is kept. A card purchase filed as a transfer gets no
    category from the bank at all.
    """
    category = txn.get("category")
    if not isinstance(category, str):
        # A number or an object here would break the category lookup and,
        # with it, the whole sync run.
        return None
    base = category.split(" - ", 1)[0].strip().casefold()
    if base not in _GENERIC_TRANSFER_CATEGORIES:
        return category
    description = txn.get("description")
    if isinstance(description, str) and _CARD_PURCHASE_DESCRIPTION.match(_fold(description)):
        # A purchase, whatever the bank filed it under: no provider category,
        # so the rules decide and it counts as an expense.
        return None
    payment = txn.get("paymentData")
    payer, receiver = (
        _full_document_digits(party.get("documentNumber"))
        if isinstance(payment, dict) and isinstance(party := payment.get(side), dict)
        else None
        for side in ("payer", "receiver")
    )
    if payer is not None and receiver is not None:
        return "Same person transfer" if payer == receiver else "Third party transfers"
    if txn_type not in ("debit", "credit") or holder is None:
        return category
    own_document, their_document = (payer, receiver) if txn_type == "debit" else (receiver, payer)
    own_documents = {
        d for d in (own_document, _document_value_digits(holder.document)) if d is not None
    }
    if their_document is not None and own_documents:
        return (
            "Same person transfer"
            if their_document in own_documents
            else "Third party transfers"
        )
    their_name = _counterparty_name(txn, txn_type)
    if their_name is None or len(_name_words(holder.name)) < 2:
        return category
    return (
        "Same person transfer"
        if _same_person_name(their_name, holder.name)
        else "Third party transfers"
    )


# `operationType` values that say what a card credit is. A plain PAGAMENTO is
# left out: it doesn't say the payment was of the bill.
_CARD_CREDIT_KINDS = {
    "ESTORNO": "refund",
    "CASHBACK": "refund",
    "PAGAMENTO_FATURA": "payment",
}


def _card_credit_kind(txn: dict, txn_type: str) -> Optional[str]:
    """What the institution says a credit on a card is, when it says."""
    operation = txn.get("operationType")
    if txn_type != "credit" or not isinstance(operation, str):
        return None
    return _CARD_CREDIT_KINDS.get(operation.strip().upper())


def _direction(txn: dict, account_type: Optional[str]) -> str:
    """debit or credit for a Pluggy entry.

    On a credit card account the sign is Pluggy's documented contract
    (positive is a charge, negative a payment or credit) and ``type`` only
    breaks a zero amount (#2330). Elsewhere ``type`` decides and the sign is
    the fallback, as it always was.
    """
    amount_raw = txn.get("amount", 0) or 0
    pluggy_type = str(txn.get("type") or "").upper()
    if account_type == "credit_card" and amount_raw != 0:
        return "debit" if amount_raw > 0 else "credit"
    if pluggy_type == "DEBIT":
        return "debit"
    if pluggy_type == "CREDIT":
        return "credit"
    return "credit" if amount_raw >= 0 else "debit"


class PluggyProvider(BankProvider):
    """Pluggy (MeuPluggy) open finance provider.

    Uses the Pluggy Connect Widget flow:
    1. Backend creates a connect token for the frontend widget
    2. Widget handles bank selection, login, and MFA
    3. Widget returns an Item ID which is used as the connection identifier
    """

    def __init__(self, settings: Settings | None = None):
        super().__init__(settings)
        # What the last item read left out (issue #2481), set by get_accounts
        # and the callback: the sync reads both after its account fetch.
        self.partial_products: Optional[PartialProducts] = None
        self.incomplete_account_ids: set[str] = set()
        # The item could not be read on the last account fetch, so whether
        # Pluggy updated every product is unknown, not known complete.
        self.item_status_unknown = False

    # Workspaces can use different Pluggy clients, so keys are cached per client.
    _api_keys: dict[tuple[str, str], tuple[str, float]] = {}

    @property
    def name(self) -> str:
        return "pluggy"

    @property
    def rereads_by_date(self) -> bool:
        return True

    @property
    def flow_type(self) -> str:
        return "widget"

    async def _ensure_api_key(self) -> str:
        """Get a valid API key, refreshing if expired or about to expire (<5min remaining)."""
        now = time.time()
        settings = self.settings
        credential_key = (settings.pluggy_client_id, settings.pluggy_client_secret.get_secret_value())
        cached = self._api_keys.get(credential_key)
        if cached and (cached[1] - now) > 300:
            return cached[0]

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{PLUGGY_API_BASE}/auth",
                json={
                    "clientId": settings.pluggy_client_id,
                    "clientSecret": settings.pluggy_client_secret.get_secret_value(),
                },
            )
            resp.raise_for_status()
            data = resp.json()

        # Pluggy API keys last 2 hours
        # A rotated secret replaces the client's earlier entry instead of piling up.
        for stale in [key for key in PluggyProvider._api_keys if key[0] == credential_key[0]]:
            del PluggyProvider._api_keys[stale]
        PluggyProvider._api_keys[credential_key] = (data["apiKey"], now + 7200)
        return data["apiKey"]

    async def _headers(self) -> dict:
        api_key = await self._ensure_api_key()
        return {
            "X-API-KEY": api_key,
            "Content-Type": "application/json",
        }

    async def create_connect_token(
        self,
        client_user_id: str,
        item_id: str | None = None,
        oauth_redirect_uri: str | None = None,
    ) -> ConnectTokenData:
        """Create a connect token for the Pluggy Connect Widget.

        When item_id is provided, the widget opens in update mode for re-authentication.
        ``oauth_redirect_uri`` is where a bank's OAuth page returns the user when
        Connect runs inside a native app.
        """
        headers = await self._headers()
        # clientUserId goes inside `options`: Pluggy drops unknown root fields
        # with a 200, and the item's webhooks then carry a null clientUserId.
        body: dict = {"options": {"clientUserId": client_user_id}}
        if oauth_redirect_uri:
            body["options"]["oauthRedirectUri"] = oauth_redirect_uri
        if item_id:
            body["itemId"] = item_id
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{PLUGGY_API_BASE}/connect_token",
                headers=headers,
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
        return ConnectTokenData(access_token=data["accessToken"])

    async def get_oauth_url(
        self,
        redirect_uri: str,
        state: str,
        flow_params: Optional[dict] = None,
    ) -> str:
        raise NotImplementedError("Pluggy uses widget flow, not OAuth redirect")

    async def get_item(self, item_id: str) -> dict | None:
        """The item as Pluggy reports it now, or None when Pluggy has no such item."""
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{PLUGGY_API_BASE}/items/{item_id}", headers=headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        item = resp.json()
        return item if isinstance(item, dict) else {}

    async def last_full_read(self, credentials: dict) -> Optional[date]:
        """The day in Brazil of the item's last sync, when it updated everything.

        Pluggy sends ``statusDetail`` only for a partial success or a product
        with warnings, so an UPDATED item without it was read in full.
        """
        item = await self.get_item(credentials["item_id"])
        if item is None or _upper_text(item.get("status")) != "UPDATED":
            return None
        status_detail = item.get("statusDetail")
        detail = status_detail if isinstance(status_detail, dict) else {}
        for product in _FULL_READ_PRODUCTS:
            state = detail.get(product)
            if isinstance(state, dict) and state.get("isUpdated") is False:
                return None
        try:
            moment = datetime.fromisoformat(str(item.get("lastUpdatedAt")))
        except ValueError:
            return None
        return moment.astimezone(_BRAZIL).date() if moment.tzinfo else None

    async def handle_oauth_callback(self, code: str) -> ConnectionData:
        """Handle widget callback. The 'code' parameter is the Pluggy Item ID."""
        item_id = code
        headers = await self._headers()

        async with httpx.AsyncClient(timeout=30.0) as client:
            # Fetch item details
            item_resp = await client.get(
                f"{PLUGGY_API_BASE}/items/{item_id}",
                headers=headers,
            )
            item_resp.raise_for_status()
            item_data = item_resp.json()

            # Fetch accounts for this item
            accounts_resp = await client.get(
                f"{PLUGGY_API_BASE}/accounts",
                headers=headers,
                params={"itemId": item_id},
            )
            accounts_resp.raise_for_status()
            accounts_data = accounts_resp.json()

        connector = item_data.get("connector") or {}
        connector_id = connector.get("id")
        connector_name = connector.get("name")
        institution_name = connector_name or "Unknown Bank"

        raw_accounts = accounts_data.get("results", [])
        account_list = []
        for acc in raw_accounts:
            account_list.append(
                _build_account_data(
                    acc,
                    self._map_account_type,
                    connector_id=connector_id,
                    connector_name=connector_name,
                )
            )
        await _annotate_institutions(raw_accounts, account_list)
        self._note_partial(item_data, account_list)

        creds: dict = {"item_id": item_id}
        usable_connector_id = _usable_connector_id(connector_id)
        if usable_connector_id is not None:
            creds["connector_id"] = usable_connector_id
        if isinstance(connector_name, str) and connector_name.strip():
            creds["connector_name"] = connector_name.strip()

        return ConnectionData(
            external_id=item_id,
            institution_name=institution_name,
            credentials=creds,
            accounts=account_list,
            logo_url=_resolve_connector_logo(connector, raw_accounts),
        )

    async def get_institution_logo(self, credentials: dict) -> Optional[str]:
        item_id = credentials["item_id"]
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(
                f"{PLUGGY_API_BASE}/items/{item_id}", headers=headers
            )
            resp.raise_for_status()
            connector = resp.json().get("connector", {})
            # The connector logo may be the demo placeholder; fetch accounts so
            # the COMPE-code fallback can recover the real bank icon.
            accts_resp = await client.get(
                f"{PLUGGY_API_BASE}/accounts", headers=headers,
                params={"itemId": item_id},
            )
            accts_resp.raise_for_status()
            raw_accounts = accts_resp.json().get("results", [])
        return _resolve_connector_logo(connector, raw_accounts)

    async def get_accounts(self, credentials: dict) -> list[AccountData]:
        item_id = credentials["item_id"]
        headers = await self._headers()
        connector_id = _usable_connector_id(credentials.get("connector_id"))
        raw_connector_name = credentials.get("connector_name")
        connector_name = (
            raw_connector_name.strip()
            if isinstance(raw_connector_name, str) and raw_connector_name.strip()
            else None
        )

        item: dict = {}
        self.item_status_unknown = False
        async with httpx.AsyncClient(timeout=30.0) as client:
            # The item says whether Pluggy updated every product (issue
            # #2481); it also carries the connector for legacy connections.
            try:
                item_resp = await client.get(
                    f"{PLUGGY_API_BASE}/items/{item_id}",
                    headers=headers,
                )
                item_resp.raise_for_status()
                body = item_resp.json()
                item = body if isinstance(body, dict) else {}
            except Exception:
                logger.debug("Could not read Pluggy item %s", item_id)
                self.item_status_unknown = True
            if connector_id is None:
                # Legacy connections or callbacks that returned only a
                # connector name lack a usable connector_id; retry lookup so
                # fingerprints upgrade to the stable connector-id scope.
                try:
                    connector = item.get("connector") or {}
                    resolved_cid = _usable_connector_id(connector.get("id"))
                    if resolved_cid is not None:
                        connector_id = resolved_cid
                        credentials["connector_id"] = resolved_cid
                    if isinstance(connector.get("name"), str) and connector["name"].strip():
                        connector_name = connector["name"].strip()
                        credentials["connector_name"] = connector_name
                except Exception:
                    logger.debug(
                        "Could not backfill Pluggy connector metadata for item %s",
                        item_id,
                    )

            resp = await client.get(
                f"{PLUGGY_API_BASE}/accounts",
                headers=headers,
                params={"itemId": item_id},
            )
            resp.raise_for_status()
            data = resp.json()

        accounts = []
        for acc in data.get("results", []):
            accounts.append(
                _build_account_data(
                    acc,
                    self._map_account_type,
                    connector_id=connector_id,
                    connector_name=connector_name,
                )
            )
        await _annotate_institutions(data.get("results", []), accounts)
        self._note_partial(item, accounts)
        return accounts

    def _note_partial(self, item: object, accounts: list[AccountData]) -> None:
        """Note what Pluggy left out of this item (issue #2481). An account
        whose product it did not update came back short, so the sync keeps
        its window open for it and the history arrives once Pluggy has it."""
        self.partial_products = _partial_products(item)
        self.incomplete_account_ids = set()
        partial = self.partial_products
        if partial is None:
            return
        for account in accounts:
            if "transactions" in partial.products or (
                "creditCards" in partial.products and account.type == "credit_card"
            ):
                self.incomplete_account_ids.add(account.external_id)

    async def get_transactions(
        self, credentials: dict, account_external_id: str,
        since: Optional[date] = None, payee_source: str = "auto",
    ) -> list[TransactionData]:
        params: dict = {"accountId": account_external_id}
        if since:
            # Filter by Pluggy ingestion time, NOT transaction date.
            # `dateFrom`/`dateTo` filter on `date` (when the txn
            # happened), which silently drops transactions Pluggy
            # ingests later but backdates — e.g. credit card bill
            # payments dated to the bill close, or merchants that
            # settle weeks late. `createdAtFrom` filters on Pluggy's
            # row creation time, so any newly-ingested row is fetched
            # regardless of date. v2 still supports it.
            params["createdAtFrom"] = since.isoformat()
        return await self._list_transactions(params, payee_source)

    async def get_transactions_by_date(
        self, credentials: dict, account_external_id: str,
        date_from: date, payee_source: str = "auto",
    ) -> list[TransactionData]:
        # Rows keep their createdAt when they post, and v2 rejects updatedAtFrom,
        # so the transaction date is the only way to find them again. A row
        # absent from this read is taken as gone, so a short read raises.
        return await self._list_transactions(
            {"accountId": account_external_id, "dateFrom": date_from.isoformat()},
            payee_source,
            complete=True,
        )

    async def _list_transactions(
        self, base_params: dict, payee_source: str, *, complete: bool = False,
    ) -> list[TransactionData]:
        """List every page of `/v2/transactions`.

        With ``complete``, a listing that stops before its last page (an empty
        page that still names a next one, or a cursor that repeats) raises
        instead of returning what it has: the caller reads an absence as
        proof (#1735).
        """
        headers = await self._headers()
        all_transactions: list[TransactionData] = []
        after: Optional[str] = None

        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                # v2 cursor-based listing. Pluggy deprecated v1 GET
                # /transactions — it returns 410 ENDPOINT_DEPRECATED on newer
                # API keys (rolled out per key). /v2/transactions pages via an
                # opaque `after` cursor (returned in `next`) instead of
                # page/pageSize.
                params = dict(base_params)
                if after:
                    params["after"] = after

                resp = await client.get(
                    f"{PLUGGY_API_BASE}/v2/transactions",
                    headers=headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json()

                results = data.get("results", [])
                next_value = data.get("next")
                next_after = self._extract_after(next_value)
                if complete and next_value and (
                    not next_after or not results or next_after == after
                ):
                    raise RuntimeError("Pluggy listing stopped before its last page")
                if not results:
                    break

                for txn in results:
                    all_transactions.append(self._parse_transaction(txn, payee_source))

                if not next_after or next_after == after:
                    break
                after = next_after

        return all_transactions

    @staticmethod
    def _extract_after(next_value: Optional[str]) -> Optional[str]:
        """Pull the `after` cursor out of v2's `next` field.

        Pluggy returns `next` as a URL carrying the cursor
        (".../v2/transactions?accountId=...&after=<cursor>"), or null on the
        last page. Returns None when there's no further page so the caller
        stops — and never loops on a malformed value.
        """
        if not next_value:
            return None
        after_vals = parse_qs(urlparse(next_value).query).get("after")
        return after_vals[0] if after_vals else None

    async def refresh_credentials(self, credentials: dict) -> dict:
        # Pluggy manages API keys at the provider level, not per-connection
        return credentials

    async def trigger_refresh(self, credentials: dict | None) -> RefreshOutcome:
        """Trigger ``PATCH /items/{id}`` and poll the item until it leaves
        the ``UPDATING`` state.

        See https://docs.pluggy.ai/docs/item-lifecycle for the state machine.
        Pluggy's own auto-sync runs daily; this triggers an on-demand pull so
        Securo reads what the bank shows now, not what Pluggy last cached.
        """
        item_id = credentials.get("item_id") if credentials else None
        if not item_id:
            return "skipped"

        headers = await self._headers()
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                trigger_resp = await client.patch(
                    f"{PLUGGY_API_BASE}/items/{item_id}",
                    headers=headers,
                    json={},
                )
            except httpx.HTTPError:
                logger.warning("Pluggy refresh PATCH failed for item %s", item_id)
                return "failed"

            if trigger_resp.status_code == 400:
                # Pluggy returns 400 for several distinct cases. Only treat
                # the explicit MFA-related codes as "needs_user_action" — the
                # others (MeuPluggy-managed items that can't be PATCHed,
                # consecutive-failure backoffs, etc.) are transient or
                # outside the user's control. For those, fall through to a
                # read of cached data.
                body: dict = {}
                try:
                    body = trigger_resp.json()
                except ValueError:
                    pass
                code_desc = str(body.get("codeDescription") or "").upper()
                logger.info(
                    "Pluggy refresh rejected for item %s (code=%s): %s",
                    item_id,
                    code_desc or "<no code>",
                    trigger_resp.text[:200],
                )
                if code_desc in _PLUGGY_REFRESH_USER_ACTION_CODES:
                    return "needs_user_action"
                return "failed"
            if trigger_resp.status_code >= 400:
                logger.warning(
                    "Pluggy refresh returned %s for item %s: %s",
                    trigger_resp.status_code,
                    item_id,
                    trigger_resp.text[:200],
                )
                return "failed"

            deadline = time.monotonic() + PLUGGY_REFRESH_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                await asyncio.sleep(PLUGGY_REFRESH_POLL_INTERVAL)
                try:
                    status_resp = await client.get(
                        f"{PLUGGY_API_BASE}/items/{item_id}", headers=headers
                    )
                except httpx.HTTPError:
                    continue  # transient — retry until deadline
                if status_resp.status_code >= 400:
                    logger.warning(
                        "Pluggy item poll returned %s for %s",
                        status_resp.status_code,
                        item_id,
                    )
                    return "failed"

                item = status_resp.json() or {}
                status = (item.get("status") or "").upper()
                if status == "UPDATING":
                    continue
                if status not in _PLUGGY_TERMINAL_STATUSES:
                    # Unknown status — be conservative.
                    return "failed"
                if status == "UPDATED":
                    return "refreshed"
                if status == "WAITING_USER_INPUT":
                    return "needs_user_action"
                if status == "LOGIN_ERROR":
                    return "needs_user_action"
                # OUTDATED: previous sync failed but credentials were valid.
                # Surfacing this as a hard error would hide otherwise-readable
                # cached data, so treat as a soft failure and read what we have.
                return "failed"

            logger.info(
                "Pluggy refresh for item %s timed out after %ss; "
                "proceeding with cached data",
                item_id,
                PLUGGY_REFRESH_TIMEOUT_SECONDS,
            )
            return "failed"

    async def get_holdings(self, credentials: dict) -> list[HoldingData]:
        """Fetch investment holdings from Pluggy's /investments endpoint.

        /accounts only returns BANK/CREDIT types — brokerage positions,
        fixed income, funds, pensions, etc. live under /investments and
        come back with richer fields (quantity, unit price, profit,
        maturity). We normalize to HoldingData; the rest goes into
        `metadata` so downstream code doesn't leak Pluggy specifics.
        """
        item_id = credentials["item_id"]
        headers = await self._headers()
        holdings: list[HoldingData] = []
        # Every exchange-traded holding of the item with its trades and their
        # `expenses` blocks: one brokerage note's fee spans all tickers traded
        # that day (_split_note_fees), so the trades are only handed out once
        # every position of the item has answered.
        traded: list[tuple[HoldingData, list[tuple[HoldingTradeData, object]]]] = []
        trades_unknown = False
        page = 1

        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                resp = await client.get(
                    f"{PLUGGY_API_BASE}/investments",
                    headers=headers,
                    params={"itemId": item_id, "pageSize": 500, "page": page},
                )
                resp.raise_for_status()
                data = resp.json()

                results = data.get("results", [])
                for inv in results:
                    holding = _build_holding_data(inv)
                    if (
                        not trades_unknown
                        and _upper_text(inv.get("type")) in _EXCHANGE_TRADED_TYPES
                    ):
                        rows = await self._fetch_investment_trades(
                            client, headers, str(inv["id"])
                        )
                        if rows is None:
                            trades_unknown = True
                        else:
                            traded.append((holding, rows))
                    holdings.append(holding)

                total_pages = data.get("totalPages", 1)
                if page >= total_pages or not results:
                    break
                page += 1

        # A position whose trades could not be read hides its share of every
        # note it was on, and the others would take the whole fee. Report
        # every exchange-traded position's trades as unknown instead, so the
        # sync keeps the ledgers it has until a run reads them all.
        if trades_unknown:
            return holdings
        _split_note_fees([row for _, rows in traded for row in rows])
        for holding, rows in traded:
            holding.trades = [trade for trade, _ in rows]
        return holdings

    async def get_holding_trades(
        self, credentials: dict, holdings: list[HoldingData]
    ) -> dict[str, list[HoldingTradeData]]:
        """Fetch each holding's buys and sells from
        /investments/{id}/transactions, which returns all the history Pluggy
        has. A failed request is logged and only leaves that holding out."""
        headers = await self._headers()
        semaphore = asyncio.Semaphore(5)

        async def fetch(client: httpx.AsyncClient, holding_id: str) -> list[HoldingTradeData]:
            trades: list[HoldingTradeData] = []
            page = 1
            async with semaphore:
                while True:
                    resp = await client.get(
                        f"{PLUGGY_API_BASE}/investments/{holding_id}/transactions",
                        headers=headers,
                        params={"pageSize": 500, "page": page},
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    results = data.get("results") if isinstance(data, dict) else None
                    if not isinstance(results, list):
                        # Not an empty history: recording one would stop
                        # asking for this holding until its position moves.
                        raise ValueError(
                            f"Pluggy returned no trade list for investment {holding_id}"
                        )
                    for raw in results:
                        trade = _build_holding_trade_data(raw)
                        if trade is not None:
                            trades.append(trade)
                    if page >= data.get("totalPages", 1) or not results:
                        break
                    page += 1
            return trades

        async with httpx.AsyncClient(timeout=30.0) as client:
            results = await asyncio.gather(
                *(fetch(client, holding.external_id) for holding in holdings),
                return_exceptions=True,
            )
        trades_by_holding: dict[str, list[HoldingTradeData]] = {}
        for holding, result in zip(holdings, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                logger.warning(
                    "Failed to fetch trades for Pluggy investment %s: %s",
                    holding.external_id,
                    result,
                )
                continue
            trades_by_holding[holding.external_id] = result
        return trades_by_holding

    async def _fetch_investment_trades(
        self, client: httpx.AsyncClient, headers: dict, investment_id: str
    ) -> Optional[list[tuple[HoldingTradeData, object]]]:
        """Buys and sells Pluggy reports for one exchange-traded position.

        They feed the asset ledger, which derives the average price, cost
        basis and realized gain (the /investments payload carries no cost
        for equities). Only exchange-traded positions are asked: their
        quantity and unit price mean shares and price per share, so the
        trades replay onto the reported position. Returns None when the
        endpoint fails, so the sync keeps the ledger it already has instead
        of reading the failure as "no trades". A response that is not a page
        of rows counts as a failure too.

        Each trade comes paired with its raw `expenses` block: the fee there
        is per brokerage note, and get_holdings splits it across the note.
        """
        rows: list[tuple[HoldingTradeData, object]] = []
        page = 1
        try:
            while True:
                resp = await client.get(
                    f"{PLUGGY_API_BASE}/investments/{investment_id}/transactions",
                    headers=headers,
                    params={"pageSize": 500, "page": page},
                )
                resp.raise_for_status()
                data = resp.json()
                results = data.get("results") if isinstance(data, dict) else None
                if not isinstance(results, list):
                    raise ValueError("response has no list of results")
                for tx in results:
                    if not isinstance(tx, dict):
                        continue
                    trade = _build_trade_data(tx)
                    if trade is not None:
                        rows.append((trade, tx.get("expenses")))
                if not results:
                    break
                total_pages = data.get("totalPages", 1)
                # Unreadable paging could hide later pages: a dropped
                # buy/sell pair leaves the quantity unchanged, so the
                # partial history would still reconcile.
                if isinstance(total_pages, bool) or not isinstance(total_pages, int) or total_pages < 1:
                    raise ValueError(f"invalid totalPages {total_pages!r}")
                if page >= total_pages:
                    break
                page += 1
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Pluggy investment transactions unavailable for %s: %s", investment_id, exc
            )
            return None
        return rows

    async def get_bills(self, credentials: dict, account_external_id: str) -> list[BillData]:
        """Fetch credit-card bills from Pluggy /bills.

        Pluggy only exposes /bills on Regulado (Open Finance) connections.
        For non-regulated connectors the request returns 4xx — we let the
        error propagate so the sync layer can decide whether to fall back
        to locally-computed cycle math (compute_effective_date).
        """
        headers = await self._headers()
        bills: list[BillData] = []
        page = 1

        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                resp = await client.get(
                    f"{PLUGGY_API_BASE}/bills",
                    headers=headers,
                    params={
                        "accountId": account_external_id,
                        "pageSize": 500,
                        "page": page,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

                results = data.get("results", [])
                for raw in results:
                    bill = _build_bill_data(raw)
                    if bill is not None:
                        bills.append(bill)

                total_pages = data.get("totalPages", 1)
                if page >= total_pages or not results:
                    break
                page += 1

        return bills

    @staticmethod
    def _parse_transaction(
        txn: dict, payee_source: str, account_type: Optional[str] = None
    ) -> TransactionData:
        """One Pluggy entry as a TransactionData.

        The listing and `parse_raw_transaction` both go through here, so the
        snapshot a re-sync rebuilds from ``raw_data`` is exactly what the
        listing sent for that payload. ``account_type`` is the Securo type
        of the account the entry belongs to, when known (`for_account`).
        """
        amount_raw = txn.get("amount", 0)
        amount = Decimal(str(abs(amount_raw)))
        txn_type = _direction(txn, account_type)
        legacy_type = _direction(txn, None)

        utc_date = date.fromisoformat(txn["date"][:10])
        txn_date = transaction_day(txn["date"])

        # Pending vs booked status
        status = "pending" if txn.get("status") == "PENDING" else "posted"

        # Smart payee extraction (merchant → payment data → None)
        choice = PluggyProvider._choose_payee(txn, txn_type, payee_source)

        # Bank-provided conversion for international transactions
        amt_in_acct = txn.get("amountInAccountCurrency")
        amount_in_account_currency = (
            Decimal(str(abs(amt_in_acct))) if amt_in_acct is not None else None
        )

        # Installment metadata from creditCardMetadata (parcelamento).
        # Pluggy reports installment_number, total, original amount and
        # purchase date on each charge for CC connectors that support it.
        cc_meta = txn.get("creditCardMetadata") or {}
        inst_number = cc_meta.get("installmentNumber")
        inst_total = cc_meta.get("totalInstallments")
        inst_total_amount = cc_meta.get("totalAmount")
        inst_purchase_date_raw = cc_meta.get("purchaseDate")
        inst_purchase_date: Optional[date] = None
        if inst_purchase_date_raw:
            try:
                inst_purchase_date = date.fromisoformat(str(inst_purchase_date_raw)[:10])
            except ValueError:
                inst_purchase_date = None
        # Mercado Pago reports every installment not billed yet
        # with the purchase timestamp as its date, so a 10x
        # purchase lands whole in the month it was made. The
        # tell is `date` being an exact copy of `purchaseDate`,
        # time included: connectors that schedule installments
        # (Nubank) send a date of their own, even on the same
        # day. Such a row moves to the purchase day N-1 months
        # on, where Nubank puts the same installment. Posted rows
        # are never moved: Itaú sends billed installments with a
        # purchaseDate equal to their own charge date.
        if (
            status == "pending"
            and isinstance(inst_number, int)
            and inst_number > 1
            and inst_purchase_date is not None
            and txn.get("date") == inst_purchase_date_raw
        ):
            utc_date = _add_months(utc_date, inst_number - 1)
            txn_date = _add_months(txn_date, inst_number - 1)
        inst_total_amount_dec = (
            Decimal(str(abs(inst_total_amount)))
            if inst_total_amount is not None
            else None
        )
        # Bill linkage: Pluggy stamps each charge with the id of
        # the bill it lands in. The sync layer resolves this to a
        # credit_card_bills FK; we just capture the string here.
        bill_external_id_raw = cc_meta.get("billId")
        bill_external_id = (
            str(bill_external_id_raw) if bill_external_id_raw else None
        )
        # Only a string can be a card number; mask_last4 would
        # turn a stray boolean into the ending "True".
        raw_card_number = cc_meta.get("cardNumber")
        card_masked_number = (
            mask_last4(raw_card_number)
            if isinstance(raw_card_number, str)
            else None
        )

        return TransactionData(
            external_id=txn["id"],
            description=txn.get("description", ""),
            amount=amount,
            date=txn_date,
            type=txn_type,
            currency=txn.get("currencyCode"),
            amount_in_account_currency=amount_in_account_currency,
            pluggy_category=_transfer_category(txn, txn_type),
            status=status,
            payee=choice.name,
            payee_tax_id_kind=choice.tax_id_kind,
            payee_tax_id_value=choice.tax_id_value,
            previous_payee_aliases=choice.legacy_aliases,
            # A payload stamped by `for_account` was stored by this parser:
            # its row never held the older reading.
            previous_type=(
                legacy_type
                if legacy_type != txn_type and not txn.get(ACCOUNT_READ_KEY)
                else None
            ),
            previous_date=utc_date if utc_date != txn_date else None,
            raw_data=txn,
            installment_number=inst_number if isinstance(inst_number, int) else None,
            total_installments=inst_total if isinstance(inst_total, int) else None,
            installment_total_amount=inst_total_amount_dec,
            installment_purchase_date=inst_purchase_date,
            bill_external_id=bill_external_id,
            card_masked_number=card_masked_number,
        )

    def parse_raw_transaction(
        self, raw: dict, payee_source: str = "auto"
    ) -> Optional[TransactionData]:
        """Rebuild what the listing sent for a stored Pluggy payload.

        ``previous_payee_aliases`` carries the name the parser stored before
        it read transfer descriptions, so a row synced back then still reads
        as the provider's and takes the corrected name.
        """
        if raw.get("id") is None or not isinstance(raw.get("date"), str):
            return None
        try:
            return PluggyProvider._parse_transaction(raw, payee_source)
        except (InvalidOperation, ValueError, TypeError, AttributeError):
            return None

    def for_account(
        self,
        txn: TransactionData,
        account_type: str,
        payee_source: str = "auto",
        holder: Optional[AccountHolder] = None,
    ) -> TransactionData:
        """Re-read a card entry by its sign (#2330), and a transfer by its holder.

        Pluggy documents that on a credit card account a positive ``amount``
        is a charge and a negative one a payment or credit, whatever ``type``
        says. The listing doesn't know the account, so it reads ``type``
        first; here the entry is parsed again once the account is known.
        Bank accounts keep the listing's reading. A card entry's payload is
        stamped with `ACCOUNT_READ_KEY`: the row it lands on was read by the
        sign, so a type the user gives it later is theirs, even one that
        matches the older reading.

        With the account's ``holder`` known, a generic transfer is read by
        whether its other side is that holder (`_transfer_category`).
        """
        raw = txn.raw_data
        if not isinstance(raw, dict):
            return txn
        read = txn
        if self.reads_by_account(account_type):
            if _direction(raw, account_type) != txn.type:
                try:
                    read = PluggyProvider._parse_transaction(raw, payee_source, account_type)
                except (InvalidOperation, ValueError, TypeError, AttributeError, KeyError):
                    return txn
            read = dataclasses.replace(
                read,
                raw_data={**raw, ACCOUNT_READ_KEY: True},
                card_credit_kind=_card_credit_kind(raw, read.type),
            )
        if holder is not None:
            category = _transfer_category(raw, read.type, holder)
            if category != read.pluggy_category:
                read = dataclasses.replace(read, pluggy_category=category)
        return read

    def reads_by_account(self, account_type: str) -> bool:
        """Card entries are read by their sign (#2330); bank ones as listed."""
        return account_type == "credit_card"

    @staticmethod
    def _extract_payee(txn: dict, txn_type: str, payee_source: str = "auto") -> Optional[str]:
        """Extract payee name based on configured source."""
        return PluggyProvider._choose_payee(txn, txn_type, payee_source).name

    @staticmethod
    def _choose_payee(txn: dict, txn_type: str, payee_source: str = "auto") -> "_PayeeChoice":
        """The payee for an entry, with the CPF/CNPJ of that same party.

        A document is an identity: the sync links every entry carrying it to
        one payee. So it travels only with a name read from the counterparty
        that holds it, never beside a merchant name (the receiver of a card
        charge is often the acquirer, shared by unrelated shops).
        """
        if payee_source == "none":
            return _PayeeChoice(None)
        if payee_source == "description":
            return _PayeeChoice(txn.get("description"))
        if payee_source in {"merchant", "auto"}:
            merchant = _merchant_name(txn)
            if merchant or payee_source == "merchant":
                return _PayeeChoice(merchant)
        return PluggyProvider._counterparty_payee(txn, txn_type)

    @staticmethod
    def _counterparty_payee(txn: dict, txn_type: str) -> "_PayeeChoice":
        """Name and document of the party across from the account.

        The receiver of a debit, the payer of a credit. Some banks leave the
        PIX counterparty's name out of ``paymentData`` and keep it after the
        pipe in the description ("Transferência recebida|NAME") or in
        ``operationTypeAdditionalInfo``; that name is taken before the bare
        document number. A card purchase without a merchant has its shop
        read from the same field, without the document ``paymentData``
        carries: that is often the acquirer's, not the shop's.
        """
        payment_data = txn.get("paymentData")
        counterparty = (
            payment_data.get("receiver" if txn_type == "debit" else "payer")
            if isinstance(payment_data, dict)
            else None
        )
        if not isinstance(counterparty, dict):
            # No counterparty at all: the description may still name it,
            # but there is no document to go with that name.
            counterparty = {}

        raw_name = counterparty.get("name")
        document = counterparty.get("documentNumber")
        raw_document = document.get("value") if isinstance(document, dict) else None
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        if name is None:
            name = _transfer_description_payee(txn.get("description"), txn_type)
        if name is None:
            shop = _operation_info_payee(txn.get("operationTypeAdditionalInfo"))
            if shop is not None and not _is_transfer(txn):
                # A shop's name: the document beside it is not the shop's.
                # A row synced before this field was read holds that
                # document as its payee, still the provider's to correct.
                old = raw_document.strip() if isinstance(raw_document, str) else ""
                return _PayeeChoice(shop, legacy_aliases=(old,) if old else ())
            name = shop
        if name is None and isinstance(raw_document, str) and raw_document.strip():
            name = raw_document.strip()

        # What the parser stored before it trimmed names and read
        # descriptions: a row synced back then holds this value.
        legacy = raw_name or raw_document
        aliases = (legacy,) if isinstance(legacy, str) and legacy and legacy != name else ()

        kind, value = _counterparty_tax_id(document)
        if name is None:
            return _PayeeChoice(None)
        return _PayeeChoice(name, kind, value, aliases)

    @staticmethod
    def _map_account_type(pluggy_type: str, pluggy_subtype: Optional[str] = None) -> str:
        # Pluggy reports both checking and savings accounts as BANK, with the
        # distinction carried in subtype (e.g. SAVINGS_ACCOUNT). Prefer the
        # subtype so a savings account is not displayed as checking.
        if (pluggy_subtype or "").upper() in {"SAVINGS", "SAVINGS_ACCOUNT"}:
            return "savings"
        mapping = {
            "BANK": "checking",
            "CREDIT": "credit_card",
            "SAVINGS": "savings",
        }
        return mapping.get(pluggy_type.upper(), "checking")
