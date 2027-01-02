"""Market-price data providers (stocks, ETFs, crypto, funds).

Asset valuation from a live public quote — the user enters a ticker and
quantity, the provider returns the price, and Securo tracks the value
over time. This is deliberately separate from `BankProvider`: there's no
per-user authentication and no accounts/transactions, just a symbol
lookup backed by a public data source (Yahoo Finance today).

Why a thin abstraction: swapping Yahoo out (for Stooq, Alpha Vantage,
CoinGecko, or a user-chosen source) is a realistic future, and keeping
the asset service off the concrete provider makes those swaps non-events.

Calls to Yahoo go through ``market_data_guard``: a cache shared by every
workspace (keyed by the public symbol only) and an instance-wide throttle,
because all workspaces of an instance reach Yahoo from the same address.

yfinance usage notes (checked against v1.8.0, the version in ``uv.lock``):
  * ``yfinance.Search(query, max_results=..., news_count=..., enable_fuzzy_query=...)``
    returns a ``.quotes`` list of dicts with keys like ``symbol``, ``shortname``,
    ``longname``, ``exchange``, ``exchDisp``, ``quoteType``.
  * ``yfinance.Ticker(symbol).fast_info`` exposes camelCase keys —
    ``lastPrice``, ``previousClose``, ``currency``, ``exchange``, ``quoteType``.
    snake_case keys are silently accepted too, but camelCase is the public API.
  * ``yf.config.network.retries`` enables transient-error retries (exponential
    backoff). Set once at module import so both Search and Ticker benefit.
  * ``YFRateLimitError`` is raised when Yahoo rate-limits us — we surface it
    so the caller can decide (UI toast vs. scheduled-task skip). yfinance
    re-raises it even while ``yf.config.debug.hide_exceptions`` (on by
    default) swallows other errors.
  * ``yf.download`` makes one HTTP request per ticker (a loop over
    ``_download_one`` in ``yfinance/multi.py``), not one per batch.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, NamedTuple, Optional

from app.providers import market_data_guard
from app.providers.favicon import favicon_url_for
from app.schemas.asset import MarketSymbolMatch, MarketSymbolQuote, QuoteActivity

logger = logging.getLogger(__name__)


class LatestClose(NamedTuple):
    """A symbol's latest price and the trading day it closed on.

    ``on`` is None when the provider can't say which day the price is from.
    ``split_on`` is the day of a split the source lists after ``on``: before
    the market opens on a split's day, the latest close is the day before's,
    already divided by it.
    """

    price: Decimal
    on: Optional[date]
    split_on: Optional[date] = None
    activity: QuoteActivity = QuoteActivity()

    @property
    def units_on(self) -> Optional[date]:
        """The day whose units the price is quoted in: its own, or the split's."""
        return self.split_on or self.on


# Yahoo Finance occasionally reports prices in minor units (pence, cents).
# These are not valid ISO 4217 codes and, if kept raw, produce 100x-wrong
# valuations. Same table Sure uses (see app/models/provider/yahoo_finance.rb).
_MINOR_UNIT_CURRENCIES: dict[str, tuple[str, float]] = {
    "GBp": ("GBP", 0.01),  # British pence → pounds (e.g. IITU.L)
    "ZAc": ("ZAR", 0.01),  # South African cents → rand (e.g. JSE.JO)
    "ILA": ("ILS", 0.01),  # Israeli agorot → shekels (e.g. TEVA.TA)
}

# Exchange suffixes whose tickers Yahoo may quote in one of the minor units above.
_MINOR_UNIT_SUFFIXES = (".L", ".JO", ".TA")

# Entries under older kinds may still contain TASE closes in agorot, or lack a
# later split, the price's day, or whether the quote still moves.
_CLOSE_CACHE_KIND = "close_v4"
_QUOTE_CACHE_KIND = "price_v3"

# Complete sessions without a trade or a price change that make a quote stalled.
STALLED_SESSIONS = 5

# Yahoo's daily rows are 32-bit floats (62.040001) while a single quote is the
# exact price (62.04), about one part in ten million apart.
_SAME_PRICE_SHARE = Decimal("5E-7")
_SAME_PRICE_STEP = Decimal("0.000001")


def same_price(a: Decimal, b: Decimal) -> bool:
    """Whether two answers are one price, told apart only by float noise."""
    return abs(a - b) <= max(_SAME_PRICE_STEP, _SAME_PRICE_SHARE * abs(a))


class DailyCloses(NamedTuple):
    """A symbol's daily closes as they were quoted each day, and their currency.

    ``closes`` is ascending by day, one per trading day. The prices are not
    adjusted for any split after their day (see ``AssetValue.price``), and
    minor units (pence, cents) are already converted to the major one.
    """

    currency: str
    closes: list[tuple[date, Decimal]]
    # The source's splits as (day, ratio): 2 for a 2-for-1, 0.1 for 1-for-10.
    splits: list[tuple[date, Decimal]] = []


def unadjust_for_splits(
    closes: list[tuple[date, Decimal]], splits: list[tuple[date, Decimal]]
) -> list[tuple[date, Decimal]]:
    """Turn split-adjusted closes back into the prices quoted on each day.

    Yahoo divides every close before a split by its ratio (a 2-for-1 split is
    a ratio of 2, a 1-for-10 reverse split 0.1). The close on a split's own
    day is already in the new units, so a day is multiplied back by the
    ratios of the splits strictly after it.
    """
    ordered = sorted((d, r) for d, r in splits if r > 0)
    out: list[tuple[date, Decimal]] = []
    for day, price in closes:
        factor = Decimal(1)
        for split_day, ratio in ordered:
            if split_day > day:
                factor *= ratio
        out.append((day, price * factor))
    return out


def _daily_closes_to_cache(value: DailyCloses) -> dict:
    return {
        "currency": value.currency,
        "closes": [[d.isoformat(), str(p)] for d, p in value.closes],
        "splits": [[d.isoformat(), str(r)] for d, r in value.splits],
    }


