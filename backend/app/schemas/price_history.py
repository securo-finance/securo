import uuid
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field


class HoldingGapRead(BaseModel):
    """A holding with days before its first value that can be filled in."""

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


class PriceHistoryGapsRead(BaseModel):
    gaps: list[HoldingGapRead]
    # Holdings with filled-in values, gap or not, for the remove action.
    filled_asset_ids: list[uuid.UUID]


class PriceHistoryFillRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=32)


class PriceHistoryFillRead(BaseModel):
    # filled: values stored. no_gap: nothing left to fill. no_data: the
    # symbol has no closes for the gap. currency_mismatch: the symbol is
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
