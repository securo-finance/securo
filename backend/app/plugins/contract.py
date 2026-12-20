"""What a provider plugin's `sync` returns: records for the bank sync pipeline.

An integration that declares `provides` returns `data` next to `state`:

    {"state": {...}, "data": {"contract": 1, "accounts": [...], "holdings": [...]}}

The models below mirror the provider dataclasses in `app.providers.base`
field for field, so a payload becomes exactly what a native provider would
hand `connection_service.sync_connection`. Everything is checked before
anything is written: an invalid payload is a failed sync, and nothing of it
is kept.

`null` and `[]` differ. A list that is `null` wasn't fetched this run, and
what Securo already has is left alone; `[]` was fetched and is empty, which
lets the pipeline archive holdings that are gone. `data: null` means nothing
was fetched at all (a report still being generated): the plugin's `state` is
kept and the pipeline doesn't run.
"""
from __future__ import annotations

from datetime import date as _date
from decimal import ROUND_HALF_UP, Decimal
from collections.abc import Collection
from urllib.parse import urlsplit
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator

from app.plugins.manifest import KEY_PATTERN
from app.providers.base import (
    AccountData,
    BillData,
    BillPaymentData,
    HoldingData,
    HoldingTradeData,
    ReservedBalanceData,
    TransactionData,
)

CONTRACT_VERSION = 1
MAX_ACCOUNTS = 500
MAX_TRANSACTIONS = 20_000
MAX_REMOVED_TRANSACTIONS = 20_000
MAX_BILLS = 2_000
MAX_RESERVED_BALANCES = 2_000
MAX_HOLDINGS = 5_000
MAX_TRADES = 20_000

#: What the author has to know past the cap for a kind whose reported list
#: replaces what is stored: paying the excess over two syncs would lose it.
_OVER_CAP_NOTES = {
    "reserved_balances": (
        ". A reported list is the account's whole set, so it can't be split across syncs;"
        " reserves left out of it are deleted"
    ),
    "holdings": (
        ". A reported list is the whole set, so it can't be split across syncs;"
        " holdings left out of it are archived"
    ),
}

AccountType = Literal["checking", "savings", "credit_card", "loan", "investment", "wallet"]
LoanKind = Literal["mortgage", "auto", "personal", "student", "other"]
LoanRatePeriod = Literal["monthly", "yearly_effective", "yearly_nominal"]
LoanAmortization = Literal["price", "sac"]
#: The asset types a holding may name; they pick its icon on the Assets page.
HoldingType = Literal["stock", "etf", "fund", "crypto", "investment"]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


def _no_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("must be an integer, not a boolean")
    return value


ExternalId = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_non_blank)]
ContractInt = Annotated[int, BeforeValidator(_no_bool)]


def _no_float(value: Any) -> Any:
    # Floats lose cents on the way; amounts travel as strings (or integers).
    if isinstance(value, bool):
        raise ValueError("send amounts as strings, not booleans")
    if isinstance(value, float):
        raise ValueError("send amounts as strings, not floats")
    return value


# A decimal that fits the column it lands in: so many digits before the point,
# 8 after at most. The columns keep fewer decimals (2 for money, 6 for units
# and prices) and round the rest; a number too large for its column is
# refused here, before anything is written, instead of failing the write.

def _fits(whole: int, places: int):
    """Refuse a number that, rounded to the column's decimals as the database does, no longer fits."""

    def check(value: Decimal) -> Decimal:
        rounded = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        if abs(rounded) >= Decimal(10) ** whole:
            raise ValueError(f"too large: at most {whole} digits before the decimal point")
        return value

    return AfterValidator(check)


#: Money: Numeric(15, 2) columns (balances, transactions, bills, cost basis, fees).
Money = Annotated[
    Decimal,
    BeforeValidator(_no_float),
    Field(allow_inf_nan=False, max_digits=13 + 8, decimal_places=8),
    _fits(13, 2),
]
def _positive_cents(value: Decimal) -> Decimal:
    if column_amount(value) <= 0:
        raise ValueError("must be at least 0.01 after rounding")
    return value


