import uuid
from datetime import date as _date, datetime
from decimal import Decimal
from typing import Literal, NamedTuple, Optional, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from app.core.currency import clean_currency_input, parse_supported_currency
from app.core.money import MAX_MONEY_AMOUNT, bounded_asset_value
from app.schemas.ordering import ListPosition, OrderedIds


def _bounded_asset_amount(value: Optional[Decimal], field: str) -> Optional[Decimal]:
    """A price or opening value as its column holds it, or a readable 422.

    Valuations are Numeric(19, 6) and prices Numeric(15, 2): thirteen integer
    digits either way. Past that the database refused the row at flush and the
    route answered 500 (issue #641)."""
    if value is None:
        return None
    if not value.is_finite():
        raise ValueError(f"{field} must be a finite number")
    if abs(value) > MAX_MONEY_AMOUNT:
        raise ValueError(f"{field} must be at most {MAX_MONEY_AMOUNT}")
    return value


#: How an asset's current value is kept: recorded by hand, projected by a
#: growth rule, or read from the market through its ticker. The jobs, the
#: import and the screens know only these three, so anything else is refused
#: when it arrives instead of being stored and never priced.
AssetValuationMethod = Literal["manual", "growth_rule", "market_price"]


class AssetCreate(BaseModel):
    name: str
    display_name: Optional[str] = Field(None, max_length=255)
    type: str
    currency: str = "USD"
    units: Optional[Decimal] = None
    valuation_method: AssetValuationMethod = "manual"
    purchase_date: Optional[_date] = None
    purchase_price: Optional[Decimal] = None
    sell_date: Optional[_date] = None
    sell_price: Optional[Decimal] = None
    current_value: Optional[Decimal] = None  # convenience: creates initial AssetValue
    growth_type: Optional[str] = None
    growth_rate: Optional[Decimal] = None
    growth_frequency: Optional[str] = None
    growth_start_date: Optional[_date] = None
    is_archived: bool = False
    position: ListPosition = 0
    group_id: Optional[uuid.UUID] = None
    asset_class_id: Optional[uuid.UUID] = None
    external_id: Optional[str] = None
    # Market-priced assets: ticker is enough to create one. The service
    # fetches the live quote on create and seeds the first AssetValue.
    ticker: Optional[str] = None
    ticker_exchange: Optional[str] = None
    maturity_date: Optional[_date] = None
    # Per-unit price for the opening buy of a market-priced holding (preço
    # médio model, consistent with the transaction ledger). When omitted, the
    # service seeds the buy at the live quote ("bought at market now").
    unit_price: Optional[Decimal] = None

    @field_validator("purchase_price", "sell_price", "current_value")
    @classmethod
    def bound_amounts(cls, value: Optional[Decimal], info: ValidationInfo) -> Optional[Decimal]:
        return _bounded_asset_amount(value, info.field_name or "amount")

    @field_validator("currency", mode="before")
    @classmethod
    def clean_currency(cls, value: object) -> object:
        return clean_currency_input(value, allow_null=False)

    @model_validator(mode="after")
    def check_currency(self) -> Self:
        # "QQQ" used to be stored as typed. A market-priced holding takes the
        # quote's currency instead of this one (asset_service.create_asset),
        # so a stock quoted in a code the instance does not list still adds.
        # Checked after the fields so an omitted currency on an instance
        # without USD is refused too.
        if self.valuation_method != "market_price":
            self.currency = parse_supported_currency(self.currency)
        return self

    @field_validator("external_id")
    @classmethod
    def normalize_external_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("external_id must not be blank")
        if len(normalized) > 255:
            raise ValueError("external_id must be at most 255 characters")
        return normalized

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None


