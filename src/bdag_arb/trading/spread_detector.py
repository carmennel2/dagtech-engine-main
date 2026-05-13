"""
Price Aggregator & Spread Detector.

Monitors BDAG/USDT order books across all connected exchanges.
Identifies profitable cross-exchange arbitrage opportunities
after accounting for trading fees and a slippage buffer.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from .exchange_connector import (
    ExchangeId,
    ExchangePool,
    OrderBook,
    BDAG_SYMBOL,
)

logger = logging.getLogger(__name__)


@dataclass
class ArbOpportunity:
    """A detected arbitrage opportunity between two exchanges."""
    buy_exchange: ExchangeId       # exchange with the lower ask
    sell_exchange: ExchangeId      # exchange with the higher bid
    buy_price: float               # best ask on buy exchange
    sell_price: float              # best bid on sell exchange
    max_amount: float              # max executable amount (min of bid/ask depth)
    gross_spread_pct: float        # raw spread before fees
    net_spread_pct: float          # spread after fees and slippage buffer
    estimated_profit_usdt: float   # net profit in USDT for max_amount
    buy_fee_pct: float             # taker fee on buy side
    sell_fee_pct: float            # taker fee on sell side
    timestamp: float

    @property
    def is_profitable(self) -> bool:
        return self.net_spread_pct > 0 and self.estimated_profit_usdt > 0


@dataclass
class SpreadDetectorConfig:
    """Configuration for the spread detector."""
    min_net_spread_pct: float = 0.15       # minimum net spread after fees (%)
    slippage_buffer_pct: float = 0.10      # extra buffer for slippage (%)
    min_trade_usdt: float = 10.0           # minimum trade size in USDT
    max_trade_usdt: float = 5000.0         # maximum trade size in USDT
    max_order_book_age_secs: float = 5.0   # reject stale order books
    scan_interval_secs: float = 1.0        # how often to scan


class SpreadDetector:
    """
    Scans all exchange pairs for profitable BDAG/USDT spreads.

    For N exchanges, checks N*(N-1) directional pairs.
    A profitable opportunity exists when:
      sell_bid - buy_ask > buy_fee + sell_fee + slippage_buffer
    """

    def __init__(self, pool: ExchangePool, config: SpreadDetectorConfig | None = None):
        self.pool = pool
        self.config = config or SpreadDetectorConfig()
        self._last_books: dict[ExchangeId, OrderBook] = {}
        self._scan_count: int = 0
        self._opportunity_count: int = 0

    async def scan(self) -> list[ArbOpportunity]:
        """
        Fetch all order books and find profitable arb opportunities.
        Returns opportunities sorted by estimated profit (highest first).
        """
        self._scan_count += 1

        # Fetch all order books concurrently
        books = await self.pool.fetch_all_order_books(BDAG_SYMBOL)

        # Cache and filter stale books
        now = time.time()
        fresh_books: dict[ExchangeId, OrderBook] = {}
        for book in books:
            age = now - book.timestamp
            if age <= self.config.max_order_book_age_secs:
                fresh_books[book.exchange] = book
                self._last_books[book.exchange] = book
            else:
                logger.debug(
                    f"[{book.exchange.value}] Stale order book ({age:.1f}s old), skipping"
                )

        if len(fresh_books) < 2:
            return []

        # Compare all exchange pairs
        opportunities: list[ArbOpportunity] = []
        exchanges = list(fresh_books.keys())

        for i, buy_ex in enumerate(exchanges):
            for sell_ex in exchanges[i + 1:]:
                # Check both directions: buy_ex→sell_ex and sell_ex→buy_ex
                opp = self._check_pair(fresh_books[buy_ex], fresh_books[sell_ex])
                if opp and opp.is_profitable:
                    opportunities.append(opp)

                opp_rev = self._check_pair(fresh_books[sell_ex], fresh_books[buy_ex])
                if opp_rev and opp_rev.is_profitable:
                    opportunities.append(opp_rev)

        # Sort by estimated profit descending
        opportunities.sort(key=lambda o: o.estimated_profit_usdt, reverse=True)

        if opportunities:
            self._opportunity_count += len(opportunities)
            best = opportunities[0]
            logger.info(
                f"[Scan #{self._scan_count}] Found {len(opportunities)} opportunities. "
                f"Best: {best.buy_exchange.value}→{best.sell_exchange.value} "
                f"net={best.net_spread_pct:.3f}% "
                f"est_profit=${best.estimated_profit_usdt:.2f}"
            )

        return opportunities

    def _check_pair(self, buy_book: OrderBook, sell_book: OrderBook) -> Optional[ArbOpportunity]:
        """
        Check if buying on buy_book's exchange and selling on sell_book's
        exchange is profitable.
        """
        if not buy_book.best_ask or not sell_book.best_bid:
            return None

        buy_price = buy_book.best_ask.price
        sell_price = sell_book.best_bid.price

        if buy_price <= 0 or sell_price <= 0:
            return None

        # No opportunity if sell price <= buy price
        if sell_price <= buy_price:
            return None

        # Gross spread
        gross_spread_pct = ((sell_price - buy_price) / buy_price) * 100

        # Fees (taker on both sides)
        buy_fee_pct = self.pool.get_fee(buy_book.exchange, "taker") * 100
        sell_fee_pct = self.pool.get_fee(sell_book.exchange, "taker") * 100

        # Net spread = gross - buy_fee - sell_fee - slippage_buffer
        net_spread_pct = (
            gross_spread_pct
            - buy_fee_pct
            - sell_fee_pct
            - self.config.slippage_buffer_pct
        )

        if net_spread_pct < self.config.min_net_spread_pct:
            return None

        # Max executable amount (limited by order book depth)
        buy_depth_amount = buy_book.best_ask.amount
        sell_depth_amount = sell_book.best_bid.amount
        max_amount = min(buy_depth_amount, sell_depth_amount)

        # Clamp by USDT limits
        max_amount_usdt = max_amount * buy_price
        if max_amount_usdt < self.config.min_trade_usdt:
            return None
        if max_amount_usdt > self.config.max_trade_usdt:
            max_amount = self.config.max_trade_usdt / buy_price

        # Estimated profit
        trade_usdt = max_amount * buy_price
        estimated_profit = trade_usdt * (net_spread_pct / 100)

        return ArbOpportunity(
            buy_exchange=buy_book.exchange,
            sell_exchange=sell_book.exchange,
            buy_price=buy_price,
            sell_price=sell_price,
            max_amount=max_amount,
            gross_spread_pct=gross_spread_pct,
            net_spread_pct=net_spread_pct,
            estimated_profit_usdt=estimated_profit,
            buy_fee_pct=buy_fee_pct / 100,  # store as decimal
            sell_fee_pct=sell_fee_pct / 100,
            timestamp=time.time(),
        )

    def get_stats(self) -> dict:
        """Return scanning statistics."""
        return {
            "total_scans": self._scan_count,
            "total_opportunities": self._opportunity_count,
            "active_exchanges": len(self.pool.active_exchanges),
            "cached_books": len(self._last_books),
            "config": {
                "min_net_spread_pct": self.config.min_net_spread_pct,
                "slippage_buffer_pct": self.config.slippage_buffer_pct,
                "min_trade_usdt": self.config.min_trade_usdt,
                "max_trade_usdt": self.config.max_trade_usdt,
            },
        }