def _daily_closes_from_cache(raw: object) -> Optional[DailyCloses]:
    if not isinstance(raw, dict) or not isinstance(raw.get("currency"), str):
        return None
    try:
        closes = [(date.fromisoformat(d), Decimal(p)) for d, p in raw.get("closes") or []]
        splits = [(date.fromisoformat(d), Decimal(r)) for d, r in raw.get("splits") or []]
    except (TypeError, ValueError, ArithmeticError):
        return None
    if any(not p.is_finite() for _, p in closes) or any(not r.is_finite() or r <= 0 for _, r in splits):
        return None
    return DailyCloses(raw["currency"], closes, splits)


def _close_to_cache(close: LatestClose) -> dict:
    return {
        "price": str(close.price),
        "on": close.on.isoformat() if close.on else None,
        "split_on": close.split_on.isoformat() if close.split_on else None,
        **_activity_to_cache(close.activity),
    }


def _activity_to_cache(activity: QuoteActivity) -> dict:
    since = activity.stalled_since
    return {"stalled_since": since.isoformat() if since else None, "traded": activity.traded}


def _activity_from_cache(raw: dict) -> QuoteActivity:
    """The cached activity, unknown when it can't be read."""
    try:
        since = date.fromisoformat(raw["stalled_since"]) if raw.get("stalled_since") else None
    except (TypeError, ValueError):
        return QuoteActivity()
    return QuoteActivity(since, raw.get("traded") is True)


def _close_from_cache(raw: object) -> Optional[LatestClose]:
    """A cached close, or ``None`` for a miss or anything unreadable."""
    if not isinstance(raw, dict):
        return None
    try:
        price = Decimal(raw["price"])
        on = date.fromisoformat(raw["on"]) if raw.get("on") else None
        split_on = date.fromisoformat(raw["split_on"]) if raw.get("split_on") else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    if not price.is_finite():
        return None
    return LatestClose(price, on, split_on, _activity_from_cache(raw))


def _normalize_currency_and_price(currency: str, price: float) -> tuple[str, float]:
    conv = _MINOR_UNIT_CURRENCIES.get(currency)
    if conv is None:
        return currency, price
    code, multiplier = conv
    return code, price * multiplier


class MarketPriceProviderError(Exception):
    """Provider-level failure — propagated so callers can return a useful error."""


class MarketPriceRateLimitedError(MarketPriceProviderError):
    """Upstream (Yahoo) rate-limited us. Caller should back off, not crash."""


class MarketPriceProvider(ABC):
    """Abstract interface for looking up tradable symbols and their prices."""

    name: str = "abstract"

    @abstractmethod
    async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
        """Return ticker suggestions matching the user's query."""

    @abstractmethod
    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        """Return the latest price for a single symbol, or None if unknown."""

    async def get_quotes(self, symbols: list[str]) -> dict[str, Optional[MarketSymbolQuote]]:
        """Batch variant — default is a sequential get_quote loop.

        Subclasses may override with a true bulk endpoint. Stays sequential
        by default so we don't accidentally thunder-herd the upstream API.
        """
        out: dict[str, Optional[MarketSymbolQuote]] = {}
        for sym in symbols:
            out[sym] = await self.get_quote(sym)
        return out

    async def get_latest_prices(self, symbols: list[str]) -> dict[str, Optional[Decimal]]:
        """Batch-fetch only the latest price for each symbol.

        Lighter than `get_quotes`: scheduled refresh doesn't need name,
        exchange, or quote_type — just the number. Subclasses should
        implement this with a true bulk endpoint (one HTTP request)
        whenever possible; the default here is a safe sequential fallback
        so the interface stays compatible with simpler providers.
        """
        out: dict[str, Optional[Decimal]] = {}
        for sym in symbols:
            key = sym.strip().upper()
            if not key:
                continue
            quote = await self.get_quote(key)
            if quote is None or quote.price is None:
                out[key] = None
            else:
                out[key] = Decimal(str(quote.price))
        return out

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        """`get_latest_prices` with the trading day each price closed on.

        The refresh stores each price on its day, and uses the day to tell a
        close from before a recorded split. The default doesn't know the day.
        """
        prices = await self.get_latest_prices(symbols)
        return {s: LatestClose(p, None) if p is not None else None for s, p in prices.items()}

    async def get_daily_closes(self, symbol: str, start: date, end: date) -> Optional[DailyCloses]:
        """Daily closes from ``start`` to ``end`` (inclusive), as quoted each day.

        None when the source has no history for the symbol. The default
        provider has none.
        """
        return None

    def has_daily_closes(self, symbol: str) -> bool:
        """Whether ``get_daily_closes`` can answer for this kind of symbol."""
        return False


