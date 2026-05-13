"""Price aggregator.

Fans out over all enabled venues, pulls tickers (and optionally orderbooks)
in parallel, normalizes, and writes to:
  1. An in-memory state dict (read by the opportunity engine)
  2. SQLite (for post-hoc analysis)

Phase 1 goal: run this against the 5 real venues and prove we can collect
clean cross-venue BDAG quotes at ~2s intervals with 95%+ venue uptime.
"""
from __future__ import annotations
import asyncio
import logging
import signal
import time
from decimal import Decimal
from pathlib import Path

from ..config import Config, load_config, check_killswitch, enabled_venues
from ..connectors.ccxt_connector import CCXTConnector
from ..connectors.rest_connector import RestConnector
from ..models import Ticker
from ..storage.sqlite_store import SqliteStore

log = logging.getLogger(__name__)


class Aggregator:
    """Owns all venue connectors and the shared in-memory state."""

    def __init__(self, cfg: Config, store: SqliteStore):
        self.cfg = cfg
        self.store = store
        self.tickers: dict[str, Ticker] = {}        # venue -> latest ticker
        self.connectors: dict = {}   # venue -> CCXTConnector or RestConnector
        self._stop = asyncio.Event()
        self._tick_count = 0
        self._started_at = time.time()

    async def start(self) -> None:
        log.info("Aggregator starting — paper_mode=%s enabled=%s",
                 self.cfg.paper_mode, self.cfg.enabled)

        if check_killswitch(self.cfg):
            log.critical("KILLSWITCH file present — refusing to start")
            return

        for v in enabled_venues(self.cfg):
            if v.connector_type == "rest":
                conn = RestConnector(
                    venue=v.name,
                    symbol=v.symbol,
                )
                log.info("%s: using RestConnector (custom REST, data-only)", v.name)
            else:
                conn = CCXTConnector(
                    venue=v.name,
                    ccxt_id=v.ccxt_id,
                    symbol=v.symbol,
                    api_key=v.api_key,
                    api_secret=v.api_secret,
                    api_password=v.api_password,
                    execute=v.execute and self.cfg.enabled,
                )
            self.connectors[v.name] = conn

        tasks = []
        for name, conn in self.connectors.items():
            tasks.append(asyncio.create_task(self._run_venue(name, conn)))
        tasks.append(asyncio.create_task(self._run_summary_loop()))
        tasks.append(asyncio.create_task(self._run_killswitch_watch()))

        try:
            await self._stop.wait()
        finally:
            log.info("Aggregator stopping — closing connectors")
            # Close connectors FIRST so ccxt.pro can gracefully shut down its
            # websocket receive loops. If we cancel the venue tasks before
            # closing, aiohttp logs a pile of noisy CancelledError tracebacks.
            for conn in self.connectors.values():
                try:
                    await conn.close()
                except Exception as e:
                    log.warning("Close failed for %s: %s", conn.venue, e)
            for t in tasks:
                t.cancel()
            # Give cancelled tasks a moment to unwind cleanly
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_venue(self, name: str, conn: CCXTConnector) -> None:
        """Run the ticker watch loop for one venue with error recovery."""
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await conn.connect()
                async for ticker in conn.watch_ticker():
                    if self._stop.is_set():
                        break
                    if ticker is None:
                        continue
                    self.tickers[name] = ticker
                    self._tick_count += 1
                    self.store.record_ticker(ticker)
                    backoff = 1.0
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.error("%s venue loop crashed: %s; backoff %.1fs", name, e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    async def _run_summary_loop(self) -> None:
        """Every 15s, log aggregate state for monitoring."""
        while not self._stop.is_set():
            await asyncio.sleep(15)
            self._log_summary()

    async def _run_killswitch_watch(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(2)
            if check_killswitch(self.cfg):
                log.critical("KILLSWITCH file detected — shutting down aggregator")
                self._stop.set()

    def _log_summary(self) -> None:
        if not self.tickers:
            log.info("No tickers yet — all venues quiet or disconnected")
            return

        # Compute current best buy / best sell across venues
        by_ask = sorted(self.tickers.items(), key=lambda kv: kv[1].ask)
        by_bid = sorted(self.tickers.items(), key=lambda kv: kv[1].bid, reverse=True)
        best_ask_venue, best_ask_t = by_ask[0]
        best_bid_venue, best_bid_t = by_bid[0]

        gross_edge_bps = Decimal(0)
        if best_ask_t.ask > 0:
            gross_edge_bps = ((best_bid_t.bid - best_ask_t.ask) / best_ask_t.ask) * 10_000

        online = len(self.tickers)
        total = len(self.connectors)
        runtime = time.time() - self._started_at
        rate = self._tick_count / runtime if runtime > 0 else 0

        log.info(
            "venues=%d/%d ticks=%d (%.1f/s) best_buy=%s@%s best_sell=%s@%s gross_edge=%.1fbp",
            online, total, self._tick_count, rate,
            best_ask_venue, best_ask_t.ask,
            best_bid_venue, best_bid_t.bid,
            float(gross_edge_bps),
        )

    def stop(self) -> None:
        self._stop.set()


async def run_aggregator(root: str = ".") -> None:
    cfg = load_config(root)
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    Path(cfg.log_dir).mkdir(parents=True, exist_ok=True)
    Path("./data").mkdir(parents=True, exist_ok=True)

    store = SqliteStore(cfg.database_url)
    store.init_schema()

    agg = Aggregator(cfg, store)

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, agg.stop)
        except NotImplementedError:
            pass  # Windows doesn't support add_signal_handler

    await agg.start()


if __name__ == "__main__":
    asyncio.run(run_aggregator())
