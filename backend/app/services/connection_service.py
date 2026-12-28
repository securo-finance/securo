import hashlib
import json
import logging
import re
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from urllib.parse import quote, unquote
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import combinations
from typing import Any, Literal, Optional

from sqlalchemy import and_, case, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.core.currency import same_currency
from app.core.money import (
    CENTS,
    MAX_MONEY_AMOUNT,
    MoneyOutOfRange,
    as_stored_amount,
    bounded_asset_value,
    bounded_fx_rate,
    quantize_bounded_conversion,
)
from app.models.asset import (
    PROVIDER_SELL_DATE_METADATA_KEY,
    PROVIDER_VALUE_DATE_METADATA_KEY,
    PROVIDER_VALUE_METADATA_KEY,
    RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY,
    RESERVE_ASSET_EXTERNAL_ID_PREFIX,
    RESERVE_KEPT_SALE_DATE_METADATA_KEY,
    RESERVE_MISSING_SINCE_METADATA_KEY,
    Asset,
)
from app.models.asset_income import AssetIncome
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue, reported_values
from app.models.bank_connection import LAST_SYNC_FAILURE_KEY, BankConnection
from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.account_connection_link import AccountConnectionLink
from app.models.account_reserved_balance import AccountReservedBalance
from app.models.category import Category
from app.models.category_suggestion import CategorySuggestion
from app.models.document_extraction import DocumentExtraction
from app.models.group_settlement import GroupSettlement
from app.models.institution import Institution
from app.models.invoice import Invoice, InvoiceAllocation, InvoiceDeduction
from app.models.invoice_schedule import InvoiceSchedule
from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
from app.models.reconciliation import ReconciliationSuggestion
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.goal import Goal
from app.models.collection import collection_accounts, collection_asset_groups
from app.models.credit_card_bill import CreditCardBill
from app.models.import_log import ImportLog
from app.models.payee import Payee, PayeeMapping
from app.models.recurring_transaction import RecurringTransaction
from app.models.rule import Rule
from app.models.transaction import (
    PAYEE_REMOVED_KEY,
    SYNC_CATEGORY_KEY,
    USER_EDITED_KEY,
    Transaction,
    with_statement_row,
)
from app.models.transaction_attachment import TransactionAttachment
from app.models.transaction_split import TransactionSplit
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.user import User
from app.plugins.contract import SYNCED_TEXT, column_amount
from app.plugins.provider import is_plugin_provider
from app.providers import get_provider
from app.providers.enable_banking import (
    MAX_VALUE_DATE_LEAD,
    PENDING_TRANSACTION_STATUSES,
    SKIPPED_TRANSACTION_STATUSES,
    booking_date,
    dated_by_booking_only,
    entry_date,
    is_account_txn_id,
    transaction_date as eb_transaction_date,
    rekeyed_txn_id,
    strip_card_hold_stamp,
    strip_sepa_prefix,
)
from app.providers.base import (
    ACCOUNT_READ_KEY,
    AccountData,
    AccountHolder,
    BankProvider,
    BillData,
    HoldingData,
    HoldingTradeData,
    ProviderNotConfiguredError,
    ProviderRateLimited,
    ProviderUserActionRequired,
    ReservedBalanceData,
    SessionExpiredError,
    TransactionData,
    fingerprints_conflict,
    fingerprints_match,
    prefer_fingerprint,
)
from app.providers.market_price import MarketPriceRateLimitedError
from app.services.provider_settings import ensure_account_unchanged, resolve_settings
from app.services import asset_service
from app.services import oauth_state
from app.services import admin_service
from app.services import quota_service
from app.services import asset_income_service, category_line_service, notification_service, reconciliation_service, recurring_match_service
from app.services import recurring_detection_service
from app.services.card_credits import (
    bill_closing_date,
    compute_bill_close_date,
    is_card_payment_credit,
    is_card_refund,
    tx_amount_in_account_currency,
)
from app.core.database import Base
from app.services.text_similarity import (
    ENTRY_TEXT_MATCH,
    entry_text_score,
    entry_text_words,
    normalize_words,
    token_overlap,
)
from app.services.account_service import (
    LIABILITY_ACCOUNT_TYPES,
    _provider_to_internal_balance,
    _recompute_effective_dates,
    keep_balance_as_manual,
    sync_opening_balance_for_connected_account,
)
from app.services.asset_group_service import (
    _unique_default_name,
    ensure_group_for_connection,
)
from app.services.credit_card_service import apply_effective_date
from app.services.rule_engine import merge_notes
from app.services.rule_service import (
    apply_rules_to_settled_transaction,
    apply_rules_to_transaction,
    carry_deferred_actions,
    description_is_manual,
    preview_rules_for_transaction,
    read_description_is_manual,
    rule_payee_ids,
    settle_rows_by_rule,
)
from app.services.card_mirror_service import ignore_mirrored_card_charges
from app.services.card_refund_service import link_card_refunds
from app.services.transfer_detection_service import detect_transfer_pairs
from app.services.fx_rate_service import (
    ACCOUNT_AMOUNT_FROM_BANK,
    ACCOUNT_AMOUNT_FROM_USER,
    rates_in_callers_transaction,
    stamp_account_amount,
    stamp_primary_amount,
)
from app.services.payee_service import (
    find_payee_by_name,
    find_sync_payee,
    get_or_create_payee,
    parse_sync_tax_id,
)
from app.services.transaction_match_service import find_unique_transaction_match
from app.services.workspace_status_service import (
    SUSPENDED_DETAIL,
    hold_active,
    is_suspended,
)

logger = logging.getLogger(__name__)

LOCAL_IMPORT_SOURCES = {"import", "csv", "ofx", "qif", "camt"}

settings = get_settings()

_PROVIDER_SELL_DATE_METADATA_KEY = PROVIDER_SELL_DATE_METADATA_KEY
FAILOVER_DEDUP_ACCOUNTS_KEY = "failover_dedup_account_ids"
RECONNECT_GENERATION_KEY = "reconnect_generation"
SYNC_REVISION_KEY = "sync_revision"


def _with_bumped_sync_revision(settings: Optional[dict]) -> dict:
    """Advance the per-connection committed sync revision stored in settings."""
    current = dict(settings or {})
    prev = current.get(SYNC_REVISION_KEY)
    next_rev = (prev + 1) if isinstance(prev, int) and not isinstance(prev, bool) else 1
    current[SYNC_REVISION_KEY] = next_rev
    return current


def _same_optional_timestamp(
    left: Optional[datetime], right: Optional[datetime]
) -> bool:
    """Compare optional timestamps across SQLite (naive) and PostgreSQL (UTC-aware)."""
    if left is None or right is None:
        return left is right
    if left.tzinfo is not None and right.tzinfo is None:
        return left.astimezone(timezone.utc).replace(tzinfo=None) == right
    if right.tzinfo is not None and left.tzinfo is None:
        return right.astimezone(timezone.utc).replace(tzinfo=None) == left
    return left == right


@dataclass(frozen=True)
class _RegisteredAccountSnapshot:
    """Initial values written when pre-import registration creates a new Account."""

    id: uuid.UUID
    external_id: Optional[str]
    name: str
    display_name: Optional[str]
    type: str
    balance: Decimal
    credit_limit: Optional[Decimal]
    statement_close_day: Optional[int]
    payment_due_day: Optional[int]
    minimum_payment: Optional[Decimal]
    card_brand: Optional[str]
    card_level: Optional[str]


@dataclass(frozen=True)
class _RegisteredLinkSnapshot:
    """Initial values written when pre-import registration creates a new link."""

    id: uuid.UUID
    account_id: uuid.UUID
    external_id: str
    status: str
    is_primary_feed: bool
    last_synced_at: Optional[datetime]


def _failover_dedup_account_ids(settings: Optional[dict]) -> set[str]:
    if not isinstance(settings, dict):
        return set()
    raw = settings.get(FAILOVER_DEDUP_ACCOUNTS_KEY)
    if not isinstance(raw, list):
        return set()
    return {str(item) for item in raw if isinstance(item, str) and item}


def _with_failover_dedup_accounts(
    settings: Optional[dict], account_ids: set[str]
) -> dict:
    updated = dict(settings or {})
    merged = sorted(_failover_dedup_account_ids(updated) | account_ids)
    if merged:
        updated[FAILOVER_DEDUP_ACCOUNTS_KEY] = merged
    else:
        updated.pop(FAILOVER_DEDUP_ACCOUNTS_KEY, None)
    return updated


def _without_failover_dedup_accounts(
    settings: Optional[dict], cleared_ids: set[str]
) -> dict:
    updated = dict(settings or {})
    remaining = sorted(_failover_dedup_account_ids(updated) - cleared_ids)
    if remaining:
        updated[FAILOVER_DEDUP_ACCOUNTS_KEY] = remaining
    else:
        updated.pop(FAILOVER_DEDUP_ACCOUNTS_KEY, None)
    return updated


async def _remember_linked_card(
    session: AsyncSession,
    account: Account,
    masked_number: Optional[str],
    known_numbers: dict[uuid.UUID, set[str]],
) -> None:
    """Register a provider-discovered card final once per credit-card account."""
    if account.type != "credit_card" or not masked_number:
        return
    account_numbers = known_numbers.setdefault(account.id, set())
    if masked_number in account_numbers:
        return
    try:
        # A manual and a scheduled sync can discover the same card at once.
        # Keep the uniqueness conflict inside a savepoint, then reuse the row
        # written by the other sync instead of failing the outer sync.
        async with session.begin_nested():
            session.add(
                AccountCard(
                    workspace_id=account.workspace_id,
                    account_id=account.id,
                    masked_number=masked_number,
                )
            )
            await session.flush()
    except IntegrityError:
        existing = await session.scalar(
            select(AccountCard.id).where(
                AccountCard.account_id == account.id,
                AccountCard.masked_number == masked_number,
            )
        )
        if existing is None:
            raise
    account_numbers.add(masked_number)


def _clean_logo_url(value: object) -> Optional[str]:
    """Normalize a provider-supplied logo to a non-empty string or None.

    Guards the DB column against anything a provider hands back that isn't a
    usable URL (None, empty string, a non-string, or one longer than the
    column — truncating would store a broken URL, so it's dropped), so a
    misbehaving integration can never write junk into a ``logo_url`` column
    or abort a sync with a DataError.
    """
    if isinstance(value, str) and value.strip() and len(value) <= 500:
        return value
    return None


def _clean_institution_name(value: object) -> Optional[str]:
    """Same guard as _clean_logo_url, for the 255-char institution columns."""
    return value[:255] if isinstance(value, str) and value.strip() else None


def _wallet_external_id(connection_external_id: str, account_key: Optional[str]) -> str:
    """The per-account wallet key, squeezed into the 255-char column.

    Truncation alone could collide two accounts; over-long composites keep a
    deterministic digest suffix instead.
    """
    if not account_key:
        return connection_external_id
    key = f"{connection_external_id}::{account_key}"
    if len(key) <= 255:
        return key
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"{key[:214]}::{digest[:39]}"


def _is_auto_wallet_name(name: str, institution_name: str) -> bool:
    """True while a wallet still carries its creation-time auto-name — the
    institution label, possibly with _unique_default_name's " N" suffix."""
    if name == institution_name:
        return True
    return bool(re.fullmatch(re.escape(institution_name) + r" \d+", name))


async def _resolve_institution(
    session: AsyncSession,
    connection_id: uuid.UUID,
    cache: dict[str, Institution],
    acc_data: AccountData,
) -> Optional[Institution]:
    """Get-or-create the Institution row an account's provider hint names.

    Matched by the provider's stable org id when it sends one, so a bank
    renamed on the provider side updates its row in place instead of minting
    a new one (review on #654); name identity is the fallback for servers
    that only send a name. Most Pluggy/Enable connections are one
    institution and never send this hint (returns None, serialization falls
    back to the connection's own fields) — the exception is a Pluggy
    connection spanning a banking group's brokerage arm (issue #723), which
    the provider detects and hints the same way SimpleFIN already does.
    """
    name = _clean_institution_name(acc_data.institution_name)
    if not name:
        return None
    ext = _clean_institution_name(acc_data.institution_external_id)
    key = f"id:{ext}" if ext else f"name:{name}"
    if key in cache:
        return cache[key]

    inst: Optional[Institution] = None
    if ext:
        inst = (
            await session.execute(
                select(Institution).where(
                    Institution.connection_id == connection_id,
                    Institution.external_id == ext,
                )
            )
        ).scalar_one_or_none()
        if inst is None:
            # Adopt a row created before the server sent org ids, so the
            # accounts pointing at it don't get orphaned onto a new row.
            inst = (
                await session.execute(
                    select(Institution).where(
                        Institution.connection_id == connection_id,
                        Institution.external_id.is_(None),
                        Institution.name == name,
                    )
                )
            ).scalar_one_or_none()
            if inst is not None:
                inst.external_id = ext
    else:
        # Name-only hint. Match any row with this name — id-keyed rows
        # included, so a payload that intermittently drops org ids doesn't
        # spawn duplicates. NULLS FIRST keeps the pick deterministic.
        inst = (
            await session.execute(
                select(Institution)
                .where(
                    Institution.connection_id == connection_id,
                    Institution.name == name,
                )
                .order_by(Institution.external_id.asc().nulls_first())
                .limit(1)
            )
        ).scalar_one_or_none()

    if inst is None:
        inst = Institution(
            connection_id=connection_id,
            external_id=ext,
            name=name,
            logo_url=_clean_logo_url(acc_data.institution_logo_url),
        )
        try:
            # Savepoint: a concurrent sync (scheduled + manual) can insert
            # the same identity between our SELECT and this flush. The
            # partial unique index rejects the loser — reuse the winner's
            # row instead of failing the whole sync.
            async with session.begin_nested():
                session.add(inst)
                await session.flush()
        except IntegrityError:
            inst = (
                await session.execute(
                    select(Institution)
                    .where(
                        Institution.connection_id == connection_id,
                        Institution.external_id == ext
                        if ext
                        else Institution.name == name,
                    )
                    .limit(1)
                )
            ).scalar_one()
    else:
        if inst.name != name:
            inst.name = name  # provider-side rename
        # The logo is favicon-derived from the org's website, never user-set,
        # so it follows the provider too — a rename that moves domains would
        # otherwise keep the old bank's icon forever.
        new_logo = _clean_logo_url(acc_data.institution_logo_url)
        if new_logo is not None and inst.logo_url != new_logo:
            inst.logo_url = new_logo
    cache[key] = inst
    return inst

PLUGGY_CATEGORY_MAP = {
    "Eating out": "Alimentação",
    "Restaurants": "Alimentação",
    "Food": "Alimentação",
    "Groceries": "Mercado",
    "Supermarkets": "Mercado",
    "Pharmacy": "Saúde",
    "Health": "Saúde",
    "Taxi and ride-hailing": "Transporte",
    "Transport": "Transporte",
    "Gas": "Transporte",
    "Travel": "Transporte",
    "Housing": "Moradia",
    "Rent": "Moradia",
    "Utilities": "Moradia",
    "Entertainment": "Lazer",
    "Leisure": "Lazer",
    "Education": "Educação",
    "Subscriptions": "Assinaturas",
    "Online services": "Assinaturas",
    # A generic transfer whose other side is not the account's holder (by
    # document or by name) reaches here as "Third party transfers", which is
    # left unmapped: a salary or a Pix to a shop is income or an expense, not
    # a transfer, and rules categorize it. The generic names below are what
    # stays when the provider could not tell who is on the other side.
    "Transfer": "Transferências",
    "Transfers": "Transferências",
    "Wire transfers": "Transferências",
    "Same person transfer": "Transferências",
}


def _sync_assets_enabled(settings: Optional[dict]) -> bool:
    """Return whether provider investment holdings should sync for a connection.

    Missing settings keep the legacy behavior (enabled). Users can opt out per
    connection via Connection settings without disabling account/transaction sync.
    """
    return (settings or {}).get("sync_assets", True) is not False


# Present in BankConnection.settings once a workspace owner has turned on
# trade import from the Performance tab. Provider trades only serve that tab
# and cost a request per holding, so bank sync imports them only for these
# connections.
# Maps each holding whose trades did not add up to the share count they were
# checked against, so it is not fetched again until that count changes.
_HOLDING_TRADES = "holding_trades"
# Why each holding in _HOLDING_TRADES could not be used, for the owner to see.
_HOLDING_TRADE_ISSUES = "holding_trade_issues"
# Holdings first listed already withdrawn whose trades did not add up, so
# they are not fetched again on every sync (issue #1872).
_CLOSED_HOLDING_TRADES = "closed_holding_trades"
# Failed requests per holding in that position; after a few it counts as
# checked, so a request that always fails doesn't cost one every sync.
_CLOSED_HOLDING_TRADE_FAILURES = "closed_holding_trade_failures"
_CLOSED_HOLDING_TRADE_ATTEMPTS = 3
# Last day every open holding's trades were fetched, whether or not its
# share count moved: a sale and a buy-back of the same quantity leave the
# count unchanged and would otherwise never be imported (issue #1872).
_HOLDING_TRADES_REFRESHED = "holding_trades_refreshed"
_HOLDING_TRADES_REFRESH_DAYS = 30

HoldingTradeIssueStatus = Literal["incomplete", "no_history"]


@dataclass(frozen=True)
class HoldingTradeIssue:
    """A connected holding whose provider trades could not be imported."""

    connection_id: uuid.UUID
    asset_id: uuid.UUID
    name: str
    ticker: Optional[str]
    status: HoldingTradeIssueStatus


async def holding_trade_import_status(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[bool, bool, list[HoldingTradeIssue]]:
    """Whether the workspace has synced holdings, whether every connection
    holding them already imports their trades, and the holdings whose
    provider history could not be reconciled with their share count.

    A holding checked before reasons were recorded is reported as
    ``incomplete``: its stored share count shows the provider's history did
    not add up.
    """
    connections = (
        await session.execute(
            select(BankConnection).where(
                BankConnection.workspace_id == workspace_id,
                exists().where(
                    Asset.connection_id == BankConnection.id,
                    # Reserves synced as assets have no trades to import.
                    or_(
                        Asset.external_id.is_(None),
                        ~Asset.external_id.startswith(
                            _RESERVE_ASSET_PREFIX, autoescape=True
                        ),
                    ),
                ),
            )
        )
    ).scalars().all()
    if not connections:
        return False, False, []
    enabled = all(_HOLDING_TRADES in (c.settings or {}) for c in connections)

    unresolved = {
        connection.id: (connection.settings or {}).get(_HOLDING_TRADES) or {}
        for connection in connections
    }
    issues: list[HoldingTradeIssue] = []
    if any(unresolved.values()):
        assets = (
            await session.execute(
                select(Asset).where(
                    Asset.connection_id.in_(
                        [cid for cid, unmatched in unresolved.items() if unmatched]
                    ),
                    Asset.is_archived.is_(False),
                )
            )
        ).scalars().all()
        by_holding = {(asset.connection_id, asset.external_id): asset for asset in assets}
        for connection in connections:
            reasons = (connection.settings or {}).get(_HOLDING_TRADE_ISSUES) or {}
            for external_id in unresolved[connection.id]:
                asset = by_holding.get((connection.id, external_id))
                if asset is None:
                    continue
                reason = reasons.get(external_id)
                issues.append(
                    HoldingTradeIssue(
                        connection_id=connection.id,
                        asset_id=asset.id,
                        name=asset.display_label,
                        ticker=asset.ticker,
                        status=reason if reason == "no_history" else "incomplete",
                    )
                )
    issues.sort(key=lambda issue: (issue.name.casefold(), str(issue.asset_id)))
    return True, enabled, issues


async def enable_holding_trades(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Start importing provider trades for the workspace's connections.

    An explicit owner action: it adds provider requests to every sync of
    connections the owner may not share with the viewer. A connection in
    the middle of a sync is skipped rather than waited for; asking again
    picks it up.
    """

    def pending(connection: BankConnection) -> bool:
        return _HOLDING_TRADES not in (connection.settings or {})

    connections = select(BankConnection).where(BankConnection.workspace_id == workspace_id)
    if not any(pending(c) for c in (await session.execute(connections)).scalars()):
        return
    # Re-read under the lock so a sync's own settings changes are not lost.
    locked = await session.execute(
        connections.with_for_update(skip_locked=True).execution_options(populate_existing=True)
    )
    for connection in locked.scalars():
        if pending(connection):
            connection.settings = {**(connection.settings or {}), _HOLDING_TRADES: {}}
    await session.commit()


def _account_balance(
    acc_data: AccountData, account_type: str, deducted: dict[str, Decimal]
) -> Decimal:
    """Balance to store for a synced account stored as ``account_type``.

    A row stored as another type than the card the provider read it as keeps
    its own type, so it reads the balance a non-card account would.

    Some banks auto-apply idle cash to an investment and the provider reports
    that money both inside the account balance and as a holding (issue #843);
    a SimpleFIN brokerage reports its whole portfolio as the balance and the
    positions as holdings (issue #343). The invested portion leaves the
    account balance only for the accounts in ``deducted``, by the amount
    recorded there (see ``_auto_invested_deductions``); every other account
    keeps the full reported balance so the money is never dropped from net
    worth.
    """
    balance = acc_data.balance
    if account_type != "credit_card" and acc_data.non_card_balance is not None:
        balance = acc_data.non_card_balance
    amount = deducted.get(acc_data.external_id)
    if not amount or acc_data.auto_invested_balance <= 0:
        return balance
    return balance - amount


def _new_account_balance(
    provider: str, acc_data: AccountData, deducted: dict[str, Decimal]
) -> Decimal:
    """``_account_balance`` signed the way every sync stores it."""
    return _provider_to_internal_balance(
        provider,
        acc_data.type,
        _account_balance(acc_data, acc_data.type, deducted),
        available_credit=acc_data.available_credit,
        credit_limit=acc_data.credit_limit if acc_data.type == "credit_card" else None,
    )


async def _sync_reserved_balances(
    session: AsyncSession, account: Account, acc_data: AccountData
) -> None:
    """Mirror the provider's reserved balances for one account.

    ``None`` from the provider means it did not report the collection, so the
    stored rows are left untouched (an unsupported connector must not wipe
    them). A reported list is authoritative: rows whose ``(external_id,
    currency)`` is absent are deleted, the rest are upserted — renames and
    amount changes update in place, so identity is the provider's
    identification, scoped to the parent account, never the label. Zero-amount
    reservations are stored: Open Finance requires them and "reserved nothing"
    is worth seeing.
    """
    if acc_data.reserved_balances is None or account.id is None:
        return

    existing = (
        await session.execute(
            select(AccountReservedBalance).where(
                AccountReservedBalance.account_id == account.id
            )
        )
    ).scalars().all()
    by_key = {(row.external_id, row.currency): row for row in existing}

    seen: set[tuple[str, str]] = set()
    for item in acc_data.reserved_balances:
        key = (item.external_id, item.currency)
        seen.add(key)
        row = by_key.get(key)
        if row is None:
            row = AccountReservedBalance(
                # The connection owner's workspace, matching the account
                # row, never the caller's (ADR 0002).
                workspace_id=account.workspace_id,
                account_id=account.id,
                external_id=item.external_id,
                name=item.name,
                currency=item.currency,
                amount=item.amount,
            )
            session.add(row)
            by_key[key] = row
        else:
            row.name = item.name
            row.amount = item.amount

    for key, row in by_key.items():
        if key not in seen:
            await session.delete(row)

    await session.flush()


# Present and true in BankConnection.settings when the owner chose to count
# the connection's reserved balances as assets (ADR 0093). Off by default:
# whether a bank's balance already includes its reserves is not known.
_RESERVES_AS_ASSETS = "reserves_as_assets"
# Asset.external_id of a reserve synced as an asset:
# "reserved:{account}:{reserve}:{currency}", each part percent-encoded so a
# ":" in a provider id cannot shift the parts. A plugin connection's account
# part starts with "{connection}/", as its holdings' ids start with the
# connection: every connection of a plugin shares one source. The holdings sync and the auto-invested
# deduction leave these assets alone.
_RESERVE_ASSET_PREFIX = RESERVE_ASSET_EXTERNAL_ID_PREFIX
# Longest encoded account id kept as is; a longer one is hashed, so the
# account namespace stays bounded and the reserve part always fits.
_RESERVE_ACCOUNT_ID_MAX = 100
# Longest encoded plugin connection id kept as is, hashed past it.
_RESERVE_CONNECTION_ID_MAX = 65


def _reserves_as_assets_enabled(settings: Optional[dict]) -> bool:
    return (settings or {}).get(_RESERVES_AS_ASSETS) is True


def _reserve_account_namespace(
    connection: BankConnection, account_external_id: str, *, scoped: bool = True
) -> str:
    """The key prefix every reserve asset of one account starts with.

    Percent-encoding leaves no ":" in the account part, so one account's
    prefix never matches another's keys. "#" is encoded too, so a hashed
    namespace cannot collide with a plain one. A native provider's ids are
    its own across connections, so a reconnected bank adopts its assets; a
    plugin's are scoped by the connection, like its holdings
    (``PluginPayloadProvider``). ``scoped=False`` gives a plugin's earlier
    key, which had no connection part.
    """
    encoded = quote(account_external_id, safe="")
    if len(encoded) > _RESERVE_ACCOUNT_ID_MAX:
        encoded = "#" + hashlib.sha256(account_external_id.encode("utf-8")).hexdigest()
    if scoped and is_plugin_provider(connection.provider) and connection.external_id:
        # A bare "/" never appears in an encoded id, so a scoped namespace
        # never equals an unscoped one, whatever the account ids are. A
        # connection id is a UUID; a longer one is hashed like an account's.
        scope = quote(connection.external_id, safe="")
        if len(scope) > _RESERVE_CONNECTION_ID_MAX:
            scope = "#" + hashlib.sha256(connection.external_id.encode("utf-8")).hexdigest()
        encoded = f"{scope}/{encoded}"
    return f"{_RESERVE_ASSET_PREFIX}{encoded}:"


def _reserve_asset_external_id(
    connection: BankConnection,
    account_external_id: str,
    item: ReservedBalanceData,
    *,
    scoped: bool = True,
) -> str:
    """The asset key of one reserve, within the 255-char column."""
    namespace = _reserve_account_namespace(connection, account_external_id, scoped=scoped)
    key = f"{namespace}{quote(item.external_id, safe='')}:{quote(item.currency, safe='')}"
    if len(key) <= 255:
        return key
    return _hashed_reserve_key(namespace, item)


def _hashed_reserve_key(namespace: str, item: ReservedBalanceData) -> str:
    """The key a reserve takes when its plain key would pass 255 characters."""
    digest = hashlib.sha256(
        f"{item.external_id}\0{item.currency}".encode("utf-8")
    ).hexdigest()
    return f"{namespace}#{digest}"


def _reserve_from_key(suffix: str) -> Optional[tuple[str, str]]:
    """The (reserve, currency) a plain key's part after its namespace names."""
    if suffix.startswith("#") or suffix.count(":") != 1:
        return None
    reserve, currency = suffix.split(":")
    return unquote(reserve), unquote(currency)


def _is_reserve_asset_id(external_id: Optional[str]) -> bool:
    return bool(external_id) and external_id.startswith(_RESERVE_ASSET_PREFIX)


def _synced_sale_date(asset: Asset) -> bool:
    """Whether the asset's sale date is one the sync set, not the user's."""
    return asset.sell_date is not None and (asset.external_metadata or {}).get(
        PROVIDER_SELL_DATE_METADATA_KEY
    ) == asset.sell_date.isoformat()


def _archive_reserve_asset(asset: Asset, *, sold_on: Optional[date] = None) -> None:
    """Archive a reserve asset as the sync's doing, so the sync can restore it.

    ``sold_on`` is given when the reserve left the provider's list: like a
    holding the sync archives (#2376), the sale date keeps the days it was
    held in the past totals. A date already set stays. Turning the switch
    off or deleting the connection gives none: that money is not counted.
    """
    asset.is_archived = True
    metadata = {
        **(asset.external_metadata or {}),
        RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY: True,
    }
    if sold_on is not None and asset.sell_date is None:
        asset.sell_date = sold_on
        metadata[PROVIDER_SELL_DATE_METADATA_KEY] = sold_on.isoformat()
    asset.external_metadata = metadata


async def _mark_reserve_assets_archived(
    session: AsyncSession, connection_id: uuid.UUID
) -> None:
    """Mark the active reserve assets a deleted connection leaves behind.

    The connection's assets are archived with it; marking its active reserve
    assets as archived by sync lets a reconnect that reports the reserve
    again restore them. One the user archived stays unmarked, and archived.
    """
    # Locked and read fresh, as in _sync_reserve_assets: an archive the user
    # saves meanwhile is not marked as the sync's.
    for asset in (
        await session.scalars(
            select(Asset)
            .where(
                Asset.connection_id == connection_id,
                Asset.is_archived.is_(False),
                Asset.external_id.startswith(_RESERVE_ASSET_PREFIX, autoescape=True),
            )
            .order_by(Asset.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all():
        _archive_reserve_asset(asset)
    await session.flush()


async def _lock_reserves_switch(session: AsyncSession, connection: BankConnection) -> None:
    """Take the connection lock again and use the reserves switch it saved.

    Anything that commits during the sync (a rate fetched on demand to stamp
    a transaction does) releases the connection lock, so a settings save can
    change the switch meanwhile. Reconciling with the value read at the
    start would undo that save, and the settings committed at the end would
    write the old switch back.
    """
    with session.no_autoflush:
        saved = await session.scalar(
            select(BankConnection.settings)
            .where(BankConnection.id == connection.id)
            .with_for_update()
        )
    saved = saved or {}
    current = connection.settings or {}
    if saved.get(_RESERVES_AS_ASSETS) == current.get(_RESERVES_AS_ASSETS):
        return
    merged = {k: v for k, v in current.items() if k != _RESERVES_AS_ASSETS}
    if _RESERVES_AS_ASSETS in saved:
        merged[_RESERVES_AS_ASSETS] = saved[_RESERVES_AS_ASSETS]
    connection.settings = merged


async def _move_to_connection_wallet(
    session: AsyncSession, asset: Asset, connection: BankConnection, user_id: uuid.UUID
) -> None:
    """Put a reserve asset another connection made into this connection's wallet.

    One the user moved to a wallet of their own stays there.
    """
    if asset.group_id is not None:
        group = await session.get(AssetGroup, asset.group_id)
        if group is not None and (
            group.source == "manual" or group.connection_id == connection.id
        ):
            return
    wallet = await ensure_group_for_connection(
        session,
        user_id=user_id,
        connection_id=connection.id,
        source=connection.provider,
        external_id=_wallet_external_id(connection.external_id, None),
        default_name=connection.institution_name or asset.name,
        workspace_id=connection.workspace_id,
    )
    asset.group_id = wallet.id


async def _rekey_reserve_assets(
    session: AsyncSession,
    connection: BankConnection,
    old_external_id: Optional[str],
    new_external_id: str,
    *,
    from_connection: Optional[BankConnection] = None,
    account_id: Optional[uuid.UUID] = None,
) -> None:
    """Move an account's reserve assets to the keys its new id gives.

    A provider that hands an account a new id (a reauthorisation) keeps its
    reserves: without the move, the next sync would add each one again and
    count it twice, with its history left on the old asset. The same holds
    when another connection's feed takes the account over (the bank
    connected again after its first connection broke, or the other feed of
    a joint account): ``from_connection``'s assets follow the account to
    ``connection``, its owner and its wallet, whose switch decides from then
    on. One that cannot follow (another workspace or provider) leaves as a
    gone reserve does, sold that day, and the reserves the old provider
    reported for the account (``account_id``) go with it, so switching the
    new connection on never makes assets of them. An asset whose new key is
    already taken leaves the same way, so the reserve never counts twice.
    """
    source = from_connection or connection
    moving = source.id != connection.id
    if not old_external_id or (not moving and old_external_id == new_external_id):
        return
    # A plugin's key from before the connection scope moves too, when it is
    # this connection's: the sync adopts it only under the account's own id.
    olds = {
        _reserve_account_namespace(source, old_external_id),
        _reserve_account_namespace(source, old_external_id, scoped=False),
    }
    new = _reserve_account_namespace(connection, new_external_id)
    assets = (
        await session.scalars(
            select(Asset)
            .where(
                Asset.workspace_id == source.workspace_id,
                Asset.source == source.provider,
                Asset.connection_id == source.id,
                or_(
                    *(
                        Asset.external_id.startswith(old, autoescape=True)
                        for old in olds
                    )
                ),
            )
            .order_by(Asset.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    if (
        moving
        and account_id is not None
        and (
            source.provider != connection.provider
            or source.workspace_id != connection.workspace_id
        )
    ):
        await session.execute(
            delete(AccountReservedBalance).where(
                AccountReservedBalance.account_id == account_id
            )
        )
    if not assets:
        return
    today = app_today()

    async def leave(asset: Asset) -> None:
        if asset.sell_date is None or _synced_sale_date(asset):
            await _reserve_missing(session, asset, today, enabled=True)

    if moving and (
        source.workspace_id != connection.workspace_id
        or source.provider != connection.provider
    ):
        for asset in assets:
            await leave(asset)
        return
    taken = set(
        (
            await session.scalars(
                select(Asset.external_id).where(
                    Asset.workspace_id == connection.workspace_id,
                    Asset.source == connection.provider,
                    Asset.external_id.startswith(new, autoescape=True),
                )
            )
        ).all()
    )
    def digest(reserve_id: str, currency: str) -> str:
        return "#" + hashlib.sha256(f"{reserve_id}\0{currency}".encode("utf-8")).hexdigest()

    # A hashed key names its reserve only by digest: one whose plain key the
    # new namespace already holds, or receives below, is taken too.
    taken_digests = set()
    for key in taken:
        held = _reserve_from_key(key[len(new):]) if key else None
        if held is not None:
            taken_digests.add(digest(*held))
    for asset in assets:
        current = asset.external_id or ""
        old = max((o for o in olds if current.startswith(o)), key=len)
        suffix = current[len(old):]
        named = _reserve_from_key(suffix)
        if named is None and suffix in taken_digests:
            await leave(asset)
            continue
        # The new id can make a plain key too long; built by the same rule,
        # it is hashed then. A hashed one stays hashed: the sync finds it.
        reserve = (
            ReservedBalanceData(
                external_id=named[0], name=None, currency=named[1], amount=Decimal(0)
            )
            if named is not None
            else None
        )
        key = (
            _reserve_asset_external_id(connection, new_external_id, reserve)
            if reserve is not None
            else new + suffix
        )
        # Its twin may sit under the other form of the key: plain here,
        # hashed there, or the other way round.
        twin_taken = reserve is not None and _hashed_reserve_key(new, reserve) in taken
        if (key in taken and key != current) or twin_taken:
            await leave(asset)
            continue
        taken.add(key)
        if named is not None:
            taken_digests.add(digest(*named))
        asset.external_id = key
        if moving:
            asset.connection_id = connection.id
            asset.user_id = connection.user_id
            await _move_to_connection_wallet(session, asset, connection, connection.user_id)
            if not _reserves_as_assets_enabled(connection.settings):
                # As saving the switch off there would.
                _switch_reserve_asset_off(asset)
    await session.flush()


async def _locked_reserve_assets(
    session: AsyncSession, connection: BankConnection, *, with_orphans: bool
) -> list[Asset]:
    """This connection's reserve assets, and a deleted connection's, locked.

    Locked and read fresh: a user archiving one meanwhile waits for the
    caller, which never acts on an archive marker it cached. Another live
    connection's assets stay unlocked, so its sync never waits on this one,
    and the order is fixed, so two syncs adopting the same orphans lock
    them in the same order.
    """
    owners = [Asset.connection_id == connection.id]
    if with_orphans:
        # A deleted connection's: its id cleared, or pointing nowhere where
        # the database does not enforce the key.
        owners.append(Asset.connection_id.is_(None))
        owners.append(~exists().where(BankConnection.id == Asset.connection_id))
    return list(
        (
            await session.scalars(
                select(Asset)
                .where(
                    Asset.workspace_id == connection.workspace_id,
                    Asset.source == connection.provider,
                    Asset.external_id.startswith(_RESERVE_ASSET_PREFIX, autoescape=True),
                    or_(*owners),
                )
                .order_by(Asset.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    )


def _missing_since(asset: Asset) -> Optional[date]:
    """The first day a complete list left the asset's reserve out, if it is gone."""
    value = (asset.external_metadata or {}).get(RESERVE_MISSING_SINCE_METADATA_KEY)
    return date.fromisoformat(value) if isinstance(value, str) else None


def _archived_by_sync(asset: Asset) -> bool:
    return asset.is_archived and bool(
        (asset.external_metadata or {}).get(RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY)
    )


async def _switch_reserve_assets_off(
    session: AsyncSession, connection: BankConnection
) -> None:
    """Archive the reserve assets the connection made, as the owner switched off.

    Only saving the switch does this: a sync with it off archives nothing,
    so an asset the user restores meanwhile stays restored. Only this
    connection's assets: an orphan of a deleted connection is adopted by a
    matching reserve when the switch is on, never archived by another
    connection that has it off.
    """
    for asset in await _locked_reserve_assets(session, connection, with_orphans=False):
        _switch_reserve_asset_off(asset)
    await session.flush()


def _switch_reserve_asset_off(asset: Asset) -> None:
    """One reserve asset as the switch off leaves it: archived, counting nowhere."""
    if not asset.is_archived:
        _archive_reserve_asset(asset)
    elif _synced_sale_date(asset) and asset.sell_date is not None:
        # A reserve that had left the list kept its past days with a sale
        # date, whoever archived it since; off, the owner says it never
        # counted. The date is kept aside for a switch back on, and the
        # archive stays as it is.
        kept = asset.sell_date.isoformat()
        asset.sell_date = None
        metadata = {
            k: v
            for k, v in (asset.external_metadata or {}).items()
            if k != PROVIDER_SELL_DATE_METADATA_KEY
        }
        metadata[RESERVE_KEPT_SALE_DATE_METADATA_KEY] = kept
        asset.external_metadata = metadata


def _restore_kept_sale_date(asset: Asset) -> None:
    """Put back the sale date switch-off kept aside, if the user left it be.

    One the user restored meanwhile is theirs and stays as it is (a user
    archive or restore also drops the kept date, in ``update_asset``).
    """
    kept = (asset.external_metadata or {}).get(RESERVE_KEPT_SALE_DATE_METADATA_KEY)
    if kept is None:
        return
    metadata = {
        k: v
        for k, v in (asset.external_metadata or {}).items()
        if k != RESERVE_KEPT_SALE_DATE_METADATA_KEY
    }
    if asset.is_archived and asset.sell_date is None:
        asset.sell_date = date.fromisoformat(kept)
        metadata[PROVIDER_SELL_DATE_METADATA_KEY] = kept
    asset.external_metadata = metadata or None


def _date_gone_reserve(asset: Asset) -> None:
    """Sell, on the day its reserve left, an asset switch-off archived.

    A reserve that leaves while the switch is off has its asset archived
    with no sale date; once the switch is on it takes the day the reserve
    left the list, so its past counts up to that day and not after.
    """
    since = _missing_since(asset)
    if since is None or asset.sell_date is not None or not _archived_by_sync(asset):
        return
    asset.sell_date = since
    asset.external_metadata = {
        **(asset.external_metadata or {}),
        PROVIDER_SELL_DATE_METADATA_KEY: since.isoformat(),
    }


def _reserve_reported(asset: Asset, *, enabled: bool) -> Optional[date]:
    """Record that a complete list reports the asset's reserve.

    Returns the day its current absence began, if it had left, for the zero
    that keeps the days it was gone out of the past totals; a sale date it
    keeps is no absence once the reserve is reported again. With the switch on,
    an asset the sync archived comes back and the sale date the sync gave it
    goes; one the user archived stays archived, its sale date too, so a
    restore by the user can still clear it. With the switch off, only the
    record changes: the sale date switch-off kept aside goes too, since the
    reserve is no longer gone.
    """
    gone_since = _missing_since(asset)
    if not enabled:
        drop = {RESERVE_MISSING_SINCE_METADATA_KEY, RESERVE_KEPT_SALE_DATE_METADATA_KEY}
        asset.external_metadata = {
            k: v for k, v in (asset.external_metadata or {}).items() if k not in drop
        } or None
        return gone_since
    _restore_kept_sale_date(asset)
    sold_on = asset.sell_date if _synced_sale_date(asset) else None
    if _archived_by_sync(asset):
        asset.is_archived = False
        if sold_on is not None:
            asset.sell_date = None
    # A sale date the sync set keeps its marker while it stays (the user
    # archived the asset), so a restore by the user can still clear it.
    asset.external_metadata = (
        {PROVIDER_SELL_DATE_METADATA_KEY: asset.sell_date.isoformat()}
        if asset.sell_date is not None and _synced_sale_date(asset)
        else None
    )
    return gone_since


async def _reserve_missing(
    session: AsyncSession, asset: Asset, today: date, *, enabled: bool
) -> None:
    """Record that a complete list leaves the asset's reserve out.

    Only the first day it is missing counts as its leaving: a zero that day
    keeps the days it is gone out of the past totals once the asset counts
    again, whoever archived it and whatever the switch, and with the switch
    on the sync archives the asset, sold that day so its past still counts.
    One the user restores while its reserve is gone stays restored, at zero.
    """
    if _missing_since(asset) is not None:
        return
    asset.external_metadata = {
        **(asset.external_metadata or {}),
        RESERVE_MISSING_SINCE_METADATA_KEY: today.isoformat(),
    }
    await _upsert_asset_value_for_today(session, asset, Decimal(0), today)
    if enabled and not asset.is_archived:
        _archive_reserve_asset(asset, sold_on=today)


async def _reserve_key_taken(
    session: AsyncSession, connection: BankConnection, external_id: str
) -> bool:
    """Whether another live connection already has an asset under this key."""
    return (
        await session.scalar(
            select(Asset.id)
            .where(
                Asset.workspace_id == connection.workspace_id,
                Asset.source == connection.provider,
                Asset.external_id == external_id,
            )
            .limit(1)
        )
    ) is not None


async def _sync_reserve_assets(
    session: AsyncSession,
    user_id: uuid.UUID,
    connection: BankConnection,
    accounts: list[tuple[Account, Optional[list[ReservedBalanceData]]]],
) -> None:
    """Follow each reserved balance, as an asset when the connection asks for it.

    A provider reports reserves (Mercado Pago cofrinhos) beside the account
    balance, and for some banks the balance leaves them out. With the
    connection's ``reserves_as_assets`` switch on, each reserve becomes an
    asset in the connection's wallet, valued at its amount on every sync, so
    it counts in net worth and keeps a history (ADR 0022, ADR 0093).

    Whether a reserve is there is recorded apart from who archived its
    asset: every complete list stores the amount of each reserve it reports,
    and a zero on the first day one is missing, whatever the switch and
    whoever archived the asset, unless the user entered its sale date. Only
    the switch on lets the sync create, restore, adopt or archive assets;
    with it off the reserves stay display-only and the assets as they are
    (saving the switch off archived them), so switching on again finds
    their history whole.

    An account whose reserves came back ``None`` (unreported or incomplete)
    keeps its assets untouched, like its reserve rows. A closed account
    comes as an empty list: its reserves stop counting, as its balance does.
    """
    source = connection.provider
    enabled = _reserves_as_assets_enabled(connection.settings)
    # A deleted connection's assets are followed too: switched on, a matching
    # reserve adopts one; off, the sync only records whether it is there.
    stored = await _locked_reserve_assets(session, connection, with_orphans=True)
    by_external: dict[str, Asset] = {
        asset.external_id: asset for asset in stored if asset.external_id
    }

    if enabled:
        for asset in stored:
            # Back on: this connection's reserves that had left the list take
            # their sale dates back. A deleted connection's asset does when a
            # reserve adopts it below.
            if asset.connection_id == connection.id:
                _restore_kept_sale_date(asset)
                _date_gone_reserve(asset)

    today = app_today()
    wallet: Optional[AssetGroup] = None
    for account, reserves in accounts:
        if reserves is None or not account.external_id:
            continue
        prefix = _reserve_account_namespace(connection, account.external_id)
        legacy_prefix = _reserve_account_namespace(
            connection, account.external_id, scoped=False
        )
        seen: set[str] = set()
        for item in reserves:
            external_id = _reserve_asset_external_id(connection, account.external_id, item)
            seen.add(external_id)
            name = ((item.name or "").strip() or account.name)[:255]
            left_on: Optional[date] = None
            asset = by_external.get(external_id)
            if asset is None:
                # A plugin connection's asset from before its key carried the
                # connection takes the new key, keeping its id and history.
                legacy_id = _reserve_asset_external_id(
                    connection, account.external_id, item, scoped=False
                )
                legacy = by_external.get(legacy_id)
                if legacy is None or legacy.connection_id != connection.id:
                    # A rebind to a shorter account id leaves a hashed key
                    # where the reserve now has a plain one.
                    legacy_id = _hashed_reserve_key(prefix, item)
                    legacy = by_external.get(legacy_id)
                if (
                    legacy is not None
                    and legacy_id != external_id
                    and legacy.connection_id == connection.id
                ):
                    del by_external[legacy_id]
                    legacy.external_id = external_id
                    by_external[external_id] = asset = legacy
            if asset is None:
                if not enabled or await _reserve_key_taken(session, connection, external_id):
                    # Off, no asset is made; a key another live connection
                    # already holds stays its own.
                    continue
                if wallet is None:
                    wallet = await ensure_group_for_connection(
                        session,
                        user_id=user_id,
                        connection_id=connection.id,
                        source=source,
                        external_id=_wallet_external_id(connection.external_id, None),
                        default_name=connection.institution_name or account.name,
                        institution_id=account.institution_id,
                        workspace_id=connection.workspace_id,
                    )
                asset = Asset(
                    user_id=user_id,
                    workspace_id=connection.workspace_id,
                    connection_id=connection.id,
                    source=source,
                    external_id=external_id,
                    name=name,
                    type="investment",
                    currency=item.currency,
                    valuation_method="manual",
                    group_id=wallet.id,
                )
                session.add(asset)
                await session.flush()
                by_external[external_id] = asset
            else:
                left_on = _reserve_reported(asset, enabled=enabled)
                if enabled:
                    adopted = asset.connection_id != connection.id
                    asset.name = name
                    asset.currency = item.currency
                    asset.connection_id = connection.id
                    asset.user_id = user_id
                    if adopted:
                        await _move_to_connection_wallet(session, asset, connection, user_id)
            # A reserve the user keeps archived still records what it holds,
            # so restoring it later shows today's amount, not an old one.
            if asset.sell_date is None or _synced_sale_date(asset):
                # In cents, as the reserve rows the switch reads keep them.
                try:
                    amount = item.amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                except InvalidOperation:
                    amount = item.amount  # past any column; the upsert skips it
                stored_today = await _upsert_asset_value_for_today(
                    session, asset, amount, today
                )
                if stored_today and left_on is not None and left_on < today:
                    # It was gone from that day: a zero there keeps those
                    # days out of the past totals once the sale date goes.
                    await _upsert_asset_value_for_today(
                        session, asset, Decimal(0), left_on
                    )
        for external_id, asset in by_external.items():
            if external_id in seen:
                continue
            # A legacy key is followed only when it is this connection's own.
            if not (
                external_id.startswith(prefix)
                or (
                    external_id.startswith(legacy_prefix)
                    and asset.connection_id == connection.id
                )
            ):
                continue
            if asset.sell_date is not None and not _synced_sale_date(asset):
                continue  # a sale date the user entered says what happened
            await _reserve_missing(session, asset, today, enabled=enabled)
            if enabled and asset.connection_id == connection.id:
                _date_gone_reserve(asset)
    await session.flush()


async def _apply_reserves_as_assets(
    session: AsyncSession, connection: BankConnection
) -> None:
    """Turn the stored reserves into assets, or archive them, right away.

    Run when the owner flips the switch, so the assets page changes without
    waiting for the next sync. Reads the reserves the last sync stored.
    """
    if not _reserves_as_assets_enabled(connection.settings):
        await _switch_reserve_assets_off(session, connection)
        return
    accounts = (
        await session.scalars(
            select(Account).where(
                Account.connection_id == connection.id,
                Account.is_closed.is_(False),
            )
        )
    ).all()
    rows = (
        await session.scalars(
            select(AccountReservedBalance).where(
                AccountReservedBalance.account_id.in_([a.id for a in accounts])
            )
        )
    ).all()
    by_account: dict[uuid.UUID, list[ReservedBalanceData]] = {}
    for row in rows:
        by_account.setdefault(row.account_id, []).append(
            ReservedBalanceData(
                external_id=row.external_id,
                name=row.name,
                currency=row.currency,
                amount=row.amount,
            )
        )
    await _sync_reserve_assets(
        session,
        connection.user_id,
        connection,
        [(account, by_account.get(account.id)) for account in accounts],
    )


async def _fetch_holdings(
    session: AsyncSession,
    connection: BankConnection,
    credentials: dict,
    provider: BankProvider | None = None,
) -> Optional[list[HoldingData]]:
    """Fetch the connection's holdings, or None when the provider call fails.

    Provider-side failures are tolerated (not every connector exposes
    investment data, and a brokerage hiccup must not break the bank-account
    sync), so they are logged and reported as None.
    """
    try:
        provider = provider or get_provider(
            connection.provider, settings=await resolve_settings(session, connection.workspace_id)
        )
        # A plugin's payload may leave holdings out of a run: nothing to sync.
        if getattr(provider, "holdings_fetched", True) is False:
            return None
        return await provider.get_holdings(credentials)
    except Exception:  # noqa: BLE001
        logger.exception(
            "Failed to fetch holdings for connection %s", connection.id
        )
        return None


@dataclass(frozen=True)
class _CountedHolding:
    """A holding that stays counted in net worth after this sync."""

    account_external_id: Optional[str]  # None: not attributable to an account
    value: Decimal
    currency: str


def _provider_sell_date_reverts(asset: Asset) -> bool:
    """Whether a live payload clears this asset's sell date.

    Only a sell date the sync itself set for a provider withdrawal
    (TOTAL_WITHDRAWAL) is reversible; a date the user entered stays.
    """
    if asset.sell_date is None:
        return False
    metadata = asset.external_metadata or {}
    return (
        str(metadata.get("status") or "").upper() == "TOTAL_WITHDRAWAL"
        and metadata.get(_PROVIDER_SELL_DATE_METADATA_KEY)
        == asset.sell_date.isoformat()
    )


def _archive_sell_date_reverts(asset: Asset, connection_id: uuid.UUID) -> bool:
    """Whether re-adopting this archived asset clears the sale date the sync
    gave it when the provider stopped sending the holding.
    """
    if asset.sell_date is None or not asset.is_archived:
        return False
    if asset.connection_id == connection_id:
        return False
    marker = (asset.external_metadata or {}).get(_PROVIDER_SELL_DATE_METADATA_KEY)
    return marker == asset.sell_date.isoformat()


def _stays_counted(existing: Optional[Asset], connection_id: uuid.UUID) -> bool:
    """Whether a live holding leaves its asset counted after ``_sync_holdings``.

    Mirrors what the assets sync keeps: a user-set sell date survives, and
    an archived asset is only unarchived when the holding moved to another
    connection.
    """
    if existing is None:
        return True
    if (
        existing.sell_date is not None
        and not _provider_sell_date_reverts(existing)
        and not _archive_sell_date_reverts(existing, connection_id)
    ):
        return False
    return not (existing.is_archived and existing.connection_id == connection_id)


async def _counted_holdings(
    session: AsyncSession,
    connection: BankConnection,
    holdings: Optional[list[HoldingData]],
    accounts_data: list[AccountData],
) -> list[_CountedHolding]:
    """Holdings this sync leaves counted in net worth, with their owners.

    A fetched payload decides on its own: withdrawn positions are not
    counted, and neither are positions whose stored asset the user sold or
    archived, since the assets sync keeps that state. Without a payload
    (asset sync disabled, or the fetch failed) the assets sync does not run
    and whatever it stored last stays in place, so the answer comes from
    the database: every live (not archived, not sold) asset this
    connection's holdings sync owns, at its latest stored value. Its owner
    is read back from the per-account wallet the sync put it in; any other
    wallet means unattributed.
    """
    if holdings is not None:
        live = [h for h in holdings if not h.is_withdrawn]
        if not live:
            return []
        existing_by_external = {
            asset.external_id: asset
            for asset in (
                await session.scalars(
                    select(Asset).where(
                        Asset.workspace_id == connection.workspace_id,
                        Asset.source == connection.provider,
                        Asset.external_id.in_([h.external_id for h in live]),
                    )
                )
            ).all()
        }
        return [
            _CountedHolding(h.account_external_id, h.current_value, h.currency)
            for h in live
            if _stays_counted(existing_by_external.get(h.external_id), connection.id)
        ]

    latest_value = (
        select(AssetValue.amount)
        .where(AssetValue.asset_id == Asset.id, reported_values())
        .order_by(AssetValue.date.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = (
        await session.execute(
            select(AssetGroup.external_id, latest_value, Asset.currency)
            .select_from(Asset)
            .outerjoin(AssetGroup, Asset.group_id == AssetGroup.id)
            .where(
                Asset.workspace_id == connection.workspace_id,
                Asset.source == connection.provider,
                Asset.connection_id == connection.id,
                Asset.external_id.is_not(None),
                # Reserves synced as assets are not in the balance, so
                # they never stand for its auto-invested part.
                ~Asset.external_id.startswith(_RESERVE_ASSET_PREFIX, autoescape=True),
                Asset.is_archived.is_(False),
                Asset.sell_date.is_(None),
            )
        )
    ).all()
    account_by_wallet = {
        _wallet_external_id(connection.external_id, acc.external_id): acc.external_id
        for acc in accounts_data
        if acc.external_id
    }
    return [
        _CountedHolding(
            account_by_wallet.get(key) if key else None,
            Decimal(value) if value is not None else Decimal(0),
            currency,
        )
        for key, value, currency in rows
    ]


# How far an unattributed holding's value may sit from an account's
# auto-invested balance and still count as the same money: the larger of
# 0.1% and 1.00 in the account currency. The two figures come from different
# provider endpoints and can drift by about a day's yield, not more; a wider
# window lets an unrelated investment of similar size pass for the
# auto-invested money (issue #1459).
_AUTO_INVEST_MATCH_RELATIVE = Decimal("0.001")
_AUTO_INVEST_MATCH_ABSOLUTE = Decimal("1")


def _mirrors_auto_invested(holding: _CountedHolding, acc: AccountData) -> bool:
    """Whether an unattributed holding looks like this account's auto-invested money."""
    if holding.currency != acc.currency or not holding.value.is_finite():
        return False
    tolerance = max(
        acc.auto_invested_balance * _AUTO_INVEST_MATCH_RELATIVE,
        _AUTO_INVEST_MATCH_ABSOLUTE,
    )
    return abs(holding.value - acc.auto_invested_balance) <= tolerance


def _all_together_mirror_auto_invested(
    holdings: list[_CountedHolding], acc: AccountData
) -> bool:
    """Whether two or more holdings, all of them together, match the auto-invested balance.

    Banco do Brasil spreads the money behind its automatic redemption over
    several investments (two CDBs, issue #2392), and none of them matches
    the balance alone. Only the sum of every positive holding in the
    account's currency is compared, with a single holding's tolerance: a
    part of them adding up to the balance can be a coincidence among
    unrelated investments, and deducting on it would drop money from net
    worth (issue #1459). The whole investments payload equal to the
    auto-invested balance is one comparison, not a search for a fit.
    """
    values = [
        h.value
        for h in holdings
        if h.currency == acc.currency and h.value.is_finite() and h.value > 0
    ]
    if len(values) < 2:
        return False
    tolerance = max(
        acc.auto_invested_balance * _AUTO_INVEST_MATCH_RELATIVE,
        _AUTO_INVEST_MATCH_ABSOLUTE,
    )
    return abs(sum(values, Decimal(0)) - acc.auto_invested_balance) <= tolerance


def _auto_invested_deductions(
    accounts_data: list[AccountData], counted: list[_CountedHolding]
) -> dict[str, Decimal]:
    """Amount deducted from each account's balance, by account external id.

    The deduction is per account: an account loses its auto-invested portion
    only when a counted holding is attributed to that same account, never
    because some other account of the connection has one.

    With attributed holdings the amount is what stays counted for the
    account (in its currency), capped at the reported portion. A holding the
    user archived or sold is not counted, so its share stays in the balance
    instead of vanishing from net worth; and the cash residual plus the
    counted holdings add up to exactly the balance the provider reported.

    Only positive, finite values are summed, the same rule the providers
    apply to the reported portion. A negative position (a short, a written
    option) then stays inside the cash residual, which is where the net
    worth report counts it: the report leaves non-positive assets out.

    Holdings without an owning account (Pluggy's investments payload carries
    the item but no account id, so this is the normal case there) cannot say
    which account they came from, or whether they are the auto-invested
    money at all (the same item can hold unrelated investments). Deducting
    on a guess would understate net worth, so an unattributed holding only
    allows the deduction when both hold:

    - exactly one account of the connection reports an auto-invested
      balance, so it is the only account the holding can mirror;
    - exactly one unattributed holding matches that balance, in the same
      currency, within the tolerance above (in the case of issue #843 the
      two figures were identical). When two or more fall inside the window
      the value cannot tell which one is the auto-invested money, or
      whether any is (issue #1459). When no single holding matches, the
      unattributed holdings stand for it together only when all of them
      add up to it, within the same tolerance (issue #2392, where the bank
      spreads that money over several CDBs).

    Otherwise the account keeps the full reported balance, which can count
    the money twice but never drops it. That includes a balance only partly
    backed by holdings (a poupança the investments payload does not list
    next to the CDBs), and holdings that cover it only next to other
    investments: nothing says which of the listed holdings belong to it.
    """
    candidates = [acc for acc in accounts_data if acc.auto_invested_balance > 0]
    deducted: dict[str, Decimal] = {}
    for acc in candidates:
        attributed = sum(
            (
                h.value
                for h in counted
                if h.account_external_id == acc.external_id
                and h.currency == acc.currency
                and h.value.is_finite()
                and h.value > 0
            ),
            Decimal(0),
        )
        if attributed > 0:
            deducted[acc.external_id] = min(attributed, acc.auto_invested_balance)
    if len(candidates) == 1:
        only = candidates[0]
        unattributed = [h for h in counted if h.account_external_id is None]
        mirrors = [h for h in unattributed if _mirrors_auto_invested(h, only)]
        if only.external_id not in deducted and (
            len(mirrors) == 1
            or (not mirrors and _all_together_mirror_auto_invested(unattributed, only))
        ):
            deducted[only.external_id] = only.auto_invested_balance
    return deducted


async def _resolve_auto_invested_deductions(
    session: AsyncSession,
    connection: BankConnection,
    holdings: Optional[list[HoldingData]],
    accounts_data: list[AccountData],
) -> dict[str, Decimal]:
    """Amount each account's stored balance loses to counted holdings.

    Skips the database lookup when no account reports an auto-invested
    portion, which is every connection but the affected ones.
    """
    if not any(acc.auto_invested_balance > 0 for acc in accounts_data):
        return {}
    counted = await _counted_holdings(session, connection, holdings, accounts_data)
    return _auto_invested_deductions(accounts_data, counted)


async def _sync_holdings(
    session: AsyncSession,
    user_id: uuid.UUID,
    connection: BankConnection,
    credentials: dict,
    holdings: Optional[list[HoldingData]] = None,
    retry_unresolved_trades: bool = False,
    provider: BankProvider | None = None,
) -> None:
    """Fetch investment holdings from the provider and upsert them as Assets.

    ``holdings`` lets a caller pass a payload it already fetched with
    ``_fetch_holdings``; when omitted the provider is called here.
    ``provider`` is the connection's resolved provider, when the caller has
    it (a plugin's connection always passes it); otherwise it is looked up.
    ``retry_unresolved_trades`` asks the provider again for trade histories
    that did not add up last time (see ``_sync_holding_trades``).

    Each holding becomes one Asset (type="investment") keyed by
    (workspace_id, source, external_id). Every sync appends an AssetValue row
    dated today; if a row for today already exists (same day re-sync) it
    is updated in place rather than creating a duplicate.

    Holdings that disappear from the provider response (e.g. fully
    redeemed fixed income) get archived rather than deleted so the user
    keeps their value history.

    Failures here are swallowed: not all Pluggy connectors expose
    investment data, and we don't want a brokerage hiccup to break the
    bank-account sync that just succeeded.
    """
    if holdings is None:
        holdings = await _fetch_holdings(session, connection, credentials, provider)
        if holdings is None:
            return

    source = connection.provider
    today = app_today()

    # Find-or-create the wallet(s) that own this connection's holdings. A
    # holding carrying its owning account (SimpleFIN — issue #345) gets one
    # wallet per investment account, named after it; the rest share the
    # connection-named wallet. Users can rename wallets freely without
    # breaking future syncs (matching is by external_id).
    groups_by_key: dict[Optional[str], AssetGroup] = {}
    holding_ids = {h.external_id for h in holdings if h.external_id}
    # Snapshots before any bucket runs, so payload order can't change them.
    # Once per-account wallets exist under the current connection key, the
    # plain-keyed wallet is the live connection-default, not a legacy row
    # awaiting its first split — adopting it would hijack it. A keyed
    # bucket applies the stricter test: any split wallet in scope (old
    # prefixes included) means past the legacy era, so a genuinely new
    # account must mint even right after a reconnect rotated the prefix —
    # only the keyless bucket may still adopt the stale default then.
    has_split_wallets = bool(
        await session.scalar(
            select(
                exists().where(
                    AssetGroup.user_id == user_id,
                    AssetGroup.workspace_id == connection.workspace_id,
                    AssetGroup.source == source,
                    AssetGroup.external_id.startswith(
                        f"{connection.external_id}::", autoescape=True
                    ),
                )
            )
        )
    )
    has_any_split_wallets = has_split_wallets or bool(
        await session.scalar(
            select(
                exists().where(
                    AssetGroup.user_id == user_id,
                    AssetGroup.workspace_id == connection.workspace_id,
                    AssetGroup.source == source,
                    or_(
                        AssetGroup.connection_id == connection.id,
                        AssetGroup.connection_id.is_(None),
                    ),
                    AssetGroup.external_id.contains("::"),
                )
            )
        )
    )

    async def _holds_synced_asset(group_id: uuid.UUID) -> bool:
        """Does this wallet already hold an asset this payload re-syncs?"""
        if not holding_ids:
            return False
        return bool(
            await session.scalar(
                select(
                    exists().where(
                        Asset.group_id == group_id,
                        Asset.external_id.in_(holding_ids),
                    )
                )
            )
        )

    async def _wallet_for(holding: HoldingData) -> AssetGroup:
        key = holding.account_external_id
        if key not in groups_by_key:
            # The owning account's institution backs the wallet's
            # "Synced from …" subtitle (issue #345).
            institution_id = (
                await session.scalar(
                    select(Account.institution_id).where(
                        Account.connection_id == connection.id,
                        Account.external_id == key,
                    )
                )
                if key
                else None
            )
            wallet_key = _wallet_external_id(connection.external_id, key)
            default_name = (
                _clean_institution_name(holding.account_name)
                or connection.institution_name
            )
            # The first claim on a wallet key adopts the wallet these
            # holdings lived in before — the legacy connection-keyed one, or
            # one left on a stale key by a reconnect (plain or per-account:
            # a "…::{account}" suffix match is this very account's wallet
            # under an older connection key) — instead of minting a new
            # row, so an existing user's rename/icon/color/position
            # survive. Only an untouched auto-name is refreshed. Guards, in
            # order: never adopt when a wallet already owns the key
            # (re-keying a twin next to it would trip the unique
            # (user, source, external_id) index and fail every sync); never
            # adopt a wallet another bucket of this run claimed; never
            # reach into another workspace; a plain candidate only counts
            # before the first split — afterwards it is the live
            # connection-default wallet, not a legacy awaiting adoption; a
            # stale-keyed candidate must be provably this bank's — still
            # linked to this connection, or an orphan holding assets this
            # payload re-syncs (a deleted sibling connection's orphan is
            # neither); ambiguity means minting, not guessing.
            existing = await session.scalar(
                select(AssetGroup.id).where(
                    AssetGroup.user_id == user_id,
                    AssetGroup.source == source,
                    AssetGroup.external_id == wallet_key,
                )
            )
            legacy: Optional[AssetGroup] = None
            if existing is None:
                claimed = {g.id for g in groups_by_key.values()}
                key_shape = ~AssetGroup.external_id.contains("::")
                if key:
                    key_shape = or_(
                        key_shape,
                        AssetGroup.external_id.endswith(
                            f"::{key}", autoescape=True
                        ),
                    )
                candidates = [
                    g
                    for g in (
                        await session.execute(
                            select(AssetGroup).where(
                                AssetGroup.user_id == user_id,
                                AssetGroup.workspace_id == connection.workspace_id,
                                AssetGroup.source == source,
                                or_(
                                    AssetGroup.connection_id == connection.id,
                                    AssetGroup.connection_id.is_(None),
                                ),
                                AssetGroup.external_id.isnot(None),
                                # Wallets keyed under the live prefix belong
                                # to their own accounts, never to this one.
                                ~AssetGroup.external_id.startswith(
                                    f"{connection.external_id}::",
                                    autoescape=True,
                                ),
                                key_shape,
                            )
                        )
                    ).scalars().all()
                    if g.id not in claimed
                ]
                # A stale key parses as exactly "{old prefix}::{key}"; a
                # leftover "::" in the remainder means the tail straddles
                # another account's key (ids may themselves contain "::").
                tail = f"::{key}" if key else None
                suffixed = [
                    g
                    for g in candidates
                    if tail
                    and g.external_id
                    and g.external_id.endswith(tail)
                    and g.external_id[: -len(tail)]
                    and "::" not in g.external_id[: -len(tail)]
                ]
                plain = [
                    g
                    for g in candidates
                    if g.external_id and "::" not in g.external_id
                ]
                pool = suffixed or (
                    []
                    if (has_any_split_wallets if key else has_split_wallets)
                    else plain
                )
                exact = [
                    g for g in pool if g.external_id == connection.external_id
                ]
                if exact:
                    legacy = exact[0]
                else:
                    ours = [g for g in pool if g.connection_id == connection.id]
                    if not ours:
                        ours = [
                            g for g in pool if await _holds_synced_asset(g.id)
                        ]
                    if len(ours) == 1:
                        legacy = ours[0]
            if legacy is not None:
                # A concurrent sync can win the key between the guard above
                # and this flush; fall through to the mint path, which
                # re-selects the winner's row.
                try:
                    async with session.begin_nested():
                        legacy.external_id = wallet_key
                        legacy.connection_id = connection.id
                        if _is_auto_wallet_name(
                            legacy.name, connection.institution_name
                        ):
                            legacy.name = await _unique_default_name(
                                session,
                                user_id,
                                default_name[:95],
                                exclude_group_id=legacy.id,
                            )
                        if institution_id is not None:
                            legacy.institution_id = institution_id
                        await session.flush()
                except IntegrityError:
                    await session.refresh(legacy)
                else:
                    groups_by_key[key] = legacy
                    return legacy
            groups_by_key[key] = await ensure_group_for_connection(
                session,
                user_id=user_id,
                connection_id=connection.id,
                source=source,
                external_id=wallet_key,
                default_name=default_name,
                institution_id=institution_id,
                workspace_id=connection.workspace_id,
            )
        return groups_by_key[key]

    # Wallets this sync owns: this connection's, plus orphans a prior
    # disconnect left behind (connection_id went NULL via SET NULL) — their
    # re-adopted assets must still split into per-account wallets instead of
    # staying stranded. An asset sitting in one may be re-attributed below;
    # a user's custom wallet (source "manual") and other workspaces' wallets
    # are never touched.
    sync_owned_rows = await session.execute(
        select(AssetGroup.id, AssetGroup.external_id).where(
            AssetGroup.user_id == user_id,
            AssetGroup.workspace_id == connection.workspace_id,
            AssetGroup.source == source,
            or_(
                AssetGroup.connection_id == connection.id,
                AssetGroup.connection_id.is_(None),
            ),
        )
    )
    sync_owned = sync_owned_rows.all()
    sync_owned_group_ids = {row[0] for row in sync_owned}
    # Per-account wallets, by their "…::…" keys. A holding that lost its
    # account hint must not drain one of these into the default bucket — a
    # single degraded payload would empty them and the reap would delete
    # the user's customization with them.
    split_group_ids = {row[0] for row in sync_owned if row[1] and "::" in row[1]}

    existing_rows = await session.execute(
        select(Asset).where(
            Asset.workspace_id == connection.workspace_id,
            Asset.source == source,
        )
    )
    existing_assets = list(existing_rows.scalars().all())
    existing_by_external: dict[str, Asset] = {
        asset.external_id: asset for asset in existing_assets if asset.external_id
    }
    ticker_linker = _QuotableTickerLinker()
    trade_provider: BankProvider | None = None
    if _HOLDING_TRADES in (connection.settings or {}):
        try:
            trade_provider = provider or get_provider(
                connection.provider, settings=await resolve_settings(session, connection.workspace_id)
            )
        except ValueError:
            logger.exception("Provider %s is not configured; skipping trades", source)
        else:
            holdings = await _fetch_first_listed_closed(
                connection,
                trade_provider,
                credentials,
                holdings,
                existing_by_external,
                retry_unresolved=retry_unresolved_trades,
            )
    archive_candidates: dict[str, Asset] = {
        asset.external_id: asset
        for asset in existing_assets
        if asset.external_id
        # Reserves synced as assets come and go with _sync_reserve_assets.
        and not _is_reserve_asset_id(asset.external_id)
        and (asset.connection_id == connection.id or asset.connection_id is None)
    }
    seen: set[str] = set()
    # Every asset this sync wrote, for the holdings' trades below.
    synced_assets: dict[str, Asset] = {}

    for holding in holdings:
        seen.add(holding.external_id)
        existing = existing_by_external.get(holding.external_id)

        # Provider-reported closure (Pluggy TOTAL_WITHDRAWAL). Two cases:
        #   - New + withdrawn: skip entirely. A dead zero-balance asset
        #     with no history is noise; the user never saw this position
        #     while it was active, no reason to surface it closed.
        #   - Existing + withdrawn: mark sell_date (if not already set by
        #     the user) so it drops out of current totals but historical
        #     AssetValues remain visible in reports. No new AssetValue —
        #     appending today's zero would bury the real closing value.
        # A position opened and closed between two syncs still has a history
        # when its trades come along (reported with it, or fetched first by
        # _fetch_first_listed_closed): it's imported, and its ledger sells it.
        closed_with_history = (
            holding.is_withdrawn
            and existing is None
            and bool(holding.trades)
            and _reconciled_trades(holding, list(holding.trades or [])) is not None
        )
        if holding.is_withdrawn and not closed_with_history:
            if existing is None:
                continue
            provider_sell_date: Optional[str] = None
            if existing.sell_date is None:
                existing.sell_date = today
                provider_sell_date = today.isoformat()
            else:
                # Preserve provenance across repeated withdrawn payloads, but
                # deliberately drop it once the user changes the date.
                previous_marker = (existing.external_metadata or {}).get(
                    _PROVIDER_SELL_DATE_METADATA_KEY
                )
                if previous_marker == existing.sell_date.isoformat():
                    provider_sell_date = previous_marker
            # Keep descriptive fields fresh in case the provider still
            # updates them post-closure, but don't touch valuation. The
            # position is closed, so no value date is stamped, and the
            # reserved key is stripped like on the active path: the last
            # valuation is older than the closure and the payload must not
            # date it.
            existing.name = holding.name
            withdrawn_metadata = dict(_provider_metadata(holding) or {})
            if provider_sell_date is not None:
                withdrawn_metadata[_PROVIDER_SELL_DATE_METADATA_KEY] = provider_sell_date
            existing.external_metadata = withdrawn_metadata or None
            existing.connection_id = connection.id
            synced_assets[holding.external_id] = existing
            continue

        # A provider-reported closure is reversible. The prior raw status is
        # already persisted in external_metadata, so no separate schema field
        # is needed to distinguish TOTAL_WITHDRAWAL -> ACTIVE from a manually
        # entered sell date. Manual dates remain authoritative when there was
        # no provider withdrawal transition.
        if existing is not None and (
            _provider_sell_date_reverts(existing)
            or _archive_sell_date_reverts(existing, connection.id)
        ):
            existing.sell_date = None

        asset = await _upsert_asset_from_holding(
            session, existing, holding, user_id, connection.id, source,
            workspace_id=connection.workspace_id,
        )
        synced_assets[holding.external_id] = asset
        if asset.group_id is not None:
            existing_group = await session.get(AssetGroup, asset.group_id)
            if (
                existing_group is not None
                and existing_group.workspace_id == connection.workspace_id
                and existing_group.source == source
                and (
                    existing_group.connection_id == connection.id
                    or existing_group.connection_id is None
                )
            ):
                existing_group.user_id = user_id
                sync_owned_group_ids.add(existing_group.id)
                if existing_group.external_id and "::" in existing_group.external_id:
                    split_group_ids.add(existing_group.id)
        # Attach to its institution's wallet. NOTE this deliberately moves
        # holdings between sync-owned wallets, not just out of a null group
        # like it used to: re-attribution corrects the sync's own earlier
        # bucketing (one-wallet-per-connection → per-account). A wallet the
        # user made themselves ("US Stocks", source "manual") is never
        # touched.
        group = await _wallet_for(holding)
        hint_lost = (
            holding.account_external_id is None
            and asset.group_id in split_group_ids
        )
        if (
            not hint_lost
            and (asset.group_id is None or asset.group_id in sync_owned_group_ids)
            and asset.group_id != group.id
        ):
            asset.group_id = group.id
            asset.position = 0  # its place was in the old wallet
        # Seed a historical value at purchase_date so users get a real
        # evolution curve from day one — not just today's snapshot.
        # Idempotent: skips if any AssetValue already exists at that date.
        if holding.purchase_date and holding.purchase_price is not None:
            await _ensure_historical_seed(
                session, asset, holding.purchase_date, holding.purchase_price
            )
        # Respect a user-set sell_date: if they've marked the asset as
        # sold we stop recording new values even when the provider still
        # reports the position. Historical values stay; current totals
        # already exclude it via the sell_date filter in rollups. A holding
        # imported already closed gets no value today: its ledger sells it
        # months ago, and a zero dated today would read as its last value.
        if asset.sell_date is None and not holding.is_withdrawn:
            await ticker_linker.link(session, asset, holding)
            await _store_todays_snapshot(session, asset, holding, today)

    for ext_id, asset in archive_candidates.items():
        if ext_id not in seen and not asset.is_archived:
            asset.is_archived = True
            # Archiving hides the holding from the list; the sale date keeps
            # the months it was held in the past totals. A date already set
            # (by the user or by a withdrawal) stays.
            if asset.sell_date is None:
                asset.sell_date = today
                # The marker tells a date the sync set from one the user
                # entered, so a holding adopted again by another connection
                # is held again.
                asset.external_metadata = {
                    **(asset.external_metadata or {}),
                    _PROVIDER_SELL_DATE_METADATA_KEY: today.isoformat(),
                }

    await _sync_holding_trades(session, source, holdings, synced_assets)
    if trade_provider is not None:
        await _import_holding_trades(
            session,
            connection,
            trade_provider,
            credentials,
            holdings,
            synced_assets,
            retry_unresolved=retry_unresolved_trades,
        )

    # Sync owns its wallets: drop any it emptied by re-attribution above
    # (e.g. the single connection-named wallet that predates per-institution
    # ones). Wallets still holding assets — or used this run — are kept, and
    # so is anything a goal tracks or a collection contains: deleting those
    # would SET NULL the goal's target and CASCADE the membership away,
    # silently breaking things the user built on the wallet.
    if holdings:
        await session.flush()
        used_ids = {g.id for g in groups_by_key.values()}
        for gid in sync_owned_group_ids - used_ids:
            has_assets = await session.scalar(
                select(func.count()).select_from(Asset).where(Asset.group_id == gid)
            )
            if has_assets:
                continue
            referenced = await session.scalar(
                select(
                    exists().where(Goal.asset_group_id == gid)
                    | exists()
                    .select_from(collection_asset_groups)
                    .where(collection_asset_groups.c.asset_group_id == gid)
                )
            )
            if referenced:
                continue
            emptied = await session.get(AssetGroup, gid)
            if emptied is not None:
                await session.delete(emptied)


def _trade_target(holding: HoldingData) -> Optional[Decimal]:
    """The quantity a holding's trades must add up to, when known."""
    return Decimal("0") if holding.is_withdrawn else holding.quantity


def _reconciled_trades(
    holding: HoldingData, trades: list[HoldingTradeData]
) -> Optional[list[HoldingTradeData]]:
    """`trades` in ledger order, if they add up to the holding's position.

    Replaying every buy and sell must land on the quantity the provider
    reports now (zero once withdrawn) without ever going below zero. Each
    trade's quantity may carry the provider's rounding (e.g. CDB quotas), so
    the check allows one millionth of the largest lot (at least 0.0001).
    Providers occasionally repeat a trade under a new id; when the full list
    doesn't add up, exact repeats are dropped and the replay is checked
    again. Anything that still doesn't add up is incomplete and not used.
    """
    target = _trade_target(holding)
    if target is None or not trades:
        return None
    ordered = sorted(trades, key=lambda t: (t.date, t.kind != "buy", t.external_id))
    largest = max([abs(target), *(trade.quantity for trade in trades)])
    tolerance = max(Decimal("0.0001"), largest * Decimal("0.000001"))

    def replays(candidate: list[HoldingTradeData]) -> bool:
        position = Decimal("0")
        for trade in candidate:
            position += trade.quantity if trade.kind == "buy" else -trade.quantity
            if position < -tolerance:
                return False
        return abs(position - target) <= tolerance

    if replays(ordered):
        return ordered
    unique: list[HoldingTradeData] = []
    fingerprints: set[tuple] = set()
    for trade in ordered:
        fingerprint = (trade.kind, trade.date, trade.quantity, trade.price, trade.fee)
        if fingerprint in fingerprints:
            continue
        fingerprints.add(fingerprint)
        unique.append(trade)
    if len(unique) < len(ordered) and replays(unique):
        return unique
    return None


async def _assets_with_trades_of_other_source(
    session: AsyncSession, assets: list[Asset], source: str
) -> set[uuid.UUID]:
    """The assets whose ledger has trades not written by this provider."""
    if not assets:
        return set()
    found = await session.scalars(
        select(AssetTransaction.asset_id)
        .where(
            AssetTransaction.asset_id.in_([asset.id for asset in assets]),
            AssetTransaction.source != source,
        )
        .distinct()
    )
    return set(found)


def _trade_from_row(tx: AssetTransaction) -> HoldingTradeData:
    return HoldingTradeData(
        external_id=tx.external_id or "",
        kind="buy" if tx.kind == "buy" else "sell",
        date=tx.date,
        quantity=Decimal(str(tx.quantity)),
        price=Decimal(str(tx.price)),
        fee=Decimal(str(tx.fee or 0)),
    )


async def _write_reconciled_trades(
    session: AsyncSession,
    asset: Asset,
    source: str,
    rows: Sequence[AssetTransaction],
    reconciled: list[HoldingTradeData],
) -> None:
    """Make the asset's `source` rows (`rows`) exactly the reconciled trades."""
    stored = {tx.external_id: tx for tx in rows if tx.external_id}
    wanted = {trade.external_id for trade in reconciled}
    for tx in rows:
        if tx.external_id not in wanted:
            await session.delete(tx)
    # The ledger replays same-day trades in creation order: stamp them in
    # the order they reconciled in, so both replays agree.
    stamp = datetime.now(timezone.utc)
    for position, trade in enumerate(reconciled):
        tx = stored.get(trade.external_id)
        if tx is None:
            tx = AssetTransaction(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                source=source,
                external_id=trade.external_id,
            )
            session.add(tx)
        tx.kind = trade.kind
        tx.quantity = trade.quantity
        tx.price = trade.price
        tx.fee = trade.fee
        tx.date = trade.date
        tx.created_at = stamp + timedelta(microseconds=position)
    await session.flush()


async def _source_trade_rows(
    session: AsyncSession, assets: list[Asset], source: str
) -> dict[uuid.UUID, list[AssetTransaction]]:
    """Each asset's stored ledger rows from `source`."""
    by_asset: dict[uuid.UUID, list[AssetTransaction]] = {asset.id: [] for asset in assets}
    if not assets:
        return by_asset
    rows = await session.execute(
        select(AssetTransaction).where(
            AssetTransaction.asset_id.in_(list(by_asset)),
            AssetTransaction.source == source,
        )
    )
    for tx in rows.scalars():
        by_asset[tx.asset_id].append(tx)
    return by_asset


async def _ledger_candidates(
    session: AsyncSession,
    holdings: list[HoldingData],
    synced_assets: dict[str, Asset],
    source: str,
) -> list[HoldingData]:
    """Holdings whose trades can be mirrored into the asset ledger."""
    present = [
        holding
        for holding in holdings
        if synced_assets.get(holding.external_id) is not None
        # Without a quantity there is nothing to check the trades against.
        and _trade_target(holding) is not None
    ]
    # A market-priced asset whose ledger holds trades the user entered is one
    # they took over tracking (units x quote from their own buys), so its
    # trades stay theirs. One priced from a ticker linked to the provider's
    # position still takes the provider's trades: only its price source
    # changed. Read for the whole batch at once.
    taken_over = await _assets_with_trades_of_other_source(
        session,
        [
            synced_assets[holding.external_id]
            for holding in present
            if synced_assets[holding.external_id].valuation_method == "market_price"
        ],
        source,
    )
    return [
        holding
        for holding in present
        if synced_assets[holding.external_id].id not in taken_over
    ]


async def _sale_recorded_by_hand(session: AsyncSession, asset: Asset) -> bool:
    """Whether the asset's sale date is the user's, not one its ledger set by selling out."""
    from app.services.asset_transaction_service import _recompute

    if asset.sell_date is None:
        return False
    rows = (
        await session.execute(select(AssetTransaction).where(AssetTransaction.asset_id == asset.id))
    ).scalars().all()
    position = _recompute(list(rows))
    return not (rows and position["units"] <= 0 and position["last_sell"] == asset.sell_date)


async def _sync_holding_trades(
    session: AsyncSession,
    source: str,
    holdings: list[HoldingData],
    synced_assets: dict[str, Asset],
) -> None:
    """Mirror the trades a provider reports with its holdings into each ledger.

    For providers whose holdings carry their trades (plugin contract 1). The
    ledger lets performance count what was bought and sold instead of
    inferring it from value changes. Stored trades of this connection's
    source are overlaid with the reported ones by `external_id` (the reported
    one wins, it may be a correction), so a provider that only reports recent
    trades keeps the older ones; failing that, the reported trades alone are
    tried. A set that doesn't add up to the reported position is not used and
    the stored ledger stays. Trades of any other source (entered by hand,
    imported) are never touched, and `units` stays the reported quantity.
    """
    reported = [
        holding
        for holding in await _ledger_candidates(session, holdings, synced_assets, source)
        if holding.trades is not None
    ]
    if not reported:
        return
    await session.flush()
    stored_rows = await _source_trade_rows(
        session, [synced_assets[holding.external_id] for holding in reported], source
    )
    for holding in reported:
        asset = synced_assets[holding.external_id]
        rows = stored_rows[asset.id]
        merged = {tx.external_id: _trade_from_row(tx) for tx in rows if tx.external_id}
        merged.update((trade.external_id, trade) for trade in holding.trades or [])
        reconciled = _reconciled_trades(holding, list(merged.values())) or _reconciled_trades(
            holding, list(holding.trades or [])
        )
        if reconciled is None:
            if holding.trades:
                logger.warning(
                    "Trades for asset %s don't add up to the reported position; keeping its ledger",
                    asset.id,
                )
            continue
        await _write_synced_ledger(session, asset, holding, source, rows, reconciled)


async def _write_synced_ledger(
    session: AsyncSession,
    asset: Asset,
    holding: HoldingData,
    source: str,
    rows: Sequence[AssetTransaction],
    reconciled: list[HoldingTradeData],
) -> None:
    """Store a holding's reconciled provider trades and replay its ledger."""
    from app.services.asset_transaction_service import recompute_and_cache

    # A sale the user recorded stays recorded, even when the provider's
    # history sells on another day. One the ledger itself set (the position
    # was sold out) follows the ledger, so buying again reopens the position,
    # and so does any date the sync stamped itself.
    stamped_by_sync = (
        asset.sell_date is not None
        and (asset.external_metadata or {}).get(_PROVIDER_SELL_DATE_METADATA_KEY)
        == asset.sell_date.isoformat()
    )
    sold = (
        (asset.sell_date, asset.sell_price)
        if not stamped_by_sync and await _sale_recorded_by_hand(session, asset)
        else None
    )
    await _write_reconciled_trades(session, asset, source, rows, reconciled)
    was_sold = asset.sell_date is not None
    # Average price, realized gain and cost basis come from the ledger;
    # the position stays what the provider reports.
    await recompute_and_cache(
        session,
        asset,
        from_sync=True,
        provider_units=None if holding.is_withdrawn else holding.quantity,
    )
    if holding.is_withdrawn and asset.sell_date is None:
        # The trades closed the position within their rounding tolerance
        # (see _reconciled_trades), so the replay left a sliver of units
        # open: the provider says it is closed, and so does the ledger.
        asset.units = Decimal("0")
        asset.purchase_price = None
        closed_on = max(
            (trade.date for trade in reconciled if trade.kind == "sell"),
            default=app_today(),
        )
        asset.sell_date = closed_on
        if sold is None:
            # The ledger still holds the sliver, so mark the date as the
            # sync's: otherwise a later sync would take it for one the user
            # entered. A sale the user recorded is restored below and keeps
            # no marker, even when it falls on the same day.
            asset.external_metadata = {
                **(asset.external_metadata or {}),
                _PROVIDER_SELL_DATE_METADATA_KEY: closed_on.isoformat(),
            }
    if sold is not None:
        asset.sell_date, asset.sell_price = sold
    if was_sold and asset.sell_date is None and not holding.is_withdrawn:
        # Reopened by this sync: the value step skipped it while it still
        # read as sold, so record today's value now.
        await _store_todays_snapshot(session, asset, holding, app_today())


async def _fetch_first_listed_closed(
    connection: BankConnection,
    provider: BankProvider,
    credentials: dict,
    holdings: list[HoldingData],
    existing_by_external: dict[str, Asset],
    retry_unresolved: bool = False,
) -> list[HoldingData]:
    """`holdings`, with the trades of those first listed already withdrawn.

    The sync skips a new holding that is already withdrawn unless its trades
    show the position it closed, so for providers that serve trades on
    request they are fetched here first. A holding whose trades add up comes
    back carrying them and is imported like one opened and closed between two
    syncs. One whose trades don't is remembered and not fetched again unless
    the owner asks to retry; so is one whose request failed on three syncs,
    and before that it is tried again next sync.
    """
    settings = connection.settings or {}
    checked = set(settings.get(_CLOSED_HOLDING_TRADES) or [])
    failures: dict[str, int] = dict(settings.get(_CLOSED_HOLDING_TRADE_FAILURES) or {})
    first_listed = [
        holding
        for holding in holdings
        if holding.is_withdrawn
        and holding.trades is None
        and holding.external_id not in existing_by_external
    ]
    targets = [
        holding
        for holding in first_listed
        if retry_unresolved or holding.external_id not in checked
    ]
    fetched: dict[str, list[HoldingTradeData]] = {}
    if targets:
        try:
            fetched = await provider.get_holding_trades(credentials, targets)
        except Exception:  # noqa: BLE001
            logger.exception("Failed to fetch closed holding trades for %s", connection.provider)

    with_trades: dict[str, HoldingData] = {}
    for holding in targets:
        trades = fetched.get(holding.external_id)
        if trades is None:
            failures[holding.external_id] = failures.get(holding.external_id, 0) + 1
            if failures[holding.external_id] >= _CLOSED_HOLDING_TRADE_ATTEMPTS:
                checked.add(holding.external_id)
                failures.pop(holding.external_id)
            continue
        failures.pop(holding.external_id, None)
        if _reconciled_trades(holding, trades) is None:
            checked.add(holding.external_id)
        else:
            checked.discard(holding.external_id)
            with_trades[holding.external_id] = replace(holding, trades=trades)

    # Only holdings still listed this way are worth remembering.
    still_listed = {holding.external_id for holding in first_listed} - set(with_trades)
    remembered = sorted(checked & still_listed)
    failures = {key: count for key, count in failures.items() if key in still_listed}
    if remembered != sorted(settings.get(_CLOSED_HOLDING_TRADES) or []) or failures != (
        settings.get(_CLOSED_HOLDING_TRADE_FAILURES) or {}
    ):
        connection.settings = {
            **settings,
            _CLOSED_HOLDING_TRADES: remembered,
            _CLOSED_HOLDING_TRADE_FAILURES: failures,
        }
    return [with_trades.get(holding.external_id, holding) for holding in holdings]


def _trade_refresh_due(settings: dict, today: date) -> bool:
    """Whether every open holding's trades are due to be fetched again."""
    last = settings.get(_HOLDING_TRADES_REFRESHED)
    try:
        return last is None or (today - date.fromisoformat(last)).days >= (
            _HOLDING_TRADES_REFRESH_DAYS
        )
    except (TypeError, ValueError):
        return True


async def _import_holding_trades(
    session: AsyncSession,
    connection: BankConnection,
    provider: BankProvider,
    credentials: dict,
    holdings: list[HoldingData],
    synced_assets: dict[str, Asset],
    retry_unresolved: bool = False,
) -> None:
    """Fetch each holding's trades from the provider into its asset ledger.

    For providers that serve trades on request (`get_holding_trades`), once
    the owner turned trade import on for the connection; holdings that carry
    their own trades go through `_sync_holding_trades` instead. A holding is
    fetched only when its stored trades no longer add up to the quantity the
    provider reports: before its first import, or after a purchase, a
    redemption or its closure. A sync where no position moved therefore makes
    no requests, except that every 30 days each open holding is fetched again,
    since a sale and a buy-back of the same quantity leave the count where it
    was. The refresh includes holdings whose trades didn't add up, and is
    counted as done once the provider answers, even if some holdings'
    requests failed: those wait for the next one. A refresh that doesn't add
    up keeps the stored trades and reports nothing new. One whose trades still don't add up is not fetched again
    until its quantity changes or the monthly refresh, unless the owner asks to retry
    (``retry_unresolved``), since a provider can complete a history without
    the position moving. Why each one failed is kept for the Performance tab
    to show. Stored trades dated before the earliest fetched one are kept
    with the fetched ones first, in case the provider only returns recent
    history (a closed round trip the provider dropped stays); if those don't
    add up, the fetched trades alone are tried. Only provider-sourced rows
    are touched; trades the user entered stay.
    """
    source = connection.provider
    settings = connection.settings or {}
    unmatched: dict[str, str] = dict(settings.get(_HOLDING_TRADES) or {})
    issues: dict[str, HoldingTradeIssueStatus] = dict(settings.get(_HOLDING_TRADE_ISSUES) or {})
    holdings = [
        holding
        for holding in await _ledger_candidates(session, holdings, synced_assets, source)
        if holding.trades is None
    ]
    stored_rows: dict[uuid.UUID, list[AssetTransaction]] = {}
    if holdings:
        await session.flush()
        stored_rows = await _source_trade_rows(
            session, [synced_assets[holding.external_id] for holding in holdings], source
        )
    ledgers = {
        holding.external_id: [
            _trade_from_row(tx)
            for tx in stored_rows[synced_assets[holding.external_id].id]
            if tx.external_id
        ]
        for holding in holdings
    }

    def checked_at_this_count(holding: HoldingData) -> bool:
        if retry_unresolved:
            return False
        count = unmatched.get(holding.external_id)
        return count is not None and Decimal(count) == _trade_target(holding)

    today = app_today()
    refresh = _trade_refresh_due(settings, today)
    adds_up = {
        holding.external_id
        for holding in holdings
        if _reconciled_trades(holding, ledgers[holding.external_id]) is not None
    }
    targets = [
        holding
        for holding in holdings
        if (holding.external_id not in adds_up and not checked_at_this_count(holding))
        # A closed position's history no longer changes; refreshing it would
        # cost a request a month for every old position the provider lists.
        or (refresh and not holding.is_withdrawn)
    ]
    refreshed = settings.get(_HOLDING_TRADES_REFRESHED)
    fetched: dict[str, list[HoldingTradeData]] = {}
    if targets:
        try:
            fetched = await provider.get_holding_trades(credentials, targets)
        except Exception:  # noqa: BLE001
            logger.exception("Failed to fetch holding trades for %s", source)
        else:
            if refresh:
                refreshed = today.isoformat()

    for holding in targets:
        trades = fetched.get(holding.external_id)
        if trades is None:
            continue  # its request failed; try again next sync
        asset = synced_assets[holding.external_id]
        # Stored trades fill in history the provider no longer returns, i.e.
        # anything dated before the earliest trade it returned now; what it
        # returns wins (it may have corrected a trade). Stored trades inside
        # the returned window are left out, so a provider that re-issued the
        # ids of history it still returns doesn't count those trades twice.
        # Failing that, the returned trades alone are tried.
        earliest = min((trade.date for trade in trades), default=None)
        merged = {
            trade.external_id: trade
            for trade in ledgers[holding.external_id]
            if earliest is not None and trade.date < earliest
        }
        merged.update((trade.external_id, trade) for trade in trades)
        reconciled = _reconciled_trades(holding, list(merged.values())) or _reconciled_trades(
            holding, trades
        )
        if reconciled is None:
            logger.warning(
                "Trades for asset %s do not add up to the reported position; "
                "keeping its existing ledger",
                asset.id,
            )
            if holding.external_id in adds_up:
                continue  # a refresh; the stored trades still add up
            unmatched[holding.external_id] = str(_trade_target(holding))
            issues[holding.external_id] = "incomplete" if trades else "no_history"
            continue
        unmatched.pop(holding.external_id, None)
        await _write_synced_ledger(
            session, asset, holding, source, stored_rows[asset.id], reconciled
        )

    current = {holding.external_id for holding in holdings}
    unmatched = {key: count for key, count in unmatched.items() if key in current}
    issues = {key: status for key, status in issues.items() if key in unmatched}
    if (
        unmatched != settings.get(_HOLDING_TRADES)
        or issues != (settings.get(_HOLDING_TRADE_ISSUES) or {})
        or refreshed != settings.get(_HOLDING_TRADES_REFRESHED)
    ):
        connection.settings = {
            **settings,
            _HOLDING_TRADES: unmatched,
            _HOLDING_TRADE_ISSUES: issues,
            **({_HOLDING_TRADES_REFRESHED: refreshed} if refreshed else {}),
        }


def _provider_metadata(holding: HoldingData) -> Optional[dict]:
    """The provider's metadata snapshot, without the keys Securo owns.

    A provider can send anything, including the reserved value date key, so
    the payload is never taken at its word for the markers Securo writes.
    """
    return {
        key: value
        for key, value in (holding.metadata or {}).items()
        if key not in (PROVIDER_VALUE_DATE_METADATA_KEY, PROVIDER_VALUE_METADATA_KEY)
    } or None


def _holding_metadata(holding: HoldingData) -> Optional[dict]:
    """The holding's metadata snapshot, stamped with its provider value date.

    The blob is replaced on every sync, so the marker travels with it: when a
    provider stops reporting a date, the old marker goes with the snapshot
    instead of lingering next to a value it no longer describes.
    """
    metadata = _provider_metadata(holding) or {}
    if holding.value_date is not None:
        metadata[PROVIDER_VALUE_DATE_METADATA_KEY] = holding.value_date.isoformat()
    if holding.current_value is not None:
        # Kept so unlinking a ticker can put the provider's figure back at once
        # (asset_service.unlink_market_ticker) instead of waiting for a sync.
        metadata[PROVIDER_VALUE_METADATA_KEY] = str(holding.current_value)
    return metadata or None


class _QuotableTickerLinker:
    """Links provider-derived market tickers to synced holdings, once.

    A holding whose provider reports a quotable ticker is priced from the
    market after the symbol is confirmed by a live quote. An asset that
    already has a ticker is never touched: that ticker is either an earlier
    confirmed link or one the user chose by hand, and the user's choice must
    survive every later sync, including one picked while this sync waits for
    the quote. A failed lookup leaves the holding valued by the provider and is
    retried on the next sync. After a rate limit the remaining holdings wait
    for the next sync instead of piling on requests.
    """

    def __init__(self) -> None:
        self._rate_limited = False

    async def link(self, session: AsyncSession, asset: Asset, holding: HoldingData) -> None:
        if self._rate_limited or asset.ticker or not (holding.ticker_quotable and holding.ticker):
            return
        # Read before the savepoint: a rollback expires the asset's attributes.
        external_id = asset.external_id
        try:
            # A savepoint keeps a failure to this one holding: a database error
            # in the price write would otherwise leave the whole sync's
            # transaction aborted, and the asset holding a ticker that the
            # next sync never retries.
            async with session.begin_nested():
                await asset_service.link_market_ticker(
                    session, asset, holding.ticker, keep_existing=True
                )
            return
        except asset_service.TickerLinkError as exc:
            logger.info(
                "Holding %s keeps provider valuation: %s", external_id, exc
            )
        except MarketPriceRateLimitedError:
            self._rate_limited = True
            logger.warning("Market data rate-limited; ticker linking resumes next sync")
        except Exception:  # noqa: BLE001 - a quote failure must never fail the sync
            logger.warning(
                "Ticker lookup failed for holding %s", external_id, exc_info=True
            )
        # The rolled-back savepoint expired what the link had set on the asset;
        # reload it so the rest of the sync reads the stored (unlinked) state.
        await session.refresh(asset)


def _priced_by_ticker(asset: Asset) -> bool:
    """Whether today's point of a synced holding is units × its last quote."""
    return (
        asset.valuation_method == "market_price"
        and asset.last_price is not None
        and asset.units is not None
    )


def _holding_value_for_today(asset: Asset, holding: HoldingData):
    """Today's valuation point for a synced holding.

    A market-priced holding is worth units × last quote, the same figure the
    asset list shows, so the chart and the header agree. Every other holding
    uses the provider's reported balance.
    """
    if _priced_by_ticker(asset):
        return Decimal(str(asset.last_price)) * Decimal(str(asset.units))
    return holding.current_value


def _holding_price_for_today(asset: Asset, holding: HoldingData) -> Optional[Decimal]:
    """Per-share price behind today's point.

    When the point is units × quote, the quote: stored on the AssetValue
    like a manual market-priced holding's, so the history rebuild recomputes
    the point from the ledger quantity when a later trade correction moves
    units across dates, instead of keeping a baked amount. A provider-valued
    point keeps the unit value of the provider's amount
    (`_snapshot_unit_price`).
    """
    if _priced_by_ticker(asset):
        return Decimal(str(asset.last_price))
    return _snapshot_unit_price(holding)


async def _upsert_asset_from_holding(
    session: AsyncSession,
    asset: Optional[Asset],
    holding: HoldingData,
    user_id: uuid.UUID,
    connection_id: uuid.UUID,
    source: str,
    workspace_id: uuid.UUID,
) -> Asset:
    """Create or update an Asset from a HoldingData payload.

    Synced fields (provider name, currency, quantity, purchase_price, maturity,
    metadata) are always overwritten. `display_name` is the user's field and
    is deliberately never touched here, so an alias survives every sync.
    Provider-reported withdrawal is handled by the caller via `sell_date`, not
    here; it sees a withdrawn holding only when the holding's trades show the
    position it closed, and its ledger then sets `sell_date`. It never flips
    `is_archived` on its own.
    """
    if asset is None:
        asset = Asset(
            user_id=user_id,
            workspace_id=workspace_id,
            connection_id=connection_id,
            source=source,
            external_id=holding.external_id,
            name=holding.name,
            type=holding.asset_type or "investment",
            currency=holding.currency,
            units=holding.quantity,
            purchase_price=holding.purchase_price,
            purchase_date=holding.purchase_date,
            isin=holding.isin,
            # A quotable ticker is only stored once the market confirms it
            # (see _QuotableTickerLinker); until then the holding stays
            # valued by the provider.
            ticker=None if holding.ticker_quotable else holding.ticker,
            maturity_date=holding.maturity_date,
            external_metadata=_holding_metadata(holding),
            valuation_method="manual",
        )
        session.add(asset)
        await session.flush()
        return asset

    # Fields Pluggy consistently returns — safe to overwrite each sync.
    asset.name = holding.name
    # A type the provider names replaces only the generic default: a type
    # the user picked stays.
    if holding.asset_type and asset.type == "investment":
        asset.type = holding.asset_type
    # A market-priced holding stays in the currency its quote was confirmed in:
    # relabelling it (a provider that stops sending a readable code falls back
    # to its default) would show units x quote in the wrong currency.
    if asset.valuation_method != "market_price":
        asset.currency = holding.currency
    asset.user_id = user_id
    # external_metadata is a snapshot blob: we want the latest every time.
    # A sale date the sync set keeps its marker, so the ledger replay that
    # may follow does not take it for one the user entered.
    previous_marker = (asset.external_metadata or {}).get(_PROVIDER_SELL_DATE_METADATA_KEY)
    asset.external_metadata = _holding_metadata(holding)
    if asset.sell_date is not None and previous_marker == asset.sell_date.isoformat():
        asset.external_metadata = {
            **(asset.external_metadata or {}),
            _PROVIDER_SELL_DATE_METADATA_KEY: previous_marker,
        }
    previous_connection_id = asset.connection_id
    asset.connection_id = connection_id
    # Only auto-unarchive when the holding moved to a different connection
    # (e.g. unlink + reconnect). This avoids overriding user-archived assets.
    if asset.is_archived and previous_connection_id != connection_id:
        asset.is_archived = False
    # Re-adopted across workspaces (bank deleted in one, re-added in the
    # other): the asset follows its connection; its old wallet stays behind
    # in the old workspace, so placement is redone by the caller.
    if asset.workspace_id != workspace_id:
        asset.workspace_id = workspace_id
        asset.group_id = None

    # Sparse fields — merge, don't clobber. Pluggy sometimes returns
    # these on first sync and null on later ones (e.g. amountOriginal
    # present at creation, missing on daily rebalances). Keeping the
    # first-seen value is better than wiping data we already have.
    if holding.quantity is not None:
        asset.units = holding.quantity
    if holding.purchase_price is not None:
        asset.purchase_price = holding.purchase_price
    if holding.purchase_date:
        asset.purchase_date = holding.purchase_date
    if holding.isin:
        asset.isin = holding.isin
    # A raw label never replaces the symbol a market-priced holding is quoted
    # under: that ticker was confirmed by a quote or linked by the user, and
    # its price and logo belong to it.
    if holding.ticker and not holding.ticker_quotable and asset.valuation_method != "market_price":
        asset.ticker = holding.ticker
    if holding.maturity_date:
        asset.maturity_date = holding.maturity_date
    return asset


async def _ensure_historical_seed(
    session: AsyncSession,
    asset: Asset,
    purchase_date: date,
    purchase_price,
) -> None:
    """Insert a one-time AssetValue at purchase_date with purchase_price.

    Called on every sync but a no-op once the seed exists. Skips if ANY
    AssetValue already exists on that date (even a manual one) — we don't
    want to stomp a value the user may have entered themselves. A price the
    column cannot hold is left out with a warning: one bad holding must not
    fail the sync of the whole connection (issue #642).
    """
    try:
        seed_amount = bounded_asset_value(purchase_price, "purchase_price")
    except MoneyOutOfRange as exc:
        logger.warning("Not seeding a value for asset %s: %s", asset.id, exc)
        return
    existing = await session.execute(
        select(AssetValue).where(
            AssetValue.asset_id == asset.id,
            AssetValue.date == purchase_date,
            # A market price filled in for that day is no reason to skip it:
            # a reported value supersedes a filled-in one on its day.
            reported_values(),
        )
    )
    if existing.scalars().first() is not None:
        return
    session.add(
        AssetValue(
            asset_id=asset.id,
            amount=seed_amount,
            gross_amount=seed_amount,
            date=purchase_date,
            source="sync",
        )
    )


async def _upsert_asset_value_for_today(
    session: AsyncSession,
    asset: Asset,
    amount: Decimal,
    today: date,
    *,
    gross_amount: Optional[Decimal] = None,
    price: Optional[Decimal] = None,
) -> bool:
    """One sync-sourced AssetValue per asset per day, with its unit value.

    Re-syncing the same day replaces the amount, gross and price in place;
    a later day creates a new row so we build a daily valuation history
    over time.
    `price` records the unit value so performance can tell buying more
    shares apart from the price going up.

    A balance the column cannot hold (a weak-currency holding past 13 digits)
    keeps the row it already had and logs, so one holding never fails the
    sync of the whole connection (issue #642). Returns whether it stored the
    snapshot: the caller has to know, because the metadata written earlier in
    the same sync carries the payload's value date.
    """
    try:
        stored_amount = bounded_asset_value(amount)
        stored_gross = (
            bounded_asset_value(gross_amount, "gross_amount")
            if gross_amount is not None
            else None
        )
    except MoneyOutOfRange as exc:
        logger.warning("Not storing today's synced value for asset %s: %s", asset.id, exc)
        return False
    existing = await session.execute(
        select(AssetValue).where(
            AssetValue.asset_id == asset.id,
            AssetValue.date == today,
            AssetValue.source == "sync",
        )
    )
    row = existing.scalar_one_or_none()
    if row is not None:
        row.amount = stored_amount
        row.price = price
        # A same-day re-sync replaces the whole snapshot: a gross the
        # provider no longer reports must not sit next to the new net.
        row.gross_amount = stored_gross
    else:
        session.add(
            AssetValue(
                asset_id=asset.id,
                amount=stored_amount,
                gross_amount=stored_gross,
                price=price,
                date=today,
                source="sync",
            )
        )
    return True


def _drop_provider_value_date(asset: Asset) -> None:
    """Take the provider's value date back off an asset whose snapshot was refused.

    `_upsert_asset_from_holding` already replaced the metadata blob, so by the
    time the value is refused the marker describes a value that never got
    stored. Left there it would put the new date over the old amount.
    """
    metadata = dict(asset.external_metadata or {})
    if metadata.pop(PROVIDER_VALUE_DATE_METADATA_KEY, None) is None:
        return
    asset.external_metadata = metadata or None


async def _store_todays_snapshot(
    session: AsyncSession,
    asset: Asset,
    holding: HoldingData,
    today: date,
) -> None:
    """Store today's synced value, or take the provider's date off the asset.

    The date only makes sense next to the amount the payload brought; when
    that amount is past the column and left out, it has to go with it.

    A holding priced by its ticker is worth units × quote. The gross the
    provider reports goes with the provider's own balance, not with that
    figure, so its point carries no gross.
    """
    stored = await _upsert_asset_value_for_today(
        session,
        asset,
        _holding_value_for_today(asset, holding),
        today,
        gross_amount=None if _priced_by_ticker(asset) else holding.gross_value,
        price=_holding_price_for_today(asset, holding),
    )
    if not stored:
        _drop_provider_value_date(asset)


# Provider `type` values (Pluggy) and `asset_type` values (plugins) whose
# quantity is a count of exchange-traded units.
_EXCHANGE_TRADED_PROVIDER_TYPES = {"EQUITY", "ETF"}
_EXCHANGE_TRADED_ASSET_TYPES = {"stock", "etf", "crypto"}


def _is_exchange_traded(holding: HoldingData) -> bool:
    """Whether the holding's quantity counts units traded on an exchange."""
    if holding.ticker:
        return True
    if (holding.asset_type or "").casefold() in _EXCHANGE_TRADED_ASSET_TYPES:
        return True
    raw_type = (holding.metadata or {}).get("type") or ""
    return str(raw_type).strip().upper() in _EXCHANGE_TRADED_PROVIDER_TYPES


def _snapshot_unit_price(holding: HoldingData) -> Optional[Decimal]:
    """Unit value consistent with the stored amount, so amount / price
    recovers the share count. Derived from quantity rather than the
    provider's quoted price, which can lag the reported balance.

    A quantity of exactly 1 on a balance-style holding (a CDB, a fund
    balance) is the balance reported as one unit, not a share count: a price
    equal to the balance would make every deposit and redemption read as a
    price move. Such rows store no price, so they carry no share count."""
    if holding.quantity is None or holding.quantity <= 0 or holding.current_value <= 0:
        return None
    if holding.quantity == 1 and not _is_exchange_traded(holding):
        return None
    return holding.current_value / holding.quantity


async def _match_pluggy_category(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    pluggy_category: Optional[str],
    enabled: bool = True,
) -> Optional[uuid.UUID]:
    # `enabled` is the resolved value of the global `use_provider_categories`
    # admin setting. Off = sync skips the provider->user category mapping
    # entirely so transactions arrive uncategorized and Rules are the only
    # source of truth. Default keeps the historical behavior.
    if not enabled or not pluggy_category:
        return None
    # Try exact match first, then prefix before " - " (e.g. "Transfer - PIX" → "Transfer")
    app_name = PLUGGY_CATEGORY_MAP.get(pluggy_category)
    if not app_name and " - " in pluggy_category:
        app_name = PLUGGY_CATEGORY_MAP.get(pluggy_category.split(" - ")[0])
    if not app_name:
        return None
    # Scope to the connection's workspace: a user in multiple workspaces owns
    # the same default category names in each, so a user_id-only lookup returns
    # several rows. `.first()` is belt-and-suspenders — a category match must
    # never crash the whole sync even if a workspace somehow has name dupes.
    result = await session.execute(
        select(Category.id)
        .where(Category.workspace_id == workspace_id, Category.name == app_name)
        .limit(1)
    )
    return result.scalars().first()


def _bank_converted_amount(
    txn_data: TransactionData, account_currency: str, user_currency: str
) -> Optional[Decimal]:
    """The bank's own conversion of a foreign charge into the primary currency.

    Only when the account is held in the primary currency, so the figure the
    bank charged the account is the primary amount. None otherwise.
    """
    if (
        txn_data.amount_in_account_currency is not None
        and txn_data.amount
        and account_currency == user_currency
        and txn_data.currency != account_currency
    ):
        return txn_data.amount_in_account_currency
    return None


def _same_cents(left: Optional[Decimal], right: Optional[Decimal]) -> bool:
    """Whether two optional money values agree to the cent."""
    if left is None or right is None:
        return left is right
    try:
        left_dec = Decimal(str(left))
        right_dec = Decimal(str(right))
        if (
            not left_dec.is_finite()
            or not right_dec.is_finite()
            or abs(left_dec) > MAX_MONEY_AMOUNT + Decimal("1")
            or abs(right_dec) > MAX_MONEY_AMOUNT + Decimal("1")
        ):
            return False
        return left_dec.quantize(CENTS, rounding=ROUND_HALF_UP) == right_dec.quantize(
            CENTS, rounding=ROUND_HALF_UP
        )
    except InvalidOperation:
        return False


async def _stamp_synced_primary_amount(
    session: AsyncSession,
    user_id: uuid.UUID,
    transaction: Transaction,
    converted: Optional[Decimal],
    account_amount: Optional[Decimal] = None,
    *,
    restamp_account: bool = False,
) -> None:
    """Prefer the bank's conversion (see _bank_converted_amount); else use our FX rates.

    `account_amount` is what the bank charged the account. It is kept as the
    row's account-currency amount whatever the user's primary currency is,
    since the account balance must not depend on it (ADR 0027).

    The transaction's amount must already be the charged amount. If either the
    primary or account stamp overflows its column (issue #1795), all four FX
    fields are restored to their previous values so one bad conversion never
    half-stamps the row or fails the sync.
    """
    before = (
        transaction.amount_primary,
        transaction.fx_rate_used,
        transaction.amount_account,
        transaction.amount_account_source,
    )
    try:
        if converted is not None:
            raw_converted = Decimal(str(converted))
            primary = quantize_bounded_conversion(raw_converted)
            if transaction.amount:
                try:
                    rate = bounded_fx_rate(
                        raw_converted / Decimal(str(transaction.amount)),
                        allow_zero=(primary == 0),
                    )
                except ValueError as exc:
                    raise MoneyOutOfRange(str(exc)) from exc
            else:
                rate = Decimal("1")
            transaction.amount_primary = primary
            transaction.fx_rate_used = rate
            await stamp_account_amount(
                session, transaction, bank_amount=account_amount, recompute=restamp_account
            )
        else:
            await stamp_primary_amount(
                session, user_id, transaction,
                account_amount=account_amount, restamp_account=restamp_account,
            )
    except MoneyOutOfRange as exc:
        (
            transaction.amount_primary,
            transaction.fx_rate_used,
            transaction.amount_account,
            transaction.amount_account_source,
        ) = before
        logger.warning(
            "Not stamping synced FX amounts for transaction %s: %s",
            transaction.id,
            exc,
        )


def _eb_row_owns_provider_date(transaction: Transaction, raw: dict) -> bool:
    """Whether an Enable Banking row's stored ``date`` still tracks the
    provider's derived entry date (safe to refresh on a revision) rather than
    an adopted manual date, a claimed-hold date, or a manually edited date."""
    if raw.get(ADOPTED_MANUAL_KEY) or raw.get(SETTLED_HOLD_DATE_KEY):
        return False
    return entry_date(raw) == transaction.date


def _mark_settled_hold_date(transaction: Transaction) -> None:
    """Record that `transaction.date` came from a settled pending hold rather
    than the booked entry, so later booking-date revisions keep the hold date."""
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    if not raw.get(SETTLED_HOLD_DATE_KEY):
        transaction.raw_data = {**raw, SETTLED_HOLD_DATE_KEY: True}


async def _restamp_rekeyed_fx(
    session: AsyncSession,
    user_id: uuid.UUID,
    transaction: Transaction,
    *,
    account_currency: str,
    user_currency: str,
    txn_data: Optional[TransactionData] = None,
    bank_account_amount: Optional[Decimal] = None,
) -> None:
    """Refresh rate-derived FX stamps after an Enable Banking re-key moves
    ``transaction.date``, preserving bank-supplied and user-entered conversions."""
    if transaction.is_ignored:
        return
    has_typed_primary = (
        transaction.amount_primary_typed is not None
        and same_currency(transaction.amount_primary_typed_currency, user_currency)
    )
    has_bank_or_user_account = transaction.amount_account_source in (
        ACCOUNT_AMOUNT_FROM_BANK,
        ACCOUNT_AMOUNT_FROM_USER,
    )
    account_is_primary = same_currency(account_currency, user_currency)
    bank_supplied_primary = (
        account_is_primary
        and transaction.amount_account_source == ACCOUNT_AMOUNT_FROM_BANK
    )
    if txn_data is not None:
        incoming_account_amount = txn_data.amount_in_account_currency
        incoming_converted = _bank_converted_amount(
            txn_data, account_currency, user_currency
        )
    else:
        incoming_account_amount = bank_account_amount
        incoming_converted = (
            bank_account_amount
            if (
                bank_account_amount is not None
                and transaction.amount
                and account_is_primary
                and not same_currency(transaction.currency, account_currency)
            )
            else None
        )

    if has_typed_primary:
        # User explicitly typed amount_primary: keep primary FX untouched,
        # but still refresh a purely rate-derived account amount when the
        # account is in a third currency.
        if (
            not has_bank_or_user_account
            and not account_is_primary
            and not same_currency(transaction.currency, account_currency)
        ):
            try:
                await stamp_account_amount(session, transaction, recompute=True)
            except MoneyOutOfRange as exc:
                logger.warning(
                    "Not restamping account FX for transaction %s: %s",
                    transaction.id,
                    exc,
                )
        return

    if bank_supplied_primary and incoming_converted is None:
        # The bank supplied the settled charge in the primary/account currency;
        # moving the date must not overwrite it with a market FX rate.
        return

    if incoming_converted is not None and transaction.amount_account_source != ACCOUNT_AMOUNT_FROM_USER:
        await _stamp_synced_primary_amount(
            session,
            user_id,
            transaction,
            incoming_converted,
            incoming_account_amount,
            restamp_account=True,
        )
        return

    restamp_account = not has_bank_or_user_account
    resolved_bank_account = (
        incoming_account_amount
        if transaction.amount_account_source != ACCOUNT_AMOUNT_FROM_USER
        else None
    )
    await _stamp_synced_primary_amount(
        session,
        user_id,
        transaction,
        None,
        resolved_bank_account,
        restamp_account=restamp_account,
    )


async def _find_installment_category(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
) -> Optional[uuid.UUID]:
    source = await _find_installment_source(session, account_id, txn_data)
    return source.category_id if source is not None else None


async def _find_installment_source(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
) -> Optional[Transaction]:
    """Reuse the latest user-selected category from an earlier installment.

    Pluggy gives every parcel the original purchase date, installment count,
    and total purchase amount. Together with the card account and transaction
    type, those fields identify the purchase series without relying on the
    description (whose ``03/12`` suffix changes every month).

    Only earlier synced parcels qualify. This keeps manual installment series
    separate and lets a user's most recent category correction become the
    source of truth for the next imported parcel. A split parcel hands on its
    parts (see `_find_installment_source`).
    """
    if (
        txn_data.installment_number is None
        or txn_data.total_installments is None
        or txn_data.installment_total_amount is None
        or txn_data.installment_purchase_date is None
    ):
        return None

    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            # A split parcel counts as the latest choice too, and hands on its
            # parts rather than letting an older parcel's category win.
            or_(
                Transaction.category_id.is_not(None),
                Transaction.has_category_lines.is_(True),
            ),
            Transaction.installment_purchase_date == txn_data.installment_purchase_date,
            Transaction.total_installments == txn_data.total_installments,
            Transaction.installment_total_amount == txn_data.installment_total_amount,
            Transaction.type == txn_data.type,
            Transaction.installment_number < txn_data.installment_number,
        )
        .order_by(Transaction.installment_number.desc(), Transaction.date.desc())
        .limit(1)
    )
    return result.scalars().first()


async def get_connections(session: AsyncSession, workspace_id: uuid.UUID) -> list[BankConnection]:
    result = await session.execute(
        select(BankConnection)
        .where(BankConnection.workspace_id == workspace_id)
        .options(
            selectinload(BankConnection.accounts),
            selectinload(BankConnection.institutions),
            selectinload(BankConnection.account_links).selectinload(
                AccountConnectionLink.account
            ),
        )
        .execution_options(populate_existing=True)
        .order_by(BankConnection.created_at.desc())
    )
    return list(result.scalars().all())


async def get_connection(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Optional[BankConnection]:
    statement = (
        select(BankConnection)
        .where(BankConnection.id == connection_id, BankConnection.workspace_id == workspace_id)
        .options(
            selectinload(BankConnection.accounts),
            selectinload(BankConnection.institutions),
            selectinload(BankConnection.account_links).selectinload(
                AccountConnectionLink.account
            ),
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def get_oauth_url(
    provider_name: str,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    flow_params: Optional[dict] = None,
    reconnect_connection_id: Optional[uuid.UUID] = None,
    session: AsyncSession | None = None,
) -> str:
    provider = get_provider(provider_name, settings=await resolve_settings(session, workspace_id))
    state = await oauth_state.store_state(
        {
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
            "provider": provider_name,
            "flow_params": flow_params or {},
            "reconnect_connection_id": (
                str(reconnect_connection_id) if reconnect_connection_id else None
            ),
        }
    )
    return await provider.get_oauth_url(provider.redirect_uri, state, flow_params)


async def get_reauth_url(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> str:
    connection = await get_connection(session, connection_id, workspace_id)
    if not connection:
        raise ValueError("Connection not found")
    provider = get_provider(connection.provider, settings=await resolve_settings(session, workspace_id))
    state = await oauth_state.store_state(
        {
            "user_id": str(user_id),
            "workspace_id": str(workspace_id),
            "provider": connection.provider,
            "flow_params": (connection.settings or {}).get("flow_params") or {},
            "reconnect_connection_id": str(connection.id),
        }
    )
    return await provider.reauth_url(
        connection.credentials or {},
        connection.settings or {},
        provider.redirect_uri,
        state,
    )


async def list_provider_institutions(
    provider_name: str,
    country: Optional[str] = None,
    session: AsyncSession | None = None,
    workspace_id: uuid.UUID | None = None,
) -> dict:
    provider = get_provider(provider_name, settings=await resolve_settings(session, workspace_id))
    data = await provider.list_institutions(country)
    return {
        "countries": data.countries,
        "institutions": [
            {
                "name": i.name,
                "display_name": i.display_name,
                "country": i.country,
                "logo": i.logo,
                "bic": i.bic,
                "psu_types": i.psu_types,
                "max_consent_days": i.max_consent_days,
                "max_history_days": i.max_history_days,
            }
            for i in data.institutions
        ],
    }


async def create_connect_token(
    provider_name: str, user_id: uuid.UUID, item_id: str | None = None,
    session: AsyncSession | None = None,
    workspace_id: uuid.UUID | None = None,
    oauth_redirect_uri: str | None = None,
) -> dict:
    """A widget token; ``oauth_redirect_uri`` is a native app's return address,
    accepted only when PLUGGY_APP_OAUTH_REDIRECT_URIS lists it (ValueError otherwise)."""
    if oauth_redirect_uri is not None and oauth_redirect_uri not in allowed_app_oauth_redirect_uris():
        raise ValueError("oauth_redirect_uri is not an allowed app address")
    provider = get_provider(provider_name, settings=await resolve_settings(session, workspace_id))
    if oauth_redirect_uri is None:
        token_data = await provider.create_connect_token(str(user_id), item_id=item_id)
    else:
        token_data = await provider.create_connect_token(
            str(user_id), item_id=item_id, oauth_redirect_uri=oauth_redirect_uri
        )
    return {"access_token": token_data.access_token}


def allowed_app_oauth_redirect_uris() -> set[str]:
    raw = get_settings().pluggy_app_oauth_redirect_uris
    return {uri.strip() for uri in raw.split(",") if uri.strip()}


async def update_connection_settings(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings_update: dict,
) -> Optional[BankConnection]:
    # Lock the connection row under the same lock used by reconnect so a stale
    # settings read cannot overwrite a concurrent reconnect generation bump or
    # sync revision update.
    connection = await get_connection(
        session, connection_id, workspace_id, for_update=True
    )
    if not connection:
        return None
    # Read the settings under the row lock: two saves at once must not both
    # compare against the same old reserves switch (ADR 0093).
    await session.refresh(connection, with_for_update=True)

    updates = dict(settings_update)
    if "display_name" in updates:
        raw = updates.pop("display_name")
        trimmed = raw.strip() if isinstance(raw, str) else raw
        connection.display_name = trimmed or None

    current = dict(connection.settings or {})
    reserves_were_assets = _reserves_as_assets_enabled(current)
    for key, value in updates.items():
        if value is not None:
            current[key] = value
    connection.settings = current

    if _reserves_as_assets_enabled(current) != reserves_were_assets:
        await _apply_reserves_as_assets(session, connection)

    await session.commit()
    return await get_connection(session, connection_id, workspace_id)


def _reactivate_connection(
    connection: BankConnection, connection_data,
) -> None:
    """Point a connection at the credentials and provider ids of a new session.

    Everything the provider owns follows the new authorization; what the user
    owns — the name, the settings, the accounts and their history — stays.
    `last_sync_at` restarts the window so the next sync reconciles the
    accounts against a feed whose ids belong to another session.
    """
    connection.external_id = connection_data.external_id
    connection.institution_name = (
        connection_data.institution_name or connection.institution_name
    )
    connection.logo_url = _clean_logo_url(connection_data.logo_url) or connection.logo_url
    connection.credentials = connection_data.credentials
    connection.status = "active"
    # Re-sync from current data on next sync cycle.
    connection.last_sync_at = None
    # New credentials end a backoff earned by failing ones, so the next
    # cycle syncs it. A rate-limit backoff stays: the bank's quota is the
    # same whatever the credentials.
    reconnect_settings = connection.settings or {}
    backoff = reconnect_settings.get(SYNC_BACKOFF_KEY)
    if backoff is not None and not (
        isinstance(backoff, dict) and backoff.get("rate_limited") is True
    ):
        connection.settings = {
            key: value
            for key, value in reconnect_settings.items()
            if key != SYNC_BACKOFF_KEY
        }
    # The failure the old credentials left no longer says anything.
    connection.settings = _with_sync_failure(connection.settings, None)
    # Tag each reconnect with a unique generation so an in-flight sync that
    # committed account registration before this reconnect cannot import stale
    # data or stamp checkpoints over the reset even when external_id/credentials
    # stay identical (e.g. Pluggy update mode).
    connection.settings = {
        **(connection.settings or {}),
        RECONNECT_GENERATION_KEY: uuid.uuid4().hex,
    }


async def _connection_holding_these_accounts(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    provider_name: str,
    accounts: Sequence[AccountData],
) -> Optional[BankConnection]:
    """The connected bank these provider accounts already belong to (#1224).

    Connecting a bank again from the Accounts page, instead of pressing
    Reconnect, used to create a second connection and a second row for every
    account the first one already held. Enable Banking scopes an account's
    `uid` to one session, so a new consent renames every account and nothing
    on the row matches by id. The identification hash survives the session and
    names the same real account across sessions, so an incoming account whose
    hash a live connection of this provider already holds says the user is
    re-authorising that connection, not adding a second one.

    Scoped to the connecting user (`BankConnection.user_id == user_id`) so a
    partner connecting a shared workspace bank login with overlapping joint
    accounts never overwrites the first member's connection (#1341). Both
    primary `Account` rows and non-rejected `AccountConnectionLink` rows are
    checked so a joint account already linked to two connections leaves the
    answer open instead of guessing between them.
    """
    hashes = {a.stable_external_id for a in accounts if a.stable_external_id}
    if not hashes:
        return None
    account_conn_ids = (await session.execute(
        select(Account.connection_id)
        .join(BankConnection, BankConnection.id == Account.connection_id)
        .where(
            BankConnection.workspace_id == workspace_id,
            BankConnection.user_id == user_id,
            BankConnection.provider == provider_name,
            BankConnection.status != DISCONNECTED_STATUS,
            Account.stable_external_id.in_(hashes),
        )
        .distinct()
    )).scalars().all()
    link_conn_ids = (await session.execute(
        select(AccountConnectionLink.connection_id)
        .join(BankConnection, BankConnection.id == AccountConnectionLink.connection_id)
        .where(
            BankConnection.workspace_id == workspace_id,
            BankConnection.user_id == user_id,
            BankConnection.provider == provider_name,
            BankConnection.status != DISCONNECTED_STATUS,
            AccountConnectionLink.status != "rejected",
            AccountConnectionLink.stable_external_id.in_(hashes),
        )
        .distinct()
    )).scalars().all()
    connection_ids = {cid for cid in (*account_conn_ids, *link_conn_ids) if cid is not None}
    if len(connection_ids) != 1:
        return None
    return await session.get(BankConnection, next(iter(connection_ids)))


def _disambiguate_account_candidates(
    candidates: Sequence[Account], acc_data: AccountData
) -> Optional[Account]:
    """Narrow account rows sharing a bank-level identifier.

    Always requires compatible currency and type (including when only a single
    candidate matches a fingerprint) so a checking ledger can never rebind to a
    savings account sharing the same bank number/fingerprint. When multiple
    compatible rows remain, narrow by masked number, then normalized account
    name; fail closed if still ambiguous.
    """
    narrowed = [
        row
        for row in candidates
        if row.currency == acc_data.currency and row.type == acc_data.type
    ]
    if len(narrowed) <= 1:
        return narrowed[0] if narrowed else None
    if acc_data.masked_number:
        by_mask = [
            row for row in narrowed if row.masked_number == acc_data.masked_number
        ]
        if by_mask:
            narrowed = by_mask
    if len(narrowed) > 1:
        norm_name = _normalized_account_name(acc_data.name)
        if norm_name:
            by_name = [
                row
                for row in narrowed
                if _normalized_account_name(row.name) == norm_name
            ]
            if by_name:
                narrowed = by_name
    return narrowed[0] if len(narrowed) == 1 else None


def _effective_fallbacks_for_candidate(
    acc: Account,
    acc_data: AccountData,
    *,
    require_matching_institution: bool,
) -> tuple[str, ...]:
    """Return fallback fingerprints applicable to ``acc``.

    Institution-scoped key-rotation fallbacks always apply. Legacy unscoped v1
    plugin fingerprints apply ONLY when the stored account's institution
    matches ``acc_data.institution_external_id`` (or, for same-connection
    rebinds only, when the stored account has no institution recorded),
    preventing cross-institution auto-linking during v1→v2 upgrade.
    """
    if not acc_data.legacy_plugin_fingerprints:
        return acc_data.fallback_account_fingerprints
    inc_inst = (acc_data.institution_external_id or "").strip()
    if not inc_inst:
        return acc_data.fallback_account_fingerprints
    cand_inst_raw = acc.institution.external_id if acc.institution is not None else None
    cand_inst = (cand_inst_raw or "").strip()
    if cand_inst == inc_inst or (not require_matching_institution and not cand_inst):
        return (
            *acc_data.fallback_account_fingerprints,
            *acc_data.legacy_plugin_fingerprints,
        )
    return acc_data.fallback_account_fingerprints


def _source_conn_matches_feed(
    stored_connection_id: Optional[uuid.UUID],
    current_connection_id: Optional[uuid.UUID],
    *,
    allow_untagged: bool = True,
) -> bool:
    """Whether a stored transaction's owning feed matches ``current_connection_id``."""
    if current_connection_id is None:
        return True
    if stored_connection_id is not None:
        return stored_connection_id == current_connection_id
    return allow_untagged


def _tx_matches_feed(
    tx: Transaction,
    current_connection_id: Optional[uuid.UUID],
    *,
    allow_untagged: bool = True,
) -> bool:
    return _source_conn_matches_feed(
        tx.source_connection_id,
        current_connection_id,
        allow_untagged=allow_untagged,
    )


def _same_provider_fingerprints(
    acc: Account,
    cand_conn: BankConnection,
    provider: str,
) -> list[str]:
    """Collect fingerprints on ``acc`` and its active links belonging to ``provider``."""
    fps: list[str] = []
    if cand_conn.provider == provider and acc.account_fingerprint:
        fps.append(acc.account_fingerprint)
    for link in acc.connection_links:
        if (
            link.status == "active"
            and link.account_fingerprint
            and link.connection is not None
            and link.connection.provider == provider
        ):
            fps.append(link.account_fingerprint)
    return fps


async def _find_cross_connection_match(
    session: AsyncSession,
    connection: BankConnection,
    acc_data: AccountData,
    rejected_account_ids: set[uuid.UUID],
    claimed_account_ids: set[uuid.UUID],
) -> Optional[tuple[Account, Literal["active", "pending"]]]:
    """Match an incoming account on `connection` to an existing workspace account
    from another connection (joint accounts, #1341)."""
    excluded_ids = rejected_account_ids | claimed_account_ids
    rows = (
        await session.execute(
            select(Account, BankConnection)
            .join(BankConnection, BankConnection.id == Account.connection_id)
            .where(
                Account.workspace_id == connection.workspace_id,
                Account.connection_id.is_not(None),
                Account.connection_id != connection.id,
                Account.is_closed.is_(False),
            )
            .options(
                selectinload(Account.institution),
                selectinload(Account.connection_links).selectinload(
                    AccountConnectionLink.connection
                ),
            )
        )
    ).all()
    candidates = [
        (acc, cand_conn)
        for acc, cand_conn in rows
        if acc.id not in excluded_ids
        and not any(
            link.connection_id == connection.id and link.status in ("active", "pending")
            for link in acc.connection_links
        )
    ]
    if not candidates:
        return None

    # Tier 1: High-confidence keyed HMAC account_fingerprint + same provider + same currency + same type.
    # Each active link's fingerprint is checked against its own connection's provider
    # (so a surviving Pluggy link still matches after Enable Banking takes over as primary),
    # and any conflicting comparable same-provider fingerprint on the account or its active
    # links (e.g. a known COMPE code on primary vs an unspecified-COMPE secondary) rejects
    # the match.
    if acc_data.account_fingerprint or acc_data.fallback_account_fingerprints:
        fp_matches: list[Account] = []
        for acc, cand_conn in candidates:
            if acc.currency != acc_data.currency or acc.type != acc_data.type:
                continue
            same_provider_fps = _same_provider_fingerprints(
                acc, cand_conn, connection.provider
            )
            if not same_provider_fps:
                continue
            cand_fallbacks = _effective_fallbacks_for_candidate(
                acc, acc_data, require_matching_institution=True
            )
            if any(
                fingerprints_match(
                    fp,
                    acc_data.account_fingerprint,
                    fallback_fps=cand_fallbacks,
                )
                for fp in same_provider_fps
            ) and not any(
                fingerprints_conflict(
                    fp,
                    acc_data.account_fingerprint,
                    fallback_fps=cand_fallbacks,
                )
                for fp in same_provider_fps
            ):
                fp_matches.append(acc)
        picked = _disambiguate_account_candidates(fp_matches, acc_data)
        if picked is not None:
            return picked, "active"

    # Tier 2: High-confidence same-provider stable_external_id + mask + currency + type.
    # Intentionally does not reject on differing `account_fingerprint` so
    # SECRET_KEY rotation or cross-instance restore still matches identical
    # same-provider stable IDs.
    if acc_data.stable_external_id and acc_data.masked_number:
        stable_matches = [
            acc
            for acc, cand_conn in candidates
            if acc.masked_number == acc_data.masked_number
            and acc.currency == acc_data.currency
            and acc.type == acc_data.type
            and (
                (
                    cand_conn.provider == connection.provider
                    and acc.stable_external_id == acc_data.stable_external_id
                )
                or any(
                    link.status == "active"
                    and link.connection is not None
                    and link.connection.provider == connection.provider
                    and link.stable_external_id == acc_data.stable_external_id
                    for link in acc.connection_links
                )
            )
        ]
        if len(stable_matches) == 1:
            return stable_matches[0], "active"

    # Tier 3: Lower-confidence candidate (masked_number + currency + type +
    # name/institution similarity, with no conflicting fingerprints) -> pending.
    if acc_data.masked_number:
        conn_inst = _normalized_account_name(connection.institution_name)
        inc_inst = _normalized_account_name(acc_data.institution_name) or conn_inst
        pending_matches: list[Account] = []
        for acc, cand_conn in candidates:
            if (
                acc.masked_number != acc_data.masked_number
                or acc.currency != acc_data.currency
                or acc.type != acc_data.type
            ):
                continue
            if any(
                fingerprints_conflict(
                    fp,
                    acc_data.account_fingerprint,
                    fallback_fps=acc_data.fallback_account_fingerprints,
                )
                for fp in _same_provider_fingerprints(
                    acc, cand_conn, connection.provider
                )
            ):
                continue
            cand_inst = _normalized_account_name(cand_conn.institution_name)
            name_sim = token_overlap(acc.name, acc_data.name) >= 0.6
            inst_match = bool(inc_inst and cand_inst and inc_inst == cand_inst)
            if name_sim or inst_match:
                pending_matches.append(acc)
        if len(pending_matches) == 1:
            return pending_matches[0], "pending"

    return None


async def _ensure_account_link(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    connection_id: uuid.UUID,
    acc_data: AccountData,
    *,
    is_primary_feed: bool,
    status: str = "active",
    last_synced_at: Optional[datetime] = None,
) -> AccountConnectionLink:
    existing = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.account_id == account_id,
                AccountConnectionLink.connection_id == connection_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.external_id = acc_data.external_id
        if acc_data.stable_external_id is not None:
            existing.stable_external_id = acc_data.stable_external_id
        if acc_data.account_fingerprint is not None:
            existing.account_fingerprint = prefer_fingerprint(
                existing.account_fingerprint,
                acc_data.account_fingerprint,
                fallback_fps=acc_data.fallback_account_fingerprints,
            )
        existing.is_primary_feed = is_primary_feed
        existing.status = status
        if last_synced_at is not None:
            existing.last_synced_at = last_synced_at
        return existing

    link = AccountConnectionLink(
        workspace_id=workspace_id,
        account_id=account_id,
        connection_id=connection_id,
        external_id=acc_data.external_id,
        stable_external_id=acc_data.stable_external_id,
        account_fingerprint=acc_data.account_fingerprint,
        is_primary_feed=is_primary_feed,
        status=status,
        last_synced_at=last_synced_at,
    )
    session.add(link)
    await session.flush()
    return link


async def _lock_workspace_for_account_matching(
    session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    """Serialize cross-connection account matching and creation within a workspace.

    Uses a transaction-scoped PostgreSQL advisory lock (same pattern as
    ``quota_service._lock``) so concurrent OAuth callbacks and regular syncs
    cannot both miss the cross-connection lookup and create duplicate accounts,
    without conflicting with ``FOR KEY SHARE`` foreign-key checks on
    ``workspaces``. SQLite serializes writers on its own.
    """
    bind = session.bind
    if bind is None or bind.dialect.name != "postgresql":
        return
    await session.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtext(f"account-match:{workspace_id}")
            )
        )
    )


async def _maybe_copy_secondary_fingerprint(
    session: AsyncSession,
    account: Account,
    connection: BankConnection,
    acc_data: AccountData,
    *,
    require_matching_institution: bool = True,
) -> None:
    """Copy a secondary feed's fingerprint onto ``account`` only when the
    account's primary connection uses the same provider, so another provider's
    digest is never mistaken for the primary provider's fingerprint."""
    if acc_data.account_fingerprint is None:
        return
    locked_account = await session.scalar(
        select(Account)
        .where(Account.id == account.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_account is None or locked_account.connection_id is None:
        return
    primary_conn = await session.get(BankConnection, locked_account.connection_id)
    if primary_conn is None or primary_conn.provider != connection.provider:
        return
    eff_fallbacks = _effective_fallbacks_for_candidate(
        locked_account,
        acc_data,
        require_matching_institution=require_matching_institution,
    )
    if locked_account.account_fingerprint is None or fingerprints_match(
        locked_account.account_fingerprint,
        acc_data.account_fingerprint,
        fallback_fps=eff_fallbacks,
    ):
        locked_account.account_fingerprint = prefer_fingerprint(
            locked_account.account_fingerprint,
            acc_data.account_fingerprint,
            fallback_fps=eff_fallbacks,
        )


async def _has_healthy_primary_connection(
    session: AsyncSession, account_id: uuid.UUID, exclude_connection_id: uuid.UUID
) -> bool:
    row = (
        await session.execute(
            select(AccountConnectionLink.id)
            .join(
                BankConnection,
                BankConnection.id == AccountConnectionLink.connection_id,
            )
            .where(
                AccountConnectionLink.account_id == account_id,
                AccountConnectionLink.connection_id != exclude_connection_id,
                AccountConnectionLink.status == "active",
                AccountConnectionLink.is_primary_feed.is_(True),
                BankConnection.status == "active",
            )
        )
    ).first()
    return row is not None


async def handle_oauth_callback(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    code: str,
    provider_name: Optional[str] = None,
    state: Optional[str] = None,
    sync_assets: Optional[bool] = None,
    reconnect_connection_id: Optional[uuid.UUID] = None,
) -> BankConnection:
    state_payload: dict = {}
    if state:
        consumed = await oauth_state.consume_state(state)
        if not consumed:
            raise ValueError("OAuth state is invalid or expired")
        # The state is authoritative — caller-supplied provider_name is a hint.
        if consumed.get("user_id") != str(user_id):
            raise ValueError("OAuth state user does not match authenticated user")
        if consumed.get("workspace_id") != str(workspace_id):
            raise ValueError("OAuth state workspace does not match active workspace")
        state_payload = consumed
        provider_name = consumed.get("provider") or provider_name
    reconnect_id = state_payload.get("reconnect_connection_id") or reconnect_connection_id
    existing_reconnect: BankConnection | None = None
    if reconnect_id:
        existing_reconnect = await session.get(
            BankConnection,
            uuid.UUID(str(reconnect_id)),
            populate_existing=True,
        )
        if not existing_reconnect or existing_reconnect.workspace_id != workspace_id:
            raise ValueError("Reconnect target connection not found")
        # Token reconnects do not carry OAuth state, so the request body may be
        # the only source of provider_name. Never allow a pasted token for one
        # provider to overwrite another provider's stored credentials.
        if provider_name and provider_name != existing_reconnect.provider:
            raise ValueError("Reconnect provider does not match target connection")
        provider_name = existing_reconnect.provider

    if not provider_name:
        raise ValueError("OAuth callback missing provider")

    used_settings = await resolve_settings(session, workspace_id)
    provider = get_provider(provider_name, settings=used_settings)
    connection_data = await provider.handle_oauth_callback(code)
    # The connection exists under the account the provider was built with; an
    # admin may have moved the workspace since. Holds the lock until it commits.
    await ensure_account_unchanged(session, provider_name, workspace_id, used_settings)

    if existing_reconnect is None:
        existing_reconnect = await _connection_holding_these_accounts(
            session, workspace_id, user_id, provider_name, connection_data.accounts
        )

    if existing_reconnect:
        locked_reconnect = await session.scalar(
            select(BankConnection)
            .where(BankConnection.id == existing_reconnect.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_reconnect is None:
            raise ValueError("Reconnect target connection not found")
        existing_reconnect = locked_reconnect
        _reactivate_connection(existing_reconnect, connection_data)
        await session.execute(
            update(AccountConnectionLink)
            .where(AccountConnectionLink.connection_id == existing_reconnect.id)
            .values(last_synced_at=None)
        )
        if workspace_id not in await hold_active(session, [workspace_id]):
            await session.rollback()
            raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
        await session.commit()
        return await get_connection(session, existing_reconnect.id, workspace_id) or existing_reconnect

    # A new connection, not a reconnect: it counts toward the account's limit (ADR 0049).
    await quota_service.check_new_bank_connection(session, workspace_id)
    flow_params = dict(state_payload.get("flow_params") or {})
    flow_sync_assets = flow_params.pop("sync_assets", None)
    initial_settings: dict[str, object] = {"flow_params": flow_params}
    if sync_assets is None and isinstance(flow_sync_assets, bool):
        sync_assets = flow_sync_assets
    if sync_assets is not None:
        initial_settings["sync_assets"] = sync_assets

    connection = BankConnection(
        workspace_id=workspace_id,
        user_id=user_id,
        provider=provider_name,
        external_id=connection_data.external_id,
        institution_name=connection_data.institution_name,
        logo_url=_clean_logo_url(connection_data.logo_url),
        credentials=connection_data.credentials,
        settings=initial_settings,
        status="active",
    )
    session.add(connection)
    await session.flush()

    user = await session.get(User, user_id)
    user_currency = user.primary_currency if user else get_settings().default_currency

    use_provider_cats = await admin_service.use_provider_categories(session)

    # Holdings are fetched before the accounts so each account balance knows
    # whether its auto-invested portion is counted as an asset (issue #843).
    # Without a payload (asset sync off or a failed fetch) the deduction is
    # decided from the live synced assets already stored.
    holdings: Optional[list[HoldingData]] = None
    if _sync_assets_enabled(connection.settings):
        holdings = await _fetch_holdings(
            session, connection, connection_data.credentials, provider
        )
    auto_invested_deducted = await _resolve_auto_invested_deductions(
        session, connection, holdings, connection_data.accounts
    )

    # Serialize concurrent first OAuth callbacks and regular syncs within the
    # same workspace so two simultaneous logins/syncs for a joint account
    # cannot both miss the cross-connection lookup and create duplicate
    # accounts. Held only through the commit below, before bank imports begin.
    await _lock_workspace_for_account_matching(session, workspace_id)

    institution_cache: dict[str, Institution] = {}
    synced_accounts: list[tuple[Account, AccountData]] = []
    claimed_account_ids: set[uuid.UUID] = set()
    failover_account_ids: set[uuid.UUID] = set()
    provider_name = connection.provider
    for acc_data in connection_data.accounts:
        cross_match = await _find_cross_connection_match(
            session, connection, acc_data, set(), claimed_account_ids
        )
        if cross_match is not None:
            matched_account, link_status = cross_match
            claimed_account_ids.add(matched_account.id)
            if link_status == "pending":
                await _ensure_account_link(
                    session,
                    workspace_id,
                    matched_account.id,
                    connection.id,
                    acc_data,
                    is_primary_feed=False,
                    status="pending",
                )
                continue
            locked_account = await session.scalar(
                select(Account)
                .where(Account.id == matched_account.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_account is not None:
                matched_account = locked_account
            has_primary = await _has_healthy_primary_connection(
                session, matched_account.id, connection.id
            )
            if matched_account.is_closed or has_primary:
                await _maybe_copy_secondary_fingerprint(
                    session,
                    matched_account,
                    connection,
                    acc_data,
                    require_matching_institution=True,
                )
                await _ensure_account_link(
                    session,
                    workspace_id,
                    matched_account.id,
                    connection.id,
                    acc_data,
                    is_primary_feed=False,
                    status="active",
                )
                continue
            institution = await _resolve_institution(
                session, connection.id, institution_cache, acc_data
            )
            old_primary_conn = (
                await session.get(BankConnection, matched_account.connection_id)
                if matched_account.connection_id is not None
                else None
            )
            if old_primary_conn is not None:
                await _rekey_reserve_assets(
                    session,
                    connection,
                    matched_account.external_id,
                    acc_data.external_id,
                    from_connection=old_primary_conn,
                    account_id=matched_account.id,
                )
            await session.execute(
                update(AccountConnectionLink)
                .where(
                    AccountConnectionLink.account_id == matched_account.id,
                    AccountConnectionLink.is_primary_feed.is_(True),
                )
                .values(is_primary_feed=False)
            )
            await session.flush()
            matched_account.connection_id = connection.id
            matched_account.external_id = acc_data.external_id
            matched_account.user_id = user_id
            matched_account.institution_id = institution.id if institution else None
            if matched_account.display_name is None and institution is not None:
                matched_account.display_name = institution.name
            if acc_data.stable_external_id is not None:
                matched_account.stable_external_id = acc_data.stable_external_id
            if old_primary_conn is not None and old_primary_conn.provider == provider_name:
                if acc_data.account_fingerprint is not None:
                    matched_account.account_fingerprint = prefer_fingerprint(
                        matched_account.account_fingerprint,
                        acc_data.account_fingerprint,
                        fallback_fps=acc_data.fallback_account_fingerprints,
                    )
            else:
                # Another provider's digest (or one whose outgoing connection is
                # gone) is not evidence for this provider: keep the incoming
                # fingerprint, even None, as the other promotion paths do.
                matched_account.account_fingerprint = acc_data.account_fingerprint
            await _ensure_account_link(
                session,
                workspace_id,
                matched_account.id,
                connection.id,
                acc_data,
                is_primary_feed=True,
                status="active",
            )
            await _sync_reserved_balances(session, matched_account, acc_data)
            failover_account_ids.add(matched_account.id)
            synced_accounts.append((matched_account, acc_data))
            continue

        is_cc = acc_data.type == "credit_card"
        institution = await _resolve_institution(
            session, connection.id, institution_cache, acc_data
        )
        account = Account(
            user_id=user_id,
            workspace_id=workspace_id,
            connection_id=connection.id,
            external_id=acc_data.external_id,
            stable_external_id=acc_data.stable_external_id,
            account_fingerprint=acc_data.account_fingerprint,
            name=acc_data.name,
            display_name=institution.name if institution else None,
            masked_number=acc_data.masked_number,
            type=acc_data.type,
            # The full reported balance until the holdings it would deduct
            # are stored: the first import applies the deduction in the same
            # transaction, so a failed import never leaves money uncounted.
            # Signed like every later sync stores it, so a card does not read
            # as credit until the second sync.
            balance=_new_account_balance(provider_name, acc_data, {}),
            currency=acc_data.currency,
            credit_limit=acc_data.credit_limit if is_cc else None,
            statement_close_day=acc_data.statement_close_day if is_cc else None,
            payment_due_day=acc_data.payment_due_day if is_cc else None,
            minimum_payment=acc_data.minimum_payment if is_cc else None,
            card_brand=acc_data.card_brand if is_cc else None,
            card_level=acc_data.card_level if is_cc else None,
            shared_balance_group=(
                f"{connection.id}:{acc_data.shared_balance_group}"
                if acc_data.shared_balance_group else None
            ),
            institution_id=institution.id if institution else None,
        )
        session.add(account)
        await session.flush()

        await _ensure_account_link(
            session,
            workspace_id,
            account.id,
            connection.id,
            acc_data,
            is_primary_feed=True,
            status="active",
        )
        await _sync_reserved_balances(session, account, acc_data)
        synced_accounts.append((account, acc_data))

    if failover_account_ids:
        connection.settings = _with_failover_dedup_accounts(
            connection.settings, {str(aid) for aid in failover_account_ids}
        )

    # The connection, the session it stores and its accounts are committed
    # before anything is read from the bank. A first import the provider
    # refuses must never take the authorization with it: a rollback would
    # spend the consent the user just gave and send them through the bank's
    # login again (issue #1406, the same problem #1400 fixed on a reconnect).
    # Hold the workspace active right before committing after provider I/O so
    # an administrator suspension during OAuth cannot commit new connections or
    # takeover writes (ADR 0052).
    if workspace_id not in await hold_active(session, [workspace_id]):
        await session.rollback()
        raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
    await session.commit()
    # Read before anything can roll back: a rollback expires the connection,
    # and reading an expired attribute here would need I/O the async session
    # cannot do implicitly.
    connection_id = connection.id

    try:
        with rates_in_callers_transaction(), recurring_match_service.deferred_following(session):
            # Once committed the connection is visible, so a sync can start on it
            # while the bank is still being read here. Both paths take the
            # connection's row lock; a sync that finished first already imported
            # the history, and importing it again would duplicate it.
            if not await _claim_first_import(session, connection_id):
                await session.rollback()
                return await get_connection(session, connection_id, workspace_id) or connection
            for account, acc_data in synced_accounts:
                if not account.is_closed:
                    account.balance = _provider_to_internal_balance(
                        provider_name,
                        account.type,
                        _account_balance(acc_data, account.type, auto_invested_deducted),
                        available_credit=acc_data.available_credit,
                        credit_limit=(
                            acc_data.credit_limit
                            if acc_data.credit_limit is not None
                            else account.credit_limit
                        ),
                    )
            complete_account_ids, new_tx_ids = await _run_first_import(
                session,
                connection=connection,
                accounts=synced_accounts,
                provider=provider,
                credentials=connection_data.credentials,
                user_id=user_id,
                workspace_id=workspace_id,
                user_currency=user_currency,
                use_provider_cats=use_provider_cats,
                holdings=holdings,
                failover_account_ids=failover_account_ids,
            )
            expected_account_ids = {account.id for account, _ in synced_accounts}
            all_complete = bool(expected_account_ids) and expected_account_ids.issubset(
                complete_account_ids
            )
            now = datetime.now(timezone.utc)
            if all_complete:
                connection.last_sync_at = now
                if failover_account_ids:
                    connection.settings = _without_failover_dedup_accounts(
                        connection.settings, {str(aid) for aid in failover_account_ids}
                    )
            partial_failure = _partial_sync_failure(provider)
            if partial_failure is not None:
                connection.settings = _with_sync_failure(
                    connection.settings, partial_failure
                )
                connection.settings = _with_partial_sync_pending(
                    connection.settings, partial_failure
                )
            if complete_account_ids:
                await session.execute(
                    update(AccountConnectionLink)
                    .where(
                        AccountConnectionLink.connection_id == connection_id,
                        AccountConnectionLink.account_id.in_(complete_account_ids),
                        AccountConnectionLink.status == "active",
                        AccountConnectionLink.is_primary_feed.is_(True),
                    )
                    .values(last_synced_at=now)
                )
            landed_account_ids = await _accounts_of(session, new_tx_ids)
            connection.settings = _with_bumped_sync_revision(connection.settings)
            if workspace_id not in await hold_active(session, [workspace_id]):
                raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
            if partial_failure is not None:
                # Told now, as a regular sync does: a full sync could clear
                # the warning before the hourly evaluation sees it.
                await notification_service.connection_changed(session, connection)
            await session.commit()
        # The connection's first sync: the detection runs in full (ADR 0077).
        if landed_account_ids:
            recurring_detection_service.queue_detection(
                workspace_id, landed_account_ids, "first_sync"
            )
    except WorkspaceSuspendedError:
        await session.rollback()
        raise
    except Exception as exc:
        # The first import is one unit: undo whatever it half-imported, keep
        # the connection and its accounts, and leave it errored so the retry
        # the accounts page offers syncs the stored credentials.
        await session.rollback()
        await _mark_initial_import_failed(session, connection_id, exc)
        return await get_connection(session, connection_id, workspace_id) or connection

    return await get_connection(session, connection_id, workspace_id) or connection


async def _claim_first_import(
    session: AsyncSession, connection_id: uuid.UUID
) -> bool:
    """Lock a new connection's row and say whether its first import is due.

    ``sync_connection`` takes the same row lock, so the two never import at
    once. The row is re-read (``populate_existing``) because a sync that ran
    in another session left this session's copy stale. False when that sync
    already imported the history, or the connection is gone or disconnected.
    """
    current = await session.scalar(
        select(BankConnection)
        .where(BankConnection.id == connection_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (
        current is not None
        and current.status != DISCONNECTED_STATUS
        and current.last_sync_at is None
    )


def _feed_came_whole(provider: BankProvider, account_external_id: str) -> bool:
    """The provider returned this account's transactions to the end.

    A feed the provider marked incomplete, whose pages stopped before
    the last, or whose payload window did not cover the requested ``since``
    boundary can be missing any row, a card payment or failover history included."""
    for flagged in (
        "incomplete_account_ids",
        "truncated_account_ids",
        "under_covered_account_ids",
    ):
        ids = getattr(provider, flagged, None)
        if isinstance(ids, set) and account_external_id in ids:
            return False
    return True


async def _set_aside_card_mirrors(
    session: AsyncSession,
    connection: BankConnection,
    new_tx_ids: list[uuid.UUID],
    complete_account_ids: set[uuid.UUID],
) -> None:
    """Ignore card purchases the connection also reports on their account,
    then reconcile those cards' opening balance, which no longer counts
    them (issue #1460). Only accounts whose transaction feed this sync
    read whole are compared."""
    touched = await ignore_mirrored_card_charges(
        session, connection, new_tx_ids, complete_account_ids
    )
    if not touched:
        return
    await session.flush()
    cards = await session.execute(select(Account).where(Account.id.in_(touched)))
    for card in cards.scalars():
        await sync_opening_balance_for_connected_account(session, card)


async def _run_first_import(
    session: AsyncSession,
    *,
    connection: BankConnection,
    accounts: list[tuple[Account, AccountData]],
    provider: BankProvider,
    credentials: dict,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_currency: str,
    use_provider_cats: bool,
    holdings: Optional[list[HoldingData]],
    failover_account_ids: Optional[set[uuid.UUID]] = None,
) -> tuple[set[uuid.UUID], list[uuid.UUID]]:
    """Read the first history of a newly authorized connection.

    Runs inside the OAuth callback's request on purpose: the provider treats
    these reads as user-present, which is what its PSU headers and the wider
    allowance depend on (issue #1400). The caller has already persisted the
    connection and its accounts, so a failure here costs the import, never
    the authorization.

    Returns ``(complete_account_ids, new_tx_ids)``: the set of account IDs whose
    initial transaction feed completed without being marked incomplete or
    truncated by the provider, and the IDs of the transactions written.
    """
    payee_source = (connection.settings or {}).get("payee_source", "auto")
    new_tx_ids: list[uuid.UUID] = []
    to_share: list[Transaction] = []
    known_linked_card_numbers: dict[uuid.UUID, set[str]] = {}
    unpublished_zero_cards: dict[uuid.UUID, Account] = {}
    for account, acc_data in accounts:
        bills_by_external_id = await _sync_credit_card_bills(
            session, user_id, account, provider, credentials
        )

        # Fetch initial transactions (since=None fetches all available history)
        transactions_data = _for_account(
            provider,
            account,
            await provider.get_transactions(credentials, acc_data.external_id, None),
            holder=acc_data.holder,
        )
        fetched_since_map = getattr(provider, "fetched_since_by_account", None)
        eb_fetch_since = (
            fetched_since_map.get(acc_data.external_id)
            if isinstance(fetched_since_map, dict)
            else None
        )
        incoming_external_ids = {txn.external_id for txn in transactions_data}
        live_ids = set(incoming_external_ids)
        cancelled = getattr(provider, "cancelled_transaction_ids", None)
        if isinstance(cancelled, dict):
            live_ids |= cancelled.get(acc_data.external_id, set())
        incomplete = getattr(provider, "incomplete_account_ids", None)
        truncated = getattr(provider, "truncated_account_ids", None)
        under_covered = getattr(provider, "under_covered_account_ids", None)
        is_under_covered = (
            isinstance(under_covered, set) and acc_data.external_id in under_covered
        )
        partial_feed = (
            (isinstance(incomplete, set) and acc_data.external_id in incomplete)
            or (isinstance(truncated, set) and acc_data.external_id in truncated)
            or is_under_covered
        )
        hold_live_ids = (
            live_ids
            if (connection.provider == "enable_banking" and not partial_feed)
            else None
        )
        account_failover_dedup = bool(
            failover_account_ids and account.id in failover_account_ids
        )
        allow_untagged_feed = not (
            account_failover_dedup and connection.provider != "enable_banking"
        )
        acct_currency = acc_data.currency or user_currency
        seen_external_ids: set[str] = set()
        claimed_booked_ids: set[uuid.UUID] = set()
        booked_rekey_cache = _BookedRekeyCache()
        matched_incoming_external_ids: set[str] = set()
        if incoming_external_ids:
            matched_incoming_external_ids = {
                ext_id
                for ext_id, src_conn_id in (
                    await session.execute(
                        select(Transaction.external_id, Transaction.source_connection_id).where(
                            Transaction.account_id == account.id,
                            Transaction.external_id.in_(incoming_external_ids),
                        )
                    )
                ).all()
                if ext_id is not None
                and _source_conn_matches_feed(
                    src_conn_id, connection.id, allow_untagged=allow_untagged_feed
                )
            }
        for txn_data in _order_sync_batch(
            transactions_data, connection.provider, account_failover_dedup
        ):
            # Providers should return each external transaction once, but an
            # upstream pagination bug can repeat a page.
            if txn_data.external_id in seen_external_ids:
                continue
            seen_external_ids.add(txn_data.external_id)

            await _remember_linked_card(
                session, account, txn_data.card_masked_number, known_linked_card_numbers
            )

            # Pass 1: exact external_id match within the SAME feed. Rows from
            # another feed that reuse the same external_id continue through
            # Pass 3 cross-feed reconciliation rather than colliding here.
            existing = await session.execute(
                select(Transaction)
                .where(
                    Transaction.account_id == account.id,
                    Transaction.external_id == txn_data.external_id,
                )
                .order_by(Transaction.created_at)
            )
            existing_tx = next(
                (
                    row
                    for row in existing.scalars()
                    if _tx_matches_feed(
                        row, connection.id, allow_untagged=allow_untagged_feed
                    )
                ),
                None,
            )
            if existing_tx is not None:
                if existing_tx.source_connection_id is None:
                    existing_tx.source_connection_id = connection.id
                matched_incoming_external_ids.add(txn_data.external_id)
                booked_rekey_cache.invalidate(
                    item_ext_id=txn_data.external_id, cand_id=existing_tx.id
                )
                if existing_tx.is_ignored:
                    continue
                if existing_tx.status == "pending" and txn_data.status == "posted":
                    manual_description = await read_description_is_manual(
                        session, existing_tx
                    )
                else:
                    manual_description = description_is_manual(existing_tx)
                payee_was_empty = existing_tx.payee_id is None
                linked_payee_id = await _refresh_provider_values(
                    session,
                    provider,
                    existing_tx,
                    txn_data,
                    payee_source=payee_source,
                    account_currency=acc_data.currency or user_currency,
                    user_currency=user_currency,
                )
                _merge_sync_metadata(existing_tx, txn_data)
                if existing_tx.status == "pending" and txn_data.status == "posted":
                    existing_tx.status = "posted"
                    if (
                        connection.provider == "enable_banking"
                        and existing_tx.date != txn_data.date
                    ):
                        _mark_settled_hold_date(existing_tx)
                    await apply_rules_to_settled_transaction(
                        session,
                        user_id,
                        existing_tx,
                        manual_description=manual_description,
                        synced_payee_id=(
                            linked_payee_id if payee_was_empty else None
                        ),
                    )
                _relink_bill(existing_tx, txn_data, account, bills_by_external_id)
                continue

            # Pass 2: fuzzy match against manual transactions on existing accounts.
            fuzzy_match = await _fuzzy_match_manual(session, account.id, txn_data)
            if fuzzy_match:
                matched_incoming_external_ids.add(txn_data.external_id)
                booked_rekey_cache.invalidate(
                    item_ext_id=txn_data.external_id, cand_id=fuzzy_match.id
                )
                if fuzzy_match.is_ignored:
                    continue
                claimed_booked_ids.add(fuzzy_match.id)
                _merge_sync_metadata(fuzzy_match, txn_data)
                fuzzy_match.source = "sync"
                fuzzy_match.source_connection_id = connection.id
                fuzzy_match.is_paid = True
                _mark_adopted_manual(fuzzy_match)
                continue

            # An under-covered feed shows only some of the equal purchases, so
            # any match, by timestamp too, could bind the wrong one. Wait for
            # the full read.
            if (
                account_failover_dedup
                and connection.provider != "enable_banking"
                and is_under_covered
                and await _should_defer_under_covered_failover_booked(
                    session,
                    account.id,
                    txn_data,
                    incoming_external_ids,
                    provider=connection.provider,
                    default_currency=acct_currency,
                    source_connection_id=connection.id,
                    allow_untagged=allow_untagged_feed,
                )
            ):
                continue

            # Pass 3: Pending↔posted twin (and the credit-card installment variant).
            # When the same logical operation comes back under a new external
            # id with a different status, fingerprint match prevents the
            # second copy from landing.
            synced_dup = await _find_synced_duplicate(
                session,
                account.id,
                txn_data,
                incoming_external_ids,
                live_external_ids=hold_live_ids,
                incoming_batch=transactions_data,
                eb_payload_dates=connection.provider == "enable_banking",
                fetch_since=eb_fetch_since,
                provider=connection.provider,
                allow_booked_dedup=account_failover_dedup and not is_under_covered,
                claimed_booked_ids=claimed_booked_ids,
                matched_incoming_external_ids=matched_incoming_external_ids,
                default_currency=acct_currency,
                source_connection_id=connection.id,
                allow_untagged=allow_untagged_feed,
                booked_rekey_cache=booked_rekey_cache,
            )
            if synced_dup:
                matched_incoming_external_ids.add(txn_data.external_id)
                if not _is_stale_pending_twin(synced_dup, txn_data):
                    claimed_booked_ids.add(synced_dup.id)
                settles = synced_dup.status == "pending" and txn_data.status == "posted"
                if settles:
                    manual_description = await read_description_is_manual(
                        session, synced_dup
                    )
                if synced_dup.original_description is None:
                    synced_dup.original_description = txn_data.description
                if txn_data.card_masked_number is not None and not (
                    synced_dup.card_masked_number is not None
                    and synced_dup.status == "posted" and txn_data.status == "pending"
                ):
                    synced_dup.card_masked_number = txn_data.card_masked_number
                if settles:
                    synced_dup.status = "posted"
                    synced_dup.source_connection_id = connection.id
                    linked_payee_id = await _refresh_twin_payee(session, synced_dup, txn_data)
                    _merge_sync_metadata(
                        synced_dup,
                        txn_data,
                        replace_external_id=synced_dup.source == "sync",
                    )
                    if (
                        connection.provider == "enable_banking"
                        and synced_dup.date != txn_data.date
                    ):
                        _mark_settled_hold_date(synced_dup)
                    await _refresh_account_charge(
                        session, synced_dup, txn_data,
                        account_currency=account.currency, user_currency=user_currency,
                    )
                    await apply_rules_to_settled_transaction(
                        session, user_id, synced_dup, manual_description=manual_description,
                        synced_payee_id=linked_payee_id,
                    )
                    if (
                        txn_data.bill_external_id
                        and synced_dup.effective_bill_date is None
                    ):
                        bill = bills_by_external_id.get(txn_data.bill_external_id)
                        if bill is not None and synced_dup.bill_id != bill.id:
                            synced_dup.bill_id = bill.id
                            apply_effective_date(
                                synced_dup, account, bill_due_date=bill.due_date
                            )
                    await _follow_posted_recurring(session, synced_dup, txn_data)
                elif (
                    synced_dup.external_id != txn_data.external_id
                    or synced_dup.source_connection_id != connection.id
                ):
                    old_raw = (
                        synced_dup.raw_data
                        if isinstance(synced_dup.raw_data, dict)
                        else {}
                    )
                    old_date = synced_dup.date
                    await _refresh_twin_payee(session, synced_dup, txn_data)
                    takes_key = _takes_twin_key(synced_dup, txn_data)
                    _merge_sync_metadata(
                        synced_dup,
                        txn_data,
                        replace_external_id=takes_key,
                    )
                    if takes_key:
                        synced_dup.source_connection_id = connection.id
                    await _refresh_eb_rekeyed_booked_date(
                        session,
                        connection.provider,
                        account,
                        synced_dup,
                        txn_data,
                        old_raw=old_raw,
                        old_date=old_date,
                        takes_key=takes_key,
                        bills_by_external_id=bills_by_external_id,
                        account_currency=acct_currency,
                        user_currency=user_currency,
                    )
                continue

            if (
                account_failover_dedup
                and (
                    (
                        connection.provider == "enable_banking"
                        and partial_feed
                        and await _should_defer_partial_eb_failover_booked(
                            session,
                            account.id,
                            txn_data,
                            incoming_external_ids,
                            default_currency=acct_currency,
                        )
                    )
                )
            ):
                continue

            installment_source = await _find_installment_source(
                session, account.id, txn_data
            )
            category_id = installment_source.category_id if installment_source else None
            # The previous parcel was split: this one starts with the same parts.
            split_source = (
                installment_source
                if installment_source is not None and installment_source.has_category_lines
                else None
            )
            recurring_link_for_split = None
            if category_id is None:
                category_id = await _match_pluggy_category(
                    session,
                    workspace_id,
                    txn_data.pluggy_category,
                    enabled=use_provider_cats,
                )
            # Resolve payee entity from raw payee text
            payee_id = None
            if txn_data.payee:
                payee_entity = await get_or_create_payee(
                    session,
                    user_id,
                    txn_data.payee,
                    workspace_id=workspace_id,
                    tax_id_kind=txn_data.payee_tax_id_kind,
                    tax_id_value=txn_data.payee_tax_id_value,
                )
                payee_id = payee_entity.id

            bill = (
                bills_by_external_id.get(txn_data.bill_external_id)
                if txn_data.bill_external_id
                else None
            )
            transaction = Transaction(
                user_id=user_id,
                workspace_id=workspace_id,
                account_id=account.id,
                external_id=txn_data.external_id,
                source_connection_id=connection.id,
                description=txn_data.description,
                original_description=txn_data.description,
                amount=txn_data.amount,
                currency=txn_data.currency or acc_data.currency or user_currency,
                date=txn_data.date,
                type=txn_data.type,
                source="sync",
                # A charge the bank brings in is new to the person until they
                # look at it (issue #636).
                is_read=False,
                status=txn_data.status,
                payee=txn_data.payee,
                payee_id=payee_id,
                notes=txn_data.notes,
                raw_data=txn_data.raw_data,
                category_id=None,
                installment_number=txn_data.installment_number,
                total_installments=txn_data.total_installments,
                installment_total_amount=txn_data.installment_total_amount,
                installment_purchase_date=txn_data.installment_purchase_date,
                bill_id=bill.id if bill else None,
                card_masked_number=txn_data.card_masked_number,
                card_credit_kind=txn_data.card_credit_kind,
            )
            apply_effective_date(
                transaction, account, bill_due_date=bill.due_date if bill else None
            )
            if split_source is not None:
                category_line_service.copy_lines_to(transaction, split_source.category_lines)
            session.add(transaction)
            await session.flush()
            new_tx_ids.append(transaction.id)
            await apply_rules_to_transaction(
                session, user_id, transaction,
                skip_category_rules=split_source is not None,
            )
            if recurring_link_for_split is not None:
                # A split bill hands its parts to the charge it claims.
                await category_line_service.apply_template_split(
                    session, transaction, recurring_link_for_split
                )
            if transaction.category_id is None and not transaction.has_category_lines:
                transaction.category_id = category_id
            _record_sync_category(transaction)
            to_share.append(transaction)

            acct_currency = acc_data.currency or user_currency
            await _stamp_synced_primary_amount(
                session,
                user_id,
                transaction,
                _bank_converted_amount(txn_data, acct_currency, user_currency),
                txn_data.amount_in_account_currency,
            )

        # After importing the initial batch, reconcile the opening balance so
        # that SUM(all transactions) matches the provider-reported balance. Any
        # history that falls outside the provider's lookback window gets
        # absorbed into this synthetic transaction.
        await _drop_finance_charges_with_twins(session, account)
        if _has_unpublished_zero_card_balance(connection.provider, account, acc_data):
            account.balance = await _derive_unpublished_credit_card_balance(
                session, account
            )
            unpublished_zero_cards[account.id] = account
        await sync_opening_balance_for_connected_account(session, account)

    complete_account_ids = {
        account.id
        for account, acc_data in accounts
        if _feed_came_whole(provider, acc_data.external_id)
    }
    await _set_aside_card_mirrors(
        session,
        connection,
        new_tx_ids,
        complete_account_ids,
    )
    await recurring_match_service.run_deferred_following(session)

    # Detect transfer pairs among newly synced transactions
    await detect_transfer_pairs(session, workspace_id, candidate_ids=new_tx_ids)
    # Shared only now, so a row the step above paired as a transfer is not.
    await settle_rows_by_rule(session, to_share)
    # A card credit the bank calls a refund goes back to the purchase it
    # returns, after transfers have taken the rows that are transfers.
    await link_card_refunds(session, workspace_id, new_tx_ids)

    # Re-evaluate unpublished zero-balance cards now that card mirrors are
    # ignored and checking↔card payments carry transfer_pair_id (issue #1254).
    for card in unpublished_zero_cards.values():
        derived = await _derive_unpublished_credit_card_balance(session, card)
        if derived != card.balance:
            card.balance = derived
            await sync_opening_balance_for_connected_account(session, card)

    # And settle what this money was promised against, once the rows exist.
    if new_tx_ids:
        landed = list(
            (
                await session.execute(
                    select(Transaction).where(Transaction.id.in_(new_tx_ids))
                )
            )
            .scalars()
            .all()
        )
        await reconciliation_service.match_incoming(session, workspace_id, landed)

    # Investment holdings live on /investments, a separate endpoint from
    # /accounts. Fetched before the accounts were created and stored here
    # once they exist, so holdings are available on the Assets page
    # immediately after the widget closes.
    if holdings is not None:
        await _sync_holdings(
            session, user_id, connection, credentials, holdings
        )
    return complete_account_ids, new_tx_ids


async def _accounts_of(
    session: AsyncSession, transaction_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The accounts these new transactions landed on (ones since removed drop out)."""
    if not transaction_ids:
        return set()
    rows = await session.scalars(
        select(Transaction.account_id).where(Transaction.id.in_(transaction_ids)).distinct()
    )
    return {account_id for account_id in rows.all() if account_id is not None}


def _normalized_account_name(name: str | None) -> str:
    """Normalize provider account names for fallback matching.

    Some SimpleFIN bridges re-key account ids, but the display name / masked
    suffix stays stable (e.g. "High Yield Savings Account (9402)").
    """
    return " ".join((name or "").casefold().split())



async def _rebind_account(
    session: AsyncSession,
    connection: BankConnection,
    account: Account,
    new_external_id: str,
    *,
    adopt_from_connection_id: Optional[uuid.UUID] = None,
) -> None:
    """Point `account` at the provider's new id for it.

    An Enable Banking entry without a reference is keyed by a fingerprint of
    the account uid (#2193). Move the held rows to the id the new uid gives
    them, or the first sync after the reauthorisation or EB-to-EB takeover
    inserts each one again and the categories and notes on the held rows are
    left on the duplicates' twins. A row whose new id another held row already
    carries keeps its id.
    """
    old_uid = account.external_id
    account.external_id = new_external_id
    await _rekey_reserve_assets(session, connection, old_uid, new_external_id)
    if connection.provider != "enable_banking" or not old_uid:
        return
    if old_uid == new_external_id and adopt_from_connection_id is None:
        return
    held = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.external_id.is_not(None),
        )
    )).scalars().all()
    taken = {tx.external_id for tx in held}
    for tx in held:
        rekeyed = False
        if old_uid != new_external_id:
            new_id = rekeyed_txn_id(old_uid, new_external_id, tx.external_id, tx.raw_data)
            if new_id is not None and new_id not in taken:
                taken.add(new_id)
                tx.external_id = new_id
                tx.source_connection_id = connection.id
                rekeyed = True
        if (
            not rekeyed
            and adopt_from_connection_id is not None
            and (
                tx.source_connection_id is None
                or tx.source_connection_id == adopt_from_connection_id
            )
            and isinstance(tx.raw_data, dict)
            and tx.raw_data.get("entry_reference")
        ):
            tx.source_connection_id = connection.id

async def _find_existing_connected_account(
    session: AsyncSession,
    connection: BankConnection,
    acc_data: AccountData,
    institution: Optional[Institution],
    incoming_external_ids: set[str],
    incoming_institution_external_ids: frozenset[str] = frozenset(),
    *,
    rebind_existing: bool = True,
) -> Optional[Account]:
    """Find an existing account for incoming provider account data.

    Primary identity is provider external_id. For SimpleFIN only, fall back to
    stable account name + currency because some bridges emit fresh UUID-like
    account ids on each pull; when that happens, blindly keying by id creates a
    new app account on every sync.
    """
    result = await session.execute(
        select(Account).where(
            Account.connection_id == connection.id,
            Account.external_id == acc_data.external_id,
        )
    )
    account = result.scalar_one_or_none()
    if account is not None:
        return account

    if acc_data.account_fingerprint or acc_data.fallback_account_fingerprints:
        fp_rows = (
            await session.execute(
                select(Account)
                .where(
                    Account.connection_id == connection.id,
                    Account.currency == acc_data.currency,
                    Account.type == acc_data.type,
                    Account.account_fingerprint.is_not(None),
                )
                .options(selectinload(Account.institution))
            )
        ).scalars().all()
        fp_rows = [
            row
            for row in fp_rows
            if row.external_id not in incoming_external_ids
            and fingerprints_match(
                row.account_fingerprint,
                acc_data.account_fingerprint,
                fallback_fps=_effective_fallbacks_for_candidate(
                    row, acc_data, require_matching_institution=False
                ),
            )
        ]
        picked_fp = _disambiguate_account_candidates(fp_rows, acc_data)
        if picked_fp is not None:
            if rebind_existing:
                await _rebind_account(session, connection, picked_fp, acc_data.external_id)
            return picked_fp

    # The provider re-keyed this account. Enable Banking issues a `uid` scoped to
    # one session, so reauthorising changes it while `stable_external_id` (the
    # identification_hash) survives. Rebind the existing row, keeping its
    # transactions, rules and name overrides, instead of inserting a duplicate.
    # EB does not guarantee the hash is unique, so require exactly one unclaimed
    # candidate: a row another incoming account already took in this run carries
    # an external_id that is in the batch, and adopting it a second time would
    # put both transaction feeds on one account.id.
    if acc_data.stable_external_id:
        stable_rows = (await session.execute(
            select(Account).where(
                Account.connection_id == connection.id,
                Account.stable_external_id == acc_data.stable_external_id,
            )
        )).scalars().all()
        stable_rows = [
            row for row in stable_rows if row.external_id not in incoming_external_ids
        ]
        if len(stable_rows) > 1:
            return None
        if len(stable_rows) == 1:
            if rebind_existing:
                await _rebind_account(session, connection, stable_rows[0], acc_data.external_id)
            return stable_rows[0]

    # Last resort for rows that predate `stable_external_id` (added by migration
    # 097, and only ever backfilled by a *successful* sync, which a user whose
    # bank was failing never had). The masked identifier is the closest thing to
    # an account number we keep. Two guards, both fail-closed: a single candidate
    # (a shared last-4 must never merge two accounts), and candidates limited to
    # rows with no stable id: a row that is already identified is a different
    # account, so adopting it would overwrite its identity and mix histories.
    if connection.provider == "enable_banking" and acc_data.masked_number:
        masked_rows = (await session.execute(
            select(Account).where(
                Account.connection_id == connection.id,
                Account.masked_number == acc_data.masked_number,
                Account.currency == acc_data.currency,
                Account.stable_external_id.is_(None),
            )
        )).scalars().all()
        masked_rows = [
            row for row in masked_rows if row.external_id not in incoming_external_ids
        ]
        if len(masked_rows) == 1:
            if rebind_existing:
                await _rebind_account(session, connection, masked_rows[0], acc_data.external_id)
            return masked_rows[0]

    if connection.provider != "simplefin":
        return None

    normalized_name = _normalized_account_name(acc_data.name)
    if not normalized_name:
        return None

    candidates_result = await session.execute(
        select(Account).where(
            Account.connection_id == connection.id,
            Account.currency == acc_data.currency,
        )
    )
    candidates = [
        candidate
        for candidate in candidates_result.scalars().all()
        if candidate.external_id not in incoming_external_ids
        and _normalized_account_name(candidate.name) == normalized_name
    ]
    if institution is not None:
        matched_institution = [
            candidate for candidate in candidates
            if candidate.institution_id == institution.id
        ]
        if not matched_institution and candidates:
            # Re-linking a bank in SimpleFIN Bridge can send it under a new
            # conn_id, so _resolve_institution just minted a fresh row while
            # the account still points at the old, same-named one.
            #
            # Only a conn_id this pull no longer carries can have been
            # re-linked. A bank still listed under its own conn_id was not,
            # so a same-named one arriving beside it is a second login at
            # that bank (SimpleFIN has no account number to tell them apart,
            # and two logins at one bank share its name). Adopting its
            # account would point the user's existing row, display name and
            # history at the other login's feed.
            same_name_ids = set((await session.execute(
                select(Institution.id).where(
                    Institution.connection_id == connection.id,
                    Institution.name == institution.name,
                    Institution.external_id.not_in(incoming_institution_external_ids),
                )
            )).scalars().all())
            matched_institution = [
                candidate for candidate in candidates
                if candidate.institution_id in same_name_ids
            ]
        if matched_institution:
            candidates = matched_institution
        else:
            candidates = [
                candidate for candidate in candidates
                if candidate.institution_id is None
            ]
    else:
        candidates = [
            candidate for candidate in candidates
            if candidate.institution_id is None
        ]
    if len(candidates) != 1:
        return None

    account = candidates[0]
    if rebind_existing:
        old_external_id = account.external_id
        account.external_id = acc_data.external_id
        await _rekey_reserve_assets(
            session, connection, old_external_id, acc_data.external_id
        )
    return account


async def _resolve_sync_account(
    session: AsyncSession,
    connection: BankConnection,
    acc_data: AccountData,
    institution: Optional[Institution],
    incoming_external_ids: set[str],
    incoming_institution_external_ids: frozenset[str],
    claimed_account_ids: set[uuid.UUID],
    *,
    rebind_existing: bool = True,
) -> tuple[
    Optional[Account],
    Optional[AccountConnectionLink],
    Literal["primary", "secondary", "pending", "new"],
]:
    """Resolve an incoming synced account across own links, legacy rows, and joint matches."""
    conn_links = (
        await session.execute(
            select(AccountConnectionLink)
            .where(AccountConnectionLink.connection_id == connection.id)
            .options(
                selectinload(AccountConnectionLink.account).selectinload(
                    Account.institution
                )
            )
        )
    ).scalars().all()

    rejected_account_ids = {
        link.account_id for link in conn_links if link.status == "rejected"
    }
    non_rejected_links = [
        link for link in conn_links if link.status != "rejected"
    ]

    for link in non_rejected_links:
        if link.external_id == acc_data.external_id:
            if link.status == "pending":
                return link.account, link, "pending"
            return (
                link.account,
                link,
                "primary" if link.is_primary_feed else "secondary",
            )

    unclaimed_links = [
        link
        for link in non_rejected_links
        if link.external_id not in incoming_external_ids
        and link.account is not None
        and link.account_id not in claimed_account_ids
    ]
    if acc_data.account_fingerprint or acc_data.fallback_account_fingerprints:
        fp_links = [
            link
            for link in unclaimed_links
            if link.account is not None
            and link.account.currency == acc_data.currency
            and link.account.type == acc_data.type
            and fingerprints_match(
                link.account_fingerprint,
                acc_data.account_fingerprint,
                fallback_fps=_effective_fallbacks_for_candidate(
                    link.account, acc_data, require_matching_institution=False
                ),
            )
        ]
        picked_acc = _disambiguate_account_candidates(
            [link.account for link in fp_links if link.account is not None], acc_data
        )
        if picked_acc is not None:
            matched_link = next(link for link in fp_links if link.account_id == picked_acc.id)
            eff_fallbacks = _effective_fallbacks_for_candidate(
                picked_acc, acc_data, require_matching_institution=False
            )
            if rebind_existing:
                matched_link.external_id = acc_data.external_id
                if acc_data.account_fingerprint is not None:
                    matched_link.account_fingerprint = prefer_fingerprint(
                        matched_link.account_fingerprint,
                        acc_data.account_fingerprint,
                        fallback_fps=eff_fallbacks,
                    )
            if matched_link.status == "pending":
                return picked_acc, matched_link, "pending"
            if rebind_existing:
                if matched_link.is_primary_feed:
                    await _rebind_account(
                        session, connection, picked_acc, acc_data.external_id
                    )
                    if acc_data.account_fingerprint is not None:
                        picked_acc.account_fingerprint = prefer_fingerprint(
                            picked_acc.account_fingerprint,
                            acc_data.account_fingerprint,
                            fallback_fps=eff_fallbacks,
                        )
                else:
                    await _maybe_copy_secondary_fingerprint(
                        session,
                        picked_acc,
                        connection,
                        acc_data,
                        require_matching_institution=False,
                    )
            return (
                picked_acc,
                matched_link,
                "primary" if matched_link.is_primary_feed else "secondary",
            )

    if acc_data.stable_external_id:
        stable_links = [
            link
            for link in unclaimed_links
            if link.stable_external_id == acc_data.stable_external_id
        ]
        if len(stable_links) > 1:
            return None, None, "new"
        if len(stable_links) == 1:
            matched_link = stable_links[0]
            picked_acc = matched_link.account
            if picked_acc is not None:
                if rebind_existing:
                    matched_link.external_id = acc_data.external_id
                if matched_link.status == "pending":
                    return picked_acc, matched_link, "pending"
                if rebind_existing and matched_link.is_primary_feed:
                    await _rebind_account(
                        session, connection, picked_acc, acc_data.external_id
                    )
                return (
                    picked_acc,
                    matched_link,
                    "primary" if matched_link.is_primary_feed else "secondary",
                )

    existing = await _find_existing_connected_account(
        session,
        connection,
        acc_data,
        institution,
        incoming_external_ids,
        incoming_institution_external_ids,
        rebind_existing=rebind_existing,
    )
    if existing is not None and existing.id not in claimed_account_ids:
        existing_link = next(
            (link for link in non_rejected_links if link.account_id == existing.id),
            None,
        )
        if existing_link is not None:
            if rebind_existing:
                existing_link.external_id = acc_data.external_id
                if acc_data.stable_external_id is not None:
                    existing_link.stable_external_id = acc_data.stable_external_id
                if acc_data.account_fingerprint is not None:
                    existing_link.account_fingerprint = prefer_fingerprint(
                        existing_link.account_fingerprint,
                        acc_data.account_fingerprint,
                        fallback_fps=acc_data.fallback_account_fingerprints,
                    )
            return (
                existing,
                existing_link,
                "pending"
                if existing_link.status == "pending"
                else ("primary" if existing_link.is_primary_feed else "secondary"),
            )
        link = await _ensure_account_link(
            session,
            connection.workspace_id,
            existing.id,
            connection.id,
            acc_data,
            is_primary_feed=True,
            status="active",
            last_synced_at=connection.last_sync_at,
        )
        return existing, link, "primary"

    cross_match = await _find_cross_connection_match(
        session, connection, acc_data, rejected_account_ids, claimed_account_ids
    )
    if cross_match is not None:
        matched_account, link_status = cross_match
        if rebind_existing and link_status == "active":
            await _maybe_copy_secondary_fingerprint(
                session,
                matched_account,
                connection,
                acc_data,
                require_matching_institution=True,
            )
        link = await _ensure_account_link(
            session,
            connection.workspace_id,
            matched_account.id,
            connection.id,
            acc_data,
            is_primary_feed=False,
            status=link_status,
        )
        return (
            matched_account,
            link,
            "pending" if link_status == "pending" else "secondary",
        )

    # Disambiguated fallback over remaining unclaimed links that lack both
    # account_fingerprint and stable_external_id (e.g. migration-148 backfill or
    # SimpleFIN secondary links) so a rotated external_id re-binds instead of
    # creating a duplicate account.
    fallback_candidates = [
        link
        for link in unclaimed_links
        if link.account is not None
        and link.account_fingerprint is None
        and link.stable_external_id is None
        and link.account.currency == acc_data.currency
        and link.account.type == acc_data.type
        and not fingerprints_conflict(
            link.account.account_fingerprint,
            acc_data.account_fingerprint,
            fallback_fps=acc_data.fallback_account_fingerprints,
        )
        and not (
            acc_data.stable_external_id
            and link.account.stable_external_id
            and link.account.stable_external_id != acc_data.stable_external_id
        )
    ]
    # Apply the same multi-institution guard as `_find_existing_connected_account`
    # to primary links so a same-named account from another institution cannot
    # rebind an account whose original institution is still in the payload.
    primary_fallbacks = [link for link in fallback_candidates if link.is_primary_feed]
    secondary_fallbacks = [link for link in fallback_candidates if not link.is_primary_feed]
    if primary_fallbacks:
        if institution is not None:
            matched_inst_primary = [
                link
                for link in primary_fallbacks
                if link.account is not None and link.account.institution_id == institution.id
            ]
            if not matched_inst_primary:
                same_name_ids = set(
                    (
                        await session.execute(
                            select(Institution.id).where(
                                Institution.connection_id == connection.id,
                                Institution.name == institution.name,
                                Institution.external_id.not_in(
                                    incoming_institution_external_ids
                                ),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                matched_inst_primary = [
                    link
                    for link in primary_fallbacks
                    if link.account is not None
                    and link.account.institution_id in same_name_ids
                ]
            if matched_inst_primary:
                primary_fallbacks = matched_inst_primary
            else:
                primary_fallbacks = [
                    link
                    for link in primary_fallbacks
                    if link.account is not None and link.account.institution_id is None
                ]
        else:
            primary_fallbacks = [
                link
                for link in primary_fallbacks
                if link.account is not None and link.account.institution_id is None
            ]
    fallback_links = [*primary_fallbacks, *secondary_fallbacks]
    if fallback_links:
        matched_fallback_acc: Optional[Account] = None
        if acc_data.masked_number:
            masked_links = [
                link
                for link in fallback_links
                if link.account is not None
                and link.account.masked_number == acc_data.masked_number
            ]
            matched_fallback_acc = _disambiguate_account_candidates(
                [link.account for link in masked_links if link.account is not None],
                acc_data,
            )
        if matched_fallback_acc is None and connection.provider == "simplefin":
            norm_name = _normalized_account_name(acc_data.name)
            if norm_name:
                name_links = [
                    link
                    for link in fallback_links
                    if link.account is not None
                    and _normalized_account_name(link.account.name) == norm_name
                    and not (
                        acc_data.masked_number
                        and link.account.masked_number
                        and link.account.masked_number != acc_data.masked_number
                    )
                ]
                if len(name_links) == 1:
                    matched_fallback_acc = name_links[0].account
        if matched_fallback_acc is not None:
            matched_link = next(
                link for link in fallback_links if link.account_id == matched_fallback_acc.id
            )
            if rebind_existing:
                matched_link.external_id = acc_data.external_id
                if acc_data.stable_external_id is not None:
                    matched_link.stable_external_id = acc_data.stable_external_id
                if acc_data.account_fingerprint is not None:
                    matched_link.account_fingerprint = acc_data.account_fingerprint
            if matched_link.status == "pending":
                return matched_fallback_acc, matched_link, "pending"
            if rebind_existing and matched_link.is_primary_feed:
                await _rebind_account(
                    session, connection, matched_fallback_acc, acc_data.external_id
                )
            return (
                matched_fallback_acc,
                matched_link,
                "primary" if matched_link.is_primary_feed else "secondary",
            )

    return None, None, "new"


async def _maybe_promote_secondary_link(
    session: AsyncSession,
    account: Account,
    link: AccountConnectionLink,
    connection: BankConnection,
    acc_data: AccountData,
    user_id: uuid.UUID,
    *,
    institution: Optional[Institution] = None,
) -> bool:
    """Promote a secondary joint-account link when the primary feed is unhealthy."""
    if account.is_closed:
        return False
    locked_account = await session.scalar(
        select(Account)
        .where(Account.id == account.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_account is None or locked_account.is_closed:
        return False
    healthy_primary = await _has_healthy_primary_connection(
        session, locked_account.id, connection.id
    )
    if healthy_primary:
        return False
    old_primary_conn = (
        await session.get(BankConnection, locked_account.connection_id)
        if locked_account.connection_id is not None
        else None
    )
    if old_primary_conn is not None:
        await _rekey_reserve_assets(
            session,
            connection,
            locked_account.external_id,
            acc_data.external_id,
            from_connection=old_primary_conn,
            account_id=locked_account.id,
        )
    await session.execute(
        update(AccountConnectionLink)
        .where(
            AccountConnectionLink.account_id == locked_account.id,
            AccountConnectionLink.id != link.id,
            AccountConnectionLink.is_primary_feed.is_(True),
        )
        .values(is_primary_feed=False)
    )
    await session.flush()
    link.is_primary_feed = True
    # Reset the promoted feed's checkpoint on every takeover so a feed that
    # imported earlier before becoming secondary still pulls full history until
    # a complete import succeeds.
    link.last_synced_at = None
    if (
        connection.provider == "enable_banking"
        and old_primary_conn is not None
        and old_primary_conn.provider == "enable_banking"
    ):
        await _rebind_account(
            session,
            connection,
            locked_account,
            acc_data.external_id,
            adopt_from_connection_id=old_primary_conn.id,
        )
    else:
        locked_account.external_id = acc_data.external_id
    locked_account.connection_id = connection.id
    locked_account.user_id = user_id
    locked_account.institution_id = institution.id if institution is not None else None
    if locked_account.display_name is None and institution is not None:
        locked_account.display_name = institution.name
    if link.stable_external_id is not None:
        locked_account.stable_external_id = link.stable_external_id
    if old_primary_conn is not None and old_primary_conn.provider == connection.provider:
        if link.account_fingerprint is not None:
            chosen_fp = prefer_fingerprint(
                locked_account.account_fingerprint,
                link.account_fingerprint,
                fallback_fps=acc_data.fallback_account_fingerprints,
                same_account=True,
            )
            locked_account.account_fingerprint = chosen_fp
            link.account_fingerprint = chosen_fp
    else:
        locked_account.account_fingerprint = link.account_fingerprint
    await session.flush()
    return True


async def _fuzzy_match_manual(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
) -> Optional[Transaction]:
    """Try to find a manual transaction that matches the incoming synced one."""
    date_lo = txn_data.date - timedelta(days=3)
    date_hi = txn_data.date + timedelta(days=3)

    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.external_id.is_(None),
            Transaction.source == "manual",
            Transaction.amount == txn_data.amount,
            Transaction.type == txn_data.type,
            Transaction.date >= date_lo,
            Transaction.date <= date_hi,
        )
    )
    candidates = result.scalars().all()
    if not candidates:
        return None

    best_match = None
    best_score = 0.0
    for candidate in candidates:
        score = token_overlap(
            candidate.original_description or candidate.description,
            txn_data.description,
        )
        if score > best_score:
            best_score = score
            best_match = candidate

    if best_match and best_score >= 0.6:
        return best_match
    return None


def _is_stale_pending_twin(transaction: Transaction, txn_data) -> bool:
    """Whether `txn_data` is a pending entry come back for a row that posted.

    What the posted entry brought stands against it: its id and the
    provider's text (`_takes_twin_key`, `_takes_plugin_correction`).
    """
    return transaction.status == "posted" and txn_data.status == "pending"


def _takes_twin_key(transaction: Transaction, txn_data) -> bool:
    """Whether a row matched as a twin under another id takes the new id.

    A synced row follows its provider's re-keying, except a posted row that a
    stale pending entry comes back for: the posted entry's id stays. Moving
    it to the pending one's would leave the posted entry matching nothing on
    its next sync, and it would be inserted a second time.
    """
    return transaction.source == "sync" and not _is_stale_pending_twin(transaction, txn_data)


def _for_account(
    provider,
    account: Account,
    listed: list[TransactionData],
    payee_source: str = "auto",
    holder: Optional[AccountHolder] = None,
) -> list[TransactionData]:
    """Let the provider read each listed entry knowing its account (#2330)
    and, when the provider named one, the account's holder.

    Logs once per account how many entries the account changed the direction
    of (Pluggy's card sign against its ``type``): only the count, never
    amounts or descriptions.
    """
    if not isinstance(provider, BankProvider):
        return listed
    read = [
        provider.for_account(txn, account.type, payee_source, holder=holder)
        for txn in listed
    ]
    overruled = sum(
        1 for before, after in zip(listed, read) if after.type != before.type
    )
    if overruled:
        logger.info(
            "Provider type disagreed with the account's sign convention on "
            "%d entries of account %s; the sign decided",
            overruled, account.id,
        )
    return read


def _take_card_credit_kind(transaction: Transaction, txn_data: TransactionData) -> None:
    """A credit listed again without its classification keeps the one it has."""
    if txn_data.card_credit_kind is not None or txn_data.type != "credit":
        transaction.card_credit_kind = txn_data.card_credit_kind


def _merge_sync_metadata(
    transaction: Transaction,
    txn_data,
    *,
    replace_external_id: bool = False,
) -> None:
    if transaction.source == "sync" and transaction.date.year <= 1970:
        transaction.date = txn_data.date
        if transaction.effective_date.year <= 1970:
            transaction.effective_date = txn_data.date
    if transaction.source in LOCAL_IMPORT_SOURCES:
        if transaction.import_id is not None and transaction.external_id:
            # Adopted from its import: the FITID the provider's id replaces
            # is kept, so importing the statement again finds this row.
            transaction.raw_data = with_statement_row(
                transaction.raw_data,
                transaction.external_id,
                transaction.date,
                transaction.original_description or transaction.description,
                transaction.import_id,
                transaction.payee,
            )
        transaction.import_id = None
        replace_external_id = True
    if txn_data.external_id and (replace_external_id or not transaction.external_id):
        if transaction.source == "sync":
            _remember_previous_version(transaction, txn_data.external_id)
        transaction.external_id = txn_data.external_id
    # What a plugin sent last, read before its new payload is merged in.
    sent = transaction.raw_data.get(SYNCED_TEXT) if isinstance(transaction.raw_data, dict) else None
    # A pending entry come back for a row that posted (Nordea lists a hold
    # after booking it) brings older words: the posted row keeps its own
    # payload and text.
    stale = _is_stale_pending_twin(transaction, txn_data)
    if txn_data.raw_data and not stale:
        if not transaction.raw_data:
            transaction.raw_data = txn_data.raw_data
        elif isinstance(transaction.raw_data, dict) and isinstance(txn_data.raw_data, dict):
            merged = {**transaction.raw_data, **txn_data.raw_data}
            if merged != transaction.raw_data:
                transaction.raw_data = merged
    provider_description = "" if stale else (txn_data.description or "").strip()
    if provider_description and transaction.source == "sync":
        previous_original = transaction.original_description
        if previous_original is None:
            # Migration 071 left provenance NULL for older rows. Without knowing
            # whether the visible text was user-edited, preserve it and store
            # the provider text only as provenance.
            transaction.original_description = provider_description
        elif provider_description != previous_original:
            if (
                not transaction.description_is_rule_managed
                and transaction.description == previous_original
            ):
                transaction.description = provider_description
            transaction.original_description = provider_description
    elif provider_description and transaction.original_description is None:
        transaction.original_description = provider_description
    # A stale pending twin must not replace what the posted row already knows,
    # but it may still fill an ending the posted row never had.
    if txn_data.card_masked_number is not None and not (
        transaction.card_masked_number is not None
        and transaction.status == "posted"
        and txn_data.status == "pending"
    ):
        transaction.card_masked_number = txn_data.card_masked_number
    if _takes_plugin_correction(transaction, txn_data):
        _take_card_credit_kind(transaction, txn_data)
    if txn_data.payee and not transaction.payee:
        transaction.payee = txn_data.payee
    if isinstance(sent, dict) and not _takes_plugin_correction(transaction, txn_data):
        # A stale pending twin of a posted row (or a row the user hid) changes
        # nothing of the plugin's, and the snapshot stays what the row took,
        # bar a payee filled in above where the row had none: the snapshot
        # records it, or a later correction would take it for an edit.
        kept = sent
        if transaction.payee and not sent.get("payee"):
            kept = {**sent, "payee": transaction.payee}
        raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
        if raw.get(SYNCED_TEXT) != kept:
            transaction.raw_data = {**raw, SYNCED_TEXT: kept}
    elif isinstance(sent, dict):
        if not _refresh_synced_notes(transaction, sent.get("notes"), txn_data.notes):
            # Someone took the notes over: the snapshot keeps the plugin's text
            # from before, so a later payload without notes can't make an
            # empty (cleared) row look like the plugin's again.
            raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
            merged_sent = raw.get(SYNCED_TEXT)
            if isinstance(merged_sent, dict):
                transaction.raw_data = {
                    **raw, SYNCED_TEXT: {**merged_sent, "notes": sent.get("notes")}
                }
    else:
        _merge_synced_notes(transaction, txn_data.notes)


async def _refresh_account_charge(
    session: AsyncSession,
    transaction: Transaction,
    txn_data,
    *,
    account_currency: str,
    user_currency: Optional[str] = None,
) -> None:
    """Take a corrected charge in the account's currency (ADR 0027).

    An issuer can settle a foreign purchase at another figure than it first
    reported (the spread lands later) while the purchase's own amount stays.
    The new charge replaces the stored one unless the user typed theirs, and
    a pending re-read never overrides what the posted row was charged.
    """
    if transaction.is_ignored:
        # The user hid the row: a re-sync must not move its figures.
        return
    charged = txn_data.amount_in_account_currency
    if charged is None:
        return
    if transaction.amount_account_source == ACCOUNT_AMOUNT_FROM_USER:
        return
    if _same_cents(transaction.amount_account, charged):
        # Same figure, now confirmed by the bank: record it as the bank's so a
        # later heal does not work it out again from a rate.
        if transaction.amount_account is not None:
            transaction.amount_account_source = ACCOUNT_AMOUNT_FROM_BANK
        return
    if transaction.status == "posted" and txn_data.status == "pending":
        return
    if user_currency is None:
        owner = await session.get(User, transaction.user_id)
        user_currency = owner.primary_currency if owner else get_settings().default_currency
    converted = _bank_converted_amount(txn_data, account_currency, user_currency)
    await _stamp_synced_primary_amount(
        session, transaction.user_id, transaction, converted, charged,
        restamp_account=True,
    )


async def _refresh_provider_values(
    session: AsyncSession,
    provider,
    transaction: Transaction,
    txn_data,
    *,
    payee_source: str,
    account_currency: str,
    user_currency: str,
    account_type: Optional[str] = None,
) -> Optional[uuid.UUID]:
    """Take a provider's correction of a known transaction (#1398).

    Some issuers send a card charge in a provisional form first (a credit
    under a category label) and correct it later under the same id. The
    stored payload, before the new one is merged in, says what the provider
    sent last: a field that still holds what that payload gave was never
    changed by the user, so the corrected value replaces it. A field that
    differs is the user's and stays. Must run before `_merge_sync_metadata`,
    which merges the new payload into ``raw_data``.

    Returns the payee this linked, if any (`_refresh_payee`). The row may
    hold another one: someone's, saved since the sync loaded it.
    """
    if transaction.source != "sync":
        return None
    await _refresh_account_charge(
        session, transaction, txn_data,
        account_currency=account_currency, user_currency=user_currency,
    )
    if not isinstance(provider, BankProvider):
        return None
    previous = (
        provider.parse_raw_transaction(transaction.raw_data, payee_source)
        if isinstance(transaction.raw_data, dict)
        else None
    )
    if previous is None:
        return None
    as_listed = previous
    if account_type is not None:
        previous = provider.for_account(previous, account_type, payee_source)

    # Compare at the column's scale: a plugin may send more decimals than
    # `Numeric(15, 2)` keeps, and an unrounded side never matches (or, the
    # other way round, rewrites the amount on every sync).
    stored = (column_amount(Decimal(str(transaction.amount))), transaction.type)
    incoming = (column_amount(txn_data.amount), txn_data.type)
    # A row synced before the parser read it right (Pluggy's card sign,
    # #2330) holds the older reading of the same payload: still the
    # provider's, so the correction reaches it. A type the user set stays.
    provider_gave = {(previous.amount, previous.type)}
    if previous.previous_type is not None:
        provider_gave.add((previous.amount, previous.previous_type))
    if stored in provider_gave and incoming != stored:
        old_amount = transaction.amount
        transaction.type = txn_data.type
        if incoming[0] != stored[0]:
            transaction.amount = txn_data.amount
            # A conversion typed for the old amount no longer holds (ADR 0031).
            # A type-only correction keeps the amount, so the conversion stays.
            transaction.amount_primary_typed = None
            transaction.amount_primary_typed_currency = None
            converted = _bank_converted_amount(txn_data, account_currency, user_currency)
            await _stamp_synced_primary_amount(
                session, transaction.user_id, transaction, converted,
                txn_data.amount_in_account_currency, restamp_account=True,
            )
            await category_line_service.rescale_lines(session, transaction, old_amount)
        # Payouts follow: shared out over a smaller amount, let go when the
        # row is no longer a credit.
        await asset_income_service.follow_takeover(
            session, transaction, old_amount, transaction.currency
        )

    # A row synced by an older parser holds the name that parser gave for
    # the same payload; it is still the provider's, not the user's.
    previous_payee = previous.payee
    previous_tax_id = (previous.payee_tax_id_kind, previous.payee_tax_id_value)
    if transaction.payee in previous.previous_payee_aliases:
        previous_payee = transaction.payee
    elif previous.previous_type is not None and transaction.payee == as_listed.payee:
        # Read the other way round, the same payload names the other party
        # (the payer of a card charge once read as a credit, #2330).
        previous_payee = as_listed.payee
        previous_tax_id = (as_listed.payee_tax_id_kind, as_listed.payee_tax_id_value)
    elif not (transaction.payee or "").strip() and (previous.payee or "").strip():
        # Only the sync writes a synced row's name, so a row without one whose
        # payload now reads a name was stored by a parser that read none
        # (#2409). `_refresh_payee` links it unless its payee was removed.
        # The sync loaded the row without a lock: lock it and take what it
        # holds now, so a payee someone picked or took off since then stays.
        # `raw_data` comes along because it holds the removal record, which
        # `_merge_sync_metadata` would otherwise write over with the old copy.
        with session.no_autoflush:
            await session.refresh(
                transaction, ["payee", "payee_id", "raw_data"], with_for_update=True
            )
        if not (transaction.payee or "").strip():
            previous_payee = transaction.payee
            previous_tax_id = (None, None)
    return await _refresh_payee(
        session,
        transaction,
        previous_payee,
        txn_data,
        previous_tax_id=previous_tax_id,
    )


async def _reread_stored_rows(
    session: AsyncSession,
    provider,
    account: Account,
    *,
    payee_source: str,
    account_currency: str,
    user_currency: str,
) -> None:
    """Re-read once the account's synced rows its provider never read by account.

    The incremental listing only returns recent entries, so a row an older
    parser stored months ago would keep that parser's reading for good
    (Pluggy's card sign, #2330). Each stored row without `ACCOUNT_READ_KEY`
    is rebuilt from its ``raw_data`` and goes through the same correction
    as a listed one; then it is stamped, so later syncs skip it. Rows the
    user hid stay as they are.

    The stamp writes ``raw_data`` whole, so the rows are read under a lock:
    what an edit saved there in the meantime (`PAYEE_REMOVED_KEY`) is kept.
    """
    if not isinstance(provider, BankProvider) or not provider.reads_by_account(account.type):
        return
    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.source == "sync",
                Transaction.is_ignored.is_(False),
                Transaction.raw_data.is_not(None),
                Transaction.raw_data[ACCOUNT_READ_KEY].as_string().is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    for transaction in rows:
        raw = transaction.raw_data
        if not isinstance(raw, dict):
            continue
        stored = provider.parse_raw_transaction(raw, payee_source)
        read = provider.for_account(stored, account.type, payee_source) if stored else None
        # Only a payload the account reads another way can need a correction.
        if read is not None and read.previous_type is not None:
            await _refresh_provider_values(
                session,
                provider,
                transaction,
                read,
                payee_source=payee_source,
                account_currency=account_currency,
                user_currency=user_currency,
                account_type=account.type,
            )
        # The correction may have written its own keys (the synced payee):
        # stamp the row as it stands now.
        current = transaction.raw_data if isinstance(transaction.raw_data, dict) else raw
        transaction.raw_data = {**current, ACCOUNT_READ_KEY: True}


async def _refresh_payee(
    session: AsyncSession,
    transaction: Transaction,
    previous: Optional[str],
    txn_data: TransactionData,
    *,
    previous_tax_id: tuple[Optional[str], Optional[str]] = (None, None),
) -> Optional[uuid.UUID]:
    """Take a provider's corrected payee where the row still holds its last one.

    The name follows while the row still holds the one the provider sent
    last. The linked payee follows only while it is still one the sync would
    have linked for that name or its CPF/CNPJ (`_holds_synced_payee`) and
    the sync's record does not show the user changing it
    (`_sync_gave_payee`); one a rule or the user picked stays. A blank name
    links none. A row the last payload named nobody for links the new name,
    unless its payee was removed (`PAYEE_REMOVED_KEY`): an empty row looks
    the same either way.

    An unchanged name still brings a new valid document, which reaches the
    payee it resolves to (`get_or_create_payee`). The row moves to that payee
    only when the record shows the sync gave the current one: a payee the
    user picked under the same name looks the same otherwise, and stays. A
    row whose payee was removed stays without one, whatever name comes next.

    Returns the payee this linked, if any, so the settled row's rules may
    still replace it (`apply_rules_to_settled_transaction`).
    """
    incoming = txn_data.payee
    if transaction.payee != previous:
        return None
    unchanged = incoming == previous
    incoming_tax_id = parse_sync_tax_id(txn_data.payee_tax_id_kind, txn_data.payee_tax_id_value)
    if unchanged and incoming_tax_id is None:
        return None
    transaction.payee = incoming
    if not await _holds_synced_payee(session, transaction, previous, previous_tax_id):
        return None
    gave_payee = _sync_gave_payee(transaction)
    if gave_payee is False:
        return None
    if transaction.payee_id is None and (
        (previous or "").strip() or _payee_was_removed(transaction)
    ):
        # The row links nobody though the last payload named someone, or its
        # payee was taken off (`PAYEE_REMOVED_KEY`): the removal stands, so a
        # correction does not bring one back.
        return None
    name = (incoming or "").strip()
    if unchanged and not name:
        return None
    resolved_id = (
        (
            await get_or_create_payee(
                session,
                transaction.user_id,
                name,
                workspace_id=transaction.workspace_id,
                tax_id_kind=txn_data.payee_tax_id_kind,
                tax_id_value=txn_data.payee_tax_id_value,
            )
        ).id
        if name
        else None
    )
    if unchanged and (resolved_id == transaction.payee_id or gave_payee is not True):
        return None
    transaction.payee_id = resolved_id
    raw = transaction.raw_data
    if gave_payee is True and isinstance(raw, dict):
        # The sync moved the link itself: keep the record in step, or the
        # row would read as the user's (`_holds_user_work`).
        transaction.raw_data = {**raw, SYNC_PAYEE_KEY: str(resolved_id) if resolved_id else ""}
    return resolved_id


def _payee_was_removed(transaction: Transaction) -> bool:
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    return bool(raw.get(PAYEE_REMOVED_KEY))


def _sync_gave_payee(transaction: Transaction) -> Optional[bool]:
    """Whether the sync's record names the row's current payee.

    True when it does, False when the payee changed after the sync gave one,
    None when there is no record (`SYNC_PAYEE_KEY` is kept for pending rows
    only). `USER_EDITED_KEY` is not read: a category edit sets it too.
    """
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    recorded = raw.get(SYNC_PAYEE_KEY)
    if not isinstance(recorded, str):
        return None
    return recorded == (str(transaction.payee_id) if transaction.payee_id else "")


async def _holds_synced_payee(
    session: AsyncSession,
    transaction: Transaction,
    previous: Optional[str],
    previous_tax_id: tuple[Optional[str], Optional[str]],
) -> bool:
    """Whether the row still links a payee the last payload gave it.

    That is the payee named like the last payload's name, or the one its
    CPF/CNPJ resolves to: a document can link a payee under another name. No
    link counts as the provider's only where neither finds a payee (the last
    payload named nobody the workspace knows).
    """
    candidates: set[Optional[uuid.UUID]] = set()
    if previous:
        by_name = await find_payee_by_name(session, transaction.workspace_id, previous)
        if by_name is not None:
            candidates.add(by_name.id)
    kind, value = previous_tax_id
    if parse_sync_tax_id(kind, value) is not None:
        by_document = await find_sync_payee(
            session,
            transaction.workspace_id,
            previous,
            tax_id_kind=kind,
            tax_id_value=value,
        )
        if by_document is not None:
            candidates.add(by_document.id)
    return transaction.payee_id in (candidates or {None})


async def _refresh_twin_payee(
    session: AsyncSession, transaction: Transaction, txn_data
) -> Optional[uuid.UUID]:
    """`_refresh_payee` for a plugin row matched other than by its own id.

    A pending row that posts under a new id (or a re-keyed row) never went
    through `_refresh_provider_values`, yet its snapshot advances to the new
    payload's: unless the payee follows too, the row reads as edited from
    then on and no later correction reaches it. Must run before
    `_merge_sync_metadata`, which merges the new snapshot in. Rows without a
    plugin's snapshot are left as they are.
    """
    sent = transaction.raw_data.get(SYNCED_TEXT) if isinstance(transaction.raw_data, dict) else None
    if (
        transaction.source != "sync"
        or not isinstance(sent, dict)
        or not _takes_plugin_correction(transaction, txn_data)
    ):
        return None
    return await _refresh_payee(session, transaction, sent.get("payee"), txn_data)


def _takes_plugin_correction(transaction: Transaction, txn_data) -> bool:
    """Whether a matched row may take a plugin's corrected text, or any
    provider's word on a card credit.

    Not a row the user hid (the same-id and re-read paths skip those whole),
    and not a posted row a stale pending twin comes back for: what the posted
    entry brought stands.
    """
    return not transaction.is_ignored and not _is_stale_pending_twin(transaction, txn_data)


#: How many days an Enable Banking card hold can precede the booked entry that
#: settles it. PayPal books the charge a day after the hold; banks take one to
#: three banking days, which a weekend stretches to five calendar days.
_EB_HOLD_SETTLE_DAYS = 5


def _eb_counterparty(raw: dict) -> Optional[str]:
    """The party across from the account on an Enable Banking entry: the
    creditor of a debit, the debtor of a credit. The near side is usually the
    account holder, the same on every entry, so it never names a merchant."""
    indicator = raw.get("credit_debit_indicator")
    if not isinstance(indicator, str):
        return None
    party = {"DBIT": "creditor", "CRDT": "debtor"}.get(indicator.upper())
    if party is None:
        return None
    party_obj = raw.get(party)
    name = party_obj.get("name") if isinstance(party_obj, dict) else None
    if not isinstance(name, str) or not name.strip():
        name = raw.get(f"{party}_name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _eb_remittance(raw: dict) -> Optional[str]:
    """The remittance text of an Enable Banking entry, its parts joined."""
    remittance = raw.get("remittance_information")
    if isinstance(remittance, list):
        remittance = " ".join(str(part) for part in remittance if part)
    return remittance.strip() if isinstance(remittance, str) and remittance.strip() else None


def _eb_same_merchant(held: dict, booked: dict) -> bool:
    """Whether two Enable Banking payloads name the same merchant.

    Each field is compared only with the same field on the other entry: the
    counterparty with the counterparty, the remittance text with the
    remittance text. Every one of them that both entries carry has to match,
    so a counterparty on both decides even when the remittance text agrees,
    and the two have to share at least one. `additional_information` is left
    out: it often names the kind of entry ("VISA DEBIT PURCHASE") rather than
    the merchant, and would pair two purchases of the same amount at
    different shops.

    Read from the payloads rather than from the rows, so a description the
    user edited, or the provider's "Transaction" placeholder for an entry
    that names nothing, never counts as a merchant. A hold's authorisation
    stamp is left out (`strip_card_hold_stamp`), and a name the hold cut
    short may match the booked entry's full one.
    """
    if _eb_names_two_parties(held, booked):
        return False
    shared = False
    for read in (_eb_counterparty, _eb_remittance):
        held_text, booked_text = read(held), read(booked)
        if held_text is None or booked_text is None:
            continue
        if token_overlap(
            strip_card_hold_stamp(held_text), strip_card_hold_stamp(booked_text),
            truncated=True,
        ) < 0.7:
            return False
        shared = True
    return shared


def _eb_names_two_parties(held: Any, booked: Any) -> bool:
    """Whether the bank names a counterparty on both entries, and two
    different ones. Those names are whole, so a cut-name reading
    (`token_overlap(..., truncated=True)`) does not apply to them:
    "ALPHA SHOP" and "ALPHABET SHOP" are two shops."""
    if not isinstance(held, dict) or not isinstance(booked, dict):
        return False
    held_party, booked_party = _eb_counterparty(held), _eb_counterparty(booked)
    return (
        held_party is not None
        and booked_party is not None
        and token_overlap(held_party, booked_party) < 0.7
    )


#: Payload fields a bank may rewrite when it fills in a late entry_reference.
_EB_LATE_REF_REWRITTEN = frozenset({"entry_reference", "remittance_information"})

#: Key a manual entry the sync adopted carries in `raw_data`. Adoption sets
#: `source = "sync"`, which the pending → posted promotion relies on, so the
#: row's manual origin has to be kept apart from it. The sync only ever merges
#: provider fields into `raw_data`, so the key outlives later syncs.
ADOPTED_MANUAL_KEY = "securo_adopted_manual"

#: The same record for the payee the sync gave a pending row.
SYNC_PAYEE_KEY = "securo_sync_payee"

#: The same record for the notes the sync stored on a pending row (the
#: provider's, and what its rules appended). Notes other than these are the
#: user's.
SYNC_NOTES_KEY = "securo_sync_notes"

#: Keys Securo writes into `raw_data` itself. They are not the provider's,
#: so payload comparisons leave them out.
#: Key in `raw_data` listing the ids and texts a row held before the sync
#: re-keyed it (#2388): each entry has `external_id` and `remittance`. A
#: pending entry the bank keeps listing after the booked entry took its row
#: is found by it, and the text the bank first sent is not lost.
PREVIOUS_VERSIONS_KEY = "securo_previous_versions"

#: Key in `raw_data` marking a synced Enable Banking row whose `date` was
#: preserved from a settled pending hold (different from the booked entry's
#: derived date), so later booking-date revisions keep the hold's date.
SETTLED_HOLD_DATE_KEY = "securo_settled_hold_date"

_SECURO_RAW_KEYS = frozenset(
    {
        ACCOUNT_READ_KEY, ADOPTED_MANUAL_KEY, PAYEE_REMOVED_KEY, PREVIOUS_VERSIONS_KEY,
        SETTLED_HOLD_DATE_KEY, SYNC_CATEGORY_KEY,
        SYNC_NOTES_KEY, SYNC_PAYEE_KEY, USER_EDITED_KEY,
    }
)


def _eb_leads_with_label(remittance: Optional[str]) -> bool:
    """Whether a remittance text opens with one word the bank marked as a
    label: "TRASPASO: ahorro" does, "BETA SHOP" and "PAGO RECIBO: ahorro"
    do not. The colon is read from the text as the bank sent it, since
    `normalize_words` drops it."""
    label, colon, _ = (remittance or "").partition(":")
    return bool(colon) and len(normalize_words(label)) == 1


def _eb_reworded_entry(held: dict, booked: dict) -> bool:
    """Whether `booked` is `held` with a reference filled in and its
    remittance text reworded.

    A Spanish bank returned a transfer as "TRANSFERENCIA A FAVOR DE ...
    CONCEPTO <concept>" with no reference, then as "TRASPASO: <concept>" with
    one. The two texts share too few words for the description match, but
    every other field of the payload is the same. So the payloads have to
    agree on everything but the reference and the remittance text, and the
    two texts have to end in the same words, covering at least 80% of the
    shorter one: a bank that rewords an entry swaps the label in front and
    keeps the concept the payer typed at the end. A short concept falls under
    80% once the label is counted ("TRASPASO: ahorro" shares one word of two),
    so the shorter text also matches when its shared ending covers every word
    but one, the label in front. That word is only taken for a label when the
    bank's own text marks it as one with a colon (`_eb_leads_with_label`) and
    the other text is at least two words longer, as a rewording that swaps a
    long label for a short one is. Without the colon the word may as well be
    the merchant: "COMPRA EN ALPHA SHOP" and "BETA SHOP" are two purchases,
    and so are "ALPHA SHOP" and "BETA SHOP".
    Shared words elsewhere are not enough, since "CARD PAYMENT AT SHOP ALPHA"
    and "CARD PAYMENT AT SHOP BETA" are two purchases when no creditor field
    tells them apart.
    """
    def rest(raw: dict) -> dict:
        return {
            key: value for key, value in raw.items()
            if key not in _EB_LATE_REF_REWRITTEN
            and key not in _SECURO_RAW_KEYS
            and value is not None
        }

    if rest(held) != rest(booked):
        return False
    held_text, booked_text = _eb_remittance(held), _eb_remittance(booked)
    held_words = normalize_words(held_text)
    booked_words = normalize_words(booked_text)
    if not held_words or not booked_words:
        return False
    shared_tail = 0
    for held_word, booked_word in zip(reversed(held_words), reversed(booked_words)):
        if held_word != booked_word:
            break
        shared_tail += 1
    if shared_tail == 0:
        return False
    (shorter, shorter_text), (longer, _) = sorted(
        ((len(held_words), held_text), (len(booked_words), booked_text)),
        key=lambda counted: counted[0],
    )
    if shared_tail / shorter >= 0.8:
        return True
    return (
        shared_tail >= shorter - 1
        and longer - shorter >= 2
        and _eb_leads_with_label(shorter_text)
    )


def _eb_counterparty_iban(raw: dict) -> Optional[str]:
    """The counterparty account IBAN on an Enable Banking entry, if present."""
    indicator = raw.get("credit_debit_indicator")
    if not isinstance(indicator, str):
        return None
    party = {"DBIT": "creditor", "CRDT": "debtor"}.get(indicator.upper())
    if party is None:
        return None
    account = raw.get(f"{party}_account")
    iban = account.get("iban") if isinstance(account, dict) else None
    return iban.strip().upper() if isinstance(iban, str) and iban.strip() else None


def _eb_counterparties_disagree(held: dict, incoming: dict) -> bool:
    """Whether both Enable Banking payloads identify a counterparty (by IBAN
    or name) and those identities disagree. Omitting the field on either side
    is not a contradiction."""
    held_iban = _eb_counterparty_iban(held)
    incoming_iban = _eb_counterparty_iban(incoming)
    if held_iban is not None and incoming_iban is not None and held_iban != incoming_iban:
        return True
    held_party, incoming_party = _eb_counterparty(held), _eb_counterparty(incoming)
    if held_party is None or incoming_party is None:
        return False
    return token_overlap(held_party, incoming_party) < 0.7


def _eb_fold_latin_accents(text: str) -> str:
    """Fold Latin combining accents (e.g. `CAFÉ` -> `cafe`) while preserving
    non-Latin combining marks such as Japanese dakuten/handakuten (`ブック` !=
    `フック`), then recompose with NFC so preserved marks remain part of their
    base characters."""
    kept: list[str] = []
    for ch in unicodedata.normalize("NFKD", text.casefold()):
        if (
            unicodedata.combining(ch)
            and kept
            and unicodedata.name(kept[-1], "").startswith("LATIN ")
        ):
            continue
        kept.append(ch)
    return unicodedata.normalize("NFC", "".join(kept))


def _eb_merchant_words(text: Optional[str]) -> set[str]:
    if not text:
        return set()
    stripped = _eb_fold_latin_accents(text)
    words: list[str] = []
    current: list[str] = []
    for ch in stripped:
        if unicodedata.category(ch)[0] in ("L", "M", "N"):
            current.append(ch)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    if not words:
        return set()
    alpha = {w for w in words if any(ch.isalpha() for ch in w)}
    if alpha:
        return alpha
    return {w for w in words if any(ch.isalnum() for ch in w)}


_EB_CJK_BRANCH_SUFFIXES = ("店", "점", "支店", "지점")


def _eb_is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3040 <= code <= 0x30FF  # Hiragana & Katakana
        or 0x3400 <= code <= 0x4DBF  # CJK Unified Ideographs Extension A
        or 0x4E00 <= code <= 0x9FFF  # CJK Unified Ideographs
        or 0xAC00 <= code <= 0xD7AF  # Hangul Syllables
    )


def _eb_is_cjk_branch_enrichment(base: str, extended: str) -> bool:
    """Whether `extended` is `base` with an unspaced CJK branch name appended
    (e.g. `東京商店` -> `東京商店渋谷店` or Hangul `서울상점` -> `서울상점강남점`,
    rejecting prefixed names like `東京商店` -> `新東京商店` and non-CJK
    substrings like `МИР` -> `МИРАТОРГ`)."""
    base = unicodedata.normalize("NFC", base)
    extended = unicodedata.normalize("NFC", extended)
    if len(base) < 2 or len(extended) <= len(base):
        return False
    if not extended.startswith(base) or not extended.endswith(_EB_CJK_BRANCH_SUFFIXES):
        return False
    suffix = extended[len(base):]
    if len(suffix) < 2:
        return False
    return all(_eb_is_cjk_char(ch) for ch in base) and all(
        _eb_is_cjk_char(ch) for ch in suffix
    )


def _eb_word_matches_set(word: str, other_words: set[str]) -> bool:
    if word in other_words:
        return True
    if len(word) >= 2 and not word.isascii():
        return any(
            _eb_is_cjk_branch_enrichment(word, other)
            for other in other_words
        )
    return False


def _eb_words_overlap_ratio(left_words: set[str], right_words: set[str]) -> float:
    shorter, longer = (
        (left_words, right_words)
        if (len(left_words), sum(len(unicodedata.normalize("NFC", w)) for w in left_words))
        <= (len(right_words), sum(len(unicodedata.normalize("NFC", w)) for w in right_words))
        else (right_words, left_words)
    )
    matched = sum(1 for w in shorter if _eb_word_matches_set(w, longer))
    return matched / len(shorter)


def _eb_text_contradicts(left: Optional[str], right: Optional[str]) -> bool:
    left_words = _eb_merchant_words(left)
    right_words = _eb_merchant_words(right)
    if (
        not left_words
        or not right_words
        or left_words <= {"transaction"}
        or right_words <= {"transaction"}
    ):
        return False
    return _eb_words_overlap_ratio(left_words, right_words) < 0.9


def _eb_counterparties_agree(held: dict, incoming: dict) -> bool:
    """Whether both Enable Banking payloads carry a structured counterparty
    identity (IBAN or name) that positively agrees without disagreeing."""
    if _eb_counterparties_disagree(held, incoming):
        return False
    held_iban = _eb_counterparty_iban(held)
    incoming_iban = _eb_counterparty_iban(incoming)
    if held_iban is not None and incoming_iban is not None and held_iban == incoming_iban:
        return True
    held_party, incoming_party = _eb_counterparty(held), _eb_counterparty(incoming)
    if (
        held_party is not None
        and incoming_party is not None
        and token_overlap(held_party, incoming_party) >= 0.7
    ):
        return True
    return False


def _eb_remittance_matches_counterparty(
    party: Optional[str], rem: Optional[str],
) -> bool:
    """Whether `party` names a counterparty and `rem` does not contradict it."""
    return (
        bool(_eb_merchant_words(party))
        and bool(_eb_merchant_words(rem))
        and not _eb_text_contradicts(party, rem)
    )


_EB_GENERIC_PENDING_LABELS = frozenset({
    frozenset({"card", "authorization"}),
    frozenset({"card", "authorisation"}),
    frozenset({"card", "auth"}),
    frozenset({"card", "payment"}),
    frozenset({"card", "purchase"}),
    frozenset({"card", "transaction"}),
    frozenset({"card", "hold"}),
    frozenset({"debit", "card"}),
    frozenset({"credit", "card"}),
    frozenset({"pending", "authorization"}),
    frozenset({"pending", "authorisation"}),
    frozenset({"pending", "transaction"}),
    frozenset({"pending", "payment"}),
    frozenset({"pending", "card"}),
    frozenset({"pending", "hold"}),
    frozenset({"pending"}),
    frozenset({"authorization"}),
    frozenset({"authorisation"}),
    frozenset({"preauthorization"}),
    frozenset({"pre", "authorization"}),
    frozenset({"pre", "authorisation"}),
    frozenset({"pos", "purchase"}),
    frozenset({"pos", "authorization"}),
    frozenset({"pos", "authorisation"}),
    frozenset({"hold"}),
    frozenset({"transaction"}),
})


_EB_TRANSACTION_TYPE_LABELS = frozenset({
    frozenset({"visa", "debit", "purchase"}),
    frozenset({"visa", "debit", "payment"}),
    frozenset({"visa", "debit", "card"}),
    frozenset({"visa", "debit"}),
    frozenset({"visa", "credit", "purchase"}),
    frozenset({"visa", "credit", "payment"}),
    frozenset({"visa", "credit", "card"}),
    frozenset({"visa", "credit"}),
    frozenset({"visa", "purchase"}),
    frozenset({"visa", "payment"}),
    frozenset({"visa", "card"}),
    frozenset({"mastercard", "debit", "purchase"}),
    frozenset({"mastercard", "debit", "payment"}),
    frozenset({"mastercard", "debit"}),
    frozenset({"mastercard", "credit", "purchase"}),
    frozenset({"mastercard", "credit", "payment"}),
    frozenset({"mastercard", "credit"}),
    frozenset({"mastercard", "purchase"}),
    frozenset({"mastercard", "payment"}),
    frozenset({"debit", "card", "purchase"}),
    frozenset({"debit", "card", "payment"}),
    frozenset({"debit", "purchase"}),
    frozenset({"debit", "payment"}),
    frozenset({"credit", "card", "purchase"}),
    frozenset({"credit", "card", "payment"}),
    frozenset({"credit", "purchase"}),
    frozenset({"credit", "payment"}),
    frozenset({"contactless", "payment"}),
    frozenset({"contactless", "purchase"}),
    frozenset({"direct", "debit"}),
    frozenset({"sepa", "direct", "debit"}),
    frozenset({"sepa", "credit", "transfer"}),
    frozenset({"bank", "transfer"}),
    frozenset({"wire", "transfer"}),
    frozenset({"pos", "purchase"}),
    frozenset({"pos", "payment"}),
    frozenset({"atm", "withdrawal"}),
    frozenset({"cash", "withdrawal"}),
})


def _eb_additional_information(raw: dict) -> Optional[str]:
    additional = raw.get("additional_information")
    if isinstance(additional, str) and additional.strip():
        return additional.strip()
    return None


def _eb_is_transaction_type_label(text: Optional[str]) -> bool:
    """Whether `text` is a known payment-rail/card-type label (e.g.
    `VISA DEBIT PURCHASE`) rather than a merchant name."""
    words = _eb_merchant_words(text)
    return bool(words) and frozenset(words) in _EB_TRANSACTION_TYPE_LABELS


def _eb_is_generic_label_text(text: Optional[str]) -> bool:
    """Whether `text` is a known generic authorization/hold label."""
    words = _eb_merchant_words(text)
    return bool(words) and frozenset(words) in _EB_GENERIC_PENDING_LABELS


def _eb_is_pending_entry(raw: dict, status: Optional[str] = None) -> bool:
    """Whether an Enable Banking entry is pending, preferring the normalized
    transaction status (`'pending'` / `'posted'`) and otherwise requiring an
    explicit pending raw status (missing raw status defaults to posted, matching
    `EnableBankingProvider._iter_transactions`)."""
    if status is not None:
        return status == "pending"
    raw_status = raw.get("status")
    if not isinstance(raw_status, str):
        return False
    return raw_status.strip().upper() in PENDING_TRANSACTION_STATUSES


def _eb_is_generic_pending_label(
    raw: dict,
    text: Optional[str],
    *,
    status: Optional[str] = None,
) -> bool:
    """Whether `raw` is a pending entry whose merchant text carries ONLY generic
    bank authorization/hold placeholder labels (e.g. `CARD AUTHORIZATION`) across
    both `remittance_information` and `additional_information`."""
    if not _eb_is_pending_entry(raw, status=status):
        return False
    if not _eb_is_generic_label_text(text):
        return False
    rem = _eb_remittance(raw)
    additional = _eb_additional_information(raw)
    for field_text in (rem, additional):
        if field_text is None:
            continue
        if not (
            _eb_is_generic_label_text(field_text)
            or _eb_is_transaction_type_label(field_text)
        ):
            return False
    return True


def _eb_remittance_or_additional_text(raw: dict) -> Optional[str]:
    """Merchant or remittance text outside structured counterparty fields.

    Prefers non-generic merchant text across `remittance_information` and
    `additional_information`, ignoring transaction-type-only `additional_information`
    labels (e.g. `VISA DEBIT PURCHASE`) so counterparty comparison applies when
    no merchant text was provided.
    """
    rem = _eb_remittance(raw)
    additional = _eb_additional_information(raw)
    merchant_additional = (
        additional
        if additional is not None and not _eb_is_transaction_type_label(additional)
        else None
    )
    if rem is not None:
        if (
            _eb_is_generic_label_text(rem)
            and merchant_additional is not None
            and not _eb_is_generic_label_text(merchant_additional)
        ):
            return merchant_additional
        return rem
    return merchant_additional


_EB_PAYMENT_PROCESSOR_LABELS = frozenset({
    frozenset({"paypal"}),
    frozenset({"paypal", "europe"}),
    frozenset({"paypal", "payments"}),
    frozenset({"paypal", "europe", "payments"}),
    frozenset({"paypal", "holdings"}),
    frozenset({"stripe"}),
    frozenset({"stripe", "payments"}),
    frozenset({"stripe", "payments", "europe"}),
    frozenset({"stripe", "technology"}),
    frozenset({"stripe", "technology", "europe"}),
    frozenset({"square"}),
    frozenset({"sumup"}),
    frozenset({"sumup", "payments"}),
    frozenset({"zettle"}),
    frozenset({"izettle"}),
    frozenset({"adyen"}),
    frozenset({"klarna"}),
    frozenset({"klarna", "bank"}),
    frozenset({"curve"}),
    frozenset({"mollie"}),
    frozenset({"apple", "pay"}),
    frozenset({"google", "pay"}),
    frozenset({"mercado", "pago"}),
    frozenset({"mercadopago"}),
    frozenset({"pagseguro"}),
    frozenset({"alipay"}),
    frozenset({"wechat", "pay"}),
})

_EB_LEGAL_ENTITY_SUFFIXES = frozenset({
    "sarl", "rl", "sa", "sca", "srl", "sl", "sas", "bv", "nv", "ag", "gmbh",
    "inc", "llc", "ltd", "limited", "corp", "co", "pte", "plc", "ab", "publ",
    "oy", "as", "et", "cie", "lux", "luxembourg",
})


def _eb_is_payment_processor_label(text: Optional[str]) -> bool:
    """Whether `text` names only a shared payment processor (e.g. `PAYPAL`,
    `PayPal (Europe) S.à r.l. et Cie, S.C.A.`, `Klarna Bank AB (publ)`,
    `SumUp Payments Limited`, or `Stripe Technology Europe Ltd`) rather than a
    specific end merchant."""
    if not text:
        return False
    stripped = _eb_fold_latin_accents(text)
    collapsed = re.sub(
        r"\b(?:[a-z]\.){2,}[a-z]?",
        lambda m: m.group(0).replace(".", ""),
        stripped,
    )
    words = {w for w in _eb_merchant_words(collapsed) if len(w) > 1}
    if not words:
        return False
    core = words - _EB_LEGAL_ENTITY_SUFFIXES
    return (
        frozenset(words) in _EB_PAYMENT_PROCESSOR_LABELS
        or (bool(core) and frozenset(core) in _EB_PAYMENT_PROCESSOR_LABELS)
    )


_EB_PAYMENT_CHANNEL_PHRASES: tuple[str, ...] = (
    "online debit card purchase",
    "online debit card payment",
    "online credit card purchase",
    "online credit card payment",
    "online card purchase",
    "online card payment",
    "online card transaction",
    "online purchase",
    "online payment",
    "internet card purchase",
    "internet card payment",
    "internet purchase",
    "internet payment",
    "card not present",
    "card present",
    "contactless card purchase",
    "contactless card payment",
    "contactless purchase",
    "contactless payment",
    "contactless transaction",
    "recurring card purchase",
    "recurring card payment",
    "recurring purchase",
    "recurring payment",
    "recurring transaction",
    "e commerce purchase",
    "e commerce payment",
    "e commerce transaction",
    "ecommerce purchase",
    "ecommerce payment",
    "ecommerce transaction",
    "in app purchase",
    "in app payment",
    "point of sale",
    "pos purchase",
    "pos payment",
    "pos transaction",
    "chip and pin",
    "magnetic stripe",
    "mobile wallet",
    "mail order",
    "telephone order",
    "moto transaction",
    "visa debit purchase",
    "visa debit payment",
    "visa debit card",
    "visa credit purchase",
    "visa credit payment",
    "visa credit card",
    "visa purchase",
    "visa payment",
    "mastercard debit purchase",
    "mastercard debit payment",
    "mastercard credit purchase",
    "mastercard credit payment",
    "mastercard purchase",
    "mastercard payment",
    "debit card purchase",
    "debit card payment",
    "credit card purchase",
    "credit card payment",
    "debit purchase",
    "debit payment",
    "credit purchase",
    "credit payment",
    "sepa direct debit",
    "sepa credit transfer",
    "direct debit",
    "bank transfer",
    "wire transfer",
    "atm withdrawal",
    "cash withdrawal",
    "card authorization",
    "card authorisation",
    "card purchase",
    "card payment",
    "card transaction",
    "card auth",
    "card hold",
    "pending authorization",
    "pending authorisation",
    "pending transaction",
    "pending payment",
    "pending hold",
    "pre authorization",
    "pre authorisation",
)

_EB_PAYMENT_CHANNEL_PHRASE_TOKENS: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        {tuple(phrase.split()) for phrase in _EB_PAYMENT_CHANNEL_PHRASES}
        | {("chip", "pin")},
        key=len,
        reverse=True,
    )
)


def _eb_strip_payment_channel_phrases(text: Optional[str]) -> Optional[str]:
    """Remove recognized payment-channel/rail phrases (e.g. `CARD NOT PRESENT`,
    `ONLINE CARD PURCHASE`) from merchant-bearing Enable Banking text so a
    channel wording change does not look like a different sub-merchant."""
    if not text:
        return None
    raw_tokens = [tok for tok in re.split(r"[\s&/-]+", text.strip()) if tok]
    if not raw_tokens:
        return None
    norm_tokens = [tok.strip(".,:;()[]").casefold() for tok in raw_tokens]
    kept: list[str] = []
    idx = 0
    total = len(raw_tokens)
    while idx < total:
        matched_len = 0
        for phrase in _EB_PAYMENT_CHANNEL_PHRASE_TOKENS:
            plen = len(phrase)
            if idx + plen <= total and tuple(norm_tokens[idx : idx + plen]) == phrase:
                matched_len = plen
                break
        if matched_len:
            idx += matched_len
        else:
            kept.append(raw_tokens[idx])
            idx += 1
    cleaned = " ".join(kept).strip(" -/|:,;.")
    if not cleaned or not _eb_merchant_words(cleaned):
        return None
    return cleaned


def _eb_is_channel_only_remittance(rem: Optional[str]) -> bool:
    """Whether `rem` carries only recognized payment-channel/rail phrases
    (e.g. `ONLINE CARD PURCHASE`, `CARD NOT PRESENT`, `CARD PAYMENT`) with no
    merchant name of its own."""
    return rem is not None and _eb_strip_payment_channel_phrases(rem) is None


def _eb_merchant_additional(raw: dict) -> Optional[str]:
    """Merchant-bearing `additional_information`, ignoring rail-only labels
    (e.g. `VISA DEBIT PURCHASE`), generic authorization/payment labels, and
    embedded payment-channel phrases (e.g. `CARD NOT PRESENT`,
    `ONLINE CARD PURCHASE`)."""
    additional = _eb_additional_information(raw)
    if (
        additional is None
        or _eb_is_transaction_type_label(additional)
        or _eb_is_generic_label_text(additional)
    ):
        return None
    stripped = _eb_strip_payment_channel_phrases(additional)
    if (
        stripped is None
        or _eb_is_transaction_type_label(stripped)
        or _eb_is_generic_label_text(stripped)
    ):
        return None
    return stripped


def _eb_entry_merchant_text(raw: dict) -> Optional[str]:
    """Merchant-bearing text outside structured counterparty fields.

    Returns the entry's remittance text (with embedded payment-channel phrases
    stripped when merchant words remain), consulting `additional_information`
    when the remittance is missing, generic, channel-only (e.g. `ONLINE CARD
    PURCHASE`), or names a shared payment processor alone (e.g. `PAYPAL`). That
    exposes sub-merchants carried in `additional_information` (`SPOTIFY AB` vs
    `NETFLIX INTL`) without letting payment-channel wording changes (`CARD NOT
    PRESENT` -> `ONLINE CARD PURCHASE`) veto an unchanged merchant or
    sub-merchant.
    """
    rem = _eb_remittance(raw)
    additional = _eb_merchant_additional(raw)
    if rem is None:
        return additional
    if _eb_is_generic_label_text(rem) and additional is not None:
        return additional
    cleaned_rem = _eb_strip_payment_channel_phrases(rem)
    if cleaned_rem is None:
        if additional is not None:
            return additional
        cleaned_rem = rem
    if (
        additional is not None
        and additional != cleaned_rem
        and _eb_is_payment_processor_label(cleaned_rem)
    ):
        return f"{cleaned_rem} {additional}"
    return cleaned_rem


def _eb_merchant_texts_contradict(held: dict, incoming: dict) -> bool:
    """Whether two Enable Banking payloads carry conflicting merchant or
    sub-merchant text outside structured counterparty fields.

    When both sides carry only a channel/generic remittance (or no remittance)
    with at least one channel-only remittance, compare their merchant-bearing
    `additional_information` pairwise: distinct sub-merchants conflict, equal
    sub-merchants match, and a missing sub-merchant on one side does not
    conflict with a present one on the other. When one side names a concrete
    merchant in its remittance and the other does not (e.g. posted `CARD
    PAYMENT` vs `ALPHA MARKET LONDON`), fall back to comparing the per-entry
    merchant texts so distinct posted entries do not merge.
    """
    held_rem = _eb_remittance(held)
    incoming_rem = _eb_remittance(incoming)
    held_add = _eb_merchant_additional(held)
    incoming_add = _eb_merchant_additional(incoming)

    held_channel_only = _eb_is_channel_only_remittance(held_rem)
    incoming_channel_only = _eb_is_channel_only_remittance(incoming_rem)
    if (
        (held_channel_only or held_rem is None)
        and (incoming_channel_only or incoming_rem is None)
        and (held_channel_only or incoming_channel_only)
    ):
        if held_add is not None and incoming_add is not None:
            return _eb_text_contradicts(held_add, incoming_add)
        return False

    return _eb_text_contradicts(
        _eb_entry_merchant_text(held),
        _eb_entry_merchant_text(incoming),
    )


def _eb_agreed_counterparty_allows_remittance_change(
    held: dict,
    incoming: dict,
    *,
    held_status: Optional[str] = None,
    incoming_status: Optional[str] = None,
) -> bool:
    """Whether agreeing structured counterparties justify a remittance change.

    Allows a blank entry (no merchant text in remittance or
    `additional_information`) or a generic-only pending authorization label
    (e.g. `CARD AUTHORIZATION`) to settle into the named merchant (`ALPHA MARKET`
    or `ALPHA MARKET LONDON`) when structured counterparty identity agrees and at
    least one side's text confirms that counterparty without introducing
    conflicting sub-merchant tokens. Refuses to override conflicting merchant
    text under a shared payment processor (including asymmetric `PAYPAL *SPOTIFY`
    vs `NETFLIX INTL`, two-field pending holds carrying a merchant in
    `additional_information`, shared-processor remittances with distinct
    merchants in `additional_information`, or no-remittance entries carrying
    conflicting `additional_information` under a shared IBAN or processor name).
    """
    if not _eb_counterparties_agree(held, incoming):
        return False
    held_text = _eb_remittance_or_additional_text(held)
    incoming_text = _eb_remittance_or_additional_text(incoming)
    if held_text is None or incoming_text is None:
        return True
    held_party = _eb_counterparty(held)
    incoming_party = _eb_counterparty(incoming)
    held_matches = _eb_remittance_matches_counterparty(held_party, held_text)
    incoming_matches = _eb_remittance_matches_counterparty(incoming_party, incoming_text)
    if not held_matches and not incoming_matches:
        return False
    party_words = _eb_merchant_words(held_party) | _eb_merchant_words(incoming_party)
    held_words = _eb_merchant_words(_eb_entry_merchant_text(held))
    incoming_words = _eb_merchant_words(_eb_entry_merchant_text(incoming))
    held_extra = held_words - party_words
    incoming_extra = incoming_words - party_words
    if held_matches and incoming_matches:
        if held_extra and incoming_extra:
            return _eb_words_overlap_ratio(held_extra, incoming_extra) >= 0.9
        return True
    if held_matches:
        return (
            not held_extra
            or all(_eb_word_matches_set(w, incoming_words) for w in held_extra)
            or _eb_is_generic_pending_label(
                incoming, incoming_text, status=incoming_status
            )
        )
    return (
        not incoming_extra
        or all(_eb_word_matches_set(w, held_words) for w in incoming_extra)
        or _eb_is_generic_pending_label(held, held_text, status=held_status)
    )


def _eb_exact_ref_contradicts(
    held: dict,
    incoming: dict,
    *,
    held_status: Optional[str] = None,
    incoming_status: Optional[str] = None,
) -> bool:
    """Whether two Enable Banking payloads carrying the same `entry_reference`
    name conflicting counterparties or merchants.

    When structured counterparty identity agrees and confirms at least one
    side's remittance without conflicting sub-merchant tokens beneath a shared
    processor, remittance text changes (such as a pending `CARD AUTHORIZATION`
    settling to `ALPHA MARKET LONDON`) are not treated as a conflict. Otherwise
    allows richer remittance updates (all words of the shorter text preserved),
    reworded transfers (`_eb_reworded_entry`), and blank or placeholder
    (`"Transaction"`) entries, while rejecting distinct merchants that happen
    to share a batch or authorization `entry_reference` (or a shared processor
    like PayPal, including via `additional_information`).
    """
    if _eb_counterparties_disagree(held, incoming):
        return True
    if _eb_agreed_counterparty_allows_remittance_change(
        held, incoming, held_status=held_status, incoming_status=incoming_status
    ):
        return False
    if not _eb_has_text(held) or not _eb_has_text(incoming):
        return False
    if _eb_reworded_entry(held, incoming):
        return False
    held_rem = _eb_remittance(held)
    incoming_rem = _eb_remittance(incoming)
    held_entry = _eb_remittance_or_additional_text(held)
    incoming_entry = _eb_remittance_or_additional_text(incoming)
    if (
        held_entry is not None
        and incoming_entry is not None
        and not _eb_is_generic_pending_label(held, held_entry, status=held_status)
        and not _eb_is_generic_pending_label(
            incoming, incoming_entry, status=incoming_status
        )
    ):
        return _eb_merchant_texts_contradict(held, incoming)
    held_primary = " ".join(
        part for part in (_eb_counterparty(held), held_rem) if part and part.strip()
    )
    if not held_primary and held_entry is not None:
        held_primary = held_entry
    incoming_primary = " ".join(
        part
        for part in (_eb_counterparty(incoming), incoming_rem)
        if part and part.strip()
    )
    if not incoming_primary and incoming_entry is not None:
        incoming_primary = incoming_entry
    return _eb_text_contradicts(held_primary, incoming_primary)


def _eb_has_text(raw: dict) -> bool:
    """Whether an Enable Banking payload carries merchant or remittance text
    of its own rather than falling back to the 'Transaction' placeholder."""
    if _eb_remittance(raw) is not None or _eb_counterparty(raw) is not None:
        return True
    additional = raw.get("additional_information")
    return isinstance(additional, str) and bool(additional.strip())


def _eb_date_field(raw: dict, key: str) -> Optional[date]:
    """Parse a plausible ISO date (`YYYY-MM-DD...`, after 1970) from an Enable
    Banking payload, matching `enable_banking._plausible_date`."""
    value = raw.get(key)
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value[:10])
        except ValueError:
            return None
        return parsed if parsed.year > 1970 else None
    return None


def _eb_same_explicit_transaction_date(held: dict, incoming: dict) -> bool:
    """Whether both Enable Banking payloads carry the same explicit plausible
    `transaction_date`."""
    held_txn = _eb_date_field(held, "transaction_date")
    incoming_txn = _eb_date_field(incoming, "transaction_date")
    return held_txn is not None and held_txn == incoming_txn


def _eb_booking_date_revised(held: dict, incoming: dict) -> bool:
    """Whether both Enable Banking payloads carry plausible booking dates and
    they differ (e.g. Santander PT revising `booking_date` while keeping
    `value_date` fixed, #995)."""
    held_booking = booking_date(held)
    incoming_booking = booking_date(incoming)
    return (
        held_booking is not None
        and incoming_booking is not None
        and held_booking != incoming_booking
    )


def _eb_inferred_date_revised(held: dict, incoming: dict) -> bool:
    """Whether a revised `booking_date` disqualifies the same-day path.

    Applies when the entry's date was inferred from `value_date` or
    `booking_date` (routing differing `booking_date` values through the
    stem-guarded value-date revision path). An unchanged explicit
    `transaction_date` stays eligible for the same-day path even when
    `booking_date` moves and `value_date` is omitted (#995).
    """
    if _eb_same_explicit_transaction_date(held, incoming):
        return False
    return _eb_booking_date_revised(held, incoming)


def _eb_same_value_date_revision(held: dict, incoming: dict) -> bool:
    """Whether two Enable Banking payloads share a plausible `value_date`
    without contradicting each other on `transaction_date`, and with any
    revised `booking_date` still within Path 4's 3-day window.

    Some institutions (Santander PT among them, #995) revise a booked entry's
    `booking_date` on a later fetch while keeping its `value_date` fixed and
    omitting `transaction_date`. Two weekend purchases that settle on the
    same Monday share a `value_date` too, so differing `transaction_date`
    values veto the match.
    """
    held_value = _eb_date_field(held, "value_date")
    incoming_value = _eb_date_field(incoming, "value_date")
    if held_value is None or held_value != incoming_value:
        return False
    held_txn = _eb_date_field(held, "transaction_date")
    incoming_txn = _eb_date_field(incoming, "transaction_date")
    if (
        held_txn is not None
        and incoming_txn is not None
        and held_txn != incoming_txn
    ):
        return False
    held_booking = booking_date(held)
    incoming_booking = booking_date(incoming)
    return not (
        held_booking is not None
        and incoming_booking is not None
        and abs((held_booking - incoming_booking).days) > 3
    )


def _common_prefix_len(left: str, right: str) -> int:
    """Number of leading characters shared by `left` and `right`."""
    count = 0
    for a, b in zip(left, right):
        if a != b:
            break
        count += 1
    return count


#: Minimum non-zero stem length and maximum trailing sequence width for two
#: Enable Banking `entry_reference` values to count as re-issues of the same
#: entry across a revised `booking_date` (#995). Santander PT references are
#: 24 digits: a 20-character stem (`YYYYMMDDHHMMSS` + 6-digit transaction
#: block) plus a 4-digit trailing sequence, or `YYYYMMDD-` + 16 digits.
_EB_MIN_REF_STEM = 20
_EB_MAX_REF_SEQUENCE = 4


def _eb_in_path4_sql_window(row_date: date, target_date: date) -> bool:
    """Whether `row_date` lies within Path 4's SQL query window for
    `target_date` (`[-3 - _EB_HOLD_SETTLE_DAYS, +3 + MAX_VALUE_DATE_LEAD]`)."""
    return (
        target_date - timedelta(days=3 + _EB_HOLD_SETTLE_DAYS)
        <= row_date
        <= target_date + timedelta(days=3) + MAX_VALUE_DATE_LEAD
    )


def _eb_within_rekey_window(
    row_date: date, stored_date: Optional[date], target_date: date,
) -> bool:
    """Whether a held row falls within Path 4's 3-day re-key window of
    `target_date` (by either its stored column date or its payload date)."""
    return abs((row_date - target_date).days) <= 3 or (
        stored_date is not None and abs((stored_date - target_date).days) <= 3
    )


def _eb_within_fetch_window(
    row_date: date,
    stored_date: Optional[date],
    raw: dict,
    fetch_since: Optional[date],
) -> bool:
    """Whether a held Enable Banking row falls on or after the provider's
    `fetch_since` coverage floor.

    When `raw` carries a `booking_date`, that booking date is the coverage
    basis — matching both Enable Banking's `date_from` filter and the
    provider's `fetched_since_by_account` floor — so an earlier value-derived
    `row_date` or `stored_date` does not veto a row whose booking fell inside
    the fetched window while rows booked before `fetch_since` remain protected.
    When `booking_date` is absent, fall back to `row_date` and `stored_date`.
    """
    if fetch_since is None:
        return True
    raw_booking = booking_date(raw)
    if raw_booking is not None:
        return raw_booking >= fetch_since
    if row_date < fetch_since:
        return False
    if stored_date is not None and stored_date < fetch_since:
        return False
    return True


def _eb_santander_fixed_stem(ref: str) -> Optional[str]:
    """The fixed transaction stem of a Santander-style timestamped
    `entry_reference` (`YYYYMMDDHHMMSS` or `YYYYMMDD-HHMMSS` followed by a
    6-digit transaction block and a 4-digit trailing sequence), or `None` when
    `ref` does not match one of those shapes."""
    if len(ref) == 24 and ref.isascii() and ref.isdigit():
        date_part = ref[:8]
        time_and_block = ref[8:20]
    elif (
        len(ref) == 25
        and ref[8] == "-"
        and ref[:8].isascii()
        and ref[:8].isdigit()
        and ref[9:].isascii()
        and ref[9:].isdigit()
    ):
        date_part = ref[:8]
        time_and_block = ref[9:21]
    else:
        return None
    try:
        parsed_date = date(
            int(date_part[:4]), int(date_part[4:6]), int(date_part[6:8]),
        )
    except ValueError:
        return None
    if parsed_date.year <= 1970:
        return None
    hour = int(time_and_block[:2])
    minute = int(time_and_block[2:4])
    second = int(time_and_block[4:6])
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    if not time_and_block[6:].strip("0"):
        return None
    return ref[:-_EB_MAX_REF_SEQUENCE]


def _eb_same_ref_stem(left: str, right: str) -> bool:
    """Whether two distinct `entry_reference` values share a long transaction
    stem and differ only in a short trailing numeric sequence (#995).

    Santander PT references carry a 20-character stem (`YYYYMMDDHHMMSS` +
    6-digit block, optionally hyphenated after `YYYYMMDD`) followed by a
    4-digit sequence that rotates on re-fetch. Outside those fixed-width
    formats, only a punctuation-delimited trailing counter of at most
    `_EB_MAX_REF_SEQUENCE` total digits after at least `_EB_MIN_REF_STEM`
    non-zero stem characters qualifies. This lets revised-`booking_date`
    re-keys tie two payloads together without collapsing distinct next-day
    purchases that merely share an account prefix or wide sequential counter
    (e.g. `2026-09-21.1` vs `2026-09-21.2`, Bankinter's zero-padded account
    counter, or `LONG-ACCOUNT-PREFIX-HERE-10000001` vs `...10000002`).
    """
    if not left or not right or left == right:
        return False
    left_santander = _eb_santander_fixed_stem(left)
    right_santander = _eb_santander_fixed_stem(right)
    if left_santander is not None or right_santander is not None:
        return left_santander is not None and left_santander == right_santander
    prefix_len = _common_prefix_len(left, right)
    left_tail = left[prefix_len:]
    right_tail = right[prefix_len:]
    if not (
        (not left_tail or (left_tail.isascii() and left_tail.isdigit()))
        and (not right_tail or (right_tail.isascii() and right_tail.isdigit()))
    ):
        return False
    # Walk back across all shared ASCII digits before the differing tail so the
    # entire delimited counter is checked against `_EB_MAX_REF_SEQUENCE`, even
    # when shared leading digits are nonzero (e.g. `...10000001` vs
    # `...10000002`).
    seq_start = prefix_len
    while (
        seq_start > 0
        and left[seq_start - 1].isascii()
        and left[seq_start - 1].isdigit()
    ):
        seq_start -= 1
    if (
        seq_start == 0
        or left[seq_start - 1].isalnum()
        or not (1 <= len(left) - seq_start <= _EB_MAX_REF_SEQUENCE)
        or not (1 <= len(right) - seq_start <= _EB_MAX_REF_SEQUENCE)
    ):
        return False
    stem = left[: seq_start - 1].lstrip("0")
    return len(stem) >= _EB_MIN_REF_STEM


def _remaining_batch_after(
    incoming_batch: Sequence[TransactionData], txn_data,
) -> Sequence[TransactionData]:
    """Entries in `incoming_batch` strictly after `txn_data`, which have not
    been processed yet by `_sync_connection`."""
    for idx, other in enumerate(incoming_batch):
        if other is txn_data:
            return incoming_batch[idx + 1:]
    for idx, other in enumerate(incoming_batch):
        if other.external_id == txn_data.external_id:
            return incoming_batch[idx + 1:]
    return incoming_batch


def _eb_exact_twin_in_batch(
    held: Transaction,
    txn_data,
    incoming_batch: Sequence[TransactionData],
    *,
    exclude_external_ids: Optional[set[str]] = None,
    earlier_resolved: Optional[Mapping[int, Optional[uuid.UUID]]] = None,
) -> bool:
    """Whether another unclaimed entry of this fetch matches `held` on its
    own date and description.

    A reworded match (`_eb_reworded_entry`) is weaker than an exact-date
    description match, and the entries of a fetch are matched one at a time.
    Without this check, "BETA COFFEE SHOP NEW YORK" processed first would take
    the held row, its category and its notes, while the held row's own copy in
    the same fetch landed as a new row.
    """
    excluded = exclude_external_ids or set()
    held_raw = held.raw_data if isinstance(held.raw_data, dict) else {}
    # A row stored before the provider's date order changed keeps the date it
    # was given then; its payload names the date its entry carries now.
    stored_date = entry_date(held_raw)
    held_dates = {held.date} if stored_date is None else {held.date, stored_date}
    held_text = held.original_description or held.description
    for pos, other in enumerate(incoming_batch):
        if (
            earlier_resolved is not None
            and pos in earlier_resolved
            and earlier_resolved[pos] != held.id
        ):
            continue
        other_raw = other.raw_data if isinstance(other.raw_data, dict) else {}
        if (
            other.external_id != txn_data.external_id
            and other.external_id not in excluded
            and other.amount == held.amount
            and other.type == held.type
            and (other.currency is None or other.currency == held.currency)
            and other.date in held_dates
            and other.status == held.status
            and not _eb_inferred_date_revised(held_raw, other_raw)
            and token_overlap(held_text, other.description) >= 0.9
            and not _eb_counterparties_disagree(held_raw, other_raw)
        ):
            return True
    return False


def _eb_entry_ref_of(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    ref = raw.get("entry_reference")
    return ref.strip() if isinstance(ref, str) else ""


_EbHeldExactRef = tuple[uuid.UUID, date, Optional[date], str, dict]


def _eb_active_exact_ref_holders(
    other_ref: str,
    other_date: date,
    *,
    other_status: str,
    other_raw: dict,
    turn_pos: int,
    held_exact_refs: Mapping[str, Sequence[_EbHeldExactRef]],
    replaced_ref_turns: Optional[Mapping[uuid.UUID, int]] = None,
) -> list[uuid.UUID]:
    """IDs of held rows that still carry `other_ref` within Path 4's query and
    re-key windows at `turn_pos`, are eligible for an entry of `other_status`,
    and do not contradict `other_raw`'s counterparty or merchant text (ignoring
    rows whose simulated settlement already replaced their `entry_reference`
    at an earlier turn)."""
    holders: list[uuid.UUID] = []
    for (
        held_id,
        held_date,
        held_stored_date,
        held_status,
        held_raw,
    ) in held_exact_refs.get(other_ref, ()):
        if other_status == "pending" and held_status != "pending":
            continue
        if (
            replaced_ref_turns is not None
            and held_id in replaced_ref_turns
            and replaced_ref_turns[held_id] < turn_pos
        ):
            continue
        if (
            _eb_in_path4_sql_window(held_date, other_date)
            and _eb_within_rekey_window(held_date, held_stored_date, other_date)
            and not _eb_exact_ref_contradicts(
                held_raw,
                other_raw,
                held_status=held_status,
                incoming_status=other_status,
            )
        ):
            holders.append(held_id)
    return holders


def _eb_claimant_has_higher_pool_match(
    other: TransactionData,
    other_pos: int,
    other_ref: str,
    other_raw: dict,
    *,
    claim_tier: int,
    claim_prefix_len: int = 0,
    exclude_candidate_id: uuid.UUID,
    txn_data,
    incoming_batch: Sequence[TransactionData],
    matched_incoming_ids: set[str],
    held_exact_refs: Mapping[str, Sequence[_EbHeldExactRef]],
    allow_value_date_claimants: bool,
    fetch_since: Optional[date] = None,
    earlier_resolved: Optional[Mapping[int, Optional[uuid.UUID]]],
    replaced_ref_turns: Optional[Mapping[uuid.UUID, int]] = None,
    unclaimed_candidates: Sequence[tuple[Transaction, dict, Optional[date], str]],
) -> bool:
    """Whether `other` has an uncontested held candidate that it ranks strictly
    higher than the candidate under consideration — either in a higher Path 4
    pool than `claim_tier`, or on the same date in pool 4 with a strictly
    longer shared reference prefix than `claim_prefix_len` — so `other` will
    re-key that candidate on its own turn instead of taking a weaker candidate
    from `txn_data`.

    Path 4 pool order (highest priority first):
      0: exact `entry_reference` (checked separately via `held_exact_refs`)
      1: same-date + shared reference stem (`stem_exact_matches`)
      2: value-date revision + shared reference stem (`rewritten_value_date_matches`)
      4: same-date without shared stem (`rewritten_ref_matches` fallback)
    """
    if not unclaimed_candidates or claim_tier <= 1:
        return False
    other_excluded_ids = matched_incoming_ids | {txn_data.external_id}
    for alt, alt_raw, alt_stored_date, alt_ref in unclaimed_candidates:
        if alt.id == exclude_candidate_id or alt_ref == other_ref:
            continue
        if (
            replaced_ref_turns is not None
            and alt.id in replaced_ref_turns
            and replaced_ref_turns[alt.id] < other_pos
        ):
            continue
        if (
            alt.source != "sync"
            or alt.currency != other.currency
            or alt.status != other.status
        ):
            continue
        if not (
            _eb_in_path4_sql_window(alt.date, other.date)
            and _eb_within_rekey_window(alt.date, alt_stored_date, other.date)
        ):
            continue
        alt_same_stem = _eb_same_ref_stem(alt_ref, other_ref)
        alt_prefix = _common_prefix_len(alt_ref, other_ref)
        if not alt_same_stem and (claim_tier < 4 or alt_prefix <= claim_prefix_len):
            continue
        alt_text = alt.original_description or alt.description
        if token_overlap(alt_text, other.description) < 0.9:
            continue
        if _eb_counterparties_disagree(alt_raw, other_raw):
            continue
        if _eb_exact_ref_contradicts(
            alt_raw,
            other_raw,
            held_status=alt.status,
            incoming_status=other.status,
        ):
            continue
        alt_same_date = (
            (alt.date == other.date or alt_stored_date == other.date)
            and not _eb_inferred_date_revised(alt_raw, other_raw)
        )
        alt_is_value_date = (
            alt_same_stem
            and not alt_same_date
            and claim_tier > 2
            and allow_value_date_claimants
            and alt.status == "posted"
            and _eb_within_fetch_window(alt.date, alt_stored_date, alt_raw, fetch_since)
            and _eb_has_text(alt_raw)
            and _eb_has_text(other_raw)
            and _eb_same_value_date_revision(alt_raw, other_raw)
        )
        if not alt_same_date and not alt_is_value_date:
            continue
        # Ensure no other entry in `incoming_batch` will force `other` to
        # yield `alt` on `other`'s own turn (either a strictly better claimant
        # anywhere in the remaining batch, or an earlier entry at equal rank
        # that would claim `alt` before `other` runs).
        if _eb_better_ref_claimants(
            alt,
            alt_ref,
            other,
            other_ref,
            incoming_batch,
            matched_incoming_ids=other_excluded_ids,
            held_exact_refs=held_exact_refs,
            match_value_date=alt_is_value_date,
            allow_value_date_claimants=allow_value_date_claimants,
            fetch_since=fetch_since,
            earlier_resolved=earlier_resolved,
            replaced_ref_turns=replaced_ref_turns,
        ):
            continue
        alt_dates = {alt.date} if alt_stored_date is None else {alt.date, alt_stored_date}
        earlier_rival = False
        for k_pos, earlier in enumerate(incoming_batch[:other_pos]):
            if (
                earlier_resolved is not None
                and k_pos in earlier_resolved
                and earlier_resolved[k_pos] != alt.id
            ):
                continue
            if (
                earlier.external_id == other.external_id
                or earlier.external_id in other_excluded_ids
                or earlier.amount != alt.amount
                or earlier.type != alt.type
                or earlier.currency != alt.currency
                or earlier.status != alt.status
            ):
                continue
            earlier_raw = earlier.raw_data if isinstance(earlier.raw_data, dict) else {}
            earlier_ref = earlier_raw.get("entry_reference")
            earlier_ref = earlier_ref.strip() if isinstance(earlier_ref, str) else ""
            if not earlier_ref or earlier_ref == "0":
                continue
            if not (
                _eb_in_path4_sql_window(alt.date, earlier.date)
                and _eb_within_rekey_window(alt.date, alt_stored_date, earlier.date)
            ):
                continue
            earlier_rank = (
                _eb_same_ref_stem(alt_ref, earlier_ref),
                _common_prefix_len(alt_ref, earlier_ref),
            )
            if earlier_rank < (alt_same_stem, alt_prefix):
                continue
            if token_overlap(alt_text, earlier.description) < 0.9:
                continue
            if _eb_counterparties_disagree(alt_raw, earlier_raw):
                continue
            if _eb_exact_ref_contradicts(
                alt_raw,
                earlier_raw,
                held_status=alt.status,
                incoming_status=earlier.status,
            ):
                continue
            earlier_same_date = (
                earlier.date in alt_dates
                and not _eb_inferred_date_revised(alt_raw, earlier_raw)
            )
            if alt_same_date:
                if earlier_same_date:
                    earlier_rival = True
                    break
            elif earlier_same_date or (
                _eb_has_text(earlier_raw)
                and _eb_same_value_date_revision(alt_raw, earlier_raw)
            ):
                earlier_rival = True
                break
        if not earlier_rival:
            return True
    return False


def _eb_better_ref_claimants(
    candidate: Transaction,
    candidate_ref: str,
    txn_data,
    entry_ref: str,
    incoming_batch: Sequence[TransactionData],
    *,
    matched_incoming_ids: set[str],
    held_exact_refs: Mapping[str, Sequence[_EbHeldExactRef]],
    match_value_date: bool = False,
    allow_value_date_claimants: bool = False,
    fetch_since: Optional[date] = None,
    earlier_resolved: Optional[Mapping[int, Optional[uuid.UUID]]] = None,
    replaced_ref_turns: Optional[Mapping[uuid.UUID, int]] = None,
    unclaimed_candidates: Sequence[tuple[Transaction, dict, Optional[date], str]] = (),
) -> dict[str, tuple[bool, bool, bool, int]]:
    """Unclaimed entries in `incoming_batch` that outrank `txn_data` for
    `candidate` — either by carrying `candidate`'s exact `entry_reference`, by
    matching `candidate`'s own date when `txn_data` only matched by
    `value_date`, by sharing `candidate`'s reference stem (`_eb_same_ref_stem`)
    when `txn_data` does not, or by sharing a strictly longer `entry_reference`
    prefix — mapped to each claimant's own preference rank
    `(exact_ref, same_stem, exact_date, common_prefix_len)`.

    Entries resolved by an earlier matching path (exact `external_id`, manual
    fuzzy adoption, Path 1 installment, Path 2 pending↔posted settlement, or
    Path 3 timestamp match) onto a different row never reach Path 4 and are
    excluded via `earlier_resolved` so they cannot reserve `candidate`."""
    cand_raw = candidate.raw_data if isinstance(candidate.raw_data, dict) else {}
    current_same_stem = _eb_same_ref_stem(candidate_ref, entry_ref)
    current_rank = (
        current_same_stem,
        _common_prefix_len(candidate_ref, entry_ref),
    )
    stored_date = entry_date(cand_raw)
    cand_dates = {candidate.date} if stored_date is None else {candidate.date, stored_date}
    cand_text = candidate.original_description or candidate.description
    claimants: dict[str, tuple[bool, bool, bool, int]] = {}
    for pos, other in enumerate(incoming_batch):
        if (
            earlier_resolved is not None
            and pos in earlier_resolved
            and earlier_resolved[pos] != candidate.id
        ):
            continue
        if (
            other.external_id == txn_data.external_id
            or other.external_id in matched_incoming_ids
            or other.amount != candidate.amount
            or other.type != candidate.type
            or other.currency != candidate.currency
            or other.status != candidate.status
        ):
            continue
        other_raw = other.raw_data if isinstance(other.raw_data, dict) else {}
        other_ref = other_raw.get("entry_reference")
        other_ref = other_ref.strip() if isinstance(other_ref, str) else ""
        within_window = (
            _eb_in_path4_sql_window(candidate.date, other.date)
            and _eb_within_rekey_window(candidate.date, stored_date, other.date)
        )
        if not within_window:
            continue
        exact_date_other = (
            other.date in cand_dates
            and not _eb_inferred_date_revised(cand_raw, other_raw)
        )
        if other_ref == candidate_ref:
            active_holders = _eb_active_exact_ref_holders(
                candidate_ref,
                other.date,
                other_status=other.status,
                other_raw=other_raw,
                turn_pos=pos,
                held_exact_refs=held_exact_refs,
                replaced_ref_turns=replaced_ref_turns,
            )
            # Mirror Path 4's uniqueness check: only reserve `candidate` when
            # `other` has a single compatible exact-reference target in its
            # own Path 4 query window.
            if active_holders == [candidate.id]:
                rank = (True, False, exact_date_other, len(candidate_ref))
                prev = claimants.get(other.external_id)
                if prev is None or rank > prev:
                    claimants[other.external_id] = rank
            continue
        if (
            other_ref
            and other_ref != "0"
            and _eb_active_exact_ref_holders(
                other_ref,
                other.date,
                other_status=other.status,
                other_raw=other_raw,
                turn_pos=pos,
                held_exact_refs=held_exact_refs,
                replaced_ref_turns=replaced_ref_turns,
            )
        ):
            continue
        if match_value_date and exact_date_other:
            # An unclaimed exact-date twin outranks a value-date revision match
            # only when it also shares `candidate`'s reference stem (rather
            # than an unrelated same-day sibling with a different stem).
            if not (other_ref and _eb_same_ref_stem(candidate_ref, other_ref)):
                continue
            other_same_stem = True
            other_prefix_len = _common_prefix_len(candidate_ref, other_ref)
        else:
            if not other_ref or other_ref == "0":
                continue
            other_same_stem = _eb_same_ref_stem(candidate_ref, other_ref)
            other_prefix_len = _common_prefix_len(candidate_ref, other_ref)
            other_rank = (other_same_stem, other_prefix_len)
            if other_rank <= current_rank:
                continue
            if match_value_date:
                if (
                    not _eb_has_text(other_raw)
                    or not _eb_same_value_date_revision(cand_raw, other_raw)
                    or not other_same_stem
                    or _eb_exact_ref_contradicts(
                        cand_raw,
                        other_raw,
                        held_status=candidate.status,
                        incoming_status=other.status,
                    )
                ):
                    continue
            elif not exact_date_other:
                # A revised-booking-date entry still outranks a date-only match
                # when it shares `candidate`'s reference stem (and the current
                # entry does not) and is itself eligible to re-key `candidate`
                # on a complete fetch.
                if not (
                    allow_value_date_claimants
                    and other_same_stem
                    and not current_same_stem
                    and candidate.status == "posted"
                    and _eb_within_fetch_window(
                        candidate.date, stored_date, cand_raw, fetch_since,
                    )
                    and _eb_has_text(cand_raw)
                    and _eb_has_text(other_raw)
                    and _eb_same_value_date_revision(cand_raw, other_raw)
                    and not _eb_exact_ref_contradicts(
                        cand_raw,
                        other_raw,
                        held_status=candidate.status,
                        incoming_status=other.status,
                    )
                ):
                    continue
        if token_overlap(cand_text, other.description) < 0.9:
            continue
        if _eb_counterparties_disagree(cand_raw, other_raw):
            continue
        if _eb_exact_ref_contradicts(
            cand_raw,
            other_raw,
            held_status=candidate.status,
            incoming_status=other.status,
        ):
            continue
        claim_tier = (
            1
            if (other_same_stem and exact_date_other)
            else (2 if other_same_stem else 4)
        )
        if _eb_claimant_has_higher_pool_match(
            other,
            pos,
            other_ref,
            other_raw,
            claim_tier=claim_tier,
            claim_prefix_len=other_prefix_len,
            exclude_candidate_id=candidate.id,
            txn_data=txn_data,
            incoming_batch=incoming_batch,
            matched_incoming_ids=matched_incoming_ids,
            held_exact_refs=held_exact_refs,
            allow_value_date_claimants=allow_value_date_claimants,
            fetch_since=fetch_since,
            earlier_resolved=earlier_resolved,
            replaced_ref_turns=replaced_ref_turns,
            unclaimed_candidates=unclaimed_candidates,
        ):
            continue
        rank = (False, other_same_stem, exact_date_other, other_prefix_len)
        prev = claimants.get(other.external_id)
        if prev is None or rank > prev:
            claimants[other.external_id] = rank
    return claimants


def _pick_eb_rewritten_ref_match(
    matches: Sequence[tuple[Transaction, str]],
    txn_data,
    entry_ref: str,
    incoming_batch: Sequence[TransactionData],
    *,
    matched_incoming_ids: set[str],
    held_exact_refs: Mapping[str, Sequence[_EbHeldExactRef]],
    match_value_date: bool = False,
    allow_value_date_claimants: bool = False,
    fetch_since: Optional[date] = None,
    earlier_resolved: Optional[Mapping[int, Optional[uuid.UUID]]] = None,
    replaced_ref_turns: Optional[Mapping[uuid.UUID, int]] = None,
    unclaimed_candidates: Sequence[tuple[Transaction, dict, Optional[date], str]] = (),
) -> Optional[Transaction]:
    """Choose the held row to re-key among rewritten-reference candidates.

    Prefers candidates sharing the reference stem (`_eb_same_ref_stem`), then
    those with the longest shared `entry_reference` prefix (keeping oldest-
    first order on ties). When another unclaimed entry in the same fetch
    outranks `txn_data` for one or more candidates — for example, a brand-new
    purchase arriving ahead of an existing purchase whose trailing sequence
    was re-issued, or an exact-date copy arriving after a value-date revision
    (#995) — reserve each stronger claimant's best eligible candidate first
    (by claimant preference rank, then batch order, then oldest-first) before
    picking `txn_data`'s best remaining eligible candidate (preferring
    uncontested candidates on ties), or yield when every candidate is reserved.
    """
    if not matches:
        return None

    def _rank(pair: tuple[Transaction, str]) -> tuple[bool, int]:
        _, cand_ref = pair
        return (
            _eb_same_ref_stem(cand_ref, entry_ref),
            _common_prefix_len(cand_ref, entry_ref),
        )

    if not incoming_batch:
        return max(matches, key=_rank)[0]

    batch_pos: dict[str, int] = {}
    for pos, other in enumerate(incoming_batch):
        batch_pos.setdefault(other.external_id, pos)

    uncontested_indices: set[int] = set()
    claim_edges: list[tuple[tuple[bool, bool, bool, int], int, int, str]] = []
    for cand_idx, (candidate, candidate_ref) in enumerate(matches):
        better = _eb_better_ref_claimants(
            candidate,
            candidate_ref,
            txn_data,
            entry_ref,
            incoming_batch,
            matched_incoming_ids=matched_incoming_ids,
            held_exact_refs=held_exact_refs,
            match_value_date=match_value_date,
            allow_value_date_claimants=allow_value_date_claimants,
            fetch_since=fetch_since,
            earlier_resolved=earlier_resolved,
            replaced_ref_turns=replaced_ref_turns,
            unclaimed_candidates=unclaimed_candidates,
        )
        if not better:
            uncontested_indices.add(cand_idx)
        else:
            for claimant_id, claimant_rank in better.items():
                claim_edges.append(
                    (claimant_rank, -batch_pos[claimant_id], -cand_idx, claimant_id)
                )

    claim_edges.sort(reverse=True)
    reserved_indices: set[int] = set()
    assigned_claimants: set[str] = set()
    for _, _, neg_cand_idx, claimant_id in claim_edges:
        cand_idx = -neg_cand_idx
        if claimant_id in assigned_claimants or cand_idx in reserved_indices:
            continue
        assigned_claimants.add(claimant_id)
        reserved_indices.add(cand_idx)

    remaining = [
        (cand_idx, pair)
        for cand_idx, pair in enumerate(matches)
        if cand_idx not in reserved_indices
    ]
    if remaining:
        return max(
            remaining,
            key=lambda item: (_rank(item[1]), item[0] in uncontested_indices),
        )[1][0]
    return None


async def _find_settled_eb_hold(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    live_external_ids: set[str],
    incoming_batch: Sequence[TransactionData] = (),
) -> Optional[Transaction]:
    """The pending Enable Banking hold that a booked entry settles, if unique.

    Some institutions (PayPal among them) list a card authorization as a
    pending entry and the charge as a booked entry with a different
    entry_reference, booked a day or more later. The date and reference
    both differ, so neither the pending↔posted twin nor the re-key can pair
    them, and the hold stays behind next to the charge (#1232).

    A held pending row is the booked entry's hold only when it agrees on the
    amount, currency and type, names the same merchant (`_eb_same_merchant`),
    is dated up to `_EB_HOLD_SETTLE_DAYS` before the booked entry, and has
    left the provider's feed: a hold the provider still returns is a purchase
    of its own that has not booked yet. When no hold names the merchant, a
    hold that names no merchant at all can be claimed instead (see below).
    Rows the user ignored stay as they are. More than one candidate is
    ambiguous, so none is chosen.

    Only for Enable Banking connections: `sync_connection` decides that from
    the connection's provider.
    """
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    if txn_data.status != "posted":
        return None
    if _eb_counterparty(raw) is None and _eb_remittance(raw) is None:
        return None
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            Transaction.status == "pending",
            Transaction.is_ignored.is_(False),
            Transaction.raw_data.is_not(None),
            Transaction.amount == txn_data.amount,
            Transaction.currency == txn_data.currency,
            Transaction.type == txn_data.type,
            Transaction.date >= txn_data.date - timedelta(days=_EB_HOLD_SETTLE_DAYS),
            # A hold stored before the provider read the value date keeps the
            # later booking date; its payload date is checked below.
            Transaction.date <= txn_data.date + MAX_VALUE_DATE_LEAD,
            Transaction.external_id != txn_data.external_id,
        )
    )
    gone = [
        (candidate, candidate.raw_data)
        for candidate in result.scalars()
        if candidate.external_id not in live_external_ids
        and isinstance(candidate.raw_data, dict)
        and _eb_held_by(candidate, txn_data.date)
    ]
    holds = [candidate for candidate, held in gone if _eb_same_merchant(held, raw)]
    if holds:
        return holds[0] if len(holds) == 1 else None
    # Some banks list a pending card purchase with the amount, the direction
    # and the purchase date and nothing else, so it lands as "Transaction"
    # with no payee and names no merchant to compare. Such a blank hold is
    # the one this charge settles when it is the only blank one left, and,
    # when the charge's reference starts with the purchase date, only a
    # blank hold of that date counts.
    purchase_date = _eb_purchase_date(raw, txn_data.date)
    blank_pairs = [
        (candidate, held)
        for candidate, held in gone
        if _eb_counterparty(held) is None and _eb_remittance(held) is None
    ]
    if purchase_date is not None:
        blank_pairs = [
            (candidate, held)
            for candidate, held in blank_pairs
            if entry_date(held) == purchase_date
        ]
    else:
        # The entries of a fetch are matched one at a time, so an undated
        # charge listed first would take the hold of another charge listed
        # later whose reference names that hold's date. Let the dated charge
        # settle its own hold: it is the one the reference points at.
        blank_pairs = [
            (candidate, held)
            for candidate, held in blank_pairs
            if not _eb_dated_charge_in_batch(
                held, txn_data, incoming_batch,
            )
        ]
    blank = [candidate for candidate, _ in blank_pairs]
    return blank[0] if len(blank) == 1 else None


def _eb_held_by(hold: "Transaction | _SimRow", booked_on: date) -> bool:
    """Whether `hold` was held on or before `booked_on`, within the window a
    charge settles it in.

    Its stored date decides, unless the row was stored before the provider's
    date order changed and still carries a later date: then the date its
    payload gives the entry now decides.
    """
    if hold.date <= booked_on:
        return True
    held_on = entry_date(hold.raw_data) if isinstance(hold.raw_data, dict) else None
    return (
        held_on is not None
        and booked_on - timedelta(days=_EB_HOLD_SETTLE_DAYS) <= held_on <= booked_on
    )


def _eb_dated_charge_in_batch(
    held: dict, txn_data, incoming_batch: Sequence[TransactionData],
) -> bool:
    """Whether another entry of this fetch names `held`'s date in its
    reference, so it is the charge that settles this hold and not the
    undated one being matched now."""
    held_date = entry_date(held)
    if held_date is None:
        return False
    for other in incoming_batch:
        if (
            other.external_id == txn_data.external_id
            or other.amount != txn_data.amount
            or other.currency != txn_data.currency
            or other.type != txn_data.type
            or other.status != "posted"
        ):
            continue
        other_raw = other.raw_data if isinstance(other.raw_data, dict) else {}
        if _eb_counterparty(other_raw) is None and _eb_remittance(other_raw) is None:
            continue
        if _eb_purchase_date(other_raw, other.date) == held_date:
            return True
    return False


def _eb_purchase_date(raw: dict, booked_on: date) -> Optional[date]:
    """The purchase date a booked Enable Banking card entry carries in its
    reference, if any.

    Some banks start the `reference_number` (and the first remittance line)
    of a booked card purchase with the purchase date as YYMMDD:
    "261022000000" for a purchase on 2026-10-22 booked the next day (#1232).
    The prefix is trusted only when it reads as a date up to
    `_EB_HOLD_SETTLE_DAYS` before the booking, so a reference that merely
    starts with six digits is not taken for one.
    """
    remittance = raw.get("remittance_information")
    first_line = remittance[0] if isinstance(remittance, list) and remittance else None
    for value in (raw.get("reference_number"), first_line):
        if not isinstance(value, str):
            continue
        prefix = value.strip()[:6]
        if len(prefix) != 6 or not prefix.isdigit():
            continue
        try:
            parsed = date(2000 + int(prefix[:2]), int(prefix[2:4]), int(prefix[4:]))
        except ValueError:
            continue
        if booked_on - timedelta(days=_EB_HOLD_SETTLE_DAYS) <= parsed <= booked_on:
            return parsed
    return None


@dataclass
class _SimRow:
    """Lightweight mutable copy of a stored transaction for simulating
    earlier-path resolution of remaining batch entries without touching the
    SQLAlchemy session."""

    row_id: Optional[uuid.UUID]
    external_id: Optional[str]
    source: str
    status: str
    currency: Optional[str]
    date: date
    description: str
    original_description: Optional[str]
    payee: Optional[str]
    raw_data: Optional[dict]
    is_ignored: bool
    installment_purchase_date: Optional[date]
    installment_number: Optional[int]
    total_installments: Optional[int]


def _sim_row_from_tx(tx: Transaction) -> _SimRow:
    return _SimRow(
        row_id=tx.id,
        external_id=tx.external_id,
        source=tx.source,
        status=tx.status,
        currency=tx.currency,
        date=tx.date,
        description=tx.description,
        original_description=tx.original_description,
        payee=tx.payee,
        raw_data=dict(tx.raw_data) if isinstance(tx.raw_data, dict) else None,
        is_ignored=bool(tx.is_ignored),
        installment_purchase_date=tx.installment_purchase_date,
        installment_number=tx.installment_number,
        total_installments=tx.total_installments,
    )


def _sim_row_from_incoming(txn_data: TransactionData) -> _SimRow:
    return _SimRow(
        row_id=None,
        external_id=txn_data.external_id,
        source="sync",
        status=txn_data.status,
        currency=txn_data.currency,
        date=txn_data.date,
        description=txn_data.description,
        original_description=txn_data.description,
        payee=txn_data.payee,
        raw_data=dict(txn_data.raw_data) if isinstance(txn_data.raw_data, dict) else None,
        is_ignored=False,
        installment_purchase_date=txn_data.installment_purchase_date,
        installment_number=txn_data.installment_number,
        total_installments=txn_data.total_installments,
    )


def _sim_apply_twin_match(
    sim: _SimRow,
    other: TransactionData,
    sim_by_ext: dict[str, _SimRow],
) -> None:
    """Advance a simulated stored row the way `_sync_connection` updates a
    matched `synced_dup` (status promotion, key replacement, payload merge)."""
    settles = sim.status == "pending" and other.status == "posted"
    if sim.original_description is None:
        sim.original_description = other.description
    if settles:
        sim.status = "posted"
        replace_external_id = sim.source == "sync"
    elif sim.external_id != other.external_id:
        replace_external_id = sim.source == "sync" and not (
            sim.status == "posted" and other.status == "pending"
        )
    else:
        return
    if sim.source in LOCAL_IMPORT_SOURCES:
        replace_external_id = True
    if sim.source == "sync" and sim.date.year <= 1970:
        sim.date = other.date
    if other.external_id and (replace_external_id or not sim.external_id):
        old_ext = sim.external_id
        if old_ext and sim_by_ext.get(old_ext) is sim:
            del sim_by_ext[old_ext]
        sim.external_id = other.external_id
        sim_by_ext.setdefault(other.external_id, sim)
    if other.raw_data and isinstance(other.raw_data, dict):
        if isinstance(sim.raw_data, dict):
            sim.raw_data = {**sim.raw_data, **other.raw_data}
        else:
            sim.raw_data = dict(other.raw_data)
    provider_description = (other.description or "").strip()
    if provider_description and sim.source == "sync":
        sim.original_description = provider_description
    elif provider_description and sim.original_description is None:
        sim.original_description = provider_description


def _sim_exact_twin_in_later_batch(
    held: _SimRow,
    other: TransactionData,
    later_batch: Sequence[TransactionData],
    *,
    exclude_external_ids: set[str],
) -> bool:
    """Simulated counterpart of `_eb_exact_twin_in_batch` for `_SimRow`."""
    held_raw = held.raw_data if isinstance(held.raw_data, dict) else {}
    stored_date = entry_date(held_raw)
    held_dates = {held.date} if stored_date is None else {held.date, stored_date}
    held_text = held.original_description or held.description
    for cand in later_batch:
        cand_raw = cand.raw_data if isinstance(cand.raw_data, dict) else {}
        if (
            cand.external_id != other.external_id
            and cand.external_id not in exclude_external_ids
            and cand.amount == other.amount
            and cand.type == other.type
            and cand.currency == held.currency
            and cand.date in held_dates
            and cand.status == held.status
            and not _eb_inferred_date_revised(held_raw, cand_raw)
            and token_overlap(held_text, cand.description) >= 0.9
            and not _eb_counterparties_disagree(held_raw, cand_raw)
        ):
            return True
    return False


def _sim_rekey_path4(
    sim_rows: Sequence[_SimRow],
    other: TransactionData,
    later_batch: Sequence[TransactionData],
    *,
    incoming_external_ids: set[str],
    live_external_ids: Optional[set[str]],
    fetch_since: Optional[date] = None,
) -> Optional[_SimRow]:
    """Apply Path 4's eligibility and selection rules against `sim_rows` for
    either a pending or posted incoming entry, returning the `_SimRow` that
    would be re-keyed (or `None` if Path 4 would not match)."""
    other_raw = other.raw_data if isinstance(other.raw_data, dict) else {}
    other_ref = other_raw.get("entry_reference")
    other_ref = other_ref.strip() if isinstance(other_ref, str) else ""
    if not other_ref or other_ref == "0":
        return None

    matched_ids = {
        sim.external_id
        for sim in sim_rows
        if sim.external_id and sim.external_id in incoming_external_ids
    }
    rekey_matches: list[_SimRow] = []
    late_ref_matches: list[_SimRow] = []
    rewritten_ref_matches: list[tuple[_SimRow, str]] = []
    rewritten_value_date_matches: list[tuple[_SimRow, str]] = []
    held_exact_refs: dict[str, list[tuple[_SimRow, date, Optional[date]]]] = {}

    in_window: list[tuple[_SimRow, dict, Optional[date]]] = []
    for sim in sim_rows:
        if sim.external_id == other.external_id or sim.external_id in incoming_external_ids:
            continue
        if sim.source != "sync" and sim.source not in LOCAL_IMPORT_SOURCES:
            continue
        if not isinstance(sim.raw_data, dict):
            continue
        if other.status == "pending" and sim.status != "pending":
            continue
        stored_date = entry_date(sim.raw_data)
        ref = sim.raw_data.get("entry_reference")
        if isinstance(ref, str):
            ref = ref.strip()
            if ref and ref != "0":
                held_exact_refs.setdefault(ref, []).append((sim, sim.date, stored_date))
        if not (
            _eb_in_path4_sql_window(sim.date, other.date)
            and _eb_within_rekey_window(sim.date, stored_date, other.date)
        ):
            continue
        in_window.append((sim, sim.raw_data, stored_date))

    for sim, sim_raw, stored_date in in_window:
        sim_ref = sim_raw.get("entry_reference")
        if isinstance(sim_ref, str):
            sim_ref = sim_ref.strip()
        if sim_ref == other_ref:
            if not _eb_exact_ref_contradicts(
                sim_raw,
                other_raw,
                held_status=sim.status,
                incoming_status=other.status,
            ):
                rekey_matches.append(sim)
            continue
        if (
            sim.source != "sync"
            or sim.currency != other.currency
            or sim.status != other.status
        ):
            continue
        same_date = (
            (sim.date == other.date or stored_date == other.date)
            and not _eb_inferred_date_revised(sim_raw, other_raw)
        )
        description_matches = (
            token_overlap(
                sim.original_description or sim.description,
                other.description,
            )
            >= 0.9
        )
        counterparties_disagree = _eb_counterparties_disagree(sim_raw, other_raw)
        same_value_date_revision = (
            not same_date
            and live_external_ids is not None
            and sim.status == "posted"
            and _eb_within_fetch_window(sim.date, stored_date, sim_raw, fetch_since)
            and _eb_has_text(sim_raw)
            and _eb_has_text(other_raw)
            and _eb_same_value_date_revision(sim_raw, other_raw)
        )
        if sim_ref in (None, "", "0"):
            if same_date and (
                (description_matches and not counterparties_disagree)
                or (
                    live_external_ids is not None
                    and _eb_reworded_entry(sim_raw, other_raw)
                    and not _sim_exact_twin_in_later_batch(
                        sim, other, later_batch, exclude_external_ids=matched_ids,
                    )
                )
            ):
                late_ref_matches.append(sim)
        elif (
            isinstance(sim_ref, str)
            and sim_ref
            and description_matches
            and not counterparties_disagree
            and not _eb_exact_ref_contradicts(
                sim_raw,
                other_raw,
                held_status=sim.status,
                incoming_status=other.status,
            )
        ):
            if same_date:
                rewritten_ref_matches.append((sim, sim_ref))
            elif same_value_date_revision and _eb_same_ref_stem(sim_ref, other_ref):
                rewritten_value_date_matches.append((sim, sim_ref))

    if len(rekey_matches) == 1:
        return rekey_matches[0]
    if rekey_matches:
        return None

    def _sim_pick(
        pool: Sequence[tuple[_SimRow, str]], *, match_value_date: bool = False,
    ) -> Optional[_SimRow]:
        if not pool:
            return None

        def _sim_rank(pair: tuple[_SimRow, str]) -> tuple[bool, int]:
            _, cand_ref = pair
            return (
                _eb_same_ref_stem(cand_ref, other_ref),
                _common_prefix_len(cand_ref, other_ref),
            )

        if not later_batch:
            return max(pool, key=_sim_rank)[0]

        batch_pos: dict[str, int] = {}
        for pos, nxt in enumerate(later_batch):
            batch_pos.setdefault(nxt.external_id, pos)

        def _sim_better_claimants(
            sim: _SimRow, sim_ref: str
        ) -> dict[str, tuple[bool, bool, bool, int]]:
            sim_raw = sim.raw_data if isinstance(sim.raw_data, dict) else {}
            stored_date = entry_date(sim_raw)
            sim_dates = {sim.date} if stored_date is None else {sim.date, stored_date}
            sim_text = sim.original_description or sim.description
            cur_rank = (
                _eb_same_ref_stem(sim_ref, other_ref),
                _common_prefix_len(sim_ref, other_ref),
            )
            claimants: dict[str, tuple[bool, bool, bool, int]] = {}
            for nxt in later_batch:
                if (
                    nxt.external_id == other.external_id
                    or nxt.external_id in matched_ids
                    or nxt.amount != other.amount
                    or nxt.type != other.type
                    or nxt.currency != sim.currency
                    or nxt.status != sim.status
                ):
                    continue
                nxt_raw = nxt.raw_data if isinstance(nxt.raw_data, dict) else {}
                nxt_ref = nxt_raw.get("entry_reference")
                nxt_ref = nxt_ref.strip() if isinstance(nxt_ref, str) else ""
                if not (
                    _eb_in_path4_sql_window(sim.date, nxt.date)
                    and _eb_within_rekey_window(sim.date, stored_date, nxt.date)
                ):
                    continue
                nxt_same_date = (
                    nxt.date in sim_dates
                    and not _eb_inferred_date_revised(sim_raw, nxt_raw)
                )
                if nxt_ref == sim_ref:
                    active_holders = [
                        holder
                        for holder, hd, hsd in held_exact_refs.get(sim_ref, ())
                        if (nxt.status != "pending" or holder.status == "pending")
                        and _eb_in_path4_sql_window(hd, nxt.date)
                        and _eb_within_rekey_window(hd, hsd, nxt.date)
                        and not _eb_exact_ref_contradicts(
                            holder.raw_data if isinstance(holder.raw_data, dict) else {},
                            nxt_raw,
                            held_status=holder.status,
                            incoming_status=nxt.status,
                        )
                    ]
                    if active_holders == [sim]:
                        rank = (True, False, nxt_same_date, len(sim_ref))
                        prev = claimants.get(nxt.external_id)
                        if prev is None or rank > prev:
                            claimants[nxt.external_id] = rank
                    continue
                if not nxt_ref or nxt_ref == "0":
                    continue
                if any(
                    (nxt.status != "pending" or holder.status == "pending")
                    and _eb_in_path4_sql_window(hd, nxt.date)
                    and _eb_within_rekey_window(hd, hsd, nxt.date)
                    and not _eb_exact_ref_contradicts(
                        holder.raw_data if isinstance(holder.raw_data, dict) else {},
                        nxt_raw,
                        held_status=holder.status,
                        incoming_status=nxt.status,
                    )
                    for holder, hd, hsd in held_exact_refs.get(nxt_ref, ())
                ):
                    continue
                nxt_same_stem = _eb_same_ref_stem(sim_ref, nxt_ref)
                nxt_prefix_len = _common_prefix_len(sim_ref, nxt_ref)
                nxt_rank = (nxt_same_stem, nxt_prefix_len)
                if nxt_rank <= cur_rank:
                    continue
                if match_value_date:
                    if not (
                        nxt_same_stem
                        and (
                            nxt_same_date
                            or (
                                _eb_has_text(nxt_raw)
                                and _eb_same_value_date_revision(sim_raw, nxt_raw)
                                and not _eb_exact_ref_contradicts(
                                    sim_raw,
                                    nxt_raw,
                                    held_status=sim.status,
                                    incoming_status=nxt.status,
                                )
                            )
                        )
                    ):
                        continue
                elif not nxt_same_date:
                    if not (
                        live_external_ids is not None
                        and nxt_same_stem
                        and not cur_rank[0]
                        and sim.status == "posted"
                        and _eb_within_fetch_window(
                            sim.date, stored_date, sim_raw, fetch_since,
                        )
                        and _eb_has_text(sim_raw)
                        and _eb_has_text(nxt_raw)
                        and _eb_same_value_date_revision(sim_raw, nxt_raw)
                        and not _eb_exact_ref_contradicts(
                            sim_raw,
                            nxt_raw,
                            held_status=sim.status,
                            incoming_status=nxt.status,
                        )
                    ):
                        continue
                if token_overlap(sim_text, nxt.description) < 0.9:
                    continue
                if _eb_counterparties_disagree(sim_raw, nxt_raw):
                    continue
                if _eb_exact_ref_contradicts(
                    sim_raw,
                    nxt_raw,
                    held_status=sim.status,
                    incoming_status=nxt.status,
                ):
                    continue
                rank = (False, nxt_same_stem, nxt_same_date, nxt_prefix_len)
                prev = claimants.get(nxt.external_id)
                if prev is None or rank > prev:
                    claimants[nxt.external_id] = rank
            return claimants

        uncontested_indices: set[int] = set()
        claim_edges: list[tuple[tuple[bool, bool, bool, int], int, int, str]] = []
        for cand_idx, (sim, sim_ref) in enumerate(pool):
            better = _sim_better_claimants(sim, sim_ref)
            if not better:
                uncontested_indices.add(cand_idx)
            else:
                for claimant_id, claimant_rank in better.items():
                    claim_edges.append(
                        (claimant_rank, -batch_pos[claimant_id], -cand_idx, claimant_id)
                    )

        claim_edges.sort(reverse=True)
        reserved_indices: set[int] = set()
        assigned_claimants: set[str] = set()
        for _, _, neg_cand_idx, claimant_id in claim_edges:
            cand_idx = -neg_cand_idx
            if claimant_id in assigned_claimants or cand_idx in reserved_indices:
                continue
            assigned_claimants.add(claimant_id)
            reserved_indices.add(cand_idx)

        remaining = [
            (cand_idx, pair)
            for cand_idx, pair in enumerate(pool)
            if cand_idx not in reserved_indices
        ]
        if remaining:
            return max(
                remaining,
                key=lambda item: (_sim_rank(item[1]), item[0] in uncontested_indices),
            )[1][0]
        return None

    stem_exact = [
        pair for pair in rewritten_ref_matches if _eb_same_ref_stem(pair[1], other_ref)
    ]
    if stem_exact:
        picked = _sim_pick(stem_exact)
        if picked is not None:
            return picked
    if rewritten_value_date_matches:
        picked = _sim_pick(rewritten_value_date_matches, match_value_date=True)
        if picked is not None:
            return picked
    if len(late_ref_matches) == 1:
        return late_ref_matches[0]
    if not late_ref_matches and len(rewritten_ref_matches) > len(stem_exact):
        return _sim_pick(rewritten_ref_matches)
    return None


def _sim_find_settled_eb_hold(
    sim_rows: Sequence[_SimRow],
    other: TransactionData,
    live_external_ids: set[str],
    full_batch: Sequence[TransactionData],
) -> Optional[_SimRow]:
    """Simulated counterpart of `_find_settled_eb_hold` (Path 6) against
    `sim_rows`, so an earlier entry settling a pending hold via Path 6
    promotes it before later entries check Path 2."""
    raw = other.raw_data if isinstance(other.raw_data, dict) else {}
    if other.status != "posted":
        return None
    if _eb_counterparty(raw) is None and _eb_remittance(raw) is None:
        return None
    min_d = other.date - timedelta(days=_EB_HOLD_SETTLE_DAYS)
    max_d = other.date + MAX_VALUE_DATE_LEAD
    gone = [
        (sim, sim.raw_data)
        for sim in sim_rows
        if sim.source == "sync"
        and sim.status == "pending"
        and not sim.is_ignored
        and isinstance(sim.raw_data, dict)
        and sim.currency == other.currency
        and min_d <= sim.date <= max_d
        and sim.external_id != other.external_id
        and sim.external_id not in live_external_ids
        and _eb_held_by(sim, other.date)
    ]
    holds = [sim for sim, held in gone if _eb_same_merchant(held, raw)]
    if holds:
        return holds[0] if len(holds) == 1 else None
    purchase_date = _eb_purchase_date(raw, other.date)
    blank_pairs = [
        (sim, held)
        for sim, held in gone
        if _eb_counterparty(held) is None and _eb_remittance(held) is None
    ]
    if purchase_date is not None:
        blank_pairs = [
            (sim, held)
            for sim, held in blank_pairs
            if entry_date(held) == purchase_date
        ]
    else:
        blank_pairs = [
            (sim, held)
            for sim, held in blank_pairs
            if not _eb_dated_charge_in_batch(held, other, full_batch)
        ]
    blank = [sim for sim, _ in blank_pairs]
    return blank[0] if len(blank) == 1 else None


def _eb_same_entry_day(stored: Transaction | _SimRow, txn_data) -> bool:
    """Whether a stored Enable Banking row and an incoming entry fall on the
    same day, though their dates differ.

    A row stored before the provider read the value date keeps the later
    booking date, while its payload gives the entry's date now. And one
    payload of an entry can carry only the booking date while the other
    also carries the earlier value date; both then name the same booking
    date. That fallback holds only while one of them has no date of its own:
    two purchases dated the 18th and the 19th can both book on the 20th.
    """
    stored_raw = stored.raw_data if isinstance(stored.raw_data, dict) else {}
    if entry_date(stored_raw) == txn_data.date:
        return True
    incoming_raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    if not (dated_by_booking_only(stored_raw) or dated_by_booking_only(incoming_raw)):
        return False
    booked_on = booking_date(stored_raw)
    return booked_on is not None and booked_on == booking_date(incoming_raw)


def _matches_pending_posted_twin(
    candidate: Transaction | _SimRow,
    txn_data,
    *,
    live_external_ids: Optional[set[str]],
    eb_payload_dates: bool,
) -> bool:
    """Whether `candidate` matches `txn_data` under Path 2 (pending↔posted
    twin on the same account, amount, type and day)."""
    if candidate.external_id is None or candidate.external_id == txn_data.external_id:
        return False
    if candidate.external_id.startswith("bill_charge:"):
        return False
    if candidate.status == txn_data.status:
        return False
    # A pending row the provider still returns, cancelled ones included,
    # is an entry of its own, so only one that left the feed is matched
    # by its payload dates. A fetch cut short can't tell, so it is
    # matched. A posted row stays posted, so a pending copy can still
    # fold into it while the bank lists both.
    if candidate.date != txn_data.date:
        if not eb_payload_dates:
            return False
        if not (
            txn_data.date - MAX_VALUE_DATE_LEAD
            <= candidate.date
            <= txn_data.date + MAX_VALUE_DATE_LEAD
        ):
            return False
        if not (
            (
                candidate.status != "pending"
                or live_external_ids is None
                or candidate.external_id not in live_external_ids
            )
            and _eb_same_entry_day(candidate, txn_data)
        ):
            return False
    if eb_payload_dates and _eb_names_two_parties(
        candidate.raw_data, txn_data.raw_data,
    ):
        return False
    return (
        token_overlap(
            strip_card_hold_stamp(strip_sepa_prefix(
                candidate.original_description or candidate.description or ""
            )),
            strip_card_hold_stamp(txn_data.description or ""),
            truncated=eb_payload_dates,
        )
        >= 0.7
    )


def _matches_timestamp_twin(
    candidate: Transaction | _SimRow,
    txn_data,
    raw: dict,
    *,
    posted: Any,
    transacted_at: Any,
    incoming_external_ids: set[str],
) -> bool:
    """Whether `candidate` matches `txn_data` under Path 3 (exact bank
    `posted`/`transacted_at` timestamp fingerprint)."""
    if candidate.external_id is None or candidate.external_id == txn_data.external_id:
        return False
    if candidate.external_id.startswith("bill_charge:"):
        return False
    if candidate.external_id in incoming_external_ids:
        return False
    candidate_raw = candidate.raw_data if isinstance(candidate.raw_data, dict) else {}
    candidate_descriptions = (
        candidate_raw.get("description"), candidate.payee, candidate.description,
    )
    incoming_descriptions = (
        raw.get("description"), txn_data.payee, txn_data.description,
    )
    description_matches = any(
        left and right and token_overlap(left, right) >= 0.9
        for left in candidate_descriptions
        for right in incoming_descriptions
    )
    return (
        candidate_raw.get("posted") == posted
        and candidate_raw.get("transacted_at") == transacted_at
        and description_matches
    )


async def _eb_earlier_resolved_claimants(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    remaining_batch: Sequence[TransactionData],
    *,
    full_batch: Sequence[TransactionData] = (),
    matched_incoming_ids: set[str],
    incoming_external_ids: set[str],
    live_external_ids: Optional[set[str]],
    eb_payload_dates: bool,
    fetch_since: Optional[date] = None,
    default_currency: Optional[str] = None,
) -> tuple[dict[int, Optional[uuid.UUID]], dict[uuid.UUID, int]]:
    """Simulate earlier matching paths (Pass 1 exact `external_id`, Pass 2
    manual fuzzy adoption, Path 1 installment, Path 2 pending↔posted twin,
    Path 3 timestamp match, Path 4 re-key, Path 5 local import match, and
    Path 6 hold settlement) in batch order for `remaining_batch`.

    Returns `(resolved, replaced_ref_turns)`:
    - `resolved`: position in `remaining_batch` -> matched stored row `id`
      (or `None` for a newly-inserted same-batch row) for entries that resolve
      before Path 4.
    - `replaced_ref_turns`: stored row `id` -> earliest simulated turn `pos` at
      which that row's `entry_reference` was overwritten by a simulated match.
    """
    if not remaining_batch:
        return {}, {}
    if not any(
        other.external_id != txn_data.external_id
        and other.external_id not in matched_incoming_ids
        and other.amount == txn_data.amount
        and other.type == txn_data.type
        and other.currency == txn_data.currency
        and other.status == txn_data.status
        for other in remaining_batch
    ):
        return {}, {}

    same_amt_entries = [
        (pos, other)
        for pos, other in enumerate(remaining_batch)
        if other.amount == txn_data.amount and other.type == txn_data.type
    ]
    min_date = min(other.date for _, other in same_amt_entries)
    max_date = max(other.date for _, other in same_amt_entries)
    path2_pad = MAX_VALUE_DATE_LEAD if eb_payload_dates else timedelta(0)
    date_pad = max(path2_pad, timedelta(days=3))
    has_installments = any(
        other.installment_purchase_date is not None
        and other.installment_number is not None
        and other.total_installments is not None
        for _, other in same_amt_entries
    )
    has_timestamps = any(
        isinstance(other.raw_data, dict)
        and (
            other.raw_data.get("posted") is not None
            or other.raw_data.get("transacted_at") is not None
        )
        for _, other in same_amt_entries
    )

    ext_ids_to_check = sorted(
        {other.external_id for _, other in same_amt_entries if other.external_id}
    )
    existing_by_ext: dict[str, Transaction] = {}
    for start in range(0, len(ext_ids_to_check), 500):
        chunk = ext_ids_to_check[start : start + 500]
        existing_result = await session.execute(
            select(Transaction)
            .where(
                Transaction.account_id == account_id,
                Transaction.external_id.in_(chunk),
            )
            .order_by(Transaction.created_at, Transaction.id)
        )
        for row in existing_result.scalars():
            if row.external_id:
                existing_by_ext.setdefault(row.external_id, row)

    path4_back_pad = max(date_pad, timedelta(days=3 + _EB_HOLD_SETTLE_DAYS))
    path4_fwd_pad = timedelta(days=3) + MAX_VALUE_DATE_LEAD
    pending_lookback = (
        max(date_pad, timedelta(days=_EB_HOLD_SETTLE_DAYS))
        if live_external_ids is not None
        else date_pad
    )
    source_clauses = [
        and_(
            Transaction.source == "sync",
            Transaction.date >= min_date - path4_back_pad,
            Transaction.date <= max_date + path4_fwd_pad,
        ),
        and_(
            Transaction.source == "manual",
            Transaction.external_id.is_(None),
            Transaction.date >= min_date - timedelta(days=3),
            Transaction.date <= max_date + timedelta(days=3),
        ),
        and_(
            Transaction.source.in_(LOCAL_IMPORT_SOURCES),
            Transaction.raw_data.is_not(None),
            Transaction.date >= min_date - path4_back_pad,
            Transaction.date <= max_date + path4_fwd_pad,
        ),
    ]
    if pending_lookback > path4_back_pad:
        source_clauses.append(
            and_(
                Transaction.source == "sync",
                Transaction.status == "pending",
                Transaction.date >= min_date - pending_lookback,
                Transaction.date <= max_date + path4_fwd_pad,
            )
        )
    if has_installments:
        source_clauses.append(
            and_(
                Transaction.source == "sync",
                Transaction.installment_purchase_date.is_not(None),
            )
        )
    if has_timestamps:
        source_clauses.append(
            and_(
                Transaction.source.in_(LOCAL_IMPORT_SOURCES),
                Transaction.raw_data.is_not(None),
                Transaction.date >= min_date - timedelta(days=3),
                Transaction.date <= max_date + timedelta(days=3),
            )
        )
    rows_result = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.amount == txn_data.amount,
            Transaction.type == txn_data.type,
            or_(*source_clauses),
        )
        .order_by(Transaction.created_at, Transaction.id)
    )
    db_rows = list(rows_result.scalars())

    sim_by_id: dict[uuid.UUID, _SimRow] = {}
    sim_rows: list[_SimRow] = []
    for row in db_rows:
        sim = _sim_row_from_tx(row)
        sim_by_id[row.id] = sim
        sim_rows.append(sim)

    sim_by_ext: dict[str, _SimRow] = {}
    for ext_id, row in existing_by_ext.items():
        sim = sim_by_id.get(row.id)
        if sim is None:
            sim = _sim_row_from_tx(row)
            sim_by_id[row.id] = sim
        sim_by_ext[ext_id] = sim
    for sim in sim_rows:
        if sim.external_id:
            sim_by_ext.setdefault(sim.external_id, sim)

    # A posted `txn_data` is guaranteed to exist as a posted row after its turn
    # finishes (either re-keying a held posted row or inserting a new one), so
    # a subsequent pending twin in `remaining_batch` folds into it instead of
    # inserting a synthetic pending row.
    if txn_data.status == "posted":
        txn_sim = _sim_row_from_incoming(txn_data)
        if txn_data.external_id:
            sim_by_ext.setdefault(txn_data.external_id, txn_sim)
        sim_rows.append(txn_sim)

    db_opposite_ext_ids = {
        sim.external_id
        for sim in sim_rows
        if sim.external_id and sim.status != txn_data.status
    }

    resolved: dict[int, Optional[uuid.UUID]] = {}
    replaced_ref_turns: dict[uuid.UUID, int] = {}
    claimed_local_ids: set[uuid.UUID] = set()

    def _apply_and_track(sim: _SimRow, other_entry: TransactionData, turn: int) -> None:
        old_ref = _eb_entry_ref_of(sim.raw_data)
        old_ext = sim.external_id
        _sim_apply_twin_match(sim, other_entry, sim_by_ext)
        new_ref = _eb_entry_ref_of(sim.raw_data)
        if sim.row_id is not None and old_ref and (
            new_ref != old_ref
            or (
                sim.external_id != old_ext
                and sim.external_id is not None
                and sim.external_id in incoming_external_ids
            )
        ):
            replaced_ref_turns.setdefault(sim.row_id, turn)

    for pos, other in enumerate(remaining_batch):
        same_amt = other.amount == txn_data.amount and other.type == txn_data.type
        if not same_amt and other.external_id not in db_opposite_ext_ids:
            continue

        # Pass 1: exact (account_id, external_id) match.
        existing = sim_by_ext.get(other.external_id) if other.external_id else None
        if existing is not None:
            resolved[pos] = existing.row_id
            if not existing.is_ignored:
                old_ref = _eb_entry_ref_of(existing.raw_data)
                if existing.source == "sync" and existing.date.year <= 1970:
                    existing.date = other.date
                if existing.status == "pending" and other.status == "posted":
                    existing.status = "posted"
                if other.raw_data and isinstance(other.raw_data, dict):
                    if isinstance(existing.raw_data, dict):
                        existing.raw_data = {**existing.raw_data, **other.raw_data}
                    else:
                        existing.raw_data = dict(other.raw_data)
                new_ref = _eb_entry_ref_of(existing.raw_data)
                if existing.row_id is not None and old_ref and new_ref != old_ref:
                    replaced_ref_turns.setdefault(existing.row_id, pos)
                provider_description = (other.description or "").strip()
                if provider_description and existing.source == "sync":
                    existing.original_description = provider_description
                elif provider_description and existing.original_description is None:
                    existing.original_description = provider_description
            continue

        if not same_amt:
            continue

        # Pass 2: fuzzy match against manual transactions.
        best_manual: Optional[_SimRow] = None
        best_score = 0.0
        for sim in sim_rows:
            if (
                sim.source != "manual"
                or sim.external_id is not None
                or abs((sim.date - other.date).days) > 3
            ):
                continue
            score = token_overlap(
                sim.original_description or sim.description,
                other.description,
            )
            if score > best_score:
                best_score = score
                best_manual = sim
        if best_manual is not None and best_score >= 0.6:
            resolved[pos] = best_manual.row_id
            if not best_manual.is_ignored:
                best_manual.source = "sync"
                best_manual.external_id = other.external_id
                if other.raw_data and isinstance(other.raw_data, dict):
                    best_manual.raw_data = (
                        {**best_manual.raw_data, **other.raw_data}
                        if isinstance(best_manual.raw_data, dict)
                        else dict(other.raw_data)
                    )
                if best_manual.original_description is None and other.description:
                    best_manual.original_description = other.description.strip()
                if other.external_id:
                    sim_by_ext.setdefault(other.external_id, best_manual)
            continue

        other_currency = other.currency or default_currency

        # Path 1: installment fingerprint.
        if (
            other.installment_purchase_date is not None
            and other.installment_number is not None
            and other.total_installments is not None
        ):
            inst_match = next(
                (
                    sim
                    for sim in sim_rows
                    if sim.source == "sync"
                    and (other_currency is None or sim.currency == other_currency)
                    and sim.installment_purchase_date == other.installment_purchase_date
                    and sim.installment_number == other.installment_number
                    and sim.total_installments == other.total_installments
                    and sim.external_id is not None
                    and sim.external_id != other.external_id
                    and not sim.external_id.startswith("bill_charge:")
                ),
                None,
            )
            if inst_match is not None:
                resolved[pos] = inst_match.row_id
                _apply_and_track(inst_match, other, pos)
                continue

        # Path 2: pending↔posted twin.
        twin_match = next(
            (
                sim
                for sim in sim_rows
                if sim.source == "sync"
                and (other_currency is None or sim.currency == other_currency)
                and _matches_pending_posted_twin(
                    sim,
                    other,
                    live_external_ids=live_external_ids,
                    eb_payload_dates=eb_payload_dates,
                )
            ),
            None,
        )
        if twin_match is not None:
            resolved[pos] = twin_match.row_id
            _apply_and_track(twin_match, other, pos)
            continue

        # Path 3: exact posted/transacted timestamp fingerprint.
        other_raw = other.raw_data if isinstance(other.raw_data, dict) else {}
        other_posted = other_raw.get("posted")
        other_transacted_at = other_raw.get("transacted_at")
        if other_posted is not None or other_transacted_at is not None:
            ts_match = next(
                (
                    sim
                    for sim in sim_rows
                    if (
                        sim.source == "sync"
                        or (
                            sim.source in LOCAL_IMPORT_SOURCES
                            and sim.raw_data is not None
                        )
                    )
                    and sim.status == other.status
                    and abs((sim.date - other.date).days) <= 3
                    and _matches_timestamp_twin(
                        sim,
                        other,
                        other_raw,
                        posted=other_posted,
                        transacted_at=other_transacted_at,
                        incoming_external_ids=incoming_external_ids,
                    )
                ),
                None,
            )
            if ts_match is not None:
                resolved[pos] = ts_match.row_id
                _apply_and_track(ts_match, other, pos)
                continue

        # Not resolved by any earlier path: reaches Path 4 (and may claim a
        # local import in Path 5, settle a pending hold in Path 6, or insert).
        later_batch = remaining_batch[pos + 1 :]
        if other.status == "pending" and other.status != txn_data.status:
            rekeyed = _sim_rekey_path4(
                sim_rows,
                other,
                later_batch,
                incoming_external_ids=incoming_external_ids,
                live_external_ids=live_external_ids,
                fetch_since=fetch_since,
            )
            if rekeyed is not None:
                _apply_and_track(rekeyed, other, pos)
            else:
                local_match = await find_unique_transaction_match(
                    session,
                    account_id,
                    other,
                    LOCAL_IMPORT_SOURCES,
                    unclaimed_only=True,
                    exclude_ids=claimed_local_ids,
                    exclude_external_ids=incoming_external_ids,
                )
                if local_match is not None:
                    claimed_local_ids.add(local_match.id)
                    resolved[pos] = local_match.id
                    matched_sim = sim_by_id.get(local_match.id)
                    if matched_sim is None:
                        matched_sim = _sim_row_from_tx(local_match)
                        sim_by_id[local_match.id] = matched_sim
                        sim_rows.append(matched_sim)
                    _apply_and_track(matched_sim, other, pos)
                else:
                    sim = _sim_row_from_incoming(other)
                    if other.external_id:
                        sim_by_ext.setdefault(other.external_id, sim)
                    sim_rows.append(sim)
        elif other.status == "posted":
            rekeyed = _sim_rekey_path4(
                sim_rows,
                other,
                later_batch,
                incoming_external_ids=incoming_external_ids,
                live_external_ids=live_external_ids,
                fetch_since=fetch_since,
            )
            if rekeyed is not None:
                _apply_and_track(rekeyed, other, pos)
            else:
                # Honor live Path 5 (local import match) before simulated Path 6
                # so an entry that will claim a local import row does not settle
                # a pending hold in the lookahead.
                local_match = await find_unique_transaction_match(
                    session,
                    account_id,
                    other,
                    LOCAL_IMPORT_SOURCES,
                    unclaimed_only=True,
                    exclude_ids=claimed_local_ids,
                    exclude_external_ids=incoming_external_ids,
                )
                if local_match is not None:
                    claimed_local_ids.add(local_match.id)
                    resolved[pos] = local_match.id
                    matched_sim = sim_by_id.get(local_match.id)
                    if matched_sim is None:
                        matched_sim = _sim_row_from_tx(local_match)
                        sim_by_id[local_match.id] = matched_sim
                        sim_rows.append(matched_sim)
                    _apply_and_track(matched_sim, other, pos)
                elif live_external_ids is not None:
                    settled_hold = _sim_find_settled_eb_hold(
                        sim_rows,
                        other,
                        live_external_ids,
                        full_batch or remaining_batch,
                    )
                    if settled_hold is not None:
                        _apply_and_track(settled_hold, other, pos)
                    else:
                        sim = _sim_row_from_incoming(other)
                        if other.external_id:
                            sim_by_ext.setdefault(other.external_id, sim)
                        sim_rows.append(sim)
                else:
                    sim = _sim_row_from_incoming(other)
                    if other.external_id:
                        sim_by_ext.setdefault(other.external_id, sim)
                    sim_rows.append(sim)
        else:
            sim = _sim_row_from_incoming(other)
            if other.external_id:
                sim_by_ext.setdefault(other.external_id, sim)
            if other.status != txn_data.status:
                sim_rows.append(sim)

    return resolved, replaced_ref_turns


#: How many earlier versions a row keeps.
_PREVIOUS_VERSIONS_KEPT = 5


def _remember_previous_version(transaction: Transaction, new_external_id: Optional[str]) -> None:
    """Record the id and remittance text `transaction` holds before it takes
    `new_external_id`."""
    old = transaction.external_id
    if not old or not new_external_id or old == new_external_id:
        return
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    _record_version(transaction, old, raw.get("remittance_information"))


def _record_version(transaction: Transaction, external_id: str, remittance: Any) -> None:
    """Add an id the bank may still list for `transaction`, with its text,
    to the row's `PREVIOUS_VERSIONS_KEY`."""
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    earlier = raw.get(PREVIOUS_VERSIONS_KEY)
    versions = [v for v in earlier if isinstance(v, dict)] if isinstance(earlier, list) else []
    versions.append({"external_id": external_id, "remittance": remittance})
    transaction.raw_data = {**raw, PREVIOUS_VERSIONS_KEY: versions[-_PREVIOUS_VERSIONS_KEPT:]}


def _previous_external_ids(raw: Any) -> set[str]:
    if not isinstance(raw, dict) or not isinstance(raw.get(PREVIOUS_VERSIONS_KEY), list):
        return set()
    return {
        version["external_id"]
        for version in raw[PREVIOUS_VERSIONS_KEY]
        if isinstance(version, dict) and isinstance(version.get("external_id"), str)
    }


def _eb_reference(raw: dict) -> Optional[str]:
    """The entry's bank reference, None for a missing one and for the "0"
    some banks send instead, as the provider reads it for the id."""
    reference = raw.get("entry_reference")
    if not isinstance(reference, str):
        return None
    reference = reference.strip()
    return reference if reference and reference != "0" else None


def _raw_of(row: Transaction) -> dict:
    return row.raw_data if isinstance(row.raw_data, dict) else {}


def _eb_entry_text(raw: dict, fallback: Optional[str]) -> Optional[str]:
    """The text that names who an Enable Banking entry paid or was paid by:
    its remittance, else its counterparty, else the row's description."""
    return _eb_remittance(raw) or _eb_counterparty(raw) or fallback


def _eb_label_only(raw: dict) -> bool:
    """Whether a pending entry names nobody: no counterparty, and a
    remittance that is missing or only repeats its transaction code's label
    (Nordea holds a salary as "Lønn", the label of its code). Its text says
    nothing about the merchant, so it is matched as unknown."""
    if _eb_counterparty(raw) is not None:
        return False
    remittance = _eb_remittance(raw)
    if remittance is None:
        return True
    code = raw.get("bank_transaction_code")
    label = code.get("description") if isinstance(code, dict) else None
    return isinstance(label, str) and normalize_words(label) == normalize_words(remittance)


def _eb_payload_rest(raw: dict) -> dict:
    """A payload without its reference, its remittance text and Securo's own keys."""
    return {
        key: value for key, value in raw.items()
        if key not in _EB_LATE_REF_REWRITTEN
        and key not in _SECURO_RAW_KEYS
        and value is not None
    }


def _eb_hold_settled_by(
    held: Transaction, held_raw: dict, booked_raw: dict, booked_on: date,
    live_external_ids: set[str],
) -> bool:
    """Whether the dates of a pending row allow the booked entry to settle it.

    Both carry a transaction date: it is the same. Otherwise the hold is
    dated up to `_EB_HOLD_SETTLE_DAYS` before the booking. A hold the bank
    still lists is taken only on the same transaction date (Nordea keeps
    listing a hold after it books): with dates alone it may be a second
    purchase that has not booked yet.
    """
    held_txn, booked_txn = eb_transaction_date(held_raw), eb_transaction_date(booked_raw)
    if held_txn is not None and booked_txn is not None:
        return held_txn == booked_txn
    if held.external_id in live_external_ids:
        return False
    return _eb_held_by(held, booked_on)


def _eb_scored_pair(
    stored: Transaction,
    stored_raw: dict,
    incoming_raw: dict,
    incoming_status: str,
    incoming_date: date,
    incoming_text: Optional[str],
    live_external_ids: set[str],
) -> Optional[str]:
    """How a stored row and an incoming entry of the same account, amount,
    currency and direction pair under `_find_scored_eb_twin`'s rules:
    "text" when their texts agree, "unknown" when the stored row is a hold
    that names nobody, None when they do not pair."""
    if stored.status == "posted" and incoming_status == "posted":
        if stored.external_id in live_external_ids:
            return None
        if _eb_reference(stored_raw) and _eb_reference(incoming_raw):
            # Two references are two entries; one that gained a reference is
            # Path 4's. A reworded entry has no reference to keep it apart.
            return None
        if _eb_payload_rest(stored_raw) != _eb_payload_rest(incoming_raw):
            return None
        if stored.date != incoming_date and entry_date(stored_raw) != incoming_date:
            return None
    elif stored.status == "pending" and incoming_status == "posted":
        if not _eb_hold_settled_by(
            stored, stored_raw, incoming_raw, incoming_date, live_external_ids,
        ):
            return None
        if _eb_label_only(stored_raw):
            return "unknown"
    else:
        return None
    stored_party, incoming_party = _eb_counterparty(stored_raw), _eb_counterparty(incoming_raw)
    if (
        stored_party is not None
        and incoming_party is not None
        and set(entry_text_words(stored_party)) != set(entry_text_words(incoming_party))
    ):
        # The bank named both sides, and named two parties.
        return None
    stored_text = _eb_entry_text(stored_raw, stored.original_description or stored.description)
    if stored_text is not None and stored_text == incoming_text:
        return "text"
    return "text" if entry_text_score(stored_text, incoming_text) >= ENTRY_TEXT_MATCH else None


async def _find_scored_eb_twin(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    live_external_ids: set[str],
    claimed_booked_ids: Optional[set[uuid.UUID]] = None,
    incoming_batch: Optional[Sequence[TransactionData]] = None,
) -> Optional[Transaction]:
    """The stored row an Enable Banking entry is when the bank reworded it
    or settled it under another text (#2388), if exactly one.

    The other paths need near-identical text. Some banks send one entry
    twice with texts that share little: DNB rewords a booked entry ("Visa
    100022, Nok 1457,00 Temu.Com", later "Visa, Nok 1457,00 Temu.Com"), and
    Nordea books a hold "FLYTOGET 1021104 VI OSLO NO" as "KJØPSDATO : 24.11
    FLYTOGET 1021104 VI Kortnr : ...". Each new text gets a new id, and a
    second row landed.

    Here the account, amount, currency and direction are equal, and then:

    - a booked row and a booked entry agree on the whole payload but the
      reference and the remittance text, on the same day, at most one of
      them carries a reference, and the stored id has left the feed (two
      equal payments the bank lists are two);
    - a pending row and a booked entry fall on the same transaction date, or
      the hold is dated in the settle window before the booking
      (`_eb_hold_settled_by`);

    and their texts score at least `ENTRY_TEXT_MATCH` (`entry_text_score`).
    A hold that names nobody (`_eb_label_only`) is taken only when it is the
    one row the dates allow. A pending entry the bank lists again after its
    booked entry took the row is found by the id the row kept
    (`PREVIOUS_VERSIONS_KEY`). More than one candidate is ambiguous, and so
    none is chosen, as is a row another entry of the fetch pairs with too; a row another entry of this fetch claimed is not
    claimed again. Only on complete Enable Banking fetches: the caller
    passes `live_external_ids` only then.
    """
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else None
    if raw is None:
        return None
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            Transaction.is_ignored.is_(False),
            Transaction.raw_data.is_not(None),
            Transaction.amount == txn_data.amount,
            Transaction.type == txn_data.type,
            Transaction.currency == txn_data.currency,
            Transaction.external_id != txn_data.external_id,
            Transaction.date >= txn_data.date - timedelta(days=_EB_HOLD_SETTLE_DAYS),
            Transaction.date <= txn_data.date + MAX_VALUE_DATE_LEAD,
        )
    )
    rows = [candidate for candidate in result.scalars() if isinstance(candidate.raw_data, dict)]
    if txn_data.status == "pending":
        # The booked entry that took the row may have claimed it in this same
        # fetch: a stale hold coming back claims nothing, so it may look.
        returned = [
            candidate for candidate in rows
            if candidate.status == "posted"
            and txn_data.external_id in _previous_external_ids(candidate.raw_data)
        ]
        return returned[0] if len(returned) == 1 else None
    reference = _eb_reference(raw)
    if reference and any(_eb_reference(_raw_of(candidate)) == reference for candidate in rows):
        # Rows that carry the entry's own reference are Path 4's to settle,
        # and when it found them ambiguous, no other row is taken instead.
        return None
    candidates = [
        candidate for candidate in rows
        if claimed_booked_ids is None or candidate.id not in claimed_booked_ids
    ]

    incoming_text = _eb_entry_text(raw, txn_data.description)
    paired = [
        (candidate, how)
        for candidate in candidates
        if (how := _eb_scored_pair(
            candidate, _raw_of(candidate), raw, txn_data.status, txn_data.date,
            incoming_text, live_external_ids,
        )) is not None
    ]
    if len(paired) != 1:
        return None
    match = paired[0][0]
    # Another entry of this fetch that would pair with the same row makes it
    # as ambiguous as two rows would (two equal charges booked together).
    for other in incoming_batch or ():
        other_raw = other.raw_data if isinstance(other.raw_data, dict) else None
        if (
            other is txn_data
            or other_raw is None
            or other.external_id == txn_data.external_id
            or (other.amount, other.type, other.currency, other.status)
            != (txn_data.amount, txn_data.type, txn_data.currency, txn_data.status)
        ):
            continue
        if _eb_scored_pair(
            match, _raw_of(match), other_raw, other.status, other.date,
            _eb_entry_text(other_raw, other.description), live_external_ids,
        ) is not None:
            return None
    return match


def _transaction_link_columns() -> list:
    """Every column of another table that points at a transaction, read from
    the models, so a link added later is covered too. A category suggestion
    is the assistant's, not the user's, and goes with its row."""
    columns = []
    for table in Base.metadata.sorted_tables:
        if table.name in ("transactions", "category_suggestions"):
            continue
        for key in table.foreign_keys:
            if key.column.table.name == "transactions" and key.column.name == "id":
                columns.append(key.parent)
    return columns


async def _rows_linked_anywhere(
    session: AsyncSession, transaction_ids: list[uuid.UUID],
) -> set[uuid.UUID]:
    """The rows among ``transaction_ids`` any other record points at."""
    if not transaction_ids:
        return set()
    linked: set[uuid.UUID] = set()
    for column in _transaction_link_columns():
        linked.update(
            value for value in (await session.execute(
                select(column).where(column.in_(transaction_ids))
            )).scalars()
            if value is not None
        )
    return linked


def _adopt_twin(survivor: Transaction, copy: Transaction) -> None:
    """`survivor` takes the bank's word from `copy`: its id, status and
    payload, and its text where the user left the survivor's alone. What the
    user put on the survivor stays."""
    _remember_previous_version(survivor, copy.external_id)
    raw = survivor.raw_data if isinstance(survivor.raw_data, dict) else {}
    kept = {key: raw[key] for key in _SECURO_RAW_KEYS if key in raw}
    if (
        survivor.status == "pending"
        and copy.status == "posted"
        and survivor.date != copy.date
    ):
        kept[SETTLED_HOLD_DATE_KEY] = True
    copy_raw = copy.raw_data if isinstance(copy.raw_data, dict) else {}
    survivor.raw_data = {**copy_raw, **kept}
    survivor.external_id = copy.external_id
    survivor.status = copy.status
    survivor.source_connection_id = copy.source_connection_id
    if (
        survivor.description == survivor.original_description
        and not survivor.description_is_rule_managed
    ):
        survivor.description = copy.description
    survivor.original_description = copy.original_description
    if not survivor.payee and copy.payee:
        survivor.payee, survivor.payee_id = copy.payee, copy.payee_id
    if survivor.card_masked_number is None:
        survivor.card_masked_number = copy.card_masked_number


async def _fold_stored_eb_twins(
    session: AsyncSession,
    account_id: uuid.UUID,
    live_external_ids: set[str],
    since: date,
) -> None:
    """Fold the twins earlier syncs stored before `_find_scored_eb_twin`
    existed (#2388), by the same rules, on a complete Enable Banking fetch.

    A booked row is paired with the one other row it is the twin of, and
    that row with it alone. Of a pending row and its booked row, the pending
    one goes unless the user worked on it; then it takes the booked row's id
    and payload, and the booked row goes, unless the user worked on that too.
    Of two booked rows, the one the user worked on stays, else the older,
    and it takes the id and payload of the one the bank still lists. A row
    the user hid, paired as a transfer, or that anything else points at is
    never deleted, and a pair where both rows carry the user's work is left
    as it is.
    """
    window_start = max(since, app_today() - timedelta(days=_EB_SURE_FEED_DAYS))
    rows = list((await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            Transaction.is_ignored.is_(False),
            Transaction.raw_data.is_not(None),
            Transaction.date >= window_start - timedelta(days=_EB_HOLD_SETTLE_DAYS),
        )
        .order_by(Transaction.created_at, Transaction.id)
        .with_for_update()
    )).scalars().all())
    rows = [row for row in rows if isinstance(row.raw_data, dict)]
    by_key: dict[tuple, list[Transaction]] = {}
    for row in rows:
        by_key.setdefault((row.amount, row.type, row.currency), []).append(row)

    def twins_of(booked: Transaction, group: list[Transaction]) -> list[Transaction]:
        if booked.external_id not in live_external_ids:
            return []
        text = _eb_entry_text(_raw_of(booked), booked.original_description or booked.description)
        return [
            other for other in group
            if other.id != booked.id
            # A booked row dated before the fetch may have left it only
            # because the fetch did not reach back to it.
            and (other.status == "pending" or other.date >= since)
            and booked.date - timedelta(days=_EB_HOLD_SETTLE_DAYS)
            <= other.date <= booked.date + MAX_VALUE_DATE_LEAD
            and _eb_scored_pair(
                other, _raw_of(other), _raw_of(booked), "posted", booked.date,
                text, live_external_ids,
            ) is not None
        ]

    pairs: list[tuple[Transaction, Transaction]] = []
    for group in by_key.values():
        found = {
            booked.id: twins_of(booked, group)
            for booked in group if booked.status == "posted"
        }
        claims: dict[uuid.UUID, int] = {}
        for twins in found.values():
            for twin in twins:
                claims[twin.id] = claims.get(twin.id, 0) + 1
        by_id = {row.id: row for row in group}
        for booked_id, twins in found.items():
            if len(twins) == 1 and claims[twins[0].id] == 1 and booked_id not in claims:
                pairs.append((by_id[booked_id], twins[0]))
    if not pairs:
        return

    linked = await _rows_linked_anywhere(
        session, [row.id for pair in pairs for row in pair],
    )

    def worked(row: Transaction) -> bool:
        return (
            row.id in linked
            or row.transfer_pair_id is not None
            or row.is_flagged
            # A conversion the user typed (ADR 0031) sets no edit mark.
            or row.fx_typed
            or row.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
            or _holds_user_work(row)
        )

    for live, twin in pairs:
        if twin.status == "pending":
            keep, drop = (live, twin) if not worked(twin) else (twin, live)
        else:
            keep, drop = (twin, live) if worked(twin) or not worked(live) else (live, twin)
        if worked(drop):
            continue
        if drop.exclude_from_pnl:
            # Leaving P&L is set without an edit mark, and the sync never
            # sets it: the row that stays keeps the user's choice.
            keep.exclude_from_pnl = True
        if drop.hide_from_dashboard:
            # So is hiding the row from the dashboard (#2056).
            keep.hide_from_dashboard = True
        dropped_id, dropped_text = drop.external_id, _raw_of(drop).get("remittance_information")
        await session.delete(drop)
        await session.flush()
        if keep is not live:
            _adopt_twin(keep, live)
        elif dropped_id:
            # The bank may still list the twin (Nordea lists a hold after
            # booking it): the kept row answers for its id from now on.
            _record_version(keep, dropped_id, dropped_text)


def _booked_rekey_matches_candidate(
    candidate: Transaction,
    txn_data,
    *,
    provider: Optional[str],
    default_currency: Optional[str] = None,
) -> bool:
    """Whether stored booked sync row ``candidate`` matches incoming ``txn_data``
    for Path 4b booked↔booked re-keying (ignoring external_id)."""
    if provider == "enable_banking" and txn_data.status != "posted":
        return False
    if candidate.source != "sync" or candidate.status != txn_data.status:
        return False
    if candidate.external_id and candidate.external_id.startswith("bill_charge:"):
        return False
    if candidate.amount != txn_data.amount or candidate.type != txn_data.type:
        return False
    resolved_currency = txn_data.currency or default_currency
    if resolved_currency is not None and candidate.currency != resolved_currency:
        return False
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    is_eb = provider == "enable_banking"
    if is_eb:
        candidate_raw = (
            candidate.raw_data if isinstance(candidate.raw_data, dict) else {}
        )
        incoming_cp = _eb_counterparty(raw)
        if candidate_raw:
            candidate_ref = candidate_raw.get("entry_reference")
            if isinstance(candidate_ref, str):
                candidate_ref = candidate_ref.strip()
            if candidate_ref not in (None, "", "0"):
                return False
            stored_date = entry_date(candidate_raw)
            if candidate.date != txn_data.date and stored_date != txn_data.date:
                return False
            if _eb_inferred_date_revised(candidate_raw, raw):
                return False
            candidate_cp = _eb_counterparty(candidate_raw)
            if (
                incoming_cp
                and candidate_cp
                and token_overlap(candidate_cp, incoming_cp) < 0.9
            ):
                return False
        elif candidate.date != txn_data.date:
            return False
    else:
        if candidate.date != txn_data.date:
            return False
        if (
            txn_data.payee
            and candidate.payee
            and token_overlap(candidate.payee, txn_data.payee) < 0.9
        ):
            return False
    return (
        token_overlap(
            candidate.original_description or candidate.description,
            txn_data.description,
        )
        >= 0.9
    )


def _has_eb_entry_reference(txn_data) -> bool:
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    ref = raw.get("entry_reference")
    return isinstance(ref, str) and ref.strip() not in ("", "0")


def _order_sync_batch(
    transactions_data: Sequence[TransactionData],
    provider: Optional[str],
    failover: bool = False,
) -> Sequence[TransactionData]:
    """Process reference-bearing Enable Banking entries before reference-less
    ones so Path 4a resolves and claims its stored rows before Path 4b pairs
    remaining reference-less purchases, regardless of provider payload order."""
    if provider != "enable_banking":
        # Settled entries first: one that settles a stored hold claims it before
        # the holds still pending are paired 1-to-1 with what is left.
        if failover:
            return sorted(transactions_data, key=lambda t: t.status == "pending")
        return transactions_data
    if len(transactions_data) < 2:
        return transactions_data
    with_ref = [t for t in transactions_data if _has_eb_entry_reference(t)]
    if not with_ref or len(with_ref) == len(transactions_data):
        return transactions_data
    without_ref = [t for t in transactions_data if not _has_eb_entry_reference(t)]
    return [*with_ref, *without_ref]


def _exact_booked_rekey_description(candidate: Transaction, txn_data) -> bool:
    stored = " ".join(
        (candidate.original_description or candidate.description or "").strip().lower().split()
    )
    incoming = " ".join((txn_data.description or "").strip().lower().split())
    return bool(stored) and stored == incoming


def _exact_booked_rekey_timestamp(candidate: Transaction, txn_data) -> bool:
    """Whether both rows carry matching non-empty provider timestamps
    (`posted` / `transacted_at`, matching Path 3's timestamp identity check)."""
    cand_raw = candidate.raw_data if isinstance(candidate.raw_data, dict) else {}
    inc_raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    posted = inc_raw.get("posted")
    transacted_at = inc_raw.get("transacted_at")
    if posted is None and transacted_at is None:
        return False
    return (
        cand_raw.get("posted") == posted
        and cand_raw.get("transacted_at") == transacted_at
    )


@dataclass
class _BookedRekeyComponent:
    assigned: dict[str, Transaction]
    item_ids: frozenset[str]
    cand_ids: frozenset[uuid.UUID]
    rejected: bool = False
    valid: bool = True
    consumed_items: set[str] = field(default_factory=set)
    consumed_cands: set[uuid.UUID] = field(default_factory=set)


@dataclass
class _BookedRekeyCache:
    """Per-account cache of solved Path 4b booked-rekey components for one sync batch."""

    by_item: dict[str, _BookedRekeyComponent] = field(default_factory=dict)
    by_cand: dict[uuid.UUID, _BookedRekeyComponent] = field(default_factory=dict)

    def lookup(
        self,
        external_id: str,
        claimed_booked_ids: Optional[set[uuid.UUID]],
    ) -> tuple[bool, Optional[Transaction]]:
        """Return ``(hit, matched_transaction)`` when a valid cached component covers ``external_id``."""
        comp = self.by_item.get(external_id)
        if comp is None or not comp.valid:
            return False, None
        if comp.rejected:
            return True, None
        if external_id in comp.consumed_items:
            return False, None
        cand = comp.assigned.get(external_id)
        if cand is None or cand.id in comp.consumed_cands:
            return False, None
        if claimed_booked_ids and cand.id in claimed_booked_ids:
            comp.valid = False
            return False, None
        comp.consumed_items.add(external_id)
        comp.consumed_cands.add(cand.id)
        return True, cand

    def store(
        self,
        item_ids: Sequence[str],
        cand_ids: Sequence[uuid.UUID],
        assigned: Optional[dict[str, Transaction]],
        *,
        consumed_item: Optional[str] = None,
        consumed_cand: Optional[uuid.UUID] = None,
    ) -> None:
        comp = _BookedRekeyComponent(
            assigned=assigned or {},
            item_ids=frozenset(item_ids),
            cand_ids=frozenset(cand_ids),
            rejected=assigned is None,
        )
        if consumed_item is not None and consumed_cand is not None:
            comp.consumed_items.add(consumed_item)
            comp.consumed_cands.add(consumed_cand)
        for ext_id in comp.item_ids:
            self.by_item[ext_id] = comp
        for cid in comp.cand_ids:
            self.by_cand[cid] = comp

    def invalidate(
        self,
        *,
        item_ext_id: Optional[str] = None,
        cand_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Invalidate any cached component touched by a match outside Path 4b."""
        if item_ext_id is not None:
            comp = self.by_item.get(item_ext_id)
            if comp is not None and item_ext_id not in comp.consumed_items:
                comp.valid = False
        if cand_id is not None:
            comp = self.by_cand.get(cand_id)
            if comp is not None and cand_id not in comp.consumed_cands:
                comp.valid = False


def _booked_rekey_expansion_key(
    txn_data: TransactionData,
    *,
    provider: Optional[str],
    default_currency: Optional[str],
) -> tuple[object, ...]:
    """Fields that fully determine ``_find_booked_rekey_candidates`` for one item."""
    resolved_currency = txn_data.currency or default_currency
    if provider == "enable_banking":
        raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
        return (
            txn_data.date,
            txn_data.amount,
            txn_data.type,
            resolved_currency,
            _eb_counterparty(raw),
            txn_data.description,
        )
    return (
        txn_data.status,
        txn_data.date,
        txn_data.amount,
        txn_data.type,
        resolved_currency,
        txn_data.payee,
        txn_data.description,
    )


def _min_cost_perfect_matching(
    items_list: Sequence[TransactionData],
    cands_list: Sequence[Transaction],
    edges: dict[str, set[uuid.UUID]],
    exact_edges: dict[str, set[uuid.UUID]],
    timestamp_edges: Optional[dict[str, set[uuid.UUID]]] = None,
) -> Optional[dict[str, Transaction]]:
    """Find a complete 1-to-1 assignment prioritizing exact timestamp matches
    first and exact-description matches second.

    Returns ``None`` if no complete assignment exists under ``edges``.
    Uses an O(n) fast path for uniform complete bipartite components (such as
    identical repeated debits without distinguishing timestamps) and 1-indexed
    Kuhn-Munkres (shortest augmenting path, O(n^3)) otherwise, keeping
    deterministic ``(batch_order, created_at, id)`` tie-breaking among
    equal-cost complete assignments.
    """
    n = len(items_list)
    if n == 0:
        return {}
    if all(len(edges[item.external_id]) == n for item in items_list):
        exact_counts = {len(exact_edges[item.external_id]) for item in items_list}
        ts_counts = (
            {len(timestamp_edges[item.external_id]) for item in items_list}
            if timestamp_edges is not None
            else {0}
        )
        if (exact_counts <= {0} or exact_counts <= {n}) and (
            ts_counts <= {0} or ts_counts <= {n}
        ):
            return {
                item.external_id: cand
                for item, cand in zip(items_list, cands_list, strict=True)
            }
    # Edge costs: 0 = exact timestamp + exact desc, 1 = exact timestamp,
    # 2 = exact desc only, 3 = allowed fuzzy desc. Every valid complete
    # matching has cost <= 3*n; any forbidden edge costs >= inf.
    inf = 3 * n + 2
    cost: list[list[int]] = [[0] * (n + 1)]
    for item in items_list:
        allowed = edges[item.external_id]
        exact = exact_edges[item.external_id]
        ts_match = (
            timestamp_edges[item.external_id]
            if timestamp_edges is not None
            else set()
        )
        row = [0]
        for cand in cands_list:
            if cand.id not in allowed:
                row.append(inf)
            else:
                ts_penalty = 0 if cand.id in ts_match else 2
                desc_penalty = 0 if cand.id in exact else 1
                row.append(ts_penalty + desc_penalty)
        cost.append(row)

    u = [0] * (n + 1)
    v = [0] * (n + 1)
    p = [0] * (n + 1)
    way = [0] * (n + 1)
    big = inf * (n + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [big] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = big
            j1 = 0
            row_i0 = cost[i0]
            for j in range(1, n + 1):
                if not used[j]:
                    cur = row_i0[j] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    assigned: dict[str, Transaction] = {}
    for j in range(1, n + 1):
        i = p[j]
        if cost[i][j] >= inf:
            return None
        assigned[items_list[i - 1].external_id] = cands_list[j - 1]
    return assigned


async def _resolve_booked_rekey_component(
    session: AsyncSession,
    account_id: uuid.UUID,
    target_txn: TransactionData,
    initial_candidates: list[Transaction],
    unmatched_batch: list[TransactionData],
    incoming_external_ids: set[str],
    *,
    provider: Optional[str],
    claimed_booked_ids: Optional[set[uuid.UUID]],
    default_currency: Optional[str] = None,
    source_connection_id: Optional[uuid.UUID] = None,
    allow_untagged: bool = True,
    booked_rekey_cache: Optional[_BookedRekeyCache] = None,
) -> Optional[Transaction]:
    """Resolve one-to-one Path 4b booked rekey pairings for the connected
    component containing ``target_txn``.

    Expands the bipartite component across compatible unmatched batch entries
    and unclaimed stored candidates, fails closed if an unresolved Enable
    Banking reference-bearing entry competes for any candidate or if component
    sizes disagree, and finds a complete 1-to-1 assignment whenever one exists
    while maximizing exact-description matches among complete assignments.
    """
    is_eb = provider == "enable_banking"
    if default_currency is None:
        default_currency = await session.scalar(
            select(Account.currency).where(Account.id == account_id)
        )
    eligible_items: list[TransactionData] = []
    eb_ref_items: list[TransactionData] = []
    for item in unmatched_batch:
        if item.status != target_txn.status:
            continue
        if is_eb and _has_eb_entry_reference(item):
            eb_ref_items.append(item)
        else:
            eligible_items.append(item)

    batch_order = {item.external_id: idx for idx, item in enumerate(eligible_items)}
    if target_txn.external_id not in batch_order:
        batch_order[target_txn.external_id] = len(batch_order)
        eligible_items.append(target_txn)

    comp_items: dict[str, TransactionData] = {target_txn.external_id: target_txn}
    comp_cands: dict[uuid.UUID, Transaction] = {c.id: c for c in initial_candidates}
    expanded_items: set[str] = {target_txn.external_id}
    expanded_keys: set[tuple[object, ...]] = set()
    if target_txn.external_id in incoming_external_ids:
        expanded_keys.add(
            _booked_rekey_expansion_key(
                target_txn, provider=provider, default_currency=default_currency
            )
        )

    changed = True
    while changed:
        changed = False
        cands_snapshot = list(comp_cands.values())
        for item in eligible_items:
            if item.external_id in comp_items:
                continue
            if any(
                _booked_rekey_matches_candidate(
                    cand,
                    item,
                    provider=provider,
                    default_currency=default_currency,
                )
                for cand in cands_snapshot
            ):
                comp_items[item.external_id] = item
                changed = True
        for ext_id in list(comp_items):
            if ext_id in expanded_items:
                continue
            expanded_items.add(ext_id)
            item = comp_items[ext_id]
            exp_key = _booked_rekey_expansion_key(
                item, provider=provider, default_currency=default_currency
            )
            if ext_id in incoming_external_ids and exp_key in expanded_keys:
                continue
            if ext_id in incoming_external_ids:
                expanded_keys.add(exp_key)
            item_cands = await _find_booked_rekey_candidates(
                session,
                account_id,
                item,
                incoming_external_ids,
                provider=provider,
                claimed_ids=claimed_booked_ids,
                default_currency=default_currency,
                source_connection_id=source_connection_id,
                allow_untagged=allow_untagged,
            )
            for cand in item_cands:
                if cand.id not in comp_cands:
                    comp_cands[cand.id] = cand
                    changed = True

    cands_list = sorted(
        comp_cands.values(), key=lambda c: (c.created_at, c.id)
    )
    if is_eb and eb_ref_items:
        for ref_item in eb_ref_items:
            if any(
                _booked_rekey_matches_candidate(
                    cand,
                    ref_item,
                    provider=provider,
                    default_currency=default_currency,
                )
                for cand in cands_list
            ):
                if booked_rekey_cache is not None:
                    booked_rekey_cache.store(
                        [item.external_id for item in comp_items.values()]
                        + [ref_item.external_id],
                        [cand.id for cand in cands_list],
                        None,
                    )
                return None

    items_list = sorted(
        comp_items.values(), key=lambda item: batch_order[item.external_id]
    )
    if len(items_list) != len(cands_list):
        if booked_rekey_cache is not None:
            booked_rekey_cache.store(
                [item.external_id for item in items_list],
                [cand.id for cand in cands_list],
                None,
            )
        return None

    edges: dict[str, set[uuid.UUID]] = {
        item.external_id: {
            cand.id
            for cand in cands_list
            if _booked_rekey_matches_candidate(
                cand,
                item,
                provider=provider,
                default_currency=default_currency,
            )
        }
        for item in items_list
    }
    exact_edges: dict[str, set[uuid.UUID]] = {
        item.external_id: {
            cid
            for cid in edges[item.external_id]
            if _exact_booked_rekey_description(comp_cands[cid], item)
        }
        for item in items_list
    }
    timestamp_edges: dict[str, set[uuid.UUID]] = {
        item.external_id: {
            cid
            for cid in edges[item.external_id]
            if _exact_booked_rekey_timestamp(comp_cands[cid], item)
        }
        for item in items_list
    }

    assigned = _min_cost_perfect_matching(
        items_list, cands_list, edges, exact_edges, timestamp_edges
    )
    if assigned is None:
        if booked_rekey_cache is not None:
            booked_rekey_cache.store(
                [item.external_id for item in items_list],
                [cand.id for cand in cands_list],
                None,
            )
        return None
    matched = assigned.get(target_txn.external_id)
    if booked_rekey_cache is not None:
        booked_rekey_cache.store(
            [item.external_id for item in items_list],
            [cand.id for cand in cands_list],
            assigned,
            consumed_item=target_txn.external_id if matched is not None else None,
            consumed_cand=matched.id if matched is not None else None,
        )
    return matched


async def _find_booked_rekey_candidates(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    incoming_external_ids: set[str],
    *,
    provider: Optional[str],
    claimed_ids: Optional[set[uuid.UUID]] = None,
    default_currency: Optional[str] = None,
    source_connection_id: Optional[uuid.UUID] = None,
    allow_untagged: bool = True,
) -> list[Transaction]:
    """Find stored posted sync transactions that match ``txn_data`` under another external_id or another feed."""
    is_eb = provider == "enable_banking"
    if default_currency is None and txn_data.currency is None:
        default_currency = await session.scalar(
            select(Account.currency).where(Account.id == account_id)
        )
    resolved_currency = txn_data.currency or default_currency
    date_lower = (
        txn_data.date - timedelta(days=1 + _EB_HOLD_SETTLE_DAYS)
        if is_eb
        else txn_data.date
    )
    date_upper = txn_data.date + timedelta(days=1) if is_eb else txn_data.date
    stmt = select(Transaction).where(
        Transaction.account_id == account_id,
        Transaction.source == "sync",
        Transaction.status == txn_data.status,
        Transaction.date >= date_lower,
        Transaction.date <= date_upper,
        Transaction.amount == txn_data.amount,
        Transaction.type == txn_data.type,
    )
    if source_connection_id is None:
        stmt = stmt.where(Transaction.external_id != txn_data.external_id)
    if resolved_currency is not None:
        stmt = stmt.where(Transaction.currency == resolved_currency)
    stmt = stmt.order_by(Transaction.created_at, Transaction.id)
    result = await session.execute(stmt)
    booked_matches: list[Transaction] = []
    for candidate in result.scalars():
        if claimed_ids and candidate.id in claimed_ids:
            continue
        same_feed = _tx_matches_feed(
            candidate, source_connection_id, allow_untagged=allow_untagged
        )
        if same_feed and (
            candidate.external_id == txn_data.external_id
            or candidate.external_id in incoming_external_ids
        ):
            continue
        if not _booked_rekey_matches_candidate(
            candidate,
            txn_data,
            provider=provider,
            default_currency=default_currency,
        ):
            continue
        booked_matches.append(candidate)
    return booked_matches


async def _should_defer_partial_eb_failover_booked(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    incoming_external_ids: set[str],
    *,
    default_currency: Optional[str] = None,
) -> bool:
    """True when a partial Enable Banking failover feed returns a reference-less
    booked transaction that matches an already-stored booked row under another
    UID. Deferring insertion until the first complete read lets Path 4b adopt
    the existing row cleanly instead of inserting a duplicate that exact-ID
    matching would keep forever."""
    if txn_data.status != "posted":
        return False
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    entry_ref = raw.get("entry_reference")
    if isinstance(entry_ref, str):
        entry_ref = entry_ref.strip()
    if entry_ref not in (None, "", "0"):
        return False
    return bool(
        await _find_booked_rekey_candidates(
            session,
            account_id,
            txn_data,
            incoming_external_ids,
            provider="enable_banking",
            default_currency=default_currency,
        )
    )


async def _should_defer_under_covered_failover_booked(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    incoming_external_ids: set[str],
    *,
    provider: Optional[str],
    default_currency: Optional[str] = None,
    source_connection_id: Optional[uuid.UUID] = None,
    allow_untagged: bool = True,
) -> bool:
    """True when an under-covered non-EB failover feed (e.g. a plugin payload
    fetched with a narrow incremental window before failover) returns a row
    that matches a stored row of the same status from another feed. Deferring both
    rekeying and insertion until the first full-window retry avoids binding a
    single visible copy to the wrong stored row or inserting a duplicate."""
    return bool(
        await _find_booked_rekey_candidates(
            session,
            account_id,
            txn_data,
            incoming_external_ids,
            provider=provider,
            default_currency=default_currency,
            source_connection_id=source_connection_id,
            allow_untagged=allow_untagged,
        )
    )


async def _find_synced_duplicate(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    incoming_external_ids: set[str],
    live_external_ids: Optional[set[str]] = None,
    incoming_batch: Sequence[TransactionData] = (),
    *,
    eb_payload_dates: bool = False,
    fetch_since: Optional[date] = None,
    provider: Optional[str] = None,
    allow_booked_dedup: bool = False,
    claimed_booked_ids: Optional[set[uuid.UUID]] = None,
    matched_incoming_external_ids: Optional[set[str]] = None,
    default_currency: Optional[str] = None,
    source_connection_id: Optional[uuid.UUID] = None,
    allow_untagged: bool = True,
    booked_rekey_cache: Optional[_BookedRekeyCache] = None,
) -> Optional[Transaction]:
    """Find an existing row that the incoming `txn_data` is a twin of.

    The `(account_id, external_id)` lookup only catches the case where a
    provider keeps the same id while a row's `status` flips pending→posted.
    It misses two patterns where the same logical operation comes back with
    two different external ids:

    1. The provider re-emits the operation with a new id when its state
       changes — e.g. a scheduled/pending row replaced by a posted row.
       Same account/date/amount/type with statuses differing.
    2. A credit-card installment that lands on the current bill but is also
       still scheduled against the next bill. Two different external ids
       and two different bills, but the same installment fingerprint
       `(purchase_date, number, total, amount, type)`.

    Returns the existing Transaction the caller should reuse; the caller
    decides whether to upgrade its status (pending→posted + swap external_id),
    enrich an imported row, or skip the incoming insert. Synthetic bill-charge rows
    (`bill_charge:*`) are excluded — they have their own idempotency keys.

    ``live_external_ids`` is every id the provider returned for the account
    in this fetch, pending ones included even when the connection does not
    import them. Only with it can a booked entry claim the pending hold it
    settles, since that needs to know the hold has left the feed. Pass it
    only for an Enable Banking connection, and leave it out when the fetch
    was cut short, as a partial set would make a hold the provider still
    lists look gone. ``incoming_batch`` is the fetch `txn_data` came from;
    it and ``live_external_ids`` let Path 4 match a reworded remittance text.
    ``eb_payload_dates`` lets Path 2 read an Enable Banking row's date from
    its payload; pass it only for an Enable Banking connection.
    """
    def _non_4b_match(cand: Transaction) -> Transaction:
        if booked_rekey_cache is not None:
            booked_rekey_cache.invalidate(
                item_ext_id=txn_data.external_id, cand_id=cand.id
            )
        return cand

    async def _rekey_match() -> Optional[Transaction]:
        # Path 4b: booked↔booked match when external_id rotates — for Enable
        # Banking entries lacking `entry_reference` (including holds settled up
        # to `_EB_HOLD_SETTLE_DAYS` earlier), or for non-EB providers
        # (Pluggy/plugins) during cross-connection failover/takeover where each
        # connection assigns its own transaction IDs.
        #
        # Singletons match directly; identical same-day/same-amount/same-merchant
        # groups reconcile deterministically 1-to-1 across the batch when the
        # remaining unmatched incoming count equals the remaining unmatched old
        # candidate count (failing closed on unequal or asymmetric groups).
        cache_hit = False
        if booked_rekey_cache is not None:
            cache_hit, cached_cand = booked_rekey_cache.lookup(
                txn_data.external_id, claimed_booked_ids
            )
            if cache_hit and cached_cand is not None:
                return cached_cand
        if not cache_hit:
            booked_matches = await _find_booked_rekey_candidates(
                session,
                account_id,
                txn_data,
                incoming_external_ids,
                provider=provider,
                claimed_ids=claimed_booked_ids,
                default_currency=default_currency,
                source_connection_id=source_connection_id,
                allow_untagged=allow_untagged,
            )
            if booked_matches:
                seen_batch_ids: set[str] = set()
                unmatched_batch: list[TransactionData] = []
                for item in incoming_batch:
                    if item.external_id in seen_batch_ids:
                        continue
                    seen_batch_ids.add(item.external_id)
                    if (
                        matched_incoming_external_ids
                        and item.external_id != txn_data.external_id
                        and item.external_id in matched_incoming_external_ids
                    ):
                        continue
                    unmatched_batch.append(item)
                if txn_data.external_id not in seen_batch_ids:
                    unmatched_batch.append(txn_data)

                matched_cand = await _resolve_booked_rekey_component(
                    session,
                    account_id,
                    txn_data,
                    booked_matches,
                    unmatched_batch,
                    incoming_external_ids,
                    provider=provider,
                    claimed_booked_ids=claimed_booked_ids,
                    default_currency=default_currency,
                    source_connection_id=source_connection_id,
                    allow_untagged=allow_untagged,
                    booked_rekey_cache=booked_rekey_cache,
                )
                if matched_cand is not None:
                    return matched_cand
        return None

    resolved_currency = txn_data.currency or default_currency
    if resolved_currency is None:
        resolved_currency = await session.scalar(
            select(Account.currency).where(Account.id == account_id)
        )

    # Path 1: installment fingerprint. Highly specific, so we don't require a
    # description match on top, but currency must still match what insertion
    # would store so distinct foreign-currency installments stay separate.
    if (
        txn_data.installment_purchase_date is not None
        and txn_data.installment_number is not None
        and txn_data.total_installments is not None
    ):
        path1_stmt = (
            select(Transaction)
            .where(
                Transaction.account_id == account_id,
                Transaction.source == "sync",
                Transaction.installment_purchase_date == txn_data.installment_purchase_date,
                Transaction.installment_number == txn_data.installment_number,
                Transaction.total_installments == txn_data.total_installments,
                Transaction.amount == txn_data.amount,
                Transaction.type == txn_data.type,
            )
            .order_by(Transaction.created_at, Transaction.id)
        )
        if resolved_currency is not None:
            path1_stmt = path1_stmt.where(Transaction.currency == resolved_currency)
        result = await session.execute(path1_stmt)
        for candidate in result.scalars():
            if (
                candidate.external_id == txn_data.external_id
                and _tx_matches_feed(
                    candidate, source_connection_id, allow_untagged=allow_untagged
                )
            ):
                continue
            if candidate.external_id and candidate.external_id.startswith("bill_charge:"):
                continue
            return _non_4b_match(candidate)

    # After a failover on a non-EB provider every stored row comes back under
    # the new feed's id. Pair rows of the same status 1-to-1 before Paths 2 and
    # 3, which take the first row that fits and would cross equal purchases.
    if provider != "enable_banking" and allow_booked_dedup:
        matched_cand = await _rekey_match()
        if matched_cand is not None:
            return matched_cand

    # Path 2: pending↔posted twin on the same account/date/amount/type/currency. The
    # status differential is the load-bearing signal — without it we'd risk
    # collapsing two genuinely separate transactions that happen to share a
    # day and amount. A light description-similarity check guards against
    # the residual false positive of two different merchants charging the
    # same amount the same day where one is pending and one is posted.
    # A pending row stored before #1910 still carries ING's SEPA key prefix,
    # which the booked entry no longer has; it is dropped for the comparison
    # only, so the stored text stays as it is. So is a card hold's
    # authorisation stamp (`strip_card_hold_stamp`), and on Enable Banking a
    # merchant name the hold cut short may match the booked entry's full one:
    # on a short text either was enough to fall under the threshold.
    #
    # On Enable Banking two payloads of one entry can be dated apart, by up to
    # how far a value date may precede its booking date: see
    # `_eb_same_entry_day`.
    same_date = Transaction.date == txn_data.date
    if eb_payload_dates:
        same_date = Transaction.date.between(
            txn_data.date - MAX_VALUE_DATE_LEAD, txn_data.date + MAX_VALUE_DATE_LEAD,
        )
    path2_stmt = (
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            same_date,
            Transaction.amount == txn_data.amount,
            Transaction.type == txn_data.type,
            Transaction.status != txn_data.status,
        )
        .order_by(Transaction.created_at, Transaction.id)
    )
    if resolved_currency is not None:
        path2_stmt = path2_stmt.where(Transaction.currency == resolved_currency)
    result = await session.execute(path2_stmt)
    for candidate in result.scalars():
        if (
            candidate.external_id == txn_data.external_id
            and _tx_matches_feed(
                candidate, source_connection_id, allow_untagged=allow_untagged
            )
        ):
            continue
        if candidate.external_id and candidate.external_id.startswith("bill_charge:"):
            continue
        # A pending row the provider still returns, cancelled ones included,
        # is an entry of its own, so only one that left the feed is matched
        # by its payload dates. A fetch cut short can't tell, so it is
        # matched. A posted row stays posted, so a pending copy can still
        # fold into it while the bank lists both.
        if candidate.date != txn_data.date and not (
            (
                candidate.status != "pending"
                or live_external_ids is None
                or candidate.external_id not in live_external_ids
            )
            and _eb_same_entry_day(candidate, txn_data)
        ):
            continue
        if provider == "enable_banking" and _eb_names_two_parties(
            candidate.raw_data, txn_data.raw_data,
        ):
            # The bank names two different parties: two purchases, however
            # alike the rest of their texts read ("CARD PAYMENT").
            continue
        if token_overlap(
            strip_card_hold_stamp(strip_sepa_prefix(
                candidate.original_description or candidate.description or ""
            )),
            strip_card_hold_stamp(txn_data.description or ""),
            # Only Enable Banking holds are known to cut the merchant's name.
            truncated=provider == "enable_banking",
        ) >= 0.7:
            return _non_4b_match(candidate)

    # Path 3: exact posted/transacted timestamp fingerprint. Some SimpleFIN
    # bridges re-key already-posted rows on later pulls, so status does not
    # differ. The raw bank timestamps plus same account/date/amount/type and a
    # near-identical description are specific enough to collapse the re-keyed
    # row while avoiding broad same-day/same-amount merchant dedupe.
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    posted = raw.get("posted")
    transacted_at = raw.get("transacted_at")
    if posted is not None or transacted_at is not None:
        path3_stmt = (
            select(Transaction)
            .where(
                Transaction.account_id == account_id,
                or_(
                    Transaction.source == "sync",
                    (
                        Transaction.source.in_(LOCAL_IMPORT_SOURCES)
                        & Transaction.raw_data.is_not(None)
                    ),
                ),
                Transaction.date >= txn_data.date - timedelta(days=3),
                Transaction.date <= txn_data.date + timedelta(days=3),
                Transaction.amount == txn_data.amount,
                Transaction.type == txn_data.type,
                Transaction.status == txn_data.status,
            )
            .order_by(Transaction.created_at, Transaction.id)
        )
        if resolved_currency is not None:
            path3_stmt = path3_stmt.where(Transaction.currency == resolved_currency)
        result = await session.execute(path3_stmt)
        for candidate in result.scalars():
            if candidate.external_id and candidate.external_id.startswith("bill_charge:"):
                continue
            same_feed = _tx_matches_feed(
                candidate, source_connection_id, allow_untagged=allow_untagged
            )
            if same_feed and (
                candidate.external_id == txn_data.external_id
                or candidate.external_id in incoming_external_ids
            ):
                continue
            candidate_raw = candidate.raw_data if isinstance(candidate.raw_data, dict) else {}
            candidate_descriptions = (
                candidate_raw.get("description"), candidate.payee, candidate.description,
            )
            incoming_descriptions = (
                raw.get("description"), txn_data.payee, txn_data.description,
            )
            description_matches = any(
                left and right and token_overlap(left, right) >= 0.9
                for left in candidate_descriptions
                for right in incoming_descriptions
            )
            if (
                candidate_raw.get("posted") == posted
                and candidate_raw.get("transacted_at") == transacted_at
                and description_matches
            ):
                return _non_4b_match(candidate)

    # Path 4: Enable Banking re-key. Its id hashes the entry_reference with
    # the payload, so a richer remittance text or a settled date on a later
    # fetch changes the id of a row we already hold. The reference is not
    # unique on its own (#753), so it must also agree on amount and type
    # within a few days, and the old id must have dropped out of this batch:
    # a sibling sharing the reference that is still returned is its own
    # transaction. More than one candidate is ambiguous, so none is chosen.
    # A pending fetch never takes over a booked row.
    #
    # Some institutions return a booked row with no entry_reference on the day
    # it books and fill one in ("2026-11-03.1") on a later fetch. The first
    # copy was keyed by the payload fingerprint and the second by the
    # reference, so the held row carries no reference to compare. Such a row
    # is the same transaction only when it is a synced row that also agrees on
    # the currency, date, status and description, no row holding the reference
    # itself competes, and it is the single candidate: two identical purchases
    # on one day are ambiguous, and picking one would hang its category and
    # notes on the other. Some banks also reword the remittance text when they
    # fill in the reference; such a row matches when the rest of its payload is
    # unchanged (`_eb_reworded_entry`), the fetch was complete, and no other
    # entry of the fetch matches it by description (`_eb_exact_twin_in_batch`).
    # Known gap: a held row the bank deleted, next to a new entry that agrees
    # on every field and on the ending of its text, is still taken for it.
    #
    # A row that took over the pending hold it settled (Path 6) keeps the
    # hold's date, up to `_EB_HOLD_SETTLE_DAYS` before the booking. It is
    # compared by the date its stored booked payload carries as well, so a
    # later change to that payload still re-keys it.
    #
    # Some institutions re-issue the reference itself: Bankinter sends a new
    # tail for every entry of the last weeks on each fetch (#612), and
    # Santander PT rotates the trailing sequence while occasionally revising
    # `booking_date` on a booked entry whose `value_date` stays fixed (#995),
    # so the id the held row was stored under never comes back. Such a row is
    # the same transaction when both agree on the account, date (or on a
    # complete fetch, a shared `value_date` for a booked entry without
    # conflicting `transaction_date` and tied by a shared `entry_reference`
    # stem), amount, direction, currency, status, merchant text and
    # counterparty (when both payloads name one), and the held id is absent
    # from this fetch. Enable Banking's `transaction_id` is only a detail
    # lookup key that can change between fetches and is not guaranteed unique,
    # so it is never used as a cross-fetch anchor or veto. When two identical
    # purchases are held at once, candidates sharing the reference stem win
    # first, then the longest `entry_reference` prefix (oldest-first on ties),
    # and an unclaimed exact-date or stronger-claimant twin in the same fetch
    # is not stolen by a weaker match.
    entry_ref = raw.get("entry_reference")
    entry_ref = entry_ref.strip() if isinstance(entry_ref, str) else ""
    if entry_ref and entry_ref != "0":
        remaining_batch = _remaining_batch_after(incoming_batch, txn_data)
        query_dates = [txn_data.date] + [
            other.date
            for other in remaining_batch
            if other.amount == txn_data.amount and other.type == txn_data.type
        ]
        min_query_date = min(query_dates)
        max_query_date = max(query_dates)
        statement = select(Transaction).where(
            Transaction.account_id == account_id,
            or_(
                Transaction.source == "sync",
                Transaction.source.in_(LOCAL_IMPORT_SOURCES),
            ),
            Transaction.raw_data.is_not(None),
            Transaction.date
            >= min_query_date - timedelta(days=3 + _EB_HOLD_SETTLE_DAYS),
            # A row stored before the provider read the value date keeps the
            # booking date, up to `MAX_VALUE_DATE_LEAD` after the date its
            # payload gives; that payload date is checked below. Span every
            # remaining same-amount entry so exact-reference reservation sees
            # the same holder set each later claimant's own query will see.
            Transaction.date
            <= max_query_date + timedelta(days=3) + MAX_VALUE_DATE_LEAD,
            Transaction.amount == txn_data.amount,
            Transaction.type == txn_data.type,
            Transaction.external_id != txn_data.external_id,
        )
        if txn_data.status == "pending":
            statement = statement.where(Transaction.status == "pending")
        # Oldest first: when two identical purchases are held, the first entry
        # of a fetch takes the older row and leaves the other one for the next.
        statement = statement.order_by(Transaction.created_at, Transaction.id)
        result = await session.execute(statement)
        candidates = list(result.scalars())
        matched_incoming_ids = {
            candidate.external_id
            for candidate in candidates
            if candidate.external_id and candidate.external_id in incoming_external_ids
        }
        earlier_state: Optional[tuple[dict[int, Optional[uuid.UUID]], dict[uuid.UUID, int]]] = None

        async def _get_earlier_state() -> tuple[dict[int, Optional[uuid.UUID]], dict[uuid.UUID, int]]:
            nonlocal earlier_state
            if earlier_state is None:
                earlier_state = await _eb_earlier_resolved_claimants(
                    session,
                    account_id,
                    txn_data,
                    remaining_batch,
                    full_batch=incoming_batch,
                    matched_incoming_ids=matched_incoming_ids,
                    incoming_external_ids=incoming_external_ids,
                    live_external_ids=live_external_ids,
                    eb_payload_dates=eb_payload_dates,
                    fetch_since=fetch_since,
                    default_currency=default_currency,
                )
            return earlier_state

        in_window_candidates: list[tuple[Transaction, dict, Optional[date]]] = []
        held_exact_refs: dict[str, list[_EbHeldExactRef]] = {}
        unclaimed_candidates: list[tuple[Transaction, dict, Optional[date], str]] = []
        for candidate in candidates:
            if candidate.external_id in incoming_external_ids:
                continue
            if not isinstance(candidate.raw_data, dict):
                continue
            stored_date = entry_date(candidate.raw_data)
            ref = candidate.raw_data.get("entry_reference")
            if isinstance(ref, str):
                ref = ref.strip()
                if ref and ref != "0":
                    held_exact_refs.setdefault(ref, []).append(
                        (
                            candidate.id,
                            candidate.date,
                            stored_date,
                            candidate.status,
                            candidate.raw_data,
                        )
                    )
                    unclaimed_candidates.append(
                        (candidate, candidate.raw_data, stored_date, ref)
                    )
            if not (
                _eb_in_path4_sql_window(candidate.date, txn_data.date)
                and _eb_within_rekey_window(candidate.date, stored_date, txn_data.date)
            ):
                continue
            in_window_candidates.append((candidate, candidate.raw_data, stored_date))
        rekey_matches = []
        late_ref_matches = []
        rewritten_ref_matches: list[tuple[Transaction, str]] = []
        rewritten_value_date_matches: list[tuple[Transaction, str]] = []
        for candidate, candidate_raw, stored_date in in_window_candidates:
            candidate_ref = candidate_raw.get("entry_reference")
            if isinstance(candidate_ref, str):
                candidate_ref = candidate_ref.strip()
            if candidate_ref == entry_ref:
                if not _eb_exact_ref_contradicts(
                    candidate_raw,
                    raw,
                    held_status=candidate.status,
                    incoming_status=txn_data.status,
                ):
                    rekey_matches.append(candidate)
                continue
            if (
                candidate.source != "sync"
                or candidate.currency != txn_data.currency
                or candidate.status != txn_data.status
            ):
                continue
            # A row stored before the provider preferred the transaction
            # date keeps the booking date it was given. Its payload still
            # names the entry's date, so it is adopted rather than
            # imported a second time. When the date was inferred from
            # `value_date`/`booking_date` and `booking_date` itself was
            # revised, route through the guarded value-date revision path
            # instead; an unchanged explicit `transaction_date` stays on the
            # same-day path even without a `value_date`.
            same_date = (
                (
                    candidate.date == txn_data.date
                    or stored_date == txn_data.date
                )
                and not _eb_inferred_date_revised(candidate_raw, raw)
            )
            description_matches = (
                token_overlap(
                    candidate.original_description or candidate.description,
                    txn_data.description,
                )
                >= 0.9
            )
            counterparties_disagree = _eb_counterparties_disagree(
                candidate_raw, raw,
            )
            same_value_date_revision = (
                not same_date
                and live_external_ids is not None
                and candidate.status == "posted"
                and _eb_within_fetch_window(
                    candidate.date, stored_date, candidate_raw, fetch_since,
                )
                and _eb_has_text(candidate_raw)
                and _eb_has_text(raw)
                and _eb_same_value_date_revision(candidate_raw, raw)
            )
            if candidate_ref in (None, "", "0"):
                if same_date and (
                    (description_matches and not counterparties_disagree)
                    or (
                        live_external_ids is not None
                        and _eb_reworded_entry(candidate_raw, raw)
                        and not _eb_exact_twin_in_batch(
                            candidate,
                            txn_data,
                            remaining_batch,
                            exclude_external_ids=matched_incoming_ids,
                            earlier_resolved=(await _get_earlier_state())[0],
                        )
                    )
                ):
                    late_ref_matches.append(candidate)
            elif (
                isinstance(candidate_ref, str)
                and candidate_ref
                and description_matches
                and not counterparties_disagree
                and not _eb_exact_ref_contradicts(
                    candidate_raw,
                    raw,
                    held_status=candidate.status,
                    incoming_status=txn_data.status,
                )
            ):
                if same_date:
                    rewritten_ref_matches.append((candidate, candidate_ref))
                elif same_value_date_revision and _eb_same_ref_stem(
                    candidate_ref, entry_ref
                ):
                    rewritten_value_date_matches.append((candidate, candidate_ref))
        if len(rekey_matches) == 1:
            return _non_4b_match(rekey_matches[0])
        if not rekey_matches:
            allow_value_date = live_external_ids is not None
            # Prefer a candidate tied by a shared reference stem across both
            # exact-date and revised-booking-date pools before falling back to
            # unanchored date-only matches.
            stem_exact_matches = [
                pair
                for pair in rewritten_ref_matches
                if _eb_same_ref_stem(pair[1], entry_ref)
            ]
            if stem_exact_matches:
                earlier_resolved_map, replaced_ref_turns = await _get_earlier_state()
                picked = _pick_eb_rewritten_ref_match(
                    stem_exact_matches,
                    txn_data,
                    entry_ref,
                    remaining_batch,
                    matched_incoming_ids=matched_incoming_ids,
                    held_exact_refs=held_exact_refs,
                    allow_value_date_claimants=allow_value_date,
                    fetch_since=fetch_since,
                    earlier_resolved=earlier_resolved_map,
                    replaced_ref_turns=replaced_ref_turns,
                    unclaimed_candidates=unclaimed_candidates,
                )
                if picked is not None:
                    return _non_4b_match(picked)
            if rewritten_value_date_matches:
                earlier_resolved_map, replaced_ref_turns = await _get_earlier_state()
                picked = _pick_eb_rewritten_ref_match(
                    rewritten_value_date_matches,
                    txn_data,
                    entry_ref,
                    remaining_batch,
                    matched_incoming_ids=matched_incoming_ids,
                    held_exact_refs=held_exact_refs,
                    match_value_date=True,
                    allow_value_date_claimants=allow_value_date,
                    fetch_since=fetch_since,
                    earlier_resolved=earlier_resolved_map,
                    replaced_ref_turns=replaced_ref_turns,
                    unclaimed_candidates=unclaimed_candidates,
                )
                if picked is not None:
                    return _non_4b_match(picked)
            if len(late_ref_matches) == 1:
                return _non_4b_match(late_ref_matches[0])
            if (
                not late_ref_matches
                and len(rewritten_ref_matches) > len(stem_exact_matches)
            ):
                earlier_resolved_map, replaced_ref_turns = await _get_earlier_state()
                picked = _pick_eb_rewritten_ref_match(
                    rewritten_ref_matches,
                    txn_data,
                    entry_ref,
                    remaining_batch,
                    matched_incoming_ids=matched_incoming_ids,
                    held_exact_refs=held_exact_refs,
                    allow_value_date_claimants=allow_value_date,
                    fetch_since=fetch_since,
                    earlier_resolved=earlier_resolved_map,
                    replaced_ref_turns=replaced_ref_turns,
                    unclaimed_candidates=unclaimed_candidates,
                )
                if picked is not None:
                    return _non_4b_match(picked)
    elif (
        provider == "enable_banking"
        and txn_data.status == "posted"
        and live_external_ids is not None
    ):
        matched_cand = await _rekey_match()
        if matched_cand is not None:
            return matched_cand

    # Path 5: local import history from before the account was connected.
    # Posting lag and statement exports can shift the date or shorten the
    # merchant description, so accept only one exact normalized merchant/payee.
    local_match = await find_unique_transaction_match(
        session,
        account_id,
        txn_data,
        LOCAL_IMPORT_SOURCES,
        unclaimed_only=True,
        exclude_external_ids=incoming_external_ids,
    )
    if local_match is not None:
        return _non_4b_match(local_match)
    if live_external_ids is None:
        return None

    # Path 6: Enable Banking hold settled under a new reference and date, see
    # `_find_settled_eb_hold`. Last, so it never takes a row another path
    # would have matched. Only Enable Banking syncs pass `live_external_ids`.
    settled_hold = await _find_settled_eb_hold(
        session, account_id, txn_data, live_external_ids, incoming_batch,
    )
    if settled_hold is not None:
        return _non_4b_match(settled_hold)

    # Path 7: an Enable Banking entry the bank reworded or settled under
    # another text (#2388), see `_find_scored_eb_twin`. After every other
    # path, so it only takes a row none of them would.
    scored_twin = await _find_scored_eb_twin(
        session, account_id, txn_data, live_external_ids, claimed_booked_ids,
        incoming_batch,
    )
    return _non_4b_match(scored_twin) if scored_twin is not None else None


def _relink_bill(
    transaction: Transaction,
    txn_data,
    account: Account,
    bills_by_external_id: dict[str, CreditCardBill],
) -> None:
    """Point a synced row at the bill the provider says it lands in.

    A manual cycle override (effective_bill_date) wins: bill_id and
    effective_date stay as the user set them.
    """
    if not txn_data.bill_external_id or transaction.effective_bill_date is not None:
        return
    bill = bills_by_external_id.get(txn_data.bill_external_id)
    if bill is not None and transaction.bill_id != bill.id:
        transaction.bill_id = bill.id
        apply_effective_date(transaction, account, bill_due_date=bill.due_date)


# Card purchases post within a bill cycle or two. A row still pending after
# this is one the provider keeps pending, and counting it would widen every sync.
_PENDING_REREAD_WINDOW = timedelta(days=90)

# A row can post on an earlier date than it had while pending: Itaú dates a
# scheduled installment on the bill's due day (the 15th) and the posted charge
# on the day it lands in the bill, the 9th of the month before. The re-read
# starts this far back so it still returns them; the widest gap seen is 37 days.
_PENDING_REREAD_LOOKBACK = timedelta(days=45)

# Rows older than the window can still post: a first sync may get the whole
# history as PENDING and see it corrected later. Once per interval, a
# connection's re-read also covers them. Some rows stay pending at the provider
# for good, so this is not done on every sync.
_PENDING_CATCH_UP_INTERVAL = timedelta(days=30)
PENDING_CATCH_UP_KEY = "pending_catch_up_at"


def _pending_catch_up_due(settings: Optional[dict], now: datetime) -> bool:
    value = (settings or {}).get(PENDING_CATCH_UP_KEY)
    if not isinstance(value, str):
        return True
    try:
        last_catch_up = datetime.fromisoformat(value)
    except ValueError:
        return True
    if last_catch_up.tzinfo is None:
        return True
    return now - last_catch_up >= _PENDING_CATCH_UP_INTERVAL


async def _unseen_pending_dates(
    session: AsyncSession,
    account_id: uuid.UUID,
    seen_external_ids: set[str],
    *,
    include_old: bool = False,
) -> dict[str, date]:
    """Pending synced rows the provider did not return, by external id.

    Future-dated rows are skipped (scheduled installments are pending by
    design), and so are ignored rows, which sync never changes. Rows older
    than the window are only included with ``include_old`` (the catch-up).
    """
    today = app_today()
    conditions = [
        Transaction.account_id == account_id,
        Transaction.source == "sync",
        Transaction.status == "pending",
        Transaction.is_ignored.is_(False),
        Transaction.date <= today,
    ]
    if not include_old:
        conditions.append(Transaction.date >= today - _PENDING_REREAD_WINDOW)
    result = await session.execute(
        select(Transaction.external_id, Transaction.date).where(*conditions)
    )
    return {
        external_id: tx_date
        for external_id, tx_date in result.all()
        if external_id not in seen_external_ids
    }


async def _promote_settled_pending(
    session: AsyncSession,
    account: Account,
    txn_data,
    incoming_external_ids: set[str],
    unseen_pending: dict[str, date],
    bills_by_external_id: dict[str, CreditCardBill],
    known_linked_card_numbers: dict[uuid.UUID, set[str]],
) -> Optional[str]:
    """Mark the pending row a posted `txn_data` settles as posted.

    Only for the re-read by date, which also returns rows the user deleted or
    merged long ago, so this never inserts or merges. The twin match has no
    date bound, so only the rows the re-read was issued for are promoted.

    Returns the promoted row's external id, or None when nothing changed.
    """
    existing = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account.id,
            Transaction.external_id == txn_data.external_id,
        )
        .order_by(Transaction.created_at)
    )
    transaction = existing.scalars().first()
    rekeyed = transaction is None
    if rekeyed:
        transaction = await _find_synced_duplicate(
            session, account.id, txn_data, incoming_external_ids
        )
    if (
        transaction is None
        or transaction.source != "sync"
        or transaction.status != "pending"
        or transaction.is_ignored
        or transaction.external_id not in unseen_pending
    ):
        return None
    manual_description = await read_description_is_manual(session, transaction)
    transaction.status = "posted"
    linked_payee_id = await _refresh_twin_payee(session, transaction, txn_data)
    _merge_sync_metadata(transaction, txn_data, replace_external_id=rekeyed)
    await _refresh_account_charge(
        session, transaction, txn_data, account_currency=account.currency
    )
    await apply_rules_to_settled_transaction(
        session, account.user_id, transaction, manual_description=manual_description,
        synced_payee_id=linked_payee_id,
    )
    _relink_bill(transaction, txn_data, account, bills_by_external_id)
    await _follow_posted_recurring(session, transaction, txn_data)
    await _remember_linked_card(
        session, account, txn_data.card_masked_number, known_linked_card_numbers
    )
    return transaction.external_id


def _provider_date(tx: Transaction) -> Optional[date]:
    """The date the provider gave a row, from its payload, when it has one."""
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
    value = raw.get("date")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


#: Days between a scheduled payment's date and the debit that pays it. A due
#: date on a weekend or a holiday is paid on the next business day.
_SCHEDULED_SETTLE_DAYS = 5


async def _drop_settled_scheduled_pending(
    session: AsyncSession,
    account_id: uuid.UUID,
    connection_id: uuid.UUID,
    reread_from: date,
    gone_external_ids: set[str],
    returned_posted: dict[str, TransactionData],
    settled_external_ids: set[str],
) -> None:
    """Delete the pending rows the provider dropped once a posted debit paid them.

    Itaú lists a scheduled loan installment through Pluggy as a pending row,
    then reports the debit that pays it as a new posted row, with another id
    and another text, and the pending one leaves the feed (#1735). Both
    stayed, so the installment counted twice. Pluggy removes a scheduled
    payment from the feed only when it is paid or cancelled, so a row in
    ``gone_external_ids`` (absent from a re-read by date that covered it)
    goes when exactly one row the provider returned as posted this sync has its
    amount, direction and currency within a few days, and no other gone row
    fits that posted row. Anything less certain stays. Rows the user worked
    on (flagged, a typed conversion included) and rows any other record
    points at stay as well, as in the twin cleanup. A posted row is compared
    by what the provider returned for it now, not by what is stored, which a
    revision of an older row does not update. Only rows of this connection's
    feed (or untagged ones) are judged: another feed's absence proves nothing
    here. A pending row the provider still lists also claims a debit that
    fits it, so one debit never pays two equal installments across syncs, and
    so does a pending row the same debit settled this sync
    (``settled_external_ids``). A row whose provider date (in ``raw_data``)
    is before ``reread_from`` was never asked for, so its absence proves
    nothing: the stored date can be later, as for a card installment; such a
    row, like one of another feed, still claims a debit that fits it. Only
    debits are judged: a scheduled payment leaves the account.
    """
    if not gone_external_ids or not returned_posted:
        return
    this_feed = or_(
        Transaction.source_connection_id == connection_id,
        Transaction.source_connection_id.is_(None),
    )
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            Transaction.status == "pending",
            # A scheduled payment is paid by a debit (#1735); a credit that
            # left the feed is not judged here.
            Transaction.type == "debit",
            Transaction.is_ignored.is_(False),
            Transaction.external_id.in_(gone_external_ids),
            this_feed,
        )
        .with_for_update()
        # The checks below read what the user saved, not a stale copy.
        .execution_options(populate_existing=True)
    )
    pending = [
        tx for tx in result.scalars().all()
        if (_provider_date(tx) or tx.date) >= reread_from
    ]
    if not pending:
        return
    window = timedelta(days=_SCHEDULED_SETTLE_DAYS)
    first = min(tx.date for tx in pending) - window
    last = max(tx.date for tx in pending) + window
    near = {
        ext_id: data for ext_id, data in returned_posted.items()
        if first <= data.date <= last
    }
    if not near:
        return
    # Every other pending row near those debits is a rival for the same debit:
    # one still listed, and also a gone one left out above (another feed, or
    # dated by the provider before the re-read), whose claim still stands.
    rivals = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.source == "sync",
                Transaction.status == "pending",
                Transaction.is_ignored.is_(False),
                Transaction.id.not_in([tx.id for tx in pending]),
                Transaction.date >= min(data.date for data in near.values()) - window,
                Transaction.date <= max(data.date for data in near.values()) + window,
            )
        )
    ).scalars().all()
    # Only a debit stored as a posted sync row of this feed can be the payer;
    # its values come from the payload. Every returned debit still counts
    # toward ambiguity.
    stored_currency = {
        ext_id: currency
        for ext_id, currency in (
            await session.execute(
                select(Transaction.external_id, Transaction.currency).where(
                    Transaction.account_id == account_id,
                    Transaction.source == "sync",
                    Transaction.status == "posted",
                    Transaction.is_ignored.is_(False),
                    Transaction.external_id.in_(near),
                    this_feed,
                )
            )
        ).all()
    }
    # A debit that already settled a pending row this sync paid that one.
    claims: dict[str, int] = {
        ext_id: 1 for ext_id in near if ext_id in settled_external_ids
    }

    def _fits(tx: Transaction, ext_id: str, data: TransactionData) -> bool:
        currency = data.currency or stored_currency.get(ext_id)
        return (
            data.amount == tx.amount
            and data.type == tx.type
            and currency in (None, tx.currency)
            and abs(data.date - tx.date) <= window
        )

    fits = {
        tx.id: [ext_id for ext_id, data in near.items() if _fits(tx, ext_id, data)]
        for tx in (*pending, *rivals)
    }
    for ext_ids in fits.values():
        for ext_id in ext_ids:
            claims[ext_id] = claims.get(ext_id, 0) + 1
    settled = [
        tx for tx in pending
        if len(fits[tx.id]) == 1
        and claims[fits[tx.id][0]] == 1
        and fits[tx.id][0] in stored_currency
    ]
    if not settled:
        return
    linked = await _rows_linked_anywhere(session, [tx.id for tx in settled])
    dropped = 0
    for tx in settled:
        if (
            tx.id in linked
            or tx.transfer_pair_id is not None
            or tx.is_flagged
            # A conversion the user typed (ADR 0031) sets no edit mark.
            or tx.fx_typed
            or tx.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
            # Leaving P&L sets no edit mark either, and the sync never sets it.
            or tx.exclude_from_pnl
            or _holds_user_work(tx)
        ):
            continue
        await session.delete(tx)
        dropped += 1
    if dropped:
        logger.info(
            "Dropped %d scheduled pending rows paid under a new id on account %s",
            dropped, account_id,
        )


async def _follow_posted_recurring(
    session: AsyncSession, transaction: Transaction, txn_data: TransactionData
) -> None:
    """Let the bill a posted charge pays follow its amount, judged by what the
    bank sent: its date, which a filled placeholder does not keep, and its
    payee, which may be a bill's newer one than the placeholder carries."""
    if transaction.recurring_transaction_id is None:
        return
    from app.services.payee_service import find_sync_payee
    from app.services.recurring_match_service import follow_last_amount

    bill = await session.scalar(select(RecurringTransaction).where(
        RecurringTransaction.id == transaction.recurring_transaction_id,
        RecurringTransaction.workspace_id == transaction.workspace_id,
    ))
    if bill is None:
        return
    matched_payee_id = None
    if bill.payee_id is not None and transaction.payee_id != bill.payee_id:
        sent = await find_sync_payee(
            session, transaction.workspace_id, txn_data.payee,
            tax_id_kind=txn_data.payee_tax_id_kind, tax_id_value=txn_data.payee_tax_id_value,
        )
        matched_payee_id = sent.id if sent is not None else None
    await follow_last_amount(
        session, bill, transaction, matched_payee_id=matched_payee_id, paid_on=txn_data.date,
    )


#: How old a pending Enable Banking row has to be before its absence from a
#: complete feed means the bank cancelled it. Past the hold settle window, no
#: booked entry can claim it any more.
_EB_CANCELLED_HOLD_DAYS = _EB_HOLD_SETTLE_DAYS + 2

#: Days back an Enable Banking feed always covers. A bank that refuses an
#: older `since` is asked for the last 90 days instead; two days less leaves
#: room for the provider counting in UTC.
_EB_SURE_FEED_DAYS = 88


def _mark_adopted_manual(tx: Transaction) -> None:
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
    tx.raw_data = {**raw, ADOPTED_MANUAL_KEY: True}


def _record_sync_category(tx: Transaction) -> None:
    """Record on a pending row the category, payee and notes the sync gave it.

    All are recorded even when empty (as ""), so a value the user later
    clears differs from the record as much as one they change.
    """
    if tx.status != "pending":
        return
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
    tx.raw_data = {
        **raw,
        SYNC_CATEGORY_KEY: str(tx.category_id) if tx.category_id else "",
        SYNC_PAYEE_KEY: str(tx.payee_id) if tx.payee_id else "",
        SYNC_NOTES_KEY: (tx.notes or "").strip(),
    }


def _recorded_sync_notes(raw: dict) -> Optional[str]:
    """The notes the sync recorded storing on a row, or None without a record.

    A row the sync recorded before notes were part of the record stored none
    of its own then (no provider sent notes), so it reads as "".
    """
    recorded = raw.get(SYNC_NOTES_KEY)
    if isinstance(recorded, str):
        return recorded
    if SYNC_CATEGORY_KEY in raw:
        return ""
    return None


def _notes_differ_from_sync(raw: dict, notes: Optional[str]) -> bool:
    """Whether a row's notes differ from the ones the sync recorded storing.

    A row stored before any record existed has none: any notes on it count
    as the user's, as they did before a provider could send notes.
    """
    notes = (notes or "").strip()
    recorded = _recorded_sync_notes(raw)
    if recorded is None:
        return bool(notes)
    return notes != recorded


def _set_synced_notes(transaction: Transaction, notes: Optional[str]) -> None:
    """Give a row the notes the sync worked out for it.

    On a row whose notes are still the ones the sync recorded, the record
    follows, so the provider's own text never reads as the user's
    (`_holds_user_work`). Notes the user changed keep the record as it was.
    """
    if notes == transaction.notes:
        return
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    follows = _recorded_sync_notes(raw) is not None and not _notes_differ_from_sync(
        raw, transaction.notes
    )
    transaction.notes = notes
    if follows:
        transaction.raw_data = {**raw, SYNC_NOTES_KEY: (notes or "").strip()}


def _merge_synced_notes(transaction: Transaction, incoming: Optional[str]) -> None:
    """Add the provider's notes to a row the sync matched (`merge_notes`).

    Text the sync already gave the row (its record) is not given again: what
    the user did with it, cleared or rewritten, stays, and keeps counting as
    their work.
    """
    raw = transaction.raw_data if isinstance(transaction.raw_data, dict) else {}
    recorded = _recorded_sync_notes(raw)
    text = (incoming or "").strip()
    if recorded and text and text in recorded:
        return
    _set_synced_notes(transaction, merge_notes(transaction.notes, incoming))


def _refresh_synced_notes(
    transaction: Transaction, sent: Optional[str], incoming: Optional[str]
) -> bool:
    """Take a plugin's notes on a row it sent before, knowing what it sent last.

    Notes that are still the plugin's last take its correction. Notes someone
    wrote where the plugin sent none get the plugin's new text beside them
    (`merge_notes`). Text the plugin sent that someone then changed or cleared
    stays as they left it: then this returns False, and the caller keeps
    `sent` in the snapshot.
    """
    sent = (sent or "").strip()
    current = (transaction.notes or "").strip()
    if sent and current != sent:
        return False
    if (incoming or "").strip() == sent:
        return True
    if current == sent:
        _set_synced_notes(transaction, incoming)
    else:
        _merge_synced_notes(transaction, incoming)
    return True


def _differs_from_sync(raw: dict, key: str, value: Optional[uuid.UUID]) -> bool:
    """Whether a category or payee differs from the one the sync recorded.

    A row stored before the record existed has none: any value on it counts
    as the user's, since what today's rules would give says nothing about
    who set it.
    """
    recorded = raw.get(key)
    if recorded is None:
        return value is not None
    return recorded != (str(value) if value else "")


def _holds_user_work(tx: Transaction) -> bool:
    """Whether a row carries something only the user put there.

    A manual entry the sync adopted is the user's whatever its text, and so
    is a row whose category or payee the user edited (`USER_EDITED_KEY`,
    set by the edit even when the value later went back to the sync's). An
    edited description shows as it differing from the bank's text in
    `original_description`; a row whose provenance is unknown (no
    `original_description`) counts as the user's too. So does a category,
    payee or notes other than the ones the sync recorded when it stored the
    row (`SYNC_CATEGORY_KEY`, `SYNC_PAYEE_KEY`, `SYNC_NOTES_KEY`), which also
    catches a bulk recategorization and a cleared value.
    """
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
    if raw.get(ADOPTED_MANUAL_KEY) or raw.get(USER_EDITED_KEY):
        return True
    if _differs_from_sync(raw, SYNC_CATEGORY_KEY, tx.category_id):
        return True
    if _differs_from_sync(raw, SYNC_PAYEE_KEY, tx.payee_id):
        return True
    if _notes_differ_from_sync(raw, tx.notes):
        return True
    if (
        tx.reporting_date_override is not None
        or tx.effective_bill_date is not None
        or tx.recurring_transaction_id is not None
    ):
        return True
    if tx.has_category_lines:
        return True
    if tx.original_description is None:
        return True
    return tx.description != tx.original_description and not tx.description_is_rule_managed


async def _expire_cancelled_holds(
    session: AsyncSession,
    account_id: uuid.UUID,
    account_uid: str,
    live_external_ids: set[str],
    since: date,
    *,
    uid_keyed: bool = True,
    claimable: bool = True,
) -> None:
    """Delete the pending rows a complete feed dropped without booking.

    A card authorization the merchant cancels or lets expire leaves the feed
    and never books, so its row would stay pending, and counted, for good.
    Only a complete feed is evidence: the caller passes every id it returned,
    pending ones included, and a row counts as gone only when its date falls
    inside the window that feed surely covered, and its id is one this
    account uid would send (a reauthorisation changes the uid, and with it
    the id of an entry without a reference). Rows the user hid, paired as a
    transfer, attached a file to, shared with a group or otherwise worked on
    are left alone.

    A provider plugin with `complete_feed` keys rows by its own ids, so
    ``uid_keyed`` is off for it: there is no account uid to check. Nor can a
    booked entry of its claim a hold (Path 6 is Enable Banking's), so
    ``claimable`` is off too: there is no settle window to wait out, and a
    row that left its complete feed goes at once.
    """
    today = app_today()
    window_start = max(since, today - timedelta(days=_EB_SURE_FEED_DAYS))
    cutoff = today - timedelta(days=_EB_CANCELLED_HOLD_DAYS if claimable else 0)
    # Lock the candidates before reading their attachments, so a file
    # uploaded while the sync runs either lands first and keeps the row, or
    # waits for the delete.
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            Transaction.status == "pending",
            Transaction.is_ignored.is_(False),
            Transaction.transfer_pair_id.is_(None),
            Transaction.date >= window_start,
            Transaction.date <= cutoff,
        )
        .with_for_update()
    )
    gone = [
        tx for tx in result.scalars().all()
        if tx.external_id not in live_external_ids
        and (not uid_keyed or is_account_txn_id(account_uid, tx.external_id, tx.raw_data))
        and not _holds_user_work(tx)
    ]
    if not gone:
        return
    kept = await _rows_with_links(session, [tx.id for tx in gone])
    for tx in gone:
        if tx.id not in kept:
            await session.delete(tx)


async def _rows_with_links(
    session: AsyncSession, transaction_ids: list[uuid.UUID],
) -> set[uuid.UUID]:
    """The rows among ``transaction_ids`` something else hangs off.

    A file, a group share, an invoice payment or a holding's payout would go
    with the row: deleting an allocated hold would reopen the invoice, a
    linked credit would take its payouts off the holding, and a deleted row
    loses what the user attached to it.
    """
    if not transaction_ids:
        return set()
    kept: set[uuid.UUID] = set()
    for column in (
        TransactionAttachment.transaction_id,
        TransactionSplit.transaction_id,
        InvoiceAllocation.transaction_id,
        AssetIncome.cash_transaction_id,
    ):
        kept.update(
            tx_id for tx_id in (await session.execute(
                select(column).where(column.in_(transaction_ids))
            )).scalars()
            if tx_id is not None
        )
    return kept


def _entry_never_settled(raw: Any) -> bool:
    """Whether a stored payload says the bank cancelled or rejected the entry.

    A posted entry never carries one of these statuses, so a row stored as
    posted whose payload does was made by the parser that imported them
    (#1232).
    """
    if not isinstance(raw, dict):
        return False
    status = raw.get("status")
    return (
        isinstance(status, str)
        and status.strip().upper() in SKIPPED_TRANSACTION_STATUSES
    )


async def _refresh_eb_rekeyed_booked_date(
    session: AsyncSession,
    provider_name: str,
    account: Account,
    synced_dup: Transaction,
    txn_data: TransactionData,
    *,
    old_raw: dict,
    old_date: date,
    takes_key: bool,
    bills_by_external_id: dict[str, CreditCardBill],
    account_currency: str,
    user_currency: str,
) -> None:
    """Keep Enable Banking payload date fields aligned after a booked re-key,
    and refresh the derived date, bill linkage, and rate-derived FX when the
    row still owns its provider date (skipping settled-hold, adopted-manual,
    and manually edited dates)."""
    if (
        provider_name == "enable_banking"
        and takes_key
        and isinstance(txn_data.raw_data, dict)
        and isinstance(synced_dup.raw_data, dict)
        and any(
            k in txn_data.raw_data
            for k in ("transaction_date", "booking_date", "value_date")
        )
    ):
        cleaned_raw = dict(synced_dup.raw_data)
        changed_raw = False
        for date_key in ("transaction_date", "booking_date", "value_date"):
            if date_key not in txn_data.raw_data and date_key in cleaned_raw:
                cleaned_raw.pop(date_key)
                changed_raw = True
        if changed_raw:
            synced_dup.raw_data = cleaned_raw
    if (
        provider_name == "enable_banking"
        and takes_key
        and synced_dup.status == "posted"
        and txn_data.status == "posted"
        and old_date != txn_data.date
        and _eb_row_owns_provider_date(synced_dup, old_raw)
    ):
        synced_dup.date = txn_data.date
        if synced_dup.effective_bill_date is None:
            bill = (
                bills_by_external_id.get(txn_data.bill_external_id)
                if txn_data.bill_external_id
                else None
            )
            synced_dup.bill_id = bill.id if bill else None
            apply_effective_date(
                synced_dup,
                account,
                bill_due_date=bill.due_date if bill else None,
            )
        await _restamp_rekeyed_fx(
            session,
            synced_dup.user_id,
            synced_dup,
            account_currency=account_currency,
            user_currency=user_currency,
            txn_data=txn_data,
        )
    elif takes_key:
        _relink_bill(synced_dup, txn_data, account, bills_by_external_id)


async def _reconcile_eb_deferred_value_date_revisions(
    session: AsyncSession,
    account: Account,
    live_external_ids: set[str],
    new_tx_ids: list[uuid.UUID],
    *,
    live_booked_external_ids: Optional[set[str]] = None,
    fetch_since: Optional[date] = None,
    user_currency: Optional[str] = None,
    source_connection_id: Optional[uuid.UUID] = None,
    allow_untagged: bool = True,
    allow_cross_feed: bool = False,
) -> None:
    """Reconcile revised-booking-date duplicates deferred by an earlier
    truncated Enable Banking fetch once a complete fetch sees the full feed.

    A truncated fetch intentionally skips the value-date revision re-key so a
    still-live entry on an unfetched page is never overwritten. If that fetch
    inserted the revised row alongside the old booked row, a subsequent
    complete fetch matches the new row by `external_id` and leaves the dropped
    old row behind. When a complete fetch confirms an unambiguous 1:1
    value-date revision pair `(old_dropped, new_live)` sharing a reference
    stem within the fetched window, merge them while preserving user edits and
    linked records on either row (leaving both intact if both carry distinct
    user work).

    `live_external_ids` is every ID listed by the complete fetch (booked,
    pending, and cancelled) so still-listed entries are never mistaken for
    dropped rows. `live_booked_external_ids` restricts the live side of a
    merge to IDs the complete fetch currently returned as booked. When
    `source_connection_id` is supplied, live rows are always scoped to that
    feed, and dropped rows are scoped to that feed unless `allow_cross_feed`
    marks an active connection handoff/takeover on this account.
    """
    booked_live_ids = (
        live_external_ids
        if live_booked_external_ids is None
        else live_booked_external_ids
    )
    if not booked_live_ids:
        return
    await session.flush()
    live_rows = list(
        (
            await session.execute(
                select(Transaction)
                .where(
                    Transaction.account_id == account.id,
                    Transaction.source == "sync",
                    Transaction.status == "posted",
                    Transaction.is_ignored == False,  # noqa: E712
                    Transaction.external_id.in_(booked_live_ids),
                    Transaction.raw_data.is_not(None),
                )
                .order_by(Transaction.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    eligible_live: list[tuple[Transaction, dict, str, str]] = []
    for tx in live_rows:
        if not _tx_matches_feed(tx, source_connection_id, allow_untagged=allow_untagged):
            continue
        raw = tx.raw_data if isinstance(tx.raw_data, dict) else None
        if not raw or _entry_never_settled(raw) or not _eb_has_text(raw):
            continue
        ref = _eb_entry_ref_of(raw)
        if not ref or ref == "0":
            continue
        eligible_live.append((tx, raw, ref, tx.original_description or tx.description))
    if not eligible_live:
        return

    min_date = min(tx.date for tx, _, _, _ in eligible_live) - timedelta(
        days=3 + _EB_HOLD_SETTLE_DAYS
    )
    max_date = (
        max(tx.date for tx, _, _, _ in eligible_live)
        + timedelta(days=3)
        + MAX_VALUE_DATE_LEAD
    )
    if min_date > max_date:
        return
    dropped_rows = list(
        (
            await session.execute(
                select(Transaction)
                .where(
                    Transaction.account_id == account.id,
                    Transaction.source == "sync",
                    Transaction.status == "posted",
                    Transaction.is_ignored == False,  # noqa: E712
                    Transaction.date >= min_date,
                    Transaction.date <= max_date,
                    Transaction.raw_data.is_not(None),
                    or_(
                        Transaction.external_id.is_(None),
                        Transaction.external_id.not_in(live_external_ids),
                    ),
                )
                .order_by(Transaction.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    eligible_dropped: list[tuple[Transaction, dict, Optional[date], str, str]] = []
    for tx in dropped_rows:
        if not allow_cross_feed and not _tx_matches_feed(
            tx, source_connection_id, allow_untagged=allow_untagged
        ):
            continue
        raw = tx.raw_data if isinstance(tx.raw_data, dict) else None
        if not raw or _entry_never_settled(raw) or not _eb_has_text(raw):
            continue
        ref = _eb_entry_ref_of(raw)
        if not ref or ref == "0":
            continue
        stored_date = entry_date(raw)
        if not _eb_within_fetch_window(tx.date, stored_date, raw, fetch_since):
            continue
        eligible_dropped.append(
            (tx, raw, stored_date, ref, tx.original_description or tx.description)
        )
    if not eligible_dropped:
        return

    matches_by_old: dict[uuid.UUID, list[Transaction]] = {}
    matches_by_new: dict[uuid.UUID, list[Transaction]] = {}
    for old_tx, old_raw, old_stored_date, old_ref, old_text in eligible_dropped:
        for new_tx, new_raw, new_ref, new_text in eligible_live:
            if (
                old_tx.id == new_tx.id
                or old_tx.amount != new_tx.amount
                or old_tx.type != new_tx.type
                or old_tx.currency != new_tx.currency
                or old_ref == new_ref
                or not _eb_same_ref_stem(old_ref, new_ref)
                or not _eb_within_rekey_window(old_tx.date, old_stored_date, new_tx.date)
                or not _eb_same_value_date_revision(old_raw, new_raw)
                or token_overlap(old_text, new_text) < 0.9
                or _eb_counterparties_disagree(old_raw, new_raw)
                or _eb_exact_ref_contradicts(
                    old_raw,
                    new_raw,
                    held_status=old_tx.status,
                    incoming_status=new_tx.status,
                )
            ):
                continue
            matches_by_old.setdefault(old_tx.id, []).append(new_tx)
            matches_by_new.setdefault(new_tx.id, []).append(old_tx)

    pairs: list[tuple[Transaction, Transaction]] = []
    for old_tx, _, _, _, _ in eligible_dropped:
        cands = matches_by_old.get(old_tx.id)
        if not cands or len(cands) != 1:
            continue
        new_tx = cands[0]
        if len(matches_by_new.get(new_tx.id, ())) != 1:
            continue
        pairs.append((old_tx, new_tx))
    if not pairs:
        return

    candidate_ids = [tx.id for pair in pairs for tx in pair]
    linked_ids = await _rows_with_links(session, candidate_ids)
    for col in (
        InvoiceDeduction.transaction_id,
        MortgagePaymentAllocation.payment_transaction_id,
        MortgagePaymentAllocation.loan_transaction_id,
        GroupSettlement.transaction_id,
        GroupSettlement.receiver_transaction_id,
        DocumentExtraction.transaction_id,
        ReimbursementAllocation.anchor_id,
        ReimbursementAllocation.counterpart_id,
    ):
        linked_ids.update(
            tx_id
            for tx_id in (
                await session.execute(select(col).where(col.in_(candidate_ids)))
            ).scalars()
            if tx_id is not None
        )

    linked_ids.update(
        tx_id
        for tx_id in (
            await session.execute(
                select(ReconciliationSuggestion.transaction_id).where(
                    ReconciliationSuggestion.transaction_id.in_(candidate_ids),
                    ReconciliationSuggestion.status.in_(("accepted", "declined")),
                )
            )
        ).scalars()
        if tx_id is not None
    )
    linked_ids.update(
        tx_id
        for tx_id in (
            await session.execute(
                select(CategorySuggestion.transaction_id).where(
                    CategorySuggestion.transaction_id.in_(candidate_ids),
                    CategorySuggestion.status.in_(("accepted", "corrected", "rejected")),
                )
            )
        ).scalars()
        if tx_id is not None
    )

    def _has_explicit_work(tx: Transaction, other: Transaction) -> bool:
        if (
            tx.id in linked_ids
            or tx.transfer_pair_id is not None
            or tx.is_flagged
            or tx.exclude_from_pnl
            or tx.is_paid is False
            or tx.amount_primary_typed is not None
            or tx.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
            or bool((tx.notes or "").strip())
        ):
            return True
        raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
        same_untracked_payee = (
            tx.payee_id is not None
            and tx.payee_id == other.payee_id
            and raw.get(SYNC_PAYEE_KEY) is None
        )
        same_untracked_category = (
            tx.category_id is not None
            and tx.category_id == other.category_id
            and raw.get(SYNC_CATEGORY_KEY) is None
        )
        if same_untracked_payee or same_untracked_category:
            # Both posted copies carry the same creditor payee and/or
            # rule-assigned category with no pending-only snapshot; treat those
            # identical assignments as preserved on whichever row survives while
            # keeping every other user-work check (USER_EDITED_KEY, clears, and
            # differing categories/payees) intact.
            return bool(
                raw.get(ADOPTED_MANUAL_KEY)
                or raw.get(USER_EDITED_KEY)
                or (
                    not same_untracked_category
                    and _differs_from_sync(raw, SYNC_CATEGORY_KEY, tx.category_id)
                )
                or (
                    not same_untracked_payee
                    and _differs_from_sync(raw, SYNC_PAYEE_KEY, tx.payee_id)
                )
                or _notes_differ_from_sync(raw, tx.notes)
                or tx.reporting_date_override is not None
                or tx.effective_bill_date is not None
                or tx.recurring_transaction_id is not None
                or tx.has_category_lines
                or tx.original_description is None
                or (
                    tx.description != tx.original_description
                    and not tx.description_is_rule_managed
                )
            )
        return _holds_user_work(tx)

    def _has_exclusive_sync_assignments(tx: Transaction, other: Transaction) -> bool:
        if tx.category_id is not None and tx.category_id != other.category_id:
            return True
        if tx.payee_id is not None and tx.payee_id != other.payee_id:
            return True
        return False

    async def _transfer_pending_reconciliation_suggestions(
        retired_id: uuid.UUID,
        survivor: Transaction,
    ) -> None:
        """Move pending payment-match suggestions (preserving grouped
        multi-invoice proposals as an atomic unit) from a retired booked row
        to its surviving row before deleting the retired row.

        Pending `recurring` suggestions are skipped when `survivor` is already
        linked to a recurring bill (`recurring_transaction_id is not None`) so
        accepting a moved proposal cannot silently overwrite the survivor's
        existing link; likewise pending `transaction` (transfer) suggestions
        are skipped when `survivor` is already transfer-paired."""
        survivor_id = survivor.id
        skip_recurring = survivor.recurring_transaction_id is not None
        skip_transfer = survivor.transfer_pair_id is not None
        pending_rows = (
            await session.execute(
                select(
                    ReconciliationSuggestion.id,
                    ReconciliationSuggestion.group_id,
                    ReconciliationSuggestion.expectation_kind,
                    ReconciliationSuggestion.expectation_id,
                ).where(
                    ReconciliationSuggestion.transaction_id == retired_id,
                    ReconciliationSuggestion.status == "pending",
                )
            )
        ).all()
        move_tx_ids: list[uuid.UUID] = []
        if pending_rows:
            survivor_pairs = {
                (kind, exp_id)
                for kind, exp_id in (
                    await session.execute(
                        select(
                            ReconciliationSuggestion.expectation_kind,
                            ReconciliationSuggestion.expectation_id,
                        ).where(ReconciliationSuggestion.transaction_id == survivor_id)
                    )
                ).all()
            }
            grouped: dict[uuid.UUID, list[tuple[uuid.UUID, str, uuid.UUID]]] = {}
            ungrouped: list[tuple[uuid.UUID, str, uuid.UUID]] = []
            for s_id, group_id, kind, exp_id in pending_rows:
                if group_id is None:
                    ungrouped.append((s_id, kind, exp_id))
                else:
                    grouped.setdefault(group_id, []).append((s_id, kind, exp_id))
            for s_id, kind, exp_id in ungrouped:
                if (skip_recurring and kind == "recurring") or (
                    skip_transfer and kind == "transaction"
                ):
                    continue
                pair = (kind, exp_id)
                if pair not in survivor_pairs:
                    move_tx_ids.append(s_id)
                    survivor_pairs.add(pair)
            for group_rows in grouped.values():
                if any(
                    (skip_recurring and kind == "recurring")
                    or (skip_transfer and kind == "transaction")
                    for _, kind, _ in group_rows
                ):
                    continue
                group_pairs = [(kind, exp_id) for _, kind, exp_id in group_rows]
                if any(pair in survivor_pairs for pair in group_pairs):
                    continue
                move_tx_ids.extend(s_id for s_id, _, _ in group_rows)
                survivor_pairs.update(group_pairs)
        pointing_rows = (
            []
            if skip_transfer
            else (
                await session.execute(
                    select(
                        ReconciliationSuggestion.id,
                        ReconciliationSuggestion.transaction_id,
                    ).where(
                        ReconciliationSuggestion.expectation_kind == "transaction",
                        ReconciliationSuggestion.expectation_id == retired_id,
                        ReconciliationSuggestion.status == "pending",
                    )
                )
            ).all()
        )
        move_exp_ids: list[uuid.UUID] = []
        if pointing_rows:
            existing_pointing_tx_ids = set(
                (
                    await session.execute(
                        select(ReconciliationSuggestion.transaction_id).where(
                            ReconciliationSuggestion.expectation_kind == "transaction",
                            ReconciliationSuggestion.expectation_id == survivor_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for s_id, tx_id in pointing_rows:
                if tx_id == survivor_id or tx_id in existing_pointing_tx_ids:
                    continue
                move_exp_ids.append(s_id)
                existing_pointing_tx_ids.add(tx_id)
        if move_tx_ids:
            await session.execute(
                update(ReconciliationSuggestion)
                .where(ReconciliationSuggestion.id.in_(move_tx_ids))
                .values(transaction_id=survivor_id)
            )
        if move_exp_ids:
            await session.execute(
                update(ReconciliationSuggestion)
                .where(ReconciliationSuggestion.id.in_(move_exp_ids))
                .values(expectation_id=survivor_id)
            )
        if move_tx_ids or move_exp_ids:
            await session.flush()

    for old_tx, new_tx in pairs:
        old_work = _has_explicit_work(old_tx, new_tx)
        new_work = _has_explicit_work(new_tx, old_tx)
        old_raw = old_tx.raw_data if isinstance(old_tx.raw_data, dict) else {}
        new_raw = new_tx.raw_data if isinstance(new_tx.raw_data, dict) else {}
        # Any row carrying explicit user work (including a category/payee that
        # differs from SYNC_CATEGORY_KEY/SYNC_PAYEE_KEY or lacks provenance) is
        # never pristine, so conflicting user work keeps both rows intact.
        new_is_pristine = not new_work and (
            not _has_exclusive_sync_assignments(new_tx, old_tx) or old_work
        )
        old_is_pristine = not old_work and (
            not _has_exclusive_sync_assignments(old_tx, new_tx) or new_work
        )
        if new_is_pristine:
            # Keep the original row (preserving all user work & FKs) and update
            # its provider identity/metadata to the revised live row.
            new_ext_id = new_tx.external_id
            new_source_connection_id = new_tx.source_connection_id
            new_date = new_tx.date
            new_effective_date = new_tx.effective_date
            new_bill_id = new_tx.bill_id
            new_orig_desc = new_tx.original_description
            new_desc = new_tx.description
            new_desc_rule_managed = new_tx.description_is_rule_managed
            merged_is_read = bool(old_tx.is_read or new_tx.is_read)
            new_bank_account_amount = (
                new_tx.amount_account
                if new_tx.amount_account_source == ACCOUNT_AMOUNT_FROM_BANK
                else None
            )
            new_id = new_tx.id
            await _transfer_pending_reconciliation_suggestions(new_id, old_tx)
            await session.delete(new_tx)
            await session.flush()
            if new_id in new_tx_ids:
                new_tx_ids.remove(new_id)
            preserved = {k: old_raw[k] for k in _SECURO_RAW_KEYS if k in old_raw}
            date_moved = (
                old_tx.date != new_date
                and _eb_row_owns_provider_date(old_tx, old_raw)
            )
            old_tx.external_id = new_ext_id
            old_tx.source_connection_id = new_source_connection_id
            old_tx.is_read = merged_is_read
            if date_moved:
                old_tx.date = new_date
                if old_tx.effective_bill_date is None:
                    old_tx.effective_date = new_effective_date
                    old_tx.bill_id = new_bill_id
            if not old_raw.get(ADOPTED_MANUAL_KEY) and not description_is_manual(old_tx):
                old_tx.description = new_desc
                old_tx.description_is_rule_managed = new_desc_rule_managed
            if new_orig_desc:
                old_tx.original_description = new_orig_desc
            old_tx.raw_data = {**new_raw, **preserved}
            if date_moved:
                resolved_user_currency = user_currency
                if resolved_user_currency is None:
                    owner = await session.get(User, old_tx.user_id)
                    resolved_user_currency = (
                        owner.primary_currency
                        if owner
                        else get_settings().default_currency
                    )
                await _restamp_rekeyed_fx(
                    session,
                    old_tx.user_id,
                    old_tx,
                    account_currency=account.currency,
                    user_currency=resolved_user_currency,
                    bank_account_amount=new_bank_account_amount,
                )
            await session.flush()
        elif old_is_pristine:
            merged_is_read = bool(old_tx.is_read or new_tx.is_read)
            await _transfer_pending_reconciliation_suggestions(old_tx.id, new_tx)
            await session.delete(old_tx)
            new_tx.is_read = merged_is_read
            await session.flush()


async def _remove_cancelled_posted_rows(
    session: AsyncSession, account_id: uuid.UUID,
) -> None:
    """Delete the posted rows an earlier version made of a cancelled entry.

    Before #1560 a flat Enable Banking entry with status CNCL or RJCT landed
    as a posted row, and it stayed next to the booked entries, counted in the
    balance and the reports, for good. Its stored payload still says the
    bank cancelled it; no posted entry ever does. Rows the user worked on,
    a flag (and the reminder note that goes with it) included, and rows a
    transfer, a file, a group share, an invoice payment or a holding's
    payout hangs off, are kept.
    """
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            Transaction.status == "posted",
            Transaction.raw_data.is_not(None),
        )
        .with_for_update()
    )
    gone = [
        tx for tx in result.scalars().all()
        if _entry_never_settled(tx.raw_data)
        and not tx.is_ignored
        and tx.transfer_pair_id is None
        and not tx.is_flagged
        and not _holds_user_work(tx)
    ]
    if not gone:
        return
    kept = await _rows_with_links(session, [tx.id for tx in gone])
    for tx in gone:
        if tx.id not in kept:
            await session.delete(tx)


async def _cleanup_phantom_duplicates(
    session: AsyncSession,
    connection_id: uuid.UUID,
    live_external_ids: Optional[dict[uuid.UUID, set[str]]] = None,
    skip_account_ids: Optional[set[uuid.UUID]] = None,
    promoted_external_ids: Optional[dict[uuid.UUID, set[str]]] = None,
) -> set[uuid.UUID]:
    """Delete synced transactions that are phantom duplicates.

    Some providers (or sandbox data) report the same payment twice with
    different external ids on adjacent days. Transfer detection matches the
    real one against the counterpart in another account; the phantom remains
    orphaned.

    We delete an unpaired synced tx when it has a *paired* sibling in the same
    account with: same amount, same type, near-identical description, dated
    within ±1 day. The pairing of the sibling is the safety signal that lets
    us distinguish the duplicate from a legitimate same-day repeat (e.g. two
    real Uber rides for the same fare).

    ``live_external_ids`` maps an account id to the transaction ids the
    provider returned for it in this sync. For an account in that map, a
    sibling with a different id marks the tx as a phantom only when exactly
    one of the two ids is still returned, which is what a re-keyed twin looks
    like. Both ids returned means two real payments (e.g. two same-day Pix of
    the same amount, #1038). Neither returned means the rows have left the
    provider's fetch window, so this sync has no evidence about them, and they
    were already checked while they were in it.

    ``skip_account_ids`` are accounts whose fetch this sync was cut short
    (e.g. an authorization failure mid-window). Their live set is partial,
    so a row from the missing part would look like a re-keyed twin of a
    returned sibling; they are left alone until a complete fetch.

    ``promoted_external_ids`` holds the ids of the rows the pending re-read
    promoted in this sync. The provider just reported them as posted, so they
    are never phantoms. The other rows the re-read returns get no such pass:
    a provider can keep a stale pending record next to the posted one it
    re-keyed, and the posted twin the regular listing inserted is still a
    phantom of the row already here.

    Rows something else hangs off (a file, a group share, an invoice payment,
    a holding's payout) are kept: deleting one would take that with it.

    Returns the ids of the accounts that lost a row, so the caller can
    reconcile their opening balances against what is left.
    """
    accounts_result = await session.execute(
        select(Account.id).where(Account.connection_id == connection_id)
    )
    account_ids = [
        row[0] for row in accounts_result.all()
        if row[0] not in (skip_account_ids or set())
    ]
    if not account_ids:
        return set()

    unmatched_result = await session.execute(
        select(Transaction).where(
            Transaction.account_id.in_(account_ids),
            Transaction.source == "sync",
            Transaction.transfer_pair_id.is_(None),
        )
    )
    unmatched = list(unmatched_result.scalars().all())

    touched: set[uuid.UUID] = set()
    for tx in unmatched:
        live = (live_external_ids or {}).get(tx.account_id)
        promoted = (promoted_external_ids or {}).get(tx.account_id, set())
        date_lo = tx.date - timedelta(days=1)
        date_hi = tx.date + timedelta(days=1)
        sibling_result = await session.execute(
            select(Transaction).where(
                Transaction.account_id == tx.account_id,
                Transaction.source == "sync",
                Transaction.amount == tx.amount,
                Transaction.type == tx.type,
                Transaction.date >= date_lo,
                Transaction.date <= date_hi,
                Transaction.transfer_pair_id.is_not(None),
                Transaction.id != tx.id,
            )
        )
        for sibling in sibling_result.scalars():
            if tx.external_id != sibling.external_id and tx.external_id in promoted:
                continue
            if (
                live is not None
                and tx.external_id != sibling.external_id
                and (tx.external_id in live) == (sibling.external_id in live)
            ):
                continue
            if token_overlap(
                sibling.original_description or sibling.description,
                tx.original_description or tx.description,
            ) >= 0.9:
                # Checked only for a row about to go, once it is locked: a
                # link saved meanwhile (which locks the credit too) is then
                # either seen here or refused after the delete.
                await session.execute(
                    select(Transaction.id).where(Transaction.id == tx.id).with_for_update()
                )
                if not await _rows_with_links(session, [tx.id]):
                    await session.delete(tx)
                    touched.add(tx.account_id)
                break

    return touched


# Finance-charge `additionalInfo` strings that Pluggy emits but which would
# double-count if materialized as transactions:
#   - "Saldo em atraso" — the prior bill's unpaid balance carried into this
#     bill. It's an informational line, not part of bill.totalAmount.
#   - "Juros de dívida encerrada" — an aggregate that equals the sum of the
#     detailed late-charge items (IOF + LATE_PAYMENT_*) Pluggy ALSO lists
#     separately on the same bill.
# Matched case-insensitively after stripping whitespace. Issue #92.
_FINANCE_CHARGE_SKIP_INFO = {
    "saldo em atraso",
    "juros de dívida encerrada",
}


def _describe_finance_charge(type_str: str, additional_info: Optional[str]) -> str:
    """User-facing description for a synthetic finance-charge transaction.

    Pluggy connectors emit human-readable Portuguese strings in
    `additionalInfo`; we prefer those because the bank's own wording is what
    the user expects to see. Fall back to a localized label keyed off the
    enumerated `type` when the info field is absent.
    """
    if additional_info:
        return additional_info.strip()
    return {
        "IOF": "IOF",
        "LATE_PAYMENT_FEE": "Multa por atraso",
        "LATE_PAYMENT_INTEREST": "Juros por atraso",
        "LATE_PAYMENT_REMUNERATIVE_INTEREST": "Juros remuneratórios",
    }.get(type_str, "Encargo")


#: Words that make a regular card transaction one of the bill's finance
#: charges: some cards list "IOF do rotativo", "Juros por atraso" or "Multa
#: por atraso" as transactions and in the bill's `financeCharges` too (#1258).
_FINANCE_CHARGE_WORDS = frozenset({
    "iof", "juros", "multa", "encargo", "encargos", "mora",
    "interest", "fee", "penalty",
})


async def _regular_finance_charge_rows(
    session: AsyncSession, account_id: uuid.UUID, bill_id: uuid.UUID,
) -> list[Transaction]:
    """The regular transactions on a bill that are finance charges.

    A synthetic `bill_charge:*` row for a charge one of these already
    carries would count it twice. Rows the user ignored are left out, so
    the synthetic row keeps the charge in the totals.
    """
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.bill_id == bill_id,
            Transaction.type == "debit",
            Transaction.is_ignored.is_(False),
            Transaction.source != "opening_balance",
            or_(
                Transaction.external_id.is_(None),
                Transaction.external_id.not_like("bill_charge:%"),
            ),
        ).order_by(Transaction.date, Transaction.created_at)
    )
    return [
        row
        for row in result.scalars()
        if _FINANCE_CHARGE_WORDS.intersection(
            normalize_words(row.original_description)
            + normalize_words(row.description)
        )
    ]


#: Most regular rows one finance charge may be split across, and most rows
#: searched for such a split, to keep the subset search small.
_FINANCE_CHARGE_MAX_PARTS = 4
_FINANCE_CHARGE_MAX_CANDIDATES = 16


def _claim_finance_charge_twins(
    regular: list[Transaction], amounts: list[Decimal],
) -> list[bool]:
    """Take the regular finance charges that carry each of `amounts` off
    `regular`, and say which amounts were carried.

    Each regular row stands for one charge, so two charges of the same
    amount need two rows. Exact twins are claimed first, for every amount,
    so a split match can't take a row another charge equals. Then a charge
    left over is matched to the fewest remaining rows that add up to it,
    as cards may list one charge as several smaller rows (#1719).
    """
    claimed = [False] * len(amounts)
    for position, amount in enumerate(amounts):
        for index, row in enumerate(regular):
            if row.amount == amount:
                del regular[index]
                claimed[position] = True
                break
    for position, amount in enumerate(amounts):
        if claimed[position]:
            continue
        parts = _finance_charge_parts(regular, amount)
        if parts:
            for index in sorted(parts, reverse=True):
                del regular[index]
            claimed[position] = True
    return claimed


def _finance_charge_parts(
    regular: list[Transaction], amount: Decimal,
) -> Optional[tuple[int, ...]]:
    """Indexes of the fewest rows in `regular` whose amounts add up to
    `amount`, or None."""
    candidates = [
        index for index, row in enumerate(regular) if row.amount < amount
    ][:_FINANCE_CHARGE_MAX_CANDIDATES]
    for size in range(2, _FINANCE_CHARGE_MAX_PARTS + 1):
        for combo in combinations(candidates, size):
            if sum(regular[index].amount for index in combo) == amount:
                return combo
    return None


async def _drop_finance_charges_with_twins(
    session: AsyncSession, account: Account,
) -> None:
    """Delete the synthetic finance charges a regular transaction carries.

    The bills are synced before the transactions, so on the sync that first
    brings a charge's transaction the synthetic row is already there, and
    rows from syncs before #1258 never had the check. Runs after the
    transactions land.
    """
    if account.type != "credit_card":
        return
    synthetic = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.bill_id.is_not(None),
            Transaction.external_id.like("bill_charge:%"),
        ).order_by(Transaction.external_id)
    )).scalars().all()
    synthetic_by_bill: dict[uuid.UUID, list[Transaction]] = {}
    for row in synthetic:
        if row.bill_id is not None:
            synthetic_by_bill.setdefault(row.bill_id, []).append(row)
    for bill_id, rows in synthetic_by_bill.items():
        regular = await _regular_finance_charge_rows(session, account.id, bill_id)
        # Claim for every charge on the bill, as the sync did, so a row an
        # exact twin took there is not combined again here for another charge.
        # A synthetic row no longer among the bill's charges is matched last.
        bill = await session.get(CreditCardBill, bill_id)
        raw_charges = ((bill.raw_data if bill else None) or {}).get("financeCharges")
        charges: list[tuple[Optional[Transaction], Decimal]] = []
        if bill is not None and isinstance(raw_charges, list):
            by_external_id = {row.external_id: row for row in rows}
            for raw, amount in _parse_finance_charges(raw_charges):
                external_id = f"bill_charge:{bill.external_id}:{raw['id']}"
                charges.append((by_external_id.pop(external_id, None), abs(amount)))
            rows = list(by_external_id.values())
        charges.extend((row, row.amount) for row in rows)
        claimed = _claim_finance_charge_twins(
            regular, [amount for _, amount in charges],
        )
        for (row, _), has_twin in zip(charges, claimed):
            if row is not None and has_twin:
                await session.delete(row)


def _parse_finance_charges(raw_charges: list) -> list[tuple[dict, Decimal]]:
    """The bill's finance charges to materialize, with their amounts.

    Malformed entries, zero amounts, entries without an id and the
    double-count patterns above are left out.
    """
    charges: list[tuple[dict, Decimal]] = []
    for raw in raw_charges:
        if not isinstance(raw, dict):
            continue
        info = (raw.get("additionalInfo") or "").strip().lower()
        if info in _FINANCE_CHARGE_SKIP_INFO:
            continue
        amount_raw = raw.get("amount")
        try:
            amount = Decimal(str(amount_raw))
        except (ValueError, TypeError, InvalidOperation):
            continue
        if amount == 0:
            continue
        if not raw.get("id"):
            continue
        charges.append((raw, amount))
    return charges


async def _sync_bill_finance_charges(
    session: AsyncSession,
    user_id: uuid.UUID,
    account: Account,
    bill: CreditCardBill,
    raw_charges: list,
) -> None:
    """Materialize a bill's finance charges (IOF, juros, multa, etc.) as
    synthetic transactions linked to the bill.

    Without this, the cycle's tx sum can't reconcile to bill.total_amount —
    the bank charges these but the provider doesn't always emit them as
    standalone transactions.

    Each synthetic tx has a stable external_id of the form
    `bill_charge:{bill.external_id}:{charge.id}` so re-sync is idempotent and
    self-healing: removed charges are detected and deleted; updated charges
    overwrite in place. Charges matching the double-count patterns above
    (carry-over balance, aggregate of detailed lines) are skipped.
    """
    # date = close (when the bank applied the charge); effective_date stays
    # at bill.due_date so accrual-mode aggregations bucket the same as
    # regular CC purchases for this bill.
    charge_date = compute_bill_close_date(bill.due_date, account.statement_close_day)
    # A charge the card already lists as a transaction on this bill is not
    # materialized, and a synthetic row made for it before is dropped below.
    regular = await _regular_finance_charge_rows(session, account.id, bill.id)

    charges = _parse_finance_charges(raw_charges)
    claimed = _claim_finance_charge_twins(
        regular, [abs(amount) for _, amount in charges],
    )

    desired_external_ids: set[str] = set()
    for (raw, amount), has_twin in zip(charges, claimed):
        if has_twin:
            continue
        charge_id = raw["id"]
        external_id = f"bill_charge:{bill.external_id}:{charge_id}"
        desired_external_ids.add(external_id)

        existing = (await session.execute(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.external_id == external_id,
            )
        )).scalar_one_or_none()

        description = _describe_finance_charge(
            str(raw.get("type") or ""), raw.get("additionalInfo")
        )

        if existing:
            existing.amount = abs(amount)
            existing.description = description
            existing.date = charge_date
            existing.effective_date = bill.due_date
            existing.bill_id = bill.id
            existing.raw_data = raw
        else:
            tx = Transaction(
                user_id=user_id,
                workspace_id=account.workspace_id,
                account_id=account.id,
                external_id=external_id,
                description=description,
                amount=abs(amount),
                currency=bill.currency,
                date=charge_date,
                effective_date=bill.due_date,
                type="debit",
                source="sync",
                # A charge the bank brings in is new to the person until they
                # look at it (issue #636).
                is_read=False,
                status="posted",
                raw_data=raw,
                bill_id=bill.id,
            )
            session.add(tx)

    # Drop synthetic charges Pluggy no longer reports for this bill (e.g.
    # the bank reversed an erroneous fee on a re-sync). Real transactions
    # don't share the bill_charge: prefix so they're untouched.
    orphans = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.bill_id == bill.id,
            Transaction.external_id.like(f"bill_charge:{bill.external_id}:%"),
        )
    )).scalars().all()
    for tx in orphans:
        if tx.external_id not in desired_external_ids:
            await session.delete(tx)


def _stored_bill_payments(bill: BillData) -> Optional[list[dict]]:
    """The bill's payments as `CreditCardBill.payments` keeps them."""
    if bill.payments is None:
        return None
    return [
        {
            "external_id": payment.external_id,
            # As the card's own row keeps it, so the two match.
            "amount": str(column_amount(payment.amount)),
            "date": payment.date.isoformat(),
            "currency": payment.currency,
        }
        for payment in bill.payments
    ]


async def _sync_credit_card_bills(
    session: AsyncSession,
    user_id: uuid.UUID,
    account: Account,
    provider,
    credentials: dict,
) -> dict[str, CreditCardBill]:
    """Fetch and upsert bills for a credit-card account.

    Returns a {external_id: bill} dict so the caller can resolve transaction
    bill_id without N+1 queries. For non-CC accounts or providers that don't
    expose bills, returns an empty dict — the read path then falls back to
    locally-computed cycle math via apply_effective_date.

    Failures are intentionally swallowed (logged at info): a non-regulado
    Pluggy connection 4xx'es here, a temporary API hiccup shouldn't fail
    the whole sync, and the cycle-math fallback already covers the gap.
    """
    if account.type != "credit_card":
        return {}

    try:
        bills_data = await provider.get_bills(credentials, account.external_id)
    except Exception as e:  # noqa: BLE001 — provider failures must not fail sync
        logger.info(
            "Skipping credit-card bills sync for account %s: %s", account.id, e
        )
        return {}

    if not bills_data:
        return {}

    existing = (
        await session.execute(
            select(CreditCardBill).where(CreditCardBill.account_id == account.id)
        )
    ).scalars().all()
    by_external_id: dict[str, CreditCardBill] = {b.external_id: b for b in existing}

    for bd in bills_data:
        payments = _stored_bill_payments(bd)
        bill = by_external_id.get(bd.external_id)
        if bill is None:
            bill = CreditCardBill(
                user_id=user_id,
                account_id=account.id,
                external_id=bd.external_id,
                due_date=bd.due_date,
                total_amount=bd.total_amount,
                currency=bd.currency,
                minimum_payment=bd.minimum_payment,
                payments=payments,
                raw_data=bd.raw_data,
            )
            session.add(bill)
            by_external_id[bd.external_id] = bill
        else:
            bill.due_date = bd.due_date
            bill.total_amount = bd.total_amount
            bill.currency = bd.currency
            bill.minimum_payment = bd.minimum_payment
            bill.raw_data = bd.raw_data
            if payments is not None:
                bill.payments = payments

    await session.flush()

    # Materialize finance charges (IOF, juros, multa, etc.) as transactions
    # linked to each bill so the cycle sum reconciles to bill.total_amount.
    for bd in bills_data:
        bill = by_external_id.get(bd.external_id)
        if bill is None:
            continue
        raw_charges = (bd.raw_data or {}).get("financeCharges")
        if isinstance(raw_charges, list) and raw_charges:
            await _sync_bill_finance_charges(
                session, user_id, account, bill, raw_charges,
            )

    return by_external_id


#: Lookback window used when estimating the prior closed cycle's balance on a
#: card that has no synced CreditCardBill rows at all.
_PRIOR_CYCLE_FALLBACK_DAYS = 35


def _has_unpublished_zero_card_balance(
    provider_name: str,
    account: Account,
    acc_data: AccountData,
) -> bool:
    """Whether a synced credit card's zero balance may be unpublished.

    Santander Open Finance (and similar Pluggy connectors, issue #1254)
    report ``balance: 0`` with null limit fields while still delivering closed
    bills and open-cycle debits. Only Pluggy credit cards whose reported
    balance is zero and unconfirmed trigger open-cycle derivation; non-zero
    balances, confirmed-zero balances (``availableCreditLimit >= creditLimit``),
    and all other providers stay untouched.
    """
    return (
        provider_name == "pluggy"
        and account.type == "credit_card"
        and acc_data.balance == Decimal("0")
        and acc_data.balance_published is not True
    )


def _compute_open_cycle_owed(
    debits: Decimal,
    debit_amounts: set[Decimal],
    payment_credits: Decimal,
    other_credits: list[tuple[Transaction, Decimal]],
    prior_bill_owed: Decimal,
    *,
    include_unpaid_prior_bill: bool = False,
) -> Decimal:
    """Derive unpaid credit-card debt from debits, refunds, payments, and prior bill.

    Payments apply oldest-first: they settle ``prior_bill_owed`` first, and only
    payment amounts beyond ``prior_bill_owed`` (early payments / prepayments
    before the closing date) reduce the current open cycle.

    When ``include_unpaid_prior_bill`` is True (an observable latest closed bill
    still has an unpaid balance, e.g. between closing and due date), the
    remaining balance on ``prior_bill_owed`` is included alongside open-cycle
    activity so real debt is not understated until the bill is paid. When False
    (fallback paths without an observable closed bill), only open-cycle debt is
    returned.
    """
    if debits <= 0 and not (include_unpaid_prior_bill and prior_bill_owed > 0):
        return Decimal("0.00")

    remaining_other = list(other_credits)
    # Fallback when the previous bill's payment carries no payment keywords,
    # transfer category, or paired checking leg: if payments identified so far
    # have not yet covered the prior closed bill and exactly one posted,
    # non-refund credit matches the prior bill to the cent (and does not match
    # any open-cycle debit), treat it as settling that closed bill.
    if prior_bill_owed > 0 and payment_credits < prior_bill_owed:
        bill_payment_matches = [
            idx
            for idx, (tx, amt) in enumerate(remaining_other)
            if tx.status == "posted"
            and amt == prior_bill_owed
            and amt not in debit_amounts
            and not is_card_refund(tx)
        ]
        if len(bill_payment_matches) == 1:
            _tx, matched_amt = remaining_other.pop(bill_payment_matches[0])
            payment_credits += matched_amt

    refund_credits = sum((amt for _tx, amt in remaining_other), Decimal("0"))
    if include_unpaid_prior_bill:
        owed = max(
            Decimal("0"),
            prior_bill_owed + debits - payment_credits - refund_credits,
        )
    else:
        excess_payment = max(Decimal("0"), payment_credits - prior_bill_owed)
        owed = max(Decimal("0"), debits - refund_credits - excess_payment)
    return owed.quantize(Decimal("0.01"))


async def _derive_unpublished_credit_card_balance(
    session: AsyncSession, account: Account
) -> Decimal:
    """Derive unpaid card debt for a Pluggy card whose provider balance is 0.

    Combines any unpaid balance remaining on the latest closed bill (after
    matched payments) with net open-cycle activity. Returns positive-for-debt
    (Securo's liability convention), or ``0.00`` when nothing is owed (closed
    bill settled and no open-cycle debt, bill paid in full before the closing
    date, or in-cycle refunds cancelling the charges).
    """
    await session.flush()
    today = app_today()

    bills = list(
        (
            await session.execute(
                select(CreditCardBill).where(CreditCardBill.account_id == account.id)
            )
        ).scalars().all()
    )

    closed_with_close: list[tuple[date, CreditCardBill]] = []
    closed_without_close: list[CreditCardBill] = []
    closed_bill_ids: set[uuid.UUID] = set()
    open_bill_ids: set[uuid.UUID] = set()
    for bill in bills:
        close_date = bill_closing_date(bill, account.statement_close_day)
        if close_date is not None:
            if close_date <= today:
                closed_with_close.append((close_date, bill))
                closed_bill_ids.add(bill.id)
            else:
                open_bill_ids.add(bill.id)
        elif bill.due_date <= today:
            closed_without_close.append(bill)
            closed_bill_ids.add(bill.id)

    # The debt is in the account's currency, so a bill in another one (an
    # international statement beside the domestic one) is the reference only
    # when no closed bill is in the account's, whatever their dates.
    own_currency_bill_ids = {
        bill.id
        for bill in bills
        if bill.id in closed_bill_ids
        and (bill.currency or account.currency).upper() == account.currency.upper()
    }
    if own_currency_bill_ids:
        closed_with_close = [
            pair for pair in closed_with_close if pair[1].id in own_currency_bill_ids
        ]
        closed_without_close = [
            bill for bill in closed_without_close if bill.id in own_currency_bill_ids
        ]

    latest_close_date: Optional[date] = None
    latest_closed_bill: Optional[CreditCardBill] = None
    if closed_with_close:
        latest_close_date, latest_closed_bill = max(
            closed_with_close, key=lambda pair: (pair[0], pair[1].due_date, str(pair[1].id))
        )
    elif closed_without_close:
        latest_closed_bill = max(
            closed_without_close, key=lambda b: (b.due_date, str(b.id))
        )

    base_tx_filters = [
        Transaction.account_id == account.id,
        Transaction.date <= today,
        Transaction.source.notin_(("opening_balance", "recurring")),
        Transaction.is_ignored.is_(False),
        or_(
            Transaction.category_id.is_(None),
            Category.is_ignored.is_(False),
        ),
    ]

    if latest_close_date is not None:
        window_clause = (
            or_(
                Transaction.date >= latest_close_date,
                Transaction.bill_id.in_(open_bill_ids),
            )
            if open_bill_ids
            else (Transaction.date >= latest_close_date)
        )
        rows = (
            await session.execute(
                select(Transaction, Category)
                .outerjoin(Category, Transaction.category_id == Category.id)
                .where(*base_tx_filters, window_clause)
                .order_by(Transaction.date.asc(), Transaction.id.asc())
            )
        ).all()

        prior_bill_owed = Decimal("0")
        if (
            latest_closed_bill is not None
            and (latest_closed_bill.currency or account.currency).upper()
            == account.currency.upper()
        ):
            prior_bill_owed = Decimal(str(latest_closed_bill.total_amount))

        debits = Decimal("0")
        debit_amounts: set[Decimal] = set()
        payment_credits = Decimal("0")
        other_credits: list[tuple[Transaction, Decimal]] = []
        foreign_bill_credits: list[tuple[Decimal, bool]] = []

        for tx, cat in rows:
            amt = tx_amount_in_account_currency(tx, account.currency)
            if amt <= 0:
                continue
            if tx.bill_id is not None and tx.bill_id in closed_bill_ids:
                # A foreign bill can be paid in the account's currency, so a
                # credit placed on it settles the account's own bill only when
                # the amount says so (checked after the loop).
                if (
                    own_currency_bill_ids
                    and tx.bill_id not in own_currency_bill_ids
                    and tx.type == "credit"
                    and (tx.currency or "").upper() == account.currency.upper()
                ):
                    is_payment = is_card_payment_credit(tx, cat)
                    if is_payment or (tx.status == "posted" and not is_card_refund(tx)):
                        foreign_bill_credits.append((amt, is_payment))
                    continue
                if (
                    latest_closed_bill is not None
                    and tx.bill_id == latest_closed_bill.id
                    and tx.type == "credit"
                    and (latest_closed_bill.currency or account.currency).upper()
                    == account.currency.upper()
                ):
                    is_payment = is_card_payment_credit(tx, cat) or (
                        tx.date > latest_close_date
                        and tx.status == "posted"
                        and prior_bill_owed > 0
                        and amt == prior_bill_owed
                        and not is_card_refund(tx)
                    )
                    if is_payment:
                        if tx.date > latest_close_date:
                            prior_bill_owed -= amt
                        elif tx.date == latest_close_date and prior_bill_owed > 0:
                            prior_bill_owed = max(Decimal("0"), prior_bill_owed - amt)
                continue

            if tx.type == "debit":
                debits += amt
                debit_amounts.add(amt)
            elif tx.type == "credit":
                if is_card_payment_credit(tx, cat):
                    payment_credits += amt
                else:
                    other_credits.append((tx, amt))

        # A credit on a foreign bill pays this one only when it alone matches
        # the bill, or what known payments left of it. An unlabelled one that
        # also matches a purchase may be its refund. Checked after the loop so
        # the read order doesn't matter.
        if latest_closed_bill is not None and payment_credits < prior_bill_owed:
            settling = {
                Decimal(str(latest_closed_bill.total_amount)),
                prior_bill_owed - payment_credits,
            }
            matches = [
                amt
                for amt, is_payment in foreign_bill_credits
                if amt in settling and (is_payment or amt not in debit_amounts)
            ]
            if len(matches) == 1:
                payment_credits += matches[0]

        # Include what is still owed on the latest closed bill whenever the bill
        # is not yet past due (closing-to-due window) or our synced transaction
        # history reaches back to its due date so any payment would be visible.
        # Dormant cards whose last bill predates the provider's transaction
        # lookback stay excluded so old settled bills are not resurrected.
        include_unpaid_prior_bill = False
        if latest_closed_bill is not None and prior_bill_owed > 0:
            if latest_closed_bill.due_date >= today or any(
                tx.date <= latest_closed_bill.due_date for tx, _cat in rows
            ):
                include_unpaid_prior_bill = True
            else:
                include_unpaid_prior_bill = (
                    await session.scalar(
                        select(Transaction.id)
                        .outerjoin(Category, Transaction.category_id == Category.id)
                        .where(
                            *base_tx_filters,
                            Transaction.date <= latest_closed_bill.due_date,
                        )
                        .limit(1)
                    )
                    is not None
                )

        return _compute_open_cycle_owed(
            debits,
            debit_amounts,
            payment_credits,
            other_credits,
            prior_bill_owed,
            include_unpaid_prior_bill=include_unpaid_prior_bill,
        )

    # Fallback when no closed bill carries a closing date: anchor on unbilled
    # pending debits so historical posted charges are never swept in.
    unbilled_filter = (
        [or_(Transaction.bill_id.is_(None), Transaction.bill_id.notin_(closed_bill_ids))]
        if closed_bill_ids
        else []
    )
    pending_debit_rows = (
        await session.execute(
            select(Transaction, Category)
            .outerjoin(Category, Transaction.category_id == Category.id)
            .where(
                *base_tx_filters,
                Transaction.type == "debit",
                Transaction.status == "pending",
                *unbilled_filter,
            )
        )
    ).all()
    if not pending_debit_rows:
        return Decimal("0.00")

    earliest_pending = min(tx.date for tx, _cat in pending_debit_rows)
    debits = Decimal("0")
    debit_amounts = set()
    for tx, _cat in pending_debit_rows:
        amt = tx_amount_in_account_currency(tx, account.currency)
        if amt > 0:
            debits += amt
            debit_amounts.add(amt)
    if debits <= 0:
        return Decimal("0.00")

    credit_rows = (
        await session.execute(
            select(Transaction, Category)
            .outerjoin(Category, Transaction.category_id == Category.id)
            .where(
                *base_tx_filters,
                Transaction.type == "credit",
                or_(Transaction.status == "pending", Transaction.date >= earliest_pending),
                *unbilled_filter,
            )
        )
    ).all()

    payment_credits = Decimal("0")
    other_credits = []
    for tx, cat in credit_rows:
        amt = tx_amount_in_account_currency(tx, account.currency)
        if amt <= 0:
            continue
        if is_card_payment_credit(tx, cat):
            payment_credits += amt
        else:
            other_credits.append((tx, amt))

    prior_bill_owed = Decimal("0")
    if (
        latest_closed_bill is not None
        and (latest_closed_bill.currency or account.currency).upper()
        == account.currency.upper()
    ):
        prior_bill_owed = Decimal(str(latest_closed_bill.total_amount))
        linked_credit_rows = (
            await session.execute(
                select(Transaction, Category)
                .outerjoin(Category, Transaction.category_id == Category.id)
                .where(
                    *base_tx_filters,
                    Transaction.bill_id == latest_closed_bill.id,
                    Transaction.type == "credit",
                    Transaction.date >= latest_closed_bill.due_date,
                )
            )
        ).all()
        for tx, cat in linked_credit_rows:
            if is_card_payment_credit(tx, cat) and prior_bill_owed > 0:
                amt = tx_amount_in_account_currency(tx, account.currency)
                prior_bill_owed = max(Decimal("0"), prior_bill_owed - amt)
    else:
        prior_window_start = earliest_pending - timedelta(days=_PRIOR_CYCLE_FALLBACK_DAYS)
        prior_rows = (
            await session.execute(
                select(Transaction, Category)
                .outerjoin(Category, Transaction.category_id == Category.id)
                .where(
                    *base_tx_filters,
                    Transaction.status == "posted",
                    Transaction.date >= prior_window_start,
                    Transaction.date < earliest_pending,
                )
            )
        ).all()
        prior_debits = Decimal("0")
        prior_refunds = Decimal("0")
        prior_payments = Decimal("0")
        for tx, cat in prior_rows:
            amt = tx_amount_in_account_currency(tx, account.currency)
            if amt <= 0:
                continue
            if tx.type == "debit":
                prior_debits += amt
            elif tx.type == "credit":
                if is_card_payment_credit(tx, cat):
                    prior_payments += amt
                else:
                    prior_refunds += amt
        if prior_debits > 0:
            has_older_debits = (
                await session.scalar(
                    select(Transaction.id)
                    .outerjoin(Category, Transaction.category_id == Category.id)
                    .where(
                        *base_tx_filters,
                        Transaction.type == "debit",
                        Transaction.date < prior_window_start,
                    )
                    .limit(1)
                )
                is not None
            )
            if has_older_debits:
                prior_bill_owed = max(Decimal("0"), prior_debits - prior_refunds)
            else:
                prior_bill_owed = max(
                    Decimal("0"), prior_debits - prior_refunds - prior_payments
                )

    return _compute_open_cycle_owed(
        debits, debit_amounts, payment_credits, other_credits, prior_bill_owed
    )


# Outcome of a sync that completed without raising, reported to the caller
# so the UI can tell "data read" from "the provider throttled us and nothing
# was pulled" (issue #736). "refreshed" covers the normal path (the data may
# be the provider's cached copy; whether a fresh pull happened is the
# provider's own semantics). "partial" means the provider returned a 429 for
# some accounts: those were skipped, the others were imported and kept.
# "rate_limited" means nothing could be pulled. In both throttled cases
# last_sync_at is left untouched so the next sync retries the same window,
# and the scheduler counts the run as a rate-limited failure in its backoff
# (app.tasks.sync_tasks). Errors (expired session, user action required,
# generic failure) still propagate as exceptions.
SyncOutcome = Literal["refreshed", "partial", "rate_limited"]

# Key in BankConnection.settings where the scheduler keeps its backoff state
# for connections whose scheduled syncs keep failing (app.tasks.sync_tasks).
# Any fully successful sync clears it, so a manual sync that works ends the
# backoff; a throttled one ("partial" or "rate_limited") leaves it in place.
SYNC_BACKOFF_KEY = "sync_backoff"
# Inside the backoff state: the earliest time the provider's Retry-After lets
# the scheduler try again. A floor on the backoff, never a lock by itself: it
# only counts once a scheduled sync has failed.
RETRY_NOT_BEFORE_KEY = "retry_not_before"
# A bogus Retry-After must not park a connection for days.
RETRY_AFTER_MAX = timedelta(hours=24)
# Enable Banking advises resuming no earlier than 6 hours after a 429.
RATE_LIMITED_RETRY_DEFAULT = timedelta(hours=6)


def _with_retry_after(settings: Optional[dict], retry_after: Optional[float]) -> dict:
    """Settings with the provider's Retry-After noted in the backoff state."""
    current = dict(settings or {})
    if retry_after is None:
        return current
    # Clamp before building the timedelta: a huge finite Retry-After would
    # overflow timedelta itself and escape the sync as an OverflowError.
    seconds = min(max(retry_after, 0.0), RETRY_AFTER_MAX.total_seconds())
    not_before = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    previous = current.get(SYNC_BACKOFF_KEY)
    state = dict(previous) if isinstance(previous, dict) else {}
    # A shorter Retry-After (say, from a manual sync an hour later) must not
    # pull an earlier, longer floor forward: the bank's first answer stands.
    existing = _parse_aware_datetime(state.get(RETRY_NOT_BEFORE_KEY))
    if existing is not None and existing > not_before:
        not_before = existing
    state[RETRY_NOT_BEFORE_KEY] = not_before.isoformat()
    current[SYNC_BACKOFF_KEY] = state
    return current


# Provider user-action codes that only a new authorization fixes. Any other
# code is shown as a provider error, with a plain retry.
_RECONNECT_ACTION_CODES = frozenset(
    {"credentials_invalid", "setup_token_used", "no_accounts_linked"}
)


def _sync_failure(code: str, detail: Optional[str] = None) -> dict:
    return {
        "code": code,
        "at": datetime.now(timezone.utc).isoformat(),
        "detail": detail,
    }


def _partial_sync_failure(provider: object) -> Optional[dict]:
    """The failure a sync notes when the provider left a product out (issue
    #2481), or None. The detail is the provider's warning codes (Pluggy's 004
    is the Open Finance monthly limit), never its messages."""
    partial = getattr(provider, "partial_products", None)
    codes = getattr(partial, "warning_codes", None)
    if not isinstance(codes, tuple):
        return None
    return _sync_failure("partial_sync", ",".join(codes) or None)


#: The partial sync a connection still owes (issue #2481), kept apart from
#: the last failure so a provider error in between does not erase it. Cleared
#: only by a sync whose item read says every product came in.
PARTIAL_SYNC_PENDING_KEY = "partial_sync_pending"


def _held_partial_sync_failure(provider: object, conn_settings: dict) -> Optional[dict]:
    """The partial-sync failure this connection keeps when the provider could
    not read whether the products it left out came in (issue #2481): status
    unknown is not status complete. None otherwise."""
    if getattr(provider, "item_status_unknown", False) is not True:
        return None
    pending = conn_settings.get(PARTIAL_SYNC_PENDING_KEY)
    if isinstance(pending, dict) and pending.get("code") == "partial_sync":
        return pending
    return None


def _with_partial_sync_pending(settings: Optional[dict], pending: Optional[dict]) -> dict:
    """Settings with the partial sync still owed set, or cleared when None."""
    current = {
        key: value
        for key, value in (settings or {}).items()
        if key != PARTIAL_SYNC_PENDING_KEY
    }
    if pending is not None:
        current[PARTIAL_SYNC_PENDING_KEY] = pending
    return current


def _sync_failure_for(exc: BaseException) -> dict:
    """What a sync that raised `exc` leaves on the connection (issue #1405).

    The detail is the provider's own code, the HTTP status or the exception's
    type, never its message: a provider's text can carry account ids or
    names."""
    if isinstance(exc, SessionExpiredError):
        return _sync_failure("consent_expired")
    if isinstance(exc, ProviderUserActionRequired):
        if exc.code == "psu_present_required":
            return _sync_failure("psu_present_required", exc.code)
        if exc.code in _RECONNECT_ACTION_CODES:
            return _sync_failure("consent_expired", exc.code)
        return _sync_failure("provider_error", exc.code)
    if isinstance(exc, ProviderRateLimited):
        return _sync_failure("rate_limited")
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code == 429:
        # A provider that does not raise ProviderRateLimited itself.
        return _sync_failure("rate_limited", "HTTP 429")
    if isinstance(status_code, int):
        return _sync_failure("provider_error", f"HTTP {status_code}")
    return _sync_failure("provider_error", type(exc).__name__)


def _parse_aware_datetime(value: object) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _throttle_retry_after(
    provider: object,
    throttled_accounts: set[str],
    retry_after: Optional[float],
    throttled_without_retry_after: bool = False,
) -> Optional[float]:
    """Retry-After to note when a sync fails for another reason after a 429
    on some account. The failure decides the status, but each 429 still sets
    a floor on the next scheduled try: its own Retry-After, or the usual 6
    hours when it gave none. A 429 can be noted by the provider (account
    discovery) or by the sync itself (transaction fetch); the longest wins,
    so a short Retry-After on one account never undercuts the 6 hours another
    account's bare 429 implies."""
    default = RATE_LIMITED_RETRY_DEFAULT.total_seconds()
    floors: list[float] = []
    if throttled_accounts:
        if retry_after is not None:
            floors.append(retry_after)
        if retry_after is None or throttled_without_retry_after:
            floors.append(default)
    throttled = getattr(provider, "rate_limited_account_ids", None)
    if isinstance(throttled, (set, frozenset, list, tuple)) and throttled:
        provider_retry_after = getattr(provider, "rate_limit_retry_after", None)
        has_header = isinstance(provider_retry_after, (int, float))
        if has_header:
            floors.append(float(provider_retry_after))
        if not has_header or (
            getattr(provider, "rate_limited_without_retry_after", False) is True
        ):
            floors.append(default)
    return max(floors) if floors else None


async def sync_connection(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    requesting_user_id: uuid.UUID,
    trigger_provider_refresh: bool = False,
    retry_trade_import: bool = False,
    provider: BankProvider | None = None,
) -> tuple[BankConnection, int, SyncOutcome]:
    """Sync a connection from its provider.

    `provider` is given for a plugin's connection: the plugin already fetched,
    and the provider serves what it returned (`app.plugins.provider`). Its
    credentials stay sealed with the plugin connection, so there are none here.
    """
    # A rate fetched for an imported row must not commit midway: the run
    # writes nothing until its own commit, which holds the workspace first.
    with rates_in_callers_transaction(), recurring_match_service.deferred_following(session):
        return await _sync_connection(
            session, connection_id, workspace_id, requesting_user_id,
            trigger_provider_refresh, retry_trade_import, provider,
        )


async def _sync_connection(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    requesting_user_id: uuid.UUID,
    trigger_provider_refresh: bool,
    retry_trade_import: bool,
    provider: BankProvider | None,
) -> tuple[BankConnection, int, SyncOutcome]:
    connection = await get_connection(
        session, connection_id, workspace_id, for_update=True
    )
    if not connection:
        raise ValueError("Connection not found")
    if connection.status == DISCONNECTED_STATUS:
        raise ConnectionDisconnectedError(
            "This connection was disconnected. Reconnect it to sync again."
        )
    if provider is None and is_plugin_provider(connection.provider):
        raise ProviderNotConfiguredError("This connection is synced by its plugin.")
    if provider is None and not connection.credentials:
        raise ValueError("Credentials not found")
    # The lock above may have waited behind another run, and an administrator
    # may have suspended the workspace meanwhile. Stop before the provider and
    # before anything is written (ADR 0052).
    if await is_suspended(session, workspace_id):
        raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
    # Past the operator's date and above the connection number (ADR 0055):
    # nothing is fetched, nothing is disconnected.
    await quota_service.check_sync(session, workspace_id)

    # Authorization is workspace-scoped and happens before this service is
    # called. Data imported from a bank connection, however, must always be
    # owned by the user who owns that connection — not by whichever workspace
    # member clicked Sync. Mixing those identities creates duplicate holdings
    # and wallets because provider external IDs are unique per user.
    if requesting_user_id != connection.user_id:
        logger.info(
            "Connection %s sync requested by workspace member %s; importing as owner %s",
            connection.id,
            requesting_user_id,
            connection.user_id,
        )
    user_id = connection.user_id
    # Read under the lock: a connection that never synced is reading its
    # whole history now, which the recurring detection runs in full.
    first_sync = connection.last_sync_at is None

    conn_settings = connection.settings or {}
    payee_source = conn_settings.get("payee_source", "auto")
    import_pending = conn_settings.get("import_pending", True)
    use_provider_cats = await admin_service.use_provider_categories(session)

    # Resolve the provider before the error-handling block: an unregistered
    # provider is a server misconfiguration, and the catch-all below would
    # wrongly stamp the (healthy) connection with status="error".
    try:
        provider = provider or get_provider(connection.provider, settings=await resolve_settings(session, connection.workspace_id))
    except ValueError as exc:
        raise ProviderNotConfiguredError(
            f"Provider '{connection.provider}' is not configured. "
            "Ask an administrator to configure it in Settings or through the environment."
        ) from exc

    # Throttled accounts and the longest Retry-After seen, set before the try
    # so a later failure in the run still notes them as the retry floor.
    rate_limited_accounts: set[str] = set()
    retry_after: Optional[float] = None
    # Whether some 429 in this run came without a Retry-After: that throttle
    # still implies the 6-hour default, whatever the others asked for.
    throttled_without_retry_after = False
    # Rows committed by pre-import account registration (so a workspace
    # suspension, reconnect, or disconnect abort can undo untouched rows).
    reg_committed_accounts: list[_RegisteredAccountSnapshot] = []
    reg_committed_links: list[_RegisteredLinkSnapshot] = []
    reg_committed_institution_ids: list[uuid.UUID] = []
    try:
        # Refresh credentials if needed
        credentials = await provider.refresh_credentials(connection.credentials or {})
        connection.credentials = credentials

        # Backfill the institution logo for connections linked before logo
        # capture existed. Best-effort: a failure here must never break sync.
        if not connection.logo_url:
            try:
                logo = _clean_logo_url(await provider.get_institution_logo(credentials))
                if logo:
                    connection.logo_url = logo
            except Exception:
                logger.warning(
                    "Failed to backfill logo for connection %s", connection.id,
                    exc_info=True,
                )

        # When the caller asks for fresh data (typically a user-initiated
        # manual sync), ask the provider to pull from the bank before we
        # read. Providers that don't expose an on-demand refresh return
        # "skipped" via the default implementation and we proceed normally.
        if trigger_provider_refresh:
            outcome = await provider.trigger_refresh(credentials)
            if outcome == "needs_user_action":
                # Surfacing reconnect immediately is better than silently
                # reading stale data the user knows is stale.
                connection.status = "error"
                # This commit keeps the refreshed credentials too, so it is
                # held like the final one (ADR 0052).
                if workspace_id not in await hold_active(session, [workspace_id]):
                    raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
                await session.commit()
                raise ProviderUserActionRequired(
                    "Provider needs the user to reconnect before fetching fresh data",
                    code="credentials_invalid",
                )
            if outcome == "refreshed":
                # Only a refresh the provider actually ran may rest this
                # connection: the beat reads this stamp to decide whether to
                # ask again, so recording an attempt that was skipped or
                # failed would keep it quiet for a whole
                # PROVIDER_REFRESH_THRESHOLD (#1252).
                connection.settings = {
                    **conn_settings,
                    "last_provider_refresh_at": datetime.now(timezone.utc).isoformat(),
                }
            # "refreshed", "skipped", or "failed" all fall through to a read.
            # On "failed" we read whatever cached copy the provider has —
            # better than aborting the entire sync over a transient hiccup.

        # Update accounts
        user = await session.get(User, user_id)
        user_currency = user.primary_currency if user else get_settings().default_currency
        new_tx_ids: list[uuid.UUID] = []
        to_share: list[Transaction] = []
        # Recurring placeholders a bank row filled, shared with the new rows.
        upgraded: list[Transaction] = []
        # Accounts whose balance and whole transaction feed this run read.
        # One skipped, throttled or cut short may be missing rows (a card
        # payment among them), so the card mirror check leaves it out.
        complete_feed_account_ids: set[uuid.UUID] = set()
        merged_count = 0
        live_txn_external_ids: dict[uuid.UUID, set[str]] = {}
        live_booked_txn_external_ids: dict[uuid.UUID, set[str]] = {}
        incomplete_fetch_account_ids: set[uuid.UUID] = set()
        promoted_txn_external_ids: dict[uuid.UUID, set[str]] = {}
        # `is True`: a provider without the property, or a test double, never
        # re-reads by date.
        rereads_by_date = getattr(provider, "rereads_by_date", False) is True
        pending_catch_up = (
            rereads_by_date
            and connection.last_sync_at is not None
            and _pending_catch_up_due(conn_settings, datetime.now(timezone.utc))
        )
        pending_catch_up_failed = False
        accounts_data = await provider.get_accounts(credentials)
        # The provider could not tell whether a connection it last left
        # partial is whole now (issue #2481): keep every account's window and
        # the warning until a read says so.
        held_partial_failure = _held_partial_sync_failure(provider, conn_settings)
        if held_partial_failure is not None:
            setattr(provider, "incomplete_account_ids", {acc.external_id for acc in accounts_data})
        # A provider may note what it learned about the accounts in the
        # credentials (Enable Banking caches account details for background
        # syncs). It updates the dict in place, which the JSON column does not
        # notice on its own.
        connection.credentials = credentials
        flag_modified(connection, "credentials")
        # Accounts the provider skipped because it was throttled (429) on
        # their details or balance. They are missing from accounts_data, so
        # their rows are left as they are; the sync checkpoint must not
        # advance past them, and the connection backs off before retrying.
        provider_rate_limited = getattr(provider, "rate_limited_account_ids", None)
        rate_limited_accounts = (
            set(provider_rate_limited)
            if isinstance(provider_rate_limited, (set, frozenset, list, tuple))
            else set()
        )
        provider_retry_after = getattr(provider, "rate_limit_retry_after", None)
        retry_after = (
            float(provider_retry_after)
            if isinstance(provider_retry_after, (int, float))
            else None
        )
        transactions_fetched = 0
        existing_linked_cards = await session.execute(
            select(AccountCard.account_id, AccountCard.masked_number)
            .join(Account, Account.id == AccountCard.account_id)
            .where(Account.connection_id == connection.id)
        )
        known_linked_card_numbers: dict[uuid.UUID, set[str]] = {}
        for account_id, masked_number in existing_linked_cards:
            known_linked_card_numbers.setdefault(account_id, set()).add(masked_number)
        incoming_external_ids = {acc.external_id for acc in accounts_data}
        incoming_institution_external_ids = frozenset(
            acc.institution_external_id
            for acc in accounts_data
            if acc.institution_external_id
        )
        # Holdings are fetched before the accounts so each account balance
        # knows whether its auto-invested portion is counted as an asset
        # (issue #843). Without a payload (asset sync off or a failed fetch)
        # the deduction is decided from the live synced assets already stored.
        holdings: Optional[list[HoldingData]] = None
        if _sync_assets_enabled(conn_settings):
            holdings = await _fetch_holdings(session, connection, credentials, provider)
        # The provider answered slowly enough for an administrator to suspend
        # the workspace meanwhile: stop before the bank is asked for each
        # account's rows. The check that holds is the one before the commit.
        if await is_suspended(session, workspace_id):
            raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
        auto_invested_deducted = await _resolve_auto_invested_deductions(
            session, connection, holdings, accounts_data
        )
        institution_cache: dict[str, Institution] = {}
        claimed_account_ids: set[uuid.UUID] = set()
        failover_dedup_ids = _failover_dedup_account_ids(conn_settings)
        pending_failover_dedup_ids: set[str] = set()
        cleared_failover_dedup_ids: set[str] = set()
        existing_conn_links = (
            await session.scalars(
                select(AccountConnectionLink).where(
                    AccountConnectionLink.connection_id == connection.id
                )
            )
        ).all()
        connection_had_links = bool(existing_conn_links)
        known_link_ext_ids = {
            link.external_id
            for link in existing_conn_links
            if link.status != "rejected"
        }
        # Serialize cross-connection account matching and creation across
        # concurrent syncs / OAuth callbacks in the same workspace whenever
        # this sync sees an account not yet bound to an existing link. Commit
        # the new accounts and links immediately so the workspace lock is never
        # held across bank bill/transaction reads.
        if any(
            acc_data.external_id not in known_link_ext_ids
            for acc_data in accounts_data
        ):
            await _lock_workspace_for_account_matching(session, workspace_id)
            existing_link_ids_before_reg = {link.id for link in existing_conn_links}
            existing_inst_ids_before_reg = set(
                (
                    await session.scalars(
                        select(Institution.id).where(
                            Institution.connection_id == connection.id
                        )
                    )
                ).all()
            )
            reg_institution_cache: dict[str, Institution] = {}
            reg_claimed_ids: set[uuid.UUID] = set()
            reg_created_accounts: list[_RegisteredAccountSnapshot] = []
            for acc_data in accounts_data:
                reg_inst = await _resolve_institution(
                    session, connection.id, reg_institution_cache, acc_data
                )
                reg_acc, _, reg_status = await _resolve_sync_account(
                    session,
                    connection,
                    acc_data,
                    reg_inst,
                    incoming_external_ids,
                    incoming_institution_external_ids,
                    reg_claimed_ids,
                    rebind_existing=False,
                )
                if reg_acc is not None:
                    reg_claimed_ids.add(reg_acc.id)
                    continue
                if reg_status != "new":
                    continue
                is_cc = acc_data.type == "credit_card"
                new_account = Account(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    connection_id=connection.id,
                    external_id=acc_data.external_id,
                    stable_external_id=acc_data.stable_external_id,
                    account_fingerprint=acc_data.account_fingerprint,
                    name=acc_data.name,
                    display_name=reg_inst.name if reg_inst else None,
                    masked_number=acc_data.masked_number,
                    type=acc_data.type,
                    # Keep the full reported balance until the main sync commit
                    # applies `auto_invested_deducted` alongside `_sync_holdings`,
                    # so a failed transaction fetch never leaves a reduced balance
                    # committed without its holding.
                    balance=_new_account_balance(connection.provider, acc_data, {}),
                    currency=acc_data.currency,
                    credit_limit=acc_data.credit_limit if is_cc else None,
                    statement_close_day=acc_data.statement_close_day if is_cc else None,
                    payment_due_day=acc_data.payment_due_day if is_cc else None,
                    minimum_payment=acc_data.minimum_payment if is_cc else None,
                    card_brand=acc_data.card_brand if is_cc else None,
                    card_level=acc_data.card_level if is_cc else None,
                    shared_balance_group=(
                        f"{connection.id}:{acc_data.shared_balance_group}"
                        if acc_data.shared_balance_group else None
                    ),
                    institution_id=reg_inst.id if reg_inst else None,
                )
                session.add(new_account)
                await session.flush()
                # Refresh numeric columns so PostgreSQL Numeric(15, 2) rounding
                # (e.g. 12.345 -> 12.35) is reflected in the registration
                # snapshot and cleanup does not mistake DB rounding for a user edit.
                await session.refresh(
                    new_account,
                    attribute_names=["balance", "credit_limit", "minimum_payment"],
                )
                reg_created_accounts.append(
                    _RegisteredAccountSnapshot(
                        id=new_account.id,
                        external_id=new_account.external_id,
                        name=new_account.name,
                        display_name=new_account.display_name,
                        type=new_account.type,
                        balance=new_account.balance,
                        credit_limit=new_account.credit_limit,
                        statement_close_day=new_account.statement_close_day,
                        payment_due_day=new_account.payment_due_day,
                        minimum_payment=new_account.minimum_payment,
                        card_brand=new_account.card_brand,
                        card_level=new_account.card_level,
                    )
                )
                await _ensure_account_link(
                    session,
                    workspace_id,
                    new_account.id,
                    connection.id,
                    acc_data,
                    is_primary_feed=True,
                    status="active",
                    last_synced_at=(
                        connection.last_sync_at if not connection_had_links else None
                    ),
                )
                reg_claimed_ids.add(new_account.id)
            await session.flush()
            reg_created_links: list[_RegisteredLinkSnapshot] = [
                _RegisteredLinkSnapshot(
                    id=link.id,
                    account_id=link.account_id,
                    external_id=link.external_id,
                    status=link.status,
                    is_primary_feed=link.is_primary_feed,
                    last_synced_at=link.last_synced_at,
                )
                for link in (
                    await session.scalars(
                        select(AccountConnectionLink).where(
                            AccountConnectionLink.connection_id == connection.id
                        )
                    )
                ).all()
                if link.id not in existing_link_ids_before_reg
            ]
            reg_created_institution_ids = [
                inst.id
                for inst in reg_institution_cache.values()
                if inst.id not in existing_inst_ids_before_reg
            ]
            if reg_created_accounts or reg_created_links:
                connection.credentials = credentials
                flag_modified(connection, "credentials")
                expected_external_id = connection.external_id
                expected_credentials_json = json.dumps(
                    credentials or {}, sort_keys=True, default=str
                )
                expected_reconnect_generation = (connection.settings or {}).get(
                    RECONNECT_GENERATION_KEY
                )
                expected_sync_revision = (connection.settings or {}).get(
                    SYNC_REVISION_KEY
                )
                expected_last_sync_at = connection.last_sync_at
                # Hold the workspace active through the registration commit so a
                # concurrent suspension either lands first (stopping with nothing
                # written) or waits for this commit (ADR 0052).
                if workspace_id not in await hold_active(session, [workspace_id]):
                    raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
                await session.commit()
                reg_committed_accounts = reg_created_accounts
                reg_committed_links = reg_created_links
                reg_committed_institution_ids = reg_created_institution_ids
                reloaded = await get_connection(
                    session, connection_id, workspace_id, for_update=True
                )
                if not reloaded or reloaded.status == DISCONNECTED_STATUS:
                    raise ConnectionDisconnectedError("Connection was removed during sync")
                reloaded_settings = reloaded.settings or {}
                reloaded_credentials_json = json.dumps(
                    reloaded.credentials or {}, sort_keys=True, default=str
                )
                if (
                    reloaded.external_id != expected_external_id
                    or reloaded_credentials_json != expected_credentials_json
                    or reloaded_settings.get(RECONNECT_GENERATION_KEY)
                    != expected_reconnect_generation
                    or (
                        expected_last_sync_at is not None
                        and reloaded.last_sync_at is None
                    )
                ):
                    raise ConnectionReconnectedError(
                        "Connection was reconnected during sync"
                    )
                if (
                    reloaded_settings.get(SYNC_REVISION_KEY) != expected_sync_revision
                    or not _same_optional_timestamp(
                        reloaded.last_sync_at, expected_last_sync_at
                    )
                ):
                    # Another sync committed fresher account data and checkpoints
                    # while we briefly released the connection row lock after
                    # registration; discard our older pre-gap snapshot without
                    # overwriting its newer balances or transactions.
                    await session.rollback()
                    if (
                        reg_committed_links
                        or reg_committed_accounts
                        or reg_committed_institution_ids
                    ):
                        await _undo_committed_account_registration(
                            session,
                            connection_id,
                            workspace_id,
                            created_links=reg_committed_links,
                            created_accounts=reg_committed_accounts,
                            institution_ids=reg_committed_institution_ids,
                        )
                    fresh = (
                        await get_connection(session, connection_id, workspace_id)
                        or reloaded
                    )
                    failure = (fresh.settings or {}).get(LAST_SYNC_FAILURE_KEY)
                    if isinstance(failure, dict) and failure.get("code") == "rate_limited":
                        return fresh, 0, "rate_limited"
                    return fresh, 0, "refreshed"
                connection = reloaded
                conn_settings = reloaded_settings
                failover_dedup_ids = _failover_dedup_account_ids(conn_settings)
                connection_had_links = True
        unpublished_zero_cards: dict[uuid.UUID, Account] = {}
        reserve_accounts: list[tuple[Account, Optional[list[ReservedBalanceData]]]] = []
        for acc_data in accounts_data:
            institution = await _resolve_institution(
                session, connection.id, institution_cache, acc_data
            )
            account, active_link, match_status = await _resolve_sync_account(
                session,
                connection,
                acc_data,
                institution,
                incoming_external_ids,
                incoming_institution_external_ids,
                claimed_account_ids,
            )
            if account is not None:
                claimed_account_ids.add(account.id)

            if match_status == "pending":
                continue

            promoted = False
            if match_status == "secondary" and account is not None and active_link is not None:
                if acc_data.stable_external_id is not None:
                    active_link.stable_external_id = acc_data.stable_external_id
                if acc_data.account_fingerprint is not None:
                    active_link.account_fingerprint = prefer_fingerprint(
                        active_link.account_fingerprint,
                        acc_data.account_fingerprint,
                        fallback_fps=acc_data.fallback_account_fingerprints,
                    )
                if account.is_closed:
                    continue
                promoted = await _maybe_promote_secondary_link(
                    session,
                    account,
                    active_link,
                    connection,
                    acc_data,
                    user_id,
                    institution=institution,
                )
                if not promoted:
                    if not account.is_closed:
                        account.balance = _provider_to_internal_balance(
                            connection.provider,
                            account.type,
                            _account_balance(acc_data, account.type, auto_invested_deducted),
                            available_credit=acc_data.available_credit,
                            credit_limit=(
                                acc_data.credit_limit
                                if acc_data.credit_limit is not None
                                else account.credit_limit
                            ),
                        )
                        await _maybe_copy_secondary_fingerprint(
                            session,
                            account,
                            connection,
                            acc_data,
                            require_matching_institution=True,
                        )
                    continue

            if account is not None:
                if match_status == "primary" and account.external_id != acc_data.external_id:
                    old_external_id = account.external_id
                    account.external_id = acc_data.external_id
                    await _rekey_reserve_assets(
                        session, connection, old_external_id, acc_data.external_id
                    )
                is_joint_or_failover = (
                    promoted
                    or str(account.id) in failover_dedup_ids
                    or any(
                        link.connection_id != connection.id and link.status == "active"
                        for link in (account.connection_links or [])
                    )
                )
                needs_ownership_heal = (
                    account.user_id != user_id
                    or account.workspace_id != connection.workspace_id
                )
                needs_workspace_sync = account.workspace_id != connection.workspace_id
                account.user_id = user_id
                account.workspace_id = connection.workspace_id
                if not is_joint_or_failover and needs_ownership_heal:
                    await session.execute(
                        update(Transaction)
                        .where(
                            Transaction.account_id == account.id,
                            Transaction.source == "sync",
                        )
                        .values(user_id=user_id, workspace_id=connection.workspace_id)
                    )
                    await asset_income_service.release_moved_credits(
                        session,
                        select(Transaction.id).where(
                            Transaction.account_id == account.id,
                            Transaction.source == "sync",
                        ),
                    )
                    await session.execute(
                        update(TransactionCategoryLine)
                        .where(
                            TransactionCategoryLine.transaction_id.in_(
                                select(Transaction.id).where(
                                    Transaction.account_id == account.id,
                                    Transaction.source == "sync",
                                )
                            )
                        )
                        .values(workspace_id=connection.workspace_id)
                    )
                    await session.execute(
                        update(CreditCardBill)
                        .where(CreditCardBill.account_id == account.id)
                        .values(user_id=user_id, workspace_id=connection.workspace_id)
                    )
                    # Linked cards follow their account, labels included.
                    await session.execute(
                        update(AccountCard)
                        .where(AccountCard.account_id == account.id)
                        .values(workspace_id=connection.workspace_id)
                    )
                elif needs_workspace_sync:
                    await session.execute(
                        update(Transaction)
                        .where(
                            Transaction.account_id == account.id,
                            Transaction.source == "sync",
                        )
                        .values(workspace_id=connection.workspace_id)
                    )
                    await asset_income_service.release_moved_credits(
                        session,
                        select(Transaction.id).where(
                            Transaction.account_id == account.id,
                            Transaction.source == "sync",
                        ),
                    )
                    await session.execute(
                        update(TransactionCategoryLine)
                        .where(
                            TransactionCategoryLine.transaction_id.in_(
                                select(Transaction.id).where(
                                    Transaction.account_id == account.id,
                                    Transaction.source == "sync",
                                )
                            )
                        )
                        .values(workspace_id=connection.workspace_id)
                    )
                    await session.execute(
                        update(CreditCardBill)
                        .where(CreditCardBill.account_id == account.id)
                        .values(workspace_id=connection.workspace_id)
                    )
                    await session.execute(
                        update(AccountCard)
                        .where(AccountCard.account_id == account.id)
                        .values(workspace_id=connection.workspace_id)
                    )

            # Honor user intent: a closed connected account stays closed and is
            # not touched by sync. The row is left alone (no balance/name
            # rewrite, no new transactions) but the connection link is kept so
            # the next sync still finds it here instead of creating a duplicate
            # active account (issue #90). Its institution pointer still follows
            # the provider, though — otherwise a renamed org's abandoned row
            # would stay pinned forever and keep a single-bank link presenting
            # as multi-institution.
            if account and account.is_closed:
                if institution is not None and account.institution_id != institution.id:
                    account.institution_id = institution.id
                # Its reserves stop counting with it, as if they had left.
                reserve_accounts.append((account, []))
                continue

            if account:
                # Normalize the provider sign using the account's CURRENT type,
                # which reflects any user override (sync never rewrites `type`).
                # SimpleFIN reports card debt as negative under a "checking"
                # label; once the user overrides the type to credit_card the
                # downstream sites negate it, so store positive-for-debt to keep
                # them provider-agnostic and avoid double-counting. A loan reads
                # the same way whatever the provider called the account.
                account.balance = _provider_to_internal_balance(
                    connection.provider,
                    account.type,
                    _account_balance(acc_data, account.type, auto_invested_deducted),
                    available_credit=acc_data.available_credit,
                    # The limit the row will hold after this sync: a card that
                    # only reports its free credit needs it to state the debt
                    # (issue #624).
                    credit_limit=(
                        acc_data.credit_limit
                        if acc_data.credit_limit is not None
                        else account.credit_limit
                    ),
                )
                account.name = acc_data.name
                # Backfills existing accounts on their next sync. Only written
                # when the provider actually returns an identifier, so a payload
                # that intermittently omits it can't blank out a known mask.
                if acc_data.masked_number is not None:
                    account.masked_number = acc_data.masked_number
                # Backfills existing accounts on their next sync, same rule as
                # masked_number: provider-owned, and a payload that omits it
                # must not blank a value that is already known.
                if acc_data.stable_external_id is not None:
                    account.stable_external_id = acc_data.stable_external_id
                if acc_data.account_fingerprint is not None:
                    account.account_fingerprint = prefer_fingerprint(
                        account.account_fingerprint,
                        acc_data.account_fingerprint,
                        fallback_fps=acc_data.fallback_account_fingerprints,
                    )
                if active_link is not None:
                    if acc_data.stable_external_id is not None:
                        active_link.stable_external_id = acc_data.stable_external_id
                    if acc_data.account_fingerprint is not None:
                        active_link.account_fingerprint = prefer_fingerprint(
                            active_link.account_fingerprint,
                            acc_data.account_fingerprint,
                            fallback_fps=acc_data.fallback_account_fingerprints,
                        )
                # Backfills existing accounts on next sync (issue #345).
                if institution is not None:
                    account.institution_id = institution.id
                    # Only when the user hasn't named the account themselves —
                    # never overwrite a manual display_name.
                    if account.display_name is None:
                        account.display_name = institution.name
                if acc_data.type == "credit_card":
                    # Preserve existing CC metadata when the provider doesn't
                    # expose it. Pluggy's creditData fields (limit, close/due
                    # dates, minimum payment, brand/level) are intermittently
                    # null even on connectors that have them elsewhere, and
                    # users may have filled them in manually via the edit
                    # dialog. Treat user input + previously-synced values as
                    # the higher source of truth than a fresh None.
                    if acc_data.credit_limit is not None:
                        account.credit_limit = acc_data.credit_limit
                    cycle_days = (account.statement_close_day, account.payment_due_day)
                    if acc_data.statement_close_day is not None:
                        account.statement_close_day = acc_data.statement_close_day
                    if acc_data.payment_due_day is not None:
                        account.payment_due_day = acc_data.payment_due_day
                    # New cycle days move the rows no bill is linked to onto
                    # other bills, as when the user edits them; a stale
                    # effective_date would keep such a row on its old bill
                    # while the new cycle also counts it (internal QA task 801).
                    if (
                        account.type == "credit_card"
                        and (account.statement_close_day, account.payment_due_day)
                        != cycle_days
                    ):
                        await _recompute_effective_dates(session, account)
                    if acc_data.minimum_payment is not None:
                        account.minimum_payment = acc_data.minimum_payment
                    if acc_data.card_brand is not None:
                        account.card_brand = acc_data.card_brand
                    if acc_data.card_level is not None:
                        account.card_level = acc_data.card_level
                    account.shared_balance_group = (
                        f"{connection.id}:{acc_data.shared_balance_group}"
                        if acc_data.shared_balance_group else None
                    )
            else:
                is_cc = acc_data.type == "credit_card"
                account = Account(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    connection_id=connection.id,
                    external_id=acc_data.external_id,
                    stable_external_id=acc_data.stable_external_id,
                    account_fingerprint=acc_data.account_fingerprint,
                    name=acc_data.name,
                    display_name=institution.name if institution else None,
                    masked_number=acc_data.masked_number,
                    type=acc_data.type,
                    balance=_provider_to_internal_balance(
                        connection.provider,
                        acc_data.type,
                        _account_balance(acc_data, acc_data.type, auto_invested_deducted),
                        available_credit=acc_data.available_credit,
                        credit_limit=acc_data.credit_limit if is_cc else None,
                    ),
                    currency=acc_data.currency,
                    credit_limit=acc_data.credit_limit if is_cc else None,
                    statement_close_day=acc_data.statement_close_day if is_cc else None,
                    payment_due_day=acc_data.payment_due_day if is_cc else None,
                    minimum_payment=acc_data.minimum_payment if is_cc else None,
                    card_brand=acc_data.card_brand if is_cc else None,
                    card_level=acc_data.card_level if is_cc else None,
                    shared_balance_group=(
                        f"{connection.id}:{acc_data.shared_balance_group}"
                        if acc_data.shared_balance_group else None
                    ),
                    institution_id=institution.id if institution else None,
                )
                session.add(account)
                await session.flush()
                active_link = await _ensure_account_link(
                    session,
                    workspace_id,
                    account.id,
                    connection.id,
                    acc_data,
                    is_primary_feed=True,
                    status="active",
                    last_synced_at=(
                        connection.last_sync_at if not connection_had_links else None
                    ),
                )

            await _sync_reserved_balances(session, account, acc_data)
            reserve_accounts.append((account, acc_data.reserved_balances))

            # Fetch the bills feed before transactions so transaction → bill
            # FK resolution happens in-memory (no N+1). Empty dict for non-CC
            # accounts or providers without /bills.
            bills_by_external_id = await _sync_credit_card_bills(
                session, user_id, account, provider, credentials
            )

            # Stored rows first: a pending row an older parser read the other
            # way round must match the posted entry that settles it below.
            await _reread_stored_rows(
                session,
                provider,
                account,
                payee_source=payee_source,
                account_currency=acc_data.currency or user_currency,
                user_currency=user_currency,
            )

            # Fetch and sync transactions. The 14-day rewind is on Pluggy's
            # `createdAt` (when their row was inserted), so it picks up rows
            # Pluggy ingested late but backdated. A row keeps its `createdAt`
            # when it posts, so pending rows older than the window are
            # re-read by date after this loop. Dedup on external_id below
            # handles overlap cheaply.
            #
            # Use the per-feed transaction checkpoint (`active_link.last_synced_at`)
            # so a newly promoted secondary feed or newly independent account
            # after rejecting a pending link requests full history (`since=None`)
            # until its own first transaction import completes whole.
            feed_last_sync = (
                active_link.last_synced_at
                if active_link is not None
                else connection.last_sync_at
            )
            if connection.last_sync_at is None:
                feed_last_sync = None
            since: Optional[date] = None
            if feed_last_sync is not None and connection.last_sync_at is not None:
                since = min(
                    feed_last_sync.date(), connection.last_sync_at.date()
                ) - timedelta(days=14)
            try:
                transactions_data = _for_account(
                    provider,
                    account,
                    await provider.get_transactions(
                        credentials, acc_data.external_id, since, payee_source=payee_source
                    ),
                    payee_source,
                    holder=acc_data.holder,
                )
            except ProviderRateLimited as exc:
                # The provider throttled this account's transaction fetch
                # (PSD2 caps are per resource). Skip its transactions for this
                # run instead of rolling back the accounts already imported:
                # its existing transactions are left intact and the checkpoint
                # below does not advance, so the next sync retries the same
                # window. The balance above did come through, so reconcile the
                # opening balance against it as a normal run would.
                rate_limited_accounts.add(acc_data.external_id)
                if promoted:
                    pending_failover_dedup_ids.add(str(account.id))
                if exc.retry_after is not None:
                    retry_after = max(retry_after or 0.0, exc.retry_after)
                else:
                    throttled_without_retry_after = True
                logger.warning(
                    "Sync %s: provider rate-limited transactions for account %s; "
                    "skipping it for this run",
                    connection_id,
                    acc_data.external_id,
                )
                if _has_unpublished_zero_card_balance(connection.provider, account, acc_data):
                    account.balance = await _derive_unpublished_credit_card_balance(
                        session, account
                    )
                    unpublished_zero_cards[account.id] = account
                await sync_opening_balance_for_connected_account(session, account)
                continue
            transactions_fetched += 1
            fetched_since_map = getattr(provider, "fetched_since_by_account", None)
            eb_fetch_since = (
                fetched_since_map.get(acc_data.external_id)
                if isinstance(fetched_since_map, dict)
                else None
            )
            if eb_fetch_since is None:
                eb_fetch_since = since

            # Every id the provider returned, pending ones included, so the
            # phantom cleanup still sees a pending row the filter below skips.
            live_txn_external_ids[account.id] = {
                txn.external_id for txn in transactions_data
            }
            live_booked_txn_external_ids[account.id] = {
                txn.external_id
                for txn in transactions_data
                if txn.status == "posted" and not _entry_never_settled(txn.raw_data)
            }
            # Entries the bank lists as cancelled are not imported, but they
            # are still listed: a hold stored under one has not settled.
            cancelled = getattr(provider, "cancelled_transaction_ids", None)
            if isinstance(cancelled, dict):
                live_txn_external_ids[account.id] |= cancelled.get(
                    acc_data.external_id, set()
                )
            incomplete = getattr(provider, "incomplete_account_ids", None)
            under_covered = getattr(provider, "under_covered_account_ids", None)
            is_under_covered = (
                isinstance(under_covered, set)
                and acc_data.external_id in under_covered
            )
            if (
                (isinstance(incomplete, set) and acc_data.external_id in incomplete)
                or is_under_covered
            ):
                incomplete_fetch_account_ids.add(account.id)
            if _feed_came_whole(provider, acc_data.external_id):
                complete_feed_account_ids.add(account.id)
                if active_link is not None:
                    active_link.last_synced_at = datetime.now(timezone.utc)
            # What the listing calls pending, kept before the filter below: a
            # debit it still calls pending pays no scheduled row (#1735).
            listed_pending_ids = {
                t.external_id for t in transactions_data if t.status != "posted"
            }
            if not import_pending:
                transactions_data = [t for t in transactions_data if t.status != "pending"]

            incoming_txn_external_ids = {txn.external_id for txn in transactions_data}
            # A booked entry can claim the pending hold it settles only on an
            # Enable Banking connection (Path 6 of `_find_synced_duplicate`).
            # A fetch cut short, or one whose pages stopped before the last,
            # can't tell a pending hold that left the feed from one it never
            # reached, so it claims no holds.
            truncated = getattr(provider, "truncated_account_ids", None)
            partial_feed = account.id in incomplete_fetch_account_ids or (
                isinstance(truncated, set) and acc_data.external_id in truncated
            )
            claims_holds = connection.provider == "enable_banking" and not partial_feed
            # A pending row that left a complete feed was cancelled. Enable
            # Banking's feed always is; a provider plugin says so with
            # `complete_feed` in its manifest. Claiming holds (above) stays
            # Enable Banking's: it compares that provider's merchant fields.
            vouches_feed = getattr(provider, "complete_feed", False) is True
            expires_holds = (connection.provider == "enable_banking" or vouches_feed) and not partial_feed
            hold_live_ids = live_txn_external_ids[account.id] if claims_holds else None
            account_failover_dedup = promoted or (str(account.id) in failover_dedup_ids)
            allow_untagged_feed = not (
                account_failover_dedup and connection.provider != "enable_banking"
            )
            claimed_booked_ids: set[uuid.UUID] = set()
            # Posted debits that settled a pending row in this listing (#1735).
            settled_pending_ids: set[str] = set()
            booked_rekey_cache = _BookedRekeyCache()
            matched_incoming_external_ids: set[str] = set()
            if incoming_txn_external_ids:
                matched_incoming_external_ids = {
                    ext_id
                    for ext_id, src_conn_id in (
                        await session.execute(
                            select(
                                Transaction.external_id,
                                Transaction.source_connection_id,
                            ).where(
                                Transaction.account_id == account.id,
                                Transaction.external_id.in_(incoming_txn_external_ids),
                            )
                        )
                    ).all()
                    if ext_id is not None
                    and _source_conn_matches_feed(
                        src_conn_id, connection.id, allow_untagged=allow_untagged_feed
                    )
                }
            acct_currency = acc_data.currency or user_currency
            ordered_transactions_data = _order_sync_batch(
                transactions_data, connection.provider, account_failover_dedup
            )
            for txn_data in ordered_transactions_data:
                incoming_currency = txn_data.currency or acct_currency
                await _remember_linked_card(
                    session, account, txn_data.card_masked_number, known_linked_card_numbers
                )
                existing = await session.execute(
                    select(Transaction)
                    .where(
                        Transaction.account_id == account.id,
                        Transaction.external_id == txn_data.external_id,
                    )
                    .order_by(Transaction.created_at)
                )
                # Match by external_id only within the SAME feed (never another
                # feed's row that happens to reuse the same local ID string).
                # Reconcile onto the oldest same-feed match so a stray duplicate
                # is harmless and never grows.
                existing_tx = next(
                    (
                        row
                        for row in existing.scalars()
                        if _tx_matches_feed(
                            row, connection.id, allow_untagged=allow_untagged_feed
                        )
                    ),
                    None,
                )
                if existing_tx:
                    if existing_tx.source_connection_id is None:
                        existing_tx.source_connection_id = connection.id
                    matched_incoming_external_ids.add(txn_data.external_id)
                    booked_rekey_cache.invalidate(
                        item_ext_id=txn_data.external_id, cand_id=existing_tx.id
                    )
                    # User-flagged rows are frozen: skip status/bill drift so
                    # a re-sync can't revive a transaction the user hid.
                    if existing_tx.is_ignored:
                        continue
                    if existing_tx.status == "pending" and txn_data.status == "posted":
                        manual_description = await read_description_is_manual(
                            session, existing_tx
                        )
                    else:
                        manual_description = description_is_manual(existing_tx)
                    became_posted = existing_tx.status == "pending" and txn_data.status == "posted"
                    payee_was_empty = existing_tx.payee_id is None
                    amount_before = existing_tx.amount
                    linked_payee_id = await _refresh_provider_values(
                        session,
                        provider,
                        existing_tx,
                        txn_data,
                        payee_source=payee_source,
                        account_currency=acc_data.currency or user_currency,
                        user_currency=user_currency,
                        account_type=account.type,
                    )
                    _merge_sync_metadata(existing_tx, txn_data)
                    if existing_tx.status == "pending" and txn_data.status == "posted":
                        existing_tx.status = "posted"
                        if (
                            connection.provider == "enable_banking"
                            and existing_tx.date != txn_data.date
                        ):
                            _mark_settled_hold_date(existing_tx)
                        settled_pending_ids.add(txn_data.external_id)
                        await apply_rules_to_settled_transaction(
                            session, user_id, existing_tx,
                            manual_description=manual_description,
                            synced_payee_id=(
                                linked_payee_id if payee_was_empty else None
                            ),
                        )
                    # Self-heal bill linkage: a tx that pre-dates the bills
                    # feature (or whose bill we hadn't ingested last time)
                    # picks up bill_id + bank-truth effective_date on the
                    # first sync after the bill becomes available. Same
                    # branch covers re-bucketing if the bank moved a tx to
                    # a different bill (e.g. a chargeback).
                    _relink_bill(existing_tx, txn_data, account, bills_by_external_id)
                    # A bill following amounts also follows the bank correcting
                    # the latest posted charge it is linked to.
                    if became_posted or (
                        existing_tx.status == "posted"
                        and existing_tx.amount != amount_before
                    ):
                        await _follow_posted_recurring(session, existing_tx, txn_data)
                    continue

                # Pass 2: Fuzzy match against manual transactions
                fuzzy_match = await _fuzzy_match_manual(session, account.id, txn_data)
                if fuzzy_match:
                    matched_incoming_external_ids.add(txn_data.external_id)
                    booked_rekey_cache.invalidate(
                        item_ext_id=txn_data.external_id, cand_id=fuzzy_match.id
                    )
                    if fuzzy_match.is_ignored:
                        continue
                    claimed_booked_ids.add(fuzzy_match.id)
                    _merge_sync_metadata(fuzzy_match, txn_data)
                    fuzzy_match.source = "sync"
                    fuzzy_match.source_connection_id = connection.id
                    # The bank just confirmed the row the user typed (#15).
                    fuzzy_match.is_paid = True
                    _mark_adopted_manual(fuzzy_match)
                    merged_count += 1
                    continue

                # An under-covered feed shows only some of the equal purchases, so
                # any match, by timestamp too, could bind the wrong one. Wait for
                # the full read.
                if (
                    account_failover_dedup
                    and connection.provider != "enable_banking"
                    and is_under_covered
                    and await _should_defer_under_covered_failover_booked(
                        session,
                        account.id,
                        txn_data,
                        incoming_txn_external_ids,
                        provider=connection.provider,
                        default_currency=acct_currency,
                        source_connection_id=connection.id,
                        allow_untagged=allow_untagged_feed,
                    )
                ):
                    continue

                # Pass 3: pending↔posted twin (and the credit-card
                # installment variant). When the same logical operation
                # comes back under a new external id with a different
                # status, fingerprint match collapses it instead of letting
                # both rows land.
                synced_dup = await _find_synced_duplicate(
                    session,
                    account.id,
                    txn_data,
                    incoming_txn_external_ids,
                    live_external_ids=hold_live_ids,
                    incoming_batch=ordered_transactions_data,
                    eb_payload_dates=connection.provider == "enable_banking",
                    fetch_since=eb_fetch_since,
                    provider=connection.provider,
                    allow_booked_dedup=account_failover_dedup and not is_under_covered,
                    claimed_booked_ids=claimed_booked_ids,
                    matched_incoming_external_ids=matched_incoming_external_ids,
                    default_currency=acct_currency,
                    source_connection_id=connection.id,
                    allow_untagged=allow_untagged_feed,
                    booked_rekey_cache=booked_rekey_cache,
                )
                if synced_dup:
                    matched_incoming_external_ids.add(txn_data.external_id)
                    if not _is_stale_pending_twin(synced_dup, txn_data):
                        claimed_booked_ids.add(synced_dup.id)
                    settles = synced_dup.status == "pending" and txn_data.status == "posted"
                    if settles:
                        manual_description = await read_description_is_manual(
                            session, synced_dup
                        )
                    if synced_dup.original_description is None:
                        synced_dup.original_description = txn_data.description
                    if txn_data.card_masked_number is not None and not (
                        synced_dup.card_masked_number is not None
                        and synced_dup.status == "posted" and txn_data.status == "pending"
                    ):
                        synced_dup.card_masked_number = txn_data.card_masked_number
                    if settles:
                        # Posted truth wins: swap in the new id so subsequent
                        # syncs match by external_id and update raw_data.
                        synced_dup.status = "posted"
                        synced_dup.source_connection_id = connection.id
                        settled_pending_ids.add(txn_data.external_id)
                        linked_payee_id = await _refresh_twin_payee(
                            session, synced_dup, txn_data
                        )
                        had_payee = bool(synced_dup.payee)
                        _merge_sync_metadata(
                            synced_dup,
                            txn_data,
                            replace_external_id=synced_dup.source == "sync",
                        )
                        if (
                            connection.provider == "enable_banking"
                            and synced_dup.date != txn_data.date
                        ):
                            _mark_settled_hold_date(synced_dup)
                        await _refresh_account_charge(
                            session, synced_dup, txn_data,
                            account_currency=acc_data.currency or user_currency,
                            user_currency=user_currency,
                        )
                        # A hold that named nobody gets the payee only now;
                        # link it like a row inserted with it.
                        if (
                            not had_payee
                            and synced_dup.payee
                            and synced_dup.payee_id is None
                        ):
                            synced_dup.payee_id = (
                                await get_or_create_payee(
                                    session,
                                    user_id,
                                    synced_dup.payee,
                                    workspace_id=workspace_id,
                                    tax_id_kind=txn_data.payee_tax_id_kind,
                                    tax_id_value=txn_data.payee_tax_id_value,
                                )
                            ).id
                            linked_payee_id = synced_dup.payee_id
                        await apply_rules_to_settled_transaction(
                            session, user_id, synced_dup,
                            manual_description=manual_description,
                            synced_payee_id=linked_payee_id,
                        )
                        _relink_bill(synced_dup, txn_data, account, bills_by_external_id)
                        await _follow_posted_recurring(session, synced_dup, txn_data)
                    elif (
                        synced_dup.external_id != txn_data.external_id
                        or synced_dup.source_connection_id != connection.id
                    ):
                        # Same logical posted row re-keyed by a provider such
                        # as SimpleFIN or Enable Banking, or adopted across
                        # feeds during failover. Keep the user's row and move
                        # its idempotency key and owning feed forward instead
                        # of inserting a twin. A stale pending twin of a posted
                        # row moves nothing.
                        old_raw = (
                            synced_dup.raw_data
                            if isinstance(synced_dup.raw_data, dict)
                            else {}
                        )
                        old_date = synced_dup.date
                        await _refresh_twin_payee(session, synced_dup, txn_data)
                        takes_key = _takes_twin_key(synced_dup, txn_data)
                        _merge_sync_metadata(
                            synced_dup,
                            txn_data,
                            replace_external_id=takes_key,
                        )
                        if takes_key:
                            synced_dup.source_connection_id = connection.id
                        await _refresh_eb_rekeyed_booked_date(
                            session,
                            connection.provider,
                            account,
                            synced_dup,
                            txn_data,
                            old_raw=old_raw,
                            old_date=old_date,
                            takes_key=takes_key,
                            bills_by_external_id=bills_by_external_id,
                            account_currency=acct_currency,
                            user_currency=user_currency,
                        )
                    continue

                if (
                    account_failover_dedup
                    and (
                        (
                            connection.provider == "enable_banking"
                            and partial_feed
                            and await _should_defer_partial_eb_failover_booked(
                                session,
                                account.id,
                                txn_data,
                                incoming_txn_external_ids,
                                default_currency=acct_currency,
                            )
                        )
                    )
                ):
                    continue

                converted = _bank_converted_amount(
                    txn_data, acct_currency, user_currency
                )
                installment_source = await _find_installment_source(
                    session, account.id, txn_data
                )
                category_id = installment_source.category_id if installment_source else None
                # The previous parcel was split: this one starts with the same parts.
                split_source = (
                    installment_source
                    if installment_source is not None and installment_source.has_category_lines
                    else None
                )
                recurring_link_for_split = None
                if category_id is None:
                    category_id = await _match_pluggy_category(
                        session,
                        workspace_id,
                        txn_data.pluggy_category,
                        enabled=use_provider_cats,
                    )

                sync_payee_id = None
                if txn_data.payee:
                    sync_payee_entity = await get_or_create_payee(
                        session,
                        user_id,
                        txn_data.payee,
                        workspace_id=workspace_id,
                        tax_id_kind=txn_data.payee_tax_id_kind,
                        tax_id_value=txn_data.payee_tax_id_value,
                    )
                    sync_payee_id = sync_payee_entity.id

                bill = (
                    bills_by_external_id.get(txn_data.bill_external_id)
                    if txn_data.bill_external_id
                    else None
                )
                transaction = Transaction(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    account_id=account.id,
                    external_id=txn_data.external_id,
                    source_connection_id=connection.id,
                    description=txn_data.description,
                    original_description=txn_data.description,
                    amount=txn_data.amount,
                    currency=incoming_currency,
                    date=txn_data.date,
                    type=txn_data.type,
                    source="sync",
                    # A charge the bank brings in is new to the person until
                    # they look at it (issue #636).
                    is_read=False,
                    status=txn_data.status,
                    payee=txn_data.payee,
                    payee_id=sync_payee_id,
                    notes=txn_data.notes,
                    raw_data=txn_data.raw_data,
                    category_id=None,
                    installment_number=txn_data.installment_number,
                    total_installments=txn_data.total_installments,
                    installment_total_amount=txn_data.installment_total_amount,
                    installment_purchase_date=txn_data.installment_purchase_date,
                    bill_id=bill.id if bill else None,
                    card_masked_number=txn_data.card_masked_number,
                    card_credit_kind=txn_data.card_credit_kind,
                )
                apply_effective_date(
                    transaction,
                    account,
                    bill_due_date=bill.due_date if bill else None,
                )
                if split_source is not None:
                    category_line_service.copy_lines_to(transaction, split_source.category_lines)
                preview = await preview_rules_for_transaction(
                    session, user_id, transaction
                )

                # Normalize before recurring reconciliation. A generated
                # placeholder is upgraded in place; otherwise the normalized
                # candidate may fulfill an active definition, which advances so
                # later generation cannot duplicate the occurrence.
                placeholder = (
                    await recurring_match_service.find_placeholder_for_incoming(
                        session,
                        account.id,
                        txn_data.amount,
                        incoming_currency,
                        txn_data.type,
                        txn_data.date,
                        preview.description,
                        payee_id=preview.payee_id,
                    )
                )
                if placeholder:
                    if placeholder.is_ignored:
                        continue
                    placeholder.external_id = txn_data.external_id
                    placeholder.source = "sync"
                    placeholder.source_connection_id = connection.id
                    # The bill's charge reached the statement (#15).
                    placeholder.is_paid = True
                    placeholder.status = txn_data.status
                    placeholder.raw_data = txn_data.raw_data
                    if txn_data.card_masked_number is not None:
                        placeholder.card_masked_number = txn_data.card_masked_number
                    placeholder.card_credit_kind = txn_data.card_credit_kind
                    # The person knows the generated placeholder, not the bank
                    # charge that replaced it, so the row rejoins the review
                    # queue (issue #636). This runs once, on the transition:
                    # later syncs find the row by external_id above and leave
                    # its read state alone.
                    placeholder.is_read = False
                    # Same shape as the import path: fold in the `preview` the
                    # rules already produced from the incoming charge instead of
                    # re-running them against the placeholder, whose description
                    # is the recurring definition's own wording. Existing values
                    # win, the charge fills the empty ones, and only its
                    # provenance is recorded outright.
                    placeholder.original_description = txn_data.description
                    # A bill kept in a foreign currency is answered by a
                    # charge in the account's own (#1073): the row takes the
                    # charged currency.
                    expected_currency = placeholder.currency
                    currency_changed = placeholder.currency != incoming_currency
                    placeholder.currency = incoming_currency
                    amount_changed = (
                        as_stored_amount(Decimal(str(placeholder.amount)))
                        != as_stored_amount(Decimal(str(txn_data.amount)))
                    )
                    if (
                        amount_changed
                        or converted is not None
                        or txn_data.amount_in_account_currency is not None
                        or currency_changed
                    ):
                        # Matched under a tolerance, or the bank said what the
                        # charge cost in the primary currency: the row now
                        # stands for what was actually charged, not for what
                        # the bill expected.
                        expected_amount = placeholder.amount
                        placeholder.amount = txn_data.amount
                        # A conversion typed for the placeholder's expected
                        # charge no longer holds once the synced charge
                        # replaces the amount, currency, or bank conversion
                        # (ADR 0031, #1796).
                        placeholder.amount_primary_typed = None
                        placeholder.amount_primary_typed_currency = None
                        if currency_changed:
                            # The stamp on the row was made from the bill's
                            # currency. Keeping it through a rate lookup that
                            # finds nothing would publish a conversion of an
                            # amount that never moved (#1073); clearing it
                            # leaves an honest "not converted" until a rate
                            # lands.
                            placeholder.amount_primary = None
                            placeholder.fx_rate_used = None
                            placeholder.amount_account = None
                            placeholder.amount_account_source = None
                        await _stamp_synced_primary_amount(
                            session, user_id, placeholder, converted,
                            txn_data.amount_in_account_currency, restamp_account=True,
                        )
                        # A split placeholder keeps its split, resized, and
                        # a linked one its payouts.
                        await category_line_service.rescale_lines(
                            session, placeholder, expected_amount
                        )
                        await asset_income_service.follow_takeover(
                            session, placeholder, expected_amount, expected_currency
                        )
                    if placeholder.category_id is None and not placeholder.has_category_lines:
                        placeholder.category_id = preview.category_id or category_id
                    if txn_data.payee and not placeholder.payee:
                        placeholder.payee = txn_data.payee
                    if placeholder.payee_id is None:
                        placeholder.payee_id = preview.payee_id
                    placeholder.notes = merge_notes(
                        placeholder.notes, preview.notes
                    )
                    if preview.is_ignored:
                        placeholder.is_ignored = True
                    if preview.hide_from_dashboard:
                        placeholder.hide_from_dashboard = True
                    if placeholder.recurring_transaction_id:
                        bill_recurring = await session.scalar(select(RecurringTransaction).where(
                            RecurringTransaction.id == placeholder.recurring_transaction_id,
                            RecurringTransaction.workspace_id == workspace_id,
                        ))
                        if bill_recurring is not None:
                            await recurring_match_service.follow_last_amount(
                                session, bill_recurring, placeholder,
                                matched_payee_id=preview.payee_id,
                                paid_on=txn_data.date,
                            )
                    carry_deferred_actions(preview, placeholder)
                    upgraded.append(placeholder)
                    merged_count += 1
                    continue

                recurring_link = (
                    await recurring_match_service.find_bill_for_incoming(
                        session,
                        user_id,
                        account.id,
                        txn_data.amount,
                        incoming_currency,
                        txn_data.type,
                        txn_data.date,
                        preview.description,
                        payee_id=preview.payee_id,
                    )
                )
                transaction.recurring_transaction_id = (
                    recurring_link.id if recurring_link else None
                )
                recurring_link_for_split = recurring_link
                session.add(transaction)
                await session.flush()
                if recurring_link is not None:
                    recurring_match_service.advance_past(
                        recurring_link, txn_data.date
                    )
                new_tx_ids.append(transaction.id)
                await apply_rules_to_transaction(
                    session, user_id, transaction,
                    skip_category_rules=split_source is not None,
                )
                if recurring_link_for_split is not None:
                    await recurring_match_service.follow_last_amount(session, recurring_link_for_split, transaction)
                    # A split bill hands its parts to the charge it claims.
                    await category_line_service.apply_template_split(
                        session, transaction, recurring_link_for_split
                    )
                if transaction.category_id is None and not transaction.has_category_lines:
                    transaction.category_id = category_id
                _record_sync_category(transaction)
                to_share.append(transaction)

                await _stamp_synced_primary_amount(
                    session, user_id, transaction, converted,
                    txn_data.amount_in_account_currency,
                )

            if not partial_feed:
                if str(account.id) in failover_dedup_ids:
                    cleared_failover_dedup_ids.add(str(account.id))
            elif account_failover_dedup:
                pending_failover_dedup_ids.add(str(account.id))

            # Re-read by date the pending rows the listing above no longer returns.
            # The first sync lists everything, so it never needs this.
            seen_ids = live_txn_external_ids[account.id]
            unseen_pending = (
                await _unseen_pending_dates(
                    session, account.id, seen_ids, include_old=pending_catch_up
                )
                if since is not None and rereads_by_date
                else {}
            )
            reread: list[TransactionData] = []
            reread_read = False
            reread_from = (
                min(unseen_pending.values()) - _PENDING_REREAD_LOOKBACK
                if unseen_pending else None
            )
            if reread_from is not None:
                try:
                    reread = _for_account(
                        provider,
                        account,
                        await provider.get_transactions_by_date(
                            credentials,
                            acc_data.external_id,
                            reread_from,
                            payee_source=payee_source,
                        ),
                        payee_source,
                        holder=acc_data.holder,
                    )
                    reread_read = True
                except Exception as e:  # noqa: BLE001 - a failed re-read only delays promotion
                    pending_catch_up_failed = True
                    logger.warning(
                        "Skipping pending re-read for account %s: %s", account.id, e
                    )
            if reread:
                # Not added to live_txn_external_ids: a read from an arbitrary date can
                # return one twin of a pair that straddles it, and the phantom cleanup
                # would delete the other (#1038).
                reread_ids = {t.external_id for t in reread}
                promoted_ids = promoted_txn_external_ids.setdefault(account.id, set())
                incoming_ids = seen_ids | reread_ids
                # Skip rows already settled here: only a pending row, or a posted one
                # under an id we don't have (re-keyed by the provider), can need an update.
                # A settled row only takes the bank's word on a card credit (ADR 0083).
                known = {
                    row.external_id: row
                    for row in await session.scalars(
                        select(Transaction)
                        .where(
                            Transaction.account_id == account.id,
                            Transaction.external_id.in_(reread_ids),
                        )
                        # Duplicated ids resolve to the oldest row, as in the listing above.
                        .order_by(Transaction.created_at.desc())
                    )
                }
                for txn_data in reread:
                    if txn_data.status != "posted" or txn_data.external_id in seen_ids:
                        continue
                    if (
                        txn_data.external_id in unseen_pending
                        or txn_data.external_id not in known
                    ):
                        promoted_id = await _promote_settled_pending(
                            session,
                            account,
                            txn_data,
                            incoming_ids,
                            unseen_pending,
                            bills_by_external_id,
                            known_linked_card_numbers,
                        )
                        if promoted_id:
                            promoted_ids.add(promoted_id)
                    elif not known[txn_data.external_id].is_ignored:
                        _take_card_credit_kind(known[txn_data.external_id], txn_data)

            # A pending row the re-read no longer returns left the provider:
            # paid by a posted debit under a new id, or cancelled (#1735).
            if reread_read and reread_from is not None:
                reread_ids = {t.external_id for t in reread}
                # Only a debit the provider calls posted now can be the payer:
                # one stored as posted may be listed as pending again, even
                # by one of this sync's two reads.
                returned = (*transactions_data, *reread)
                still_pending = listed_pending_ids | {
                    t.external_id for t in returned if t.status != "posted"
                }
                returned_posted = {
                    t.external_id: t
                    for t in returned
                    if t.status == "posted" and t.external_id not in still_pending
                }
                await _drop_settled_scheduled_pending(
                    session,
                    account.id,
                    connection.id,
                    reread_from,
                    set(unseen_pending) - reread_ids,
                    returned_posted,
                    settled_pending_ids
                    | promoted_txn_external_ids.get(account.id, set()),
                )

            # A hold that left a complete feed and that no booked entry claimed
            # above was cancelled. The first sync has no rows to expire.
            if expires_holds and since is not None:
                if connection.provider == "enable_banking":
                    # Twins earlier syncs stored before Path 7 existed (#2388).
                    await _fold_stored_eb_twins(
                        session, account.id, live_txn_external_ids[account.id], since,
                    )
                await _expire_cancelled_holds(
                    session,
                    account.id,
                    acc_data.external_id,
                    live_txn_external_ids[account.id],
                    since,
                    uid_keyed=connection.provider == "enable_banking",
                    claimable=connection.provider == "enable_banking",
                )

            # A row an earlier version stored as posted from a cancelled entry
            # never moved money; its own payload still says so (#1232).
            if connection.provider == "enable_banking":
                if claims_holds:
                    await _reconcile_eb_deferred_value_date_revisions(
                        session,
                        account,
                        live_txn_external_ids[account.id],
                        new_tx_ids,
                        live_booked_external_ids=live_booked_txn_external_ids[account.id],
                        fetch_since=eb_fetch_since,
                        user_currency=user_currency,
                        source_connection_id=connection.id,
                        allow_untagged=allow_untagged_feed,
                        allow_cross_feed=account_failover_dedup,
                    )
                await _remove_cancelled_posted_rows(session, account.id)

            # Reconcile the opening balance after any new transactions land so
            # SUM(all txs) keeps matching account.balance from the provider.
            await _drop_finance_charges_with_twins(session, account)
            if _has_unpublished_zero_card_balance(connection.provider, account, acc_data):
                account.balance = await _derive_unpublished_credit_card_balance(
                    session, account
                )
                unpublished_zero_cards[account.id] = account
            await sync_opening_balance_for_connected_account(session, account)

        # Every run, new rows or not: a purchase an earlier run could not
        # decide (its card or account skipped) is retried once both read.
        await _set_aside_card_mirrors(
            session, connection, new_tx_ids, complete_feed_account_ids
        )
        # Only now are the mirrored card purchases ignored, so a bill follows
        # no charge that is set aside.
        await recurring_match_service.run_deferred_following(session)

        # Detect transfer pairs among newly synced transactions, and the
        # placeholders bank rows filled
        if new_tx_ids or upgraded:
            await detect_transfer_pairs(
                session, workspace_id, candidate_ids=[*new_tx_ids, *(p.id for p in upgraded)]
            )
        # Shared only now, so a row the step above paired as a transfer is not.
        await settle_rows_by_rule(session, [*to_share, *upgraded])
        if new_tx_ids:
            await link_card_refunds(session, workspace_id, new_tx_ids)

            # Then settle whatever this money was promised against. It runs
            # after the rows are written, not inside the loop: the recurring
            # match upgrades a placeholder in place, while an invoice link is
            # a row pointing at a transaction that has to exist first. It is
            # also a single batch, so the candidate invoices are loaded once
            # per sync rather than once per transaction.
            landed = list(
                (
                    await session.execute(
                        select(Transaction).where(Transaction.id.in_(new_tx_ids))
                    )
                )
                .scalars()
                .all()
            )
            await reconciliation_service.match_incoming(
                session, workspace_id, landed
            )

        # Clean up phantom duplicates: providers occasionally double-report the
        # same payment with different ids. Once transfer detection has paired
        # the real one, the orphan twin gets removed here.
        # A throttled account has no live id set this run (its transactions
        # were never read, or the account itself was skipped), so the cleanup
        # would fall back to the heuristic that can delete a real unpaired row.
        # Leave it alone until a run reads it, as for a cut-short fetch. An
        # account skipped on its details or balance is matched by its stored
        # row, whose external_id can still be the uid of an earlier session
        # (a reauthorisation re-keys it only when the account comes through),
        # so every stored row the provider did not return this run counts.
        throttled_account_ids: set[uuid.UUID] = set()
        if rate_limited_accounts:
            throttled_account_ids = set(
                (
                    await session.execute(
                        select(Account.id).where(
                            Account.connection_id == connection.id,
                            or_(
                                Account.external_id.in_(rate_limited_accounts),
                                Account.external_id.not_in(incoming_external_ids),
                            ),
                        )
                    )
                ).scalars()
            )
        touched_account_ids = await _cleanup_phantom_duplicates(
            session, connection.id, live_txn_external_ids,
            promoted_external_ids=promoted_txn_external_ids,
            skip_account_ids=incomplete_fetch_account_ids | throttled_account_ids,
        )

        # Re-evaluate unpublished zero-balance cards now that card mirrors are
        # ignored, transfer pairs are linked, and phantom duplicates are
        # removed (issue #1254), reconciling each affected account once.
        reconciled_ids: set[uuid.UUID] = set()
        if unpublished_zero_cards:
            await session.flush()
            for card in unpublished_zero_cards.values():
                derived = await _derive_unpublished_credit_card_balance(session, card)
                if derived != card.balance or card.id in touched_account_ids:
                    card.balance = derived
                    await sync_opening_balance_for_connected_account(session, card)
                    reconciled_ids.add(card.id)

        # The opening balances above were reconciled with the phantoms still
        # counted. Reconcile the open accounts that lost one again, so the
        # removed amount does not stay behind in their synthetic opening
        # transaction. Closed accounts stay out, as in the account loop.
        remaining_touched = touched_account_ids - reconciled_ids
        if remaining_touched:
            await session.flush()
            touched_accounts = await session.execute(
                select(Account).where(
                    Account.id.in_(remaining_touched),
                    Account.is_closed == False,
                )
            )
            for touched_account in touched_accounts.scalars():
                await sync_opening_balance_for_connected_account(session, touched_account)

        # Refresh investment holdings (brokerage, fixed income, funds,
        # etc.) when enabled for this connection. Errors here are logged but
        # don't fail the sync; a bank connector that doesn't expose
        # /investments shouldn't block the transaction sync that just succeeded.
        if holdings is not None:
            await _sync_holdings(
                session,
                user_id,
                connection,
                credentials,
                holdings,
                retry_unresolved_trades=retry_trade_import,
                provider=provider,
            )
        # A closed account the provider no longer sends: its reserves stop
        # counting too, as for one it still sends.
        listed_ids = {account.id for account, _ in reserve_accounts}
        for closed in (
            await session.scalars(
                select(Account).where(
                    Account.connection_id == connection.id,
                    Account.is_closed.is_(True),
                )
            )
        ).all():
            if closed.id not in listed_ids:
                reserve_accounts.append((closed, []))
        # After the holdings, so a wallet they adopt is in place first.
        await _lock_reserves_switch(session, connection)
        await _sync_reserve_assets(session, user_id, connection, reserve_accounts)

        # Reap institution rows referenced by nothing. Id-carrying servers
        # never orphan a row (renames update in place), but a name-only
        # server that renames its bank mints a fresh row and repoints the
        # accounts — the abandoned row would otherwise keep a single-bank
        # link presenting as multi-institution forever. Requiring zero
        # account AND zero wallet references means a wallet's "Synced from"
        # label can never be taken away. Runs after the holdings sync so a
        # wallet repointed away from the old row frees it this sync, not next.
        orphaned_institutions = await session.execute(
            select(Institution).where(
                Institution.connection_id == connection.id,
                ~exists().where(Account.institution_id == Institution.id),
                ~exists().where(AssetGroup.institution_id == Institution.id),
            )
        )
        for orphan in orphaned_institutions.scalars().all():
            await session.delete(orphan)

        # An account whose fetch was cut short (issue #1077) is missing the
        # rest of the window. The next fetch starts from last_sync_at, so
        # moving it forward would leave that gap behind for good once the
        # user reauthorizes; keep it until every account fetched in full.
        # The healthy accounts just re-read a longer window, deduplicated.
        # The same holds when the provider throttled an account: the next
        # sync must re-read the same window for it (duplicates are dropped on
        # external_id). What was imported for the other accounts is
        # committed below either way.
        sync_outcome: SyncOutcome
        if not rate_limited_accounts:
            sync_outcome = "refreshed"
            if not incomplete_fetch_account_ids and held_partial_failure is None and (
                accounts_data
                or connection_had_links
                or connection.last_sync_at is not None
            ):
                connection.last_sync_at = datetime.now(timezone.utc)
            # A successful read ends any scheduler backoff (app.tasks.sync_tasks).
            current_settings = connection.settings or {}
            if SYNC_BACKOFF_KEY in current_settings:
                connection.settings = {
                    key: value
                    for key, value in current_settings.items()
                    if key != SYNC_BACKOFF_KEY
                }
            # A failed re-read leaves the catch-up due, so the next sync retries it.
            if pending_catch_up and not pending_catch_up_failed:
                connection.settings = {
                    **(connection.settings or {}),
                    PENDING_CATCH_UP_KEY: datetime.now(timezone.utc).isoformat(),
                }
        else:
            # Throttled: the backoff stays (the scheduler counts this run as a
            # rate-limited failure) and each 429 sets its floor: its own
            # Retry-After, or 6 hours without one, the longest winning. The
            # pending catch-up stays due as well, since the throttled accounts
            # were not re-read.
            sync_outcome = "partial" if transactions_fetched else "rate_limited"
            connection.settings = _with_retry_after(
                connection.settings,
                _throttle_retry_after(
                    provider,
                    rate_limited_accounts,
                    retry_after,
                    throttled_without_retry_after,
                ),
            )
        # The reason shown on the connection card (issue #1405): a run that
        # read data ends the last failure; one the bank throttled entirely
        # notes it.
        failure: Optional[dict] = (
            _sync_failure("rate_limited") if sync_outcome == "rate_limited" else None
        )
        # A bank that took a shorter window, or skipped an account, because
        # the user was not there still needs a sync with the user present:
        # reading some data does not end that.
        presence_required = getattr(provider, "presence_required_account_ids", None)
        if failure is None and isinstance(presence_required, set) and presence_required:
            failure = _sync_failure("psu_present_required", "partial")
        partial_failure = _partial_sync_failure(provider)
        if partial_failure is None and held_partial_failure is None:
            # The item read said every product came in: nothing owed now.
            connection.settings = _with_partial_sync_pending(connection.settings, None)
        elif partial_failure is not None:
            connection.settings = _with_partial_sync_pending(
                connection.settings, partial_failure
            )
        if failure is None:
            failure = partial_failure or held_partial_failure
        action_required_warnings = getattr(provider, "action_required_warnings", None)
        if isinstance(action_required_warnings, list) and action_required_warnings:
            logger.warning(
                "Provider %s synced with %d user-action warning(s) for connection %s",
                connection.provider,
                len(action_required_warnings),
                connection.id,
            )
            connection.status = "error"
            # The access URL is still good: the bank is reauthorized at the
            # bridge, and a new setup token would only fail as already used.
            failure = _sync_failure("reauthorize_at_provider", "action_required")
        else:
            connection.status = "active"
        connection.settings = _with_sync_failure(connection.settings, failure)
        if cleared_failover_dedup_ids:
            connection.settings = _without_failover_dedup_accounts(
                connection.settings, cleared_failover_dedup_ids
            )
        if pending_failover_dedup_ids:
            connection.settings = _with_failover_dedup_accounts(
                connection.settings, pending_failover_dedup_ids
            )
        # Everything above is still uncommitted. The account loop asks the
        # provider again for each account, so the workspace is held only from
        # here to the commit: a suspension that landed during the run is read
        # now and nothing is written, and one that comes later waits for this
        # commit (ADR 0052).
        if workspace_id not in await hold_active(session, [workspace_id]):
            raise WorkspaceSuspendedError(SUSPENDED_DETAIL)
        await notification_service.connection_changed(session, connection)
        if rate_limited_accounts:
            logger.warning(
                "Sync %s finished %s: %d account(s) rate-limited by the provider "
                "were skipped; checkpoint kept (Retry-After=%s)",
                connection_id,
                sync_outcome,
                len(rate_limited_accounts),
                retry_after,
            )
        landed_account_ids = await _accounts_of(session, new_tx_ids)
        connection.settings = _with_bumped_sync_revision(connection.settings)
        await session.commit()
        # After the commit, so the run reads what this sync wrote (ADR 0077).
        if landed_account_ids:
            recurring_detection_service.queue_detection(
                workspace_id, landed_account_ids, "first_sync" if first_sync else "sync"
            )
        connection = await get_connection(session, connection_id, workspace_id) or connection
        return connection, merged_count, sync_outcome

    except SessionExpiredError as exc:
        # Provider consent expired — distinct from a generic error so the UI
        # can show a clearer "reauthorize" prompt.
        await session.rollback()
        await _mark_failed_sync(
            session, connection_id, "expired", failure=_sync_failure_for(exc)
        )
        raise
    except ProviderUserActionRequired as exc:
        # Stale/revoked provider credentials require a non-destructive
        # reconnect path. Mark the connection unhealthy so the accounts page
        # shows the reconnect banner, then let the API return a typed 409
        # instead of a generic 500.
        await session.rollback()
        await _mark_failed_sync(
            session, connection_id, "error", failure=_sync_failure_for(exc)
        )
        raise
    except ProviderRateLimited as exc:
        # The bank/aggregator is throttling data requests (PSD2 caps unattended
        # access, commonly ~4/day). The connection is healthy, so don't error
        # it or 500 the request: skip this run, keep it active, leave
        # last_sync_at untouched so the next sync retries the same window, and
        # note the provider's Retry-After as a floor on the scheduler backoff.
        logger.warning(
            "Sync %s: provider rate-limited the whole sync; nothing fetched",
            connection_id,
        )
        await session.rollback()
        await _mark_failed_sync(
            session,
            connection_id,
            "active",
            keep=("expired",),
            retry_after=exc.retry_after,
            failure=_sync_failure_for(exc),
        )
        # If the connection was deleted mid-sync, fail with the same missing-
        # connection ValueError used at entry (mapped to 404 by the API) rather
        # than returning the expired ORM instance after session.rollback().
        refreshed = await get_connection(session, connection_id, workspace_id)
        if refreshed is None:
            raise ValueError("Connection not found")
        # Report "rate_limited" so the caller (manual sync endpoint, UI) knows
        # no fresh data was pulled and can say so instead of a success toast.
        return refreshed, 0, "rate_limited"
    except WorkspaceSuspendedError:
        # Suspended during the run: nothing it read is kept, and the
        # connection is not marked failed, since nothing is wrong with it.
        await session.rollback()
        if (
            reg_committed_links
            or reg_committed_accounts
            or reg_committed_institution_ids
        ):
            await _undo_committed_account_registration(
                session,
                connection_id,
                workspace_id,
                created_links=reg_committed_links,
                created_accounts=reg_committed_accounts,
                institution_ids=reg_committed_institution_ids,
            )
        raise
    except (ConnectionDisconnectedError, ConnectionReconnectedError):
        await session.rollback()
        if (
            reg_committed_links
            or reg_committed_accounts
            or reg_committed_institution_ids
        ):
            await _undo_committed_account_registration(
                session,
                connection_id,
                workspace_id,
                created_links=reg_committed_links,
                created_accounts=reg_committed_accounts,
                institution_ids=reg_committed_institution_ids,
            )
        raise
    except Exception as exc:
        # Mark connection as errored so UI shows reconnect banner. If some
        # account was also throttled in this run, its Retry-After is kept as
        # the floor on the next scheduled try.
        await session.rollback()
        await _mark_failed_sync(
            session,
            connection_id,
            "error",
            retry_after=_throttle_retry_after(
                provider,
                rate_limited_accounts,
                retry_after,
                throttled_without_retry_after,
            ),
            failure=_sync_failure_for(exc),
        )
        raise


DISCONNECTED_STATUS = "disconnected"


async def _mark_failed_sync(
    session: AsyncSession,
    connection_id: uuid.UUID,
    status: str,
    *,
    keep: tuple[str, ...] = (),
    retry_after: Optional[float] = None,
    failure: Optional[dict] = None,
) -> None:
    """Set the status a sync that ended early leaves. A disconnect can commit
    between the sync's rollback and this write; overwriting it would bring
    back a connection the user archived and break its reconnect. The row is
    read under lock, so the check and the write see the same status.

    `retry_after` is the provider's Retry-After on a throttled sync, noted as
    a floor on the scheduler backoff. `failure` is why the sync failed, kept
    until a sync succeeds (issue #1405).

    A workspace suspended meanwhile is left as it is: nothing is written into
    it, a connection's status included (ADR 0052)."""
    async with session.begin():
        conn = await session.get(BankConnection, connection_id, with_for_update=True)
        if conn is None or conn.status == DISCONNECTED_STATUS:
            return
        if conn.workspace_id not in await hold_active(session, [conn.workspace_id]):
            return
        if conn.status not in keep:
            conn.status = status
        if retry_after is not None:
            conn.settings = _with_retry_after(conn.settings, retry_after)
        if failure is not None:
            conn.settings = _with_sync_failure(conn.settings, failure)
        await notification_service.connection_changed(session, conn)


def _with_sync_failure(settings: Optional[dict], failure: Optional[dict]) -> dict:
    """Settings with the last sync failure set, or cleared when None."""
    current = {
        key: value
        for key, value in (settings or {}).items()
        if key != LAST_SYNC_FAILURE_KEY
    }
    if failure is not None:
        current[LAST_SYNC_FAILURE_KEY] = failure
    return current


async def _mark_initial_import_failed(
    session: AsyncSession, connection_id: uuid.UUID, error: Exception
) -> None:
    """Leave a new connection usable after its first import was refused.

    The connection, its credentials and its accounts were committed before
    the import began, so nothing about the bank authorization is lost: the
    retry the accounts page offers syncs the stored credentials instead of
    sending the user back to the bank's login. The provider's own reason is
    logged here and not stored yet; that is where it will be recorded.
    """
    logger.warning(
        "First import failed for connection %s; keeping it for a retry",
        connection_id,
        exc_info=error,
    )
    await _mark_failed_sync(session, connection_id, "error")


class ConnectionDisconnectedError(Exception):
    """A sync was asked of a connection the user disconnected."""


class WorkspaceSuspendedError(Exception):
    """The workspace was suspended before the sync could write."""


def _registered_account_is_untouched(
    account: Account,
    snap: _RegisteredAccountSnapshot,
    *,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> bool:
    """True only when every user-editable or sync-mutated field matches registration."""
    return (
        account.connection_id == connection_id
        and account.workspace_id == workspace_id
        and account.external_id == snap.external_id
        and account.name == snap.name
        and account.display_name == snap.display_name
        and account.type == snap.type
        and account.balance == snap.balance
        and account.credit_limit == snap.credit_limit
        and account.statement_close_day == snap.statement_close_day
        and account.payment_due_day == snap.payment_due_day
        and account.minimum_payment == snap.minimum_payment
        and account.card_brand == snap.card_brand
        and account.card_level == snap.card_level
        and account.is_closed is False
        and account.closed_at is None
        and account.secured_asset_id is None
        and account.loan_kind is None
        and account.loan_original_amount is None
        and account.loan_interest_rate is None
        and account.loan_rate_period is None
        and account.loan_term_months is None
        and account.loan_first_payment_date is None
        and account.loan_amortization is None
        and account.loan_readjustments is None
    )


def _registered_link_is_untouched(
    link: AccountConnectionLink,
    snap: _RegisteredLinkSnapshot,
    *,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> bool:
    """True when the link has not been confirmed, rejected, rebound, or synced."""
    return (
        link.connection_id == connection_id
        and link.workspace_id == workspace_id
        and link.account_id == snap.account_id
        and link.status == snap.status
        and link.is_primary_feed == snap.is_primary_feed
        and link.external_id == snap.external_id
        and (
            link.last_synced_at is None
            or _same_optional_timestamp(link.last_synced_at, snap.last_synced_at)
        )
    )


async def _undo_committed_account_registration(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    created_links: Sequence[_RegisteredLinkSnapshot],
    created_accounts: Sequence[_RegisteredAccountSnapshot],
    institution_ids: Sequence[uuid.UUID],
) -> None:
    """Remove untouched accounts, links, and institutions committed by
    pre-import registration when workspace suspension, reconnect, or
    disconnect aborts the sync before its main commit (ADR 0052).

    Locks ``BankConnection -> AccountConnectionLink -> Account`` in canonical
    order. Preserves any link whose status/external_id/checkpoint changed and
    any account (along with its primary link) that a user edited or referenced
    or that a replacement sync already adopted.
    """
    async with session.begin():
        # Acquire BankConnection lock first to stay in canonical lock order
        # against sync_connection, resolve_account_link, and removal.
        await session.scalar(
            select(BankConnection.id)
            .where(BankConnection.id == connection_id)
            .with_for_update()
        )
        link_snaps_by_id = {snap.id: snap for snap in created_links}
        account_snaps_by_id = {snap.id: snap for snap in created_accounts}

        locked_links: dict[uuid.UUID, AccountConnectionLink] = {}
        if link_snaps_by_id:
            locked_links = {
                link.id: link
                for link in (
                    await session.scalars(
                        select(AccountConnectionLink)
                        .where(
                            AccountConnectionLink.id.in_(list(link_snaps_by_id))
                        )
                        .order_by(AccountConnectionLink.id.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            }

        locked_accounts: dict[uuid.UUID, Account] = {}
        if account_snaps_by_id:
            locked_accounts = {
                acc.id: acc
                for acc in (
                    await session.scalars(
                        select(Account)
                        .where(Account.id.in_(list(account_snaps_by_id)))
                        .order_by(Account.id.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            }

        untouched_link_ids: set[uuid.UUID] = {
            link_id
            for link_id, snap in link_snaps_by_id.items()
            if (link := locked_links.get(link_id)) is not None
            and _registered_link_is_untouched(
                link,
                snap,
                connection_id=connection_id,
                workspace_id=workspace_id,
            )
        }

        candidate_account_ids = [
            acc_id
            for acc_id, snap in account_snaps_by_id.items()
            if (acc := locked_accounts.get(acc_id)) is not None
            and _registered_account_is_untouched(
                acc,
                snap,
                connection_id=connection_id,
                workspace_id=workspace_id,
            )
        ]

        referenced_account_ids: set[uuid.UUID] = set()
        if candidate_account_ids:
            # Any link on the account outside this registration's own untouched
            # links (including a concurrent joint link or a modified primary
            # link) keeps the account intact.
            other_link_conds = [
                AccountConnectionLink.account_id.in_(candidate_account_ids)
            ]
            if untouched_link_ids:
                other_link_conds.append(
                    AccountConnectionLink.id.not_in(untouched_link_ids)
                )
            referenced_account_ids.update(
                (
                    await session.scalars(
                        select(AccountConnectionLink.account_id)
                        .where(*other_link_conds)
                        .distinct()
                    )
                ).all()
            )
            for ref_col in (
                Transaction.account_id,
                collection_accounts.c.account_id,
                Goal.account_id,
                RecurringTransaction.account_id,
                ImportLog.account_id,
                DocumentExtraction.account_id,
                AccountCard.account_id,
                AccountReservedBalance.account_id,
                CreditCardBill.account_id,
                MortgagePaymentAllocation.loan_account_id,
            ):
                remaining = [
                    aid
                    for aid in candidate_account_ids
                    if aid not in referenced_account_ids
                ]
                if not remaining:
                    break
                referenced_account_ids.update(
                    aid
                    for aid in (
                        await session.scalars(
                            select(ref_col).where(ref_col.in_(remaining)).distinct()
                        )
                    ).all()
                    if aid is not None
                )
            remaining = [
                aid
                for aid in candidate_account_ids
                if aid not in referenced_account_ids
            ]
            if remaining:
                rules_rows = (
                    await session.execute(
                        select(Rule.conditions, Rule.actions).where(
                            Rule.workspace_id == workspace_id
                        )
                    )
                ).all()
                if rules_rows:
                    serialized_rules = json.dumps(
                        [(conds, acts) for conds, acts in rules_rows],
                        default=str,
                    )
                    for aid in remaining:
                        if str(aid) in serialized_rules:
                            referenced_account_ids.add(aid)

        deletable_account_ids = {
            aid
            for aid in candidate_account_ids
            if aid not in referenced_account_ids
        }

        # Delete links for newly registered accounts ONLY if their account is
        # also being deleted (preserving the primary link of any edited or
        # referenced account), and delete untouched cross-connection links
        # attached to pre-existing accounts.
        deletable_link_ids = [
            link_id
            for link_id in untouched_link_ids
            if (
                link_snaps_by_id[link_id].account_id not in account_snaps_by_id
                or link_snaps_by_id[link_id].account_id in deletable_account_ids
            )
        ]

        if deletable_link_ids:
            await session.execute(
                delete(AccountConnectionLink).where(
                    AccountConnectionLink.id.in_(deletable_link_ids),
                    AccountConnectionLink.connection_id == connection_id,
                    AccountConnectionLink.workspace_id == workspace_id,
                )
            )
        if deletable_account_ids:
            await session.execute(
                delete(Account).where(
                    Account.id.in_(list(deletable_account_ids)),
                    Account.connection_id == connection_id,
                    Account.workspace_id == workspace_id,
                    ~exists(
                        select(AccountConnectionLink.id).where(
                            AccountConnectionLink.account_id == Account.id
                        )
                    ),
                    ~exists(
                        select(Transaction.id).where(
                            Transaction.account_id == Account.id
                        )
                    ),
                )
            )
        if institution_ids:
            await session.execute(
                delete(Institution).where(
                    Institution.id.in_(list(institution_ids)),
                    Institution.connection_id == connection_id,
                    ~exists(
                        select(Account.id).where(
                            Account.institution_id == Institution.id
                        )
                    ),
                )
            )


class ConnectionReconnectedError(Exception):
    """A sync was superseded by a concurrent reconnection of the connection."""


async def _detach_or_promote_joint_accounts(
    session: AsyncSession, connection: BankConnection
) -> None:
    """Promote surviving joint-account feeds before removing `connection`.

    Locks candidate ``BankConnection`` rows (ordered by id) BEFORE locking
    ``Account`` rows (ordered by id) so removal follows the exact same
    ``BankConnection -> Account`` lock order as ``sync_connection`` /
    ``_maybe_promote_secondary_link`` and cannot AB-BA deadlock.

    Reassigns ``Account.connection_id`` via bulk SQL + flush and expires
    ``connection.accounts`` before ``session.delete(connection)`` so ORM
    ``delete-orphan`` cascade never deletes joint accounts shared with
    another connection.
    """
    fallback_conn_ids = (
        await session.scalars(
            select(AccountConnectionLink.connection_id)
            .join(Account, Account.id == AccountConnectionLink.account_id)
            .where(
                Account.connection_id == connection.id,
                AccountConnectionLink.connection_id != connection.id,
                AccountConnectionLink.status.in_(("active", "pending")),
            )
            .distinct()
        )
    ).all()
    conn_ids_to_lock = {connection.id, *fallback_conn_ids}
    locked_conns = {
        conn.id: conn
        for conn in (
            await session.scalars(
                select(BankConnection)
                .where(BankConnection.id.in_(conn_ids_to_lock))
                .order_by(BankConnection.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    primary_accounts = (
        await session.scalars(
            select(Account)
            .where(Account.connection_id == connection.id)
            .order_by(Account.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    for account in primary_accounts:
        fallback_row = (
            await session.execute(
                select(AccountConnectionLink, BankConnection)
                .join(
                    BankConnection,
                    BankConnection.id == AccountConnectionLink.connection_id,
                )
                .where(
                    AccountConnectionLink.account_id == account.id,
                    AccountConnectionLink.connection_id != connection.id,
                    AccountConnectionLink.status == "active",
                )
                .order_by(
                    case((BankConnection.status == "active", 0), else_=1),
                    AccountConnectionLink.created_at.asc(),
                )
                .limit(1)
            )
        ).first()
        if fallback_row is not None:
            fallback_link, fallback_conn = fallback_row
            fallback_conn = locked_conns.get(fallback_link.connection_id, fallback_conn)
            # Demote the outgoing primary link before promoting the fallback so
            # uq_account_connection_links_one_active_primary is never violated.
            await session.execute(
                update(AccountConnectionLink)
                .where(
                    AccountConnectionLink.account_id == account.id,
                    AccountConnectionLink.id != fallback_link.id,
                    AccountConnectionLink.is_primary_feed.is_(True),
                )
                .values(is_primary_feed=False)
            )
            await session.flush()
            fallback_link.is_primary_feed = True
            # Clear any prior checkpoint on promotion so the surviving feed
            # pulls full history until a complete import succeeds.
            fallback_link.last_synced_at = None
            fallback_conn.settings = _with_failover_dedup_accounts(
                fallback_conn.settings, {str(account.id)}
            )
            await _rekey_reserve_assets(
                session,
                fallback_conn,
                account.external_id,
                fallback_link.external_id,
                from_connection=connection,
                account_id=account.id,
            )
            if (
                connection.provider == "enable_banking"
                and fallback_conn.provider == "enable_banking"
            ):
                await _rebind_account(
                    session,
                    fallback_conn,
                    account,
                    fallback_link.external_id,
                    adopt_from_connection_id=connection.id,
                )
            values: dict[str, object] = {
                "connection_id": fallback_link.connection_id,
                "external_id": fallback_link.external_id,
                "user_id": fallback_conn.user_id,
                "institution_id": None,
            }
            if fallback_link.stable_external_id is not None:
                values["stable_external_id"] = fallback_link.stable_external_id
            if fallback_conn.provider == connection.provider:
                if fallback_link.account_fingerprint is not None:
                    chosen_fp = prefer_fingerprint(
                        account.account_fingerprint,
                        fallback_link.account_fingerprint,
                        same_account=True,
                    )
                    values["account_fingerprint"] = chosen_fp
                    fallback_link.account_fingerprint = chosen_fp
            else:
                values["account_fingerprint"] = fallback_link.account_fingerprint
            await session.execute(
                update(Account)
                .where(Account.id == account.id)
                .values(**values)
            )

    await session.execute(
        delete(AccountConnectionLink).where(
            AccountConnectionLink.connection_id == connection.id
        )
    )
    await session.flush()
    for account in primary_accounts:
        session.expire(account, ["connection_links"])
    session.expire(connection, ["accounts", "account_links"])


async def unlink_connection(
    session: AsyncSession, connection_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    """End a connection but keep what it synced (not committed).

    Its exclusive accounts become manual ones with all their transactions: a
    synced account keeps an opening-balance transaction that makes its
    transactions add up to the provider's balance, so the balance carries over.
    Joint accounts shared with another connection are promoted onto the
    surviving connection instead. Its assets are archived, as on a disconnect,
    and the connection and its institutions are deleted.
    """
    connection = await get_connection(session, connection_id, workspace_id)
    if not connection:
        return False
    await _detach_or_promote_joint_accounts(session, connection)
    await _mark_reserve_assets_archived(session, connection_id)
    await session.execute(
        update(Asset).where(Asset.connection_id == connection_id).values(is_archived=True)
    )
    accounts = (
        await session.scalars(select(Account).where(Account.connection_id == connection_id))
    ).all()
    for account in accounts:
        # The sync names an account after its institution; once manual, the
        # institution is gone and the account's own name tells it apart.
        if account.institution is not None and account.display_name == account.institution.name:
            account.display_name = None
    # What each account shows while synced: liabilities store debt as positive.
    shown = {
        account.id: -account.balance if account.type in LIABILITY_ACCOUNT_TYPES else account.balance
        for account in accounts
    }
    await session.execute(
        update(Account)
        .where(Account.connection_id == connection_id)
        .values(connection_id=None, institution_id=None)
    )
    for account in accounts:
        await keep_balance_as_manual(session, account, Decimal(str(shown[account.id])))
    # Bulk statements, so the relationship's delete-orphan cascade can't
    # reach the accounts just unlinked.
    await session.execute(delete(Institution).where(Institution.connection_id == connection_id))
    await session.execute(delete(BankConnection).where(BankConnection.id == connection_id))
    return True


async def delete_connection(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    keep_accounts: bool = False,
    commit: bool = True,
) -> bool:
    """Disconnect a connection.

    `keep_accounts=True` archives it and keeps its accounts and history (see
    below); otherwise its assets are archived and it is deleted with its
    accounts. `commit=False` leaves the commit to the caller (a plugin being
    removed disconnects its connections inside the removal's transaction).
    """
    connection = await get_connection(session, connection_id, workspace_id)
    if not connection:
        return False
    await notification_service.connection_changed(session, connection, removed=True)

    if keep_accounts:
        # Disconnecting keeps the accounts, their history, payees and
        # recurrings. The connection is archived rather than deleted so its
        # accounts stay linked to it: a later reconnect goes through the
        # reconnect flow, which matches each account by the same
        # (connection_id, external_id) a normal sync uses, so the re-sync
        # updates the existing rows instead of importing them again.
        # Dropping the credentials ends the access, and the status keeps the
        # scheduler and manual sync away from it.
        connection.status = DISCONNECTED_STATUS
        connection.credentials = None
        if commit:
            await session.commit()
        else:
            await session.flush()
        return True

    await _detach_or_promote_joint_accounts(session, connection)

    # Archive synced investment assets rather than deleting them: the user
    # may still want to see their historical AssetValue trend, and if they
    # re-connect the same provider later we can un-archive by matching
    # (user_id, source, external_id). The FK's ON DELETE SET NULL will
    # then clear connection_id when the row is removed below.
    await _mark_reserve_assets_archived(session, connection.id)
    await session.execute(
        update(Asset)
        .where(Asset.connection_id == connection.id)
        .values(is_archived=True)
    )

    # Track payees referenced by this connection's transactions so we can
    # remove only newly-orphaned records after deleting the connection.
    affected_payee_ids = (
        await session.execute(
            select(Transaction.payee_id)
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Account.connection_id == connection.id,
                Transaction.payee_id.isnot(None),
            )
            .distinct()
        )
    ).scalars().all()
    # A payee a rule assigns stays, so the rule keeps working when the bank is
    # connected again.
    rules = (
        await session.execute(select(Rule).where(Rule.workspace_id == workspace_id))
    ).scalars().all()
    affected_payee_ids = set(affected_payee_ids) - rule_payee_ids(rules)

    # transfer_pair_id has no foreign key, so a transfer partner on an account
    # outside this connection would stay paired with a deleted row.
    pair_ids = (
        select(Transaction.transfer_pair_id)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            Account.connection_id == connection.id,
            Transaction.transfer_pair_id.isnot(None),
        )
    )
    await session.execute(
        update(Transaction)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.transfer_pair_id.in_(pair_ids),
        )
        .values(transfer_pair_id=None)
    )

    await session.delete(connection)
    await session.flush()

    if affected_payee_ids:
        has_transactions = exists(
            select(Transaction.id).where(Transaction.payee_id == Payee.id)
        )
        has_external_mappings = exists(
            select(PayeeMapping.id).where(
                PayeeMapping.target_id == Payee.id,
                PayeeMapping.id != Payee.id,
            )
        )
        # Invoices and invoice schedules hold their payee under a RESTRICT
        # foreign key, so deleting it would fail the whole disconnect.
        has_invoices = exists(select(Invoice.id).where(Invoice.payee_id == Payee.id))
        has_invoice_schedules = exists(
            select(InvoiceSchedule.id).where(InvoiceSchedule.payee_id == Payee.id)
        )
        # A bill's expected payee is cleared by its SET NULL foreign key, which
        # would silently stop the bill from matching by it.
        has_bills = exists(
            select(RecurringTransaction.id).where(RecurringTransaction.payee_id == Payee.id)
        )
        await session.execute(
            delete(Payee).where(
                Payee.workspace_id == workspace_id,
                Payee.id.in_(affected_payee_ids),
                ~has_transactions,
                ~has_external_mappings,
                ~has_invoices,
                ~has_invoice_schedules,
                ~has_bills,
            )
        )

    if commit:
        await session.commit()
    else:
        await session.flush()
    return True


async def resolve_account_link(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    connection_id: uuid.UUID,
    link_id: uuid.UUID,
    action: Literal["confirm", "reject"],
) -> AccountConnectionLink:
    """Confirm or reject a pending cross-connection joint-account link."""
    # Lock the connection before the link and account to keep the canonical
    # BankConnection -> AccountConnectionLink -> Account lock order across
    # sync, removal, and link resolution.
    locked_connection = await session.scalar(
        select(BankConnection)
        .where(
            BankConnection.id == connection_id,
            BankConnection.workspace_id == workspace_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    link = (
        await session.execute(
            select(AccountConnectionLink)
            .where(
                AccountConnectionLink.id == link_id,
                AccountConnectionLink.connection_id == connection_id,
                AccountConnectionLink.workspace_id == workspace_id,
            )
            .options(
                selectinload(AccountConnectionLink.account),
                selectinload(AccountConnectionLink.connection),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if link is None:
        raise LookupError("Account link not found")
    if link.status != "pending":
        raise ValueError("Account link is not pending")
    if workspace_id not in await hold_active(session, [workspace_id]):
        raise WorkspaceSuspendedError(SUSPENDED_DETAIL)

    if action == "confirm":
        link_connection = locked_connection or link.connection
        if link_connection is None or link_connection.status == "disconnected":
            raise ValueError("Cannot confirm link for a disconnected connection")
        locked_account = await session.scalar(
            select(Account)
            .where(Account.id == link.account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        target_account = locked_account or link.account
        if target_account is not None and link.account_fingerprint:
            target_fps: list[str] = []
            if (
                target_account.connection_id is not None
                and target_account.account_fingerprint
            ):
                target_primary_conn = await session.get(
                    BankConnection, target_account.connection_id
                )
                if (
                    target_primary_conn is not None
                    and target_primary_conn.provider == link_connection.provider
                ):
                    target_fps.append(target_account.account_fingerprint)
            active_target_links = (
                await session.execute(
                    select(AccountConnectionLink)
                    .where(
                        AccountConnectionLink.account_id == target_account.id,
                        AccountConnectionLink.status == "active",
                    )
                    .options(selectinload(AccountConnectionLink.connection))
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
            for active_link in active_target_links:
                if (
                    active_link.account_fingerprint
                    and active_link.connection is not None
                    and active_link.connection.provider == link_connection.provider
                ):
                    target_fps.append(active_link.account_fingerprint)
            if any(
                fingerprints_conflict(fp, link.account_fingerprint)
                for fp in target_fps
            ):
                raise ValueError(
                    "Account link fingerprint conflicts with target account"
                )
        link.status = "active"
        link.is_primary_feed = False
        healthy_primary = await _has_healthy_primary_connection(
            session, link.account_id, connection_id
        )
        if not healthy_primary and (target_account is None or not target_account.is_closed):
            old_primary_conn = (
                await session.get(BankConnection, target_account.connection_id)
                if target_account is not None and target_account.connection_id is not None
                else None
            )
            if (
                target_account is not None
                and old_primary_conn is not None
                and link_connection is not None
            ):
                await _rekey_reserve_assets(
                    session,
                    link_connection,
                    target_account.external_id,
                    link.external_id,
                    from_connection=old_primary_conn,
                    account_id=target_account.id,
                )
            await session.execute(
                update(AccountConnectionLink)
                .where(
                    AccountConnectionLink.account_id == link.account_id,
                    AccountConnectionLink.id != link.id,
                    AccountConnectionLink.is_primary_feed.is_(True),
                )
                .values(is_primary_feed=False)
            )
            await session.flush()
            link.is_primary_feed = True
            link.last_synced_at = None
            if target_account is not None:
                if (
                    link_connection is not None
                    and link_connection.provider == "enable_banking"
                    and old_primary_conn is not None
                    and old_primary_conn.provider == "enable_banking"
                ):
                    await _rebind_account(
                        session,
                        link_connection,
                        target_account,
                        link.external_id,
                        adopt_from_connection_id=old_primary_conn.id,
                    )
                else:
                    target_account.external_id = link.external_id
                target_account.connection_id = link.connection_id
                target_account.institution_id = None
                if link.stable_external_id is not None:
                    target_account.stable_external_id = link.stable_external_id
                if (
                    link_connection is not None
                    and old_primary_conn is not None
                    and old_primary_conn.provider == link_connection.provider
                ):
                    if link.account_fingerprint is not None:
                        chosen_fp = prefer_fingerprint(
                            target_account.account_fingerprint,
                            link.account_fingerprint,
                            same_account=True,
                        )
                        target_account.account_fingerprint = chosen_fp
                        link.account_fingerprint = chosen_fp
                else:
                    target_account.account_fingerprint = link.account_fingerprint
                if link_connection is not None:
                    target_account.user_id = link_connection.user_id
            if link_connection is not None:
                link_connection.settings = _with_failover_dedup_accounts(
                    link_connection.settings, {str(link.account_id)}
                )
        else:
            link.is_primary_feed = False
    else:
        link.status = "rejected"
        link.is_primary_feed = False

    await session.flush()
    refreshed = (
        await session.execute(
            select(AccountConnectionLink)
            .where(AccountConnectionLink.id == link.id)
            .options(
                selectinload(AccountConnectionLink.account),
                selectinload(AccountConnectionLink.connection),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    await session.commit()
    return refreshed