class YFinanceProvider(MarketPriceProvider):
    """Yahoo Finance provider backed by the ``yfinance`` Python library.

    ``yfinance`` is synchronous and hits Yahoo's HTTP endpoints internally,
    so every call is wrapped in ``asyncio.to_thread`` to keep the FastAPI
    event loop responsive.
    """

    name = "yfinance"

    # How many transient-network retries yfinance should perform internally.
    # yfinance uses exponential backoff (1s, 2s, 4s...) so 2 retries adds at
    # most ~3s to any call — cheap enough to keep defaults sane.
    _RETRIES = 2

    def __init__(self) -> None:
        # Imported lazily so a broken or missing yfinance install only hits
        # the market-price code paths — the rest of Securo keeps booting.
        import yfinance as yf

        # Global config singleton — the canonical knob in yfinance 1.x.
        # Wrap in try/except because older versions use a different shape.
        try:
            yf.config.network.retries = self._RETRIES
        except AttributeError:
            pass

    async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
        q = (query or "").strip()
        if not q:
            return []
        raw = await market_data_guard.cached(
            "search",
            f"{limit}:{q.casefold()}",
            market_data_guard.SEARCH_TTL_SECONDS,
            lambda: self._call_upstream(self._search_sync, q, limit),
        )
        matches: list[MarketSymbolMatch] = []
        for quote in raw or []:
            symbol = quote.get("symbol")
            if not symbol:
                continue
            matches.append(
                MarketSymbolMatch(
                    symbol=symbol,
                    # Yahoo's search result uses lowercase `longname`/`shortname`
                    # (not the camelCase the rest of yfinance uses).
                    name=quote.get("longname") or quote.get("shortname"),
                    exchange=quote.get("exchDisp") or quote.get("exchange"),
                    quote_type=(quote.get("quoteType") or "").upper() or None,
                )
            )
        return matches

    async def _call_upstream(self, fn, *args):
        """Run one blocking yfinance call under the instance-wide throttle.

        No free slot, or Yahoo cooling down after a 429, raises the same
        rate-limit error a 429 does, so routes answer "try again" and never
        a 500. A 429 from Yahoo starts that cooldown for every caller.
        """
        if not await market_data_guard.take_call_slot():
            raise MarketPriceRateLimitedError("Market data calls are throttled; try again shortly")
        try:
            return await asyncio.to_thread(fn, *args)
        except MarketPriceRateLimitedError:
            await market_data_guard.start_cooldown()
            raise

    # Tickers per `yf.download` call. yfinance still fetches them one HTTP
    # request each; the chunk only bounds how much one failed call loses.
    _BATCH_CHUNK_SIZE = 100

    async def get_latest_prices(self, symbols: list[str]) -> dict[str, Optional[Decimal]]:
        """Latest close per ticker via ``yfinance.download``.

        ``download`` costs one HTTP request per ticker, the same count as
        looping ``get_quote``'s price lookup, but skips the ``info`` fetch
        and the per-call overhead. The tradeoff: ``download`` returns
        prices only (no currency/name/etc.).
        That's fine here because ``Asset.currency`` is already cached from
        creation time; we just update the price and let ``current_value``
        recompute from ``units × last_price``.

        Note on minor-unit currencies (GBp, ZAc, ILA on LSE/JSE/TASE):
        ``download`` returns the raw pence/cents/agorot close, so ``*.L`` /
        ``*.JO`` / ``*.TA`` tickers get a follow-up ``fast_info.currency``
        lookup and are scaled ×0.01 to match the GBP/ZAR/ILS normalization
        ``get_quote`` applies at creation.
        If that lookup fails for a ticker its price is returned as ``None``
        rather than raw, so the caller falls back to ``get_quote``.
        """
        closes = await self.get_latest_closes(symbols)
        return {s: c.price if c is not None else None for s, c in closes.items()}

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        """The batch download behind `get_latest_prices`, keeping each close's day."""
        if not symbols:
            return {}
        unique = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
        if not unique:
            return {}

        out: dict[str, Optional[LatestClose]] = {s: None for s in unique}
        # The scheduled sweep asks once per workspace, and every workspace
        # holding the same ticker would otherwise download it again. A close
        # is public and the same for everyone, so it is shared through the
        # cache for as long as a quote is.
        missing: list[str] = []
        for sym in unique:
            hit = _close_from_cache(await market_data_guard.read(_CLOSE_CACHE_KIND, sym))
            if hit is None:
                missing.append(sym)
            else:
                out[sym] = hit
        if not missing:
            return out

        refused = False
        if await market_data_guard.cooling_down():
            # Yahoo refused a moment ago: the cached closes are the answer
            # and the rest waits for the next run instead of asking again.
            missing = []
            refused = True
        for i in range(0, len(missing), self._BATCH_CHUNK_SIZE):
            chunk = missing[i : i + self._BATCH_CHUNK_SIZE]
            if not await market_data_guard.take_call_slot():
                # The instance is out of call slots: a batch must not go
                # around the throttle every other caller waits on.
                refused = True
                break
            try:
                chunk_prices, chunk_refused = await asyncio.to_thread(
                    self._download_closes_sync, chunk
                )
            except (_rate_limit_exception_types() + (MarketPriceRateLimitedError,)):
                await market_data_guard.start_cooldown()
                refused = True
                break

            # Tickers `yf.download` could not price at all. A symbol dropped
            # further down for an unknown minor unit is not one of these: it
            # did answer, so it says nothing about Yahoo refusing.
            unanswered = [s for s, p in chunk_prices.items() if p is None]

            # Normalize minor-unit prices (GBp → GBP, ZAc → ZAR, ILA → ILS,
            # all ×0.01). yf.download returns raw pence/cents/agorot for
            # LSE/JSE/TASE tickers without a currency tag; we fetch
            # fast_info.currency only for the tickers that actually need it
            # (*.L, *.JO and *.TA suffixes) to keep the extra round-trips
            # minimal.
            candidates = [
                s for s, p in chunk_prices.items()
                if p is not None and s.endswith(_MINOR_UNIT_SUFFIXES)
            ]
            if chunk_refused and candidates:
                # `_get_currencies_sync` talks to Yahoo by itself, outside the
                # throttle and the cooldown, so right after a refusal it would
                # send one uncooled request per minor-unit ticker in the batch
                # — up to a hundred. The closes cannot be scaled without their
                # currency, so they are dropped here and fall back to
                # `get_quote`, whose first call hits the cooldown started below.
                for sym in candidates:
                    chunk_prices[sym] = None
            elif candidates:
                try:
                    currencies = await asyncio.to_thread(
                        self._get_currencies_sync, candidates
                    )
                except Exception as e:  # pragma: no cover (upstream flakiness, not logic)
                    logger.warning(
                        "minor-unit currency check failed for %s: %s", candidates, e
                    )
                    currencies = {}
                for sym in candidates:
                    currency = currencies.get(sym)
                    if not currency:
                        # Unit unknown: a raw pence/cents close could be
                        # 100× off, so drop it and let the caller fall back
                        # to ``get_quote``, which normalizes on its own.
                        chunk_prices[sym] = None
                        continue
                    conv = _MINOR_UNIT_CURRENCIES.get(currency)
                    close = chunk_prices[sym]
                    if conv is not None and close is not None:
                        chunk_prices[sym] = close._replace(price=close.price * Decimal(str(conv[1])))

            # The closes that did come back are part of the answer as soon as
            # they arrive: a refusal found below must not take them back.
            out.update(chunk_prices)
            for sym, close in chunk_prices.items():
                if close is not None:
                    await market_data_guard.write(
                        _CLOSE_CACHE_KIND, sym, _close_to_cache(close),
                        market_data_guard.PRICE_TTL_SECONDS,
                    )

            if chunk_refused:
                # The batch itself reported a 429 for one of its tickers. The
                # frame cannot say which, and asking again may well succeed —
                # the block lifts between calls as often as not — so the
                # cooldown starts from what the batch said instead of waiting
                # for the probe to reproduce it.
                await market_data_guard.start_cooldown()
                refused = True
                break

            if unanswered:
                # `yf.download` records a per-ticker failure instead of
                # raising it, so a rate limit inside the batch never reaches
                # the handler above — and it can sit next to tickers that did
                # answer, which a whole-chunk check would never look at. Every
                # unanswered ticker is probed until one refuses: a delisted
                # ticker answering without a price says nothing about the next
                # one, whose 429 is hidden the same way. Probing stops at the
                # first refusal, so the extra calls only happen while Yahoo is
                # still answering them.
                for symbol in unanswered:
                    try:
                        await self._call_upstream(self._price_sync, symbol)
                    except MarketPriceRateLimitedError:
                        refused = True
                        break
                if refused:
                    break

        if refused:
            # A refusal partway through must not throw away the chunks that
            # already answered: the caller commits what came in and lets the
            # remaining tickers (still None here) fall back per holding, where
            # the cooldown stops them at the first call. Only a batch that got
            # nothing at all is worth raising for.
            if all(price is None for price in out.values()):
                raise MarketPriceRateLimitedError(
                    "Yahoo Finance rate-limited the batch price download"
                )
        return out

    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        sym = (symbol or "").strip().upper()
        if not sym:
            return None
        raw = await market_data_guard.cached(
            _QUOTE_CACHE_KIND,
            sym,
            market_data_guard.PRICE_TTL_SECONDS,
            lambda: self._price_for_cache(sym),
        )
        if raw is None:
            return None
        price = raw.get("price")
        currency = raw.get("currency")
        if price is None or not currency:
            return None
        # The name and website only matter for display; a throttled or
        # failed lookup still returns the price.
        try:
            info = await market_data_guard.cached(
                "info",
                sym,
                market_data_guard.INFO_TTL_SECONDS,
                lambda: self._call_upstream(self._info_sync, sym),
            )
        except MarketPriceRateLimitedError:
            info = None
        info = info or {}
        quote_type = raw.get("quote_type") or info.get("quote_type")
        normalized_currency, normalized_price = _normalize_currency_and_price(
            currency, float(price)
        )
        return MarketSymbolQuote(
            symbol=sym,
            name=info.get("name"),
            exchange=raw.get("exchange"),
            currency=normalized_currency,
            price=normalized_price,
            price_on=date.fromisoformat(raw["price_on"]) if raw.get("price_on") else None,
            split_on=date.fromisoformat(raw["split_on"]) if raw.get("split_on") else None,
            quote_type=quote_type,
            logo_url=_logo_url_for(info.get("website")),
            activity=_activity_from_cache(raw),
        )

    async def get_daily_closes(self, symbol: str, start: date, end: date) -> Optional[DailyCloses]:
        """One ``history`` request through today, shared by every workspace.

        The request runs to today, whatever ``end`` is, because a split after
        ``end`` still changes how Yahoo reports the closes before it, and it
        starts on 1 January of ``start``'s year, so holdings of one symbol
        bought in the same year share it. It is cached by symbol and range
        only, never by workspace.
        """
        from app.core.app_clock import app_today

        sym = (symbol or "").strip().upper()
        today = app_today()
        if not sym or start > end or start > today:
            return None
        year_start = date(start.year, 1, 1)
        raw = await market_data_guard.cached(
            "history",
            f"{sym}:{year_start.isoformat()}:{today.isoformat()}",
            market_data_guard.INFO_TTL_SECONDS,
            lambda: self._history_for_cache(sym, year_start, today),
        )
        history = _daily_closes_from_cache(raw)
        if history is None:
            return None
        return history._replace(closes=[(d, p) for d, p in history.closes if start <= d <= end])

    def has_daily_closes(self, symbol: str) -> bool:
        return bool((symbol or "").strip())

    async def _history_for_cache(self, symbol: str, start: date, today: date) -> Optional[dict]:
        history = await self._call_upstream(self._history_sync, symbol, start, today)
        return _daily_closes_to_cache(history) if history is not None else None

    async def _price_for_cache(self, symbol: str) -> Optional[dict]:
        """The price payload, or ``None`` when it cannot be used.

        ``cached`` does not store ``None``, so a quote Yahoo answered with no
        price (``lastPrice`` and ``previousClose`` both empty) is retried on
        the next request instead of pinning a 404 on the symbol for the whole
        price TTL.
        """
        raw = await self._call_upstream(self._price_sync, symbol)
        if not raw or raw.get("price") is None or not raw.get("currency"):
            return None
        return raw

    # ---- sync helpers (called via asyncio.to_thread) ----

    @staticmethod
    def _search_sync(query: str, limit: int) -> Optional[list[dict]]:
        import yfinance as yf

        try:
            # Search signature (yfinance 1.3.x): Search(query, max_results=8,
            # news_count=8, lists_count=8, include_cb=True, enable_fuzzy_query=False,
            # session=None, timeout=30, raise_errors=True). We turn news off and
            # let errors propagate so we can log them.
            result = yf.Search(
                query,
                max_results=limit,
                news_count=0,
                enable_fuzzy_query=True,
                raise_errors=False,
            )
            quotes = getattr(result, "quotes", None)
            response = getattr(result, "response", None)
            if isinstance(quotes, list):
                if not quotes and not response:
                    # yfinance hides a JSON decode failure (``hide_exceptions``
                    # is on by default) and leaves its response empty instead
                    # of raising. That is a failed search, not "no matches",
                    # so it must not be cached as one for the whole search TTL.
                    logger.warning("yfinance search returned no payload for %r", query)
                    return None
                return quotes
            # Defensive fallback for any future shape drift.
            return list((response or {}).get("quotes") or [])
        except _rate_limit_exception_types():
            raise MarketPriceRateLimitedError("Yahoo Finance rate-limited the search")
        except Exception as e:  # pragma: no cover (upstream flakiness, not logic)
            logger.warning("yfinance search failed for %r: %s", query, e)
            # None, not [], so a failure is not cached as "no matches".
            return None

    @staticmethod
    def _get_currencies_sync(symbols: list[str]) -> dict[str, Optional[str]]:
        """Return ``fast_info.currency`` for each symbol.

        Used by ``get_latest_prices`` to identify minor-unit tickers (GBp,
        ZAc, ILA) after a ``yf.download`` batch, which returns raw prices
        without currency metadata. Only called for the small subset of
        tickers whose exchange suffix suggests a minor-unit quote (``*.L``,
        ``*.JO``, ``*.TA``).
        """
        import yfinance as yf

        out: dict[str, Optional[str]] = {}
        for sym in symbols:
            try:
                currency = _fast_info_value(yf.Ticker(sym).fast_info, "currency")
                out[sym] = str(currency) if currency is not None else None
            except Exception:
                out[sym] = None
        return out

    @staticmethod
    def _download_closes_sync(
        symbols: list[str],
    ) -> tuple[dict[str, Optional[LatestClose]], bool]:
        """Run ``yf.download`` and extract the last close per symbol, with its day.

        ``yf.download`` returns a pandas DataFrame with (symbol, field)
        MultiIndex columns, one symbol or many. The last
        row is today's once the market has ticked, and the previous trading
        day before it opens. The period is a year, in the same request per
        ticker, so a quote that stopped moving is dated from the same rows
        `_price_sync` reads.

        The boolean says whether the batch recorded a Yahoo rate limit for
        any of its tickers. It is a return value and not an exception
        because the tickers this call did price are worth keeping, and only
        the caller knows how to stop there.
        """
        import pandas as pd
        import yfinance as yf

        out: dict[str, Optional[LatestClose]] = {s: None for s in symbols}
        if not symbols:
            return out, False

        yf_logger = logging.getLogger("yfinance")
        capture = _BatchRateLimitCapture()
        yf_logger.addHandler(capture)
        try:
            df = yf.download(
                tickers=symbols,
                period="1y",
                interval="1d",
                progress=False,
                # We're already inside asyncio.to_thread; disable yfinance's
                # own threading to avoid nested pools fighting each other.
                threads=False,
                auto_adjust=False,
                # The splits come in the same response, one dated after the
                # last close included.
                actions=True,
                group_by="ticker",
                # `download` has no ``raise_errors`` argument: it catches each
                # ticker's failure itself and returns an empty frame for it.
                # A rate limit it does raise is re-raised below; the ones it
                # swallows only reach the caller through its log, which the
                # handler around this call captures.
            )
        except _rate_limit_exception_types():
            raise MarketPriceRateLimitedError(
                "Yahoo Finance rate-limited the batch price download"
            )
        except Exception as e:  # pragma: no cover (upstream flakiness)
            logger.warning("yfinance batch download failed for %d symbols: %s", len(symbols), e)
            return out, capture.rate_limited
        finally:
            yf_logger.removeHandler(capture)

        rate_limited = capture.rate_limited
        if df is None or df.empty:
            return out, rate_limited

        # With group_by="ticker" the columns are a (sym, field) MultiIndex,
        # for a single ticker too (``multi_level_index`` defaults to True).
        # Flat columns are still read, for a yfinance that drops the level.
        if not isinstance(df.columns, pd.MultiIndex):
            if len(symbols) == 1 and "Close" in df.columns:
                out[symbols[0]] = _latest_close(df)
            return out, rate_limited

        level0 = set(df.columns.get_level_values(0))
        for sym in symbols:
            if sym not in level0:
                continue
            try:
                sym_df = df[sym]
            except KeyError:
                continue
            out[sym] = _latest_close(sym_df)
        return out, rate_limited

    @staticmethod
    def _history_sync(symbol: str, start: date, today: date) -> Optional[DailyCloses]:
        """Daily closes and splits from ``start`` through ``today``, un-split.

        ``auto_adjust=False`` keeps dividends out of ``Close``; Yahoo still
        adjusts it for splits, which ``unadjust_for_splits`` takes back out
        with the ``Stock Splits`` column of the same frame.
        """
        import pandas as pd
        import yfinance as yf

        try:
            ticker = yf.Ticker(symbol)
            df = ticker.history(
                start=start.isoformat(),
                end=(today + timedelta(days=1)).isoformat(),
                interval="1d",
                auto_adjust=False,
                actions=True,
                raise_errors=True,
            )
            metadata = ticker.get_history_metadata() or {}
        except _rate_limit_exception_types():
            raise MarketPriceRateLimitedError(
                f"Yahoo Finance rate-limited the price history of {symbol}"
            )
        except Exception as e:
            logger.warning("yfinance history failed for %s: %s", symbol, e)
            return None
        currency = metadata.get("currency")
        if df is None or df.empty or "Close" not in df.columns or not isinstance(currency, str) or not currency:
            return None

        def positive(value: Any) -> Optional[Decimal]:
            """A finite positive number, None for an empty cell (NaN, 0).
            Raises ``ValueError`` for anything else: a cell that is not a number."""
            if value is None or (isinstance(value, float) and pd.isna(value)):
                return None
            number = float(value)
            if pd.isna(number) or number == 0:
                return None
            if number < 0 or number == float("inf"):
                raise ValueError(f"not a price or a ratio: {value!r}")
            return Decimal(str(number))

        closes: list[tuple[date, Decimal]] = []
        splits: list[tuple[date, Decimal]] = []
        split_column = df["Stock Splits"] if "Stock Splits" in df.columns else None
        try:
            for label, close in df["Close"].items():
                day = _trading_day(label)
                if day is None:
                    continue
                ratio = positive(split_column.get(label)) if split_column is not None else None
                if ratio is not None:
                    splits.append((day, ratio))
                price = positive(close)
                if price is not None:
                    closes.append((day, price))
        except (TypeError, ValueError) as e:
            # A split it cannot read would leave every earlier close in the
            # wrong units: the whole answer is refused, not just that day.
            logger.warning("yfinance history for %s has an unreadable value: %s", symbol, e)
            return None

        code, multiplier = _MINOR_UNIT_CURRENCIES.get(currency, (currency, 1))
        scale = Decimal(str(multiplier))
        closes = [(d, p * scale) for d, p in unadjust_for_splits(closes, splits)]
        # One close per day: a frame can repeat a day around a time-zone change.
        by_day = dict(closes)
        if not by_day:
            # A frame with only a split row: no answer, and nothing to cache.
            return None
        return DailyCloses(code, sorted(by_day.items()), sorted(splits))

    @staticmethod
    def _price_sync(symbol: str) -> Optional[dict]:
        """The price half of a quote, from ``fast_info`` (cached short)."""
        import yfinance as yf

        try:
            fast = yf.Ticker(symbol).fast_info

            # FastInfo's public API is camelCase (snake_case is tolerated but
            # not advertised). See yfinance/scrapers/quote.py FastInfo class.
            price = _fast_info_value(fast, "lastPrice")
            dated = _dated_close(fast, price) if price is not None else None
            activity = _fast_info_activity(fast, price)
            # `lastPrice` is None briefly at market open; fall back to the
            # previous close so the UI still surfaces *something* sensible.
            if price is None:
                price = _fast_info_value(fast, "previousClose")
            quote_type = _fast_info_value(fast, "quoteType")
            currency = _fast_info_value(fast, "currency")
            exchange = _fast_info_value(fast, "exchange")
            return {
                "currency": str(currency) if currency else None,
                "exchange": str(exchange) if exchange else None,
                "price": float(price) if price is not None else None,
                "price_on": dated.on.isoformat() if dated and dated.on else None,
                "split_on": dated.split_on.isoformat() if dated and dated.split_on else None,
                "quote_type": str(quote_type).upper() if quote_type else None,
                **_activity_to_cache(activity),
            }
        except _rate_limit_exception_types():
            raise MarketPriceRateLimitedError(
                f"Yahoo Finance rate-limited while quoting {symbol}"
            )
        except Exception as e:  # pragma: no cover
            logger.warning("yfinance quote failed for %s: %s", symbol, e)
            return None

    @staticmethod
    def _info_sync(symbol: str) -> Optional[dict]:
        """The display half of a quote, from ``info`` (cached long).

        ``info`` is the slow path (full quoteSummary fetch) and the only
        place the display name lives. A failure returns None, which the
        caller treats as "no name" and does not cache.
        """
        import yfinance as yf

        try:
            info = yf.Ticker(symbol).info or {}
            # Everything below reads a third-party payload, so it stays inside
            # the handler: a malformed field must not fail a quote whose price
            # is already in hand.
            # First *usable* name wins: a wrongly typed `longName` must not
            # keep a valid `shortName` out, or the day-long cache keeps a
            # missing name for a symbol that did answer.
            name = next(
                (
                    value
                    for value in (info.get("longName"), info.get("shortName"))
                    if isinstance(value, str) and value
                ),
                None,
            )
            quote_type = info.get("quoteType")
            website = info.get("website") or None
            metadata = {
                "name": name,
                "quote_type": (
                    quote_type.upper()
                    if isinstance(quote_type, str) and quote_type
                    else None
                ),
                # Yahoo's `info["website"]` is the source of truth for the
                # company domain, from which we build the logo URL. Missing
                # for most crypto/indices — caller will just skip the logo.
                "website": website if isinstance(website, str) else None,
            }
        except _rate_limit_exception_types():
            raise MarketPriceRateLimitedError(
                f"Yahoo Finance rate-limited while reading {symbol}"
            )
        except Exception as e:
            logger.warning("yfinance info failed for %s: %s", symbol, e)
            return None
        if not any(metadata.values()):
            # yfinance hides a failed quoteSummary by returning an `info` with
            # nothing usable (e.g. {"trailingPegRatio": None}). That is a
            # failure, not metadata: return None so the day-long cache stays
            # out of it and the next request tries again.
            logger.warning("yfinance info for %s had no usable fields", symbol)
            return None
        return metadata


