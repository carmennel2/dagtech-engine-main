"""Bot Allocator — splits pooled engine P&L across active bots proportionally.

The arbitrage engine operates on a pooled account (company-controlled).
When a trade completes, this module:
  1. Looks up all ACTIVE bots of the relevant type (Arb or Copy)
  2. Allocates P&L proportionally by each bot's loaded_usd
  3. Applies the daily cap via CapEnforcer per bot
  4. Records per-bot trades and updates cumulative yield
  5. Feeds SettlementBuilder at 12h intervals

This bridges the gap between "pooled engine trades" and "per-bot attribution"
as required by the DAG Evolution spec.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from .bot_registry import BotInstance, BotRegistry, BotType, ZERO
from .cap_enforcer import CapEnforcer, CappedResult
from .settlement import TradeDigest

log = logging.getLogger(__name__)


@dataclass
class BotAllocation:
    """Result of allocating a trade's P&L to a single bot."""
    bot: BotInstance
    share_pct: Decimal
    gross_pnl_usd: Decimal
    capped_result: CappedResult
    trade_digest: TradeDigest
    retired: bool = False


@dataclass
class AllocationResult:
    """Full result of allocating a trade across all bots."""
    signal_id: str
    total_gross_pnl_usd: Decimal
    total_capped_pnl_usd: Decimal
    total_surplus_usd: Decimal
    bot_allocations: list[BotAllocation]
    bots_retired: list[str]


class BotAllocator:
    """Allocates pooled engine P&L to individual bot instances."""

    def __init__(self, registry: BotRegistry, cap_enforcer: CapEnforcer):
        self.registry = registry
        self.cap_enforcer = cap_enforcer

    def allocate_trade(
        self,
        signal_id: str,
        ts_ms: int,
        bot_type: BotType,
        symbol: str,
        buy_venue: str,
        sell_venue: str,
        buy_price: float,
        sell_price: float,
        size_usd: float,
        gross_pnl_usd: float,
    ) -> AllocationResult:
        """Allocate a single pooled trade across all active bots of the given type.

        The engine's total trade P&L is split proportionally by each bot's
        loaded_usd relative to the total pool.
        """
        active_bots = self.registry.get_active_bots(bot_type=bot_type)
        if not active_bots:
            log.warning("No active %s bots — trade %s unallocated", bot_type.value, signal_id)
            return AllocationResult(
                signal_id=signal_id,
                total_gross_pnl_usd=Decimal(str(gross_pnl_usd)),
                total_capped_pnl_usd=ZERO,
                total_surplus_usd=Decimal(str(gross_pnl_usd)),  # all goes to company
                bot_allocations=[],
                bots_retired=[],
            )

        # Calculate total pool size
        total_loaded = sum(b.loaded_usd for b in active_bots)
        if total_loaded <= ZERO:
            log.warning("Total loaded_usd is zero — cannot allocate")
            return AllocationResult(
                signal_id=signal_id,
                total_gross_pnl_usd=Decimal(str(gross_pnl_usd)),
                total_capped_pnl_usd=ZERO,
                total_surplus_usd=Decimal(str(gross_pnl_usd)),
                bot_allocations=[],
                bots_retired=[],
            )

        gross_decimal = Decimal(str(gross_pnl_usd))
        allocations: list[BotAllocation] = []
        retired_bots: list[str] = []
        total_capped = ZERO
        total_surplus = ZERO

        for bot in active_bots:
            # Proportional share
            share_pct = bot.loaded_usd / total_loaded
            bot_gross = gross_decimal * share_pct

            # Apply daily cap
            capped = self.cap_enforcer.apply_cap(bot, bot_gross)
            total_capped += capped.capped_pnl_usd
            total_surplus += capped.surplus_usd

            # Build trade digest for Merkle tree
            digest = TradeDigest(
                signal_id=signal_id,
                ts_ms=ts_ms,
                buy_venue=buy_venue,
                sell_venue=sell_venue,
                size_usd=float(bot_gross.quantize(Decimal("0.01"))),
                pnl_usd=float(capped.capped_pnl_usd.quantize(Decimal("0.0001"))),
            )

            # Record the per-bot trade
            self.registry.record_bot_trade(
                bot_id=bot.bot_id,
                signal_id=signal_id,
                ts_ms=ts_ms,
                symbol=symbol,
                buy_venue=buy_venue,
                sell_venue=sell_venue,
                buy_price=buy_price,
                sell_price=sell_price,
                size_usd=float(bot_gross),
                gross_pnl=float(bot_gross),
                capped_pnl=float(capped.capped_pnl_usd),
                surplus=float(capped.surplus_usd),
            )

            # Update cumulative yield
            self.registry.update_bot_pnl(
                bot_id=bot.bot_id,
                pnl_usd=capped.capped_pnl_usd,
                yield_bps=capped.yield_bps,
                trades=1,
            )

            # Check lifespan retirement
            is_retired = self.cap_enforcer.check_lifespan(bot, capped.yield_bps)
            if is_retired:
                retired_bots.append(bot.bot_id)

            allocations.append(BotAllocation(
                bot=bot,
                share_pct=share_pct,
                gross_pnl_usd=bot_gross,
                capped_result=capped,
                trade_digest=digest,
                retired=is_retired,
            ))

        log.info(
            "Allocated trade %s across %d bots: gross=$%.4f, capped=$%.4f, surplus=$%.4f, %d retired",
            signal_id, len(allocations), gross_pnl_usd, total_capped, total_surplus, len(retired_bots),
        )

        return AllocationResult(
            signal_id=signal_id,
            total_gross_pnl_usd=gross_decimal,
            total_capped_pnl_usd=total_capped,
            total_surplus_usd=total_surplus,
            bot_allocations=allocations,
            bots_retired=retired_bots,
        )

    def get_unsettled_trades(self, bot_id: str, since_ts_ms: int) -> list[TradeDigest]:
        """Get trade digests for a bot since a given timestamp (for settlement)."""
        rows = self.registry._conn.execute(
            "SELECT signal_id, ts_ms, buy_venue, sell_venue, size_usd, capped_pnl_usd "
            "FROM bot_trades WHERE bot_id=? AND ts_ms > ? ORDER BY ts_ms",
            (bot_id, since_ts_ms),
        ).fetchall()
        return [
            TradeDigest(
                signal_id=r[0], ts_ms=r[1], buy_venue=r[2],
                sell_venue=r[3], size_usd=r[4], pnl_usd=r[5],
            )
            for r in rows
        ]
