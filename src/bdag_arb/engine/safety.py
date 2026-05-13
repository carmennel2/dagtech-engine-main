"""Circuit breakers — cheap, deterministic checks run before every paper/live trade.

Any breaker trip sets `tripped=True` with a reason; caller halts all execution and
records a `safety_events` row. Breakers do not reset automatically — clearing requires
operator action (delete the killswitch, restart, or call `reset()`).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping, Optional

from ..config import SafetyConfig
from ..models import Ticker


ZERO = Decimal("0")


@dataclass
class CircuitState:
    tripped: bool = False
    reason: Optional[str] = None
    tripped_at_ms: Optional[int] = None

    daily_pnl_usd: Decimal = ZERO
    consecutive_losses: int = 0
    day_bucket: int = 0  # epoch days since 1970

    def _current_day(self) -> int:
        return int(time.time() // 86400)

    def _rollover_if_needed(self) -> None:
        today = self._current_day()
        if self.day_bucket != today:
            self.day_bucket = today
            self.daily_pnl_usd = ZERO
            self.consecutive_losses = 0

    def record_trade_pnl(self, pnl_usd: Decimal) -> None:
        self._rollover_if_needed()
        self.daily_pnl_usd += pnl_usd
        if pnl_usd < ZERO:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

    def trip(self, reason: str) -> None:
        if not self.tripped:
            self.tripped = True
            self.reason = reason
            self.tripped_at_ms = int(time.time() * 1000)

    def reset(self) -> None:
        self.tripped = False
        self.reason = None
        self.tripped_at_ms = None


class CircuitBreakers:
    """Applies SafetyConfig thresholds against live state + market conditions."""

    def __init__(self, cfg: SafetyConfig):
        self.cfg = cfg
        self.state = CircuitState()

    # --- stateful breakers -------------------------------------------------

    def check_pnl(self) -> Optional[str]:
        """Daily loss cap — trip if today's P&L <= -cap."""
        self.state._rollover_if_needed()
        cap = Decimal(str(self.cfg.daily_loss_circuit_usd))
        if self.state.daily_pnl_usd <= -cap:
            return f"daily_loss_cap({self.state.daily_pnl_usd:.2f}_vs_{cap})"
        return None

    def check_consecutive_losses(self) -> Optional[str]:
        if self.state.consecutive_losses >= self.cfg.consecutive_loss_limit:
            return f"consecutive_losses({self.state.consecutive_losses})"
        return None

    # --- market-condition breakers -----------------------------------------

    def check_divergence(self, tickers: Mapping[str, Ticker]) -> Optional[str]:
        """If ANY two venues' mids diverge by more than divergence_circuit_bps,
        trip. This catches feed glitches, venue outages, and weird mispricings
        that look like free money but are actually a data artefact.
        """
        if len(tickers) < 2:
            return None
        mids = {v: t.mid for v, t in tickers.items() if t.mid > 0}
        if len(mids) < 2:
            return None
        lo = min(mids.values())
        hi = max(mids.values())
        if lo <= 0:
            return None
        spread_bps = (hi - lo) / lo * Decimal("10000")
        limit = Decimal(str(self.cfg.divergence_circuit_bps))
        if spread_bps > limit:
            return f"divergence({spread_bps:.0f}bp_vs_{limit})"
        return None

    def check_min_venues(self, online_count: int) -> Optional[str]:
        if online_count < self.cfg.min_venues_online:
            return f"min_venues({online_count}/{self.cfg.min_venues_online})"
        return None

    # --- composite ---------------------------------------------------------

    def check_all(
        self,
        tickers: Mapping[str, Ticker],
        online_count: int,
    ) -> Optional[str]:
        if self.state.tripped:
            return self.state.reason
        for check in (
            self.check_pnl(),
            self.check_consecutive_losses(),
            self.check_divergence(tickers),
            self.check_min_venues(online_count),
        ):
            if check is not None:
                self.state.trip(check)
                return check
        return None