PositiveMoney = Annotated[Money, Field(ge=0)]
PositiveStrictMoney = Annotated[Money, Field(gt=0), AfterValidator(_positive_cents)]
#: Loan interest rate percentage: Numeric(9, 6), 0..100.
LoanRate = Annotated[
    Decimal,
    BeforeValidator(_no_float),
    Field(allow_inf_nan=False, ge=0, le=100, max_digits=9, decimal_places=6),
    _fits(3, 6),
]
#: Holding values: the Numeric(19, 6) column `asset_values.amount`.
HoldingValue = Annotated[
    Decimal,
    BeforeValidator(_no_float),
    Field(allow_inf_nan=False, max_digits=13 + 8, decimal_places=8),
    _fits(13, 6),
]
#: Units held: the Numeric(17, 8) column `assets.units`.
HeldUnits = Annotated[
    Decimal,
    BeforeValidator(_no_float),
    Field(allow_inf_nan=False, max_digits=9 + 8, decimal_places=8),
    _fits(9, 8),
]
#: Units traded: the Numeric(20, 8) column `asset_transactions.quantity`.
TradeUnits = Annotated[
    Decimal,
    BeforeValidator(_no_float),
    Field(allow_inf_nan=False, max_digits=12 + 8, decimal_places=8, gt=0),
    _fits(12, 8),
]
#: Prices per unit: at least Numeric(18, 6) columns.
TradeNumber = Annotated[
    Decimal,
    BeforeValidator(_no_float),
    Field(allow_inf_nan=False, max_digits=12 + 8, decimal_places=8, ge=0),
    _fits(12, 6),
]


