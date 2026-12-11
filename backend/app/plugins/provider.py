"""A provider plugin's payload, served to the bank sync pipeline as a provider.

`connection_service.sync_connection` reads from a `BankProvider`. For a
plugin, the fetching already happened in the runner: this adapter hands the
pipeline slices of the validated payload, so a plugin's records go through
exactly the code a native provider's do.
"""
from __future__ import annotations

import copy
from collections.abc import Collection, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from app.plugins.contract import SYNCED_TEXT, Payload, column_amount
from app.providers.base import (
    AccountData,
    BankProvider,
    BillData,
    ConnectionData,
    HoldingData,
    TransactionData,
    hash_legacy_plugin_account_fingerprints,
    hash_plugin_account_fingerprint_with_fallbacks,
)

#: A bank connection whose provider starts with this is synced by a plugin.
PLUGIN_PROVIDER_PREFIX = "plugin:"
#: `BankConnection.settings` key mapping closed incremental account local ID
#: (`str(account.id)`, or legacy `external_id`) -> `{"seq": int, "state": dict}`
#: captured before deltas for that closed account were skipped, so reopening the
#: account replays its missed deltas even if the provider rebinds its external_id (ADR 0080).
CLOSED_ACCOUNT_REPLAY_STATES_KEY = "_securo_closed_account_replay_states"
#: Monotonic sequence counter for `CLOSED_ACCOUNT_REPLAY_STATES_KEY` entries.
CLOSED_ACCOUNT_REPLAY_SEQ_KEY = "_securo_closed_account_replay_seq"
#: `BankConnection.settings` key holding the earliest `{"seq": int, "state": dict}`
#: queued by `account_service.reopen_account` for the next plugin sync to restore.
PENDING_REPLAY_STATE_KEY = "_securo_pending_replay_state"


