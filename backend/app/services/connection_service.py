import hashlib
import logging
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal, Optional

from sqlalchemy import delete, exists, func, or_, select, update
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
    Asset,
)
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.bank_connection import LAST_SYNC_FAILURE_KEY, BankConnection
from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.account_reserved_balance import AccountReservedBalance
from app.models.category import Category
from app.models.document_extraction import DocumentExtraction
from app.models.group_settlement import GroupSettlement
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.institution import Institution
from app.models.invoice import Invoice, InvoiceAllocation, InvoiceDeduction
from app.models.invoice_schedule import InvoiceSchedule
from app.models.goal import Goal
from app.models.collection import collection_asset_groups
from app.models.credit_card_bill import CreditCardBill
from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
from app.models.payee import Payee, PayeeMapping
from app.models.rule import Rule
from app.models.transaction import (
    SYNC_CATEGORY_KEY,
    USER_EDITED_CATEGORY_KEY,
    USER_EDITED_DESCRIPTION_KEY,
    USER_EDITED_KEY,
    USER_EDITED_PAYEE_KEY,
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
    SKIPPED_TRANSACTION_STATUSES,
    booking_date,
    dated_by_booking_only,
    entry_date,
    is_account_txn_id,
    rekeyed_txn_id,
    strip_sepa_prefix,
)
from app.providers.base import (
    ACCOUNT_READ_KEY,
    AccountData,
    AccountHolder,
    BankProvider,
    HoldingData,
    HoldingTradeData,
    ProviderNotConfiguredError,
    ProviderRateLimited,
    ProviderUserActionRequired,
    SessionExpiredError,
    TransactionData,
)
from app.providers.market_price import MarketPriceRateLimitedError
from app.services.provider_settings import ensure_account_unchanged, resolve_settings
from app.services import asset_service
from app.services import oauth_state
from app.services import admin_service
from app.services import quota_service
from app.services import category_line_service, notification_service, reconciliation_service, recurring_match_service
from app.services import recurring_detection_service
from app.services.text_similarity import normalize_words, token_overlap
from app.services.account_service import (
    LIABILITY_ACCOUNT_TYPES,
    _provider_to_internal_balance,
    _recompute_effective_dates,
    keep_balance_as_manual,
    follow_transactions_for_unpublished_card,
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
    description_is_manual,
    preview_rules_for_transaction,
    read_description_is_manual,
    rule_payee_ids,
)
from app.services.card_mirror_service import ignore_mirrored_card_charges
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
from app.services.primary_restamp_service import typed_primary_amount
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
_HOLDING_ACCOUNT_METADATA_KEY = "_securo_account_external_id"


async def _remember_linked_card(
    session: AsyncSession,
    account: Account,
    masked_number: Optional[str],
    known_numbers: dict[uuid.UUID, set[str]],
) -> None:
    """Register a provider-discovered card final once per credit-card account."""
    cleaned = (masked_number or "").strip()
    if account.type != "credit_card" or not cleaned:
        return
    masked_number = cleaned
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
                exists().where(Asset.connection_id == BankConnection.id),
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
                        name=asset.name,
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


def _holding_owner(
    metadata: Any, wallet_key: Optional[str], account_by_wallet: Mapping[str, str]
) -> Optional[str]:
    """The provider id of the account a stored holding belongs to.

    The marker in its metadata decides. The per-account wallet only answers for
    a holding stored before the marker existed: a holding can stay in a wallet
    of another account.
    """
    marker = metadata.get(_HOLDING_ACCOUNT_METADATA_KEY) if isinstance(metadata, dict) else None
    if isinstance(marker, str) and marker:
        return marker
    return account_by_wallet.get(wallet_key or "")


async def _follow_rekeyed_holding_accounts(
    session: AsyncSession,
    connection: BankConnection,
    accounts_data: list[AccountData],
) -> None:
    """Point stored holdings at the new id of an account the provider re-keyed.

    Stored holdings name their account by its provider id (a marker in the
    metadata, or the per-account wallet's key). When that id changes in the
    same run the account's holdings come incomplete, nothing would match the
    incomplete account and its live positions would be archived. Runs before
    the accounts are rebound, while the stored row still has the old id, and
    recognises the account as `_find_existing_connected_account` does: one
    unclaimed row with the same `stable_external_id`.
    """
    incoming_ids = {acc.external_id for acc in accounts_data}
    incoming_by_stable: dict[str, list[str]] = {}
    for acc in accounts_data:
        if acc.stable_external_id:
            incoming_by_stable.setdefault(acc.stable_external_id, []).append(acc.external_id)
    if not incoming_by_stable:
        return
    stored_ids: set[str] = set()
    old_by_stable: dict[str, list[str]] = {}
    for external_id, stable_id in (
        await session.execute(
            select(Account.external_id, Account.stable_external_id).where(
                Account.connection_id == connection.id,
                Account.external_id.is_not(None),
            )
        )
    ).all():
        stored_ids.add(external_id)
        if stable_id in incoming_by_stable and external_id not in incoming_ids:
            old_by_stable.setdefault(stable_id, []).append(external_id)
    new_by_old: dict[str, str] = {}
    for stable_id, old_ids in old_by_stable.items():
        # An id already stored keeps its own row, so it doesn't compete for this one.
        new_ids = [ext_id for ext_id in incoming_by_stable[stable_id] if ext_id not in stored_ids]
        if len(old_ids) == 1 and len(new_ids) == 1:
            new_by_old[old_ids[0]] = new_ids[0]
    if not new_by_old:
        return
    old_by_wallet = {
        _wallet_external_id(connection.external_id, old_id): old_id for old_id in new_by_old
    }
    rows = (
        await session.execute(
            select(Asset, AssetGroup.external_id)
            .outerjoin(AssetGroup, Asset.group_id == AssetGroup.id)
            .where(
                Asset.workspace_id == connection.workspace_id,
                Asset.source == connection.provider,
                Asset.connection_id == connection.id,
                Asset.external_id.is_not(None),
            )
        )
    ).all()
    for asset, wallet_key in rows:
        owner = _holding_owner(asset.external_metadata, wallet_key, old_by_wallet)
        if owner in new_by_old:
            asset.external_metadata = {
                **(asset.external_metadata or {}),
                _HOLDING_ACCOUNT_METADATA_KEY: new_by_old[owner],
            }
    await session.flush()


