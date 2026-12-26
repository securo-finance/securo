"""Read stored primary amounts in the currency of the person looking at them.

`amount_primary` is stamped in the display currency of the row's owner
(`stamp_primary_amount` reads `tx.user_id`), and the owner's rows are
restamped when they switch currency. In a shared workspace the members can
display different currencies, so the stamp of a row another member created
is in theirs, not the viewer's: adding it as it is shows R$ 1.600 as
1.600 €. Every read that sums or shows `amount_primary` to a viewer goes
through a `ViewerCurrency`, which converts the rows of owners with another
currency at the row's date and leaves every other row as stored.

The SQL expression and the per-row conversion use the same rates (the
stored USD rates closest to the row's date, crossed through USD) and the
same rounding, so a total and the rows it drills into agree to the cent.

A row already in the viewer's currency reads as its own `amount`: that is
what was charged in that currency. Converting R$ 10,03 to the owner's euros
and back gave R$ 10,06, and a US$ 300 row with a typed R$ 1.560 read
US$ 312 to a viewer in dollars (#463). A typed conversion is the truth in
the owner's currency only.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import and_, case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.core.currency import normalize_currency_code
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User

_CENT = Decimal("0.01")


def _code(currency: Optional[str]) -> str:
    return normalize_currency_code(currency) or get_settings().default_currency


def _stamp_of(user):
    """SQL: the display currency a user's rows are stamped in, as `_code`
    reads it from their preferences (`user` is a `User` alias)."""
    return func.coalesce(
        func.nullif(func.upper(user.preferences["currency_display"].as_string()), ""),
        get_settings().default_currency,
    )


def _usd_rate_on(currency, on_date):
    """SQL: the stored USD→currency rate closest to `on_date`, earlier first.

    `currency` is a code, or an SQL expression that yields one per row."""
    if isinstance(currency, str):
        if currency == "USD":
            return literal(1)
        return func.coalesce(*_usd_rate_lookups(currency, on_date))
    return case(
        (currency == "USD", literal(1)),
        else_=func.coalesce(*_usd_rate_lookups(currency, on_date)),
    )


def _usd_rate_lookups(currency, on_date):
    pair = (FxRate.base_currency == "USD", FxRate.quote_currency == currency)
    before = (
        select(FxRate.rate)
        .where(*pair, FxRate.date <= on_date)
        .order_by(FxRate.date.desc())
        .limit(1)
        .scalar_subquery()
    )
    after = (
        select(FxRate.rate)
        .where(*pair, FxRate.date > on_date)
        .order_by(FxRate.date.asc())
        .limit(1)
        .scalar_subquery()
    )
    return before, after


@dataclass
class ViewerCurrency:
    """The viewer's display currency, and whether any owner stamps in another.

    Owners are never listed: SQL finds a row owner's stamp currency through
    `users`, and Python reads it for the owners of the rows it converts.
    Listing every user who displays another currency put one id per hosted
    account into each query (#699)."""

    currency: str
    has_foreign_owners: bool = False
    _stamps: dict[uuid.UUID, str] = field(default_factory=dict, repr=False)
    _ratios: dict[tuple[str, date], Decimal] = field(default_factory=dict, repr=False)

    async def load_stamps(
        self, session: AsyncSession, owner_ids: Iterable[Optional[uuid.UUID]]
    ) -> None:
        """Read the stamp currency of these owners, in one query."""
        if not self.has_foreign_owners:
            return
        missing = {o for o in owner_ids if o is not None and o not in self._stamps}
        if not missing:
            return
        rows = await session.execute(
            select(User.id, User.preferences).where(User.id.in_(missing))
        )
        for user_id, prefs in rows.all():
            self._stamps[user_id] = _code((prefs or {}).get("currency_display"))
        for user_id in missing - self._stamps.keys():
            # A row whose owner is gone reads as stored, like a NULL owner.
            self._stamps[user_id] = self.currency

    async def stamp_currency(
        self, session: AsyncSession, owner_id: Optional[uuid.UUID]
    ) -> str:
        """The currency `owner_id`'s rows are stamped in."""
        if owner_id is None or not self.has_foreign_owners:
            return self.currency
        await self.load_stamps(session, (owner_id,))
        return self._stamps[owner_id]

    def amount(self, column=None, on_date=None):
        """SQL: `column` (a value stamped like `amount_primary`) in the
        viewer's currency. Rows of owners in the viewer's currency, and NULL
        stamps, come through unchanged.

        The owners in another currency are one uncorrelated subquery on
        `users`, which the database reads once per statement and probes per
        row; only their rows look up the owner's currency for the rate."""
        same_currency_shortcut = column is None
        column = Transaction.amount_primary if column is None else column
        if not self.has_foreign_owners:
            return column
        on_date = Transaction.date if on_date is None else on_date
        foreign_user = aliased(User)
        foreign = (
            select(foreign_user.id)
            .where(_stamp_of(foreign_user) != self.currency)
            .correlate(None)
        )
        owner = aliased(User)
        owner_stamp = (
            select(_stamp_of(owner))
            .where(owner.id == Transaction.user_id)
            .correlate_except(owner)
            .scalar_subquery()
        )
        target = _usd_rate_on(self.currency, on_date)
        source = _usd_rate_on(owner_stamp, on_date)
        # A pair with no stored rate reads 1:1, like `fx_rate_service.convert`.
        ratio = func.coalesce(target / func.nullif(source, 0), 1)
        whens = []
        if same_currency_shortcut:
            whens.append(
                (
                    and_(
                        # `convert()` normalizes the code; so does this.
                        func.upper(Transaction.currency) == self.currency,
                        Transaction.user_id.in_(foreign),
                        column.is_not(None),
                    ),
                    Transaction.amount,
                )
            )
        whens.append(
            (Transaction.user_id.in_(foreign), func.round(column * ratio, 2))
        )
        return case(*whens, else_=column)

    async def ratio(
        self, session: AsyncSession, owner_id: Optional[uuid.UUID], on_date: date
    ) -> Decimal:
        """Stamp currency → viewer currency for one owner's row on a date."""
        source = await self.stamp_currency(session, owner_id)
        if source == self.currency:
            return Decimal("1")
        key = (source, on_date)
        if key not in self._ratios:
            target_rate = await _usd_rate(session, self.currency, on_date)
            source_rate = await _usd_rate(session, source, on_date)
            if target_rate is None or not source_rate:
                self._ratios[key] = Decimal("1")
            else:
                self._ratios[key] = Decimal(str(target_rate)) / Decimal(str(source_rate))
        return self._ratios[key]

    async def has_rate(
        self, session: AsyncSession, owner_id: Optional[uuid.UUID], on_date: date
    ) -> bool:
        """Whether a stored rate links the owner's stamp currency to the
        viewer's on a date; without one, `ratio` falls back to 1."""
        source = await self.stamp_currency(session, owner_id)
        if source == self.currency:
            return True
        target_rate = await _usd_rate(session, self.currency, on_date)
        source_rate = await _usd_rate(session, source, on_date)
        return target_rate is not None and bool(source_rate)

    async def convert(
        self,
        session: AsyncSession,
        owner_id: Optional[uuid.UUID],
        value,
        on_date: date,
        *,
        currency: Optional[str] = None,
        amount=None,
    ) -> Optional[Decimal]:
        """One stamped value of `owner_id`'s row, in the viewer's currency.

        Pass the row's `currency` and `amount` with its `amount_primary`: a
        row already in the viewer's currency then reads as its own amount,
        like `amount()` does in SQL (see the module docstring)."""
        if value is None:
            return None
        value = Decimal(str(value))
        if await self.stamp_currency(session, owner_id) == self.currency:
            return value
        if (
            amount is not None
            and currency is not None
            and _code(currency) == self.currency
        ):
            return Decimal(str(amount)).quantize(_CENT, rounding=ROUND_HALF_UP)
        ratio = await self.ratio(session, owner_id, on_date)
        return (value * ratio).quantize(_CENT, rounding=ROUND_HALF_UP)


async def _usd_rate(session: AsyncSession, currency: str, on_date: date) -> Optional[Decimal]:
    if currency == "USD":
        return Decimal("1")
    return await session.scalar(select(_usd_rate_on(currency, on_date)))


async def viewer_currency(
    session: AsyncSession, currency: Optional[str]
) -> ViewerCurrency:
    """Build the conversion for a viewer who displays `currency`.

    The rows a viewer reaches (a shared workspace, a group share from
    someone else's workspace, a former member's history) can belong to any
    user, so the only question asked here is whether anyone displays
    another currency: when nobody does, every stamp reads as stored and
    `amount()` stays the plain column.
    """
    currency = _code(currency)
    anyone = select(User.id).where(_stamp_of(User) != currency).exists()
    return ViewerCurrency(
        currency=currency,
        has_foreign_owners=bool(await session.scalar(select(anyone))),
    )
