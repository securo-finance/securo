"""Re-derive a user's stored primary amounts in their current display currency.

`amount_primary` (and the asset's `purchase_price_primary`) is a cache of a
row's value in its owner's primary currency, written by
`stamp_primary_amount` when the row is created or edited (ADR 0008). When the
owner changes their display currency, every cached value is in the old
currency; income, expense, budget and report totals sum those values and
would print the old numbers under the new symbol (#1381).

`restamp_user_primary_amounts` rewrites them from the native amount and the
rate stored for each row's own date, so it is idempotent: running it twice
gives the same result as running it once. A row whose currency already is the
new primary currency gets its amount at rate 1. A row in another currency than
its account, when the new primary is the account's currency, takes what the
account was charged (`amount_account`, ADR 0027), not a market conversion.
A converted amount the user typed comes back as typed whenever the display
currency is again the one it was typed in (`amount_primary_typed`, ADR 0031).
Balances read `amount_account`, which this never writes, so no balance moves
when the display currency does. A foreign row with no
resolvable rate is set to NULL, the honest "not converted" state, rather than
keeping a number in the old currency. The scheduled `restamp_fallback_fx`
heals such transactions once a rate arrives; an asset's
`purchase_price_primary` is healed by `backfill_primary_amounts`, by editing
the asset, or by running `restamp-primary-amounts` again.

Rows are matched by `user_id`, the same owner `stamp_primary_amount` converts
for, so a member's switch leaves rows other members created alone.

The restamp only reads stored rates and never commits. Fetching today's quotes
from the provider commits the session, unless the caller runs it inside
`rates_in_callers_transaction`, so callers do it first, with
`fetch_missing_today_rates`, before any write they still have to commit. A
caller holding a row lock it must keep wraps the fetch in that context.
"""
from __future__ import annotations

import logging
import uuid
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional, Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.currency import same_currency
from app.core.money import MoneyOutOfRange, as_stored_amount, quantize_bounded_conversion
from app.models.account import Account
from app.models.asset import Asset
from app.models.fx_rate import FxRate
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.services.fx_rate_service import _code, _get_exact_date_rate, sync_rates

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
# `fx_rate_used` is Numeric(20, 10): compare and store at that scale, or a
# rerun would see 1/6 and the stored 0.1666666667 as a change.
RATE_SCALE = Decimal("1E-10")


@dataclass
class RestampStats:
    currency: str
    transactions: int = 0
    recurring: int = 0
    assets: int = 0
    unconverted: int = 0
    _rates: dict[tuple[str, Optional[date]], Optional[Decimal]] = field(
        default_factory=dict, repr=False
    )
    # Each currency's stored USD quotes, read once per run: (dates, rates),
    # both sorted by date.
    _history: dict[str, tuple[list[date], list[Decimal]]] = field(
        default_factory=dict, repr=False
    )

    def as_dict(self) -> dict:
        return {
            "currency": self.currency,
            "transactions": self.transactions,
            "recurring": self.recurring,
            "assets": self.assets,
            "unconverted": self.unconverted,
        }


async def _rate(
    session: AsyncSession, stats: RestampStats, currency: str, on: Optional[date]
) -> Optional[Decimal]:
    """The stored rate from `currency` into the target on `on`, cached per run.

    Only stored rates are read (exact date, then the closest one), so a
    restamp of a long history does not call the provider once per day. It
    resolves the rate as `_resolve_rate(..., allow_fetch=False)` does, from
    each currency's quotes read once, instead of two to four queries per
    distinct date, which grew with the length of the history (#438).
    """
    key = (currency, on)
    if key not in stats._rates:
        source, target = _code(currency), _code(stats.currency)
        if source == target:
            rate: Optional[Decimal] = Decimal("1")
        else:
            # A future row uses the latest real rate, as `_resolve_rate` does.
            when = min(on or app_today(), app_today())
            usd_to_source = await _usd_quote(session, stats, source, when)
            usd_to_target = await _usd_quote(session, stats, target, when)
            rate = (
                None
                if usd_to_source is None or usd_to_target is None or usd_to_source == 0
                else usd_to_target / usd_to_source
            )
        stats._rates[key] = rate
    return stats._rates[key]


