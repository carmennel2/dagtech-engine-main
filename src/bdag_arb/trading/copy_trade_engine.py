"""Copy-Trade Engine — mirrors leader positions from BingX leaderboard.

Architecture:
  1. LeaderDiscovery fetches & ranks BingX top traders every 5 min
  2. CopyTradeEngine polls each followed leader's positions
  3. When a leader opens/closes a position, the engine mirrors it on our exchange pool
  4. Trades are allocated to Copy bots via BotAllocator (same cap/settlement as arb)
  5. Settlement events flow through the same 12h cycle + webhook pipeline

This replaces the old copy_engine.py which only mirrored internal arb signals.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, Optional

from .exchange_connector import ExchangePool, OrderSide, OrderType, ExchangeId
from .leader_discovery import (
    DiscoveryConfig,
    LeaderDiscovery,
    LeaderPosition,
    LeaderProfile,
)

log = logging.getLogger(__name__)


@dataclass
class CopyTradeConfig:
    """Configuration for the copy trading engine."""
    scan_interval_secs: float = 5.0       # poll leader positions every 5s
    max_position_size_usdt: float = 500.0 # max single position mirror size
    min_position_size_usdt: float = 10.0  # minimum to bother mirroring
    max_leaders_followed: int = 5         # max concurrent leaders
    leverage_cap: int = 5                 # max leverage we'll use (safety)
    slippage_buffer_pct: float = 0.2      # 0.2% slippage allowance
    dry_run: bool = False
    # Pair mapping: we convert leader's futures pairs to spot where needed
    spot_only: bool = True  # if True, only mirror as spot (no leverage)


@dataclass
class MirroredPosition:
    """Tracks a mirrored position from a leader."""
    position_id: str
    leader_id: str
    symbol: str
    side: str            # "buy" or "sell"
    entry_price: float
    size_usdt: float
    exchange_id: ExchangeId
    order_id: Optional[str] = None
    exit_price: Optional[float] = None
    realized_pnl: float = 0.0
    status: str = "open"   # open, closed, failed
    opened_at_ms: int = 0
    closed_at_ms: int = 0


@dataclass
class CopyTradeSignal:
    """Signal emitted when a copy trade executes (for bot allocation)."""
    signal_id: str
    ts_ms: int
    leader_id: str
    symbol: str
    side: str
    entry_price: float
    exit_price: float
    size_usd: float
    gross_pnl_usd: float


class CopyTradeEngine:
    """Mirrors external leader trades onto our exchange pool.

    Flow:
    1. Admin/user selects leaders via API → stored in _followed_leaders
    2. Engine polls each leader's positions via LeaderDiscovery
    3. New positions → open mirror trade on our best exchange
    4. Closed positions → close mirror trade, calculate P&L
    5. Each completed trade → emits CopyTradeSignal for BotAllocator
    """

    def __init__(
        self,
        pool: ExchangePool,
        config: CopyTradeConfig | None = None,
        discovery_config: DiscoveryConfig | None = None,
    ):
        self.pool = pool
        self.config = config or CopyTradeConfig()
        self.discovery = LeaderDiscovery(discovery_config)

        # Leaders the user has chosen to follow
        self._followed_leaders: dict[str, LeaderProfile] = {}
        # Active mirrored positions keyed by "{leader_id}:{symbol}"
        self._positions: dict[str, MirroredPosition] = {}
        # Completed trades for allocation
        self._pending_signals: list[CopyTradeSignal] = []
        # Callback for when a copy trade completes
        self._on_signal: Optional[Callable[[CopyTradeSignal], None]] = None

        self._running = False
        self._stats = {
            "positions_opened": 0,
            "positions_closed": 0,
            "total_pnl": 0.0,
            "errors": 0,
        }

    def set_on_signal(self, callback: Callable[[CopyTradeSignal], None]):
        """Register callback for completed copy trades."""
        self._on_signal = callback

    # ── Leader Management ────────────────────────────────────────

    def follow_leader(self, trader_id: str) -> bool:
        """Start following a leader. Returns False if already at max."""
        if len(self._followed_leaders) >= self.config.max_leaders_followed:
            log.warning("Max leaders reached (%d)", self.config.max_leaders_followed)
            return False
        leader = self.discovery.get_leader(trader_id)
        if not leader:
            log.warning("Leader %s not found in rankings", trader_id)
            return False
        self._followed_leaders[trader_id] = leader
        log.info("Now following leader: %s (%s)", leader.nickname, trader_id)
        return True

    def unfollow_leader(self, trader_id: str):
        """Stop following a leader. Open positions remain until closed."""
        self._followed_leaders.pop(trader_id, None)
        log.info("Unfollowed leader: %s", trader_id)

    def get_followed_leaders(self) -> list[LeaderProfile]:
        return list(self._followed_leaders.values())

    # ── Engine Lifecycle ─────────────────────────────────────────

    async def start(self):
        """Start the copy trading engine."""
        self._running = True
        log.info(
            "Copy trade engine starting. Dry run: %s, Max leaders: %d",
            self.config.dry_run, self.config.max_leaders_followed,
        )

        # Start leader discovery in background
        discovery_task = asyncio.create_task(self.discovery.start())

        # Wait for initial rankings (up to 30s)
        for _ in range(30):
            if self.discovery.get_rankings():
                break
            await asyncio.sleep(1)

        # Main position mirroring loop
        try:
            while self._running:
                await self._tick()
                await asyncio.sleep(self.config.scan_interval_secs)
        finally:
            await self.discovery.stop()

    async def stop(self):
        self._running = False
        log.info(
            "Copy trade engine stopped. Opened: %d, Closed: %d, PnL: $%.2f",
            self._stats["positions_opened"],
            self._stats["positions_closed"],
            self._stats["total_pnl"],
        )

    async def _tick(self):
        """One scan cycle: check each leader's positions and mirror changes."""
        for leader_id, leader in list(self._followed_leaders.items()):
            try:
                positions = await self.discovery.get_leader_positions(leader_id)
                await self._sync_positions(leader_id, positions)
            except Exception as e:
                self._stats["errors"] += 1
                log.error("Copy tick error for leader %s: %s", leader_id, e)

    async def _sync_positions(
        self, leader_id: str, leader_positions: list[LeaderPosition]
    ):
        """Sync our mirrored positions with the leader's current positions."""
        leader_symbols = {p.symbol for p in leader_positions}

        # Detect closed positions (leader no longer holds them)
        for key in list(self._positions.keys()):
            if not key.startswith(f"{leader_id}:"):
                continue
            pos = self._positions[key]
            if pos.status != "open":
                continue
            symbol = key.split(":", 1)[1]
            if symbol not in leader_symbols:
                await self._close_position(pos)

        # Detect new positions
        for lp in leader_positions:
            key = f"{leader_id}:{lp.symbol}"
            if key in self._positions and self._positions[key].status == "open":
                continue  # already mirrored
            await self._open_position(leader_id, lp)

    async def _open_position(self, leader_id: str, lp: LeaderPosition):
        """Mirror a new leader position."""
        # Convert leader position to spot order
        side = "buy" if lp.side.lower() in ("long", "buy") else "sell"

        # Scale position size (we don't use leverage if spot_only)
        size_usdt = min(lp.size_usd, self.config.max_position_size_usdt)
        if size_usdt < self.config.min_position_size_usdt:
            return

        # Pick the exchange with best available liquidity
        active = self.pool.active_exchanges
        if not active:
            return
        exchange_id = active[0]  # TODO: smart routing based on book depth

        pos_id = f"copy-{uuid.uuid4().hex[:8]}"
        position = MirroredPosition(
            position_id=pos_id,
            leader_id=leader_id,
            symbol=lp.symbol,
            side=side,
            entry_price=lp.entry_price,
            size_usdt=size_usdt,
            exchange_id=exchange_id,
            opened_at_ms=int(time.time() * 1000),
        )

        if not self.config.dry_run:
            try:
                connector = self.pool.get_connector(exchange_id)
                amount = size_usdt / lp.entry_price
                order = await connector.place_order(
                    symbol=lp.symbol,
                    side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                    amount=amount,
                    order_type=OrderType.MARKET,
                )
                position.order_id = order.order_id
                position.entry_price = order.price
            except Exception as e:
                log.error("Failed to open mirror position %s: %s", pos_id, e)
                self._stats["errors"] += 1
                return
        else:
            log.info(
                "[DRY] Copy open: %s %s %.2f USDT @ $%.6f (leader %s)",
                side.upper(), lp.symbol, size_usdt, lp.entry_price, leader_id,
            )

        key = f"{leader_id}:{lp.symbol}"
        self._positions[key] = position
        self._stats["positions_opened"] += 1
        log.info(
            "Mirrored %s position: %s %s $%.2f on %s",
            leader_id[:8], side, lp.symbol, size_usdt, exchange_id.value,
        )

    async def _close_position(self, pos: MirroredPosition):
        """Close a mirrored position and emit trade signal."""
        close_side = "sell" if pos.side == "buy" else "buy"
        exit_price = pos.entry_price  # will be updated by actual order

        if not self.config.dry_run:
            try:
                connector = self.pool.get_connector(pos.exchange_id)
                amount = pos.size_usdt / pos.entry_price
                order = await connector.place_order(
                    symbol=pos.symbol,
                    side=OrderSide.SELL if close_side == "sell" else OrderSide.BUY,
                    amount=amount,
                    order_type=OrderType.MARKET,
                )
                exit_price = order.price
            except Exception as e:
                log.error("Failed to close mirror position %s: %s", pos.position_id, e)
                self._stats["errors"] += 1
                return
        else:
            # Simulate a small profit in dry run
            if pos.side == "buy":
                exit_price = pos.entry_price * 1.002  # +0.2% simulated
            else:
                exit_price = pos.entry_price * 0.998
            log.info("[DRY] Copy close: %s %s @ $%.6f", pos.symbol, close_side, exit_price)

        # Calculate P&L
        amount = pos.size_usdt / pos.entry_price
        if pos.side == "buy":
            pnl = amount * (exit_price - pos.entry_price)
        else:
            pnl = amount * (pos.entry_price - exit_price)

        pos.exit_price = exit_price
        pos.realized_pnl = pnl
        pos.status = "closed"
        pos.closed_at_ms = int(time.time() * 1000)

        self._stats["positions_closed"] += 1
        self._stats["total_pnl"] += pnl

        # Emit signal for BotAllocator
        signal = CopyTradeSignal(
            signal_id=f"COPY_{pos.position_id}",
            ts_ms=pos.closed_at_ms,
            leader_id=pos.leader_id,
            symbol=pos.symbol,
            side=pos.side,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            size_usd=pos.size_usdt,
            gross_pnl_usd=pnl,
        )

        if self._on_signal:
            self._on_signal(signal)

        log.info(
            "Closed mirror %s: %s PnL=$%.4f (%s)",
            pos.position_id, pos.symbol, pnl, pos.leader_id[:8],
        )

    # ── Stats ────────────────────────────────────────────────────

    def get_stats(self) -> dict:
        open_positions = sum(
            1 for p in self._positions.values() if p.status == "open"
        )
        return {
            "running": self._running,
            "dry_run": self.config.dry_run,
            "leaders_followed": len(self._followed_leaders),
            "open_positions": open_positions,
            "discovery": self.discovery.get_stats(),
            **self._stats,
        }
