import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, false, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.asset_class import AssetClass
    from app.models.asset_group import AssetGroup
    from app.models.asset_income import AssetIncome
    from app.models.asset_split_suggestion import AssetSplitSuggestion
    from app.models.asset_transaction import AssetTransaction
    from app.models.asset_value import AssetValue



# Asset types a loan can be secured against (a mortgage, a car financing).
LOAN_COLLATERAL_TYPES = frozenset({"real_estate", "vehicle"})

# Decimal precision of the asset price fields (last_price, average_price,
# Numeric(18,6)). FX conversions of asset values keep this many decimals so a
# sub-cent market price survives the conversion instead of rounding to 0.00
# (issue #622). Monetary amounts keep two.
ASSET_PRICE_DECIMALS = 6
ASSET_QUANTITY_DECIMALS = 8

# external_metadata key for the date a sync provider says its reported value
# is as of. The sync writes a fresh AssetValue every day, so a balance the
# provider stopped moving still looks current; this date is what exposes it.
PROVIDER_VALUE_DATE_METADATA_KEY = "_securo_provider_value_date"
# Marks a sale date the sync set (a provider withdrawal, or a holding it archived).
PROVIDER_SELL_DATE_METADATA_KEY = "_securo_provider_sell_date"

# external_metadata key for the value the provider last reported for a synced
# holding. A holding priced from a linked ticker shows units x quote instead,
# so unlinking the ticker restores today's point from this figure.
PROVIDER_VALUE_METADATA_KEY = "_securo_provider_value"
# external_metadata key for that figure per unit, with its currency and date,
# present only when it could stand in for a stalled quote (ADR 0107).
PROVIDER_UNIT_VALUE_METADATA_KEY = "_securo_provider_unit_value"
# external_metadata key for the stalled quote of a linked ticker and, while it
# is the price in use, the broker's value (`app/services/stalled_quote.py`).
STALLED_QUOTE_METADATA_KEY = "_securo_stalled_quote"
# external_metadata keys for what a synced holding had before trades typed on
# it cached their own cost on the row, put back when those trades don't cover
# the position (ADR 0101): the cost, purchase day and units its provider
# reported, and the purchase day the row had when the provider never dated one.
PROVIDER_COST_METADATA_KEY = "_securo_provider_cost"
PROVIDER_COST_DATE_METADATA_KEY = "_securo_provider_cost_date"
PROVIDER_UNITS_METADATA_KEY = "_securo_provider_units"
OWN_PURCHASE_DATE_METADATA_KEY = "_securo_own_purchase_date"
# external_metadata key for the day the sync dated the provider's cost as a
# start for the chart. It tells that value from a valuation the provider
# reported on the same day, which nothing on the row itself does (ADR 0101).
COST_SEED_DATE_METADATA_KEY = "_securo_cost_seed_date"
# Set while the provider reports an open holding as withdrawn and nothing
# proves a sale (ADR 0106): it stays held at its last value until it comes
# back, a proof turns up or the person confirms the sale. Kept once the person
# confirms, so clearing that date asks the question again.
UNCONFIRMED_WITHDRAWAL_METADATA_KEY = "_securo_unconfirmed_withdrawal"
# Set when the person clears the sale date of a synced holding: the sync does
# not mark it sold again until the provider next reports it active.
SALE_DISMISSED_METADATA_KEY = "_securo_sale_dismissed"
# Set while the provider says a holding grows at a rate (ADR 0113): how its
# interest is counted and, when the provider states it, that rate.
PROVIDER_ACCRUAL_METADATA_KEY = "_securo_provider_accrual"
# Asset.external_id prefix of a reserve synced as an asset (ADR 0093).
RESERVE_ASSET_EXTERNAL_ID_PREFIX = "reserved:"
# external_metadata key set on a reserve asset the sync archived (the reserve
# went away, the switch was turned off, or its connection was deleted or
# unlinked), so the sync may bring it back (ADR 0093). An archive or restore
# by the user clears it, so the sync never undoes the user's choice.
RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY = "archived_by_sync"
# external_metadata key holding the sale date switch-off took off a reserve
# asset whose reserve had left: off, the reserve does not count; back on,
# the date returns and the past is as it was (ADR 0093). An archive or
# restore by the user drops it.
RESERVE_KEPT_SALE_DATE_METADATA_KEY = "reserve_kept_sale_date"
# external_metadata key holding the first day a complete list left a reserve
# out, cleared when one reports it again. Whether a reserve is there is kept
# apart from who archived its asset, so the sync records each absence once
# (ADR 0093).
RESERVE_MISSING_SINCE_METADATA_KEY = "reserve_missing_since"


