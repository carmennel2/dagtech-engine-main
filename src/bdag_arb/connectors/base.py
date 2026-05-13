"""Base venue connector protocol.

Every connector (CCXT-backed or custom scraper) implements this.
The aggregator and engine only talk to this interface — they never touch
exchange-specific code.
"""
from __future__ import annotations
from typing import Protocol, AsyncIterator, Optional

from ..models import Ticker, OrderBook, VenueCapabilities


class VenueConnector(Protocol):
    venue: str
    symbol: str
    capabilities: VenueCapabilities

    async def connect(self) -> None: ...
    async def close(self) -> None: ...

    async def fetch_ticker(self) -> Optional[Ticker]:
        """REST poll for a single ticker snapshot."""
        ...

    async def fetch_orderbook(self, depth: int = 20) -> Optional[OrderBook]:
        """REST poll for a single orderbook snapshot."""
        ...

    async def watch_ticker(self) -> AsyncIterator[Ticker]:
        """WebSocket stream of tickers (preferred over polling).

        Yields Ticker objects as they arrive. Must auto-reconnect on disconnect
        with exponential backoff.
        """
        ...

    async def watch_orderbook(self, depth: int = 20) -> AsyncIterator[OrderBook]:
        """WebSocket stream of orderbook deltas rebuilt into snapshots."""
        ...
