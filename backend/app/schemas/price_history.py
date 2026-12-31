import uuid
from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.providers.index_rates import INDEXES


class AccrualRateInput(BaseModel):
    """The rate a fixed-income holding grows at, in percent (ADR 0113): a year
    (effective), on top of a percentage of ``index`` when it follows one."""

    model_config = ConfigDict(extra="forbid")

    annual_rate: Decimal = Field(ge=0, le=1000, max_digits=10, decimal_places=6)
    index: Optional[str] = None
    index_percent: Decimal = Field(default=Decimal(100), gt=0, le=1000, max_digits=10, decimal_places=6)

    @field_validator("index")
    @classmethod
    def _known_index(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in INDEXES:
            raise ValueError(f"index must be one of {', '.join(INDEXES)}")
        return value


class AccrualRateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    annual_rate: float
    index: Optional[str] = None
    index_percent: float


class AccrualTermsRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # As the holding's connection states it, when it does.
    rate: Optional[AccrualRateRead] = None
    # The indexes it can follow on this instance.
    indexes: list[str]


class HoldingGapRead(BaseModel):
    """A holding with days before its first value that can be filled in."""

    model_config = ConfigDict(from_attributes=True)

    asset_id: uuid.UUID
    name: str
    currency: str
    start: date
    end: date
    # What to search the market source for: the holding's ticker, the
    # provider's code or ISIN, else its name.
    query: str
    # The holding's own market symbol, filled in without a search.
    symbol: Optional[str] = None
    has_filled_values: bool
    # Fixed income, filled in from its rate instead of a symbol.
    accrual: Optional[AccrualTermsRead] = None


class PriceHistoryGapsRead(BaseModel):
    gaps: list[HoldingGapRead]
    # Holdings with filled-in values, gap or not, for the remove action.
    filled_asset_ids: list[uuid.UUID]
    # Those among them filled in from their rate.
    accrual_asset_ids: list[uuid.UUID]


class PriceHistoryFillRequest(BaseModel):
    """A market symbol to fill from, or the rate a fixed-income holding grows at."""

    symbol: Optional[str] = Field(default=None, min_length=1, max_length=32)
    rate: Optional[AccrualRateInput] = None

    @model_validator(mode="after")
    def _one_source(self) -> "PriceHistoryFillRequest":
        if (self.symbol is None) == (self.rate is None):
            raise ValueError("give either a symbol or a rate")
        return self


class PriceHistoryFillRead(BaseModel):
    # filled: values stored. no_gap: nothing left to fill. no_data: the
    # symbol has no closes for the gap, or the index no rates.
    # currency_mismatch: the symbol is
    # quoted in another currency than the holding. mismatch: its close
    # misses the holding's own prices by more than the tolerance.
    # split_missing: the source reports a split the ledger does not record.
    # adjusted_units: the trades are in today's split-adjusted units, while
    # stored prices are as quoted, so they need entering in their day's units.
    # trades_disagree: the trades before checked_from don't match the closes
    # (the source adjusted them for something it doesn't report as a split),
    # so only the days from checked_from on are filled.
    status: Literal[
        "filled", "no_gap", "no_data", "currency_mismatch", "mismatch", "split_missing", "adjusted_units",
        "trades_disagree",
    ]
    filled: int
    checked_from: Optional[date] = None


class PriceHistoryRemoveRead(BaseModel):
    removed: int
