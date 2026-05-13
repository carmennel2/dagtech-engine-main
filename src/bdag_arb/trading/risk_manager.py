"""
Risk Manager for the BDAG arbitrage engine.

Enforces position limits, exposure caps, drawdown circuit breakers,
and daily loss limits. Prevents the engine from over-extending.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from .exchange_connector import ExchangeBalance, ExchangeId

logger = logging.getLogger(__name__)


@dataclass
class RiskConfig:
    """Risk management parameters."""
    # Per-exchange limits
    max_position_usdt_per_exchange: float = 5000.0   # max USDT deployed per exchange
    max_bdag_per_exchange: float = 50000.0            # max BDAG held per exchange

    # Global limits
    max_total_exposure_usdt: float = 25000.0          # total across all exchanges
    max_open_orders: int = 4                          # max simultaneous open orders
    max_single_trade_usdt: float = 2000.0             # max single trade size

    # Drawdown protection
    daily_loss_limit_usdt: float = 500.0              # stop trading if daily loss exceeds
    max_drawdown_pct: float = 5.0                     # max drawdown from peak NAV (%)

    # Rebalancing
    rebalance_threshold_pct: float = 30.0             # alert when exchange has >30% of total

    # Staleness
    max_balance_age_secs: float = 60.0                # reject stale balance data


@dataclass
class DailyPnL:
    """Tracks daily profit & loss."""
    date: str = ""           # YYYY-MM-DD
    realized_pnl: float = 0.0
    trade_count: int = 0
    total_volume_usdt: float = 0.0
    peak_pnl: float = 0.0
    fees_paid: float = 0.0


class RiskManager:
    """
    Evaluates whether a proposed trade is allowed given current
    risk constraints. Also tracks daily P&L and drawdown.
    """

    def __init__(self, config: RiskConfig | None = None):
        self.config = config or RiskConfig()
        self._balances: dict[ExchangeId, ExchangeBalance] = {}
        self._open_order_count: int = 0
        self._daily_pnl = DailyPnL()
        self._peak_nav: float = 0.0
        self._is_halted: bool = False
        self._halt_reason: str = ""

    def update_balances(self, balances: list[ExchangeBalance]) -> None:
        """Update cached balances from latest exchange data."""
        for b in balances:
            self._balances[b.exchange] = b

    def update_open_orders(self, count: int) -> None:
        self._open_order_count = count

    def record_trade(self, pnl: float, volume_usdt: float, fees: float) -> None:
        """Record a completed trade's P&L."""
        today = time.strftime("%Y-%m-%d")
        if self._daily_pnl.date != today:
            self._daily_pnl = DailyPnL(date=today)

        self._daily_pnl.realized_pnl += pnl
        self._daily_pnl.trade_count += 1
        self._daily_pnl.total_volume_usdt += volume_usdt
        self._daily_pnl.fees_paid += fees

        if self._daily_pnl.realized_pnl > self._daily_pnl.peak_pnl:
            self._daily_pnl.peak_pnl = self._daily_pnl.realized_pnl

        # Check daily loss limit
        if self._daily_pnl.realized_pnl < -self.config.daily_loss_limit_usdt:
            self._halt("Daily loss limit exceeded: "
                       f"${self._daily_pnl.realized_pnl:.2f}")

    def update_nav(self, nav: float) -> None:
        """Update NAV for drawdown tracking."""
        if nav > self._peak_nav:
            self._peak_nav = nav

        if self._peak_nav > 0:
            drawdown_pct = ((self._peak_nav - nav) / self._peak_nav) * 100
            if drawdown_pct >= self.config.max_drawdown_pct:
                self._halt(f"Max drawdown exceeded: {drawdown_pct:.2f}% "
                           f"(peak=${self._peak_nav:.2f}, current=${nav:.2f})")

    # ── Trade Authorization ──────────────────────────────────────

    @dataclass
    class TradeDecision:
        allowed: bool
        reason: str = ""
        adjusted_amount: float = 0.0  # may be reduced by risk limits

    def authorize_trade(
        self,
        buy_exchange: ExchangeId,
        sell_exchange: ExchangeId,
        amount_bdag: float,
        buy_price: float,
        sell_price: float,
    ) -> "RiskManager.TradeDecision":
        """
        Evaluate whether a proposed arb trade is within risk limits.
        May reduce the trade size to fit constraints.
        """
        # Circuit breaker
        if self._is_halted:
            return self.TradeDecision(False, f"Engine halted: {self._halt_reason}")

        # Open order limit
        if self._open_order_count >= self.config.max_open_orders:
            return self.TradeDecision(False, "Max open orders reached")

        trade_usdt = amount_bdag * buy_price

        # Single trade size limit
        if trade_usdt > self.config.max_single_trade_usdt:
            amount_bdag = self.config.max_single_trade_usdt / buy_price
            trade_usdt = self.config.max_single_trade_usdt

        # Per-exchange USDT limit (buy side needs USDT)
        buy_bal = self._balances.get(buy_exchange)
        if buy_bal:
            if buy_bal.usdt_free < trade_usdt:
                if buy_bal.usdt_free < 10:
                    return self.TradeDecision(
                        False, f"Insufficient USDT on {buy_exchange.value}")
                amount_bdag = buy_bal.usdt_free * 0.95 / buy_price  # leave 5% buffer
                trade_usdt = amount_bdag * buy_price

        # Per-exchange BDAG limit (sell side needs BDAG)
        sell_bal = self._balances.get(sell_exchange)
        if sell_bal:
            if sell_bal.bdag_free < amount_bdag:
                if sell_bal.bdag_free < 1:
                    return self.TradeDecision(
                        False, f"Insufficient BDAG on {sell_exchange.value}")
                amount_bdag = sell_bal.bdag_free * 0.95

        # Total exposure check
        total_exposure = sum(
            b.usdt_total + b.bdag_total * buy_price
            for b in self._balances.values()
        )
        if total_exposure > self.config.max_total_exposure_usdt:
            return self.TradeDecision(
                False, f"Total exposure ${total_exposure:.0f} exceeds limit")

        # Daily loss limit check (preemptive)
        today = time.strftime("%Y-%m-%d")
        if self._daily_pnl.date == today:
            if self._daily_pnl.realized_pnl < -(self.config.daily_loss_limit_usdt * 0.8):
                return self.TradeDecision(
                    False, "Approaching daily loss limit, reducing risk")

        return self.TradeDecision(
            allowed=True,
            reason="approved",
            adjusted_amount=amount_bdag,
        )

    # ── Rebalancing ──────────────────────────────────────────────

    def check_rebalance_needed(self) -> list[dict]:
        """
        Check if any exchange holds a disproportionate share of funds.
        Returns list of rebalancing recommendations.
        """
        if not self._balances:
            return []

        total_usdt = sum(b.usdt_total for b in self._balances.values())
        if total_usdt == 0:
            return []

        recommendations = []
        for eid, bal in self._balances.items():
            pct = (bal.usdt_total / total_usdt) * 100
            if pct > self.config.rebalance_threshold_pct:
                recommendations.append({
                    "exchange": eid.value,
                    "usdt_balance": bal.usdt_total,
                    "pct_of_total": round(pct, 1),
                    "action": f"Withdraw USDT from {eid.value} to redistribute",
                })

        return recommendations

    # ── Controls ─────────────────────────────────────────────────

    def _halt(self, reason: str) -> None:
        self._is_halted = True
        self._halt_reason = reason
        logger.critical(f"RISK HALT: {reason}")

    def resume(self) -> None:
        """Manually resume trading after a halt."""
        logger.info(f"Risk manager resumed. Previous halt: {self._halt_reason}")
        self._is_halted = False
        self._halt_reason = ""

    @property
    def is_halted(self) -> bool:
        return self._is_halted

    def get_status(self) -> dict:
        return {
            "halted": self._is_halted,
            "halt_reason": self._halt_reason,
            "open_orders": self._open_order_count,
            "daily_pnl": {
                "date": self._daily_pnl.date,
                "realized": round(self._daily_pnl.realized_pnl, 2),
                "trades": self._daily_pnl.trade_count,
                "volume": round(self._daily_pnl.total_volume_usdt, 2),
                "fees": round(self._daily_pnl.fees_paid, 4),
            },
            "peak_nav": round(self._peak_nav, 2),
            "exchanges": {
                eid.value: {
                    "usdt": round(b.usdt_total, 2),
                    "bdag": round(b.bdag_total, 4),
                }
                for eid, b in self._balances.items()
            },
        }