class PayloadError(ValueError):
    """The plugin returned data Securo can't take. The message names the problem, never the values."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


#: The key of a plugin row's `raw_data` that keeps what the plugin last sent (see `Transaction.to_data`). Its
#: `notes` are the exception: on a row whose notes someone took over, they stay the plugin's text from before (see
#: `_refresh_synced_notes` in the connection service).
SYNCED_TEXT = "securo_synced"
#: Prefix of `raw_data` keys Securo reserves for its own sync bookkeeping
#: (`securo_synced`, `securo_sync_payee`, `securo_user_edited`, ...); a plugin's
#: `raw_data` may not set them.
_SECURO_RAW_DATA_PREFIX = "securo_"


def _blank_is_none(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip() or None
    return value


def column_amount(value: Decimal) -> Decimal:
    """`value` as the row's `Numeric(15, 2)` column keeps it.

    The contract takes up to eight decimals and the column rounds the rest, so the snapshot rounds the same way: an
    unrounded amount there never matches the stored one, and the refresh reading it back would take the amount for
    the user's.
    """
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def synced_text(txn: Transaction) -> dict[str, Any]:
    return {"amount": str(column_amount(txn.amount)), "type": txn.type, "payee": txn.payee, "notes": txn.notes}


class Transaction(_Model):
    external_id: ExternalId
    description: str = Field(min_length=1, max_length=500)
    amount: PositiveMoney
    """Always positive: `type` says which way the money went."""
    date: _date
    type: Literal["debit", "credit"]
    currency: Currency | None = None
    amount_in_account_currency: PositiveMoney | None = None
    provider_category: str | None = Field(default=None, max_length=100)
    status: Literal["posted", "pending"] = "posted"
    payee: Annotated[str | None, BeforeValidator(_blank_is_none)] = Field(default=None, max_length=200)
    """A payee of only spaces is none: Securo can't name a payee entity after it."""
    notes: str | None = Field(default=None, max_length=1000)
    """Text the list doesn't show but search and rules read: the bank's full purpose, a reference, an order number."""
    raw_data: dict[str, Any] | None = None
    installment_number: ContractInt | None = Field(default=None, ge=1)
    total_installments: ContractInt | None = Field(default=None, ge=1)
    installment_total_amount: PositiveMoney | None = None
    installment_purchase_date: _date | None = None
    bill_external_id: ExternalId | None = None
    card_masked_number: Annotated[str | None, BeforeValidator(_blank_is_none)] = Field(
        default=None, pattern=r"^[0-9A-Za-z]{4}$"
    )
    """The last four characters of the card used for this charge, never the full number. One credit-card account
    can have several cards (additional, virtual), so the ending belongs to the transaction; on a credit-card account
    Securo also links the card to it."""
    replaces_external_id: ExternalId | None = None
    """The `external_id` of an earlier pending transaction that this posted transaction settles (ADR 0080)."""
    card_credit_kind: Literal["refund", "payment"] | None = None
    """What the bank says a credit on a credit-card account is: a refund reduces the bill, a payment settles it. Leave
    it out when the bank doesn't say; never guess it from the description."""

    @model_validator(mode="after")
    def _valid_replacement(self) -> Transaction:
        if self.replaces_external_id is not None:
            if self.status != "posted":
                raise ValueError("replaces_external_id is only allowed on posted transactions")
            if self.replaces_external_id == self.external_id:
                raise ValueError("replaces_external_id cannot equal external_id")
        return self

    def to_data(self) -> TransactionData:
        fields = self.model_dump(exclude={"provider_category"})
        # What the plugin sent, kept with the row: the next sync tells from it whether the row's payee and notes are
        # still the plugin's (a correction then replaces them) or someone's edit (which stays). Drop any `securo_*`
        # keys the plugin sent so it cannot set keys Securo keeps for its own sync bookkeeping.
        raw = {
            k: v
            for k, v in (self.raw_data or {}).items()
            if not k.startswith(_SECURO_RAW_DATA_PREFIX)
        }
        fields["raw_data"] = {**raw, SYNCED_TEXT: synced_text(self)}
        return TransactionData(**fields, pluggy_category=self.provider_category)


#: Keys of a bill's `raw_data` the pipeline reads for a native provider (it
#: writes transactions from them). `raw_data` is kept for reference only, so
#: a plugin's records come from the contract's own fields and nowhere else.
_NATIVE_BILL_KEYS = frozenset({"financeCharges"})


class BillPayment(_Model):
    """A confirmed payment the bank lists on a bill."""

    external_id: ExternalId | None = None
    date: _date
    amount: PositiveMoney
    currency: Currency


class Bill(_Model):
    external_id: ExternalId
    due_date: _date
    total_amount: Money
    currency: Currency
    minimum_payment: PositiveMoney | None = None
    payments: list[BillPayment] | None = None
    """`None` when the bank doesn't list payments, which keeps what Securo stored; `[]` says there are none."""
    raw_data: dict[str, Any] | None = None

    def to_data(self) -> BillData:
        data = BillData(**self.model_dump(exclude={"payments"}))
        if self.payments is not None:
            data.payments = [BillPaymentData(**payment.model_dump()) for payment in self.payments]
        if data.raw_data and _NATIVE_BILL_KEYS & data.raw_data.keys():
            data.raw_data = {k: v for k, v in data.raw_data.items() if k not in _NATIVE_BILL_KEYS}
        return data


class ReservedBalance(_Model):
    """Funds an institution holds reserved inside an account (ADR 0022).

    Cofrinhos, "saldo reservado", judicial holds. Shown beside the account's
    balance and never added to it: the provider doesn't guarantee whether the
    balance already includes them. One record per currency; `(external_id,
    currency)` is the identity the sync upserts on.
    """

    external_id: ExternalId
    name: str | None = Field(default=None, max_length=255)
    currency: Currency
    amount: PositiveMoney

    def to_data(self) -> ReservedBalanceData:
        return ReservedBalanceData(**self.model_dump())


