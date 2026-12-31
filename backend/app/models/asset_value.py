import uuid
from datetime import date as _date
from decimal import Decimal
from typing import Optional

from sqlalchemy import ColumnElement, Date, ForeignKey, Numeric, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.asset import Asset

# Values filled in from a market symbol's closes (ADR 0080): price
# observations, not values anyone reported for the holding.
MARKET_HISTORY_SOURCE = "history"


class AssetValue(Base):
    __tablename__ = "asset_values"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"))
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    # Thirteen integer digits, like the money columns (`MAX_MONEY_AMOUNT`):
    # a billion is an ordinary flat in IDR, VND or JPY (issue #641).
    amount: Mapped[Decimal] = mapped_column(Numeric(precision=19, scale=6))
    # Optional pre-tax/pre-fee value reported by a connected investment
    # provider. ``amount`` remains the withdrawable/net value used everywhere
    # outside benchmark performance.
    gross_amount: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(precision=19, scale=6), nullable=True
    )
    # Per-share price on `date` for market-priced holdings (quantity-independent).
    # The value chart is rebuilt as ledger_quantity(date) × price(date) so that
    # entering past buys/sells correctly reshapes the whole history (issue:
    # backdated trades didn't update the baked `amount`). Null for manual/growth
    # assets, where `amount` is the value directly.
    # The price is stored as quoted that day and never adjusted for a later split: a
    # split is a ledger entry that changes the quantity from its date on, so
    # quantity(date) × price(date) only adds up while these prices stay unadjusted.
    # Backfilling history from a split-adjusted series would break that.
    # One exception: a pre-open quote stored on a split's own day (`rescale_old_prices`, ADR 0103).
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=18, scale=6), nullable=True)
    date: Mapped[_date] = mapped_column(Date)
    # manual, rule, sync: a value someone reported for the holding. "history":
    # a market close filled in for a day before the holding was added (ADR 0080),
    # a price observation, not a report. Readers that value the holding from its
    # ledger price that day with their own share count; readers of what was
    # *reported* (a provider's snapshots and their share counts) leave it out
    # with `reported_values()` below.
    source: Mapped[str] = mapped_column(String(20), default="manual")

    asset: Mapped["Asset"] = relationship(back_populates="values")


# The amount invested up to a day, written from purchase lots. It stands in for
# the value until someone reports one, so a valuation always takes over from it.
COST_SOURCE = "cost"


def reported_values() -> ColumnElement[bool]:
    """The values someone reported for a holding (its provider, its user, the
    price refresh), as opposed to market prices filled in for it. A reader of
    what was reported (a provider's snapshots, a holding's latest value)
    filters on this; only a ledger replay can value a filled-in price."""
    return AssetValue.source != MARKET_HISTORY_SOURCE
