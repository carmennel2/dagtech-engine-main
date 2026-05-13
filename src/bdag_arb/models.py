"""Canonical data models used throughout the system."""
from __future__ import annotations
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Optional


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Ticker:
    """Best bid / best ask snapshot from a single venue."""
    venue: str
    symbol: str           # canonical "BASE/QUOTE"
    bid: Decimal          # highest price someone will buy at
    ask: Decimal          # lowest price someone will sell at
    bid_size: Decimal     # size available at bid
    ask_size: Decimal     # size available at ask
    timestamp_ms: int     # venue-reported ms since epoch (or local if absent)
    received_ms: int      # our local wall-clock at receive time

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> Decimal:
        if self.mid <= 0:
            return Decimal(0)
        return ((self.ask - self.bid) / self.mid) * 10_000

    @property
    def latency_ms(self) -> int:
        """How long between venue timestamp and our receive."""
        return max(0, self.received_ms - self.timestamp_ms)


@dataclass(frozen=True)
class OrderBookLevel:
    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class OrderBook:
    """Top-N orderbook snapshot."""
    venue: str
    symbol: str
    bids: tuple[OrderBookLevel, ...]   # sorted high to low
    asks: tuple[OrderBookLevel, ...]   # sorted low to high
    timestamp_ms: int
    received_ms: int

    @property
    def best_bid(self) -> Optional[Decimal]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[Decimal]:
        return self.asks[0].price if self.asks else None


@dataclass
class VenueCapabilities:
    """What a connector can actually do. Controls the safety gate."""
    ticker: bool = True
    orderbook: bool = True
    trades: bool = False
    balance: bool = False
    execution: bool = False     # NEVER true without real creds + Phase 5 gate
    withdrawals: bool = False   # MUST remain false always


@dataclass
class Signal:
    """A candidate arbitrage opportunity."""
    id: str
    timestamp_ms: int
    symbol: str
    buy_venue: str
    sell_venue: str
    buy_price: Decimal
    sell_price: Decimal
    size_usd: Decimal
    gross_edge_bps: Decimal
    fees_bps: Decimal
    slippage_bps: Decimal
    net_edge_bps: Decimal
    expected_pnl_usd: Decimal
    confidence: float = 1.0       # 0-1, reduced for stale quotes etc.
    rejected_reason: Optional[str] = None

    @property
    def actionable(self) -> bool:
        return self.rejected_reason is None