async def _usd_quote(
    session: AsyncSession, stats: RestampStats, currency: str, on: date
) -> Optional[Decimal]:
    """USD into `currency` on `on`: that date's quote, else the closest before,
    else the closest after, the order `_resolve_rate` falls back in."""
    if currency == "USD":
        return Decimal("1")
    if currency not in stats._history:
        rows = (
            await session.execute(
                select(FxRate.date, FxRate.rate)
                .where(FxRate.base_currency == "USD", FxRate.quote_currency == currency)
                .order_by(FxRate.date)
            )
        ).all()
        stats._history[currency] = ([r.date for r in rows], [r.rate for r in rows])
    dates, rates = stats._history[currency]
    if not dates:
        return None
    at = bisect_right(dates, on)
    return rates[at - 1] if at else rates[0]


async def _converted(
    session: AsyncSession,
    stats: RestampStats,
    amount: Optional[Decimal],
    currency: str,
    on: Optional[date],
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """(primary amount, rate) for one row; (None, None) when no rate exists."""
    if amount is None:
        return None, None
    amount = Decimal(str(amount))
    if currency == stats.currency:
        return as_stored_amount(amount), Decimal("1")
    rate = await _rate(session, stats, currency, on)
    if rate is None:
        stats.unconverted += 1
        return None, None
    try:
        primary = quantize_bounded_conversion(amount * rate)
    except MoneyOutOfRange:
        # Past what the column holds in the new currency (issue #1795): left
        # "not converted", like a row with no rate, instead of failing the
        # whole restamp at commit.
        stats.unconverted += 1
        return None, None
    return primary, rate.quantize(RATE_SCALE)


class _Amounts(Protocol):
    """What the per-row rules read: a `Transaction` or a row of its columns."""

    @property
    def amount(self) -> Decimal: ...
    @property
    def currency(self) -> str: ...
    @property
    def amount_account(self) -> Optional[Decimal]: ...
    @property
    def amount_primary_typed(self) -> Optional[Decimal]: ...
    @property
    def amount_primary_typed_currency(self) -> Optional[str]: ...


def _charged_in_primary(
    stats: RestampStats, tx: _Amounts, account_currency: str
) -> Optional[tuple[Decimal, Decimal]]:
    """What the account was charged, when the new primary is its currency.

    A foreign row keeps its value in its account's currency (`amount_account`,
    ADR 0027): the bank's charge or the amount the user typed. When the
    display currency becomes that account's, it is the row's primary amount,
    so a USD purchase the card billed at R$ 545.10 reads 545.10 again after a
    round trip through USD, not a market conversion.
    """
    if (
        tx.amount_account is None
        or not tx.amount
        or same_currency(tx.currency, account_currency)
        or not same_currency(account_currency, stats.currency)
    ):
        return None
    primary = Decimal(str(tx.amount_account)).quantize(CENT)
    return primary, (primary / abs(Decimal(str(tx.amount)))).quantize(RATE_SCALE)


def typed_primary_amount(
    tx: _Amounts, currency: str
) -> Optional[tuple[Decimal, Decimal]]:
    """(amount, rate) the user typed for `tx` in `currency`, if they did.

    A converted amount typed in the transaction dialog is kept with the
    display currency it was typed in (ADR 0031). On a row in its account's
    own currency it exists nowhere else, so without it a round trip through
    another display currency would bring back a market conversion.
    """
    if (
        tx.amount_primary_typed is None
        or not tx.amount
        or not same_currency(tx.amount_primary_typed_currency, currency)
    ):
        return None
    primary = Decimal(str(tx.amount_primary_typed)).quantize(CENT)
    return primary, (primary / abs(Decimal(str(tx.amount)))).quantize(RATE_SCALE)


async def _row_currencies(session: AsyncSession, user_id: uuid.UUID) -> set[str]:
    currencies: set[str] = set()
    for column, owner in (
        (Transaction.currency, Transaction.user_id),
        (RecurringTransaction.currency, RecurringTransaction.user_id),
        (Asset.currency, Asset.user_id),
    ):
        rows = await session.execute(select(column).where(owner == user_id).distinct())
        currencies.update(c for c in rows.scalars() if c)
    return currencies


async def fetch_missing_today_rates(
    session: AsyncSession, user_id: uuid.UUID, currency: str
) -> None:
    """Fetch today's quotes once when one the restamp needs is not stored.

    A currency nobody used before has no rate in `fx_rates` yet; without one
    every foreign row would land as unconverted. This is the same on-demand
    fetch `stamp_primary_amount` does, made once for the whole restamp, and a
    provider failure only leaves the stored history to fall back on.

    `sync_rates` commits the session, so call this before making any change
    the caller still has to commit. Inside `rates_in_callers_transaction` it
    writes the rates in a savepoint instead and the caller's commit stores
    them, which keeps any row lock the caller already holds.
    """
    today = app_today()
    for code in sorted(await _row_currencies(session, user_id) | {currency}):
        if await _get_exact_date_rate(session, code, today) is None:
            break
    else:
        return
    try:
        await sync_rates(session, today)
    except Exception:
        logger.warning("FX rate fetch before a restamp failed for %s", today, exc_info=True)


_TX_COLUMNS = (
    Transaction.id,
    Transaction.amount,
    Transaction.currency,
    Transaction.date,
    Transaction.amount_account,
    Transaction.amount_primary,
    Transaction.fx_rate_used,
    Transaction.amount_primary_typed,
    Transaction.amount_primary_typed_currency,
)


async def _restamp_transactions(
    session: AsyncSession, stats: RestampStats, user_id: uuid.UUID
) -> None:
    """Restamp the owner's transactions as plain rows, written in bulk.

    A long history is tens of thousands of rows: loading each as an ORM
    object and flushing each change one by one took most of a switch (#438).
    Only the columns the rules read are selected, and the changed rows go out
    as one bulk UPDATE by primary key.
    """
    rows = (
        await session.execute(
            select(*_TX_COLUMNS, Account.currency.label("account_currency"))
            .join(Account, Account.id == Transaction.account_id)
            .where(Transaction.user_id == user_id)
        )
    ).all()
    changes: list[dict] = []
    for tx in rows:
        charged = typed_primary_amount(tx, stats.currency) or _charged_in_primary(
            stats, tx, tx.account_currency
        )
        if charged is not None:
            primary, rate = charged
        else:
            primary, rate = await _converted(session, stats, tx.amount, tx.currency, tx.date)
        if (tx.amount_primary, tx.fx_rate_used) != (primary, rate):
            changes.append({"id": tx.id, "amount_primary": primary, "fx_rate_used": rate})
    stats.transactions += len(changes)
    if not changes:
        return
    # A bulk UPDATE by primary key also sets the new values on objects this
    # session holds, so they match the database without a refresh.
    await session.execute(update(Transaction), changes)


async def restamp_user_primary_amounts(
    session: AsyncSession, user_id: uuid.UUID
) -> dict:
    """Rewrite the user's stored primary amounts in their current currency.

    Flushes but does not commit; the caller owns the transaction.
    """
    # Rows are read from the database, not from objects this session already
    # holds, so "unchanged" is judged against what is stored.
    # Lock the owner's row until the caller commits, so a currency switch
    # committed meanwhile cannot leave rows stamped in the one read here. A
    # pending switch in this same session is flushed first, so the reload
    # sees it. Call it after `fetch_missing_today_rates`, which commits
    # unless run inside `rates_in_callers_transaction`.
    await session.flush()
    user = (
        await session.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if user is None:
        return {}
    stats = RestampStats(currency=user.primary_currency)

    await _restamp_transactions(session, stats, user_id)

    recurring = (
        await session.execute(
            select(RecurringTransaction)
            .where(RecurringTransaction.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assets = (
        await session.execute(
            select(Asset)
            .where(Asset.user_id == user_id, Asset.purchase_price.is_not(None))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()

    for rec in recurring:
        # Same date the recurring paths stamp with (`restamp_recurring_fx`).
        primary, rate = await _converted(
            session, stats, rec.amount, rec.currency, rec.start_date
        )
        if (rec.amount_primary, rec.fx_rate_used) != (primary, rate):
            rec.amount_primary, rec.fx_rate_used = primary, rate
            stats.recurring += 1

    for asset in assets:
        primary, _ = await _converted(
            session, stats, asset.purchase_price, asset.currency, asset.purchase_date
        )
        if asset.purchase_price_primary != primary:
            asset.purchase_price_primary = primary
            stats.assets += 1

    await session.flush()
    logger.info("Restamped primary amounts for user %s: %s", user_id, stats.as_dict())
    return stats.as_dict()