async def _counted_holdings(
    session: AsyncSession,
    connection: BankConnection,
    holdings: Optional[list[HoldingData]],
    accounts_data: list[AccountData],
    *,
    incomplete_holdings_account_ids: Collection[str] = (),
) -> list[_CountedHolding]:
    """Holdings this sync leaves counted in net worth, with their owners.

    A fetched payload decides on its own: withdrawn positions are not
    counted, and neither are positions whose stored asset the user sold or
    archived, since the assets sync keeps that state. Without a payload
    (asset sync disabled, or the fetch failed) — or for accounts explicitly
    marked `holdings_incomplete` — the assets sync keeps whatever it stored
    last for those accounts, so their answer comes from the database: every
    live (not archived, not sold) asset this connection's holdings sync owns,
    at its latest stored value, with the owner `_holding_owner` reads back.
    """
    incomplete_set = {acc_id for acc_id in incomplete_holdings_account_ids if acc_id}
    if holdings is not None:
        counted: list[_CountedHolding] = []
        live = [h for h in holdings if not h.is_withdrawn]
        reported_external_ids = [h.external_id for h in holdings if h.external_id]
        if live:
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
            counted.extend(
                _CountedHolding(h.account_external_id, h.current_value, h.currency)
                for h in live
                if _stays_counted(existing_by_external.get(h.external_id), connection.id)
            )
        if not incomplete_set:
            return counted
        incomplete_wallets = {
            _wallet_external_id(connection.external_id, acc_ext_id): acc_ext_id
            for acc_ext_id in incomplete_set
        }
        latest_value = (
            select(AssetValue.amount)
            .where(AssetValue.asset_id == Asset.id)
            .order_by(AssetValue.date.desc())
            .limit(1)
            .scalar_subquery()
        )
        retained_filters = [
            Asset.workspace_id == connection.workspace_id,
            Asset.source == connection.provider,
            Asset.connection_id == connection.id,
            Asset.external_id.is_not(None),
            Asset.is_archived.is_(False),
            Asset.sell_date.is_(None),
        ]
        if reported_external_ids:
            retained_filters.append(~Asset.external_id.in_(reported_external_ids))
        retained_rows = (
            await session.execute(
                select(
                    AssetGroup.external_id,
                    latest_value,
                    Asset.currency,
                    Asset.external_metadata,
                )
                .select_from(Asset)
                .outerjoin(AssetGroup, Asset.group_id == AssetGroup.id)
                .where(*retained_filters)
            )
        ).all()
        for wallet_key, value, currency, metadata in retained_rows:
            owner_acc = _holding_owner(metadata, wallet_key, incomplete_wallets)
            if owner_acc in incomplete_set:
                counted.append(
                    _CountedHolding(
                        owner_acc,
                        Decimal(value) if value is not None else Decimal(0),
                        currency,
                    )
                )
        return counted

    latest_value = (
        select(AssetValue.amount)
        .where(AssetValue.asset_id == Asset.id)
        .order_by(AssetValue.date.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = (
        await session.execute(
            select(
                AssetGroup.external_id,
                latest_value,
                Asset.currency,
                Asset.external_metadata,
            )
            .select_from(Asset)
            .outerjoin(AssetGroup, Asset.group_id == AssetGroup.id)
            .where(
                Asset.workspace_id == connection.workspace_id,
                Asset.source == connection.provider,
                Asset.connection_id == connection.id,
                Asset.external_id.is_not(None),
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
    no_snapshot_counted: list[_CountedHolding] = []
    for key, value, currency, metadata in rows:
        no_snapshot_counted.append(
            _CountedHolding(
                _holding_owner(metadata, key, account_by_wallet),
                Decimal(value) if value is not None else Decimal(0),
                currency,
            )
        )
    return no_snapshot_counted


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
      whether any is (issue #1459).

    Otherwise the account keeps the full reported balance, which can count
    the money twice but never drops it.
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
        mirrors = [
            h
            for h in counted
            if h.account_external_id is None and _mirrors_auto_invested(h, only)
        ]
        if only.external_id not in deducted and len(mirrors) == 1:
            deducted[only.external_id] = only.auto_invested_balance
    return deducted


async def _resolve_auto_invested_deductions(
    session: AsyncSession,
    connection: BankConnection,
    holdings: Optional[list[HoldingData]],
    accounts_data: list[AccountData],
    *,
    incomplete_holdings_account_ids: Collection[str] = (),
) -> dict[str, Decimal]:
    """Amount each account's stored balance loses to counted holdings.

    Skips the database lookup when no account reports an auto-invested
    portion, which is every connection but the affected ones.
    """
    if not any(acc.auto_invested_balance > 0 for acc in accounts_data):
        return {}
    counted = await _counted_holdings(
        session,
        connection,
        holdings,
        accounts_data,
        incomplete_holdings_account_ids=incomplete_holdings_account_ids,
    )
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
            if holding.account_external_id:
                withdrawn_metadata[_HOLDING_ACCOUNT_METADATA_KEY] = holding.account_external_id
            elif isinstance(existing.external_metadata, dict) and existing.external_metadata.get(
                _HOLDING_ACCOUNT_METADATA_KEY
            ):
                withdrawn_metadata[_HOLDING_ACCOUNT_METADATA_KEY] = existing.external_metadata[
                    _HOLDING_ACCOUNT_METADATA_KEY
                ]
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

    raw_incomplete_holdings = (
        getattr(provider, "incomplete_holdings_account_ids", None)
        if provider is not None
        else None
    )
    incomplete_holdings_set: set[str] = (
        {acc_id for acc_id in raw_incomplete_holdings if isinstance(acc_id, str) and acc_id}
        if isinstance(raw_incomplete_holdings, (set, frozenset))
        else set()
    )
    incomplete_wallets = {
        _wallet_external_id(connection.external_id, acc_ext_id): acc_ext_id
        for acc_ext_id in incomplete_holdings_set
    }
    wallet_keys = {row[0]: row[1] for row in sync_owned}
    protected_wallet_ids = {gid for gid, key in wallet_keys.items() if key in incomplete_wallets}

    for ext_id, asset in archive_candidates.items():
        if ext_id in seen or asset.is_archived:
            continue
        owner = _holding_owner(
            asset.external_metadata,
            wallet_keys.get(asset.group_id) if asset.group_id else None,
            incomplete_wallets,
        )
        if owner in incomplete_holdings_set:
            continue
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
        used_ids = {g.id for g in groups_by_key.values()} | protected_wallet_ids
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
    reserved = {
        PROVIDER_VALUE_DATE_METADATA_KEY,
        PROVIDER_VALUE_METADATA_KEY,
        _PROVIDER_SELL_DATE_METADATA_KEY,
        _HOLDING_ACCOUNT_METADATA_KEY,
    }
    return {
        key: value
        for key, value in (holding.metadata or {}).items()
        if key not in reserved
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
    if holding.account_external_id:
        metadata[_HOLDING_ACCOUNT_METADATA_KEY] = holding.account_external_id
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

    Synced fields (name, currency, quantity, purchase_price, maturity,
    metadata) are always overwritten — the UI disables editing these on
    synced assets. Provider-reported withdrawal is handled by the caller
    via `sell_date`, not here; it sees a withdrawn holding only when the
    holding's trades show the position it closed, and its ledger then sets
    `sell_date`. It never flips `is_archived` on its own.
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
    previous_owner = (asset.external_metadata or {}).get(_HOLDING_ACCOUNT_METADATA_KEY)
    asset.external_metadata = _holding_metadata(holding)
    # A reply that leaves the account out doesn't take the holding from it.
    if previous_owner and not holding.account_external_id and asset.connection_id == connection_id:
        asset.external_metadata = {
            **(asset.external_metadata or {}),
            _HOLDING_ACCOUNT_METADATA_KEY: previous_owner,
        }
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
        )
    )
    if existing.scalar_one_or_none() is not None:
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
        .options(selectinload(BankConnection.accounts))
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
        .options(selectinload(BankConnection.accounts))
    )
    if for_update:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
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
) -> dict:
    provider = get_provider(provider_name, settings=await resolve_settings(session, workspace_id))
    token_data = await provider.create_connect_token(str(user_id), item_id=item_id)
    return {"access_token": token_data.access_token}


async def update_connection_settings(
    session: AsyncSession,
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings_update: dict,
) -> Optional[BankConnection]:
    # `settings` also holds what a sync keeps between runs (backoff, replay
    # checkpoints), and it is written back whole: read it under the lock the
    # sync takes, or saving a preference would restore an older copy of those.
    connection = await get_connection(session, connection_id, workspace_id, for_update=True)
    if not connection:
        return None

    if "display_name" in settings_update:
        raw = settings_update.pop("display_name")
        trimmed = raw.strip() if isinstance(raw, str) else raw
        connection.display_name = trimmed or None

    current = dict(connection.settings or {})
    for key, value in settings_update.items():
        if value is not None:
            current[key] = value
    connection.settings = current

    await session.commit()
    await session.refresh(connection)
    return connection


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


async def _connection_holding_these_accounts(
    session: AsyncSession,
    workspace_id: uuid.UUID,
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

    Two connections holding the hash, or none, leaves the answer open and the
    caller creates a connection as before: a hash two logins share is not
    enough to pick one. A different login into the same bank names different
    accounts and matches nothing here.
    """
    hashes = {a.stable_external_id for a in accounts if a.stable_external_id}
    if not hashes:
        return None
    connection_ids = (await session.execute(
        select(Account.connection_id)
        .join(BankConnection, BankConnection.id == Account.connection_id)
        .where(
            BankConnection.workspace_id == workspace_id,
            BankConnection.provider == provider_name,
            BankConnection.status != DISCONNECTED_STATUS,
            Account.stable_external_id.in_(hashes),
        )
        .distinct()
    )).scalars().all()
    if len(connection_ids) != 1:
        return None
    return await session.get(BankConnection, connection_ids[0])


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
        existing_reconnect = await session.get(BankConnection, uuid.UUID(str(reconnect_id)))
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
            session, workspace_id, provider_name, connection_data.accounts
        )

    if existing_reconnect:
        _reactivate_connection(existing_reconnect, connection_data)
        await session.commit()
        await session.refresh(existing_reconnect)
        return existing_reconnect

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
    provider_incomplete_holdings = getattr(provider, "incomplete_holdings_account_ids", None)
    incomplete_holdings_ids = (
        provider_incomplete_holdings
        if isinstance(provider_incomplete_holdings, (set, frozenset))
        else ()
    )
    auto_invested_deducted = await _resolve_auto_invested_deductions(
        session,
        connection,
        holdings,
        connection_data.accounts,
        incomplete_holdings_account_ids=incomplete_holdings_ids,
    )

    institution_cache: dict[str, Institution] = {}
    synced_accounts: list[tuple[Account, AccountData]] = []
    provider_name = connection.provider
    for acc_data in connection_data.accounts:
        is_cc = acc_data.type == "credit_card"
        is_loan = acc_data.type == "loan"
        institution = await _resolve_institution(
            session, connection.id, institution_cache, acc_data
        )
        account = Account(
            user_id=user_id,
            workspace_id=workspace_id,
            connection_id=connection.id,
            external_id=acc_data.external_id,
            stable_external_id=acc_data.stable_external_id,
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
            payment_due_day=acc_data.payment_due_day if (is_cc or is_loan) else None,
            minimum_payment=acc_data.minimum_payment if (is_cc or is_loan) else None,
            card_brand=acc_data.card_brand if is_cc else None,
            card_level=acc_data.card_level if is_cc else None,
            loan_kind=acc_data.loan_kind if is_loan else None,
            loan_original_amount=acc_data.loan_original_amount if is_loan else None,
            loan_interest_rate=acc_data.loan_interest_rate if is_loan else None,
            loan_rate_period=acc_data.loan_rate_period if is_loan else None,
            loan_term_months=acc_data.loan_term_months if is_loan else None,
            loan_first_payment_date=acc_data.loan_first_payment_date if is_loan else None,
            loan_amortization=acc_data.loan_amortization if is_loan else None,
            shared_balance_group=(
                f"{connection.id}:{acc_data.shared_balance_group}"
                if acc_data.shared_balance_group else None
            ),
            institution_id=institution.id if institution else None,
        )
        session.add(account)
        await session.flush()

        await _sync_reserved_balances(session, account, acc_data)
        synced_accounts.append((account, acc_data))

    # The connection, the session it stores and its accounts are committed
    # before anything is read from the bank. A first import the provider
    # refuses must never take the authorization with it: a rollback would
    # spend the consent the user just gave and send them through the bank's
    # login again (issue #1406, the same problem #1400 fixed on a reconnect).
    await session.commit()
    # Read before anything can roll back: a rollback expires the connection,
    # and reading an expired attribute here would need I/O the async session
    # cannot do implicitly.
    connection_id = connection.id

    try:
        # Once committed the connection is visible, so a sync can start on it
        # while the bank is still being read here. Both paths take the
        # connection's row lock; a sync that finished first already imported
        # the history, and importing it again would duplicate it.
        if not await _claim_first_import(session, connection_id):
            await session.commit()
            await session.refresh(connection)
            return connection
        for account, acc_data in synced_accounts:
            account.balance = _new_account_balance(
                provider_name, acc_data, auto_invested_deducted
            )
        new_tx_ids = await _run_first_import(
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
        )
        connection.last_sync_at = datetime.now(timezone.utc)
        landed_account_ids = await _accounts_of(session, new_tx_ids)
        await session.commit()
        # The connection's first sync: the detection runs in full (ADR 0077).
        if landed_account_ids:
            recurring_detection_service.queue_detection(
                workspace_id, landed_account_ids, "first_sync"
            )
    except Exception as exc:
        # The first import is one unit: undo whatever it half-imported, keep
        # the connection and its accounts, and leave it errored so the retry
        # the accounts page offers syncs the stored credentials.
        await session.rollback()
        await _mark_initial_import_failed(session, connection_id, exc)
        await session.refresh(connection)
        return connection

    await session.refresh(connection)
    return connection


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

    A feed the provider marked incomplete, or whose pages stopped before
    the last, can be missing any row, a card payment included."""
    for flagged in ("incomplete_account_ids", "truncated_account_ids"):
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
) -> list[uuid.UUID]:
    """Read the first history of a newly authorized connection, and return
    the ids of the transactions it wrote.

    Runs inside the OAuth callback's request on purpose: the provider treats
    these reads as user-present, which is what its PSU headers and the wider
    allowance depend on (issue #1400). The caller has already persisted the
    connection and its accounts, so a failure here costs the import, never
    the authorization.
    """
    new_tx_ids: list[uuid.UUID] = []
    type_flipped_tx_ids: list[uuid.UUID] = []
    reimbursement_check_tx_ids: list[uuid.UUID] = []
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
        incremental_ext = getattr(provider, "incremental_account_ids", None)
        is_incremental = isinstance(incremental_ext, set) and acc_data.external_id in incremental_ext
        incoming_external_ids = {txn.external_id for txn in transactions_data}
        superseded_pending_ids = {
            txn.replaces_external_id
            for txn in transactions_data
            if txn.replaces_external_id and txn.status == "posted"
        }
        seen_external_ids: set[str] = set()
        claimed_replaced_ids: set[str] = set()
        for txn_data in transactions_data:
            # Providers should return each external transaction once, but an
            # upstream pagination bug can repeat a page. This account was just
            # created, so batch-local tracking avoids both duplicate inserts
            # and an unnecessary SELECT for every imported transaction.
            if txn_data.external_id in seen_external_ids:
                continue
            if txn_data.status == "pending" and txn_data.external_id in superseded_pending_ids:
                continue
            seen_external_ids.add(txn_data.external_id)

            await _remember_linked_card(
                session, account, txn_data.card_masked_number, known_linked_card_numbers
            )
            replaced = await _settle_replaced_pending(
                session,
                provider,
                account,
                txn_data,
                user_id=user_id,
                workspace_id=workspace_id,
                payee_source="auto",
                account_currency=acc_data.currency or user_currency,
                user_currency=user_currency,
                bills_by_external_id=bills_by_external_id,
                known_linked_card_numbers=known_linked_card_numbers,
                claimed_replaced_ids=claimed_replaced_ids,
                type_flipped_tx_ids=type_flipped_tx_ids,
                reimbursement_check_tx_ids=reimbursement_check_tx_ids,
            )
            if replaced is not None:
                continue
            # Pending↔posted twin (and the credit-card installment variant).
            # When the same logical operation comes back under a new external
            # id with a different status, fingerprint match prevents the
            # second copy from landing. Disabled on cursor-based incremental
            # feeds, where replacements arrive via `replaces_external_id`.
            synced_dup = await _find_synced_duplicate(
                session,
                account.id,
                txn_data,
                incoming_external_ids,
                reserved_external_ids=superseded_pending_ids,
                allow_status_twin=not is_incremental,
            )
            if synced_dup:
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
                    linked_payee_id = await _refresh_twin_payee(session, synced_dup, txn_data)
                    _merge_sync_metadata(
                        synced_dup,
                        txn_data,
                        replace_external_id=synced_dup.source == "sync",
                    )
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
                elif synced_dup.external_id != txn_data.external_id:
                    await _refresh_twin_payee(session, synced_dup, txn_data)
                    _merge_sync_metadata(
                        synced_dup,
                        txn_data,
                        replace_external_id=_takes_twin_key(synced_dup, txn_data),
                    )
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

    await _unlink_same_direction_settled_transfers(session, type_flipped_tx_ids)
    all_reimb_check_ids = list(
        dict.fromkeys([*type_flipped_tx_ids, *reimbursement_check_tx_ids])
    )
    await _unlink_invalid_settled_reimbursements(session, all_reimb_check_ids)
    await _cap_reimbursement_counterparts(session, all_reimb_check_ids)

    incremental = getattr(provider, "incremental_account_ids", None)
    incremental_ext_ids = incremental if isinstance(incremental, set) else set()
    await _set_aside_card_mirrors(
        session,
        connection,
        new_tx_ids,
        {
            account.id
            for account, acc_data in accounts
            if _feed_came_whole(provider, acc_data.external_id)
            and acc_data.external_id not in incremental_ext_ids
        },
    )

    # Detect transfer pairs among newly synced transactions
    await detect_transfer_pairs(session, workspace_id, candidate_ids=new_tx_ids)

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
            session, user_id, connection, credentials, holdings, provider=provider
        )
    return new_tx_ids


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
) -> None:
    """Point `account` at the provider's new id for it.

    An Enable Banking entry without a reference is keyed by a fingerprint of
    the account uid (#2193). Move the held rows to the id the new uid gives
    them, or the first sync after the reauthorisation inserts each one again
    and the categories and notes on the held rows are left on the duplicates'
    twins. A row whose new id another held row already carries keeps its id.
    """
    old_uid = account.external_id
    account.external_id = new_external_id
    if connection.provider != "enable_banking" or not old_uid or old_uid == new_external_id:
        return
    held = (await session.execute(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.external_id.is_not(None),
        )
    )).scalars().all()
    taken = {tx.external_id for tx in held}
    for tx in held:
        new_id = rekeyed_txn_id(old_uid, new_external_id, tx.external_id, tx.raw_data)
        if new_id is None or new_id in taken:
            continue
        taken.add(new_id)
        tx.external_id = new_id