# Asset logos reuse the shared favicon helper. Kept as a module-local alias so
# existing call sites stay untouched.
_logo_url_for = favicon_url_for


def _last_decimal_close(series, splits=None) -> Optional[LatestClose]:
    """Return the most recent non-NaN Close price from a pandas Series.

    Weekends and holidays are NaN; drop them and grab the tail. If the
    whole series is empty or all-NaN we return None so the caller can
    skip the asset instead of writing garbage. The row's index is the
    trading day; a row without a readable date comes back with ``on=None``.
    ``splits`` is the ``Stock Splits`` column of the same frame.
    """
    if series is None:
        return None
    try:
        import pandas as pd
    except ImportError:  # pragma: no cover
        return None
    if len(series) == 0:
        return None
    cleaned = series.dropna() if hasattr(series, "dropna") else series
    if len(cleaned) == 0:
        return None
    val = cleaned.iloc[-1]
    if pd.isna(val):
        return None
    try:
        price = Decimal(str(float(val)))
    except (TypeError, ValueError):
        return None
    last = cleaned.index[-1]
    split_on: Optional[date] = None
    if splits is not None:
        later = splits[(splits.index > last) & (splits > 0)]
        split_on = _trading_day(later.index[-1]) if len(later) else None
    return LatestClose(price, _trading_day(last), split_on)


