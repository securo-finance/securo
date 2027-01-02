"""Enable Banking (PSD2) provider — European banks via open banking.

Auth model: RS256 JWT signed with the operator's application private key,
`kid` header set to the application ID. No client secret, no refresh token.
Sessions are valid for the consent window the user grants at their bank
(typically 90–180 days); after that, re-authorization is required.

The flow requires the user to pick a country and bank before the
authorization URL can be generated, so `get_oauth_url` takes
`flow_params={"country", "institution_name"}`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional

import httpx
import jwt

from app.agents.services.crypto import decrypt, encrypt
from app.core.config import Settings, get_settings
from app.providers.base import (
    AccountData,
    BankProvider,
    ConnectionData,
    InstitutionData,
    InstitutionListData,
    ProviderRateLimited,
    ProviderUserActionRequired,
    SessionExpiredError,
    TransactionData,
    default_oauth_redirect_uri,
    fingerprint_uses_current_key,
    fingerprint_uses_fallback_key,
    hash_account_identifier,
    hash_account_identifier_with_fallbacks,
    mask_last4,
)
from app.providers.psu import current_psu_context

logger = logging.getLogger(__name__)


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date)."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        return max(seconds, 0.0) if math.isfinite(seconds) else None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)

JWT_ISSUER = "enablebanking.com"
JWT_AUDIENCE = "api.enablebanking.com"
JWT_LIFETIME_SECONDS = 3500  # under EB's 1h cap; refresh well before
JWT_CACHE_REFRESH_BEFORE = 600  # re-mint with 10 min buffer

MAX_VALID_UNTIL_DAYS = 179
DEFAULT_VALID_UNTIL_DAYS = MAX_VALID_UNTIL_DAYS
# Reduce "valid until" time slightly in case clocks are misaligned
VALID_UNTIL_CLOCK_MARGIN = timedelta(minutes=10)
DEFAULT_PSU_TYPE = "personal"
# Days of history requested on a fresh fetch, counted inclusively (today is
# day 1). Many banks cap the window at exactly 90 days.
DEFAULT_HISTORY_DAYS = 90
# Shorter window retried when a bank rejects the default one as out of bounds.
FALLBACK_HISTORY_DAYS = 30
# Floor of the history a fresh, user-present fetch asks for (issue #792).
# Enable Banking then serves the longest period the bank allows, never
# starting before this date: two years covers what most ASPSPs keep, while an
# older floor would only earn the bank's WRONG_TRANSACTIONS_PERIOD.
INITIAL_HISTORY_DAYS = 730
# `strategy` value that makes Enable Banking find the longest period the
# ASPSP serves instead of a window the application picked.
LONGEST_HISTORY_STRATEGY = "longest"
TRANSACTION_PAGE_LIMIT = 50  # safety cap
# A fresh fetch may page through years of entries, so it gets a wider cap than
# an incremental one: at 50 pages a busy account's history would end before
# the feed does, and what a cut read leaves out never comes back (later syncs
# only move forward). Still a ceiling, so one sync cannot run forever.
INITIAL_TRANSACTION_PAGE_LIMIT = 200
# Session states after which no data can be read until the user re-authorizes.
TERMINAL_SESSION_STATUSES = frozenset(
    {"EXPIRED", "REVOKED", "CLOSED", "CANCELLED", "INVALID"}
)
# Statuses of a flat transaction list. A cancelled or rejected entry never
# moved money, and a held or scheduled one has not settled yet.
SKIPPED_TRANSACTION_STATUSES = frozenset({"CNCL", "RJCT"})
PENDING_TRANSACTION_STATUSES = frozenset({"PDNG", "PENDING", "HOLD", "SCHD"})
# "Other". Some banks (BNP Paribas Fortis) send a card authorization as OTHR
# with no entry_reference, then the booked entry a day later as BOOK. An OTHR
# entry without a reference has not settled, so it is pending; one with a
# reference stays posted (#1918).
UNSETTLED_WITHOUT_REFERENCE_STATUSES = frozenset({"OTHR"})
# Banks whose card authorizations arrive with the merchant's raw descriptor
# and no booking or value date, then book a day or two later under the
# bank's "COMPRA ..." spelling: ActivoBank and Millennium BCP (same group,
# Portugal). Stored as posted, the hold and the booked entry both stay, so
# an entry from these banks whose description is not the booked spelling
# and that carries neither date has not settled (#2281).
UNSETTLED_CARD_INSTITUTIONS = frozenset({"activobank", "millennium bcp"})
UNSETTLED_CARD_BOOKED_PREFIX = "COMPRA "
# What `_iter_transactions` yields for a skipped entry: it is never imported.
CANCELLED_STATUS = "cancelled"


def _map_cash_account_type(eb_type: Optional[str]) -> str:
    """Map EB cash_account_type (ISO 20022) to Securo internal type."""
    if not eb_type:
        return "checking"
    mapping = {
        "CACC": "checking",  # current
        "SVGS": "savings",
        "CARD": "credit_card",
        "CASH": "checking",
        "LOAN": "checking",  # we don't model loan accounts yet
        "OTHR": "checking",
    }
    return mapping.get(eb_type.upper(), "checking")


def _account_identifier(raw: dict) -> Optional[str]:
    """Pull the bank's own identifier for an account out of an EB details payload.

    EB reports it in three places, in descending order of usefulness: the IBAN
    on `account_id`, a non-IBAN scheme (BBAN, sort-code-and-account) on
    `account_id.other`, and the `all_account_ids` list. Banks outside SEPA only
    populate the latter two, so we fall through rather than assuming an IBAN.
    """
    account_id = raw.get("account_id") or {}
    if isinstance(account_id, dict):
        iban = account_id.get("iban")
        if iban:
            return str(iban)
        other = account_id.get("other") or {}
        if isinstance(other, dict) and other.get("identification"):
            return str(other["identification"])
    for entry in raw.get("all_account_ids") or []:
        if isinstance(entry, dict) and entry.get("identification"):
            return str(entry["identification"])
    return None


# Balance types EB reports for a card, split by what they mean. EB gives a
# card's figures from the account holder's side: the available one is the
# credit still free to spend, and a booked one is signed the same way (negative
# while the card owes). Some banks report the credit limit as the booked figure
# instead of the debt (mBank PL, issue #624), so a booked figure alone cannot
# say what is owed and only `credit_limit - available` is exact.
CARD_AVAILABLE_BALANCE_TYPES = ("ITAV", "CLAV")
CARD_BOOKED_BALANCE_TYPES = ("CLBD", "ITBD", "XPCD", "OPBD", "PRCD")


def _balance_of_type(
    balances: list[dict], types: tuple[str, ...]
) -> Optional[dict]:
    """The first balance whose type is in ``types``, in the order given."""
    by_type = {b.get("balance_type") or b.get("type"): b for b in balances if isinstance(b, dict)}
    for key in types:
        if key in by_type:
            return by_type[key]
    return None


def _pick_balance(balances: list[dict]) -> Optional[dict]:
    """Pick the most useful balance from EB's list (prefer closing booked)."""
    if not balances:
        return None
    picked = _balance_of_type(balances, ("CLBD", "ITAV", "CLAV", "XPCD", "OPBD", "OPAV"))
    if picked is not None:
        return picked
    return balances[0] if isinstance(balances[0], dict) else None


def _credit_limit_decimal(raw: dict) -> Optional[Decimal]:
    """The card's credit limit from a details payload (`credit_limit` is an
    amount object there; a cached summary keeps the bare number)."""
    value = raw.get("credit_limit")
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        limit = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def _card_balance(
    balances: list[dict], credit_limit: Optional[Decimal]
) -> tuple[Decimal, Optional[Decimal], Optional[dict]]:
    """A card's debt (positive, as Securo stores it), its free credit, and the
    figure the reading came from (issue #624).

    The debt is `limit - available` when both are known, which is what the
    bank's own app shows whatever the bank calls its booked figure. Without a
    limit that subtraction cannot be made here: the free credit goes back to
    the sync, which holds the limit stored on the account row, and a booked
    figure EB signs as money owed still states the debt. A card with only a
    booked balance is read by its sign, like any other EB account.

    A balance entry without a usable amount counts as absent, never as zero:
    a missing figure must not read as the whole limit spent, and it does not
    hide a later entry of another type that does carry one.
    """
    available, free_credit = _card_figure(balances, CARD_AVAILABLE_BALANCE_TYPES)
    booked, booked_amount = _card_figure(balances, CARD_BOOKED_BALANCE_TYPES)
    if free_credit is not None:
        if credit_limit is not None:
            return credit_limit - free_credit, free_credit, available
        if booked_amount is not None and booked_amount < 0:
            return -booked_amount, free_credit, booked
        return Decimal("0"), free_credit, available
    if booked_amount is not None:
        return -booked_amount, None, booked
    return Decimal("0"), None, None


