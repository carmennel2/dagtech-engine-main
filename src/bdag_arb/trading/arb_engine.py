"""
Arbitrage Execution Engine.

The core money-maker. Runs a continuous loop:
  1. Scan spreads across all BDAG exchanges
  2. Risk-check the best opportunity
  3. Execute simultaneous buy + sell
  4. Track P&L and publish trade signals for copy followers

This engine IS the leader for copy trading — every trade it
executes becomes a signal mirrored by the copy engine.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from .exchange_connector import (
    ExchangeBalance,
    ExchangeId,
    ExchangePool,
    OrderResult,
    OrderSide,
    OrderType,
    BDAG_SYMBOL,
)
from .spread_detector import ArbOpportunity, SpreadDetector, SpreadDetectorConfig
from .risk_manager import RiskManager, RiskConfig

logger = logging.getLogger(__name__)


# ── Trade Signal (for copy engine) ───────────────────────────────

@dataclass
class TradeSignal:
    """Published after every executed arb trade. Copy engine subscribes."""
    signal_id: str
    buy_exchange: str
    sell_exchange: str
    symbol: str
    buy_price: float
    sell_price: float
    amount: float
    realized_pnl: float
    fees_total: float
    timestamp: float


@dataclass
class ArbTrade:
    """Record of a completed arbitrage trade pair."""
    trade_id: str
    opportunity: ArbOpportunity
    buy_order: Optional[OrderResult] = None
    sell_order: Optional[OrderResult] = None
    realized_pnl: float = 0.0
    fees_total: float = 0.0
    status: str = "pending"  # pending, partial, filled, failed
    timestamp: float = 0.0
    duration_ms: float = 0.0


@dataclass
class EngineConfig:
    """Configuration for the arb engine."""
    scan_interval_secs: float = 1.0        # how often to scan for opportunities
    order_timeout_secs: float = 10.0       # cancel unfilled orders after this
    max_concurrent_trades: int = 2         # max simultaneous arb trades
    use_limit_orders: bool = True          # limit vs market orders
    price_improvement_bps: float = 5.0     # limit price improvement (in bps)
    dry_run: bool = False                  # if True, don't place real orders


class ArbEngine:
    """
    Cross-exchange arbitrage engine for BDAG/USDT.

    Architecture:
    - ExchangePool provides connections to all 13 exchanges
    - SpreadDetector scans for profitable opportunities
    - RiskManager gates every trade
    - Executes buy + sell simultaneously via asyncio
    - Publishes TradeSignals for the copy engine
    """

    def __init__(
        self,
        pool: ExchangePool,
        engine_config: EngineConfig | None = None,
        spread_config: SpreadDetectorConfig | None = None,
        risk_config: RiskConfig | None = None,
    ):
        self.pool = pool
        self.config = engine_config or EngineConfig()
        self.spread_detector = SpreadDetector(pool, spread_config)
        self.risk_manager = RiskManager(risk_config)

        self._running: bool = False
        self._trade_history: list[ArbTrade] = []
        self._signal_subscribers: list[Callable[[TradeSignal], None]] = []
        self._active_trades: int = 0
        self._total_pnl: float = 0.0
        self._start_time: float = 0.0

    # ── Signal Subscription (for copy engine) ────────────────────

    def on_trade_signal(self, callback: Callable[[TradeSignal], None]) -> None:
        """Subscribe to trade signals. The copy engine hooks in here."""
        self._signal_subscribers.append(callback)

    def _publish_signal(self, trade: ArbTrade) -> None:
        """Publish a trade signal to all subscribers."""
        if not trade.buy_order or not trade.sell_order:
            return

        signal = TradeSignal(
            signal_id=trade.trade_id,
            buy_exchange=trade.opportunity.buy_exchange.value,
            sell_exchange=trade.opportunity.sell_exchange.value,
            symbol=BDAG_SYMBOL,
            buy_price=trade.buy_order.price,
            sell_price=trade.sell_order.price,
            amount=min(trade.buy_order.filled, trade.sell_order.filled),
            realized_pnl=trade.realized_pnl,
            fees_total=trade.fees_total,
            timestamp=trade.timestamp,
        )

        for cb in self._signal_subscribers:
            try:
                cb(signal)
            except Exception as e:
                logger.error(f"Signal subscriber error: {e}")

    # ── Main Loop ────────────────────────────────────────────────

    async def start(self) -> None:
        """Start the arb engine main loop."""
        self._running = True
        self._start_time = time.time()
        logger.info(
            f"Arb engine starting. "
            f"Exchanges: {[e.value for e in self.pool.active_exchanges]}. "
            f"Dry run: {self.config.dry_run}"
        )

        # Initial balance fetch
        balances = await self.pool.fetch_all_balances()

        # Paper mode: if dry_run and no real capital came back (either
        # fetch_all_balances returned [], or every balance is zero because
        # no API keys), build synthetic balances from PAPER_USDT_TOTAL /
        # PAPER_BDAG_TOTAL env vars split evenly across active venues.
        # Defaults match the validated 24h-run tier ($12,500 USDT + 10M BDAG).
        if self.config.dry_run:
            real_capital = sum(b.usdt_total + b.bdag_total for b in balances)
            if real_capital == 0:
                active = list(self.pool.active_exchanges)
                if active:
                    paper_usdt = float(os.environ.get("PAPER_USDT_TOTAL", "12500"))
                    paper_bdag = float(os.environ.get("PAPER_BDAG_TOTAL", "10000000"))
                    n = len(active)
                    per_usdt = paper_usdt / n
                    per_bdag = paper_bdag / n
                    balances = [
                        ExchangeBalance(
                            exchange=eid,
                            usdt_free=per_usdt,
                            bdag_free=per_bdag,
                            timestamp=time.time(),
                        )
                        for eid in active
                    ]
                    logger.info(
                        f"[paper] synthetic capital injected — ${paper_usdt:.2f} USDT + "
                        f"{paper_bdag:.0f} BDAG split across {n} venues"
                    )

        self.risk_manager.update_balances(balances)

        total_usdt = sum(b.usdt_total for b in balances)
        total_bdag = sum(b.bdag_total for b in balances)
        logger.info(f"Starting capital: ${total_usdt:.2f} USDT, {total_bdag:.4f} BDAG")
        self.risk_manager.update_nav(total_usdt)

        # Main loop
        while self._running:
            try:
                await self._tick()
            except Exception as e:
                logger.error(f"Engine tick error: {e}", exc_info=True)

            await asyncio.sleep(self.config.scan_interval_secs)

    async def stop(self) -> None:
        """Gracefully stop the engine."""
        self._running = False
        logger.info(
            f"Arb engine stopped. "
            f"Total P&L: ${self._total_pnl:.2f} over "
            f"{len(self._trade_history)} trades"
        )

    async def _tick(self) -> None:
        """Single iteration of the main loop."""
        if self.risk_manager.is_halted:
            return

        if self._active_trades >= self.config.max_concurrent_trades:
            return

        # 1. Scan for opportunities
        opportunities = await self.spread_detector.scan()
        if not opportunities:
            return

        # 2. Try the best opportunity
        for opp in opportunities:
            if self._active_trades >= self.config.max_concurrent_trades:
                break

            # 3. Risk check
            decision = self.risk_manager.authorize_trade(
                buy_exchange=opp.buy_exchange,
                sell_exchange=opp.sell_exchange,
                amount_bdag=opp.max_amount,
                buy_price=opp.buy_price,
                sell_price=opp.sell_price,
            )

            if not decision.allowed:
                logger.debug(f"Trade rejected: {decision.reason}")
                continue

            # Use risk-adjusted amount
            amount = decision.adjusted_amount

            # 4. Execute
            trade = await self._execute_arb(opp, amount)
            if trade and trade.status == "filled":
                # Only try one successful trade per tick
                break

    # ── Execution ────────────────────────────────────────────────

    async def _execute_arb(self, opp: ArbOpportunity, amount: float) -> Optional[ArbTrade]:
        """
        Execute an arbitrage trade: simultaneous buy + sell.
        """
        trade_id = f"arb-{uuid.uuid4().hex[:8]}"
        trade = ArbTrade(
            trade_id=trade_id,
            opportunity=opp,
            timestamp=time.time(),
        )

        self._active_trades += 1

        try:
            if self.config.dry_run:
                return await self._execute_dry_run(trade, opp, amount)

            buy_connector = self.pool.get_connector(opp.buy_exchange)
            sell_connector = self.pool.get_connector(opp.sell_exchange)

            # Calculate limit prices with improvement
            improvement = self.config.price_improvement_bps / 10000
            if self.config.use_limit_orders:
                buy_price = opp.buy_price * (1 + improvement)   # slightly above ask
                sell_price = opp.sell_price * (1 - improvement)  # slightly below bid
                order_type = OrderType.LIMIT
            else:
                buy_price = None
                sell_price = None
                order_type = OrderType.MARKET

            logger.info(
                f"[{trade_id}] Executing: "
                f"BUY {amount:.4f} BDAG @ ${opp.buy_price:.6f} on {opp.buy_exchange.value} | "
                f"SELL {amount:.4f} BDAG @ ${opp.sell_price:.6f} on {opp.sell_exchange.value} | "
                f"Expected profit: ${opp.estimated_profit_usdt:.2f}"
            )

            # Place both orders simultaneously
            start_ts = time.time()
            buy_task = buy_connector.place_order(
                side=OrderSide.BUY,
                amount=amount,
                price=buy_price,
                order_type=order_type,
            )
            sell_task = sell_connector.place_order(
                side=OrderSide.SELL,
                amount=amount,
                price=sell_price,
                order_type=order_type,
            )

            results = await asyncio.gather(buy_task, sell_task, return_exceptions=True)
            trade.duration_ms = (time.time() - start_ts) * 1000

            # Process results
            buy_result = results[0]
            sell_result = results[1]

            if isinstance(buy_result, Exception):
                logger.error(f"[{trade_id}] Buy failed: {buy_result}")
                trade.status = "failed"
                # If sell succeeded but buy failed, cancel the sell
                if not isinstance(sell_result, Exception):
                    trade.sell_order = sell_result
                    await sell_connector.cancel_order(sell_result.order_id)
                return trade

            if isinstance(sell_result, Exception):
                logger.error(f"[{trade_id}] Sell failed: {sell_result}")
                trade.status = "failed"
                # Buy succeeded but sell failed — need to unwind
                trade.buy_order = buy_result
                await buy_connector.cancel_order(buy_result.order_id)
                return trade

            trade.buy_order = buy_result
            trade.sell_order = sell_result

            # Wait for fills if limit orders
            if self.config.use_limit_orders:
                trade = await self._wait_for_fills(trade, buy_connector, sell_connector)

            # Calculate P&L
            self._calculate_pnl(trade)

            logger.info(
                f"[{trade_id}] Completed in {trade.duration_ms:.0f}ms. "
                f"Status: {trade.status}. "
                f"P&L: ${trade.realized_pnl:.4f} (fees: ${trade.fees_total:.4f})"
            )

            # Record in risk manager
            self.risk_manager.record_trade(
                pnl=trade.realized_pnl,
                volume_usdt=amount * opp.buy_price,
                fees=trade.fees_total,
            )

            # Update balances
            balances = await self.pool.fetch_all_balances()
            self.risk_manager.update_balances(balances)
            total_usdt = sum(b.usdt_total for b in balances)
            self.risk_manager.update_nav(total_usdt)

            # Publish signal for copy engine
            self._publish_signal(trade)

            # Store
            self._trade_history.append(trade)
            self._total_pnl += trade.realized_pnl

            return trade

        except Exception as e:
            logger.error(f"[{trade_id}] Execution error: {e}", exc_info=True)
            trade.status = "failed"
            return trade
        finally:
            self._active_trades -= 1

    async def _execute_dry_run(
        self, trade: ArbTrade, opp: ArbOpportunity, amount: float
    ) -> ArbTrade:
        """Simulate a trade without placing real orders."""
        trade.buy_order = OrderResult(
            exchange=opp.buy_exchange,
            order_id=f"dry-{trade.trade_id}-buy",
            symbol=BDAG_SYMBOL,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            price=opp.buy_price,
            amount=amount,
            filled=amount,
            remaining=0,
            status="closed",
            timestamp=time.time(),
        )
        trade.sell_order = OrderResult(
            exchange=opp.sell_exchange,
            order_id=f"dry-{trade.trade_id}-sell",
            symbol=BDAG_SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.LIMIT,
            price=opp.sell_price,
            amount=amount,
            filled=amount,
            remaining=0,
            status="closed",
            timestamp=time.time(),
        )
        trade.status = "filled"
        self._calculate_pnl(trade)

        logger.info(
            f"[DRY RUN] {trade.trade_id}: "
            f"{opp.buy_exchange.value}→{opp.sell_exchange.value} "
            f"{amount:.4f} BDAG, P&L: ${trade.realized_pnl:.4f}"
        )

        self._trade_history.append(trade)
        self._total_pnl += trade.realized_pnl
        self._publish_signal(trade)

        return trade

    async def _wait_for_fills(
        self,
        trade: ArbTrade,
        buy_connector,
        sell_connector,
    ) -> ArbTrade:
        """Poll order status until filled or timeout."""
        deadline = time.time() + self.config.order_timeout_secs

        while time.time() < deadline:
            await asyncio.sleep(0.5)

            if trade.buy_order and trade.buy_order.status != "closed":
                try:
                    trade.buy_order = await buy_connector.fetch_order(
                        trade.buy_order.order_id
                    )
                except Exception:
                    pass

            if trade.sell_order and trade.sell_order.status != "closed":
                try:
                    trade.sell_order = await sell_connector.fetch_order(
                        trade.sell_order.order_id
                    )
                except Exception:
                    pass

            # Both filled
            buy_done = trade.buy_order and trade.buy_order.status == "closed"
            sell_done = trade.sell_order and trade.sell_order.status == "closed"
            if buy_done and sell_done:
                trade.status = "filled"
                return trade

        # Timeout — cancel unfilled orders
        if trade.buy_order and trade.buy_order.status != "closed":
            await buy_connector.cancel_order(trade.buy_order.order_id)
            trade.buy_order = await buy_connector.fetch_order(trade.buy_order.order_id)

        if trade.sell_order and trade.sell_order.status != "closed":
            await sell_connector.cancel_order(trade.sell_order.order_id)
            trade.sell_order = await sell_connector.fetch_order(trade.sell_order.order_id)

        # Determine status based on fills
        buy_filled = trade.buy_order and trade.buy_order.filled > 0
        sell_filled = trade.sell_order and trade.sell_order.filled > 0

        if buy_filled and sell_filled:
            trade.status = "partial"
        elif not buy_filled and not sell_filled:
            trade.status = "failed"
        else:
            trade.status = "partial"

        return trade

    def _calculate_pnl(self, trade: ArbTrade) -> None:
        """Calculate realized P&L from filled amounts."""
        if not trade.buy_order or not trade.sell_order:
            return

        buy_filled = trade.buy_order.filled
        sell_filled = trade.sell_order.filled
        matched = min(buy_filled, sell_filled)

        if matched <= 0:
            return

        buy_cost = matched * trade.buy_order.price
        sell_revenue = matched * trade.sell_order.price

        buy_fee = trade.buy_order.fee
        sell_fee = trade.sell_order.fee
        total_fees = buy_fee + sell_fee

        trade.realized_pnl = sell_revenue - buy_cost - total_fees
        trade.fees_total = total_fees

    # ── Stats ────────────────────────────────────────────────────

    def get_stats(self) -> dict:
        """Return engine statistics."""
        uptime = time.time() - self._start_time if self._start_time else 0
        winning = [t for t in self._trade_history if t.realized_pnl > 0]
        losing = [t for t in self._trade_history if t.realized_pnl < 0]

        return {
            "running": self._running,
            "dry_run": self.config.dry_run,
            "uptime_secs": round(uptime),
            "total_trades": len(self._trade_history),
            "winning_trades": len(winning),
            "losing_trades": len(losing),
            "win_rate": round(len(winning) / max(len(self._trade_history), 1) * 100, 1),
            "total_pnl_usdt": round(self._total_pnl, 4),
            "active_trades": self._active_trades,
            "spread_detector": self.spread_detector.get_stats(),
            "risk": self.risk_manager.get_status(),
        }