def _normalize_pending_account_states(
    pending: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    raw_accounts = pending.get("accounts")
    accounts = (
        list(dict.fromkeys(str(a) for a in raw_accounts if isinstance(a, str) and a))
        if isinstance(raw_accounts, list)
        else []
    )
    fallback_seq = int(pending.get("seq", 0))
    raw_fallback_state = pending.get("state")
    fallback_state: dict[str, Any] = (
        dict(raw_fallback_state) if isinstance(raw_fallback_state, dict) else {}
    )
    raw_map = pending.get("account_states")
    account_states: dict[str, dict[str, Any]] = {}
    if isinstance(raw_map, dict):
        for ext_id in accounts:
            entry = raw_map.get(ext_id)
            if isinstance(entry, dict) and isinstance(entry.get("state"), dict):
                account_states[ext_id] = {
                    "seq": int(entry.get("seq", fallback_seq)),
                    "state": copy.deepcopy(dict(entry["state"])),
                }
    for ext_id in accounts:
        if ext_id not in account_states:
            account_states[ext_id] = {
                "seq": fallback_seq,
                "state": copy.deepcopy(fallback_state),
            }
    return accounts, account_states


def _build_pending_replay_entry(
    accounts: list[str],
    account_states: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    earliest = min(
        (account_states[ext_id] for ext_id in accounts),
        key=lambda entry: int(entry["seq"]),
    )
    return {
        "seq": int(earliest["seq"]),
        "state": copy.deepcopy(dict(earliest["state"])),
        "accounts": list(accounts),
        "account_states": {
            ext_id: {
                "seq": int(account_states[ext_id]["seq"]),
                "state": copy.deepcopy(dict(account_states[ext_id]["state"])),
            }
            for ext_id in accounts
        },
    }


def queue_pending_replay_state(
    settings: dict[str, Any],
    *,
    seq: int,
    checkpoint_state: dict[str, Any],
    account_external_ids: Sequence[str],
) -> None:
    """Merge a pending replay checkpoint into `settings[PENDING_REPLAY_STATE_KEY]`,
    retaining each account's earliest `(seq, state)` and setting the top-level
    `(seq, state)` to the earliest among all pending accounts."""
    clean_ids = list(dict.fromkeys(str(a) for a in account_external_ids if isinstance(a, str) and a))
    if not clean_ids:
        return
    existing_pending = settings.get(PENDING_REPLAY_STATE_KEY)
    existing_accounts: list[str] = []
    account_states: dict[str, dict[str, Any]] = {}
    if isinstance(existing_pending, dict) and isinstance(existing_pending.get("state"), dict):
        existing_accounts, account_states = _normalize_pending_account_states(existing_pending)
    merged_accounts = list(dict.fromkeys([*existing_accounts, *clean_ids]))
    for ext_id in clean_ids:
        current = account_states.get(ext_id)
        if current is None or seq < int(current["seq"]):
            account_states[ext_id] = {
                "seq": seq,
                "state": copy.deepcopy(dict(checkpoint_state)),
            }
    settings[PENDING_REPLAY_STATE_KEY] = _build_pending_replay_entry(
        merged_accounts, account_states
    )


def defer_pending_replay_accounts(
    settings: dict[str, Any],
    account_external_ids: Sequence[str],
    *,
    canonical_key: str | None = None,
) -> bool:
    """Move closed accounts out of `PENDING_REPLAY_STATE_KEY` back into
    `CLOSED_ACCOUNT_REPLAY_STATES_KEY`, keeping each account's earliest
    checkpoint so open accounts do not keep rewinding while it stays closed.

    When ``canonical_key`` is given (the local account UUID string), any
    matched entry (including a legacy provider ``external_id`` key) is stored
    under ``canonical_key`` so a later provider ID rebind preserves it."""
    targets = {str(a) for a in account_external_ids if isinstance(a, str) and a}
    if not targets:
        return False
    pending = settings.get(PENDING_REPLAY_STATE_KEY)
    if not isinstance(pending, dict) or not isinstance(pending.get("state"), dict):
        return False
    pending_accounts, account_states = _normalize_pending_account_states(pending)
    moving = [ext_id for ext_id in pending_accounts if ext_id in targets]
    if not moving:
        return False
    closed_states = (
        copy.deepcopy(dict(settings[CLOSED_ACCOUNT_REPLAY_STATES_KEY]))
        if isinstance(settings.get(CLOSED_ACCOUNT_REPLAY_STATES_KEY), dict)
        else {}
    )
    for ext_id in moving:
        dest_key = canonical_key or ext_id
        moved_entry = account_states[ext_id]
        existing_closed = closed_states.get(dest_key)
        if (
            not isinstance(existing_closed, dict)
            or not isinstance(existing_closed.get("state"), dict)
            or int(moved_entry["seq"]) < int(existing_closed.get("seq", 0))
        ):
            closed_states[dest_key] = {
                "seq": int(moved_entry["seq"]),
                "state": copy.deepcopy(dict(moved_entry["state"])),
            }
        if canonical_key and ext_id != canonical_key:
            closed_states.pop(ext_id, None)
    settings[CLOSED_ACCOUNT_REPLAY_STATES_KEY] = closed_states
    remaining = [ext_id for ext_id in pending_accounts if ext_id not in targets]
    if remaining:
        settings[PENDING_REPLAY_STATE_KEY] = _build_pending_replay_entry(
            remaining, account_states
        )
    else:
        settings.pop(PENDING_REPLAY_STATE_KEY, None)
    return True


def complete_pending_replay_accounts(
    settings: dict[str, Any],
    processed_account_ids: Collection[str],
) -> None:
    """Drop accounts whose transaction feed just finished replaying from
    `PENDING_REPLAY_STATE_KEY` (updating top-level seq/state if others remain)."""
    pending = settings.get(PENDING_REPLAY_STATE_KEY)
    if not isinstance(pending, dict) or not isinstance(pending.get("state"), dict):
        return
    pending_accounts, account_states = _normalize_pending_account_states(pending)
    if not pending_accounts:
        if processed_account_ids:
            settings.pop(PENDING_REPLAY_STATE_KEY, None)
        return
    remaining = [ext_id for ext_id in pending_accounts if ext_id not in processed_account_ids]
    if remaining:
        settings[PENDING_REPLAY_STATE_KEY] = _build_pending_replay_entry(
            remaining, account_states
        )
    else:
        settings.pop(PENDING_REPLAY_STATE_KEY, None)


def provider_name(plugin_id: str) -> str:
    return f"{PLUGIN_PROVIDER_PREFIX}{plugin_id}"


def is_plugin_provider(name: str | None) -> bool:
    return bool(name) and str(name).startswith(PLUGIN_PROVIDER_PREFIX)


class PluginPayloadProvider(BankProvider):
    """Serves one payload. Credentials stay sealed with the plugin connection."""

    def __init__(
        self,
        name: str,
        payload: Payload,
        logos: dict[str, str] | None = None,
        scope: str | None = None,
        complete_feed: bool = False,
        requested_since: Optional[date] = None,
    ) -> None:
        self._name = name
        # Holdings are matched by (source, external_id) across the workspace,
        # and every connection of a plugin shares its source: prefixing the
        # connection keeps two connections that report the same position apart.
        self._scope = scope
        # The plugin's logos, by key, as the address Securo serves each at.
        self._logos = logos or {}
        self._accounts = payload.accounts or []
        self._by_id = {account.external_id: account for account in self._accounts}
        self._holdings = payload.holdings
        # Holdings that weren't fetched this run are left alone by the pipeline.
        self.holdings_fetched = payload.holdings is not None
        # Accounts whose transactions weren't fetched this run: the pipeline
        # treats them as a partial feed (no phantom cleanup, `last_sync_at`
        # stays), as for a native fetch cut short.
        # The manifest's `complete_feed`: the pipeline may expire a pending row
        # the payload no longer carries, as it does for Enable Banking.
        self.complete_feed = complete_feed
        self._requested_since = requested_since
        self.under_covered_account_ids: set[str] = set()
        self.incomplete_account_ids: set[str] = {
            account.external_id for account in self._accounts if account.transactions is None
        }
        # Cursor-based incremental feeds: valid deltas whose `last_sync_at`
        # advances, but whose absence of older IDs is not evidence of removal.
        self.incremental_account_ids: set[str] = {
            account.external_id for account in self._accounts if account.incremental
        }
        # Accounts whose holdings were omitted from an otherwise authoritative
        # `holdings` snapshot (e.g. a cross-currency position). The pipeline
        # keeps their stored assets unarchived and counts those stored assets
        # when resolving `auto_invested_balance` deductions.
        self.incomplete_holdings_account_ids: set[str] = {
            account.external_id for account in self._accounts if account.holdings_incomplete
        }
        # Populated by `connection_service.sync_connection` when an incremental
        # payload carried deltas for a closed account that sync intentionally left
        # untouched, so the plugin wrapper can retain a replay checkpoint.
        self.skipped_closed_incremental_accounts: set[str] = set()
        # Populated by `connection_service.sync_connection` for every open account
        # whose transaction feed was actually processed during this sync (not closed,
        # not missing/incomplete), so pending replays only clear once replayed.
        self.processed_transaction_accounts: set[str] = set()

    def has_incremental_changes(self, account_external_id: str) -> bool:
        """Whether the payload carries incremental additions/modifications/removals for this account."""
        account = self._by_id.get(account_external_id)
        if account is None or not account.incremental:
            return False
        return bool(account.transactions) or bool(account.removed_transaction_ids)

    @property
    def name(self) -> str:
        return self._name

    def parse_raw_transaction(self, raw: dict, payee_source: str = "auto") -> Optional[TransactionData]:
        """What the plugin last sent for a row, from the snapshot `Transaction.to_data` keeps in its `raw_data`."""
        sent = raw.get(SYNCED_TEXT) if isinstance(raw, dict) else None
        if not isinstance(sent, dict):
            return None
        try:
            # A snapshot from before the rounding keeps up to eight decimals; the row's column has two.
            amount = column_amount(Decimal(str(sent["amount"])))
        except (KeyError, ArithmeticError, ValueError):
            return None
        return TransactionData(
            external_id="", description="", amount=amount, date=date.min, type=str(sent.get("type") or ""),
            payee=sent.get("payee"), notes=sent.get("notes"),
        )

    async def get_oauth_url(self, redirect_uri: str, state: str, flow_params: Optional[dict] = None) -> str:
        raise NotImplementedError("a plugin connection signs in through its plugin")

    async def handle_oauth_callback(self, code: str) -> ConnectionData:
        raise NotImplementedError("a plugin connection signs in through its plugin")

    async def refresh_credentials(self, credentials: dict) -> dict:
        return credentials

    async def get_institution_logo(self, credentials: dict) -> Optional[str]:
        # The connection shows the institution its accounts name, as native ones do.
        logos = (account.to_data(self._logos).institution_logo_url for account in self._accounts)
        return next((logo for logo in logos if logo), None)

    async def get_accounts(self, credentials: dict) -> list[AccountData]:
        accounts = [account.to_data(self._logos) for account in self._accounts]
        for account in accounts:
            if account.account_fingerprint:
                raw_fp = account.account_fingerprint
                primary_fp, fallback_fps = hash_plugin_account_fingerprint_with_fallbacks(
                    self._name,
                    raw_fp,
                    institution=account.institution_external_id,
                )
                account.account_fingerprint = primary_fp
                account.fallback_account_fingerprints = fallback_fps
                account.legacy_plugin_fingerprints = (
                    hash_legacy_plugin_account_fingerprints(self._name, raw_fp)
                    if primary_fp is not None
                    else ()
                )
        return accounts

    async def get_transactions(
        self,
        credentials: dict,
        account_external_id: str,
        since: Optional[date] = None,
        payee_source: str = "auto",
    ) -> list[TransactionData]:
        # The plugin already chose its window; if the pipeline requires a wider
        # history window (e.g. a newly promoted takeover asking for `since=None`
        # while the plugin was invoked with an incremental `requested_since`),
        # mark the account under-covered so the pipeline does not checkpoint it.
        if self._requested_since is not None and (
            since is None or self._requested_since > since
        ):
            self.under_covered_account_ids.add(account_external_id)
        account = self._by_id.get(account_external_id)
        if account is None or account.transactions is None:
            return []
        transactions = [t.to_data() for t in account.transactions]
        if payee_source == "none":
            for transaction in transactions:
                transaction.payee = None
                if isinstance(transaction.raw_data, dict):
                    sent = transaction.raw_data.get(SYNCED_TEXT)
                    if isinstance(sent, dict):
                        transaction.raw_data = {
                            **transaction.raw_data,
                            SYNCED_TEXT: {**sent, "payee": None},
                        }
        return transactions

    async def get_bills(self, credentials: dict, account_external_id: str) -> list[BillData]:
        account = self._by_id.get(account_external_id)
        return [b.to_data() for b in account.bills or []] if account else []

    async def get_removed_transaction_ids(
        self, credentials: dict, account_external_id: str
    ) -> list[str]:
        account = self._by_id.get(account_external_id)
        return list(account.removed_transaction_ids or []) if account else []

    async def get_holdings(self, credentials: dict) -> list[HoldingData]:
        holdings = [holding.to_data() for holding in self._holdings or []]
        if self._scope:
            for holding in holdings:
                holding.external_id = f"{self._scope}:{holding.external_id}"
        return holdings
