import uuid
from datetime import date as _date, datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import JSON, CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

SPLIT_SOURCES = ("listed", "estimated")
SPLIT_STATUSES = ("pending", "accepted", "dismissed")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class AssetSplitSuggestion(Base):
    """A split a refresh thinks a holding went through, for the person to confirm.

    Raised when a price refresh sees the quote move by a factor a split
    explains (ADR 0103). It changes nothing by itself: the units and the
    average price move only when the person accepts it, and that records an
    ordinary split in the ledger.

    `old_units` became `new_units`, as on a split row of the ledger: 1 and
    100 for a 100-for-1, 10 and 1 for a 1-for-10 reverse split. `source` says
    whether the market source lists the split (`listed`) or it was worked out
    from the price alone (`estimated`). `price_before` and `price_after` are
    the stored price and the one that raised the suggestion, per unit, in the
    holding's currency.

    A dismissed suggestion stays, so the same jump is not offered again.

    `split_id` is the ledger's split that answered it, and `undo` what that
    answer changed, so that both can be taken back when the split is deleted.
    """

    __tablename__ = "asset_split_suggestions"
    __table_args__ = (
        # Also serves every lookup by holding.
        UniqueConstraint("asset_id", "ticker", "date", name="uq_asset_split_suggestions_asset_ticker_date"),
        CheckConstraint(f"status IN ({_in(SPLIT_STATUSES)})", name="ck_asset_split_suggestions_status"),
        CheckConstraint(f"source IN ({_in(SPLIT_SOURCES)})", name="ck_asset_split_suggestions_source"),
        CheckConstraint(
            "old_units > 0 AND new_units > 0 AND old_units <> new_units",
            name="ck_asset_split_suggestions_units",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    asset_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"))
    # The ticker the jump was seen on: a holding linked to another one since
    # no longer has this suggestion.
    ticker: Mapped[str] = mapped_column(String(32))
    date: Mapped[_date] = mapped_column(Date)
    old_units: Mapped[int] = mapped_column(Integer)
    new_units: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    price_before: Mapped[Decimal] = mapped_column(Numeric(precision=18, scale=6))
    price_after: Mapped[Decimal] = mapped_column(Numeric(precision=18, scale=6))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    split_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("asset_transactions.id", ondelete="SET NULL"), nullable=True
    )
    # {"status" and "resolved_at": the ones before, "split": [day, ratio] the prices were corrected by,
    # "last_price": [old, new, its time] or null, "prices": [[day, old, new]]}, numbers as decimal strings.
    undo: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