async def _find_existing_connected_account(
    session: AsyncSession,
    connection: BankConnection,
    acc_data: AccountData,
    institution: Optional[Institution],
    incoming_external_ids: set[str],
    incoming_institution_external_ids: frozenset[str] = frozenset(),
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
    account.external_id = acc_data.external_id
    return account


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
        transaction.external_id = txn_data.external_id
    # What a plugin sent last, read before its new payload is merged in.
    sent = transaction.raw_data.get(SYNCED_TEXT) if isinstance(transaction.raw_data, dict) else None
    if txn_data.raw_data:
        if not transaction.raw_data:
            transaction.raw_data = txn_data.raw_data
        elif isinstance(transaction.raw_data, dict) and isinstance(txn_data.raw_data, dict):
            merged = {**transaction.raw_data, **txn_data.raw_data}
            if merged != transaction.raw_data:
                transaction.raw_data = merged
    provider_description = (txn_data.description or "").strip()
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
                and not (
                    isinstance(transaction.raw_data, dict)
                    and transaction.raw_data.get(USER_EDITED_DESCRIPTION_KEY)
                )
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
    if transaction.amount_primary_typed is not None:
        # Preserve the user's typed primary conversion; only update the
        # bank's charge in the account's currency (ADR 0027, ADR 0031).
        await stamp_account_amount(
            session, transaction, bank_amount=charged, recompute=True
        )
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
    """
    if transaction.source != "sync":
        return None
    if not isinstance(provider, BankProvider):
        await _refresh_account_charge(
            session, transaction, txn_data,
            account_currency=account_currency, user_currency=user_currency,
        )
        return None
    previous = (
        provider.parse_raw_transaction(transaction.raw_data, payee_source)
        if isinstance(transaction.raw_data, dict)
        else None
    )
    if previous is None:
        await _refresh_account_charge(
            session, transaction, txn_data,
            account_currency=account_currency, user_currency=user_currency,
        )
        return None
    as_listed = previous
    if account_type is not None:
        previous = provider.for_account(previous, account_type, payee_source)

    # Compare at the column's scale: a plugin may send more decimals than
    # `Numeric(15, 2)` keeps, and an unrounded side never matches (or, the
    # other way round, rewrites the amount on every sync).
    stored = (column_amount(Decimal(str(transaction.amount))), transaction.type)
    incoming = (column_amount(txn_data.amount), txn_data.type)
    amount_updated = False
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
            # Prior conversions and account charges belonged to the old amount;
            # clear them so a missing bank charge or FX rate leaves the row
            # unconverted (ADR 0027, ADR 0031, #353) rather than retaining stale
            # figures for the new amount.
            transaction.amount_primary = None
            transaction.fx_rate_used = None
            transaction.amount_primary_typed = None
            transaction.amount_primary_typed_currency = None
            transaction.amount_account = None
            transaction.amount_account_source = None
            converted = _bank_converted_amount(txn_data, account_currency, user_currency)
            await _stamp_synced_primary_amount(
                session, transaction.user_id, transaction, converted,
                txn_data.amount_in_account_currency, restamp_account=True,
            )
            await category_line_service.rescale_lines(session, transaction, old_amount)
            amount_updated = True
    if not amount_updated:
        await _refresh_account_charge(
            session, transaction, txn_data,
            account_currency=account_currency, user_currency=user_currency,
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
    links none.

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
    if (previous or "").strip() and transaction.payee_id is None:
        # The last payload named someone and the row links nobody: the
        # payee was removed (deleting one unlinks its rows), so a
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
    """Whether a matched row may take a plugin's corrected text.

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
    that names nothing, never counts as a merchant.
    """
    shared = False
    for read in (_eb_counterparty, _eb_remittance):
        held_text, booked_text = read(held), read(booked)
        if held_text is None or booked_text is None:
            continue
        if token_overlap(held_text, booked_text) < 0.7:
            return False
        shared = True
    return shared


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
_SECURO_RAW_KEYS = frozenset(
    {
        ACCOUNT_READ_KEY,
        ADOPTED_MANUAL_KEY,
        SYNC_CATEGORY_KEY,
        SYNC_NOTES_KEY,
        SYNC_PAYEE_KEY,
        USER_EDITED_CATEGORY_KEY,
        USER_EDITED_DESCRIPTION_KEY,
        USER_EDITED_KEY,
        USER_EDITED_PAYEE_KEY,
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


def _eb_exact_twin_in_batch(
    held: Transaction, txn_data, incoming_batch: Sequence[TransactionData],
) -> bool:
    """Whether another entry of this fetch matches `held` by description.

    A reworded match (`_eb_reworded_entry`) is weaker than a description
    match, and the entries of a fetch are matched one at a time. Without this
    check, "BETA COFFEE SHOP NEW YORK" processed first would take the held
    "ALPHA COFFEE SHOP NEW YORK" row, its category and its notes, while the
    referenced copy of ALPHA in the same fetch landed as a new row.
    """
    held_text = held.original_description or held.description
    # A row stored before the provider's date order changed keeps the date it
    # was given then; its payload names the date its entry carries now.
    held_dates = {held.date}
    if isinstance(held.raw_data, dict):
        held_dates.add(entry_date(held.raw_data))
    return any(
        other.external_id != txn_data.external_id
        and other.amount == held.amount
        and other.type == held.type
        and other.currency == held.currency
        and other.date in held_dates
        and other.status == held.status
        and token_overlap(held_text, other.description) >= 0.9
        for other in incoming_batch
    )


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


def _eb_held_by(hold: Transaction, booked_on: date) -> bool:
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


def _eb_same_entry_day(stored: Transaction, txn_data) -> bool:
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


async def _find_synced_duplicate(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    incoming_external_ids: set[str],
    live_external_ids: Optional[set[str]] = None,
    incoming_batch: Sequence[TransactionData] = (),
    reserved_external_ids: Optional[set[str]] = None,
    *,
    eb_payload_dates: bool = False,
    allow_status_twin: bool = True,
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
    excluded = reserved_external_ids or set()
    # Path 1: installment fingerprint. Highly specific, so we don't require a
    # description match on top.
    if (
        txn_data.installment_purchase_date is not None
        and txn_data.installment_number is not None
        and txn_data.total_installments is not None
    ):
        result = await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.source == "sync",
                Transaction.installment_purchase_date == txn_data.installment_purchase_date,
                Transaction.installment_number == txn_data.installment_number,
                Transaction.total_installments == txn_data.total_installments,
                Transaction.amount == txn_data.amount,
                Transaction.type == txn_data.type,
                Transaction.external_id != txn_data.external_id,
            )
        )
        for candidate in result.scalars():
            if candidate.external_id and (
                candidate.external_id.startswith("bill_charge:")
                or candidate.external_id in excluded
            ):
                continue
            return candidate

    # Path 2: pending↔posted twin on the same account/date/amount/type. The
    # status differential is the load-bearing signal — without it we'd risk
    # collapsing two genuinely separate transactions that happen to share a
    # day and amount. A light description-similarity check guards against
    # the residual false positive of two different merchants charging the
    # same amount the same day where one is pending and one is posted.
    # A pending row stored before #1910 still carries ING's SEPA key prefix,
    # which the booked entry no longer has; it is dropped for the comparison
    # only, so the stored text stays as it is.
    #
    # On Enable Banking two payloads of one entry can be dated apart, by up to
    # how far a value date may precede its booking date: see
    # `_eb_same_entry_day`.
    if allow_status_twin:
        same_date = Transaction.date == txn_data.date
        if eb_payload_dates:
            same_date = Transaction.date.between(
                txn_data.date - MAX_VALUE_DATE_LEAD, txn_data.date + MAX_VALUE_DATE_LEAD,
            )
        result = await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.source == "sync",
                same_date,
                Transaction.amount == txn_data.amount,
                Transaction.type == txn_data.type,
                Transaction.status != txn_data.status,
                Transaction.external_id != txn_data.external_id,
            )
        )
        for candidate in result.scalars():
            if candidate.external_id and (
                candidate.external_id.startswith("bill_charge:")
                or candidate.external_id in excluded
            ):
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
            if token_overlap(
                strip_sepa_prefix(candidate.original_description or candidate.description or ""),
                txn_data.description,
            ) >= 0.7:
                return candidate

    # Path 3: exact posted/transacted timestamp fingerprint. Some SimpleFIN
    # bridges re-key already-posted rows on later pulls, so status does not
    # differ. The raw bank timestamps plus same account/date/amount/type and a
    # near-identical description are specific enough to collapse the re-keyed
    # row while avoiding broad same-day/same-amount merchant dedupe.
    raw = txn_data.raw_data if isinstance(txn_data.raw_data, dict) else {}
    posted = raw.get("posted")
    transacted_at = raw.get("transacted_at")
    if posted is not None or transacted_at is not None:
        result = await session.execute(
            select(Transaction).where(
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
                Transaction.external_id != txn_data.external_id,
            )
        )
        for candidate in result.scalars():
            if candidate.external_id and candidate.external_id.startswith("bill_charge:"):
                continue
            if candidate.external_id in incoming_external_ids or candidate.external_id in excluded:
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
                return candidate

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
    # tail for every entry of the last weeks on each fetch (#612), so the id
    # the held row was stored under never comes back. Such a row is the same
    # transaction when both agree on the account, date, amount, direction,
    # currency, status and merchant text, and the held id is absent from this
    # fetch. Two identical purchases held at once are a multiset: the oldest
    # row takes the first entry and is claimed by it, so the next entry takes
    # the other one instead of a twin being inserted.
    entry_ref = raw.get("entry_reference")
    entry_ref = entry_ref.strip() if isinstance(entry_ref, str) else ""
    if entry_ref and entry_ref != "0":
        statement = select(Transaction).where(
            Transaction.account_id == account_id,
            or_(
                Transaction.source == "sync",
                Transaction.source.in_(LOCAL_IMPORT_SOURCES),
            ),
            Transaction.raw_data.is_not(None),
            Transaction.date
            >= txn_data.date - timedelta(days=3 + _EB_HOLD_SETTLE_DAYS),
            # A row stored before the provider read the value date keeps the
            # booking date, up to `MAX_VALUE_DATE_LEAD` after the date its
            # payload gives; that payload date is checked below.
            Transaction.date
            <= txn_data.date + timedelta(days=3) + MAX_VALUE_DATE_LEAD,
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
        rekey_matches = []
        late_ref_matches = []
        rewritten_ref_matches = []
        for candidate in result.scalars():
            if candidate.external_id in incoming_external_ids or candidate.external_id in excluded:
                continue
            if not isinstance(candidate.raw_data, dict):
                continue
            stored_date = entry_date(candidate.raw_data)
            if abs((candidate.date - txn_data.date).days) > 3 and (
                stored_date is None or abs((stored_date - txn_data.date).days) > 3
            ):
                continue
            candidate_ref = candidate.raw_data.get("entry_reference")
            if isinstance(candidate_ref, str):
                candidate_ref = candidate_ref.strip()
            if candidate_ref == entry_ref:
                rekey_matches.append(candidate)
            elif (
                candidate_ref in (None, "", "0")
                and candidate.source == "sync"
                and candidate.currency == txn_data.currency
                # A row stored before the provider preferred the transaction
                # date keeps the booking date it was given. Its payload still
                # names the entry's date, so it is adopted rather than
                # imported a second time.
                and (
                    candidate.date == txn_data.date
                    or stored_date == txn_data.date
                )
                and candidate.status == txn_data.status
                and (
                    token_overlap(
                        candidate.original_description or candidate.description,
                        txn_data.description,
                    ) >= 0.9
                    or (
                        live_external_ids is not None
                        and _eb_reworded_entry(candidate.raw_data, raw)
                        and not _eb_exact_twin_in_batch(
                            candidate, txn_data, incoming_batch,
                        )
                    )
                )
            ):
                late_ref_matches.append(candidate)
            elif (
                isinstance(candidate_ref, str)
                and candidate_ref
                and candidate.source == "sync"
                and candidate.currency == txn_data.currency
                and candidate.status == txn_data.status
                and (
                    candidate.date == txn_data.date
                    or stored_date == txn_data.date
                )
                and token_overlap(
                    candidate.original_description or candidate.description,
                    txn_data.description,
                ) >= 0.9
            ):
                rewritten_ref_matches.append(candidate)
        if len(rekey_matches) == 1:
            return rekey_matches[0]
        if not rekey_matches and len(late_ref_matches) == 1:
            return late_ref_matches[0]
        if not rekey_matches and not late_ref_matches and rewritten_ref_matches:
            return rewritten_ref_matches[0]

    # Path 5: local import history from before the account was connected.
    # Posting lag and statement exports can shift the date or shorten the
    # merchant description, so accept only one exact normalized merchant/payee.
    local_match = await find_unique_transaction_match(
        session,
        account_id,
        txn_data,
        LOCAL_IMPORT_SOURCES,
        unclaimed_only=True,
        exclude_external_ids=incoming_external_ids | excluded,
    )
    if local_match is not None or live_external_ids is None:
        return local_match

    # Path 6: Enable Banking hold settled under a new reference and date, see
    # `_find_settled_eb_hold`. Last, so it never takes a row another path
    # would have matched. Only Enable Banking syncs pass `live_external_ids`.
    return await _find_settled_eb_hold(
        session, account_id, txn_data, live_external_ids | excluded, incoming_batch,
    )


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
    await _remember_linked_card(
        session, account, txn_data.card_masked_number, known_linked_card_numbers
    )
    return transaction.external_id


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


_DB_IN_BATCH_SIZE = 500


def _synced_amount_or_type_edited(tx: Transaction, raw: dict) -> bool:
    """Whether a plugin row's stored amount or type differs from what the plugin last sent."""
    sent = raw.get(SYNCED_TEXT)
    if not isinstance(sent, dict):
        return False
    sent_type = sent.get("type")
    if isinstance(sent_type, str) and sent_type and tx.type != sent_type:
        return True
    sent_amount = sent.get("amount")
    if sent_amount is not None:
        try:
            if column_amount(Decimal(str(tx.amount))) != column_amount(Decimal(str(sent_amount))):
                return True
        except (ArithmeticError, ValueError):
            return False
    return False


def _holds_user_work(
    tx: Transaction, *, require_original_description: bool = True
) -> bool:
    """Whether a row carries something only the user put there.

    A manual entry the sync adopted is the user's whatever its text, and so
    is a row whose category or payee the user edited (`USER_EDITED_KEY`,
    set by the edit even when the value later went back to the sync's). An
    edited description shows as it differing from the bank's text in
    `original_description`; a row whose provenance is unknown (no
    `original_description`) counts as the user's when
    ``require_original_description`` is set. So does a category,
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
    if _synced_amount_or_type_edited(tx, raw):
        return True
    if (
        tx.reporting_date_override is not None
        or tx.effective_bill_date is not None
        or tx.recurring_transaction_id is not None
        or tx.amount_primary_typed is not None
        or tx.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
        or tx.exclude_from_pnl
        or tx.is_paid is False
        or tx.is_flagged
    ):
        return True
    if tx.has_category_lines:
        return True
    if tx.original_description is None:
        return require_original_description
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


async def _rescale_group_splits(
    session: AsyncSession, tx: Transaction, old_amount: Decimal
) -> None:
    """Keep shared group splits summing to ``tx.amount`` after a pending hold
    settles for a different amount (e.g. restaurant tip, ADR 0080)."""
    cent = Decimal("0.01")
    new_total = column_amount(Decimal(str(tx.amount)).copy_abs())
    old_total = column_amount(Decimal(str(old_amount)).copy_abs())
    if new_total == old_total:
        return
    splits = list(
        (
            await session.execute(
                select(TransactionSplit)
                .where(TransactionSplit.transaction_id == tx.id)
                .order_by(TransactionSplit.id)
            )
        )
        .scalars()
        .all()
    )
    if not splits:
        return
    share_type = splits[0].share_type
    n = len(splits)
    if share_type == "equal":
        per = (new_total / n).quantize(cent, rounding=ROUND_DOWN)
        extra = int((new_total - per * n) / cent)
        amounts = [per + cent if i >= n - extra else per for i in range(n)]
    elif share_type == "percent":
        weights = [Decimal(str(s.share_pct or 0)) for s in splits]
        if sum(weights, Decimal(0)) <= 0:
            return
        amounts = category_line_service._distribute(new_total, weights, allow_zero=True)
    else:
        weights = [Decimal(str(s.share_amount)).copy_abs() for s in splits]
        if sum(weights, Decimal(0)) <= 0:
            return
        amounts = category_line_service._distribute(new_total, weights, allow_zero=True)
    for split, amount in zip(splits, amounts):
        split.share_amount = amount
    await session.flush()


async def _unlink_same_direction_settled_transfers(
    session: AsyncSession, tx_ids: Sequence[uuid.UUID]
) -> None:
    """Unlink any transfer pair whose legs ended up with the same direction
    after pending->posted settlements flipped one leg without the other."""
    if not tx_ids:
        return
    await session.flush()
    rows = list(
        (
            await session.execute(
                select(Transaction).where(
                    Transaction.id.in_(set(tx_ids)),
                    Transaction.transfer_pair_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    pair_ids = {row.transfer_pair_id for row in rows if row.transfer_pair_id is not None}
    if not pair_ids:
        return
    paired = list(
        (
            await session.execute(
                select(Transaction).where(Transaction.transfer_pair_id.in_(pair_ids))
            )
        )
        .scalars()
        .all()
    )
    by_pair: dict[uuid.UUID, list[Transaction]] = {}
    for tx in paired:
        if tx.transfer_pair_id is not None:
            by_pair.setdefault(tx.transfer_pair_id, []).append(tx)
    for legs in by_pair.values():
        if len(legs) >= 2 and len({leg.type for leg in legs}) < 2:
            for leg in legs:
                leg.transfer_pair_id = None


def _settles_invoice(tx: Transaction, direction: str) -> bool:
    """Money in settles a receivable, money out a payable."""
    return tx.type == ("credit" if direction == "receivable" else "debit")


async def _reconcile_invoice_allocations(
    session: AsyncSession,
    tx: Transaction,
    *,
    currency_changed: bool,
    type_changed: bool = False,
) -> None:
    """Keep a settled transaction's `InvoiceAllocation` rows valid: drop links
    whose invoice currency no longer matches, or whose invoice the money now
    moves against, and trim excess allocations so total allocated never exceeds
    `abs(tx.amount)`."""
    result = await session.execute(
        select(InvoiceAllocation, Invoice.currency, Invoice.direction)
        .join(Invoice, Invoice.id == InvoiceAllocation.invoice_id)
        .where(InvoiceAllocation.transaction_id == tx.id)
        .order_by(InvoiceAllocation.allocated_at.asc(), InvoiceAllocation.id.asc())
    )
    rows = result.all()
    if not rows:
        return
    tx_currency = (tx.currency or "").upper()
    kept: list[InvoiceAllocation] = []
    for alloc, invoice_currency, direction in rows:
        if currency_changed and invoice_currency and tx_currency and invoice_currency.upper() != tx_currency:
            await session.delete(alloc)
            continue
        if type_changed and not _settles_invoice(tx, direction):
            await session.delete(alloc)
            continue
        kept.append(alloc)
    cap = column_amount(abs(Decimal(str(tx.amount or 0))))
    remaining = cap
    for alloc in kept:
        alloc_amt = column_amount(Decimal(str(alloc.amount)))
        if alloc_amt <= remaining:
            remaining = column_amount(remaining - alloc_amt)
        elif remaining > Decimal("0.00"):
            alloc.amount = remaining
            remaining = Decimal("0.00")
        else:
            await session.delete(alloc)
    await session.flush()


async def _link_receiver_settlements_that_fit(
    session: AsyncSession, tx: Transaction, *, replaced_id: Optional[uuid.UUID] = None
) -> None:
    """Keep on a settled credit only the group settlements it can still cover.

    They come off the credit's income in its own currency, so one in another
    currency, or past its amount, loses the link, as when the row is deleted.
    A row that settled as a debit keeps none.
    The settlement itself stays: the sync never rewrites a debt other members
    see. The credit's own go first, then those of the hold it replaces."""
    rows = (
        await session.scalars(
            select(GroupSettlement)
            .where(GroupSettlement.receiver_transaction_id.in_({tx.id, replaced_id or tx.id}))
            .order_by(GroupSettlement.created_at, GroupSettlement.id)
        )
    ).all()
    remaining = column_amount(Decimal(str(tx.amount)))
    for settlement in sorted(rows, key=lambda row: row.receiver_transaction_id != tx.id):
        fits = (
            tx.type == "credit"
            and same_currency(settlement.currency, tx.currency)
            and settlement.amount <= remaining
        )
        settlement.receiver_transaction_id = tx.id if fits else None
        if fits:
            remaining -= settlement.amount
    await session.flush()


async def _cap_reimbursement_counterparts(
    session: AsyncSession,
    tx_ids: Sequence[uuid.UUID],
) -> None:
    """Ensure every counterpart in `tx_ids` has `SUM(ReimbursementAllocation.amount) <= abs(tx.amount)`,
    trimming newest allocations down (or deleting rows that drop to zero)."""
    unique_ids = list(dict.fromkeys(tx_ids))
    if not unique_ids:
        return
    tx_rows = {
        tx.id: tx
        for tx in (
            await session.execute(select(Transaction).where(Transaction.id.in_(unique_ids)))
        ).scalars().all()
    }
    allocs = list(
        (
            await session.execute(
                select(ReimbursementAllocation)
                .where(ReimbursementAllocation.counterpart_id.in_(unique_ids))
                .order_by(
                    ReimbursementAllocation.created_at.asc(),
                    ReimbursementAllocation.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    if not allocs:
        return
    by_counterpart: dict[uuid.UUID, list[ReimbursementAllocation]] = {}
    for alloc in allocs:
        by_counterpart.setdefault(alloc.counterpart_id, []).append(alloc)
    for counterpart_id, rows in by_counterpart.items():
        tx = tx_rows.get(counterpart_id)
        if tx is None:
            continue
        remaining = column_amount(abs(Decimal(str(tx.amount or 0))))
        for alloc in rows:
            alloc_amt = column_amount(Decimal(str(alloc.amount)))
            if alloc_amt <= remaining:
                remaining = column_amount(remaining - alloc_amt)
            elif remaining > Decimal("0.00"):
                alloc.amount = remaining
                remaining = Decimal("0.00")
            else:
                await session.delete(alloc)
    await session.flush()


async def _unlink_invalid_settled_reimbursements(
    session: AsyncSession,
    tx_ids: Sequence[uuid.UUID],
) -> None:
    """Remove `ReimbursementAllocation` rows whose anchor and counterpart no
    longer have valid opposite directions after settlement direction flips."""
    unique_ids = list(dict.fromkeys(tx_ids))
    if not unique_ids:
        return
    allocs = list(
        (
            await session.execute(
                select(ReimbursementAllocation).where(
                    or_(
                        ReimbursementAllocation.anchor_id.in_(unique_ids),
                        ReimbursementAllocation.counterpart_id.in_(unique_ids),
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    if not allocs:
        return
    needed_ids = {a.anchor_id for a in allocs} | {a.counterpart_id for a in allocs}
    tx_by_id = {
        tx.id: tx
        for tx in (
            await session.execute(select(Transaction).where(Transaction.id.in_(needed_ids)))
        ).scalars().all()
    }
    removed = False
    for alloc in allocs:
        anchor = tx_by_id.get(alloc.anchor_id)
        counterpart = tx_by_id.get(alloc.counterpart_id)
        if (
            anchor is None
            or counterpart is None
            or anchor.type not in ("debit", "credit")
            or counterpart.type not in ("debit", "credit")
            or anchor.type == counterpart.type
        ):
            await session.delete(alloc)
            removed = True
    if removed:
        await session.flush()


async def _reconcile_settled_links(
    session: AsyncSession,
    tx: Transaction,
    *,
    old_amount: Decimal,
    old_type: str,
    old_currency: str,
    defer_reimbursement_cap: bool = False,
    reimbursement_check_tx_ids: Optional[list[uuid.UUID]] = None,
) -> None:
    """Maintain per-transaction linked-record invariants when a replaced pending
    row changes amount, currency, or type. Transfer-pair and reimbursement
    direction checks and counterpart caps run after the sync account loop so
    invalidated links from other legs flipping in the same sync are removed
    before remaining valid allocations are capped."""
    amount_changed = column_amount(Decimal(str(tx.amount))) != column_amount(Decimal(str(old_amount)))
    currency_changed = (tx.currency or "").upper() != (old_currency or "").upper()
    if amount_changed:
        await _rescale_group_splits(session, tx, old_amount)
    type_changed = tx.type != old_type
    if amount_changed or currency_changed or type_changed:
        await _reconcile_invoice_allocations(
            session, tx, currency_changed=currency_changed, type_changed=type_changed
        )
        await _link_receiver_settlements_that_fit(session, tx)
    if currency_changed:
        # ReimbursementAllocation.amount is denominated in the counterpart's
        # currency; a currency change invalidates stored counterpart amounts.
        await session.execute(
            delete(ReimbursementAllocation).where(
                ReimbursementAllocation.counterpart_id == tx.id
            )
        )
        await session.flush()
    elif amount_changed:
        if reimbursement_check_tx_ids is not None:
            reimbursement_check_tx_ids.append(tx.id)
        elif not defer_reimbursement_cap:
            await _cap_reimbursement_counterparts(session, [tx.id])
    if tx.type != old_type and tx.has_category_lines:
        try:
            await category_line_service.validate_existing_lines(session, tx)
        except ValueError:
            # Card credit cannot carry a transfer-category line; undo the split
            # and keep the largest part's category (same fallback as rescale_lines).
            await session.refresh(tx, ["category_lines"])
            if tx.category_lines:
                largest = max(
                    tx.category_lines, key=lambda line: (line.amount, -line.position)
                )
                tx.category_id = largest.category_id
            tx.category_lines.clear()
            tx.has_category_lines = False
            await session.flush()


async def _carry_typed_conversion(
    session: AsyncSession, source: Transaction, target: Transaction
) -> None:
    """Bring the conversion the person typed on `source` to `target`, the same
    amount in the same currency, unless they typed one there too (ADR 0031)."""
    if source.amount_primary_typed is not None and target.amount_primary_typed is None:
        target.amount_primary_typed = source.amount_primary_typed
        target.amount_primary_typed_currency = source.amount_primary_typed_currency
        owner = await session.get(User, target.user_id)
        shown_in = owner.primary_currency if owner else get_settings().default_currency
        typed = typed_primary_amount(target, shown_in)
        if typed is not None:
            target.amount_primary, target.fx_rate_used = typed
    if (
        source.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
        and target.amount_account_source != ACCOUNT_AMOUNT_FROM_USER
    ):
        target.amount_account = source.amount_account
        target.amount_account_source = ACCOUNT_AMOUNT_FROM_USER


async def _reconcile_replaced_hold_with_existing_posted(
    session: AsyncSession,
    account: Account,
    existing_tx: Transaction,
    txn_data: TransactionData,
    *,
    claimed_replaced_ids: Optional[set[str]] = None,
    type_flipped_tx_ids: Optional[list[uuid.UUID]] = None,
    reimbursement_check_tx_ids: Optional[list[uuid.UUID]] = None,
) -> bool:
    """When a posted row already exists under `txn_data.external_id` and a later
    delta supplies `replaces_external_id` pointing at a pending hold that is
    still in the database, fold the hold's user edits and linked child records
    into `existing_tx` and remove the hold so the charge appears once."""
    if (
        not txn_data.replaces_external_id
        or txn_data.status != "posted"
        or existing_tx.status != "posted"
        or txn_data.replaces_external_id == existing_tx.external_id
    ):
        return False
    if claimed_replaced_ids is not None and txn_data.replaces_external_id in claimed_replaced_ids:
        return False
    pending_tx = (
        await session.execute(
            select(Transaction)
            .where(
                Transaction.account_id == account.id,
                Transaction.external_id == txn_data.replaces_external_id,
                Transaction.source == "sync",
                Transaction.status == "pending",
                Transaction.id != existing_tx.id,
            )
            .order_by(Transaction.created_at)
            .with_for_update()
        )
    ).scalars().first()
    if pending_tx is None:
        return False

    # Lock `existing_tx` before inspecting links or folding user work onto it.
    await session.flush()
    await session.refresh(existing_tx, with_for_update=True)

    # Check reimbursement role compatibility BEFORE mutating either row:
    # `reimbursement_service.replace_allocations` forbids any transaction from
    # being both an anchor and a counterpart (`A -> P -> B`), so leave the hold
    # intact instead of creating a forbidden chain or deleting the user's link.
    pending_reimb_rows = list(
        (
            await session.execute(
                select(ReimbursementAllocation)
                .where(
                    or_(
                        ReimbursementAllocation.anchor_id == pending_tx.id,
                        ReimbursementAllocation.counterpart_id == pending_tx.id,
                    )
                )
                .order_by(
                    ReimbursementAllocation.created_at.asc(),
                    ReimbursementAllocation.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    existing_reimb_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    currency_same = (existing_tx.currency or "").upper() == (pending_tx.currency or "").upper()
    if pending_reimb_rows:
        existing_reimb_pairs = {
            (row[0], row[1])
            for row in (
                await session.execute(
                    select(
                        ReimbursementAllocation.anchor_id,
                        ReimbursementAllocation.counterpart_id,
                    ).where(
                        or_(
                            ReimbursementAllocation.anchor_id == existing_tx.id,
                            ReimbursementAllocation.counterpart_id == existing_tx.id,
                        )
                    )
                )
            ).all()
        }
        existing_is_anchor = any(a == existing_tx.id for a, _ in existing_reimb_pairs)
        existing_is_counterpart = any(c == existing_tx.id for _, c in existing_reimb_pairs)
        adding_anchor_role = False
        adding_counterpart_role = False
        for alloc in pending_reimb_rows:
            new_anchor = existing_tx.id if alloc.anchor_id == pending_tx.id else alloc.anchor_id
            new_counterpart = (
                existing_tx.id if alloc.counterpart_id == pending_tx.id else alloc.counterpart_id
            )
            if (
                new_anchor == new_counterpart
                or (new_anchor, new_counterpart) in existing_reimb_pairs
                or (alloc.counterpart_id == pending_tx.id and not currency_same)
            ):
                continue
            if new_anchor == existing_tx.id:
                adding_anchor_role = True
            if new_counterpart == existing_tx.id:
                adding_counterpart_role = True
        if (existing_is_anchor or adding_anchor_role) and (
            existing_is_counterpart or adding_counterpart_role
        ):
            return False

    if claimed_replaced_ids is not None:
        claimed_replaced_ids.add(txn_data.replaces_external_id)

    pending_raw = pending_tx.raw_data if isinstance(pending_tx.raw_data, dict) else {}
    existing_raw = existing_tx.raw_data if isinstance(existing_tx.raw_data, dict) else {}
    pending_desc_is_manual = bool(
        description_is_manual(pending_tx) or pending_raw.get(USER_EDITED_DESCRIPTION_KEY)
    )
    existing_desc_was_manual = description_is_manual(existing_tx)
    existing_desc_is_manual = bool(
        existing_desc_was_manual or existing_raw.get(USER_EDITED_DESCRIPTION_KEY)
    )
    copied_description_from_pending = False
    if pending_desc_is_manual and not existing_desc_is_manual:
        existing_tx.description = pending_tx.description
        existing_tx.description_is_rule_managed = False
        copied_description_from_pending = True
    if pending_tx.notes:
        existing_tx.notes = merge_notes(existing_tx.notes, pending_tx.notes)
    if pending_tx.is_flagged and not existing_tx.is_flagged:
        existing_tx.is_flagged = True
        existing_tx.flag_due_date = pending_tx.flag_due_date
        existing_tx.flag_note = pending_tx.flag_note
    if pending_tx.exclude_from_pnl:
        existing_tx.exclude_from_pnl = True
    if pending_tx.is_ignored:
        existing_tx.is_ignored = True
    if pending_tx.is_paid is False:
        # Synced rows start paid, so only the person marks one unpaid.
        existing_tx.is_paid = False
    if currency_same and column_amount(Decimal(str(existing_tx.amount))) == column_amount(
        Decimal(str(pending_tx.amount))
    ):
        await _carry_typed_conversion(session, pending_tx, existing_tx)
    if pending_tx.reporting_date_override is not None and existing_tx.reporting_date_override is None:
        existing_tx.reporting_date_override = pending_tx.reporting_date_override
    if pending_tx.effective_bill_date is not None and existing_tx.effective_bill_date is None:
        existing_tx.effective_bill_date = pending_tx.effective_bill_date
        if account.type == "credit_card":
            matching_bills = list(
                (
                    await session.execute(
                        select(CreditCardBill.id)
                        .where(
                            CreditCardBill.account_id == account.id,
                            CreditCardBill.due_date == existing_tx.effective_bill_date,
                        )
                        .limit(2)
                    )
                ).scalars()
            )
            existing_tx.bill_id = matching_bills[0] if len(matching_bills) == 1 else None
        apply_effective_date(existing_tx, account)
    if pending_tx.recurring_transaction_id is not None and existing_tx.recurring_transaction_id is None:
        existing_tx.recurring_transaction_id = pending_tx.recurring_transaction_id
    if pending_tx.transfer_pair_id is not None and existing_tx.transfer_pair_id is None:
        existing_tx.transfer_pair_id = pending_tx.transfer_pair_id
        pending_tx.transfer_pair_id = None
        if existing_tx.type != pending_tx.type:
            if type_flipped_tx_ids is not None:
                type_flipped_tx_ids.append(existing_tx.id)
            else:
                await _unlink_same_direction_settled_transfers(session, [existing_tx.id])
    pending_category_is_user = bool(
        pending_raw.get(ADOPTED_MANUAL_KEY)
        or pending_raw.get(USER_EDITED_CATEGORY_KEY)
        or (
            SYNC_CATEGORY_KEY in pending_raw
            and _differs_from_sync(pending_raw, SYNC_CATEGORY_KEY, pending_tx.category_id)
        )
        or (
            pending_raw.get(USER_EDITED_KEY)
            and SYNC_CATEGORY_KEY not in pending_raw
            and USER_EDITED_PAYEE_KEY not in pending_raw
            and USER_EDITED_DESCRIPTION_KEY not in pending_raw
            and not description_is_manual(pending_tx)
            and pending_tx.category_id is not None
        )
    )
    existing_legacy_category_protected = bool(
        # Legacy rows edited before field-specific markers existed carry
        # only broad `USER_EDITED_KEY`. When the recorded change was a
        # description or payee edit (including a rename later echoed by
        # the provider), allow the hold's category through; otherwise
        # preserve the legacy row's category conservatively (including a
        # cleared `None` category).
        existing_raw.get(USER_EDITED_KEY)
        and SYNC_CATEGORY_KEY not in existing_raw
        and USER_EDITED_CATEGORY_KEY not in existing_raw
        and USER_EDITED_PAYEE_KEY not in existing_raw
        and USER_EDITED_DESCRIPTION_KEY not in existing_raw
        and not existing_desc_was_manual
    )
    existing_category_is_user = bool(
        existing_raw.get(ADOPTED_MANUAL_KEY)
        or existing_raw.get(USER_EDITED_CATEGORY_KEY)
        or (
            SYNC_CATEGORY_KEY in existing_raw
            and _differs_from_sync(existing_raw, SYNC_CATEGORY_KEY, existing_tx.category_id)
        )
        or existing_legacy_category_protected
    )
    pending_payee_is_user = bool(
        pending_raw.get(ADOPTED_MANUAL_KEY)
        or pending_raw.get(USER_EDITED_PAYEE_KEY)
        or (
            SYNC_PAYEE_KEY in pending_raw
            and _differs_from_sync(pending_raw, SYNC_PAYEE_KEY, pending_tx.payee_id)
        )
    )
    pending_payee_explicitly_cleared = bool(
        pending_tx.payee_id is None
        and (
            pending_raw.get(USER_EDITED_PAYEE_KEY)
            or (
                SYNC_PAYEE_KEY in pending_raw
                and _differs_from_sync(pending_raw, SYNC_PAYEE_KEY, None)
            )
        )
    )

    existing_payee_is_user = bool(
        existing_raw.get(ADOPTED_MANUAL_KEY)
        or existing_raw.get(USER_EDITED_PAYEE_KEY)
        or (
            SYNC_PAYEE_KEY in existing_raw
            and _differs_from_sync(existing_raw, SYNC_PAYEE_KEY, existing_tx.payee_id)
        )
    )

    copied_payee_from_pending = False
    if not existing_payee_is_user and (
        (
            pending_tx.payee_id is not None
            and (existing_tx.payee_id is None or pending_payee_is_user)
        )
        or pending_payee_explicitly_cleared
    ):
        existing_tx.payee_id = pending_tx.payee_id
        copied_payee_from_pending = True
    # A row is split across categories or among people, never both: the split
    # the posted row already has wins over the hold's.
    existing_has_splits = (
        await session.scalar(
            select(TransactionSplit.id)
            .where(TransactionSplit.transaction_id == existing_tx.id)
            .limit(1)
        )
    ) is not None
    copied_category_from_pending = False
    if (
        pending_tx.has_category_lines
        and not existing_tx.has_category_lines
        and not existing_category_is_user
        and not existing_has_splits
    ):
        existing_tx.category_id = None
        await session.execute(
            update(TransactionCategoryLine)
            .where(TransactionCategoryLine.transaction_id == pending_tx.id)
            .values(transaction_id=existing_tx.id)
        )
        pending_tx.has_category_lines = False
        existing_tx.has_category_lines = True
        copied_category_from_pending = True
        await session.flush()
        # Detach the eagerly loaded `category_lines` collection from `pending_tx`
        # without calling `.clear()` (which triggers delete-orphan) so deleting
        # `pending_tx` below does not cascade-delete the moved line rows.
        session.expire(pending_tx, ["category_lines"])
        session.expire(existing_tx, ["category_lines"])
        if column_amount(Decimal(str(existing_tx.amount))) != column_amount(
            Decimal(str(pending_tx.amount))
        ):
            await category_line_service.rescale_lines(session, existing_tx, pending_tx.amount)
        if existing_tx.type != pending_tx.type:
            try:
                await category_line_service.validate_existing_lines(session, existing_tx)
            except ValueError:
                await session.refresh(existing_tx, ["category_lines"])
                if existing_tx.category_lines:
                    largest = max(
                        existing_tx.category_lines,
                        key=lambda line: (line.amount, -line.position),
                    )
                    existing_tx.category_id = largest.category_id
                existing_tx.category_lines.clear()
                existing_tx.has_category_lines = False
                await session.flush()
    elif (
        not pending_tx.has_category_lines
        and not existing_tx.has_category_lines
        and not existing_category_is_user
        and (
            (pending_tx.category_id is not None and existing_tx.category_id is None)
            or pending_category_is_user
        )
    ):
        existing_tx.category_id = pending_tx.category_id
        copied_category_from_pending = True

    extra_markers: dict[str, Any] = {}
    if copied_category_from_pending and pending_category_is_user:
        extra_markers[USER_EDITED_KEY] = True
        extra_markers[USER_EDITED_CATEGORY_KEY] = True
    if copied_payee_from_pending and (pending_payee_is_user or pending_payee_explicitly_cleared):
        extra_markers[USER_EDITED_KEY] = True
        extra_markers[USER_EDITED_PAYEE_KEY] = True
    if copied_description_from_pending:
        extra_markers[USER_EDITED_KEY] = True
        extra_markers[USER_EDITED_DESCRIPTION_KEY] = True
    if extra_markers:
        if existing_legacy_category_protected:
            extra_markers[USER_EDITED_CATEGORY_KEY] = True
        existing_raw = existing_tx.raw_data if isinstance(existing_tx.raw_data, dict) else {}
        existing_tx.raw_data = {**existing_raw, **extra_markers}

    # Re-point attachments onto the surviving posted row.
    await session.execute(
        update(TransactionAttachment)
        .where(TransactionAttachment.transaction_id == pending_tx.id)
        .values(transaction_id=existing_tx.id)
    )

    # Re-point confirmed receipt extractions before deleting the replaced hold
    # (whose FK uses ON DELETE SET NULL) and update their confirmation payload.
    pending_extractions = (
        await session.scalars(
            select(DocumentExtraction).where(
                DocumentExtraction.transaction_id == pending_tx.id
            )
        )
    ).all()
    if pending_extractions:
        for extraction in pending_extractions:
            extraction.transaction_id = existing_tx.id
            if (
                isinstance(extraction.confirmed, dict)
                and extraction.confirmed.get("transaction_id") == str(pending_tx.id)
            ):
                extraction.confirmed = {
                    **extraction.confirmed,
                    "transaction_id": str(existing_tx.id),
                }
        await session.flush()

    # Re-point group splits if the posted row has no split of either kind.
    if not existing_has_splits and not existing_tx.has_category_lines:
        pending_has_splits = (
            await session.scalar(
                select(TransactionSplit.id)
                .where(TransactionSplit.transaction_id == pending_tx.id)
                .limit(1)
            )
        ) is not None
        if pending_has_splits:
            await session.execute(
                update(TransactionSplit)
                .where(TransactionSplit.transaction_id == pending_tx.id)
                .values(transaction_id=existing_tx.id)
            )
            if column_amount(Decimal(str(existing_tx.amount))) != column_amount(
                Decimal(str(pending_tx.amount))
            ):
                await _rescale_group_splits(session, existing_tx, pending_tx.amount)

    # Move non-conflicting same-currency invoice allocations and enforce the cap.
    existing_invoice_ids = set(
        (
            await session.execute(
                select(InvoiceAllocation.invoice_id).where(
                    InvoiceAllocation.transaction_id == existing_tx.id
                )
            )
        ).scalars()
    )
    pending_inv_rows = (
        await session.execute(
            select(InvoiceAllocation, Invoice.currency, Invoice.direction)
            .join(Invoice, Invoice.id == InvoiceAllocation.invoice_id)
            .where(InvoiceAllocation.transaction_id == pending_tx.id)
            .order_by(InvoiceAllocation.allocated_at.asc(), InvoiceAllocation.id.asc())
        )
    ).all()
    if pending_inv_rows:
        existing_currency = (existing_tx.currency or "").upper()
        for alloc, invoice_currency, direction in pending_inv_rows:
            if (
                alloc.invoice_id in existing_invoice_ids
                or (existing_tx.type != pending_tx.type and not _settles_invoice(existing_tx, direction))
                or (invoice_currency and existing_currency and invoice_currency.upper() != existing_currency)
            ):
                await session.delete(alloc)
            else:
                alloc.transaction_id = existing_tx.id
                existing_invoice_ids.add(alloc.invoice_id)
        await session.flush()
        await _reconcile_invoice_allocations(session, existing_tx, currency_changed=False)

    # Re-point invoice deductions before deleting the replaced hold
    # (whose FK uses ON DELETE SET NULL).
    await session.execute(
        update(InvoiceDeduction)
        .where(InvoiceDeduction.transaction_id == pending_tx.id)
        .values(transaction_id=existing_tx.id)
    )

    # Re-point both sides of group settlements for the same reason.
    await session.execute(
        update(GroupSettlement)
        .where(GroupSettlement.transaction_id == pending_tx.id)
        .values(transaction_id=existing_tx.id)
    )
    await _link_receiver_settlements_that_fit(session, existing_tx, replaced_id=pending_tx.id)

    # Move non-conflicting reimbursement allocations and defer direction/cap checks
    # until all settlements in the sync have finalized their directions.
    if pending_reimb_rows:
        for alloc in pending_reimb_rows:
            new_anchor = existing_tx.id if alloc.anchor_id == pending_tx.id else alloc.anchor_id
            new_counterpart = (
                existing_tx.id if alloc.counterpart_id == pending_tx.id else alloc.counterpart_id
            )
            if (
                new_anchor == new_counterpart
                or (new_anchor, new_counterpart) in existing_reimb_pairs
                or (alloc.counterpart_id == pending_tx.id and not currency_same)
            ):
                await session.delete(alloc)
                continue
            alloc.anchor_id = new_anchor
            alloc.counterpart_id = new_counterpart
            existing_reimb_pairs.add((new_anchor, new_counterpart))
        await session.flush()
        if reimbursement_check_tx_ids is not None:
            reimbursement_check_tx_ids.append(existing_tx.id)
        elif existing_tx.type != pending_tx.type and type_flipped_tx_ids is not None:
            type_flipped_tx_ids.append(existing_tx.id)
        else:
            await _unlink_invalid_settled_reimbursements(session, [existing_tx.id])
            await _cap_reimbursement_counterparts(session, [existing_tx.id])

    await session.delete(pending_tx)
    await session.flush()
    return True


async def _settle_replaced_pending(
    session: AsyncSession,
    provider,
    account: Account,
    txn_data: TransactionData,
    *,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    payee_source: str,
    account_currency: str,
    user_currency: str,
    bills_by_external_id: dict,
    known_linked_card_numbers: dict[uuid.UUID, set[str]],
    claimed_replaced_ids: Optional[set[str]] = None,
    type_flipped_tx_ids: Optional[list[uuid.UUID]] = None,
    reimbursement_check_tx_ids: Optional[list[uuid.UUID]] = None,
) -> Optional[Transaction]:
    """Upgrade the exact pending transaction named by ``txn_data.replaces_external_id``.

    Used when a provider explicitly links a posted entry to the pending entry
    it settled (e.g. Plaid ``pending_transaction_id``, ADR 0080), even when the
    settled amount (tips, holds) or posting date shifted.
    """
    if not txn_data.replaces_external_id or txn_data.status != "posted":
        return None
    if claimed_replaced_ids is not None and txn_data.replaces_external_id in claimed_replaced_ids:
        return None
    result = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account.id,
            Transaction.external_id == txn_data.replaces_external_id,
            Transaction.source == "sync",
            Transaction.status == "pending",
        )
        .order_by(Transaction.created_at)
    )
    pending_tx = result.scalars().first()
    if pending_tx is None:
        return None
    if claimed_replaced_ids is not None:
        claimed_replaced_ids.add(txn_data.replaces_external_id)
    if pending_tx.is_ignored:
        return pending_tx

    manual_description = await read_description_is_manual(session, pending_tx)
    had_payee = bool(pending_tx.payee)
    payee_id_before = pending_tx.payee_id
    had_user_edited = bool(
        isinstance(pending_tx.raw_data, dict) and pending_tx.raw_data.get(USER_EDITED_KEY)
    )
    gave_payee_before = _sync_gave_payee(pending_tx)
    payee_explicitly_cleared = (
        payee_id_before is None
        and (
            gave_payee_before is False
            or (gave_payee_before is None and had_payee and had_user_edited)
        )
    )
    amount_before = pending_tx.amount
    type_before = pending_tx.type
    currency_before = pending_tx.currency or ""
    previous = (
        provider.parse_raw_transaction(pending_tx.raw_data, payee_source)
        if isinstance(provider, BankProvider) and isinstance(pending_tx.raw_data, dict)
        else None
    )
    incoming_currency = (txn_data.currency or account_currency or "").strip().upper() or None
    currency_changed = bool(
        incoming_currency and incoming_currency != (pending_tx.currency or "").upper()
    )
    if currency_changed and incoming_currency is not None:
        pending_tx.currency = incoming_currency
        # Conversions or stored account charges for the old currency no longer
        # describe the posted currency. Clearing them avoids keeping stale
        # old-currency stamps when no FX rate exists for the new currency.
        pending_tx.amount_primary = None
        pending_tx.fx_rate_used = None
        pending_tx.amount_primary_typed = None
        pending_tx.amount_primary_typed_currency = None
        pending_tx.amount_account = None
        pending_tx.amount_account_source = None
    date_changed = pending_tx.date != txn_data.date
    if date_changed:
        pending_tx.date = txn_data.date
        if pending_tx.effective_bill_date is None:
            bill = (
                bills_by_external_id.get(txn_data.bill_external_id)
                if txn_data.bill_external_id
                else None
            )
            if bill is None and pending_tx.bill_id is not None:
                bill = await session.get(CreditCardBill, pending_tx.bill_id)
            apply_effective_date(
                pending_tx, account, bill_due_date=bill.due_date if bill else None
            )
    # Apply the settled type and amount BEFORE `_refresh_provider_values` so a
    # 0.00 foreign hold settling with `amount_in_account_currency` never divides
    # by the old zero amount in `_refresh_account_charge`.
    if pending_tx.type != txn_data.type and (
        previous is None or txn_data.type != previous.type
    ):
        pending_tx.type = txn_data.type
    amount_changed = column_amount(Decimal(str(amount_before))) != column_amount(txn_data.amount)
    if amount_changed:
        pending_tx.amount = txn_data.amount
        # Prior conversions and account charges belonged to the old amount; clear
        # them so a missing bank charge or FX rate leaves the row unconverted
        # (ADR 0027, ADR 0031, #353) instead of keeping stale figures for the
        # settled amount.
        pending_tx.amount_primary = None
        pending_tx.fx_rate_used = None
        pending_tx.amount_primary_typed = None
        pending_tx.amount_primary_typed_currency = None
        pending_tx.amount_account = None
        pending_tx.amount_account_source = None
        converted = _bank_converted_amount(txn_data, account_currency, user_currency)
        await _stamp_synced_primary_amount(
            session,
            pending_tx.user_id,
            pending_tx,
            converted,
            txn_data.amount_in_account_currency,
            restamp_account=True,
        )
        await category_line_service.rescale_lines(session, pending_tx, amount_before)

    linked_payee_id = await _refresh_provider_values(
        session,
        provider,
        pending_tx,
        txn_data,
        payee_source=payee_source,
        account_currency=account_currency,
        user_currency=user_currency,
    )
    payee_cleared_by_sync = (
        linked_payee_id is None
        and not had_user_edited
        and payee_id_before is not None
        and pending_tx.payee_id is None
    )

    if (date_changed or currency_changed) and not amount_changed:
        user_kept_account_amount = (
            pending_tx.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
        )
        if pending_tx.amount_primary_typed is None:
            converted = _bank_converted_amount(txn_data, account_currency, user_currency)
            if (
                converted is None
                and not currency_changed
                and txn_data.amount_in_account_currency is None
                and pending_tx.amount_account is not None
                and pending_tx.amount_account_source == ACCOUNT_AMOUNT_FROM_BANK
                and same_currency(account_currency, user_currency)
                and not same_currency(pending_tx.currency, account_currency)
                and pending_tx.amount
            ):
                converted = pending_tx.amount_account
            await _stamp_synced_primary_amount(
                session,
                pending_tx.user_id,
                pending_tx,
                converted,
                None if user_kept_account_amount else txn_data.amount_in_account_currency,
                restamp_account=(currency_changed or pending_tx.amount_account_source is None),
            )
        elif (
            (
                txn_data.amount_in_account_currency is not None
                and not user_kept_account_amount
            )
            or pending_tx.amount_account_source is None
        ):
            await stamp_account_amount(
                session,
                pending_tx,
                bank_amount=txn_data.amount_in_account_currency,
                recompute=(pending_tx.amount_account_source is None),
            )
    type_flipped = pending_tx.type != type_before
    await _reconcile_settled_links(
        session,
        pending_tx,
        old_amount=amount_before,
        old_type=type_before,
        old_currency=currency_before,
        defer_reimbursement_cap=(type_flipped and type_flipped_tx_ids is not None),
        reimbursement_check_tx_ids=reimbursement_check_tx_ids,
    )
    if type_flipped:
        if type_flipped_tx_ids is not None:
            type_flipped_tx_ids.append(pending_tx.id)
        else:
            await _unlink_same_direction_settled_transfers(session, [pending_tx.id])
            await _unlink_invalid_settled_reimbursements(session, [pending_tx.id])
            await _cap_reimbursement_counterparts(session, [pending_tx.id])
    _merge_sync_metadata(pending_tx, txn_data, replace_external_id=True)
    pending_tx.status = "posted"
    if (
        not had_payee
        and not payee_explicitly_cleared
        and pending_tx.payee
        and pending_tx.payee_id is None
    ):
        pending_tx.payee_id = (
            await get_or_create_payee(
                session, user_id, pending_tx.payee, workspace_id=workspace_id
            )
        ).id
        linked_payee_id = pending_tx.payee_id
    # Keep `SYNC_PAYEE_KEY` aligned when settlement itself linked, updated, or
    # cleared the provider payee so a later `removed_transaction_ids` does not
    # mistake the settled provider payee for user work.
    if linked_payee_id is not None or payee_cleared_by_sync:
        raw = pending_tx.raw_data if isinstance(pending_tx.raw_data, dict) else {}
        if SYNC_PAYEE_KEY in raw or SYNC_CATEGORY_KEY in raw:
            pending_tx.raw_data = {
                **raw,
                SYNC_PAYEE_KEY: str(linked_payee_id) if linked_payee_id is not None else "",
            }
    await apply_rules_to_settled_transaction(
        session,
        user_id,
        pending_tx,
        manual_description=manual_description,
        synced_payee_id=linked_payee_id,
        skip_payee=payee_explicitly_cleared,
    )
    _relink_bill(pending_tx, txn_data, account, bills_by_external_id)
    if txn_data.card_masked_number is not None:
        pending_tx.card_masked_number = txn_data.card_masked_number
    await _remember_linked_card(
        session, account, txn_data.card_masked_number, known_linked_card_numbers
    )
    return pending_tx


def _holds_user_work_for_removed(
    tx: Transaction,
    *,
    expected_payee_id: Optional[uuid.UUID] = None,
    check_payee_id: bool = False,
    require_original_description: bool = True,
) -> bool:
    """Whether a synced row carries user work that prevents automated deletion.

    Pending rows carry ``SYNC_CATEGORY_KEY`` from insert, so ``_holds_user_work``
    is exact for them. Posted plugin rows do not stamp ``SYNC_CATEGORY_KEY``,
    so we check ``SYNCED_TEXT`` for payee/notes/type/amount/payee_id edits and
    keep any categorized, FX-typed, excluded, or unpaid posted row.
    """
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
    if tx.status == "pending" or SYNC_CATEGORY_KEY in raw:
        return _holds_user_work(
            tx, require_original_description=require_original_description
        )
    if raw.get(ADOPTED_MANUAL_KEY) or raw.get(USER_EDITED_KEY):
        return True
    if (
        tx.reporting_date_override is not None
        or tx.effective_bill_date is not None
        or tx.recurring_transaction_id is not None
        or tx.has_category_lines
        or tx.category_id is not None
        or tx.amount_primary_typed is not None
        or tx.amount_account_source == ACCOUNT_AMOUNT_FROM_USER
        or tx.exclude_from_pnl
        or tx.is_paid is False
        or (require_original_description and tx.original_description is None)
    ):
        return True
    if (
        tx.original_description is not None
        and tx.description != tx.original_description
        and not tx.description_is_rule_managed
    ):
        return True
    if _synced_amount_or_type_edited(tx, raw):
        return True
    sent = raw.get(SYNCED_TEXT)
    if isinstance(sent, dict):
        sent_payee = (sent.get("payee") or "").strip()
        if (tx.payee or "").strip() != sent_payee:
            return True
        if (tx.notes or "").strip() != (sent.get("notes") or "").strip():
            return True
        if not sent_payee:
            if tx.payee_id is not None:
                return True
        elif check_payee_id:
            if tx.payee_id != expected_payee_id:
                return True
        elif tx.payee_id is None:
            return True
        return False
    if (tx.notes or "").strip():
        return True
    if tx.payee_id is None:
        return False
    if check_payee_id:
        return tx.payee_id != expected_payee_id
    return True


async def _expected_synced_payee_id(
    session: AsyncSession,
    tx: Transaction,
    payee_cache: dict[tuple[uuid.UUID, str], Optional[uuid.UUID]],
    *,
    fallback_to_tx_payee: bool = False,
) -> tuple[Optional[uuid.UUID], bool]:
    """Resolve the payee entity id expected from the provider's payee text."""
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else {}
    sent = raw.get(SYNCED_TEXT)
    if isinstance(sent, dict):
        payee_name = (sent.get("payee") or "").strip()
    elif fallback_to_tx_payee:
        payee_name = (tx.payee or "").strip()
    else:
        payee_name = ""
    if not payee_name:
        return None, False
    cache_key = (tx.workspace_id, payee_name.casefold())
    if cache_key not in payee_cache:
        payee_row = await find_payee_by_name(session, tx.workspace_id, payee_name)
        payee_cache[cache_key] = payee_row.id if payee_row else None
    return payee_cache[cache_key], True


async def _delete_removed_transactions(
    session: AsyncSession,
    account_id: uuid.UUID,
    removed_external_ids: Sequence[str],
    *,
    protected_external_ids: set[str],
) -> set[uuid.UUID]:
    """Delete synced rows the provider explicitly removed (ADR 0080).

    Runs after the transaction upsert pass so a pending row upgraded via
    ``replaces_external_id`` already carries its posted ``external_id`` and is
    left untouched. Rows the user edited, flagged, ignored, paired as a
    transfer, attached a file to, split in a group, linked to a settlement,
    receipt, mortgage breakdown, or allocated to an invoice are preserved and
    their IDs returned so downstream phantom cleanup cannot delete them either.
    """
    candidate_ids = [
        ext_id
        for ext_id in dict.fromkeys(removed_external_ids)
        if ext_id and ext_id not in protected_external_ids
    ]
    if not candidate_ids:
        return set()
    candidates: list[Transaction] = []
    for start in range(0, len(candidate_ids), _DB_IN_BATCH_SIZE):
        batch = candidate_ids[start : start + _DB_IN_BATCH_SIZE]
        result = await session.execute(
            select(Transaction)
            .where(
                Transaction.account_id == account_id,
                Transaction.source == "sync",
                Transaction.external_id.in_(batch),
            )
            .with_for_update()
        )
        candidates.extend(result.scalars().all())
    payee_cache: dict[tuple[uuid.UUID, str], Optional[uuid.UUID]] = {}
    preserved: set[uuid.UUID] = set()
    gone: list[Transaction] = []
    for tx in candidates:
        if tx.is_ignored or tx.transfer_pair_id is not None or tx.is_flagged:
            preserved.add(tx.id)
            continue
        expected_payee_id, check_payee_id = await _expected_synced_payee_id(
            session, tx, payee_cache
        )
        if _holds_user_work_for_removed(
            tx,
            expected_payee_id=expected_payee_id,
            check_payee_id=check_payee_id,
        ):
            preserved.add(tx.id)
        else:
            gone.append(tx)
    if gone:
        kept = await _rows_with_links(session, [tx.id for tx in gone])
        for tx in gone:
            if tx.id in kept:
                preserved.add(tx.id)
            else:
                await session.delete(tx)
    return preserved


async def _rows_with_links(
    session: AsyncSession, transaction_ids: list[uuid.UUID],
) -> set[uuid.UUID]:
    """The rows among ``transaction_ids`` something else hangs off.

    A file, a group share or settlement, a mortgage breakdown, a confirmed
    receipt, or an invoice payment/deduction would go with or lose its link to
    the row: deleting an allocated hold would reopen the invoice, and a deleted
    row loses what the user attached to it.
    """
    if not transaction_ids:
        return set()
    kept: set[uuid.UUID] = set()
    columns = (
        TransactionAttachment.transaction_id,
        TransactionSplit.transaction_id,
        InvoiceAllocation.transaction_id,
        InvoiceDeduction.transaction_id,
        MortgagePaymentAllocation.payment_transaction_id,
        MortgagePaymentAllocation.loan_transaction_id,
        GroupSettlement.transaction_id,
        GroupSettlement.receiver_transaction_id,
        DocumentExtraction.transaction_id,
        ReimbursementAllocation.anchor_id,
        ReimbursementAllocation.counterpart_id,
    )
    for start in range(0, len(transaction_ids), _DB_IN_BATCH_SIZE):
        batch = transaction_ids[start : start + _DB_IN_BATCH_SIZE]
        for column in columns:
            kept.update(
                tx_id for tx_id in (await session.execute(
                    select(column).where(column.in_(batch))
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


async def _remove_cancelled_posted_rows(
    session: AsyncSession, account_id: uuid.UUID,
) -> None:
    """Delete the posted rows an earlier version made of a cancelled entry.

    Before #1560 a flat Enable Banking entry with status CNCL or RJCT landed
    as a posted row, and it stayed next to the booked entries, counted in the
    balance and the reports, for good. Its stored payload still says the
    bank cancelled it; no posted entry ever does. Rows the user worked on,
    a flag (and the reminder note that goes with it) included, and rows a
    transfer, a file, a group share or an invoice payment hangs off, are
    kept.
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
    protected_transaction_ids: Optional[set[uuid.UUID]] = None,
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
            Transaction.is_ignored.is_(False),
            Transaction.is_flagged.is_(False),
        )
    )
    unmatched = list(unmatched_result.scalars().all())

    payee_cache: dict[tuple[uuid.UUID, str], Optional[uuid.UUID]] = {}
    phantom_candidates: list[Transaction] = []
    for tx in unmatched:
        if protected_transaction_ids and tx.id in protected_transaction_ids:
            continue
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
        matched_sibling = False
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
                matched_sibling = True
                break
        if not matched_sibling:
            continue
        expected_payee_id, check_payee_id = await _expected_synced_payee_id(
            session, tx, payee_cache, fallback_to_tx_payee=True
        )
        if _holds_user_work_for_removed(
            tx,
            expected_payee_id=expected_payee_id,
            check_payee_id=check_payee_id,
            require_original_description=False,
        ):
            continue
        phantom_candidates.append(tx)

    touched: set[uuid.UUID] = set()
    if phantom_candidates:
        kept = await _rows_with_links(session, [tx.id for tx in phantom_candidates])
        for tx in phantom_candidates:
            if tx.id in kept:
                continue
            await session.delete(tx)
            touched.add(tx.account_id)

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


def _compute_bill_close_date(due_date: date, close_day: Optional[int]) -> date:
    """The cycle's close date — when the bank snapshots the bill and applies
    finance charges. We don't get this from the provider directly; we derive
    it as "the most recent statement_close_day on or before the bill's
    due_date" (a few days before due, the typical close-to-due gap). When
    the account has no close_day configured we fall back to due_date.

    Why this date, not due_date: charges accrue at close, before the user
    pays the bill. Stamping them at due_date makes them appear chronologically
    after the payment in the tx list, which doesn't match real bank semantics.
    """
    import calendar  # local — not used elsewhere in this file
    if not close_day:
        return due_date
    last = calendar.monthrange(due_date.year, due_date.month)[1]
    same_month = date(due_date.year, due_date.month, min(close_day, last))
    if same_month <= due_date:
        return same_month
    if due_date.month == 1:
        py, pm = due_date.year - 1, 12
    else:
        py, pm = due_date.year, due_date.month - 1
    plast = calendar.monthrange(py, pm)[1]
    return date(py, pm, min(close_day, plast))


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
    from itertools import combinations  # local — not used elsewhere in this file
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
    charge_date = _compute_bill_close_date(bill.due_date, account.statement_close_day)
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


#: Pluggy raw categories that identify a credit-card bill payment (debt
#: repayment) rather than a merchant refund.
_CARD_PAYMENT_RAW_CATEGORIES = frozenset({
    "credit card payment",
    "transfer",
    "transfers",
    "wire transfers",
    "same person transfer",
})

#: Normalized token prefixes that mark a credit on a credit card as a
#: refund/reversal rather than a bill payment. Checked before payment keywords
#: so wording like "ESTORNO PAGAMENTO" stays a refund.
_CARD_REFUND_PREFIXES = (
    "estorn",
    "refund",
    "reembols",
    "devoluc",
    "devolv",
    "chargeback",
    "cashback",
    "cancel",
    "revers",
)

#: Normalized whole tokens that mark a credit on a credit card as a bill
#: payment (Brazilian and English statement wording).
_CARD_PAYMENT_WORDS = frozenset({
    "pagamento",
    "pagto",
    "pgto",
    "payment",
    "autopay",
})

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


def _follows_its_transactions(
    provider_name: str,
    account: Account,
    acc_data: AccountData,
) -> bool:
    """Whether a plugin's card came without a balance, so its rows state the debt."""
    return (
        is_plugin_provider(provider_name)
        and account.type == "credit_card"
        and acc_data.balance_published is False
    )


def _bill_closing_date(
    bill: CreditCardBill, statement_close_day: Optional[int]
) -> Optional[date]:
    """Statement closing date for a CreditCardBill, or None when unknown."""
    raw = bill.raw_data if isinstance(bill.raw_data, dict) else None
    if raw is not None:
        for key in ("billClosingDate", "closingDate"):
            value = raw.get(key)
            if isinstance(value, str) and len(value) >= 10:
                try:
                    return date.fromisoformat(value[:10])
                except ValueError:
                    continue
    if statement_close_day:
        return _compute_bill_close_date(bill.due_date, statement_close_day)
    return None


def _tx_amount_in_account_currency(tx: Transaction, account_currency: str) -> Decimal:
    """Transaction magnitude in its account's currency (ADR 0027).

    Matches ``amount_in_account_currency`` in ``_query_filters.py``: an
    unconverted foreign row contributes zero instead of being read 1:1.
    """
    if (tx.currency or "").upper() == (account_currency or "").upper():
        return abs(Decimal(str(tx.amount)))
    if tx.amount_account is not None:
        return abs(Decimal(str(tx.amount_account)))
    return Decimal("0")


def _tx_words(tx: Transaction) -> set[str]:
    return set(normalize_words(tx.original_description)) | set(
        normalize_words(tx.description)
    )


def _is_card_refund_description(tx: Transaction) -> bool:
    return any(word.startswith(_CARD_REFUND_PREFIXES) for word in _tx_words(tx))


def _is_card_payment_credit(tx: Transaction, category: Optional[Category]) -> bool:
    """Whether a credit-card ``credit`` row is a bill payment (not a refund).

    Bill payments settle debt oldest-first (first any unpaid prior closed bill,
    then the current open cycle). Refunds reduce the current open cycle
    directly so a refund within the cycle cancels its charges even before the
    previous bill is paid.
    """
    if tx.transfer_pair_id is not None:
        return True
    if category is not None and category.treat_as_transfer:
        return True
    words = _tx_words(tx)
    if any(word.startswith(_CARD_REFUND_PREFIXES) for word in words):
        return False
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else None
    if raw is not None:
        raw_cat = raw.get("category")
        if isinstance(raw_cat, str):
            raw_cat_lower = raw_cat.strip().lower()
            if (
                raw_cat_lower in _CARD_PAYMENT_RAW_CATEGORIES
                or "credit card payment" in raw_cat_lower
            ):
                return True
    if _CARD_PAYMENT_WORDS.intersection(words):
        return True
    if {"debito", "automatico"} <= words or {"deb", "aut"} <= words:
        return True
    return False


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
            and not _is_card_refund_description(tx)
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
        close_date = _bill_closing_date(bill, account.statement_close_day)
        if close_date is not None:
            if close_date <= today:
                closed_with_close.append((close_date, bill))
                closed_bill_ids.add(bill.id)
            else:
                open_bill_ids.add(bill.id)
        elif bill.due_date <= today:
            closed_without_close.append(bill)
            closed_bill_ids.add(bill.id)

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

        for tx, cat in rows:
            amt = _tx_amount_in_account_currency(tx, account.currency)
            if amt <= 0:
                continue
            if tx.bill_id is not None and tx.bill_id in closed_bill_ids:
                if (
                    latest_closed_bill is not None
                    and tx.bill_id == latest_closed_bill.id
                    and tx.type == "credit"
                    and (latest_closed_bill.currency or account.currency).upper()
                    == account.currency.upper()
                ):
                    is_payment = _is_card_payment_credit(tx, cat) or (
                        tx.date > latest_close_date
                        and tx.status == "posted"
                        and prior_bill_owed > 0
                        and amt == prior_bill_owed
                        and not _is_card_refund_description(tx)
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
                if _is_card_payment_credit(tx, cat):
                    payment_credits += amt
                else:
                    other_credits.append((tx, amt))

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
        amt = _tx_amount_in_account_currency(tx, account.currency)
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
        amt = _tx_amount_in_account_currency(tx, account.currency)
        if amt <= 0:
            continue
        if _is_card_payment_credit(tx, cat):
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
            if _is_card_payment_credit(tx, cat) and prior_bill_owed > 0:
                amt = _tx_amount_in_account_currency(tx, account.currency)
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
            amt = _tx_amount_in_account_currency(tx, account.currency)
            if amt <= 0:
                continue
            if tx.type == "debit":
                prior_debits += amt
            elif tx.type == "credit":
                if _is_card_payment_credit(tx, cat):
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
    with rates_in_callers_transaction():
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
        type_flipped_tx_ids: list[uuid.UUID] = []
        reimbursement_check_tx_ids: list[uuid.UUID] = []
        protected_removed_tx_ids: set[uuid.UUID] = set()
        # Accounts whose balance and whole transaction feed this run read.
        # One skipped, throttled or cut short may be missing rows (a card
        # payment among them), so the card mirror check leaves it out.
        complete_feed_account_ids: set[uuid.UUID] = set()
        merged_count = 0
        live_txn_external_ids: dict[uuid.UUID, set[str]] = {}
        incomplete_fetch_account_ids: set[uuid.UUID] = set()
        incremental_account_ids: set[uuid.UUID] = set()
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
        if is_plugin_provider(connection.provider):
            await _follow_rekeyed_holding_accounts(session, connection, accounts_data)
        provider_incomplete_holdings = getattr(
            provider, "incomplete_holdings_account_ids", None
        )
        incomplete_holdings_ids = (
            provider_incomplete_holdings
            if isinstance(provider_incomplete_holdings, (set, frozenset))
            else ()
        )
        auto_invested_deducted = await _resolve_auto_invested_deductions(
            session,
            connection,
            holdings,
            accounts_data,
            incomplete_holdings_account_ids=incomplete_holdings_ids,
        )
        institution_cache: dict[str, Institution] = {}
        unpublished_zero_cards: dict[uuid.UUID, Account] = {}
        cards_following_rows: list[Account] = []
        for acc_data in accounts_data:
            institution = await _resolve_institution(
                session, connection.id, institution_cache, acc_data
            )
            account = await _find_existing_connected_account(
                session,
                connection,
                acc_data,
                institution,
                incoming_external_ids,
                incoming_institution_external_ids,
            )

            if account is not None:
                account.user_id = user_id
                account.workspace_id = connection.workspace_id
                await session.execute(
                    update(Transaction)
                    .where(
                        Transaction.account_id == account.id,
                        Transaction.source == "sync",
                    )
                    .values(user_id=user_id, workspace_id=connection.workspace_id)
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

            # Honor user intent: a closed connected account stays closed and is
            # not touched by sync. The row is left alone (no balance/name
            # rewrite, no new transactions) but the connection link is kept so
            # the next sync still finds it here instead of creating a duplicate
            # active account (issue #90). Its institution pointer still follows
            # the provider, though — otherwise a renamed org's abandoned row
            # would stay pinned forever and keep a single-bank link presenting
            # as multi-institution.
            if account and account.is_closed:
                incremental = getattr(provider, "incremental_account_ids", None)
                if isinstance(incremental, set) and acc_data.external_id in incremental:
                    incremental_account_ids.add(account.id)
                if institution is not None and account.institution_id != institution.id:
                    account.institution_id = institution.id
                has_inc_changes = getattr(provider, "has_incremental_changes", None)
                skipped_closed = getattr(provider, "skipped_closed_incremental_accounts", None)
                if (
                    callable(has_inc_changes)
                    and isinstance(skipped_closed, set)
                    and has_inc_changes(acc_data.external_id)
                ):
                    skipped_closed.add(str(account.id))
                continue

            if account:
                # Normalize the provider sign using the account's CURRENT type,
                # which reflects any user override (sync never rewrites `type`).
                # SimpleFIN reports card debt as negative under a "checking"
                # label; once the user overrides the type to credit_card the
                # downstream sites negate it, so store positive-for-debt to keep
                # them provider-agnostic and avoid double-counting. A loan reads
                # the same way whatever the provider called the account.
                # When a provider explicitly marks the balance unpublished
                # (`balance_published is False`), keep the stored balance instead
                # of overwriting it with a placeholder zero. Pluggy's is stored:
                # a card's debt is derived from its open cycle afterwards.
                if acc_data.balance_published is not False or connection.provider == "pluggy":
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
                if account.type == "loan":
                    # Same rule as credit cards: preserve existing or user-entered
                    # loan contract terms whenever the provider omits them.
                    if acc_data.payment_due_day is not None:
                        account.payment_due_day = acc_data.payment_due_day
                    if acc_data.minimum_payment is not None:
                        account.minimum_payment = acc_data.minimum_payment
                    if acc_data.loan_kind is not None:
                        account.loan_kind = acc_data.loan_kind
                    if acc_data.loan_original_amount is not None:
                        account.loan_original_amount = acc_data.loan_original_amount
                    if acc_data.loan_interest_rate is not None:
                        account.loan_interest_rate = acc_data.loan_interest_rate
                    if acc_data.loan_rate_period is not None:
                        account.loan_rate_period = acc_data.loan_rate_period
                    if acc_data.loan_term_months is not None:
                        account.loan_term_months = acc_data.loan_term_months
                    if acc_data.loan_first_payment_date is not None:
                        account.loan_first_payment_date = acc_data.loan_first_payment_date
                    if acc_data.loan_amortization is not None:
                        account.loan_amortization = acc_data.loan_amortization
            else:
                is_cc = acc_data.type == "credit_card"
                is_loan = acc_data.type == "loan"
                account = Account(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    connection_id=connection.id,
                    external_id=acc_data.external_id,
                    stable_external_id=acc_data.stable_external_id,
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
                    payment_due_day=acc_data.payment_due_day if (is_cc or is_loan) else None,
                    minimum_payment=acc_data.minimum_payment if (is_cc or is_loan) else None,
                    card_brand=acc_data.card_brand if is_cc else None,
                    card_level=acc_data.card_level if is_cc else None,
                    loan_kind=acc_data.loan_kind if is_loan else None,
                    loan_original_amount=acc_data.loan_original_amount if is_loan else None,
                    loan_interest_rate=acc_data.loan_interest_rate if is_loan else None,
                    loan_rate_period=acc_data.loan_rate_period if is_loan else None,
                    loan_term_months=acc_data.loan_term_months if is_loan else None,
                    loan_first_payment_date=acc_data.loan_first_payment_date if is_loan else None,
                    loan_amortization=acc_data.loan_amortization if is_loan else None,
                    shared_balance_group=(
                        f"{connection.id}:{acc_data.shared_balance_group}"
                        if acc_data.shared_balance_group else None
                    ),
                    institution_id=institution.id if institution else None,
                )
                session.add(account)
                await session.flush()

            await _sync_reserved_balances(session, account, acc_data)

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
            since = (
                connection.last_sync_at.date() - timedelta(days=14)
                if connection.last_sync_at
                else None
            )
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

            # Every id the provider returned, pending ones included, so the
            # phantom cleanup still sees a pending row the filter below skips.
            live_txn_external_ids[account.id] = {
                txn.external_id for txn in transactions_data
            }
            # Entries the bank lists as cancelled are not imported, but they
            # are still listed: a hold stored under one has not settled.
            cancelled = getattr(provider, "cancelled_transaction_ids", None)
            if isinstance(cancelled, dict):
                live_txn_external_ids[account.id] |= cancelled.get(
                    acc_data.external_id, set()
                )
            incomplete = getattr(provider, "incomplete_account_ids", None)
            if isinstance(incomplete, set) and acc_data.external_id in incomplete:
                incomplete_fetch_account_ids.add(account.id)
            incremental = getattr(provider, "incremental_account_ids", None)
            is_incremental = isinstance(incremental, set) and acc_data.external_id in incremental
            if is_incremental:
                incremental_account_ids.add(account.id)
            if _feed_came_whole(provider, acc_data.external_id) and not is_incremental:
                complete_feed_account_ids.add(account.id)
            if not import_pending:
                transactions_data = [t for t in transactions_data if t.status != "pending"]

            incoming_txn_external_ids = {txn.external_id for txn in transactions_data}
            superseded_pending_ids = {
                txn.replaces_external_id
                for txn in transactions_data
                if txn.replaces_external_id and txn.status == "posted"
            }
            if superseded_pending_ids:
                posted_txn_external_ids = {
                    txn.external_id for txn in transactions_data if txn.status == "posted"
                }
                live_txn_external_ids[account.id] -= (
                    superseded_pending_ids - posted_txn_external_ids
                )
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
            # `complete_feed` in its manifest. Incremental (cursor-based) feeds
            # report removals explicitly via `removed_transaction_ids` instead.
            vouches_feed = getattr(provider, "complete_feed", False) is True
            expires_holds = (
                (connection.provider == "enable_banking" or vouches_feed)
                and not partial_feed
                and not is_incremental
            )
            hold_live_ids = live_txn_external_ids[account.id] if claims_holds else None
            claimed_replaced_ids: set[str] = set()
            for txn_data in transactions_data:
                if txn_data.status == "pending" and txn_data.external_id in superseded_pending_ids:
                    continue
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
                # `.first()` rather than `.scalar_one_or_none()`: a prior sync
                # race (two overlapping passes both select-then-insert the same
                # external_id before either commits) can leave two rows sharing
                # (account_id, external_id). scalar_one_or_none() would raise
                # MultipleResultsFound and abort the whole connection's sync;
                # we instead reconcile onto the oldest matching row and skip
                # re-inserting, so a stray duplicate is harmless and never grows.
                existing_tx = existing.scalars().first()
                if existing_tx:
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
                    payee_was_empty = existing_tx.payee_id is None
                    await _refresh_provider_values(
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
                        await apply_rules_to_settled_transaction(
                            session, user_id, existing_tx,
                            manual_description=manual_description,
                            synced_payee_id=(
                                existing_tx.payee_id if payee_was_empty else None
                            ),
                        )
                    elif await _reconcile_replaced_hold_with_existing_posted(
                        session,
                        account,
                        existing_tx,
                        txn_data,
                        claimed_replaced_ids=claimed_replaced_ids,
                        type_flipped_tx_ids=type_flipped_tx_ids,
                        reimbursement_check_tx_ids=reimbursement_check_tx_ids,
                    ):
                        if not existing_tx.is_ignored and existing_tx.external_id:
                            promoted_txn_external_ids.setdefault(account.id, set()).add(
                                existing_tx.external_id
                            )
                    # Self-heal bill linkage: a tx that pre-dates the bills
                    # feature (or whose bill we hadn't ingested last time)
                    # picks up bill_id + bank-truth effective_date on the
                    # first sync after the bill becomes available. Same
                    # branch covers re-bucketing if the bank moved a tx to
                    # a different bill (e.g. a chargeback).
                    _relink_bill(existing_tx, txn_data, account, bills_by_external_id)
                    continue

                # Pass 1.5: Explicit pending→posted replacement (ADR 0080).
                # When a provider names the pending external_id this posted row
                # settles (e.g. Plaid `pending_transaction_id`), upgrade that
                # row in place before fuzzy matching or twin heuristics.
                replaced_tx = await _settle_replaced_pending(
                    session,
                    provider,
                    account,
                    txn_data,
                    user_id=user_id,
                    workspace_id=workspace_id,
                    payee_source=payee_source,
                    account_currency=acc_data.currency or user_currency,
                    user_currency=user_currency,
                    bills_by_external_id=bills_by_external_id,
                    known_linked_card_numbers=known_linked_card_numbers,
                    claimed_replaced_ids=claimed_replaced_ids,
                    type_flipped_tx_ids=type_flipped_tx_ids,
                    reimbursement_check_tx_ids=reimbursement_check_tx_ids,
                )
                if replaced_tx is not None:
                    if not replaced_tx.is_ignored and replaced_tx.external_id:
                        promoted_txn_external_ids.setdefault(account.id, set()).add(
                            replaced_tx.external_id
                        )
                    continue

                # Pass 2: Fuzzy match against manual transactions
                fuzzy_match = await _fuzzy_match_manual(session, account.id, txn_data)
                if fuzzy_match:
                    if fuzzy_match.is_ignored:
                        continue
                    _merge_sync_metadata(fuzzy_match, txn_data)
                    fuzzy_match.source = "sync"
                    # The bank just confirmed the row the user typed (#15).
                    fuzzy_match.is_paid = True
                    _mark_adopted_manual(fuzzy_match)
                    merged_count += 1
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
                    incoming_batch=transactions_data,
                    reserved_external_ids=superseded_pending_ids,
                    eb_payload_dates=connection.provider == "enable_banking",
                    allow_status_twin=not is_incremental,
                )
                if synced_dup:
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
                        linked_payee_id = await _refresh_twin_payee(
                            session, synced_dup, txn_data
                        )
                        had_payee = bool(synced_dup.payee)
                        _merge_sync_metadata(
                            synced_dup,
                            txn_data,
                            replace_external_id=synced_dup.source == "sync",
                        )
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
                    elif synced_dup.external_id != txn_data.external_id:
                        # Same logical posted row re-keyed by a provider such
                        # as SimpleFIN. Keep the user's row and move its
                        # idempotency key forward instead of inserting a twin.
                        # A stale pending twin of a posted row moves nothing.
                        await _refresh_twin_payee(session, synced_dup, txn_data)
                        _merge_sync_metadata(
                            synced_dup,
                            txn_data,
                            replace_external_id=_takes_twin_key(synced_dup, txn_data),
                        )
                    continue

                incoming_currency = (
                    txn_data.currency or acc_data.currency or user_currency
                )
                acct_currency = acc_data.currency or user_currency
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
                    )
                )
                if placeholder:
                    if placeholder.is_ignored:
                        continue
                    placeholder.external_id = txn_data.external_id
                    placeholder.source = "sync"
                    # The bill's charge reached the statement (#15).
                    placeholder.is_paid = True
                    placeholder.status = txn_data.status
                    placeholder.raw_data = txn_data.raw_data
                    if txn_data.card_masked_number is not None:
                        placeholder.card_masked_number = txn_data.card_masked_number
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
                        # A split placeholder keeps its split, resized.
                        await category_line_service.rescale_lines(
                            session, placeholder, expected_amount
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
                    # A split bill hands its parts to the charge it claims.
                    await category_line_service.apply_template_split(
                        session, transaction, recurring_link_for_split
                    )
                if transaction.category_id is None and not transaction.has_category_lines:
                    transaction.category_id = category_id
                _record_sync_category(transaction)

                await _stamp_synced_primary_amount(
                    session, user_id, transaction, converted,
                    txn_data.amount_in_account_currency,
                )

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
            if unseen_pending:
                try:
                    reread = _for_account(
                        provider,
                        account,
                        await provider.get_transactions_by_date(
                            credentials,
                            acc_data.external_id,
                            min(unseen_pending.values()) - _PENDING_REREAD_LOOKBACK,
                            payee_source=payee_source,
                        ),
                        payee_source,
                        holder=acc_data.holder,
                    )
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
                known_ids = set(
                    (
                        await session.execute(
                            select(Transaction.external_id).where(
                                Transaction.account_id == account.id,
                                Transaction.external_id.in_(reread_ids),
                            )
                        )
                    ).scalars()
                )
                for txn_data in reread:
                    if txn_data.status != "posted" or txn_data.external_id in seen_ids:
                        continue
                    if (
                        txn_data.external_id in unseen_pending
                        or txn_data.external_id not in known_ids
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

            # A hold that left a complete feed and that no booked entry claimed
            # above was cancelled. The first sync has no rows to expire.
            if expires_holds and since is not None:
                await _expire_cancelled_holds(
                    session,
                    account.id,
                    acc_data.external_id,
                    live_txn_external_ids[account.id],
                    since,
                    uid_keyed=connection.provider == "enable_banking",
                    claimable=connection.provider == "enable_banking",
                )

            # Explicit removals from cursor-based incremental feeds (ADR 0080).
            # Runs after the upsert loop so pending rows upgraded via
            # `replaces_external_id` already carry their posted id.
            get_removed = getattr(provider, "get_removed_transaction_ids", None)
            removed_ids = (
                await get_removed(credentials, acc_data.external_id)
                if callable(get_removed)
                else []
            )
            if removed_ids:
                protected_removed_tx_ids.update(
                    await _delete_removed_transactions(
                        session,
                        account.id,
                        removed_ids,
                        protected_external_ids=live_txn_external_ids[account.id],
                    )
                )

            # A row an earlier version stored as posted from a cancelled entry
            # never moved money; its own payload still says so (#1232).
            if connection.provider == "enable_banking":
                await _remove_cancelled_posted_rows(session, account.id)

            # Reconcile the opening balance after any new transactions land so
            # SUM(all txs) keeps matching account.balance from the provider.
            await _drop_finance_charges_with_twins(session, account)
            if _has_unpublished_zero_card_balance(connection.provider, account, acc_data):
                account.balance = await _derive_unpublished_credit_card_balance(
                    session, account
                )
                unpublished_zero_cards[account.id] = account
            if _follows_its_transactions(connection.provider, account, acc_data):
                await follow_transactions_for_unpublished_card(session, account)
                cards_following_rows.append(account)
            else:
                await sync_opening_balance_for_connected_account(session, account)
            processed_tx_accounts = getattr(provider, "processed_transaction_accounts", None)
            if (
                isinstance(processed_tx_accounts, set)
                and account.id not in incomplete_fetch_account_ids
                # A date window doesn't cover what a checkpoint's cursor holds.
                and is_incremental
            ):
                processed_tx_accounts.add(str(account.id))

        await _unlink_same_direction_settled_transfers(session, type_flipped_tx_ids)
        all_reimb_check_ids = list(
            dict.fromkeys([*type_flipped_tx_ids, *reimbursement_check_tx_ids])
        )
        await _unlink_invalid_settled_reimbursements(session, all_reimb_check_ids)
        await _cap_reimbursement_counterparts(session, all_reimb_check_ids)

        # Every run, new rows or not: a purchase an earlier run could not
        # decide (its card or account skipped) is retried once both read.
        await _set_aside_card_mirrors(
            session, connection, new_tx_ids, complete_feed_account_ids
        )

        # Detect transfer pairs among newly synced transactions
        if new_tx_ids:
            await detect_transfer_pairs(session, workspace_id, candidate_ids=new_tx_ids)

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
        # Skip phantom cleanup for any account omitted from this reply (it has
        # no live id set this run) as well as any rate-limited account.
        omitted_filters = []
        if rate_limited_accounts:
            omitted_filters.append(Account.external_id.in_(rate_limited_accounts))
        if incoming_external_ids:
            omitted_filters.append(Account.external_id.is_(None))
            omitted_filters.append(Account.external_id.not_in(incoming_external_ids))
        omitted_query = select(Account.id).where(Account.connection_id == connection.id)
        if omitted_filters:
            omitted_query = omitted_query.where(or_(*omitted_filters))
        throttled_account_ids = set((await session.execute(omitted_query)).scalars())
        touched_account_ids = await _cleanup_phantom_duplicates(
            session, connection.id, live_txn_external_ids,
            promoted_external_ids=promoted_txn_external_ids,
            skip_account_ids=(
                incomplete_fetch_account_ids
                | incremental_account_ids
                | throttled_account_ids
            ),
            protected_transaction_ids=protected_removed_tx_ids,
        )

        # Re-evaluate unpublished zero-balance cards now that card mirrors are
        # ignored, transfer pairs are linked, and phantom duplicates are
        # removed (issue #1254), reconciling each affected account once.
        reconciled_ids: set[uuid.UUID] = set()
        for card in cards_following_rows:
            await follow_transactions_for_unpublished_card(session, card)
            reconciled_ids.add(card.id)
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
            if not incomplete_fetch_account_ids:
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
        await session.commit()
        # After the commit, so the run reads what this sync wrote (ADR 0077).
        if landed_account_ids:
            recurring_detection_service.queue_detection(
                workspace_id, landed_account_ids, "first_sync" if first_sync else "sync"
            )
        await session.refresh(connection)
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
        # The row can vanish if the connection was deleted mid-sync. Fall back
        # to the one we already hold rather than raising: re-raising here would
        # escape as a 500, which is exactly what this handler exists to avoid.
        refreshed = await session.get(BankConnection, connection_id)
        # Report "rate_limited" so the caller (manual sync endpoint, UI) knows
        # no fresh data was pulled and can say so instead of a success toast.
        return refreshed or connection, 0, "rate_limited"
    except WorkspaceSuspendedError:
        # Suspended during the run: nothing it read is kept, and the
        # connection is not marked failed, since nothing is wrong with it.
        await session.rollback()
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


async def unlink_connection(
    session: AsyncSession, connection_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    """End a connection but keep what it synced (not committed).

    Its accounts become manual ones with all their transactions: a synced
    account keeps an opening-balance transaction that makes its transactions
    add up to the provider's balance, so the balance carries over. Its assets
    are archived, as on a disconnect, and the connection and its institutions
    are deleted.
    """
    # The connection before its accounts, the order closing and reopening an
    # account use: the other way round the two would wait for each other.
    connection = await get_connection(session, connection_id, workspace_id, for_update=True)
    if not connection:
        return False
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
    # The connection before its accounts, the order closing and reopening an
    # account use: the other way round the two would wait for each other.
    connection = await get_connection(session, connection_id, workspace_id, for_update=True)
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

    # Archive synced investment assets rather than deleting them: the user
    # may still want to see their historical AssetValue trend, and if they
    # re-connect the same provider later we can un-archive by matching
    # (user_id, source, external_id). The FK's ON DELETE SET NULL will
    # then clear connection_id when the row is removed below.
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
        await session.execute(
            delete(Payee).where(
                Payee.workspace_id == workspace_id,
                Payee.id.in_(affected_payee_ids),
                ~has_transactions,
                ~has_external_mappings,
                ~has_invoices,
                ~has_invoice_schedules,
            )
        )

    if commit:
        await session.commit()
    else:
        await session.flush()
    return True