def _latest_close(frame) -> Optional[LatestClose]:
    """The last close of one symbol's daily rows, and whether it still moves."""
    if "Close" not in getattr(frame, "columns", []):
        return None
    close = _last_decimal_close(frame["Close"], frame.get("Stock Splits"))
    return close._replace(activity=_activity_of(frame)) if close is not None else None


def _activity_of(frame) -> QuoteActivity:
    """Whether a symbol still trades, from its daily closes and volumes.

    A session counts as complete once its date is over in UTC, which no
    market is still trading by. A later row, today's, can show a trade but
    never adds to the sessions without one.

    A volume that is missing is not zero: some listings never report any, and
    their quote is left alone. yfinance fills those in with 0, so a listing
    counts as reporting volume only when some session in these rows has one.
    """
    import pandas as pd

    if "Close" not in frame.columns or "Volume" not in frame.columns:
        return QuoteActivity()
    today = datetime.now(timezone.utc).date()
    rows: list[tuple[date, Decimal, Optional[float]]] = []
    for label, close, volume in zip(frame.index, frame["Close"], frame["Volume"], strict=True):
        day = _trading_day(label)
        # A day without a close is another market's session, or a holiday.
        if day is None or pd.isna(close):
            continue
        price = Decimal(str(float(close)))
        rows.append((day, price, None if pd.isna(volume) else float(volume)))
    complete = [row for row in rows if row[0] < today]
    if len(complete) < STALLED_SESSIONS:
        return QuoteActivity()
    recent = rows[len(complete) - STALLED_SESSIONS :]
    price = recent[0][1]
    if any(volume or not same_price(close, price) for _, close, volume in recent):
        return QuoteActivity(traded=True)
    if any(volume is None for _, _, volume in recent[:STALLED_SESSIONS]):
        return QuoteActivity()
    if not any(volume for _, _, volume in complete):
        return QuoteActivity()

    first = len(complete) - STALLED_SESSIONS
    while first > 0 and same_price(complete[first - 1][1], price) and complete[first - 1][2] == 0:
        first -= 1
    # The session before the run is the last one that traded, when it closed
    # at this same price.
    if first > 0 and same_price(complete[first - 1][1], price):
        first -= 1
    return QuoteActivity(stalled_since=complete[first][0])


