import uuid
from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AccrualModelSchema(BaseModel):
    """How a fixed-income holding's unit value grows (ADR 0094): a fixed rate
    a year, or a percentage of an index plus a rate a year on top."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["fixed", "indexed"]
    # Percent a year: the whole rate when fixed, the rate on top when indexed.
    annual_rate: Decimal = Field(default=Decimal(0), ge=-99, le=1000, max_digits=12, decimal_places=6)
    index: Optional[Literal["CDI", "SELIC", "IPCA"]] = None
    # Percent of the index.
    index_percent: Decimal = Field(default=Decimal(100), gt=0, le=1000, max_digits=12, decimal_places=6)

    @model_validator(mode="after")
    def _index_matches_kind(self) -> "AccrualModelSchema":
        if self.kind == "fixed" and self.index is not None:
            raise ValueError("a fixed rate takes no index")
        if self.kind == "indexed" and self.index is None:
            raise ValueError("an indexed rate needs its index")
        return self


class AccrualModelRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    kind: Literal["fixed", "indexed"]
    annual_rate: float
    index: Optional[str] = None
    index_percent: float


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
    # "market": filled from a symbol's closes (ADR 0080). "accrual": a
    # fixed-income holding filled from its rate (ADR 0094); ``model`` is the
    # rate its connection states, when it does.
    kind: Literal["market", "accrual"] = "market"
    model: Optional[AccrualModelRead] = None


class PriceHistoryGapsRead(BaseModel):
    gaps: list[HoldingGapRead]
    # Holdings with filled-in values, gap or not, for the remove action.
    filled_asset_ids: list[uuid.UUID]
    # Those among them filled in from their rate.
    accrual_asset_ids: list[uuid.UUID] = []


class PriceHistoryFillRequest(BaseModel):
    """A market symbol to fill from, or the rate a fixed-income holding grows at."""

    symbol: Optional[str] = Field(default=None, min_length=1, max_length=32)
    model: Optional[AccrualModelSchema] = None

    @model_validator(mode="after")
    def _one_source(self) -> "PriceHistoryFillRequest":
        if (self.symbol is None) == (self.model is None):
            raise ValueError("give either a symbol or a model")
        return self


class PriceHistoryFillRead(BaseModel):
    # filled: values stored. no_gap: nothing left to fill. no_data: the
    # symbol has no closes for the gap, or the index's rates could not be
    # read. currency_mismatch: the symbol is quoted in another currency than
    # the holding. mismatch: the source misses the holding's own values by
    # more than the tolerance. split_missing: the source reports a split the
    # ledger does not record. adjusted_units: the trades are in today's
    # split-adjusted units, while stored prices are as quoted, so they need
    # entering in their day's units. indexes_disabled: the instance does not
    # read index rates (PERFORMANCE_BENCHMARKS_ENABLED), so only a fixed rate
    # can fill.
    status: Literal[
        "filled",
        "no_gap",
        "no_data",
        "currency_mismatch",
        "mismatch",
        "split_missing",
        "adjusted_units",
        "indexes_disabled",
    ]
    filled: int
    # A rate's mismatch: the first day it misses, what it was checked against
    # (the first value, before tax; a trade; or a price filled in earlier),
    # and that figure by the rate and as the holding has it. A first value
    # compares the holding's value; a trade or a filled-in price, one unit's.
    on: Optional[date] = None
    basis: Optional[Literal["balance", "trade", "filled"]] = None
    expected: Optional[float] = None
    reported: Optional[float] = None


class PriceHistoryRemoveRead(BaseModel):
    removed: int
