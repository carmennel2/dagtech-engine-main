"""
Unified exchange connector layer for BDAG arbitrage.

Wraps ccxt to provide a consistent interface across all 13 BDAG exchanges.
Handles auth, rate limits, order book fetching, order placement, and balances.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import ccxt.async_support as ccxt_async

logger = logging.getLogger(__name__)


# ── Supported Exchanges ──────────────────────────────────────────

class ExchangeId(str, Enum):
    """All BDAG-listed exchanges."""
    GATE = "gateio"
    BINGX = "bingx"
    LBANK = "lbank"
    BITMART = "bitmart"
    WEEX = "weex"
    P2B = "p2b"
    ASCENDEX = "ascendex"
    XT = "xt"
    # These lack ccxt support — will use direct REST later
    # PIONEX = "pionex"
    # BTCC = "btcc"
    # BTSE = "btse"
    # BICONOMY = "biconomy"
    # BIFINANCE = "bifinance"
    # COINSTORE = "coinstore"


CCXT_CLASS_MAP = {
    ExchangeId.GATE: ccxt_async.gateio,
    ExchangeId.BINGX: ccxt_async.bingx,
    ExchangeId.LBANK: ccxt_async.lbank,
    ExchangeId.BITMART: ccxt_async.bitmart,
    ExchangeId.WEEX: ccxt_async.weex,
    ExchangeId.P2B: ccxt_async.p2b,
    ExchangeId.ASCENDEX: ccxt_async.ascendex,
    ExchangeId.XT: ccxt_async.xt,
}

BDAG_SYMBOL = "BDAG/USDT"


# ── Data Classes ─────────────────────────────────────────────────

@dataclass
class OrderBookEntry:
    price: float
    amount: float


@dataclass
class OrderBook:
    exchange: ExchangeId
    symbol: str
    bids: list[OrderBookEntry]  # sorted descending (best bid first)
    asks: list[OrderBookEntry]  # sorted ascending (best ask first)
    timestamp: float

    @property
    def best_bid(self) -> Optional[OrderBookEntry]:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> Optional[OrderBookEntry]:
        return self.asks[0] if self.asks else None

    @property
    def spread_pct(self) -> Optional[float]:
        if self.best_bid and self.best_ask and self.best_bid.price > 0:
            return ((self.best_ask.price - self.best_bid.price) / self.best_bid.price) * 100
        return None


@dataclass
class ExchangeBalance:
    exchange: ExchangeId
    bdag_free: float = 0.0
    bdag_used: float = 0.0
    usdt_free: float = 0.0
    usdt_used: float = 0.0
    timestamp: float = 0.0

    @property
    def bdag_total(self) -> float:
        return self.bdag_free + self.bdag_used

    @property
    def usdt_total(self) -> float:
        return self.usdt_free + self.usdt_used


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    LIMIT = "limit"
    MARKET = "market"


@dataclass
class OrderResult:
    exchange: ExchangeId
    order_id: str
    symbol: str
    side: OrderSide
    type: OrderType
    price: float
    amount: float
    filled: float
    remaining: float
    status: str  # open, closed, canceled
    timestamp: float
    fee: float = 0.0
    fee_currency: str = "USDT"
    raw: dict = field(default_factory=dict)


@dataclass
class ExchangeConfig:
    exchange_id: ExchangeId
    api_key: str
    secret: str
    password: str = ""  # some exchanges need a passphrase
    sandbox: bool = False
    rate_limit_ms: int = 100  # minimum ms between requests


# ── Exchange Connector ───────────────────────────────────────────

class ExchangeConnector:
    """
    Manages a single exchange connection via ccxt.
    Handles rate limiting, error recovery, and provides
    a clean interface for the arb engine.
    """

    def __init__(self, config: ExchangeConfig):
        self.config = config
        self.exchange_id = config.exchange_id
        self._client: Optional[ccxt_async.Exchange] = None
        self._last_request_time: float = 0
        self._consecutive_errors: int = 0
        self._max_consecutive_errors: int = 10
        self._is_healthy: bool = True
        self._markets_loaded: bool = False

    async def connect(self) -> None:
        """Initialize the ccxt client and load markets."""
        cls = CCXT_CLASS_MAP[self.exchange_id]

        options = {
            "apiKey": self.config.api_key,
            "secret": self.config.secret,
            "enableRateLimit": True,
            "rateLimit": self.config.rate_limit_ms,
        }
        if self.config.password:
            options["password"] = self.config.password
        if self.config.sandbox:
            options["sandbox"] = True

        self._client = cls(options)

        try:
            await self._client.load_markets()
            self._markets_loaded = True

            if BDAG_SYMBOL not in self._client.markets:
                logger.warning(
                    f"[{self.exchange_id.value}] {BDAG_SYMBOL} not found. "
                    f"Available: {[s for s in self._client.markets if 'BDAG' in s]}"
                )
            else:
                logger.info(f"[{self.exchange_id.value}] Connected. {BDAG_SYMBOL} available.")

        except Exception as e:
            logger.error(f"[{self.exchange_id.value}] Failed to load markets: {e}")
            raise

    async def disconnect(self) -> None:
        """Close the exchange connection."""
        if self._client:
            await self._client.close()
            self._client = None

    async def _rate_limit(self) -> None:
        """Enforce minimum time between requests."""
        now = time.time()
        elapsed_ms = (now - self._last_request_time) * 1000
        if elapsed_ms < self.config.rate_limit_ms:
            await asyncio.sleep((self.config.rate_limit_ms - elapsed_ms) / 1000)
        self._last_request_time = time.time()

    def _record_success(self) -> None:
        self._consecutive_errors = 0
        self._is_healthy = True

    def _record_error(self, e: Exception) -> None:
        self._consecutive_errors += 1
        if self._consecutive_errors >= self._max_consecutive_errors:
            self._is_healthy = False
            logger.error(
                f"[{self.exchange_id.value}] Circuit breaker OPEN after "
                f"{self._consecutive_errors} consecutive errors. Last: {e}"
            )

    @property
    def healthy(self) -> bool:
        return self._is_healthy

    # ── Order Book ───────────────────────────────────────────────

    async def fetch_order_book(self, symbol: str = BDAG_SYMBOL, limit: int = 10) -> OrderBook:
        """Fetch order book with rate limiting and error tracking."""
        await self._rate_limit()
        try:
            raw = await self._client.fetch_order_book(symbol, limit)
            self._record_success()

            return OrderBook(
                exchange=self.exchange_id,
                symbol=symbol,
                bids=[OrderBookEntry(p, a) for p, a in raw.get("bids", [])],
                asks=[OrderBookEntry(p, a) for p, a in raw.get("asks", [])],
                timestamp=raw.get("timestamp", time.time() * 1000) / 1000,
            )
        except Exception as e:
            self._record_error(e)
            raise

    # ── Balances ─────────────────────────────────────────────────

    async def fetch_balance(self) -> ExchangeBalance:
        """Fetch BDAG and USDT balances."""
        await self._rate_limit()
        try:
            raw = await self._client.fetch_balance()
            self._record_success()

            bdag = raw.get("BDAG", {})
            usdt = raw.get("USDT", {})

            return ExchangeBalance(
                exchange=self.exchange_id,
                bdag_free=float(bdag.get("free", 0) or 0),
                bdag_used=float(bdag.get("used", 0) or 0),
                usdt_free=float(usdt.get("free", 0) or 0),
                usdt_used=float(usdt.get("used", 0) or 0),
                timestamp=time.time(),
            )
        except Exception as e:
            self._record_error(e)
            raise

    # ── Orders ───────────────────────────────────────────────────

    async def place_order(
        self,
        side: OrderSide,
        amount: float,
        price: Optional[float] = None,
        order_type: OrderType = OrderType.LIMIT,
        symbol: str = BDAG_SYMBOL,
    ) -> OrderResult:
        """Place a buy or sell order."""
        await self._rate_limit()
        try:
            if order_type == OrderType.LIMIT and price is None:
                raise ValueError("Limit order requires a price")

            raw = await self._client.create_order(
                symbol=symbol,
                type=order_type.value,
                side=side.value,
                amount=amount,
                price=price,
            )
            self._record_success()

            fee_info = raw.get("fee", {}) or {}

            return OrderResult(
                exchange=self.exchange_id,
                order_id=str(raw.get("id", "")),
                symbol=symbol,
                side=side,
                type=order_type,
                price=float(raw.get("price", 0) or price or 0),
                amount=float(raw.get("amount", 0) or amount),
                filled=float(raw.get("filled", 0) or 0),
                remaining=float(raw.get("remaining", 0) or amount),
                status=raw.get("status", "unknown"),
                timestamp=float(raw.get("timestamp", time.time() * 1000)) / 1000,
                fee=float(fee_info.get("cost", 0) or 0),
                fee_currency=fee_info.get("currency", "USDT") or "USDT",
                raw=raw,
            )
        except Exception as e:
            self._record_error(e)
            raise

    async def cancel_order(self, order_id: str, symbol: str = BDAG_SYMBOL) -> bool:
        """Cancel an open order. Returns True if cancelled."""
        await self._rate_limit()
        try:
            await self._client.cancel_order(order_id, symbol)
            self._record_success()
            return True
        except Exception as e:
            self._record_error(e)
            logger.warning(f"[{self.exchange_id.value}] Cancel failed for {order_id}: {e}")
            return False

    async def fetch_order(self, order_id: str, symbol: str = BDAG_SYMBOL) -> OrderResult:
        """Check status of an existing order."""
        await self._rate_limit()
        try:
            raw = await self._client.fetch_order(order_id, symbol)
            self._record_success()

            fee_info = raw.get("fee", {}) or {}
            return OrderResult(
                exchange=self.exchange_id,
                order_id=str(raw.get("id", "")),
                symbol=symbol,
                side=OrderSide(raw.get("side", "buy")),
                type=OrderType(raw.get("type", "limit")),
                price=float(raw.get("price", 0) or 0),
                amount=float(raw.get("amount", 0) or 0),
                filled=float(raw.get("filled", 0) or 0),
                remaining=float(raw.get("remaining", 0) or 0),
                status=raw.get("status", "unknown"),
                timestamp=float(raw.get("timestamp", time.time() * 1000)) / 1000,
                fee=float(fee_info.get("cost", 0) or 0),
                fee_currency=fee_info.get("currency", "USDT") or "USDT",
                raw=raw,
            )
        except Exception as e:
            self._record_error(e)
            raise

    # ── Trading Fees ─────────────────────────────────────────────

    async def fetch_trading_fee(self, symbol: str = BDAG_SYMBOL) -> dict:
        """Get maker/taker fee rates for a symbol."""
        await self._rate_limit()
        try:
            fees = await self._client.fetch_trading_fee(symbol)
            self._record_success()
            return {
                "maker": float(fees.get("maker", 0.001)),
                "taker": float(fees.get("taker", 0.001)),
            }
        except Exception:
            # Default conservative fee estimate
            return {"maker": 0.001, "taker": 0.001}


# ── Exchange Pool ────────────────────────────────────────────────

class ExchangePool:
    """
    Manages connections to all configured exchanges.
    Provides bulk operations (fetch all order books, all balances).
    """

    def __init__(self):
        self._connectors: dict[ExchangeId, ExchangeConnector] = {}
        self._fees: dict[ExchangeId, dict] = {}

    async def add_exchange(self, config: ExchangeConfig) -> None:
        """Add and connect an exchange."""
        connector = ExchangeConnector(config)
        await connector.connect()
        self._connectors[config.exchange_id] = connector

        # Cache trading fees
        self._fees[config.exchange_id] = await connector.fetch_trading_fee()
        logger.info(
            f"[{config.exchange_id.value}] Fees: "
            f"maker={self._fees[config.exchange_id]['maker']:.4f} "
            f"taker={self._fees[config.exchange_id]['taker']:.4f}"
        )

    async def close_all(self) -> None:
        """Disconnect all exchanges."""
        for connector in self._connectors.values():
            try:
                await connector.disconnect()
            except Exception as e:
                logger.warning(f"Error closing {connector.exchange_id}: {e}")
        self._connectors.clear()

    @property
    def active_exchanges(self) -> list[ExchangeId]:
        """Return list of healthy, connected exchanges."""
        return [
            eid for eid, c in self._connectors.items()
            if c.healthy
        ]

    def get_connector(self, exchange_id: ExchangeId) -> ExchangeConnector:
        return self._connectors[exchange_id]

    def get_fee(self, exchange_id: ExchangeId, side: str = "taker") -> float:
        return self._fees.get(exchange_id, {}).get(side, 0.001)

    async def fetch_all_order_books(self, symbol: str = BDAG_SYMBOL) -> list[OrderBook]:
        """Fetch order books from all healthy exchanges concurrently."""
        tasks = []
        for eid in self.active_exchanges:
            connector = self._connectors[eid]
            tasks.append(self._safe_fetch_book(connector, symbol))

        results = await asyncio.gather(*tasks)
        return [r for r in results if r is not None]

    async def _safe_fetch_book(
        self, connector: ExchangeConnector, symbol: str
    ) -> Optional[OrderBook]:
        try:
            return await connector.fetch_order_book(symbol)
        except Exception as e:
            logger.warning(f"[{connector.exchange_id.value}] Order book fetch failed: {e}")
            return None

    async def fetch_all_balances(self) -> list[ExchangeBalance]:
        """Fetch balances from all healthy exchanges concurrently."""
        tasks = []
        for eid in self.active_exchanges:
            connector = self._connectors[eid]
            tasks.append(self._safe_fetch_balance(connector))

        results = await asyncio.gather(*tasks)
        return [r for r in results if r is not None]

    async def _safe_fetch_balance(
        self, connector: ExchangeConnector
    ) -> Optional[ExchangeBalance]:
        try:
            return await connector.fetch_balance()
        except Exception as e:
            logger.warning(f"[{connector.exchange_id.value}] Balance fetch failed: {e}")
            return None
