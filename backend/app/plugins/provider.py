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
    hash_legacy_plugin_account_fingerprints,
    hash_plugin_account_fingerprint_with_fallbacks,
)

#: A bank connection whose provider starts with this is synced by a plugin.
PLUGIN_PROVIDER_PREFIX = "plugin:"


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
        return transactions

    async def get_bills(self, credentials: dict, account_external_id: str) -> list[BillData]:
        account = self._by_id.get(account_external_id)
        return [b.to_data() for b in account.bills or []] if account else []

    async def get_holdings(self, credentials: dict) -> list[HoldingData]:
        holdings = [holding.to_data() for holding in self._holdings or []]
        if self._scope:
            for holding in holdings:
                holding.external_id = f"{self._scope}:{holding.external_id}"
        return holdings
