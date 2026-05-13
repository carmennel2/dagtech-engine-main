"""CCXT-backed venue connector.

Handles REST + WebSocket, auto-reconnect, symbol canonicalization, and the
"no execution without explicit config" safety gate.

Phase 1 scope: ticker + orderbook data only. Execution methods raise until
Phase 5 flips the live switch.
"""
from __future__ import annotations
import asyncio
import logging
import time
from decimal import Decimal
from typing import AsyncIterator, Optional

import ccxt.async_support as ccxt_async
try:
    import ccxt.pro as ccxt_pro
    HAS_PRO = True
except ImportError:
    HAS_PRO = False

from ..models import Ticker, OrderBook, OrderBookLevel, VenueCapabilities

log = logging.getLogger(__name__)


class CCXTConnector:
    """
    Thin wrapper around CCXT's async client.
    One instance per (venue, symbol). Safe to run many in parallel.
    """

    def __init__(
        self,
        venue: str,
        ccxt_id: str,
        symbol: str,
        api_key: str = "",
        api_secret: str = "",
        api_password: str = "",
        execute: bool = False,
        prefer_rest: bool = True,
    ):
        self.venue = venue
        self.ccxt_id = ccxt_id
        self.symbol = symbol
        self.api_key = api_key
        self.api_secret = api_secret
        self.api_password = api_password
        # MVP default: use REST polling instead of ccxt.pro websockets.
        # WS streams on thin markets (Bitmart BDAG/USDT) are unreliable —
        # they deliver one message per price change, which can be minutes
        # apart, causing the staleness circuit to trip. REST polling every
        # `poll_interval_seconds` is reliable and plenty fast for paper
        # trading at this capital tier. Flip to False for Phase 5 when
        # latency matters for live execution.
        self.prefer_rest = prefer_rest

        self.capabilities = VenueCapabilities(
            ticker=True,
            orderbook=True,
            trades=False,
            balance=bool(api_key and api_secret),
            execution=execute and bool(api_key and api_secret),
            withdrawals=False,                 # ALWAYS false
        )

        self._exchange = None
        self._pro_exchange = None
        self._lock = asyncio.Lock()

    # ---------- lifecycle ----------

    async def connect(self) -> None:
        """Instantiate the CCXT clients."""
        async with self._lock:
            if self._exchange is not None:
                return
            klass = getattr(ccxt_async, self.ccxt_id)
            _cfg = {
                "apiKey": self.api_key,
                "secret": self.api_secret,
                "enableRateLimit": True,
                "options": {"defaultType": "spot"},
            }
            if self.api_password:
                # ccxt convention: "password" = memo/passphrase for Bitmart, OKX,
                # KuCoin, Coinbase. "uid" is a separate field on a few venues.
                _cfg["password"] = self.api_password
                _cfg["uid"] = self.api_password
            self._exchange = klass(_cfg)
            # Force a browser-like User-Agent. LBank's WAF started returning
            # 403 Forbidden to requests without a browser UA on 2026-04-10
            # (verified: default python UA → 403, Mozilla/5.0 → 200 JSON).
            # ccxt.userAgent is merged into every HTTP request's headers.
            try:
                self._exchange.userAgent = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
                # Some ccxt versions also respect .headers directly.
                if hasattr(self._exchange, "headers"):
                    hdrs = dict(self._exchange.headers or {})
                    hdrs["User-Agent"] = self._exchange.userAgent
                    self._exchange.headers = hdrs
            except Exception as e:
                log.debug("%s: could not set User-Agent: %s", self.venue, e)
            # Skip fetchCurrencies during load_markets. For LBank/Bitmart this
            # hits withdrawConfigs.do / /account/v1/currencies — endpoints we
            # do not need for ticker data and which have been returning errors.
            try:
                self._exchange.has["fetchCurrencies"] = False
            except Exception:
                pass
            try:
                await self._exchange.load_markets()
            except Exception as e:
                log.warning("%s: load_markets failed (%s); using hardcoded "
                            "BDAG/USDT market + load_markets no-op", self.venue, e)
                self._install_fallback_market()

    def _install_fallback_market(self) -> None:
        """Seed a minimal market for BDAG/USDT and disable load_markets.

        When load_markets fails (either fetchMarkets or fetchCurrencies is
        returning errors from the venue), ccxt leaves markets=None which
        causes every subsequent fetch_ticker to re-invoke load_markets —
        hammering the broken endpoints forever. Setting markets to an empty
        dict doesn't help because ccxt checks `if not self.markets` which
        is truthy for `{}`. We need a populated dict with a real entry, and
        we need to replace load_markets with a no-op so ccxt trusts it.

        The market dict mirrors ccxt's internal market schema but only
        includes the fields fetch_ticker / fetch_order_book actually read
        (symbol, id, precision, limits). The venue-specific market id is
        required because ccxt constructs the HTTP request from it.
        """
        venue_ids = {
            "lbank": "bdag_usdt",
            "bitmart": "BDAG_USDT",
        }
        market_id = venue_ids.get(self.ccxt_id, self.symbol.replace("/", "_"))
        market = {
            "id": market_id,
            "symbol": self.symbol,
            "base": "BDAG",
            "quote": "USDT",
            "baseId": "BDAG",
            "quoteId": "USDT",
            "active": True,
            "type": "spot",
            "spot": True,
            "margin": False,
            "swap": False,
            "future": False,
            "option": False,
            "contract": False,
            "settle": None,
            "settleId": None,
            "contractSize": None,
            "linear": None,
            "inverse": None,
            "expiry": None,
            "expiryDatetime": None,
            "strike": None,
            "optionType": None,
            "taker": 0.002,
            "maker": 0.002,
            "percentage": True,
            "tierBased": False,
            "feeSide": "get",
            "precision": {"amount": 0, "price": 8, "cost": 8},
            "limits": {
                "amount": {"min": 1, "max": None},
                "price": {"min": 0.0, "max": None},
                "cost": {"min": 0.0, "max": None},
                "leverage": {"min": None, "max": None},
            },
            "info": {},
        }
        try:
            self._exchange.markets = {self.symbol: market}
            self._exchange.markets_by_id = {market_id: [market]}
            self._exchange.symbols = [self.symbol]
            self._exchange.ids = [market_id]
            self._exchange.currencies = {
                "BDAG": {"id": "BDAG", "code": "BDAG", "precision": 8},
                "USDT": {"id": "USDT", "code": "USDT", "precision": 8},
            }
            self._exchange.currencies_by_id = dict(self._exchange.currencies)
            # Replace load_markets with a no-op so ccxt doesn't retry.
            async def _noop_load_markets(reload=False, params=None):
                return self._exchange.markets
            self._exchange.load_markets = _noop_load_markets  # type: ignore
            log.info("%s: installed fallback BDAG/USDT market (id=%s)",
                     self.venue, market_id)
        except Exception as e:
            log.error("%s: failed to install fallback market: %s", self.venue, e)

        # Initialize WebSocket/pro exchange (runs regardless of fallback market outcome)
        if HAS_PRO and not self.prefer_rest:
            try:
                pro_klass = getattr(ccxt_pro, self.ccxt_id, None)
                if pro_klass:
                    _pcfg = {
                        "apiKey": self.api_key,
                        "secret": self.api_secret,
                        "enableRateLimit": True,
                    }
                    if self.api_password:
                        _pcfg["password"] = self.api_password
                        _pcfg["uid"] = self.api_password
                    self._pro_exchange = pro_klass(_pcfg)
            except Exception as e:
                log.debug("%s: ccxt.pro unavailable (%s)", self.venue, e)

        log.info("%s connected (pro=%s, execute=%s)",
                 self.venue, self._pro_exchange is not None, self.capabilities.execution)

    async def close(self) -> None:
        async with self._lock:
            if self._exchange is not None:
                try:
                    await self._exchange.close()
                except Exception:
                    pass
                self._exchange = None
            if self._pro_exchange is not None:
                try:
                    await self._pro_exchange.close()
                except Exception:
                    pass
                self._pro_exchange = None

    # ---------- REST fetches ----------

    async def fetch_ticker(self) -> Optional[Ticker]:
        if self._exchange is None:
            await self.connect()
        try:
            t = await self._exchange.fetch_ticker(self.symbol)
        except Exception as e:
            log.warning("%s fetch_ticker failed: %s", self.venue, e)
            return None
        ticker = self._to_ticker(t)
        if ticker is not None:
            return ticker
        # Fallback: some venues (notably LBank) don't populate bid/ask in the
        # ticker endpoint — only `last` and OHLCV. Synthesize top-of-book from
        # the order book in that case.
        log.debug("%s ticker missing bid/ask, falling back to order book", self.venue)
        ob = await self.fetch_orderbook(depth=5)
        if ob is None or not ob.bids or not ob.asks:
            return None
        return Ticker(
            venue=self.venue,
            symbol=self.symbol,
            bid=ob.bids[0].price,
            ask=ob.asks[0].price,
            bid_size=ob.bids[0].size,
            ask_size=ob.asks[0].size,
            timestamp_ms=ob.timestamp_ms,
            received_ms=ob.received_ms,
        )

    async def fetch_orderbook(self, depth: int = 20) -> Optional[OrderBook]:
        if self._exchange is None:
            await self.connect()
        try:
            ob = await self._exchange.fetch_order_book(self.symbol, depth)
        except Exception as e:
            log.warning("%s fetch_order_book failed: %s", self.venue, e)
            return None
        return self._to_orderbook(ob)

    # ---------- WebSocket streams (with auto-reconnect) ----------

    async def watch_ticker(self) -> AsyncIterator[Ticker]:
        if not self._pro_exchange:
            # Fall back to polling every 2 seconds
            log.info("%s: no ccxt.pro, falling back to REST polling", self.venue)
            async for t in self._poll_ticker():
                if t is not None:
                    yield t
            return

        backoff = 1.0
        # Some venues (notably LBank) don't populate bid/ask in their ticker
        # channel — only `last` and OHLCV. If the first conversion fails we
        # permanently switch this stream to the order book channel and
        # synthesize tickers from top-of-book.
        ticker_channel_ok = True
        while True:
            try:
                if ticker_channel_ok:
                    raw = await self._pro_exchange.watch_ticker(self.symbol)
                    ticker = self._to_ticker(raw)
                    if ticker is None:
                        log.info(
                            "%s: ticker channel missing bid/ask, "
                            "switching to order-book synthesized ticks",
                            self.venue,
                        )
                        ticker_channel_ok = False
                        continue
                    backoff = 1.0
                    yield ticker
                else:
                    ob_raw = await self._pro_exchange.watch_order_book(self.symbol, 5)
                    ob = self._to_orderbook(ob_raw)
                    if ob is None or not ob.bids or not ob.asks:
                        continue
                    backoff = 1.0
                    yield Ticker(
                        venue=self.venue,
                        symbol=self.symbol,
                        bid=ob.bids[0].price,
                        ask=ob.asks[0].price,
                        bid_size=ob.bids[0].size,
                        ask_size=ob.asks[0].size,
                        timestamp_ms=ob.timestamp_ms,
                        received_ms=ob.received_ms,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("%s watch_ticker error: %s; reconnecting in %.1fs",
                            self.venue, e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def watch_orderbook(self, depth: int = 20) -> AsyncIterator[OrderBook]:
        if not self._pro_exchange:
            async for ob in self._poll_orderbook(depth):
                yield ob
            return

        backoff = 1.0
        while True:
            try:
                ob = await self._pro_exchange.watch_order_book(self.symbol, depth)
                backoff = 1.0
                yield self._to_orderbook(ob)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("%s watch_order_book error: %s; reconnecting in %.1fs",
                            self.venue, e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _poll_ticker(self, interval: float = 2.0) -> AsyncIterator[Ticker]:
        while True:
            t = await self.fetch_ticker()
            if t:
                yield t
            await asyncio.sleep(interval)

    async def _poll_orderbook(self, depth: int = 20, interval: float = 2.0) -> AsyncIterator[OrderBook]:
        while True:
            ob = await self.fetch_orderbook(depth)
            if ob:
                yield ob
            await asyncio.sleep(interval)

    # ---------- execution gate ----------

    async def place_order(self, *args, **kwargs):
        if not self.capabilities.execution:
            raise RuntimeError(
                f"{self.venue}: place_order called but execution=False. "
                f"Phase 1-4 is data-only. Check .env ENABLED flag and config."
            )
        raise NotImplementedError("Live execution lives in src/bdag_arb/execution/")

    # ---------- converters ----------

    def _to_ticker(self, t: dict) -> Optional[Ticker]:
        try:
            bid = Decimal(str(t.get("bid") or 0))
            ask = Decimal(str(t.get("ask") or 0))
            if bid <= 0 or ask <= 0:
                return None
            return Ticker(
                venue=self.venue,
                symbol=self.symbol,
                bid=bid,
                ask=ask,
                bid_size=Decimal(str(t.get("bidVolume") or 0)),
                ask_size=Decimal(str(t.get("askVolume") or 0)),
                timestamp_ms=int(t.get("timestamp") or int(time.time() * 1000)),
                received_ms=int(time.time() * 1000),
            )
        except Exception as e:
            log.error("%s ticker convert failed: %s", self.venue, e)
            return None

    def _to_orderbook(self, ob: dict) -> Optional[OrderBook]:
        try:
            bids = tuple(
                OrderBookLevel(Decimal(str(p)), Decimal(str(s)))
                for p, s in (ob.get("bids") or [])
            )
            asks = tuple(
                OrderBookLevel(Decimal(str(p)), Decimal(str(s)))
                for p, s in (ob.get("asks") or [])
            )
            return OrderBook(
                venue=self.venue,
                symbol=self.symbol,
                bids=bids,
                asks=asks,
                timestamp_ms=int(ob.get("timestamp") or int(time.time() * 1000)),
                received_ms=int(time.time() * 1000),
            )
        except Exception as e:
            log.error("%s orderbook convert failed: %s", self.venue, e)
            return None
