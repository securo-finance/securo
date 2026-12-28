import uuid
from datetime import date as _date
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class AssetSplitSuggestionRead(BaseModel):
    """A split to confirm. `old_units` became `new_units`, as on the
    ledger's split rows. The before and after figures are what the holding
    would show without and with the split; the money in them is in the
    holding's currency. Numbers, like the holding's own."""

    id: uuid.UUID
    asset_id: uuid.UUID
    date: _date
    old_units: int
    new_units: int
    # 'listed': the market source lists the split; 'estimated': worked out from the price.
    source: str
    # The stored price and the one that raised the suggestion, per unit.
    price_before: float
    price_after: float
    units_before: Optional[float] = None
    units_after: Optional[float] = None
    average_price_before: Optional[float] = None
    average_price_after: Optional[float] = None


class AssetSplitSuggestionAccept(BaseModel):
    """What to record when it differs from the suggestion: both units or
    neither, and a date."""

    old_units: Optional[int] = Field(default=None, ge=1)
    new_units: Optional[int] = Field(default=None, ge=1)
    date: Optional[_date] = None

    @model_validator(mode="after")
    def _both_units(self) -> "AssetSplitSuggestionAccept":
        if (self.old_units is None) != (self.new_units is None):
            raise ValueError("old_units and new_units go together")
        return self
