import uuid
from datetime import date as _date, datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Numeric, String, Text, UniqueConstraint, event
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

INCOME_TYPES = ("dividend", "interest_on_equity", "interest", "other")


class AssetIncome(Base):
    """A payout a holding made: a dividend, interest on equity, a coupon.

    Kept apart from `asset_transactions` (buy, sell, split): a payout moves
    no units, cost or average price, and every reader of the trade ledger
    can go on assuming each row is a trade (issue #2457).

    `amount` is the gross payout and `tax_withheld` the part taxed at source,
    both in `currency`, the asset's when the payout was recorded; what
    reached the account is the difference. `date` is the payment date, `ex_date` the date the holding
    stopped carrying it, when known.

    A payout can be backed by a credit in an account: `cash_transaction_id`
    is that credit and `cash_amount` the part of it, in the credit's
    currency, this payout accounts for. One credit can back payouts of
    several holdings (a broker paying several in one deposit), never more
    than its amount and once per holding; `asset_income_service` keeps that.
    Deleting the credit deletes the payouts it backed.
    """

    __tablename__ = "asset_incomes"
    __table_args__ = (
        UniqueConstraint("cash_transaction_id", "asset_id", name="uq_asset_incomes_cash_asset"),
        CheckConstraint(
            "income_type IN ('dividend', 'interest_on_equity', 'interest', 'other')",
            name="ck_asset_incomes_type",
        ),
        CheckConstraint(
            "amount > 0 AND tax_withheld >= 0 AND tax_withheld < amount",
            name="ck_asset_incomes_amounts",
        ),
        CheckConstraint(
            "(cash_transaction_id IS NULL AND cash_amount IS NULL)"
            " OR (cash_transaction_id IS NOT NULL AND cash_amount IS NOT NULL AND cash_amount > 0)",
            name="ck_asset_incomes_cash_link",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), index=True
    )
    income_type: Mapped[str] = mapped_column(String(24))
    currency: Mapped[str] = mapped_column(String(3))
    amount: Mapped[Decimal] = mapped_column(Numeric(precision=15, scale=2))
    tax_withheld: Mapped[Decimal] = mapped_column(Numeric(precision=15, scale=2), default=Decimal("0"))
    date: Mapped[_date] = mapped_column(Date)
    ex_date: Mapped[Optional[_date]] = mapped_column(Date, nullable=True)
    cash_transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=True, index=True
    )
    cash_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=2), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


def _install_sqlite_cleanup(target, connection, **kw) -> None:
    """Remove the payouts a credit backed when it is deleted in SQLite.

    PostgreSQL does this through ON DELETE CASCADE; see the same trigger on
    `reimbursement_allocations` for why the tests need it.
    """
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql(
            """
            CREATE TRIGGER IF NOT EXISTS trg_delete_asset_incomes
            AFTER DELETE ON transactions
            FOR EACH ROW BEGIN
                DELETE FROM asset_incomes WHERE cash_transaction_id = OLD.id;
            END
            """
        )


event.listen(AssetIncome.__table__, "after_create", _install_sqlite_cleanup)