class Asset(Base):
    __tablename__ = "assets"
    __table_args__ = (
        Index(
            "ux_assets_workspace_source_external",
            "workspace_id",
            "source",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
            sqlite_where=text("external_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    # A name the user chose. Provider syncs keep refreshing `name`, but never
    # touch this field, so a holding can stay distinguishable across syncs.
    display_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    type: Mapped[str] = mapped_column(String(50))  # real_estate, vehicle, valuable, investment, other
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # Broker files without a currency column used agorot for holdings migrated from ILA.
    legacy_agorot_imports: Mapped[bool] = mapped_column(Boolean, server_default=false())
    units: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=17, scale=ASSET_QUANTITY_DECIMALS), nullable=True)
    valuation_method: Mapped[str] = mapped_column(String(20), default="manual")  # manual, growth_rule
    purchase_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    purchase_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=2), nullable=True)
    sell_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    sell_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=2), nullable=True)
    growth_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # percentage, absolute
    growth_rate: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=6), nullable=True)
    growth_frequency: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # daily, weekly, monthly, yearly
    growth_start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    purchase_price_primary: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=2), nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)

    # Provider-agnostic sync fields. `source` tags where the asset came from
    # ("manual", "pluggy", ...). `external_id` is the source's stable ID for
    # the same logical holding across syncs. `connection_id` links back to the
    # provider connection when the source requires authentication.
    connection_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bank_connections.id", ondelete="SET NULL"), nullable=True
    )
    external_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source: Mapped[str] = mapped_column(String(128), default="manual")
    isin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    maturity_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    external_metadata: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    # Optional parent group ("wallet"). NULL means ungrouped. Deleting a
    # group nullifies this field rather than removing the asset.
    group_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("asset_groups.id", ondelete="SET NULL"), nullable=True
    )
    asset_class_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("asset_classes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Null means provider-managed/no explicit choice. "manual" preserves an
    # explicit class choice, including choosing no class.
    asset_class_source: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    # Market-priced assets (valuation_method="market_price"). `ticker` is the
    # Yahoo Finance symbol (AAPL, BTC-USD, PETR4.SA). `last_price` is the
    # most recent quote cached on the row so list views don't re-hit yfinance.
    ticker: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    ticker_exchange: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(precision=18, scale=6), nullable=True
    )
    last_price_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The trading day `last_price` is from (ADR 0104), where `last_price_at` is
    # when it was fetched. None when the provider didn't say.
    last_price_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # The day a connected holding was linked to its ticker: the values before
    # it are its provider's. None for other holdings, and for links from
    # before this was recorded.
    market_priced_since: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # Weighted-average cost per unit (preço médio), derived from the
    # asset_transactions ledger and cached here for cheap list reads. For
    # ledger-backed holdings `purchase_price` caches the total cost basis of
    # the currently-held units, so `gain_loss = current_value - purchase_price`
    # stays meaningful as the unrealized gain (issue #235).
    average_price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(precision=18, scale=6), nullable=True
    )
    # Cumulative realized gain/loss from sell transactions, in asset currency.
    realized_gain: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(precision=18, scale=2), nullable=True
    )
    # Fully-formed logo URL — populated at create time for market-priced
    # assets when a logo provider is configured. Null means "no logo, use
    # the type icon". Frontend swaps to the type icon on <img> load error.
    logo_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    values: Mapped[list["AssetValue"]] = relationship(back_populates="asset", cascade="all, delete-orphan")
    transactions: Mapped[list["AssetTransaction"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan"
    )
    incomes: Mapped[list["AssetIncome"]] = relationship(cascade="all, delete-orphan")
    split_suggestions: Mapped[list["AssetSplitSuggestion"]] = relationship(cascade="all, delete-orphan")
    group: Mapped[Optional["AssetGroup"]] = relationship(back_populates="assets")
    asset_class: Mapped[Optional["AssetClass"]] = relationship(back_populates="assets")

    @property
    def display_label(self) -> str:
        """The name people should see; the provider name remains on `name`."""
        return self.display_name or self.name
