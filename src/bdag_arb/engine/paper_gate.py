"""Paper-gate — decides whether paper-trading results are good enough to unlock live.

Gate must pass ALL of:
    1. Engine has been running at least min_hours_running hours
    2. At least min_signals_accepted signals actionable (not rejected)
    3. Realised paper P&L >= -max_pnl_loss_usd
    4. Execution errors <= max_execution_errors

This does NOT enable live mode on its own. Even if the gate passes, live trading
still requires: ENABLED=true in .env, --live CLI flag, and an interactive confirm.
The gate is a NECESSARY but not sufficient precondition.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal

from ..config import PaperGateConfig


@dataclass
class GateStatus:
    passed: bool
    hours_running: float
    signals_accepted: int
    net_pnl_usd: Decimal
    execution_errors: int
    failing_criteria: list[str]


class PaperGate:
    def __init__(self, cfg: PaperGateConfig, start_ms: int | None = None):
        self.cfg = cfg
        self.start_ms = start_ms or int(time.time() * 1000)
        self.signals_accepted = 0
        self.net_pnl_usd: Decimal = Decimal("0")
        self.execution_errors = 0

    def on_signal_accepted(self) -> None:
        self.signals_accepted += 1

    def on_fill(self, net_pnl_usd: Decimal) -> None:
        self.net_pnl_usd += net_pnl_usd

    def on_execution_error(self) -> None:
        self.execution_errors += 1

    def status(self) -> GateStatus:
        hours = (int(time.time() * 1000) - self.start_ms) / (1000 * 3600)
        failing = []
        if hours < self.cfg.min_hours_running:
            failing.append(f"hours({hours:.1f}<{self.cfg.min_hours_running})")
        if self.signals_accepted < self.cfg.min_signals_accepted:
            failing.append(f"signals({self.signals_accepted}<{self.cfg.min_signals_accepted})")
        if self.net_pnl_usd < Decimal(str(-self.cfg.max_pnl_loss_usd)):
            failing.append(f"pnl({self.net_pnl_usd:.2f}<{-self.cfg.max_pnl_loss_usd})")
        if self.execution_errors > self.cfg.max_execution_errors:
            failing.append(f"errors({self.execution_errors}>{self.cfg.max_execution_errors})")
        return GateStatus(
            passed=not failing,
            hours_running=hours,
            signals_accepted=self.signals_accepted,
            net_pnl_usd=self.net_pnl_usd,
            execution_errors=self.execution_errors,
            failing_criteria=failing,
        )