def _fast_info_activity(fast_info, last_price) -> QuoteActivity:
    """The same, from the year of daily rows ``fast_info`` took its price from.

    yfinance keeps them behind a private method, already fetched by the time
    the price is read. Without them the activity is unknown, and the quote is
    used as it is.

    While today's row has no close yet, ``last_price`` comes from elsewhere
    and can be ahead of the rows: a price that differs from theirs is a move.
    """
    import pandas as pd

    try:
        frame = fast_info._get_1y_prices()
        if not isinstance(frame, pd.DataFrame):
            return QuoteActivity()
        activity = _activity_of(frame)
        if activity.stalled_since is not None and last_price is not None:
            close = _last_decimal_close(frame["Close"])
            if close is not None and not same_price(Decimal(str(float(last_price))), close.price):
                return QuoteActivity(traded=True)
        return activity
    except Exception as e:
        logger.warning("yfinance daily rows unavailable: %s", type(e).__name__)
        return QuoteActivity()


def _trading_day(label) -> Optional[date]:
    """The calendar day of a ``yf.download`` row label (a pandas Timestamp)."""
    if isinstance(label, datetime):
        # A Timestamp is a datetime; its .date() is the exchange-local day.
        return label.date()
    if isinstance(label, date):
        return label
    return None


def _dated_close(fast_info, price) -> Optional[LatestClose]:
    """The daily close ``lastPrice`` is, with its day; None when it can't be told.

    Read from the daily rows ``fast_info`` already fetched for that price, so
    it costs no request. When the last row has no close yet, ``lastPrice`` is
    the market's own price instead: it is dated by the last close when it is
    that close (a fund's, the evening before). The market time is no help: it
    can already be today's for yesterday's price. A failure only loses the
    day, never the price.
    """
    try:
        rows = fast_info._get_1y_prices()
        close = _last_decimal_close(rows["Close"], rows.get("Stock Splits"))
        if close is None:
            return None
        # The rows are single precision and the market's price is rounded, so
        # the same price is not always the same float. Only the share counts
        # here: ``same_price``'s step is a real move on a very low price.
        if abs(Decimal(str(float(price))) - close.price) > _SAME_PRICE_SHARE * abs(close.price):
            return None
        return close
    except _rate_limit_exception_types():
        raise
    except Exception as e:
        logger.debug("No trading day for a quote: %s", e)
        return None