def _card_figure(
    balances: list[dict], types: tuple[str, ...]
) -> tuple[Optional[dict], Optional[Decimal]]:
    """The first balance of ``types``, in the order given, that carries a
    usable amount, and that amount."""
    by_type = {b.get("balance_type") or b.get("type"): b for b in balances if isinstance(b, dict)}
    for key in types:
        entry = by_type.get(key)
        amount = _balance_amount(entry)
        if amount is not None:
            return entry, amount
    return None, None


def _balance_amount(balance: Optional[dict]) -> Optional[Decimal]:
    """The figure inside a balance entry, or None when it carries none."""
    if not balance:
        return None
    amount = balance.get("balance_amount") or balance.get("amount") or {}
    try:
        return Decimal(str(amount.get("amount")))
    except (InvalidOperation, AttributeError, TypeError, ValueError):
        return None


def _balance_decimal(balance: Optional[dict]) -> Decimal:
    amount = _balance_amount(balance)
    return amount if amount is not None else Decimal("0")


def _balance_currency(balance: Optional[dict], fallback: str) -> str:
    if not balance:
        return fallback
    amount = balance.get("balance_amount") or balance.get("amount") or {}
    return amount.get("currency") or fallback


def _parse_iso_date(value: Any) -> Optional[date]:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except (ValueError, TypeError):
        return None


# How far a value date may precede the booking date and still be taken as the
# day of the entry. A card purchase books a few working days later; a value
# date further back is a back-valued correction or a bad payload, and the
# booking date stays.
MAX_VALUE_DATE_LEAD = timedelta(days=7)


def _plausible_date(value: Any) -> Optional[date]:
    """A payload date, or None when it is missing or a placeholder: a date at
    or before 1970 is no real entry's, the same floor `_merge_sync_metadata`
    treats as a placeholder."""
    parsed = _parse_iso_date(value)
    return parsed if parsed is not None and parsed.year > 1970 else None


def booking_date(raw: dict) -> Optional[date]:
    """The booking date a payload carries, unless missing or a placeholder."""
    return _plausible_date(raw.get("booking_date"))


def transaction_date(raw: dict) -> Optional[date]:
    """The transaction date a payload carries, unless missing or a placeholder."""
    return _plausible_date(raw.get("transaction_date"))


def dated_by_booking_only(raw: dict) -> bool:
    """Whether a payload carries neither a transaction nor a value date, so
    nothing tells its entry's day apart from the day it booked."""
    return not (
        _plausible_date(raw.get("transaction_date"))
        or _plausible_date(raw.get("value_date"))
    )


def entry_date(raw: dict) -> Optional[date]:
    """The day an entry happened, from the dates its payload carries.

    The transaction date is the day of the operation itself, so it wins.
    Without it, the earlier of the value and booking dates is the closest to
    that day: a card purchase made on Saturday has Saturday's value date and
    is booked on Monday, while a bank that sets a later value date (interest
    on a card statement, a forward-dated credit) still keeps the booking date.
    A value date more than `MAX_VALUE_DATE_LEAD` before the booking date
    does not win either.
    """
    txn_date = _plausible_date(raw.get("transaction_date"))
    if txn_date:
        return txn_date
    value = _plausible_date(raw.get("value_date"))
    booking = booking_date(raw)
    if value and booking:
        if booking - MAX_VALUE_DATE_LEAD <= value < booking:
            return value
        return booking
    return value or booking


def _join_remittance(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(v) for v in value if v).strip()
    return (value or "").strip() if isinstance(value, str) else ""


# ING Germany packs its SEPA fields into the remittance text as
# "mandatereference:<ref>,creditorid:<id>,remittanceinformation:<text>",
# empty keys included. Only the text after the last key reads as a
# description.
_ING_SEPA_PREFIX = re.compile(
    r"^\s*mandatereference:.*?,\s*creditorid:[^,]*,\s*remittanceinformation:",
    re.IGNORECASE,
)


def strip_sepa_prefix(text: str) -> str:
    """`text` without ING's SEPA key prefix, for rows stored before it was dropped."""
    return _ING_SEPA_PREFIX.sub("", text, count=1).strip()


# Some banks open the remittance text of a pending card purchase with the
# moment it was authorised, month-day and time: Bank Norwegian (NO) holds
# "11-27 12:30:34 SHOP OSLO NO" and books it as "SHOP OSLO NO". The stamp
# is the hold's own; the booked entry never carries it.
_CARD_HOLD_STAMP = re.compile(r"^\s*\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+")


def strip_card_hold_stamp(text: str) -> str:
    """`text` without a card hold's authorisation stamp, for comparing a hold
    with the booked entry that settles it."""
    return _CARD_HOLD_STAMP.sub("", text, count=1).strip()


def _description_remittance(value: Any) -> str:
    """The remittance text as a description, ING's SEPA key prefix removed."""
    return strip_sepa_prefix(_join_remittance(value))


def _is_unsettled_card_authorization(raw: dict, institution_name: str) -> bool:
    """Whether a flat entry is an unsettled card authorization (#2281).

    ActivoBank and Millennium BCP list the authorization under the
    merchant's raw descriptor with no booking or value date, then book it
    as "COMPRA XXXX ...". The bank's own app shows the first spelling under
    "Pending", so it is pending here too: only an entry from one of those
    banks, without either date, and whose description is not the bank's
    booked spelling counts. A booked entry keeps its dates (or its COMPRA
    spelling when the dates are missing), so it stays posted.
    """
    name = (institution_name or "").strip().lower()
    if not any(key in name for key in UNSETTLED_CARD_INSTITUTIONS):
        return False
    if booking_date(raw) is not None or _plausible_date(raw.get("value_date")) is not None:
        return False
    description = _description_remittance(raw.get("remittance_information"))
    if not description:
        additional = raw.get("additional_information")
        description = additional.strip() if isinstance(additional, str) else ""
    return not description.strip().upper().startswith(UNSETTLED_CARD_BOOKED_PREFIX)


def _counterparty_name(raw: dict, party: str) -> str:
    party_obj = raw.get(party)
    name = party_obj.get("name") if isinstance(party_obj, dict) else None
    if not isinstance(name, str) or not name.strip():
        name = raw.get(f"{party}_name")
    return name.strip() if isinstance(name, str) else ""


def _counterparty_identity(raw: dict, party: str) -> str:
    """IBAN of the counterparty account, falling back to its name."""
    account = raw.get(f"{party}_account")
    iban = (
        account.get("iban")
        if isinstance(account, dict) and isinstance(account.get("iban"), str)
        else ""
    )
    return iban.strip() or _counterparty_name(raw, party)


