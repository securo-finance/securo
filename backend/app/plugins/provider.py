"""A provider plugin's payload, served to the bank sync pipeline as a provider.

`connection_service.sync_connection` reads from a `BankProvider`. For a
plugin, the fetching already happened in the runner: this adapter hands the
pipeline slices of the validated payload, so a plugin's records go through
exactly the code a native provider's do.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

from app.plugins.contract import SYNCED_TEXT, Payload, column_amount
from app.providers.base import (
    AccountData,
    BankProvider,
    BillData,
    ConnectionData,
    HoldingData,
    TransactionData,
)

#: A bank connection whose provider starts with this is synced by a plugin.
PLUGIN_PROVIDER_PREFIX = "plugin:"
#: `BankConnection.settings` key mapping closed incremental account `external_id`
#: -> `{"seq": int, "state": dict}` captured before deltas for that closed account
#: were skipped, so reopening the account replays its missed deltas (ADR 0058).
CLOSED_ACCOUNT_REPLAY_STATES_KEY = "_securo_closed_account_replay_states"
#: Monotonic sequence counter for `CLOSED_ACCOUNT_REPLAY_STATES_KEY` entries.
CLOSED_ACCOUNT_REPLAY_SEQ_KEY = "_securo_closed_account_replay_seq"
#: `BankConnection.settings` key holding the earliest `{"seq": int, "state": dict}`
#: queued by `account_service.reopen_account` for the next plugin sync to restore.
PENDING_REPLAY_STATE_KEY = "_securo_pending_replay_state"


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
        self.incomplete_account_ids: set[str] = {
            account.external_id for account in self._accounts if account.transactions is None
        }
        # Cursor-based incremental feeds: valid deltas whose `last_sync_at`
        # advances, but whose absence of older IDs is not evidence of removal.
        self.incremental_account_ids: set[str] = {
            account.external_id for account in self._accounts if account.incremental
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
            payee=None if payee_source == "none" else sent.get("payee"), notes=sent.get("notes"),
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
        return [account.to_data(self._logos) for account in self._accounts]

    async def get_transactions(
        self,
        credentials: dict,
        account_external_id: str,
        since: Optional[date] = None,
        payee_source: str = "auto",
    ) -> list[TransactionData]:
        # The plugin already chose its window; `since` was passed to it.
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
