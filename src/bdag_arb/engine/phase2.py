"""Phase 2 orchestrator — aggregator + opportunity + safety + paper trader.

Entry point: `python -m bdag_arb.engine.phase2`

This wraps the Phase 1 Aggregator and adds:
  - OpportunityScanner (scans tickers every poll_interval)
  - CircuitBreakers (checked every scan)
  - PaperTrader (executes actionable signals against simulated inventory)
  - PaperGate (tracks 48h readiness)

Inventory is seeded synthetically to each enabled venue at startup so we can
paper-trade without any real balances. The seed size = max_position_usd from
config/venues.yaml, split 50/50 between BDAG and USDT at the current mid.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import time
from decimal import Decimal
from pathlib import Path
from typing import Optional

from ..config import Config, load_config, check_killswitch, enabled_venues
from ..storage.sqlite_store import SqliteStore
from .aggregator import Aggregator
from .fees import FeeBook
from .opportunity import OpportunityConfig, OpportunityScanner
from .paper_gate import PaperGate
from .paper_trader import PaperTrader
from .position import PositionBook
from .safety import CircuitBreakers

log = logging.getLogger(__name__)

ZERO = Decimal("0")


class Phase2Engine:
    def __init__(self, cfg: Config, store: SqliteStore):
        self.cfg = cfg
        self.store = store

        self.aggregator = Aggregator(cfg, store)
        self.fee_book = FeeBook.from_yaml_dict(cfg.fees)
        self.positions = PositionBook()
        self.circuit = CircuitBreakers(cfg.safety)
        self.scanner = OpportunityScanner(
            OpportunityConfig(
                signal=cfg.signal,
                execution=cfg.execution,
                fee_book=self.fee_book,
            )
        )
        self.paper_trader = PaperTrader(
            position_book=self.positions,
            fee_book=self.fee_book,
            circuit=self.circuit,
            store=store,
        )
        self.paper_gate = PaperGate(cfg.paper_gate)

        self._stop = asyncio.Event()
        self._seeded = False
        self._signals_scanned = 0
        self._started_at: float = 0.0
        # Grace period: after startup, ignore circuit checks for N seconds so
        # venues have time to connect and deliver their first tick. Without
        # this, the first scan can fire before all venues are online and trip
        # min_venues_online immediately.
        self._startup_grace_seconds: float = 30.0
        # Signal cooldown: don't re-fire the same (buy_venue, sell_venue) arb
        # more than once every N seconds. In a live book we'd fill once and
        # the book would shift; the REST-polled quotes here don't model that,
        # so without a cooldown we burn through inventory at 30 trades/minute
        # for the same static edge. This gives a realistic signal rate.
        self._signal_cooldown_seconds: float = 30.0
        self._last_signal_at: dict[tuple[str, str], float] = {}
        # Paper inventory seed values — remembered so we can re-top-up when a
        # venue's inventory depletes. Live mode (Phase 5) will not use this.
        self._paper_seed_base: dict[str, Decimal] = {}
        self._paper_seed_quote: dict[str, Decimal] = {}

    async def start(self) -> None:
        log.info("=" * 66)
        log.info("Phase 2 engine starting")
        log.info("  paper_mode = %s", self.cfg.paper_mode)
        log.info("  enabled    = %s  (live switch)", self.cfg.enabled)
        log.info("  min_net_edge_bps = %s", self.cfg.signal.min_net_edge_bps)
        log.info("  max_trade_usd    = %s", self.cfg.execution.max_trade_usd)
        log.info("  daily_loss_cap   = %s", self.cfg.safety.daily_loss_circuit_usd)
        log.info("=" * 66)

        if not self.cfg.paper_mode:
            log.critical("paper_mode=false in Phase 2 — refusing to start. "
                         "Phase 2 is paper-trading only. Phase 5 is live.")
            return

        self._started_at = time.time()
        aggregator_task = asyncio.create_task(self.aggregator.start())
        scan_task = asyncio.create_task(self._scan_loop())
        report_task = asyncio.create_task(self._report_loop())
        kill_task = asyncio.create_task(self._killswitch_watch())

        try:
            await self._stop.wait()
        finally:
            log.info("Phase 2 engine stopping")
            self.aggregator.stop()
            for t in (aggregator_task, scan_task, report_task, kill_task):
                t.cancel()

    def _maybe_seed_inventory(self) -> None:
        """Once we have quotes from ALL enabled venues (or grace expires),
        seed synthetic inventory on each venue."""
        if self._seeded:
            return
        tickers = self.aggregator.tickers
        if not tickers:
            return
        enabled = list(enabled_venues(self.cfg))
        have_all = all(v.name in tickers for v in enabled)
        grace_elapsed = (time.time() - self._started_at) >= self._startup_grace_seconds
        if not (have_all or grace_elapsed):
            # Wait for stragglers. Log once every 5s so the user sees why.
            missing = [v.name for v in enabled if v.name not in tickers]
            log.info("Waiting for venues to connect (have=%s, missing=%s)",
                     sorted(tickers.keys()), missing)
            return
        # In paper mode we use a synthetic seed calibrated to match the real
        # $1,237 working capital split across the ENABLED venue count.
        # Phase B enables 4 venues (lbank, bitmart, coinstore, pionex) so
        # per-venue seed = $1237/4 ≈ $309. At $5 trades, that's ~60 trades
        # of headroom per side before a rebalance — plenty for the 48h gate
        # given the 30s signal cooldown caps us at ~2/min max.
        # Live mode (Phase 5) uses real venue balances via fetch_balance,
        # not this seed.
        # Paper capital is configurable via env so scheduled tasks can run
        # different capital tiers without code edits.
        #   PAPER_USDT_TOTAL = total USDT across all venues
        #   PAPER_BDAG_TOTAL = total BDAG (base asset) across all venues
        # Legacy PAPER_TOTAL_CAPITAL_USD still supported: split 50/50.
        import os as _os
        _usdt_env = _os.getenv("PAPER_USDT_TOTAL")
        _bdag_env = _os.getenv("PAPER_BDAG_TOTAL")
        if _usdt_env and _bdag_env:
            _usdt_total = Decimal(_usdt_env)
            _bdag_total = Decimal(_bdag_env)
            _asymmetric = True
        else:
            _total = Decimal(_os.getenv("PAPER_TOTAL_CAPITAL_USD", "1237"))
            PAPER_SEED_USD_PER_VENUE = _total / Decimal(max(1, len(enabled)))
            _asymmetric = False
        _n = Decimal(max(1, len(enabled)))
        for v in enabled:
            if v.name not in tickers:
                log.warning("Seeding without %s — it never delivered a tick within grace period", v.name)
                continue
            mid = tickers[v.name].mid
            if mid <= ZERO:
                continue
            if _asymmetric:
                base = _bdag_total / _n               # BDAG per venue
                quote = _usdt_total / _n              # USDT per venue
            else:
                half_usd = PAPER_SEED_USD_PER_VENUE / Decimal("2")
                base = half_usd / mid
                quote = half_usd
            self.positions.seed(v.name, base, quote)
            self._paper_seed_base[v.name] = base
            self._paper_seed_quote[v.name] = quote
            log.info("Seeded %s: %.2f BDAG + %.2f USDT (@ mid %.6f)",
                     v.name, float(base), float(quote), float(mid))
        if self.positions.balances:
            self._seeded = True
            log.info("INVENTORY SEEDED on %d venue(s): %s", len(self.positions.balances),
                     sorted(self.positions.balances.keys()))

    async def _scan_loop(self) -> None:
        interval = max(0.5, self.cfg.poll_interval_seconds)
        while not self._stop.is_set():
            await asyncio.sleep(interval)
            self._maybe_seed_inventory()
            if not self._seeded:
                continue

            tickers = dict(self.aggregator.tickers)
            # Drop stale venues from the scan
            now_ms = int(time.time() * 1000)
            fresh = {
                v: t for v, t in tickers.items()
                if (now_ms - t.received_ms) <= self.cfg.signal.max_quote_age_ms * 3
            }

            # Circuit breakers first
            reason = self.circuit.check_all(fresh, online_count=len(fresh))
            if reason is not None:
                log.critical("CIRCUIT TRIPPED: %s — halting Phase 2 engine", reason)
                self.store.record_safety_event("circuit_tripped", reason)
                self._stop.set()
                return

            signal_obj = self.scanner.scan(fresh)
            if signal_obj is None:
                continue

            # Signal cooldown — suppress repeat fires of the same arb pair
            # within the cooldown window. Scanner is still free to detect it,
            # we just don't emit/execute it. This keeps trade rate realistic.
            if signal_obj.actionable:
                pair_key = (signal_obj.buy_venue, signal_obj.sell_venue)
                now = time.time()
                last = self._last_signal_at.get(pair_key, 0.0)
                if (now - last) < self._signal_cooldown_seconds:
                    continue
                self._last_signal_at[pair_key] = now

            self._signals_scanned += 1
            self.store.record_signal(signal_obj)

            if signal_obj.actionable:
                log.info(
                    "SIGNAL  %s  buy=%s@%.6f sell=%s@%.6f "
                    "gross=%.1fbp fees=%.1fbp slip=%.1fbp NET=%.1fbp exp=$%.3f",
                    signal_obj.id,
                    signal_obj.buy_venue, float(signal_obj.buy_price),
                    signal_obj.sell_venue, float(signal_obj.sell_price),
                    float(signal_obj.gross_edge_bps),
                    float(signal_obj.fees_bps),
                    float(signal_obj.slippage_bps),
                    float(signal_obj.net_edge_bps),
                    float(signal_obj.expected_pnl_usd),
                )
                self.paper_gate.on_signal_accepted()
                fill = self.paper_trader.execute(signal_obj)
                if fill.rejected:
                    # Inventory-state rejections (insufficient_quote/insufficient_base)
                    # are NOT execution errors — they're a signal that we need to
                    # rebalance, not a bug. Only count genuine errors (circuit trips,
                    # unhandled exceptions, venue errors) against the paper gate.
                    reason = fill.rejection_reason or ""
                    is_inventory_state = reason.startswith("insufficient_")
                    if not is_inventory_state:
                        self.paper_gate.on_execution_error()
                    log.warning("  paper fill REJECTED: %s", reason)
                    # Paper-only auto-rebalance: top up the depleted side back
                    # to the seed level. This is fake money and the goal of
                    # paper mode is to prove the signal pipeline, not to
                    # model real-world inventory constraints (that's a Phase
                    # 4 concern — real rebalancer + on-chain transfers).
                    if is_inventory_state:
                        self._paper_rebalance()
                else:
                    self.paper_gate.on_fill(fill.net_pnl_usd)
                    log.info("  paper fill OK  net=$%.3f  cumulative=$%.2f",
                             float(fill.net_pnl_usd),
                             float(self.paper_trader.total_net_pnl_usd))

    def _paper_rebalance(self) -> None:
        """Reset paper inventory back to the seed level on all venues.

        Called when a venue rejects with insufficient_base/quote. In reality
        an ops loop would move BDAG from one venue to another; here we just
        reset the numbers. This is paper-only — Phase 5 live will not call it.
        """
        for venue, seed_base in self._paper_seed_base.items():
            seed_quote = self._paper_seed_quote.get(venue, ZERO)
            self.positions.seed(venue, seed_base, seed_quote)
        log.info("PAPER REBALANCE — all venues reset to seed inventory")

    async def _report_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(60)
            self._log_report()

    def _log_report(self) -> None:
        gate = self.paper_gate.status()
        log.info("-" * 66)
        log.info("PAPER GATE  passed=%s  runtime=%.1fh  signals=%d  pnl=$%.2f  errors=%d",
                 gate.passed, gate.hours_running, gate.signals_accepted,
                 float(gate.net_pnl_usd), gate.execution_errors)
        if gate.failing_criteria:
            log.info("  failing: %s", ", ".join(gate.failing_criteria))
        log.info("PAPER TRADES  executed=%d  rejected=%d  cumulative=$%.2f",
                 self.paper_trader.executed_count,
                 self.paper_trader.rejected_count,
                 float(self.paper_trader.total_net_pnl_usd))
        log.info("-" * 66)

    async def _killswitch_watch(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(2)
            if check_killswitch(self.cfg):
                log.critical("KILLSWITCH detected — halting Phase 2")
                self._stop.set()

    def stop(self) -> None:
        self._stop.set()


async def run_phase2(root: str = ".") -> None:
    cfg = load_config(root)
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    Path(cfg.log_dir).mkdir(parents=True, exist_ok=True)
    Path("./data").mkdir(parents=True, exist_ok=True)

    store = SqliteStore(cfg.database_url)
    store.init_schema()

    engine = Phase2Engine(cfg, store)

    loop = asyncio.get_event_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, engine.stop)
        except NotImplementedError:
            pass  # Windows

    await engine.start()


if __name__ == "__main__":
    asyncio.run(run_phase2())