class Account(_Model):
    external_id: ExternalId
    name: str = Field(min_length=1, max_length=255)
    type: AccountType
    balance: Money
    currency: Currency
    credit_limit: PositiveMoney | None = None
    statement_close_day: ContractInt | None = Field(default=None, ge=1, le=31)
    payment_due_day: ContractInt | None = Field(default=None, ge=1, le=31)
    minimum_payment: PositiveMoney | None = None
    card_brand: str | None = Field(default=None, max_length=50)
    card_level: str | None = Field(default=None, max_length=50)
    masked_number: Annotated[str | None, BeforeValidator(_blank_is_none)] = Field(
        default=None, max_length=4
    )
    """The last four characters only, never the full number."""
    shared_balance_group: str | None = Field(default=None, max_length=100)
    stable_external_id: ExternalId | None = None
    account_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    institution_external_id: ExternalId | None = None
    institution_name: str | None = Field(default=None, max_length=255)
    institution_logo: str | None = Field(default=None, pattern=KEY_PATTERN)
    """A key of the manifest's `logos`: Securo serves the file from the plugin's package."""
    institution_logo_url: str | None = Field(default=None, max_length=500, pattern=r"^https://[^\s]+$")
    """Or an image on a host the manifest declares in `network`, for a plugin that reaches many institutions."""
    auto_invested_balance: PositiveMoney = Decimal(0)
    reserved_balances: list[ReservedBalance] | None = None
    """Unreported reserves are `None`, which keeps what Securo stored; `[]` says there are none (ADR 0022)."""
    available_credit: PositiveMoney | None = None
    """Free credit on a card when the provider reports it instead of debt (ADR 0006)."""
    loan_kind: LoanKind | None = None
    loan_original_amount: PositiveStrictMoney | None = None
    loan_interest_rate: LoanRate | None = None
    loan_rate_period: LoanRatePeriod | None = None
    loan_term_months: ContractInt | None = Field(default=None, ge=1, le=600)
    loan_first_payment_date: _date | None = None
    loan_amortization: LoanAmortization | None = None
    incremental: bool = False
    """Whether `transactions` is an incremental delta (cursor-based feed) rather than a date-window snapshot."""
    holdings_incomplete: bool = False
    """Whether this account's holdings were omitted from an otherwise authoritative `holdings` snapshot (ADR 0080)."""
    balance_published: bool | None = None
    """Whether the provider published a balance; `False` keeps an existing account's stored balance, and a credit card follows its rows."""
    transactions: list[Transaction] | None = None
    removed_transaction_ids: list[ExternalId] | None = None
    """External IDs of transactions explicitly removed by the provider since the last cursor (ADR 0080)."""
    bills: list[Bill] | None = None

    @model_validator(mode="after")
    def _unique(self) -> Account:
        _check_unique("transactions", self.transactions)
        _check_unique("bills", self.bills)
        _check_unique("reserved_balances", self.reserved_balances, ("external_id", "currency"))
        if self.incremental and self.transactions is None:
            raise ValueError("incremental requires transactions to be a list")
        if self.transactions:
            replacements = [
                t.replaces_external_id
                for t in self.transactions
                if t.replaces_external_id is not None
            ]
            if len(replacements) != len(set(replacements)):
                raise ValueError("transactions: replaces_external_id must be unique")
            posted_ids = {t.external_id for t in self.transactions if t.status == "posted"}
            if posted_ids & set(replacements):
                raise ValueError(
                    "transactions: replaces_external_id cannot reference a posted transaction"
                )
        if self.removed_transaction_ids is not None:
            if self.transactions is None:
                raise ValueError("removed_transaction_ids requires transactions to be a list")
            if self.removed_transaction_ids and not self.transactions and not self.incremental:
                # Read as an empty window, it would let `complete_feed` expire every hold.
                raise ValueError("removed_transaction_ids without transactions requires incremental")
            if len(self.removed_transaction_ids) != len(set(self.removed_transaction_ids)):
                raise ValueError("removed_transaction_ids: values must be unique")
            tx_ids = {t.external_id for t in self.transactions}
            if tx_ids & set(self.removed_transaction_ids):
                raise ValueError("removed_transaction_ids cannot overlap with transactions external_id")
        return self

    def to_data(self, logos: dict[str, str] | None = None) -> AccountData:
        """The provider dataclass; `logos` maps the manifest's logo keys to where Securo serves them."""
        data = AccountData(
            **self.model_dump(
                exclude={
                    "transactions",
                    "bills",
                    "reserved_balances",
                    "institution_logo",
                    "incremental",
                    "holdings_incomplete",
                    "removed_transaction_ids",
                }
            )
        )
        if self.institution_logo:
            data.institution_logo_url = (logos or {}).get(self.institution_logo)
        if self.reserved_balances is not None:
            data.reserved_balances = [item.to_data() for item in self.reserved_balances]
        return data


