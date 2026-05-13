"""Custom REST-based venue connector for non-ccxt exchanges.

Covers venues that ccxt does not support but which DO list BDAG/USDT:
  - pionex   (lowest taker fees of any venue: 5bp — highest arb ROI)
  - coinstore (consistently underpriced vs bitmart/lbank — 200bp+ gross edges)

Both expose simple public REST order-book endpoints with no auth required
for market data. We REST-poll every `poll_interval_seconds` (same model as
the ccxt fallback path), normalize into Ticker/OrderBook, and surface them
through the same VenueConnector interface as CCXTConnector.

Execution is NOT implemented — this connector is data-only. Phase 5 will
need per-venue auth + order placement code.
"""
from __future__ import annotations
import asyncio
import json
import logging
import time
from decimal import Decimal
from typing import AsyncIterator, Optional

import aiohttp

from ..models import Ticker, OrderBook, OrderBookLevel, VenueCapabilities

log = logging.getLogger(__name__)


# Per-venue REST endpoints + parsers. Each parser returns a tuple:
#   (best_bid, best_ask, bid_size, ask_size, bids_list, asks_list, ts_ms)
# where bids_list/asks_list are list of (Decimal price, Decimal size), sorted
# best-first (bids high->low, asks low->high), and ts_ms is venue-reported
# epoch ms (or None -> local clock).

def _parse_pionex(body: dict) -> tuple:
    d = body["data"]
    bids = [(Decimal(str(p)), Decimal(str(q))) for p, q in d["bids"]]
    asks = [(Decimal(str(p)), Decimal(str(q))) for p, q in d["asks"]]
    bids.sort(key=lambda x: -x[0])
    asks.sort(key=lambda x: x[0])
    bb, bq = bids[0]
    ba, aq = asks[0]
    ts = d.get("timestamp") or d.get("ts") or int(time.time() * 1000)
    return bb, ba, bq, aq, bids, asks, int(ts)


def _parse_coinstore(body: dict) -> tuple:
    d = body["data"]
    # coinstore uses "b"/"a" with [price, qty, direction] triples
    bids = [(Decimal(str(p)), Decimal(str(q))) for p, q, *_ in d["b"]]
    asks = [(Decimal(str(p)), Decimal(str(q))) for p, q, *_ in d["a"]]
    bids.sort(key=lambda x: -x[0])
    asks.sort(key=lambda x: x[0])
    bb, bq = bids[0]
    ba, aq = asks[0]
    ts = d.get("timestamp") or d.get("ts") or int(time.time() * 1000)
    return bb, ba, bq, aq, bids, asks, int(ts)


VENUE_CONFIG = {
    "pionex": {
        # Pionex USA (api.pionex.us) is where BDAG was actually listed per the
        # April 8 2026 announcement — its prices align with lbank/bitmart/
        # coinstore. api.pionex.com serves a liquidity-isolated BDAG_USDT
        # market whose quotes diverge by 10-30% with no path to rebalance
        # inventory across. Do NOT use api.pionex.com for this token.
        "url": "https://api.pionex.us/api/v1/market/depth?symbol=BDAG_USDT&limit=10",
        "parser": _parse_pionex,
    },
    "coinstore": {
        "url": "https://api.coinstore.com/api/v1/market/depth/BDAGUSDT",
        "parser": _parse_coinstore,
    },
}


class RestConnector:
    """REST-polling connector for venues not in ccxt.

    Implements the VenueConnector protocol. Poll interval mirrors the
    ccxt REST fallback path (2s) so the aggregator sees consistent tick rates.
    """

    def __init__(
        self,
        venue: str,
        symbol: str,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: float = 8.0,
    ):
        if venue not in VENUE_CONFIG:
            raise ValueError(f"RestConnector: unknown venue '{venue}'. "
                             f"Supported: {list(VENUE_CONFIG.keys())}")
        self.venue = venue
        self.symbol = symbol
        self.poll_interval = poll_interval_seconds
        self.timeout = timeout_seconds
        self.capabilities = VenueCapabilities(
            ticker=True,
            orderbook=True,
            trades=False,
            balance=False,
            execution=False,   # data-only; Phase 5 will need per-venue auth
            withdrawals=False,
        )
        self._session: Optional[aiohttp.ClientSession] = None
        self._cfg = VENUE_CONFIG[venue]
        self._headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }

    # ---------- lifecycle ----------

    async def connect(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            )

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    # ---------- data ----------

    async def _fetch_raw(self) -> Optional[dict]:
        try:
            async with self._session.get(self._cfg["url"]) as resp:
                if resp.status != 200:
                    log.warning("%s: HTTP %d", self.venue, resp.status)
                    return None
                return await resp.json(content_type=None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("%s: fetch failed: %s", self.venue, e)
            return None

    async def fetch_ticker(self) -> Optional[Ticker]:
        body = await self._fetch_raw()
        if body is None:
            return None
        try:
            bb, ba, bq, aq, _, _, ts = self._cfg["parser"](body)
        except Exception as e:
            log.warning("%s: parse error: %s", self.venue, e)
            return None
        return Ticker(
            venue=self.venue,
            symbol=self.symbol,
            bid=bb,
            ask=ba,
            bid_size=bq,
            ask_size=aq,
            timestamp_ms=ts,
            received_ms=int(time.time() * 1000),
        )

    async def fetch_orderbook(self, depth: int = 20) -> Optional[OrderBook]:
        body = await self._fetch_raw()
        if body is None:
            return None
        try:
            _, _, _, _, bids, asks, ts = self._cfg["parser"](body)
        except Exception as e:
            log.warning("%s: parse error: %s", self.venue, e)
            return None
        return OrderBook(
            venue=self.venue,
            symbol=self.symbol,
            bids=tuple(OrderBookLevel(price=p, size=s) for p, s in bids[:depth]),
            asks=tuple(OrderBookLevel(price=p, size=s) for p, s in asks[:depth]),
            timestamp_ms=ts,
            received_ms=int(time.time() * 1000),
        )

    # ---------- streaming (poll loop disguised as a stream) ----------

    async def watch_ticker(self) -> AsyncIterator[Ticker]:
        """REST-poll loop emitting Ticker objects at `poll_interval` cadence.

        Matches the interface of ccxt.pro's watch_ticker. On transient
        errors it logs and continues — upstream aggregator handles crashes
        via the connector loop's backoff.
        """
        while True:
            t = await self.fetch_ticker()
            if t is not None:
                yield t
            await asyncio.sleep(self.poll_interval)

    async def watch_orderbook(self, depth: int = 20) -> AsyncIterator[OrderBook]:
        while True:
            ob = await self.fetch_orderbook(depth=depth)
            if ob is not None:
                yield ob
            await asyncio.sleep(self.poll_interval)
