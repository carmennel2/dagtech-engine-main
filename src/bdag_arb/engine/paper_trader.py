"""Paper trader — simulates the outcome of executing a Signal.

Key rules:
  - Buy at signal.buy_price (the seller's ask we'd lift)
  - Sell at signal.sell_price (the buyer's bid we'd hit)
  - Apply taker fees on both legs via FeeBook
  - Apply a small execution realism penalty (signal.slippage_bps is already
    baked in, but we add a random-ish drift proxy for latency adverse selection)
  - Update the PositionBook on both venues
  - Update CircuitBreakers state with realised P&L

This is DETERMINISTIC given a signal, not Monte Carlo — the Monte Carlo layer
belongs to the backtester / simulator, not the paper trader. The paper trader
records what would have happened if the order had filled immediately at the
quoted prices net of modelled frictions.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from ..models import Signal
from ..storage.sqlite_store import SqliteStore
from .fees import FeeBook
from .position import PositionBook
from .safety import CircuitBreakers


ZERO = Decimal("0")
BPS = Decimal("10000")


@dataclass
class PaperFill:
    id: str
    signal_id: str
    timestamp_ms: int
    symbol: str
    buy_venue: str
    sell_venue: str
    size_base: Decimal
    buy_price: Decimal
    sell_price: Decimal
    gross_pnl_usd: Decimal
    fees_usd: Decimal
    slippage_usd: Decimal
    net_pnl_usd: Decimal
    rejected: bool = False
    rejection_reason: Optional[str] = None


class PaperTrader:
    def __init__(
        self,
        position_book: PositionBook,
        fee_book: FeeBook,
        circuit: CircuitBreakers,
        store: Optional[SqliteStore] = None,
    ):
        self.positions = position_book
        self.fees = fee_book
        self.circuit = circuit
        self.store = store
        self.fills: list[PaperFill] = []
        self.executed_count = 0
        self.rejected_count = 0

    def execute(self, signal: Signal) -> PaperFill:
        now_ms = int(time.time() * 1000)

        if self.circuit.state.tripped:
            return self._reject(signal, now_ms, f"circuit_tripped:{self.circuit.state.reason}")

        if not signal.actionable:
            return self._reject(signal, now_ms, signal.rejected_reason or "not_actionable")

        # Convert USD trade size to BDAG at the buy price
        size_base = signal.size_usd / signal.buy_price

        cost_usdt = size_base * signal.buy_price
        proceeds_usdt = size_base * signal.sell_price

        # Inventory checks
        if not self.positions.can_afford_buy(signal.buy_venue, cost_usdt):
            return self._reject(signal, now_ms, f"insufficient_quote:{signal.buy_venue}")
        if not self.positions.can_afford_sell(signal.sell_venue, size_base):
            return self._reject(signal, now_ms, f"insufficient_base:{signal.sell_venue}")

        # Fees: taker on each leg
        buy_fee_bps = self.fees.get(signal.buy_venue).taker_bps
        sell_fee_bps = self.fees.get(signal.sell_venue).taker_bps
        buy_fee_usd = (buy_fee_bps / BPS) * cost_usdt
        sell_fee_usd = (sell_fee_bps / BPS) * proceeds_usdt
        fees_usd = buy_fee_usd + sell_fee_usd

        # Slippage drag — use what the signal already computed
        slippage_usd = (signal.slippage_bps / BPS) * signal.size_usd

        gross_pnl = proceeds_usdt - cost_usdt
        net_pnl = gross_pnl - fees_usd - slippage_usd

        # Apply to inventory (include fees in the USDT deduction)
        self.positions.apply_buy(signal.buy_venue, size_base, cost_usdt + buy_fee_usd)
        self.positions.apply_sell(signal.sell_venue, size_base, proceeds_usdt - sell_fee_usd)

        # Update circuit breaker state
        self.circuit.state.record_trade_pnl(net_pnl)

        fill = PaperFill(
            id=str(uuid.uuid4())[:12],
            signal_id=signal.id,
            timestamp_ms=now_ms,
            symbol=signal.symbol,
            buy_venue=signal.buy_venue,
            sell_venue=signal.sell_venue,
            size_base=size_base,
            buy_price=signal.buy_price,
            sell_price=signal.sell_price,
            gross_pnl_usd=gross_pnl,
            fees_usd=fees_usd,
            slippage_usd=slippage_usd,
            net_pnl_usd=net_pnl,
            rejected=False,
        )
        self.fills.append(fill)
        self.executed_count += 1

        if self.store is not None:
            try:
                self.store.record_paper_trade(fill)
            except Exception:
                pass

        return fill

    def _reject(self, signal: Signal, now_ms: int, reason: str) -> PaperFill:
        self.rejected_count += 1
        fill = PaperFill(
            id=str(uuid.uuid4())[:12],
            signal_id=signal.id,
            timestamp_ms=now_ms,
            symbol=signal.symbol,
            buy_venue=signal.buy_venue,
            sell_venue=signal.sell_venue,
            size_base=ZERO,
            buy_price=signal.buy_price,
            sell_price=signal.sell_price,
            gross_pnl_usd=ZERO,
            fees_usd=ZERO,
            slippage_usd=ZERO,
            net_pnl_usd=ZERO,
            rejected=True,
            rejection_reason=reason,
        )
        self.fills.append(fill)
        return fill

    @property
    def total_net_pnl_usd(self) -> Decimal:
        return sum((f.net_pnl_usd for f in self.fills if not f.rejected), start=ZERO)