class AssetUpdate(BaseModel):
    name: Optional[str] = None
    display_name: Optional[str] = Field(None, max_length=255)
    type: Optional[str] = None
    currency: Optional[str] = None
    units: Optional[Decimal] = None
    valuation_method: Optional[AssetValuationMethod] = None
    purchase_date: Optional[_date] = None
    purchase_price: Optional[Decimal] = None
    sell_date: Optional[_date] = None
    sell_price: Optional[Decimal] = None
    growth_type: Optional[str] = None
    growth_rate: Optional[Decimal] = None
    growth_frequency: Optional[str] = None
    growth_start_date: Optional[_date] = None
    is_archived: Optional[bool] = None
    position: Optional[ListPosition] = None
    # Use a sentinel to differentiate "don't change group" (field omitted)
    # from "remove from group" (explicit null). Pydantic's exclude_unset
    # already handles this via model_dump.
    group_id: Optional[uuid.UUID] = None
    asset_class_id: Optional[uuid.UUID] = None
    ticker: Optional[str] = None
    ticker_exchange: Optional[str] = None

    @field_validator("purchase_price", "sell_price")
    @classmethod
    def bound_amounts(cls, value: Optional[Decimal], info: ValidationInfo) -> Optional[Decimal]:
        return _bounded_asset_amount(value, info.field_name or "amount")

    # Trimmed and upper-case, never empty or null. Whether a changed code is
    # supported is checked against the asset's own in the service, so an
    # edit that sends the stored currency back unchanged still saves.
    @field_validator("currency", mode="before")
    @classmethod
    def clean_currency(cls, value: object) -> object:
        return clean_currency_input(value, allow_null=False)

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None


class AssetReorder(BaseModel):
    """The holdings of one wallet (or of no wallet) in the order to show them."""

    asset_ids: OrderedIds


class StalledQuoteRead(BaseModel):
    """A market quote that stopped moving, and the broker value used instead."""

    price: float
    since: _date
    # The day the broker's value refers to.
    value_date: _date