def _txn_fingerprint(account_uid: str, raw: dict) -> str:
    """Stable id for a booked transaction.

    EB's `entry_reference` is unreliable across providers, so we hash the
    fields most likely to persist across re-fetches of the same booked txn.
    Pending → booked transitions deliberately produce a different id; the
    sync layer's pending↔posted twin matcher handles that.
    """
    amount = raw.get("transaction_amount") or {}
    creditor_identity = _counterparty_identity(raw, "creditor")
    debtor_identity = _counterparty_identity(raw, "debtor")
    parts = [
        str(account_uid),
        str(raw.get("booking_date") or ""),
        str(raw.get("value_date") or ""),
        str(raw.get("transaction_date") or ""),
        str(amount.get("amount") or "") if isinstance(amount, dict) else "",
        str(amount.get("currency") or "") if isinstance(amount, dict) else "",
        str(raw.get("credit_debit_indicator") or ""),
        _join_remittance(raw.get("remittance_information"))[:80],
        creditor_identity,
        debtor_identity,
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return digest[:32]


def is_account_txn_id(account_uid: str, external_id: Optional[str], raw: Any) -> bool:
    """Whether `external_id` is the id this account uid gives the entry in `raw`.

    An entry without a reference is keyed by a fingerprint that includes the
    account uid, and EB issues a new uid on every reauthorisation. A row
    stored under the old uid then has an id the new feed never sends, so its
    absence from that feed says nothing. An id from an entry reference does
    not depend on the uid.
    """
    if not isinstance(raw, dict):
        return False
    entry_ref = (raw.get("entry_reference") or "").strip()
    if entry_ref and entry_ref != "0":
        return True
    return external_id == _txn_fingerprint(account_uid, raw)



def _has_entry_reference(raw: dict) -> bool:
    """Whether the entry in `raw` has a reference; "0" is one a bank left out.

    `raw` can be any provider's payload, a plugin's included, so the value
    may not be a string: a number counts as a reference too."""
    return str(raw.get("entry_reference") or "").strip() not in ("", "0")


def rekeyed_txn_id(
    old_uid: str, new_uid: str, external_id: Optional[str], raw: Any
) -> Optional[str]:
    """The id the new account uid gives an entry stored under the old one.

    Only an entry without a reference has a uid-scoped id. A repeat of an
    identical entry carries `_repeat_external_id` of that fingerprint, and
    moves to the same repeat of the new one. Returns None when `external_id`
    is neither the old uid's fingerprint of `raw` nor a repeat of it, so ids
    from an entry reference, or set by anything else, are left alone.
    """
    if not isinstance(raw, dict) or not external_id:
        return None
    if _has_entry_reference(raw):
        return None
    old_id = _txn_fingerprint(old_uid, raw)
    new_id = _txn_fingerprint(new_uid, raw)
    if external_id == old_id:
        return new_id
    for occurrence in range(1, _MAX_REKEYED_REPEATS + 1):
        if external_id == _repeat_external_id(old_id, occurrence):
            return _repeat_external_id(new_id, occurrence)
    return None


#: What `_txn_fingerprint` reads of an entry, besides the account uid.
_FINGERPRINT_KEYS = (
    "booking_date", "value_date", "transaction_date", "transaction_amount",
    "credit_debit_indicator", "remittance_information",
    "creditor", "creditor_account", "creditor_name",
    "debtor", "debtor_account", "debtor_name",
)


def fingerprint_fields(raw: Any) -> dict:
    """The part of an entry without a reference its uid-scoped id is made of,
    empty for an entry with one. Enough for `rekeyed_txn_id` to give the id
    again under another account uid once the rest of the payload is gone."""
    if not isinstance(raw, dict):
        return {}
    if _has_entry_reference(raw):
        return {}
    return {key: raw[key] for key in _FINGERPRINT_KEYS if raw.get(key) is not None}


# Identical entries on one day past this many are not re-keyed.
_MAX_REKEYED_REPEATS = 64

def _canonical_amount(amount_obj: Any) -> str:
    """Canonical string for an EB amount.

    "12", "12.0" and "12.00" are the same amount, so parse it as a Decimal
    to give every spelling the same external id.
    """
    if not isinstance(amount_obj, dict):
        return ""
    raw = amount_obj.get("amount")
    if raw is None or raw == "":
        return ""
    try:
        return format(Decimal(str(raw)).normalize(), "f")
    except InvalidOperation:
        return str(raw)


def _entry_reference_external_id(entry_ref: str, amount_obj: dict, raw: dict) -> str:
    """Disambiguate a non-empty ``entry_reference`` with transaction details.

    EB's `entry_reference` is not guaranteed unique per transaction: some
    institutions reuse it across a batch/settlement (multiple ledger lines
    clearing under one shared reference) or across follow-on charges against
    the same card authorization (see #753). Folding in the amount, the
    available date fields, the direction, the remittance text and the
    counterparties keeps a truly-unique reference stable across re-fetches
    while separating genuinely distinct transactions that happen to share
    one (e.g. a charge and its refund, or settlement lines for different
    counterparties with equal amounts).
    """
    parts = [
        entry_ref,
        _canonical_amount(amount_obj),
        str(amount_obj.get("currency") or "") if isinstance(amount_obj, dict) else "",
        str(raw.get("booking_date") or ""),
        str(raw.get("value_date") or ""),
        str(raw.get("transaction_date") or ""),
        str(raw.get("credit_debit_indicator") or "").upper(),
        _join_remittance(raw.get("remittance_information"))[:80],
        _counterparty_identity(raw, "creditor"),
        _counterparty_identity(raw, "debtor"),
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return digest[:32]


def _repeat_external_id(external_id: str, occurrence: int) -> str:
    """Id of the `occurrence`-th repeat (1, 2, ...) of an identical entry.

    Two same-amount purchases on one day that the bank lists with nothing
    else (a pending card purchase carries only amount, direction and date)
    hash to the same id. Each repeat within the fetch gets its own id; the
    first keeps the plain one, so rows already stored keep theirs. The
    booked spelling and the pending one count apart, since they may be the
    same operation.
    """
    digest = hashlib.sha256(f"{external_id}#{occurrence}".encode("utf-8")).hexdigest()
    return digest[:32]


def _page_signature(entries: list[tuple[dict, str]]) -> Optional[str]:
    """Identity of one page's content, or None when the page is empty.

    A cursor that serves a page already read is detected by its content
    rather than by the cursor it hands back: the repeat may come with a new
    cursor. The status the page was served under counts as content, so an
    operation the feed first lists as pending and then as booked is a new
    page even when its payload came back unchanged. Empty pages are left
    out, so a feed that ends with a couple of them keeps paging to its real
    end.
    """
    if not entries:
        return None
    payload = json.dumps(
        [[raw, status] for raw, status in entries], sort_keys=True, default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _settlement_key(raw: dict) -> Optional[tuple[str, str, str, str]]:
    """Identity of one operation across its pending and booked spellings.

    A pending entry and the booked entry it settles into keep the reference,
    the amount, the currency and the direction; the booking date is what the
    settlement adds. Returns None when the reference is absent or is the "0"
    placeholder, which carries no identity of its own.
    """
    entry_ref = raw.get("entry_reference")
    entry_ref = entry_ref.strip() if isinstance(entry_ref, str) else ""
    if not entry_ref or entry_ref == "0":
        return None
    amount_obj = raw.get("transaction_amount")
    if not isinstance(amount_obj, dict):
        return None
    return (
        entry_ref,
        _canonical_amount(amount_obj),
        str(amount_obj.get("currency") or ""),
        str(raw.get("credit_debit_indicator") or "").upper(),
    )


def _extract_payee(raw: dict, indicator: str, source: str) -> Optional[str]:
    """Pick a payee name from EB transaction payload.

    DBIT (money out): creditor (the recipient).
    CRDT (money in): debtor (the sender).

    Only the counterparty's side is read. The other side is the account
    holder, so falling back to it named the user as the payee of every row
    whose bank leaves the counterparty out (#1042); no payee is left then.
    """
    if source in ("none", "description"):
        return None
    side = "creditor" if indicator == "DBIT" else "debtor"
    return _counterparty_name(raw, side) or None


def _history_start(today: date, days: int) -> date:
    """First day of a ``days``-long window ending today, both ends inclusive."""
    return today - timedelta(days=days - 1)


# PSU headers sent on every user-present data request when the user's request
# supplied them. Enable Banking's FAQ asks for the user's headers whenever the
# user triggered the fetch, and for none when the application fetches on its
# own schedule:
# https://enablebanking.com/docs/faq/#what-are-the-psu-headers-in-the-endpoints-for-fetching-account-details-balances-and-transactions-used-for
DEFAULT_PSU_HEADERS = ("Psu-Ip-Address", "Psu-User-Agent")


# Key in the connection credentials holding what /details said about each
# account, by uid: what a background sync needs to name an account without
# calling /details, which some banks only answer with the user present.
ACCOUNT_DETAILS_KEY = "account_details"


def _stable_account_id(raw: dict) -> Optional[str]:
    """Session-independent account identifier from an Enable Banking payload.

    Only the primary ``identification_hash`` is accepted as a stable account ID:
    secondary aliases in ``identification_hashes`` are not guaranteed unique
    across distinct accounts at the same bank.
    """
    ident = raw.get("identification_hash")
    if isinstance(ident, str) and ident.strip():
        return ident.strip()
    return None


_DISPLAY_FALLBACK_ASPSP_NAMES = frozenset({"bank"})


def _aspsp_institution_key(aspsp: Optional[dict]) -> Optional[str]:
    """Institution scope for Enable Banking fingerprints (ASPSP name + country)."""
    if not isinstance(aspsp, dict):
        return None
    name = aspsp.get("name")
    country = aspsp.get("country")
    clean_name = " ".join(name.strip().lower().split()) if isinstance(name, str) else ""
    clean_country = country.strip().upper() if isinstance(country, str) else ""
    if not clean_name or clean_name in _DISPLAY_FALLBACK_ASPSP_NAMES:
        return None
    return f"{clean_country}:{clean_name}" if clean_country else clean_name


def _details_summary(
    raw: dict, *, institution: Optional[str] = None
) -> dict[str, Optional[str]]:
    """The part of an account's details payload the sync uses.

    The masked number and keyed HMAC fingerprint are kept rather than the
    identifier itself, so the cache holds nothing the account row does not
    already show and never exposes a raw IBAN.
    """
    name = raw.get("display_name") or raw.get("product") or raw.get("name")
    ident = _account_identifier(raw)
    return {
        "name": name if isinstance(name, str) else None,
        "cash_account_type": raw.get("cash_account_type"),
        "currency": raw.get("currency"),
        "masked_number": mask_last4(ident),
        "account_fingerprint": hash_account_identifier(
            "enable_banking", ident, institution=institution
        ),
        "account_fingerprint_scope": institution,
    }


def _is_data_request(path: str) -> bool:
    """Endpoints EB forwards to the bank and that accept PSU headers."""
    return path.startswith("/accounts/")


def _select_psu_headers(
    available: dict[str, str], required: Optional[list[str]]
) -> dict[str, str]:
    """PSU headers to send with one data request.

    Psu-Ip-Address and Psu-User-Agent go out whenever the user's request had
    them. An ASPSP's `required_psu_headers` must be sent all together or not
    at all (EB answers anything in between with PSU_HEADER_NOT_PROVIDED), so
    when one of them is missing nothing is sent and the request is a plain
    background one.
    """
    by_name = {name.lower(): (name, value) for name, value in available.items()}
    selected = {name: available[name] for name in DEFAULT_PSU_HEADERS if name in available}
    for wanted in required or []:
        match = by_name.get(wanted.lower())
        if match is None:
            return {}
        selected[match[0]] = match[1]
    return selected


def _error_body(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


# EB's wording for an ASPSP_ERROR it has no further reason for.
_GENERIC_ASPSP_ERROR_MESSAGE = "error interacting with aspsp"


def _error_detail(body: dict) -> str:
    """The bank's own reason, when EB relays one in `detail`."""
    detail = body.get("detail")
    if isinstance(detail, dict):
        detail = detail.get("message")
    return detail.strip() if isinstance(detail, str) else ""


def _needs_present_user(resp: httpx.Response, requires_psu_headers: bool) -> bool:
    """True when a header-less data request failed the way a bank that wants
    the user present refuses one.

    Banks answer a background call they do not allow (an endpoint outside
    their background allowance, or one past its daily quota) with an error
    that names the missing PSU header, which counts whatever /aspsps said.
    They can also answer with EB's generic ASPSP_ERROR, which carries no
    reason at all; that only counts for an ASPSP that declares
    `required_psu_headers`. An ASPSP_ERROR that gives any other reason, in
    `message` or `detail`, is not a presence refusal.
    """
    if resp.status_code >= 500:
        return False
    body = _error_body(resp)
    error = body.get("error")
    if error == "PSU_HEADER_NOT_PROVIDED":
        return True
    raw_message = body.get("message")
    message = raw_message if isinstance(raw_message, str) else ""
    detail = _error_detail(body)
    text = f"{message} {detail}".lower()
    if "psu" in text and "header" in text:
        return True
    if resp.status_code == 400 and error == "ASPSP_ERROR":
        generic = message.strip().lower() in ("", _GENERIC_ASPSP_ERROR_MESSAGE)
        return requires_psu_headers and generic and not detail
    return False


def _is_wrong_period_error(resp: httpx.Response) -> bool:
    """True when the bank rejected the requested date range as out of bounds."""
    if resp.status_code != 422:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error") == "WRONG_TRANSACTIONS_PERIOD"


def _refusal_reason(exc: Exception) -> str:
    """How a failed data request was refused, short enough for a log line."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return getattr(exc, "code", "") or type(exc).__name__


def enable_banking_redirect_uri() -> str:
    """The callback URL the Enable Banking application must have registered."""
    return (
        get_settings().enable_banking_oauth_redirect_uri or default_oauth_redirect_uri()
    )


class EnableBankingProvider(BankProvider):
    """Enable Banking PSD2 connector."""

    # Cache the JWT across requests to amortize the RS256 signing cost.
    _cached_token: Optional[str] = None
    _cached_token_exp: float = 0.0
    _cached_private_key: Optional[str] = None
    _credential_key: tuple[str, str, str] | None = None

    def __init__(self, settings: Settings | None = None) -> None:
        super().__init__(settings)
        # The connected ASPSP's `required_psu_headers`, from the credentials
        # of the connection being synced. None while unknown.
        self._required_psu_headers: Optional[list[str]] = None
        self._institution_name = "The bank"
        self._institution_key: Optional[str] = None
        # Accounts whose transactions this sync fetched only in part; the
        # sync then leaves last_sync_at alone so the rest is asked for again.
        self.incomplete_account_ids: set[str] = set()
        # Accounts the bank refused in part or in full because the user was
        # not present: the run read data, but a sync with the user present is
        # still needed (issue #1405).
        self.presence_required_account_ids: set[str] = set()
        # External ids of accounts whose transaction pages stopped before the
        # last one (a repeated cursor or the page cap), or listed an entry we
        # could not read. What was read is still
        # imported, but it is not the whole feed, so the sync layer must not
        # take an entry missing from it as one the bank stopped listing.
        self.truncated_account_ids: set[str] = set()
        # Ids of the entries each account lists as cancelled or rejected. They
        # are not imported, but the bank still lists them: a hold stored under
        # one of them has not left the feed, so no booking may claim it.
        self.cancelled_transaction_ids: dict[str, set[str]] = {}

    def _use_credentials(self, credentials: dict) -> None:
        aspsp = credentials.get("aspsp") if isinstance(credentials, dict) else None
        if not isinstance(aspsp, dict):
            return
        required = aspsp.get("required_psu_headers")
        if isinstance(required, list):
            self._required_psu_headers = [h for h in required if isinstance(h, str)]
        if isinstance(aspsp.get("name"), str) and aspsp["name"]:
            self._institution_name = aspsp["name"]
        self._institution_key = _aspsp_institution_key(aspsp)

    @property
    def name(self) -> str:
        return "enable_banking"

    @property
    def flow_type(self) -> str:
        return "oauth"

    @property
    def redirect_uri(self) -> str:
        return enable_banking_redirect_uri()

    # ----- credentials -----

    @classmethod
    def _load_private_key(cls, settings=None) -> str:
        if cls._cached_private_key:
            return cls._cached_private_key
        settings = settings or get_settings()
        key_file = (settings.enable_banking_private_key_file or "").strip()
        if key_file:
            cls._cached_private_key = Path(key_file).read_text(encoding="utf-8")
            return cls._cached_private_key
        raw = settings.enable_banking_private_key.get_secret_value() or ""
        if "\\n" in raw and "\n" not in raw:
            raw = raw.replace("\\n", "\n")
        cls._cached_private_key = raw
        return cls._cached_private_key

    @classmethod
    def _jwt_token(cls, settings=None) -> str:
        settings = settings or get_settings()
        credential_key = (
            settings.enable_banking_app_id,
            settings.enable_banking_private_key.get_secret_value(),
            settings.enable_banking_private_key_file,
        )
        if cls._credential_key != credential_key:
            cls._cached_token = None
            cls._cached_private_key = None
            cls._credential_key = credential_key
        now = time.time()
        if cls._cached_token and now < cls._cached_token_exp - JWT_CACHE_REFRESH_BEFORE:
            return cls._cached_token
        app_id = settings.enable_banking_app_id
        if not app_id:
            raise RuntimeError("ENABLE_BANKING_APP_ID is not configured")
        private_key = cls._load_private_key(settings)
        if not private_key:
            raise RuntimeError("Enable Banking private key is not configured")
        issued_at = int(now)
        exp = issued_at + JWT_LIFETIME_SECONDS
        claims = {
            "iss": JWT_ISSUER,
            "aud": JWT_AUDIENCE,
            "iat": issued_at,
            "exp": exp,
        }
        token = jwt.encode(
            claims,
            private_key,
            algorithm="RS256",
            headers={"kid": app_id, "typ": "JWT"},
        )
        cls._cached_token = token
        cls._cached_token_exp = exp
        return token

    # ----- HTTP layer -----

    def _client(self) -> httpx.AsyncClient:
        settings = self.settings
        return httpx.AsyncClient(
            base_url=settings.enable_banking_api_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {self._jwt_token(settings)}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "Securo/0.1 (+https://usesecuro.com)",
            },
            timeout=30.0,
        )

    def _present_psu_headers(self) -> dict[str, str]:
        """The PSU headers a data request sends now; empty when it goes out
        as a background request, which is how the bank will treat it."""
        psu = current_psu_context()
        if psu is None:
            return {}
        return _select_psu_headers(psu.headers, self._required_psu_headers)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
    ) -> dict:
        psu_headers: dict[str, str] = {}
        if _is_data_request(path):
            psu_headers = self._present_psu_headers()
            if current_psu_context() is not None:
                if not psu_headers:
                    logger.warning(
                        "Enable Banking %s %s: the user's request lacks a PSU header "
                        "the bank requires (%s); sending none",
                        method,
                        path,
                        ", ".join(self._required_psu_headers or []),
                    )
        async with self._client() as client:
            resp = await client.request(
                method, path, params=params, json=json_body, headers=psu_headers or None
            )
        if resp.status_code in (401, 410):
            raise SessionExpiredError(
                f"Enable Banking returned {resp.status_code} for {path}"
            )
        if resp.status_code >= 400:
            # Kept out of the exception text, which the connections API
            # returns to clients; still available when debugging a failure.
            logger.debug(
                "Enable Banking %s %s → %s: %s",
                method, path, resp.status_code, resp.text[:300],
            )
        if resp.status_code == 429:
            # The bank (ASPSP) is throttling us — transient, not a broken
            # connection. Surface a distinct type so sync can skip-and-retry
            # instead of erroring the connection. This holds whatever the body
            # says: a bank whose daily background allowance has run out can
            # answer 429 naming the PSU header it wanted, and that is still a
            # limit that resets on its own, not a refusal.
            raise ProviderRateLimited(
                f"Enable Banking {method} {path} → 429",
                retry_after=_parse_retry_after(resp.headers.get("Retry-After")),
            )
        if (
            resp.status_code >= 400
            and _is_data_request(path)
            and not psu_headers
            and _needs_present_user(resp, bool(self._required_psu_headers))
        ):
            # Never answered by inventing headers: the bank wants the user,
            # so the user is asked to sync while present, which sends theirs.
            logger.warning(
                "Enable Banking %s %s → %s without PSU headers: %s",
                method,
                path,
                resp.status_code,
                resp.text[:300],
            )
            if current_psu_context() is not None:
                # The user did sync, but their request had no public IP to
                # pass on. Only the operator can fix that, so the hint is for
                # the log, not for the member reading the error.
                logger.warning(
                    "A user-triggered Enable Banking sync reached %s without the "
                    "user's PSU headers; check that TRUSTED_PROXY_HOPS matches the "
                    "reverse proxies in front of the backend",
                    self._institution_name,
                )
            raise ProviderUserActionRequired(
                f"{self._institution_name} only answers this request while you are "
                "present. Sync this connection from Securo to refresh it.",
                code="psu_present_required",
            )
        if resp.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"Enable Banking {method} {path} → {resp.status_code}",
                request=resp.request,
                response=resp,
            )
        return resp.json()

    # ----- institution listing -----

    async def list_institutions(
        self, country: Optional[str] = None
    ) -> InstitutionListData:
        params: dict[str, Any] = {}
        if country:
            params["country"] = country.upper()
        data = await self._request("GET", "/aspsps", params=params or None)
        raw_list = data.get("aspsps") or []
        institutions: list[InstitutionData] = []
        countries: set[str] = set()
        for item in raw_list:
            inst_country = (item.get("country") or "").upper()
            if inst_country:
                countries.add(inst_country)
            if (maximum_consent_validity := item.get("maximum_consent_validity", None)) is not None:
                maximum_consent_validity = timedelta(seconds=maximum_consent_validity).days

            institutions.append(
                InstitutionData(
                    name=item.get("name") or "",
                    display_name=item.get("name") or "",
                    country=inst_country,
                    logo=item.get("logo"),
                    bic=item.get("bic"),
                    psu_types=list(item.get("psu_types") or []),
                    max_consent_days=maximum_consent_validity,
                )
            )
        institutions.sort(key=lambda i: (i.country, i.display_name.lower()))
        return InstitutionListData(
            countries=sorted(countries),
            institutions=institutions,
        )

    async def _lookup_required_psu_headers(
        self, name: Optional[str], country: Optional[str]
    ) -> Optional[list[str]]:
        """The ASPSP's `required_psu_headers` from GET /aspsps, or None if unknown.

        /aspsps is answered by Enable Banking itself, so this never spends the
        bank's request allowance. An ASPSP without the field requires none.
        """
        if not name:
            return None
        params = {"country": country.upper()} if country else None
        try:
            data = await self._request("GET", "/aspsps", params=params)
        except Exception as exc:
            logger.warning("Could not look up PSU headers required by %s: %s", name, exc)
            return None
        aspsps = data.get("aspsps")
        for item in aspsps if isinstance(aspsps, list) else []:
            if isinstance(item, dict) and item.get("name") == name:
                required = item.get("required_psu_headers")
                if required is None:
                    return []
                if not isinstance(required, list):
                    # Not the documented list of header names; guessing what
                    # it means could suppress headers the bank needs.
                    logger.warning(
                        "Ignoring malformed required_psu_headers for %s: %r", name, required
                    )
                    return None
                return [h for h in required if isinstance(h, str)]
        return None

    # ----- OAuth (authorization) -----

    def _build_auth_payload(
        self,
        *,
        country: str,
        institution_name: str,
        redirect_uri: str,
        state: str,
        psu_type: str,
        valid_until_days: int,
    ) -> dict:
        valid_until_days = min(valid_until_days, MAX_VALID_UNTIL_DAYS)
        valid_until_dt = (
            datetime.now(timezone.utc)
            + timedelta(days=valid_until_days)
            - VALID_UNTIL_CLOCK_MARGIN
        )
        # EB wants RFC3339 with a trailing 'Z' for UTC.
        valid_until = valid_until_dt.replace(microsecond=0).isoformat().replace(
            "+00:00", "Z"
        )
        return {
            "access": {"valid_until": valid_until},
            "aspsp": {"name": institution_name, "country": country.upper()},
            "state": state,
            "redirect_url": redirect_uri,
            "psu_type": psu_type,
        }

    async def get_oauth_url(
        self,
        redirect_uri: str,
        state: str,
        flow_params: Optional[dict] = None,
    ) -> str:
        flow_params = flow_params or {}
        country = (flow_params.get("country") or "").strip().upper()
        institution_name = (flow_params.get("institution_name") or "").strip()
        if not country or not institution_name:
            raise ValueError(
                "Enable Banking requires flow_params with 'country' and 'institution_name'"
            )
        psu_type = (flow_params.get("psu_type") or DEFAULT_PSU_TYPE).strip()
        valid_until_days = int(
            flow_params.get("valid_until_days") or DEFAULT_VALID_UNTIL_DAYS
        )
        payload = self._build_auth_payload(
            country=country,
            institution_name=institution_name,
            redirect_uri=redirect_uri,
            state=state,
            psu_type=psu_type,
            valid_until_days=valid_until_days,
        )
        data = await self._request("POST", "/auth", json_body=payload)
        url = data.get("url")
        if not url:
            raise RuntimeError("Enable Banking /auth did not return a redirect URL")
        return url

    async def reauth_url(
        self,
        credentials: dict,
        settings: dict,
        redirect_uri: str,
        state: str,
    ) -> str:
        stored = (settings or {}).get("flow_params") or {}
        if not stored.get("country") or not stored.get("institution_name"):
            raise RuntimeError(
                "Cannot reauth Enable Banking connection without stored flow_params"
            )
        return await self.get_oauth_url(redirect_uri, state, flow_params=stored)

    # ----- session exchange -----

    async def handle_oauth_callback(self, code: str) -> ConnectionData:
        data = await self._request("POST", "/sessions", json_body={"code": code})
        session_id = data.get("session_id")
        if not session_id:
            raise RuntimeError("Enable Banking /sessions response missing session_id")

        accounts_raw = data.get("accounts")
        if not accounts_raw:
            raise ProviderUserActionRequired(
                "Enable Banking returned no accounts. In restricted mode you must "
                "pre-link accounts in the Enable Banking portal before connecting.",
                code="no_accounts_linked",
                help_url="https://enablebanking.com/",
            )

        aspsp = data.get("aspsp") or {}
        raw_aspsp_name = aspsp.get("name")
        clean_aspsp_name = (
            raw_aspsp_name.strip()
            if isinstance(raw_aspsp_name, str) and raw_aspsp_name.strip()
            else None
        )
        institution_key = _aspsp_institution_key(aspsp)
        institution_name = clean_aspsp_name or "Bank"
        access = data.get("access") or {}
        valid_until = access.get("valid_until")
        stored_aspsp: dict[str, Any] = {
            "name": clean_aspsp_name,
            "country": aspsp.get("country"),
        }
        required_psu_headers = await self._lookup_required_psu_headers(
            clean_aspsp_name, aspsp.get("country")
        )
        if required_psu_headers is not None:
            stored_aspsp["required_psu_headers"] = required_psu_headers
        self._use_credentials({"aspsp": stored_aspsp})
        self._institution_key = institution_key

        accounts: list[AccountData] = []
        account_details: dict[str, dict] = {}
        for raw_acc in accounts_raw:
            if isinstance(raw_acc, str):
                continue  # restricted clients can return account IDs as strings
            # A balance refused for want of the user's headers (no public IP
            # behind a misconfigured proxy) must not cost the new session: the
            # authorization code is single-use, so failing here would make a
            # reconnect start over at the bank. The next sync reads the balance.
            accounts.append(
                await self._build_account(
                    raw_acc,
                    _stable_account_id(raw_acc),
                    institution=institution_key,
                    tolerate_presence_refusal=True,
                )
            )
            uid = raw_acc.get("uid") or raw_acc.get("account_uid")
            if uid:
                account_details[uid] = _details_summary(
                    raw_acc, institution=institution_key
                )

        encrypted_session = encrypt(session_id) or session_id
        credentials: dict[str, Any] = {
            "session_id_enc": encrypted_session,
            "valid_until": valid_until,
            "aspsp": stored_aspsp,
            ACCOUNT_DETAILS_KEY: account_details,
        }
        return ConnectionData(
            external_id=session_id,
            institution_name=institution_name,
            credentials=credentials,
            accounts=accounts,
            # The session payload sometimes carries the ASPSP logo; when it
            # doesn't, the sync layer backfills it via get_institution_logo.
            logo_url=aspsp.get("logo"),
        )

    async def get_institution_logo(self, credentials: dict) -> Optional[str]:
        aspsp = credentials.get("aspsp") or {}
        name = aspsp.get("name")
        country = aspsp.get("country")
        if not name:
            return None
        institutions = await self.list_institutions(country)
        for inst in institutions.institutions:
            if inst.name == name:
                return inst.logo
        return None

    async def _build_account(
        self,
        raw: dict,
        stable_external_id: Optional[str] = None,
        *,
        institution: Optional[str] = None,
        tolerate_presence_refusal: bool = False,
        require_balance: bool = False,
    ) -> AccountData:
        """An account from its details; a failed balance reads as zero unless
        `require_balance`, when the failure is raised to the caller instead."""
        uid = raw.get("uid") or raw.get("account_uid") or ""
        currency = raw.get("currency") or "EUR"
        account_type = _map_cash_account_type(raw.get("cash_account_type"))
        is_card = account_type == "credit_card"
        credit_limit = _credit_limit_decimal(raw) if is_card else None
        # EB doesn't include balances in the session payload; fetch separately.
        balance = Decimal("0")
        available_credit: Optional[Decimal] = None
        non_card_balance: Optional[Decimal] = None
        try:
            bal_resp = await self._request("GET", f"/accounts/{uid}/balances")
            balances = bal_resp.get("balances") or []
            if is_card:
                balance, available_credit, picked = _card_balance(balances, credit_limit)
                non_card_balance = _balance_decimal(_pick_balance(balances))
            else:
                picked = _pick_balance(balances)
                balance = _balance_decimal(picked)
            currency = _balance_currency(picked, currency)
        except (httpx.HTTPError, SessionExpiredError) as exc:
            if require_balance:
                raise
            logger.warning(
                "Failed to fetch balances for account %s: %s", uid, exc
            )
        except ProviderUserActionRequired as exc:
            if not tolerate_presence_refusal or exc.code != "psu_present_required":
                raise
            logger.warning(
                "Balances of account %s need the user's PSU headers: %s", uid, exc
            )
        name = (
            raw.get("display_name")
            or raw.get("product")
            or raw.get("name")
            or "Account"
        )
        ident = _account_identifier(raw)
        inst_scope = institution if institution is not None else self._institution_key
        account_fingerprint, fallback_fingerprints = hash_account_identifier_with_fallbacks(
            "enable_banking", ident, institution=inst_scope
        )
        return AccountData(
            external_id=uid,
            name=name,
            type=account_type,
            balance=balance,
            currency=currency,
            credit_limit=credit_limit,
            available_credit=available_credit,
            non_card_balance=non_card_balance,
            masked_number=mask_last4(ident),
            # From the session payload: `uid` is scoped to one session, this
            # hash is what lets a later session find the same account again.
            stable_external_id=stable_external_id,
            account_fingerprint=account_fingerprint,
            fallback_account_fingerprints=fallback_fingerprints,
        )

    async def _build_cached_account(
        self,
        uid: str,
        cached: dict,
        stable_external_id: Optional[str],
        *,
        institution: Optional[str] = None,
    ) -> AccountData:
        """An account named from cached details; only its balance is fetched.

        No credit limit is claimed here on purpose: the sync reads a card's
        debt against the limit stored on the account row, and a figure cached
        from an earlier /details call must not overwrite a limit the row
        already holds (issue #624).
        """
        account = await self._build_account(
            {
                "uid": uid,
                "currency": cached.get("currency"),
                "display_name": cached.get("name"),
                "cash_account_type": cached.get("cash_account_type"),
            },
            stable_external_id,
            institution=institution,
            require_balance=True,
        )
        masked = cached.get("masked_number")
        account.masked_number = masked if isinstance(masked, str) else None
        fp = cached.get("account_fingerprint")
        inst_scope = institution if institution is not None else self._institution_key
        if (
            isinstance(fp, str)
            and inst_scope is not None
            and cached.get("account_fingerprint_scope") == inst_scope
        ):
            if fingerprint_uses_current_key(fp):
                account.account_fingerprint = fp
            elif fingerprint_uses_fallback_key(fp):
                account.account_fingerprint = None
                account.fallback_account_fingerprints = (fp,)
            else:
                account.account_fingerprint = None
        else:
            account.account_fingerprint = None
        return account

    # ----- account / transaction fetches -----

    def _session_id(self, credentials: dict) -> str:
        enc = credentials.get("session_id_enc")
        if enc:
            decoded = decrypt(enc)
            if decoded:
                return decoded
        # Backward compat: plaintext during dev.
        return credentials.get("session_id") or ""

    @staticmethod
    def _account_uids(session_data: dict) -> list[str]:
        """Extract account uids from a GET /sessions payload.

        EB exposes the uids in two shapes and neither carries the account
        name/type: `accounts` is a list of uid *strings*, while
        `accounts_data` is a list of objects keyed by `uid` (plus identity
        hashes only). The human-readable name/type/currency live behind
        /accounts/{uid}/details, fetched per account below.
        """
        uids: list[str] = []
        for entry in session_data.get("accounts_data") or []:
            if isinstance(entry, dict):
                uid = entry.get("uid") or entry.get("account_uid")
                if uid:
                    uids.append(uid)
        if uids:
            return uids
        # Fallback: `accounts` is a plain list of uid strings.
        return [a for a in (session_data.get("accounts") or []) if isinstance(a, str)]

    async def get_accounts(self, credentials: dict) -> list[AccountData]:
        self._use_credentials(credentials)
        session_id = self._session_id(credentials)
        if not session_id:
            raise SessionExpiredError("Enable Banking session_id missing")
        # uids the bank throttled this run (429), and the longest Retry-After
        # it sent for them: the sync layer uses both to report the run as
        # partial, keep its checkpoint and back off before the next attempt.
        self.rate_limited_account_ids: set[str] = set()
        self.rate_limit_retry_after: Optional[float] = None
        # Whether some of those 429s came without a Retry-After, so the sync
        # layer can still apply its default floor for them.
        self.rate_limited_without_retry_after = False
        data = await self._request("GET", f"/sessions/{session_id}")
        # The bank can end consent well before `valid_until`; EB still answers
        # 200 here but flags the session, and every account call then fails.
        # Raise so the connection is marked expired instead of "syncing" zero
        # accounts forever.
        status = (data.get("status") or "").upper()
        if status in TERMINAL_SESSION_STATUSES:
            raise SessionExpiredError(f"Enable Banking session is {status}")
        uids = self._account_uids(data)
        # EB keys each account by a uid scoped to this session; the
        # identification_hash is the id that survives a reauthorisation. It comes
        # in the same payload we just fetched, so carry it through; otherwise a
        # reconnect re-keys every account and the sync duplicates them all.
        stable_external_ids = {
            uid: _stable_account_id(entry)
            for entry in (data.get("accounts_data") or [])
            if isinstance(entry, dict)
            and (uid := entry.get("uid") or entry.get("account_uid"))
        }
        # A background sync names known accounts from the cached details:
        # banks cap unattended calls per endpoint (often 4 a day), and some do
        # not allow /details without the user at all. A user-present sync
        # reads them fresh, which also refreshes the cache.
        cached_details = credentials.get(ACCOUNT_DETAILS_KEY)
        if not isinstance(cached_details, dict):
            cached_details = {}
            credentials[ACCOUNT_DETAILS_KEY] = cached_details
        data_aspsp = data.get("aspsp")
        raw_aspsp: dict[str, Any] = data_aspsp if isinstance(data_aspsp, dict) else {}
        creds_aspsp_val = credentials.get("aspsp")
        cred_aspsp: dict[str, Any] = (
            creds_aspsp_val if isinstance(creds_aspsp_val, dict) else {}
        )
        raw_aspsp_key = _aspsp_institution_key(raw_aspsp)
        if raw_aspsp_key is not None:
            raw_country = raw_aspsp.get("country")
            cred_country = cred_aspsp.get("country")
            institution_key = _aspsp_institution_key(
                {
                    "name": raw_aspsp.get("name"),
                    "country": (
                        raw_country.strip()
                        if isinstance(raw_country, str) and raw_country.strip()
                        else cred_country
                    ),
                }
            )
        else:
            institution_key = _aspsp_institution_key(cred_aspsp) or self._institution_key
        # Present means the requests carry the user's headers: a user-present
        # sync that cannot send them reaches the bank as a background one.
        user_present = bool(self._present_psu_headers())
        result: list[AccountData] = []
        transient_error: Optional[httpx.HTTPError] = None
        presence_refusal: Optional[ProviderUserActionRequired] = None
        for uid in uids:
            cached = cached_details.get(uid)
            try:
                if not user_present and isinstance(cached, dict) and cached.get("name"):
                    # The balance is then the only call for this account, so
                    # its failure is handled like a failed /details below
                    # rather than syncing a zero balance.
                    result.append(
                        await self._build_cached_account(
                            uid,
                            cached,
                            stable_external_ids.get(uid),
                            institution=institution_key,
                        )
                    )
                    continue
                details = await self._request("GET", f"/accounts/{uid}/details")
                cached_details[uid] = _details_summary(
                    details, institution=institution_key
                )
                # A balance that cannot be read is skipped like the cached
                # path above, never synced as a 0.00 over the real one.
                result.append(
                    await self._build_account(
                        details,
                        stable_external_ids.get(uid),
                        institution=institution_key,
                        require_balance=True,
                    )
                )
            except ProviderRateLimited as exc:
                # PSD2 throttling is per-account: skipping this one and keeping
                # the rest is better than rolling the whole connection back.
                # Its details or its balance never came, and without a balance
                # we would write a fake 0.00 over the real one.
                self._skip_rate_limited(uid, exc)
                continue
            except ProviderUserActionRequired as exc:
                # A bank refusing one account without the user present says
                # nothing about the others, so this account is skipped for the
                # run like a refused /details, and the rest still sync.
                if exc.code != "psu_present_required":
                    raise
                logger.warning("Account %s needs the user present: %s", uid, exc)
                presence_refusal = presence_refusal or exc
                self.presence_required_account_ids.add(uid)
                continue
            except httpx.HTTPError as exc:
                # A *transient* per-account failure. Without details we can't
                # safely name/type the account, and a bare-uid AccountData would
                # overwrite the stored name with a placeholder. Skip this account
                # for this run (non-destructive: the existing row and its
                # transactions are left intact and the next sync retries) rather
                # than corrupt it. SessionExpiredError is deliberately NOT caught
                # here: a dead consent is global, never per-account.
                logger.warning("Failed to fetch account %s: %s", uid, exc)
                is_refusal = (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code < 500
                    and exc.response.status_code != 408
                )
                if not is_refusal:
                    transient_error = exc
                continue
        # Skipping is only safe while something still syncs. When the bank refuses
        # every account, an empty list would pass for a successful sync: the
        # connection stays "active", last_sync_at keeps moving and the balances
        # silently go stale. The next sync that reaches an account clears this.
        if uids and not result:
            # A 5xx, timeout or network failure says nothing about the accounts,
            # so it surfaces as the original error, like any other provider
            # failure, rather than as accounts_unavailable.
            if transient_error is not None:
                raise transient_error
            # Throttling resets on its own: back the whole connection off
            # rather than flag it, and let the next run surface any refusal.
            if self.rate_limited_account_ids:
                raise ProviderRateLimited(
                    f"Enable Banking throttled {len(self.rate_limited_account_ids)} "
                    f"of {len(uids)} account(s) and none synced",
                    retry_after=self.rate_limit_retry_after,
                )
            # Every account wanted the user (or was otherwise refused): say
            # what the user can do about it rather than the generic refusal.
            if presence_refusal is not None:
                raise presence_refusal
            raise ProviderUserActionRequired(
                f"The bank refused all {len(uids)} account(s) on this connection. "
                "Retry later, or reconnect if it keeps failing.",
                code="accounts_unavailable",
            )
        return result

    def _skip_rate_limited(self, uid: str, exc: ProviderRateLimited) -> None:
        self.rate_limited_account_ids.add(uid)
        if exc.retry_after is not None:
            self.rate_limit_retry_after = max(
                self.rate_limit_retry_after or 0.0, exc.retry_after
            )
        else:
            self.rate_limited_without_retry_after = True
        logger.warning(
            "Enable Banking rate-limited account %s; skipping it this run", uid
        )

    async def get_transactions(
        self,
        credentials: dict,
        account_external_id: str,
        since: Optional[date] = None,
        payee_source: str = "auto",
    ) -> list[TransactionData]:
        self._use_credentials(credentials)
        _ = self._session_id(credentials)  # surface expired credentials early
        # Enable Banking reads date_to as an inclusive UTC calendar day, so the
        # window ends on the UTC date regardless of the application calendar;
        # otherwise an application west of UTC would stop short of the day's
        # newest transactions until its own date caught up.
        today = datetime.now(timezone.utc).date()
        if since is not None:
            return await self._fetch_transactions_since(
                account_external_id, since, today, payee_source
            )
        longest = await self._fetch_longest_history(
            account_external_id, today, payee_source
        )
        if longest is not None:
            return longest
        try:
            return await self._fetch_transactions(
                account_external_id,
                _history_start(today, DEFAULT_HISTORY_DAYS),
                today,
                payee_source,
            )
        except httpx.HTTPStatusError as exc:
            if not _is_wrong_period_error(exc.response):
                raise
            logger.warning(
                "Enable Banking rejected a %d-day history window for account %s; "
                "retrying with %d days",
                DEFAULT_HISTORY_DAYS,
                account_external_id,
                FALLBACK_HISTORY_DAYS,
            )
            return await self._fetch_transactions(
                account_external_id,
                _history_start(today, FALLBACK_HISTORY_DAYS),
                today,
                payee_source,
            )

    async def _fetch_longest_history(
        self,
        account_external_id: str,
        today: date,
        payee_source: str,
    ) -> Optional[list[TransactionData]]:
        """The history the bank serves, bounded by INITIAL_HISTORY_DAYS.

        Enable Banking's `longest` strategy asks the ASPSP for the longest
        period it can serve and takes `date_from` as the lower bound, so the
        fetch reaches back as far as the bank allows without the application
        picking that date (issue #792). Full history is only there shortly
        after the authorization, and a background call would be cut at the
        PSD2 window or refused for lack of the user, so it is asked only when
        the user's own request drives the fetch.

        It is an attempt, not a requirement: a bank that refuses it is left to
        the ordinary window, which the caller requests next. None says so; an
        empty list means the bank served nothing. A failure of the bank itself
        is not a refusal and is raised, so the sync retries instead of taking
        a shorter history for a complete one.
        """
        if not self._present_psu_headers():
            return None
        try:
            return await self._fetch_transactions(
                account_external_id,
                _history_start(today, INITIAL_HISTORY_DAYS),
                # No end date: the strategy picks it, as its documentation says.
                None,
                payee_source,
                strategy=LONGEST_HISTORY_STRATEGY,
                page_limit=INITIAL_TRANSACTION_PAGE_LIMIT,
            )
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 408 or status >= 500:
                # A timeout or a server error is the bank failing, not
                # refusing the strategy. Answering with the ordinary window
                # would report a shorter history as a complete one, and the
                # sync would move past the rest.
                raise
            logger.warning(
                "Enable Banking refused the longest history of account %s "
                "with the user present (%s); falling back to %d days",
                account_external_id,
                _refusal_reason(exc),
                DEFAULT_HISTORY_DAYS,
            )
            return None

    async def _fetch_transactions_since(
        self,
        account_external_id: str,
        since: date,
        today: date,
        payee_source: str,
    ) -> list[TransactionData]:
        """The window from `since`, cut to 90 days only when the bank refuses it.

        A connection that has not synced for a while asks for more than 90
        days (the sync rewinds from last_sync_at). Many banks serve that, but
        PSD2 banks may refuse anything older than 90 days without the user
        present, either as WRONG_TRANSACTIONS_PERIOD or the way they refuse
        any background call they do not allow. Only then is the request
        repeated with the last 90 days.

        A cut made on a background request leaves the account marked
        incomplete, so the sync keeps last_sync_at where it was and a later
        sync, one with the user present, asks for the full window again. A
        cut the bank imposes with the user's headers is final: only fresh
        SCA could unlock older data, and a reconnect starts from 90 days
        anyway, so holding the cursor back would only repeat the refusal.
        """
        oldest_background = _history_start(today, DEFAULT_HISTORY_DAYS)
        # Whether the request carries the user's headers decides whether a
        # cut range can still be fetched later.
        refused_in_background = not self._present_psu_headers()
        try:
            return await self._fetch_transactions(
                account_external_id, since, today, payee_source
            )
        except (httpx.HTTPStatusError, ProviderUserActionRequired) as exc:
            if since >= oldest_background:
                raise
            if isinstance(exc, httpx.HTTPStatusError):
                if not _is_wrong_period_error(exc.response):
                    raise
            elif exc.code != "psu_present_required":
                raise
        transactions = await self._fetch_transactions(
            account_external_id, oldest_background, today, payee_source
        )
        if refused_in_background:
            self.incomplete_account_ids.add(account_external_id)
            self.presence_required_account_ids.add(account_external_id)
            logger.warning(
                "Enable Banking refused transactions of account %s from %s without "
                "the user present; fetched from %s and kept the earlier range for a "
                "sync with the user present",
                account_external_id,
                since.isoformat(),
                oldest_background.isoformat(),
            )
        else:
            logger.warning(
                "Enable Banking refused transactions of account %s from %s with the "
                "user present; fetched from %s, the earlier range needs a new consent",
                account_external_id,
                since.isoformat(),
                oldest_background.isoformat(),
            )
        return transactions

    async def _fetch_transactions(
        self,
        account_external_id: str,
        start: date,
        end: Optional[date],
        payee_source: str,
        *,
        strategy: Optional[str] = None,
        page_limit: Optional[int] = None,
    ) -> list[TransactionData]:
        """Every page of one transactions request, from ``start`` to ``end``.

        ``end`` is None with a strategy that picks the end itself (the longest
        history), so `date_to` is left out of the request.
        """
        # Read at call time so a configured cap applies to this fetch.
        cap = page_limit if page_limit is not None else TRANSACTION_PAGE_LIMIT
        date_from = start.isoformat()
        date_to = end.isoformat() if end is not None else None
        collected: list[tuple[TransactionData, Optional[tuple[str, str, str, str]]]] = []
        booked_keys: dict[tuple[str, str, str, str], int] = {}
        pending_keys: dict[tuple[str, str, str, str], int] = {}
        continuation_key: Optional[str] = None
        seen_continuation_keys: set[str] = set()
        # How many entries with a given base id the fetch has returned so far,
        # counted apart for the booked ones and the rest. An identical pair can
        # straddle two pages, so the count runs over the whole fetch; a page the
        # cursor serves twice is dropped whole by its signature, before its
        # entries could be counted again.
        occurrences: dict[tuple[str, str], int] = {}
        page_signatures: set[str] = set()
        self.cancelled_transaction_ids.pop(account_external_id, None)
        for _ in range(cap):
            params: dict[str, Any] = {"date_from": date_from}
            if date_to is not None:
                params["date_to"] = date_to
            if strategy:
                params["strategy"] = strategy
            if continuation_key:
                params["continuation_key"] = continuation_key
            page = await self._request(
                "GET",
                f"/accounts/{account_external_id}/transactions",
                params=params,
            )
            entries = list(self._iter_transactions(page, self._institution_name))
            signature = _page_signature(entries)
            if signature is not None and signature in page_signatures:
                # A broken cursor can serve a page already read, sometimes
                # with a new cursor. Its entries are all here already, so
                # reading them again would duplicate the rows.
                logger.warning(
                    "Enable Banking pagination loop detected for account %s "
                    "(a page was repeated); stopping pagination",
                    account_external_id,
                )
                self.truncated_account_ids.add(account_external_id)
                break
            if signature is not None:
                page_signatures.add(signature)
            for raw_txn, status in entries:
                parsed = self._build_transaction(
                    account_external_id, raw_txn, status, payee_source
                )
                if not parsed:
                    # An entry we can't read (no date, no amount) is still in
                    # the feed: without its id the sync would take its row
                    # for one the bank stopped listing.
                    self.truncated_account_ids.add(account_external_id)
                    continue
                # Identical entries are distinct transactions, listed with
                # nothing to tell them apart. A pending entry and the booked
                # entry it settles keep the same fingerprint, and both can be
                # listed in one fetch: the booked ones count apart, so the
                # booked spelling keeps the id it will have once the pending
                # twin is gone. A cancelled entry counts with the pending ones,
                # which is where it came from, so the survivor of a pair keeps
                # the id it had while both were listed.
                space = "posted" if status == "posted" else "pending"
                slot = (space, parsed.external_id)
                occurrence = occurrences.get(slot, 0)
                occurrences[slot] = occurrence + 1
                if occurrence:
                    parsed.external_id = _repeat_external_id(
                        parsed.external_id, occurrence
                    )
                # A cancelled entry took its slot above, so an identical live
                # one next to it keeps the id it had while both were listed.
                if status == CANCELLED_STATUS:
                    self.cancelled_transaction_ids.setdefault(
                        account_external_id, set()
                    ).add(parsed.external_id)
                    continue
                key = _settlement_key(raw_txn)
                if key is not None:
                    counts = pending_keys if parsed.status == "pending" else booked_keys
                    counts[key] = counts.get(key, 0) + 1
                collected.append((parsed, key))

            next_continuation_key = page.get("continuation_key") or None
            if not next_continuation_key:
                break
            if next_continuation_key in seen_continuation_keys:
                logger.warning(
                    "Enable Banking pagination loop detected for account %s "
                    "(repeated continuation key); stopping pagination",
                    account_external_id,
                )
                self.truncated_account_ids.add(account_external_id)
                break
            seen_continuation_keys.add(next_continuation_key)
            continuation_key = next_continuation_key
        else:
            logger.warning(
                "Enable Banking returned more than %d transaction pages for "
                "account %s; stopping pagination",
                cap,
                account_external_id,
            )
            self.truncated_account_ids.add(account_external_id)
        # While an operation settles, an institution can list it as booked and
        # still as pending in the same response. The two spellings differ (the
        # booked one carries the booking date), so they hash to different ids:
        # both would land, and the pending row would never clear, because the
        # id it already holds is in this batch and the re-key skips a sibling
        # that is still returned. Booked is the truth, so its pending twin is
        # dropped here and the sync re-keys the row it already holds. Only an
        # unambiguous pair counts: a reference shared by several entries on
        # either side is #753's case, where each entry is its own transaction.
        return [
            parsed
            for parsed, key in collected
            if key is None
            or parsed.status != "pending"
            or booked_keys.get(key) != 1
            or pending_keys.get(key) != 1
        ]

    @staticmethod
    def _iter_transactions(page: dict, institution_name: str = ""):
        """Yield (raw_txn, status) tuples handling both nested and flat shapes."""
        body = page.get("transactions")
        if isinstance(body, dict):
            for raw in body.get("booked") or []:
                yield raw, "posted"
            for raw in body.get("pending") or []:
                yield raw, "pending"
        elif isinstance(body, list):
            for raw in body:
                raw_status = (raw.get("status") or "").upper()
                if raw_status in SKIPPED_TRANSACTION_STATUSES:
                    yield raw, CANCELLED_STATUS
                elif raw_status in PENDING_TRANSACTION_STATUSES or (
                    raw_status in UNSETTLED_WITHOUT_REFERENCE_STATUSES
                    and not (raw.get("entry_reference") or "").strip()
                ) or _is_unsettled_card_authorization(raw, institution_name):
                    yield raw, "pending"
                else:
                    yield raw, "posted"

    def _build_transaction(
        self,
        account_uid: str,
        raw: dict,
        status: str,
        payee_source: str,
    ) -> Optional[TransactionData]:
        amount_obj = raw.get("transaction_amount") or {}
        if not isinstance(amount_obj, dict):
            return None
        try:
            amount = Decimal(str(amount_obj.get("amount", "0")))
        except InvalidOperation:
            return None
        indicator = (raw.get("credit_debit_indicator") or "").upper()
        if indicator not in ("DBIT", "CRDT"):
            # Some banks (SEB's reserved card purchases) send no indicator
            # and sign the amount instead: a negative amount left the account.
            indicator = "DBIT" if amount < 0 else "CRDT"
        txn_type = "debit" if indicator == "DBIT" else "credit"
        amount = amount.copy_abs()
        currency = amount_obj.get("currency") or "EUR"
        # The identity below hashes all three dates, so which one is chosen
        # does not move any row's id.
        txn_date = entry_date(raw)
        if not txn_date:
            return None
        additional_value = raw.get("additional_information")
        additional = additional_value.strip() if isinstance(additional_value, str) else ""
        description = _description_remittance(raw.get("remittance_information")) or additional
        if not description:
            creditor = _counterparty_name(raw, "creditor")
            debtor = _counterparty_name(raw, "debtor")
            if indicator == "DBIT":
                description = creditor or debtor or ""
            else:
                description = debtor or creditor or ""
        description = description.strip()[:500] or "Transaction"
        entry_ref = (raw.get("entry_reference") or "").strip()
        external_id = (
            _entry_reference_external_id(entry_ref, amount_obj, raw)
            if entry_ref and entry_ref != "0"
            else _txn_fingerprint(account_uid, raw)
        )
        return TransactionData(
            external_id=external_id,
            description=description,
            amount=amount,
            date=txn_date,
            type=txn_type,
            currency=currency,
            status=status,
            payee=_extract_payee(raw, indicator, payee_source),
            raw_data=raw,
        )

    # ----- credential lifecycle -----

    async def refresh_credentials(self, credentials: dict) -> dict:
        valid_until = credentials.get("valid_until")
        if valid_until:
            try:
                # Accept both RFC3339 with 'Z' and offset forms.
                normalized = valid_until.replace("Z", "+00:00")
                expires_at = datetime.fromisoformat(normalized)
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at <= datetime.now(timezone.utc):
                    raise SessionExpiredError(
                        "Enable Banking session expired; user must re-authorize"
                    )
            except ValueError:
                pass
        # Connections linked before the required headers were stored learn
        # them here, once; the sync saves the returned credentials.
        aspsp = credentials.get("aspsp")
        if isinstance(aspsp, dict) and "required_psu_headers" not in aspsp:
            required = await self._lookup_required_psu_headers(
                aspsp.get("name"), aspsp.get("country")
            )
            if required is not None:
                return {**credentials, "aspsp": {**aspsp, "required_psu_headers": required}}
        return credentials
