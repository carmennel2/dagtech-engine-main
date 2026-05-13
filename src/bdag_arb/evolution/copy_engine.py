"""Copy-Trading Engine — mirrors leader bot trades to follower bots.

Per DAG Evolution spec:
  - Copy bots follow a "leader" arbitrage bot's signals
  - Same tier/cap/settlement mechanics as arb bots
  - Leader bot is an internal arb engine instance (not user-facing)
  - Copy bot allocation is proportional to loaded_usd
  - Copy trade latency target: <500ms after leader signal

Architecture:
  1. Arb engine emits a TradeSignal when it executes
  2. CopyEngine receives the signal via internal event bus
  3. Allocates across all active Copy bots via BotAllocator
  4. Same cap/settlement/outbox pipeline as arb bots

This module provides the bridge between the arb engine's signals
and the copy-trading bot attribution layer.
"""
from __future__ import annotations

import logging
import time
import threading
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Optional

from .bot_registry import BotRegistry, BotType
from .bot_allocator import BotAllocator, AllocationResult
from .cap_enforcer import CapEnforcer

log = logging.getLogger(__name__)


@dataclass
class CopySignal:
    """A signal from the leader arb engine to be copied."""
    signal_id: str
    ts_ms: int
    symbol: str
    buy_venue: str
    sell_venue: str
    buy_price: float
    sell_price: float
    size_usd: float
    gross_pnl_usd: float
    leader_bot_id: Optional[str] = None


class CopyEngine:
    """Receives arb signals and allocates them across Copy bots.

    Usage:
        copy_engine = CopyEngine(allocator)
        copy_engine.start()

        # When arb engine completes a trade:
        copy_engine.on_leader_trade(CopySignal(...))
    """

    def __init__(
        self,
        allocator: BotAllocator,
        max_queue_size: int = 10_000,
    ):
        self.allocator = allocator
        self._queue: deque[CopySignal] = deque(maxlen=max_queue_size)
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._running = False
        self._worker: Optional[threading.Thread] = None
        self._stats = {
            "signals_received": 0,
            "signals_processed": 0,
            "signals_dropped": 0,
            "total_allocated_usd": 0.0,
            "errors": 0,
        }
        # Optional callback after each allocation
        self._on_allocated: Optional[Callable[[AllocationResult], None]] = None

    def on_leader_trade(self, signal: CopySignal):
        """Called by the arb engine when a trade completes.

        Thread-safe. Drops oldest signal if queue is full.
        """
        self._stats["signals_received"] += 1

        if len(self._queue) >= self._queue.maxlen:
            self._stats["signals_dropped"] += 1
            log.warning("Copy signal queue full — dropping oldest")

        self._queue.append(signal)
        self._event.set()  # Wake up worker

    def start(self):
        """Start the copy engine worker thread."""
        if self._running:
            return
        self._running = True
        self._worker = threading.Thread(
            target=self._worker_loop, daemon=True, name="copy-engine"
        )
        self._worker.start()
        log.info("Copy engine started")

    def stop(self):
        """Stop the copy engine."""
        self._running = False
        self._event.set()
        if self._worker:
            self._worker.join(timeout=5)
        log.info("Copy engine stopped")

    def _worker_loop(self):
        while self._running:
            self._event.wait(timeout=1.0)
            self._event.clear()

            while self._queue and self._running:
                signal = self._queue.popleft()
                try:
                    self._process_signal(signal)
                except Exception as e:
                    self._stats["errors"] += 1
                    log.error("Copy engine error processing %s: %s", signal.signal_id, e)

    def _process_signal(self, signal: CopySignal):
        """Allocate a leader trade across all active Copy bots."""
        latency_ms = (time.time() * 1000) - signal.ts_ms

        result = self.allocator.allocate_trade(
            signal_id=f"COPY_{signal.signal_id}",
            ts_ms=signal.ts_ms,
            bot_type=BotType.COPY,
            symbol=signal.symbol,
            buy_venue=signal.buy_venue,
            sell_venue=signal.sell_venue,
            buy_price=signal.buy_price,
            sell_price=signal.sell_price,
            size_usd=signal.size_usd,
            gross_pnl_usd=signal.gross_pnl_usd,
        )

        self._stats["signals_processed"] += 1
        self._stats["total_allocated_usd"] += float(result.total_capped_pnl_usd)

        log.info(
            "Copy trade %s → %d bots, capped=$%.4f, latency=%.0fms",
            signal.signal_id,
            len(result.bot_allocations),
            result.total_capped_pnl_usd,
            latency_ms,
        )

        if self._on_allocated:
            self._on_allocated(result)

    def get_stats(self) -> dict:
        return dict(self._stats)

    def set_on_allocated(self, callback: Callable[[AllocationResult], None]):
        """Register a callback invoked after each copy allocation."""
        self._on_allocated = callback