class AssetRead(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    display_name: Optional[str] = None
    type: str
    currency: str
    units: Optional[float] = None
    valuation_method: str
    purchase_date: Optional[_date] = None
    purchase_price: Optional[float] = None
    sell_date: Optional[_date] = None
    sell_price: Optional[float] = None
    # True once sell_date has come (workspace's today). A sale dated in the
    # future leaves the holding held, and in the totals, until that day.
    is_sold: bool = False
    growth_type: Optional[str] = None
    growth_rate: Optional[float] = None
    growth_frequency: Optional[str] = None
    growth_start_date: Optional[_date] = None
    is_archived: bool
    position: int
    current_value: Optional[float] = None
    current_value_primary: Optional[float] = None
    gain_loss: Optional[float] = None
    gain_loss_primary: Optional[float] = None
    value_count: int = 0
    source: str = "manual"
    external_id: Optional[str] = None
    connection_id: Optional[uuid.UUID] = None
    isin: Optional[str] = None
    maturity_date: Optional[_date] = None
    group_id: Optional[uuid.UUID] = None
    asset_class_id: Optional[uuid.UUID] = None
    asset_class_source: Optional[str] = None
    ticker: Optional[str] = None
    ticker_exchange: Optional[str] = None
    last_price: Optional[float] = None
    last_price_at: Optional[datetime] = None
    logo_url: Optional[str] = None
    # Date the sync provider says current_value refers to. Lets the UI flag a
    # synced position whose provider stopped updating the value.
    provider_value_date: Optional[_date] = None
    # Set while the broker's value replaces a quote that stopped moving.
    stalled_quote: Optional[StalledQuoteRead] = None
    # The provider reports this open holding as withdrawn with no record of a
    # sale: it is held at its last known value until the person confirms.
    unconfirmed_withdrawal: bool = False
    # A synced holding whose sale date the person entered, so they can clear it.
    sale_can_be_undone: bool = False
    # Ledger-derived fields (issue #235). average_price = weighted-average cost
    # per unit (preço médio); total_invested = cost basis of the held units;
    # realized_gain = cumulative gain/loss from sells; transaction_count lets
    # the UI know whether a holding is ledger-backed.
    average_price: Optional[float] = None
    total_invested: Optional[float] = None
    realized_gain: Optional[float] = None
    transaction_count: int = 0
    # Whether the ledger holds a trade a bank connection reported: such a
    # holding takes no trade typed by hand (#2683).
    has_provider_trades: bool = False
    # Whether the bank connection reports units for the holding: with none, the
    # ones shown come from an import and it takes no trade typed by hand.
    has_provider_units: bool = False
    # Holdings with recorded sells, on list and single reads: what the sold
    # units cost (`sold_cost`) and brought in after sell fees
    # (`sale_proceeds`), and the average buy and sell price per unit, in the
    # units held after any split. A partial sale fills these while the
    # remaining units stay open. From the ledger, or from the purchase and
    # sell prices of a holding sold by hand. Null otherwise.
    average_buy_price: Optional[float] = None
    average_sell_price: Optional[float] = None
    sold_cost: Optional[float] = None
    sale_proceeds: Optional[float] = None
    # Payouts (ADR 0100), on list and single reads, before tax and in the
    # holding's currency. `payout_total` is everything paid out that its
    # return counts, so price gain plus this is its total return; null with
    # none. `yield_on_cost` is the income received in the last twelve months
    # as a percentage of what the units held cost; null once any were sold in
    # that time.
    payout_total: Optional[float] = None
    yield_on_cost: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


class AssetTransactionCreate(BaseModel):
    kind: str  # buy | sell | split
    quantity: Optional[Decimal] = None  # required for a buy or sell
    price: Optional[Decimal] = None  # required for a buy or sell
    fee: Decimal = Decimal("0")
    date: _date
    notes: Optional[str] = None
    # Split only: units held before → after (a 100-for-1 split is 1 → 100).
    old_units: Optional[int] = None
    new_units: Optional[int] = None


class AssetTransactionUpdate(BaseModel):
    kind: Optional[str] = None
    quantity: Optional[Decimal] = None
    price: Optional[Decimal] = None
    fee: Optional[Decimal] = None
    date: Optional[_date] = None
    notes: Optional[str] = None
    old_units: Optional[int] = None
    new_units: Optional[int] = None


class AssetBuyCreate(BaseModel):
    """Find-or-create a ticker holding (in `group_id`) and record a buy."""

    ticker: str
    quantity: Decimal
    price: Decimal
    fee: Decimal = Decimal("0")
    date: _date
    name: Optional[str] = None
    group_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None


class AssetTransactionRead(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    kind: str
    quantity: float
    price: float
    fee: float
    date: _date
    source: str
    notes: Optional[str] = None
    # Split only: the units held before and after it (null on buys and sells).
    old_units: Optional[int] = None
    new_units: Optional[int] = None
    # Denormalized holding context so the global transactions tab can render
    # rows without an extra per-row asset lookup.
    asset_name: Optional[str] = None
    ticker: Optional[str] = None
    currency: Optional[str] = None
    logo_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class AssetTickerLink(BaseModel):
    """Market symbol to price a synced holding with (Yahoo format, e.g. PETR4.SA)."""

    ticker: str = Field(min_length=1, max_length=32)

    @field_validator("ticker")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("ticker must not be blank")
        return value


class QuoteActivity(NamedTuple):
    """Whether a quote still moves (ADR 0107). Both empty when unknown."""

    # The last day it traded, once five complete sessions went by with no
    # volume and the same close.
    stalled_since: Optional[_date] = None
    # It traded or changed price within those sessions, or since.
    traded: bool = False


class MarketSymbolQuote(BaseModel):
    """Live quote for a ticker, used by the add-asset form to preview value."""

    symbol: str
    name: Optional[str] = None
    exchange: Optional[str] = None
    currency: str
    price: float
    # The trading day the price is from, None when the provider can't say.
    # For the server's own use: it dates the stored value.
    price_on: Optional[_date] = Field(default=None, exclude=True)
    # The day of a split after it that the price is already divided by.
    split_on: Optional[_date] = Field(default=None, exclude=True)
    quote_type: Optional[str] = None  # EQUITY, ETF, CRYPTOCURRENCY, MUTUALFUND, ...
    # Fully-formed logo URL if the provider can derive one. Caller stores
    # this verbatim on the asset; no further processing required.
    logo_url: Optional[str] = None
    activity: QuoteActivity = Field(default=QuoteActivity(), exclude=True)

    @property
    def units_on(self) -> Optional[_date]:
        """The day whose units the price is quoted in, as `LatestClose.units_on`."""
        return self.split_on or self.price_on


class AssetPriceRefreshResult(BaseModel):
    """Outcome of a portfolio-wide price refresh (issue #778).

    Same counters the scheduled task returns, so the UI can say how many
    holdings actually got a new quote instead of claiming success blindly.
    """

    refreshed: int
    skipped: int
    rate_limited: int


class ArchivedAssetCountsRead(BaseModel):
    """Archived holding counts for a workspace, broken down by wallet."""

    count: int
    by_wallet: dict[str, int]
    ungrouped: int


class MarketSymbolMatch(BaseModel):
    """A single search result returned by /assets/market/search."""

    symbol: str
    name: Optional[str] = None
    exchange: Optional[str] = None
    quote_type: Optional[str] = None


class HoldingTradeImportIssueRead(BaseModel):
    """A connected holding whose provider trades could not be imported:
    the history the provider returned doesn't add up to the share count it
    reports (``incomplete``), or it returned none (``no_history``)."""

    connection_id: uuid.UUID
    asset_id: uuid.UUID
    name: str
    ticker: Optional[str] = None
    status: Literal["incomplete", "no_history"]


class HoldingTradeImportRead(BaseModel):
    """Whether bank sync imports the trades behind connected holdings."""

    available: bool
    enabled: bool
    issues: list[HoldingTradeImportIssueRead] = Field(default_factory=list)


class BenchmarkMatch(BaseModel):
    """A searchable comparison index exposed by a benchmark provider."""

    symbol: str
    name: str
    exchange: Optional[str] = None
    provider: str


BenchmarkSourceError = Literal["unavailable", "rate_limited", "no_data", "no_fx_rate"]


class PortfolioRiskRead(BaseModel):
    """Risk statistics for a performance series over the requested period."""

    start_date: _date
    observations: int
    annualized_return: Optional[float] = None
    annualized_volatility: Optional[float] = None
    #: Deepest fall from a running peak, as a negative fraction.
    max_drawdown: Optional[float] = None
    #: Distance from the running peak on the last day, as a negative fraction.
    current_drawdown: Optional[float] = None
    sharpe: Optional[float] = None
    sortino: Optional[float] = None
    calmar: Optional[float] = None


class BenchmarkPerformanceRead(BaseModel):
    """Final metrics for one of the requested comparison indices."""

    key: str
    symbol: str
    provider: str
    #: First date this benchmark is compared from: the portfolio's start, or
    #: the benchmark's first close when its history begins later. None when
    #: it has no usable data. Its return and excess cover this date to the end.
    start_date: Optional[_date] = None
    benchmark_return: Optional[float] = None
    excess_return: Optional[float] = None
    source_error: Optional[BenchmarkSourceError] = None
    risk: Optional[PortfolioRiskRead] = None


class PortfolioPerformancePoint(BaseModel):
    date: _date
    portfolio: float
    #: The first requested benchmark's value; None before its start or when it failed.
    benchmark: Optional[float] = None
    #: Only benchmarks that have started by this date, rebased to 0 on their start.
    benchmarks: dict[str, float] = Field(default_factory=dict)


PerformanceMethod = Literal["twr", "mwr"]


class MoneyWeightedSeriesRead(BaseModel):
    """What a money-weighted return between any two points is solved from.

    Each list is aligned with ``PortfolioPerformanceRead.points``: the value
    held at that point and the money put in and taken out on that date, as a
    pair of positive amounts. Benchmarks are keyed like ``points[].benchmarks`` and hold
    the shadow portfolio that received the same money.
    """

    values: list[float] = Field(default_factory=list)
    flows: list[tuple[float, float]] = Field(default_factory=list)
    benchmark_values: dict[str, list[float]] = Field(default_factory=dict)
    benchmark_flows: dict[str, list[tuple[float, float]]] = Field(default_factory=dict)


class HoldingPerformanceRead(BaseModel):
    """One holding's flow-adjusted return inside the portfolio window."""

    asset_id: uuid.UUID
    name: str
    ticker: Optional[str] = None
    currency: str
    #: The holding's own observed start, which can be later than the portfolio
    #: window when it was bought during the period.
    start_date: _date
    end_date: _date
    coverage_reason: Literal["period_start", "since_added", "valuation_history"]
    period_return_pct: Optional[float] = None
    #: Link-adjusted share of the portfolio return over the same observations.
    contribution_pct: Optional[float] = None
    weight_start_pct: Optional[float] = None
    weight_end_pct: Optional[float] = None


class PortfolioPerformanceRead(BaseModel):
    benchmark_symbol: Optional[str] = None
    benchmark_provider: Optional[str] = None
    method: PerformanceMethod = "twr"
    period: str
    start_date: _date
    #: First date on which the holdings introduced by then have an observed
    #: valuation. Earlier chart points can still be a synthetic flat prefix.
    valuation_start_date: Optional[_date] = None
    end_date: _date
    portfolio_return: Optional[float] = None
    benchmark_return: Optional[float] = None
    excess_return: Optional[float] = None
    benchmarks: list[BenchmarkPerformanceRead] = Field(default_factory=list)
    points: list[PortfolioPerformancePoint] = Field(default_factory=list)
    holdings: list[HoldingPerformanceRead] = Field(default_factory=list)
    # Only for the money-weighted method, so the client can measure a range.
    money_weighted: Optional[MoneyWeightedSeriesRead] = None
    risk: Optional[PortfolioRiskRead] = None
    # Payouts recorded in these currencies are left out: no rate converts them.
    unconverted_payout_currencies: list[str] = Field(default_factory=list)


class AssetValueCreate(BaseModel):
    amount: Decimal
    date: _date

    @field_validator("amount")
    @classmethod
    def check_amount_bounds(cls, value: Decimal) -> Decimal:
        # The column's own ceiling, both sides, the same rule the values the
        # backend works out follow (ADR 0008). Without it a larger value
        # reached the driver and came back as a raw database error instead of
        # a 422 (issue #642); the negative side and `-Infinity` had the same
        # hole.
        return bounded_asset_value(value)


class AssetValueRead(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    amount: float
    date: _date
    source: str

    model_config = ConfigDict(from_attributes=True)


class PortfolioInvestedPoint(BaseModel):
    """Net money put into the charted assets, as of ``date``."""

    date: _date
    amount: float


class AssetArchiveBatchRequest(BaseModel):
    asset_ids: list[uuid.UUID] = Field(..., min_length=1)
    is_archived: bool = True


class AssetArchiveBatchResponse(BaseModel):
    updated_count: int
    missing_ids: list[uuid.UUID] = Field(default_factory=list)


class AssetPurchaseLot(BaseModel):
    date: _date
    amount: Decimal = Field(gt=0)


class AssetPurchaseBackfillRequest(BaseModel):
    purchase_date: Optional[_date] = None
    # Allow a provider-synced asset. Market-priced and ledger-backed stay refused.
    force: bool = False
    # Purchases to build the history from, instead of the explicit fields.
    lots: Optional[list[AssetPurchaseLot]] = Field(None, min_length=1)
    overwrite_purchase_fields: bool = False
    replace_valuations: bool = False
    purchase_price: Optional[Decimal] = None
    values: list[AssetValueCreate] = Field(default_factory=list)


class AssetPurchaseBackfillResponse(BaseModel):
    asset: AssetRead
    values_created: int


class CustomBenchmarkComponentInput(BaseModel):
    """One weighted market index inside a custom blended benchmark payload."""

    provider: Literal["yahoo", "b3"]
    symbol: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    exchange: Optional[str] = Field(default=None, max_length=64)
    weight: Decimal = Field(gt=Decimal("0"), lt=Decimal("100"))

    @field_validator("provider", mode="before")
    @classmethod
    def normalize_provider(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("symbol", mode="before")
    @classmethod
    def normalize_symbol(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("exchange", mode="before")
    @classmethod
    def normalize_exchange(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("weight")
    @classmethod
    def validate_weight(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("weight must be a finite number")
        if value <= Decimal("0") or value >= Decimal("100"):
            raise ValueError("weight must be greater than 0 and less than 100")
        quantized = value.quantize(Decimal("0.01"))
        if quantized != value:
            raise ValueError("weight must have at most 2 decimal places")
        return quantized


class _CustomBenchmarkPayload(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    components: list[CustomBenchmarkComponentInput] = Field(min_length=2, max_length=6)

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def validate_components(self) -> Self:
        seen: set[tuple[str, str]] = set()
        total = Decimal("0.00")
        for component in self.components:
            key = (component.provider, component.symbol)
            if key in seen:
                raise ValueError(f"Duplicate component: {component.provider}:{component.symbol}")
            seen.add(key)
            total += component.weight
        if total != Decimal("100.00"):
            raise ValueError("Component weights must sum to 100.00")
        return self


class CustomBenchmarkCreate(_CustomBenchmarkPayload):
    """Payload to create a workspace custom benchmark."""


class CustomBenchmarkUpdate(_CustomBenchmarkPayload):
    """Payload to replace a workspace custom benchmark."""


class CustomBenchmarkComponentRead(BaseModel):
    """Serialized component of a custom blended benchmark."""

    provider: str
    symbol: str
    name: str
    exchange: Optional[str] = None
    weight: Decimal

    model_config = ConfigDict(from_attributes=True)


class CustomBenchmarkRead(BaseModel):
    """Serialized workspace custom benchmark with ordered components."""

    id: uuid.UUID
    name: str
    components: list[CustomBenchmarkComponentRead]

    model_config = ConfigDict(from_attributes=True)