class Trade(_Model):
    """One buy or sell of a holding. `quantity` is positive; `kind` gives the direction."""

    external_id: ExternalId
    kind: Literal["buy", "sell"]
    date: _date
    quantity: TradeUnits
    price: TradeNumber
    """Per unit, in the asset's currency."""
    fee: PositiveMoney = Decimal(0)

    def to_data(self) -> HoldingTradeData:
        return HoldingTradeData(**self.model_dump())


class Holding(_Model):
    external_id: ExternalId
    name: str = Field(min_length=1, max_length=255)
    type: HoldingType | None = None
    currency: Currency
    current_value: HoldingValue
    quantity: HeldUnits | None = None
    unit_price: TradeNumber | None = None
    purchase_price: PositiveMoney | None = None
    purchase_date: _date | None = None
    isin: str | None = Field(default=None, pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    ticker: str | None = Field(default=None, max_length=32)
    maturity_date: _date | None = None
    is_withdrawn: bool = False
    metadata: dict[str, Any] | None = None
    account_external_id: ExternalId | None = None
    account_name: str | None = Field(default=None, max_length=255)
    trades: list[Trade] | None = None

    @model_validator(mode="after")
    def _unique(self) -> Holding:
        _check_unique("trades", self.trades)
        return self

    def to_data(self) -> HoldingData:
        trades = [trade.to_data() for trade in self.trades] if self.trades is not None else None
        return HoldingData(**self.model_dump(exclude={"trades", "type"}), trades=trades, asset_type=self.type)


class Payload(_Model):
    contract: ContractInt
    accounts: list[Account] | None = None
    holdings: list[Holding] | None = None

    @model_validator(mode="after")
    def _checked(self) -> Payload:
        if self.contract != CONTRACT_VERSION:
            raise ValueError(f"contract {self.contract} isn't supported; this Securo takes contract {CONTRACT_VERSION}")
        accounts = self.accounts or []
        holdings = self.holdings or []
        _check_unique("accounts", accounts)
        _check_unique("holdings", holdings)
        incomplete_holding_accounts = {
            a.external_id for a in accounts if a.holdings_incomplete
        }
        if incomplete_holding_accounts and holdings:
            overlap = {
                h.account_external_id
                for h in holdings
                if h.account_external_id in incomplete_holding_accounts
            }
            if overlap:
                raise ValueError(
                    "holdings cannot include entries for accounts marked holdings_incomplete"
                )
        counts = {
            "accounts": (len(accounts), MAX_ACCOUNTS),
            "transactions": (sum(len(a.transactions or []) for a in accounts), MAX_TRANSACTIONS),
            "removed_transactions": (
                sum(len(a.removed_transaction_ids or []) for a in accounts),
                MAX_REMOVED_TRANSACTIONS,
            ),
            "bills": (sum(len(a.bills or []) for a in accounts), MAX_BILLS),
            "reserved_balances": (
                sum(len(a.reserved_balances or []) for a in accounts),
                MAX_RESERVED_BALANCES,
            ),
            "holdings": (len(holdings), MAX_HOLDINGS),
            "trades": (sum(len(h.trades or []) for h in holdings), MAX_TRADES),
        }
        for kind, (count, cap) in counts.items():
            if count > cap:
                raise ValueError(
                    f"{count} {kind} in one reply; the most is {cap}, and a reply over that is"
                    f" refused whole{_OVER_CAP_NOTES.get(kind, '')}"
                )
        return self

    def kinds(self) -> set[str]:
        """The kinds of record this payload carries (fetched, even if empty)."""
        found: set[str] = set()
        if self.accounts is not None:
            found.add("accounts")
            for account in self.accounts:
                if account.transactions is not None or account.removed_transaction_ids is not None:
                    found.add("transactions")
                if account.bills is not None:
                    found.add("bills")
                if account.holdings_incomplete:
                    found.add("holdings")
        if self.holdings is not None:
            found.add("holdings")
            if any(h.trades is not None for h in self.holdings):
                found.add("trades")
        return found


def _check_unique(kind: str, records: list | None, keys: tuple[str, ...] = ("external_id",)) -> None:
    seen = [tuple(getattr(record, key) for key in keys) for record in records or []]
    if len(seen) != len(set(seen)):
        raise ValueError(f"{kind}: {' and '.join(keys)} must be unique")


def parse_payload(
    data: Any, provides: list[str], logos: Collection[str] = (), hosts: Collection[str] = ()
) -> Payload | None:
    """The validated payload, or None when the plugin fetched nothing this run.

    Raises `PayloadError` when the data is malformed, too large, carries a
    kind of record the integration doesn't declare in `provides`, names a
    logo that isn't among `logos` (the keys of the manifest's), or points at
    a logo on a host outside `hosts` (the manifest's `network`): showing a
    logo makes every viewer's browser fetch it, so only declared hosts do.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        raise PayloadError("data must be an object")
    try:
        payload = Payload.model_validate(data)
    except ValidationError as exc:
        raise PayloadError(_describe(exc)) from None
    undeclared = payload.kinds() - set(provides)
    if undeclared:
        raise PayloadError(f"data has {', '.join(sorted(undeclared))}, which the integration doesn't provide")
    for index, account in enumerate(payload.accounts or []):
        if account.institution_logo is not None and account.institution_logo_url is not None:
            raise PayloadError(f"accounts.{index}: name a logo by institution_logo or institution_logo_url, not both")
        if account.institution_logo is not None and account.institution_logo not in logos:
            raise PayloadError(f"accounts.{index}.institution_logo: the manifest's logos have no such key")
        if account.institution_logo_url is not None and not _on_declared_host(account.institution_logo_url, hosts):
            raise PayloadError(f"accounts.{index}.institution_logo_url: its host isn't declared in the manifest's network")
    return payload


def _on_declared_host(url: str, hosts: Collection[str]) -> bool:
    """Whether an https URL points at one of the manifest's `network` hosts (`host` or `host:port`)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return False
    host = parts.hostname.lower()
    candidates = {host, f"{host}:443"} if port in (None, 443) else {f"{host}:{port}"}
    return not candidates.isdisjoint(hosts)


def _describe(exc: ValidationError) -> str:
    """Where each problem is and what it is, without the values the plugin sent."""
    problems = []
    for error in exc.errors(include_input=False, include_url=False)[:5]:
        where = ".".join(str(part) for part in error["loc"]) or "data"
        problems.append(f"{where}: {error['msg']}")
    more = exc.error_count() - len(problems)
    if more > 0:
        problems.append(f"and {more} more")
    return "invalid data from the plugin: " + "; ".join(problems)