def _fast_info_value(fast_info, key: str):
    """Read a field from yfinance's FastInfo (dict-like or attribute-like).

    camelCase is the canonical key. snake_case is supported as a hidden alias
    in current versions, but we pass camelCase everywhere for forward safety.
    """
    if fast_info is None:
        return None
    try:
        value = fast_info[key]
    except (KeyError, TypeError):
        value = None
    if value is not None:
        return value
    # Attribute fallback covers versions where FastInfo was attribute-only.
    return getattr(fast_info, key, None)


_RATE_LIMIT_LOG_MARKERS = (
    "too many requests",
    "rate limited",
    "yfratelimiterror",
)


class _BatchRateLimitCapture(logging.Handler):
    """Hear the failures ``yf.download`` records instead of raising.

    yfinance 1.8.0 keeps each ticker's failure inside the download call's own
    context (``multi._DownloadCtx.errors``), which the caller cannot reach, and
    only writes them to the ``yfinance`` logger at ERROR ("N Failed downloads:").
    A 429 it swallowed for one ticker is therefore invisible in the returned
    frame, and it can sit next to tickers that answered. Its log is the only
    surface saying the batch was refused, whatever a later probe finds.

    Another call's failure can land here too, since the logger is shared; an
    unrelated 429 means the cooldown should start for everyone anyway.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.rate_limited = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage().lower()
        except Exception:  # pragma: no cover (a record we can't read isn't ours)
            return
        if any(marker in message for marker in _RATE_LIMIT_LOG_MARKERS):
            self.rate_limited = True


def _rate_limit_exception_types() -> tuple[type[BaseException], ...]:
    """Return the yfinance exception classes that signal upstream throttling.

    Resolved at call time because yfinance's exception module moved around
    between minor versions — we don't want an import error at boot if the
    user has a slightly older release.
    """
    types: list[type[BaseException]] = []
    try:
        from yfinance.exceptions import YFRateLimitError

        types.append(YFRateLimitError)
    except Exception:
        pass
    return tuple(types) or (  # fallback: never match, but keep the except branch valid
        _UnreachableException,
    )


class _UnreachableException(Exception):
    """Placeholder used when yfinance doesn't expose its rate-limit exception."""



