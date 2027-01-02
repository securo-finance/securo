"""A synced holding whose quote stopped moving takes its broker's value (ADR 0107).

Yahoo keeps answering the last close of a listing nobody trades. When such a
quote is far from what the broker reports for the same units, the broker's
figure is the price in use. The linked ticker stays, and so does the quote:
both are remembered in ``external_metadata``, so a sync can weigh a new broker
value against the quote without asking the market.

Every write of ``last_price`` from a quote goes through ``price_in_use``, so
the sync, the daily refresh and a manual one reach the same price.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import NamedTuple, Optional

from app.core.app_clock import app_today
from app.models.asset import (
    ASSET_PRICE_DECIMALS,
    PROVIDER_UNIT_VALUE_METADATA_KEY,
    PROVIDER_UNITS_METADATA_KEY,
    PROVIDER_VALUE_DATE_METADATA_KEY,
    PROVIDER_VALUE_METADATA_KEY,
    STALLED_QUOTE_METADATA_KEY,
    Asset,
)
from app.providers.market_price import same_price
from app.schemas.asset import QuoteActivity

# How old the broker's value may be, by its own date, to replace a quote.
BROKER_VALUE_MAX_AGE_DAYS = 7
# How far the quote must be from the broker's value, as a share of that value.
MIN_DIVERGENCE = Decimal("0.10")

_STEP = Decimal(1).scaleb(-ASSET_PRICE_DECIMALS)
# `assets.last_price` is Numeric(18, 6): 12 integer digits.
_MAX_PRICE = Decimal(10) ** 12 - _STEP


class BrokerValue(NamedTuple):
    """What the broker says one unit is worth, and the day it says so for."""

    price: Decimal
    on: date


class StalledQuote(NamedTuple):
    quote: Decimal
    since: date
    # Set while the broker's value is the price in use.
    broker: Optional[BrokerValue]


def _price(raw: object) -> Decimal:
    price = Decimal(str(raw))
    if not price.is_finite() or not 0 < price <= _MAX_PRICE:
        raise ValueError(f"not a price: {raw!r}")
    return price


def read(asset: Asset) -> Optional[StalledQuote]:
    """The stalled quote remembered for a holding, or None."""
    raw = (asset.external_metadata or {}).get(STALLED_QUOTE_METADATA_KEY)
    if not isinstance(raw, dict):
        return None
    try:
        broker = (
            BrokerValue(_price(raw["price"]), date.fromisoformat(raw["value_date"]))
            if raw.get("price") is not None
            else None
        )
        return StalledQuote(_price(raw["quote"]), date.fromisoformat(raw["since"]), broker)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def in_use(asset: Asset) -> Optional[StalledQuote]:
    """The stalled quote, only while the broker's value replaces it."""
    if asset.valuation_method != "market_price":
        return None
    held = read(asset)
    return held if held is not None and held.broker is not None else None


def clear(asset: Asset) -> None:
    _store(asset, None)


def _store(asset: Asset, held: Optional[StalledQuote]) -> None:
    metadata = asset.external_metadata or {}
    if held is None:
        if STALLED_QUOTE_METADATA_KEY in metadata:
            kept = {k: v for k, v in metadata.items() if k != STALLED_QUOTE_METADATA_KEY}
            asset.external_metadata = kept or None
        return
    entry = {"quote": str(held.quote), "since": held.since.isoformat()}
    if held.broker is not None:
        entry |= {"price": str(held.broker.price), "value_date": held.broker.on.isoformat()}
    # A new dict, so the JSON column registers the change.
    asset.external_metadata = {**metadata, STALLED_QUOTE_METADATA_KEY: entry}


def unit_value_entry(
    value: Optional[Decimal], units: Optional[Decimal], currency: str, on: Optional[date]
) -> Optional[dict[str, str]]:
    """The broker's value per unit as the sync stores it, or None if unusable."""
    if value is None or units is None or on is None or value <= 0 or units <= 0:
        return None
    try:
        price = _price(_price(Decimal(str(value)) / Decimal(str(units))).quantize(_STEP))
    except (ValueError, ArithmeticError):
        return None
    return {"price": str(price), "currency": currency, "on": on.isoformat()}


def retain_unit_value(asset: Asset) -> None:
    """Before a first link: the unit value of a holding synced before it was stored.

    Such a holding is still valued by its broker, so its snapshot's value, its
    units and its currency all come from the same report.
    """
    metadata = asset.external_metadata or {}
    if (
        asset.connection_id is None
        or asset.valuation_method == "market_price"
        or PROVIDER_UNIT_VALUE_METADATA_KEY in metadata
    ):
        return
    try:
        entry = unit_value_entry(
            Decimal(str(metadata[PROVIDER_VALUE_METADATA_KEY])),
            Decimal(str(metadata.get(PROVIDER_UNITS_METADATA_KEY, asset.units))),
            asset.currency,
            date.fromisoformat(metadata[PROVIDER_VALUE_DATE_METADATA_KEY]),
        )
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return
    if entry is not None:
        asset.external_metadata = {**metadata, PROVIDER_UNIT_VALUE_METADATA_KEY: entry}


def _broker_value(asset: Asset, today: Optional[date] = None) -> Optional[BrokerValue]:
    """The broker's latest value per unit, if it can stand in for a quote."""
    raw = (asset.external_metadata or {}).get(PROVIDER_UNIT_VALUE_METADATA_KEY)
    if asset.connection_id is None or not isinstance(raw, dict):
        return None
    try:
        value = BrokerValue(_price(raw["price"]), date.fromisoformat(raw["on"]))
        currency = str(raw["currency"])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    if currency.upper() != (asset.currency or "").upper():
        return None
    today = today or app_today()
    # A broker's calendar can be a day ahead of the app's.
    if not today - timedelta(days=BROKER_VALUE_MAX_AGE_DAYS) <= value.on <= today + timedelta(days=1):
        return None
    return value


def price_in_use(
    asset: Asset, quote: Decimal, activity: QuoteActivity, *, today: Optional[date] = None
) -> Decimal:
    """The price ``asset`` is worth per unit, given the market's latest answer.

    Remembers or forgets the stalled quote on the way. Once the broker's value
    is in use only the market moving ends it: neither a gap that closes nor a
    broker value that ages brings the stalled quote back. ``today`` is the date in
    the holding's workspace, for the sweep, which runs outside any.
    """
    known = answer = quote.quantize(_STEP)
    held = read(asset)
    if held is not None:
        if same_price(held.quote, known):
            known = held.quote
        else:
            held = None
    # No activity known (a source without volume) says nothing new about a
    # quote already seen stalled at this same price.
    since = activity.stalled_since or (held.since if held is not None else None)
    if activity.traded or since is None or (asset.connection_id is None and held is None):
        clear(asset)
        return quote

    in_place = held.broker if held is not None else None
    latest = _broker_value(asset, today)
    if in_place is not None:
        broker = latest if latest is not None and latest.on >= in_place.on else in_place
    # Either of two equal answers may reach the line, so which came first
    # doesn't decide.
    elif latest is not None and any(
        abs(price - latest.price) >= MIN_DIVERGENCE * latest.price for price in (known, answer)
    ):
        broker = latest
    else:
        broker = None
    _store(asset, StalledQuote(known, since, broker))
    return broker.price if broker is not None else quote


def reprice_after_sync(asset: Asset) -> None:
    """Weigh the broker value a sync just stored against the remembered quote."""
    held = read(asset)
    if held is not None and asset.valuation_method == "market_price":
        asset.last_price = price_in_use(asset, held.quote, QuoteActivity())