class CompositeMarketPriceProvider(MarketPriceProvider):
    """Market-price provider that routes provider-specific symbols.

    Yahoo remains the default for ordinary tickers. Tesouro Direto bonds are
    exposed as compact TD:* symbols so they reuse the same market_price asset
    ledger, creation, refresh, and UI flows.
    """

    name = "composite"

    def __init__(self, default_provider: Optional[MarketPriceProvider] = None) -> None:
        self.default_provider = default_provider or YFinanceProvider()

    async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
        q = (query or "").strip()
        # A Tesouro search wants bonds, not Yahoo's "tesouro" text matches — so
        # when we have bond results, return them alone. Fall through to Yahoo
        # only when Tesouro is off or has nothing (e.g. flag disabled).
        if _tesouro_enabled() and _looks_like_tesouro_query(q):
            tesouro = await self._search_tesouro(q, limit=limit)
            if tesouro:
                return tesouro[:limit]
        return await self.default_provider.search(q, limit=limit)

    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        if _is_tesouro_symbol(symbol):
            return await self._tesouro_quote(symbol)
        return await self.default_provider.get_quote(symbol)

    async def get_latest_prices(self, symbols: list[str]) -> dict[str, Optional[Decimal]]:
        out: dict[str, Optional[Decimal]] = {}
        regular: list[str] = []
        tesouro: list[str] = []
        for symbol in symbols:
            if _is_tesouro_symbol(symbol):
                tesouro.append(symbol)
            else:
                regular.append(symbol)
        if regular:
            out.update(await self.default_provider.get_latest_prices(regular))
        if tesouro:
            out.update(await self._tesouro_latest_prices(tesouro))
        return out

    async def get_daily_closes(self, symbol: str, start: date, end: date) -> Optional[DailyCloses]:
        # Tesouro Direto prices are not a market history Yahoo can give.
        if _is_tesouro_symbol(symbol):
            return None
        return await self.default_provider.get_daily_closes(symbol, start, end)

    def has_daily_closes(self, symbol: str) -> bool:
        return not _is_tesouro_symbol(symbol) and self.default_provider.has_daily_closes(symbol)

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        tesouro = [s for s in symbols if _is_tesouro_symbol(s)]
        regular = [s for s in symbols if not _is_tesouro_symbol(s)]
        out: dict[str, Optional[LatestClose]] = {}
        if regular:
            out.update(await self.default_provider.get_latest_closes(regular))
        if tesouro:
            out.update(await self._tesouro_latest_closes(tesouro))
        return out

    async def _search_tesouro(self, query: str, limit: int) -> list[MarketSymbolMatch]:
        from app.providers.tesouro_direto import (
            _normalize,
            get_tesouro_direto_provider,
            tesouro_symbol_for,
        )

        quotes = await get_tesouro_direto_provider().get_available_bonds()
        # Filter by name so the shared search box behaves like ticker search:
        # "selic" → Selic bonds, "ipca 2035" → that maturity. "tesouro"/"direto"
        # are dropped as filler so a bare "tesouro" lists everything.
        tokens = [t for t in _normalize(query).split() if t and t not in ("tesouro", "direto")]
        if tokens:
            quotes = [
                q
                for q in quotes
                if all(tok in _normalize(f"{q.title_type} {q.maturity_date.year}") for tok in tokens)
            ]
        return [
            MarketSymbolMatch(
                symbol=tesouro_symbol_for(q.title_type, q.maturity_date),
                name=f"{q.title_type} · {q.maturity_date.strftime('%d/%m/%Y')}",
                exchange="Tesouro Direto",
                quote_type="BOND",
            )
            for q in quotes[:limit]
        ]

    async def _tesouro_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        from app.providers.tesouro_direto import get_tesouro_direto_provider, tesouro_symbol_for

        quote = await get_tesouro_direto_provider().get_quote_by_symbol(symbol)
        if quote is None:
            return None
        return MarketSymbolQuote(
            symbol=tesouro_symbol_for(quote.title_type, quote.maturity_date),
            name=f"{quote.title_type} {quote.maturity_date.year}",
            exchange="Tesouro Direto",
            currency="BRL",
            price=float(quote.pu_base),
            price_on=quote.price_date,
            quote_type="BOND",
        )

    async def _tesouro_latest_prices(self, symbols: list[str]) -> dict[str, Optional[Decimal]]:
        closes = await self._tesouro_latest_closes(symbols)
        return {s: c.price if c is not None else None for s, c in closes.items()}

    async def _tesouro_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        from app.providers.tesouro_direto import get_tesouro_direto_provider

        quotes = await get_tesouro_direto_provider().get_quotes_by_symbol(symbols)
        return {
            symbol.upper(): LatestClose(q.pu_base, q.price_date) if q else None
            for symbol, q in quotes.items()
        }

def _tesouro_enabled() -> bool:
    try:
        from app.core.config import get_settings

        return bool(get_settings().tesouro_direto_enabled)
    except Exception:
        return False

# Bond-name keywords that route the shared search to Tesouro Direto. A bare
# "td" prefix is deliberately excluded — it collides with real tickers like TD
# (Toronto-Dominion Bank). Stock/crypto queries skip the bond path entirely so
# they never wait on the Treasury CSV.
_TESOURO_KEYWORDS = ("tesouro", "selic", "ipca", "prefixado", "igpm", "educa", "renda")


def _looks_like_tesouro_query(query: str) -> bool:
    normalized = query.strip().casefold()
    return any(keyword in normalized for keyword in _TESOURO_KEYWORDS)

def _is_tesouro_symbol(symbol: str | None) -> bool:
    try:
        from app.providers.tesouro_direto import is_tesouro_symbol

        return is_tesouro_symbol(symbol)
    except Exception:
        return False

# Module-level singleton — cheap to construct, stateless beyond the yfinance
# import, and consumers need a stable instance for dependency overrides.
_default_provider: Optional[MarketPriceProvider] = None


def get_market_price_provider() -> MarketPriceProvider:
    """Return the configured market-price provider (yfinance by default)."""
    global _default_provider
    if _default_provider is None:
        _default_provider = CompositeMarketPriceProvider()
    return _default_provider


def set_market_price_provider(provider: Optional[MarketPriceProvider]) -> None:
    """Test helper — swap the singleton for a fake."""
    global _default_provider
    _default_provider = provider
