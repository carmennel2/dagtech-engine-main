"""
Tests for the BDAG trading engine modules.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bdag_arb.trading.exchange_connector import (
    ExchangeId, ExchangeConfig, ExchangePool, ExchangeConnector,
    OrderBook, OrderBookEntry, ExchangeBalance, OrderResult,
    OrderSide, OrderType, BDAG_SYMBOL,
)
from bdag_arb.trading.spread_detector import (
    SpreadDetector, SpreadDetectorConfig, ArbOpportunity,
)
from bdag_arb.trading.risk_manager import RiskManager, RiskConfig
from bdag_arb.trading.arb_engine import ArbEngine, EngineConfig, TradeSignal


# ═══════════════════════════════════════════════════════════════
#  EXCHANGE CONNECTOR TESTS
# ═══════════════════════════════════════════════════════════════

class TestOrderBook:
    def test_best_bid_ask(self):
        book = OrderBook(
            exchange=ExchangeId.GATE,
            symbol=BDAG_SYMBOL,
            bids=[OrderBookEntry(0.0055, 1000), OrderBookEntry(0.0054, 2000)],
            asks=[OrderBookEntry(0.0056, 500), OrderBookEntry(0.0057, 1500)],
            timestamp=time.time(),
        )
        assert book.best_bid.price == 0.0055
        assert book.best_ask.price == 0.0056
        assert book.spread_pct == pytest.approx(1.818, rel=0.01)

    def test_empty_book(self):
        book = OrderBook(
            exchange=ExchangeId.GATE,
            symbol=BDAG_SYMBOL,
            bids=[], asks=[],
            timestamp=time.time(),
        )
        assert book.best_bid is None
        assert book.best_ask is None
        assert book.spread_pct is None


class TestExchangeBalance:
    def test_totals(self):
        bal = ExchangeBalance(
            exchange=ExchangeId.GATE,
            bdag_free=1000, bdag_used=200,
            usdt_free=5000, usdt_used=500,
        )
        assert bal.bdag_total == 1200
        assert bal.usdt_total == 5500


class TestExchangeConnector:
    def test_health_tracking(self):
        config = ExchangeConfig(
            exchange_id=ExchangeId.GATE,
            api_key="test", secret="test",
        )
        connector = ExchangeConnector(config)
        assert connector.healthy is True

        # Simulate errors
        for i in range(10):
            connector._record_error(Exception("test"))

        assert connector.healthy is False

        # Recovery
        connector._record_success()
        assert connector.healthy is True


# ═══════════════════════════════════════════════════════════════
#  SPREAD DETECTOR TESTS
# ═══════════════════════════════════════════════════════════════

class TestSpreadDetector:
    def _make_book(self, exchange: ExchangeId, bid: float, ask: float,
                   amount: float = 1000) -> OrderBook:
        return OrderBook(
            exchange=exchange,
            symbol=BDAG_SYMBOL,
            bids=[OrderBookEntry(bid, amount)],
            asks=[OrderBookEntry(ask, amount)],
            timestamp=time.time(),
        )

    def test_profitable_spread(self):
        """Test detection of profitable cross-exchange spread."""
        pool = MagicMock(spec=ExchangePool)
        pool.get_fee.return_value = 0.001  # 0.1% taker fee

        config = SpreadDetectorConfig(
            min_net_spread_pct=0.1,
            slippage_buffer_pct=0.05,
            min_trade_usdt=1.0,
        )
        detector = SpreadDetector(pool, config)

        # Gate ask = 0.0050, BingX bid = 0.0053 → 6% gross spread
        gate_book = self._make_book(ExchangeId.GATE, 0.0049, 0.0050, 10000)
        bingx_book = self._make_book(ExchangeId.BINGX, 0.0053, 0.0054, 10000)

        opp = detector._check_pair(gate_book, bingx_book)
        assert opp is not None
        assert opp.is_profitable
        assert opp.buy_exchange == ExchangeId.GATE
        assert opp.sell_exchange == ExchangeId.BINGX
        assert opp.gross_spread_pct == pytest.approx(6.0, rel=0.01)
        # Net = 6.0 - 0.1 - 0.1 - 0.05 = 5.75%
        assert opp.net_spread_pct == pytest.approx(5.75, rel=0.01)

    def test_unprofitable_spread(self):
        """Test rejection of spread below threshold."""
        pool = MagicMock(spec=ExchangePool)
        pool.get_fee.return_value = 0.001

        config = SpreadDetectorConfig(min_net_spread_pct=0.5)
        detector = SpreadDetector(pool, config)

        # Tiny spread: ask=0.0050, bid=0.00502 → 0.04%
        book_a = self._make_book(ExchangeId.GATE, 0.00499, 0.0050, 1000)
        book_b = self._make_book(ExchangeId.BINGX, 0.00502, 0.00503, 1000)

        opp = detector._check_pair(book_a, book_b)
        assert opp is None  # below threshold

    def test_wrong_direction(self):
        """No opportunity when sell price < buy price."""
        pool = MagicMock(spec=ExchangePool)
        pool.get_fee.return_value = 0.001

        detector = SpreadDetector(pool)

        book_a = self._make_book(ExchangeId.GATE, 0.0050, 0.0051, 1000)
        book_b = self._make_book(ExchangeId.BINGX, 0.0049, 0.0050, 1000)

        # Trying to buy at 0.0051 and sell at 0.0049 → negative
        opp = detector._check_pair(book_a, book_b)
        assert opp is None

    def test_min_trade_size_filter(self):
        """Reject opportunities below minimum trade size."""
        pool = MagicMock(spec=ExchangePool)
        pool.get_fee.return_value = 0.001

        config = SpreadDetectorConfig(min_trade_usdt=100)
        detector = SpreadDetector(pool, config)

        # Good spread but tiny amount (1 BDAG @ $0.005 = $0.005 trade)
        book_a = self._make_book(ExchangeId.GATE, 0.0049, 0.0050, 1)
        book_b = self._make_book(ExchangeId.BINGX, 0.0060, 0.0061, 1)

        opp = detector._check_pair(book_a, book_b)
        assert opp is None  # trade too small


# ═══════════════════════════════════════════════════════════════
#  RISK MANAGER TESTS
# ═══════════════════════════════════════════════════════════════

class TestRiskManager:
    def test_authorize_basic_trade(self):
        rm = RiskManager(RiskConfig(
            max_single_trade_usdt=1000,
            max_total_exposure_usdt=50000,
        ))

        # Add some balances
        rm.update_balances([
            ExchangeBalance(ExchangeId.GATE, usdt_free=5000, bdag_free=0),
            ExchangeBalance(ExchangeId.BINGX, usdt_free=0, bdag_free=100000),
        ])

        decision = rm.authorize_trade(
            buy_exchange=ExchangeId.GATE,
            sell_exchange=ExchangeId.BINGX,
            amount_bdag=10000,
            buy_price=0.005,
            sell_price=0.0053,
        )
        assert decision.allowed
        # Amount should be clamped to max_single_trade / price
        assert decision.adjusted_amount <= 1000 / 0.005

    def test_daily_loss_limit(self):
        rm = RiskManager(RiskConfig(daily_loss_limit_usdt=100))

        # Record losses
        rm.record_trade(pnl=-50, volume_usdt=1000, fees=1)
        assert not rm.is_halted

        rm.record_trade(pnl=-60, volume_usdt=1000, fees=1)
        assert rm.is_halted  # -110 > -100 limit

    def test_insufficient_balance(self):
        rm = RiskManager()
        rm.update_balances([
            ExchangeBalance(ExchangeId.GATE, usdt_free=5, bdag_free=0),
            ExchangeBalance(ExchangeId.BINGX, usdt_free=0, bdag_free=0.5),
        ])

        decision = rm.authorize_trade(
            buy_exchange=ExchangeId.GATE,
            sell_exchange=ExchangeId.BINGX,
            amount_bdag=10000,
            buy_price=0.005,
            sell_price=0.0053,
        )
        assert not decision.allowed

    def test_halted_engine(self):
        rm = RiskManager()
        rm._halt("test halt")

        decision = rm.authorize_trade(
            ExchangeId.GATE, ExchangeId.BINGX, 100, 0.005, 0.006
        )
        assert not decision.allowed
        assert "halted" in decision.reason.lower()

    def test_resume(self):
        rm = RiskManager()
        rm._halt("test")
        assert rm.is_halted

        rm.resume()
        assert not rm.is_halted

    def test_rebalance_detection(self):
        rm = RiskManager(RiskConfig(rebalance_threshold_pct=40))
        rm.update_balances([
            ExchangeBalance(ExchangeId.GATE, usdt_free=8000),
            ExchangeBalance(ExchangeId.BINGX, usdt_free=2000),
        ])

        recs = rm.check_rebalance_needed()
        assert len(recs) == 1
        assert recs[0]["exchange"] == "gateio"


# ═══════════════════════════════════════════════════════════════
#  ARB ENGINE TESTS
# ═══════════════════════════════════════════════════════════════

class TestArbEngine:
    def test_signal_subscription(self):
        pool = MagicMock(spec=ExchangePool)
        pool.active_exchanges = [ExchangeId.GATE, ExchangeId.BINGX]

        engine = ArbEngine(pool, EngineConfig(dry_run=True))

        signals = []
        engine.on_trade_signal(lambda s: signals.append(s))

        # Simulate a dry run trade
        from bdag_arb.trading.arb_engine import ArbTrade
        opp = ArbOpportunity(
            buy_exchange=ExchangeId.GATE,
            sell_exchange=ExchangeId.BINGX,
            buy_price=0.005, sell_price=0.0053,
            max_amount=1000,
            gross_spread_pct=6.0, net_spread_pct=5.5,
            estimated_profit_usdt=0.275,
            buy_fee_pct=0.001, sell_fee_pct=0.001,
            timestamp=time.time(),
        )

        trade = ArbTrade(trade_id="test-1", opportunity=opp, timestamp=time.time())

        # Run dry execution
        loop = asyncio.new_event_loop()
        result = loop.run_until_complete(engine._execute_dry_run(trade, opp, 1000))
        loop.close()

        assert result.status == "filled"
        assert result.realized_pnl > 0
        assert len(signals) == 1
        assert signals[0].buy_exchange == "gateio"
        assert signals[0].sell_exchange == "bingx"

    def test_pnl_calculation(self):
        pool = MagicMock(spec=ExchangePool)
        engine = ArbEngine(pool)

        from bdag_arb.trading.arb_engine import ArbTrade
        opp = ArbOpportunity(
            buy_exchange=ExchangeId.GATE,
            sell_exchange=ExchangeId.BINGX,
            buy_price=0.005, sell_price=0.006,
            max_amount=10000,
            gross_spread_pct=20.0, net_spread_pct=19.5,
            estimated_profit_usdt=9.75,
            buy_fee_pct=0.001, sell_fee_pct=0.001,
            timestamp=time.time(),
        )

        trade = ArbTrade(trade_id="test-pnl", opportunity=opp, timestamp=time.time())
        trade.buy_order = OrderResult(
            exchange=ExchangeId.GATE, order_id="b1", symbol=BDAG_SYMBOL,
            side=OrderSide.BUY, type=OrderType.LIMIT,
            price=0.005, amount=10000, filled=10000, remaining=0,
            status="closed", timestamp=time.time(), fee=0.05,
        )
        trade.sell_order = OrderResult(
            exchange=ExchangeId.BINGX, order_id="s1", symbol=BDAG_SYMBOL,
            side=OrderSide.SELL, type=OrderType.LIMIT,
            price=0.006, amount=10000, filled=10000, remaining=0,
            status="closed", timestamp=time.time(), fee=0.06,
        )

        engine._calculate_pnl(trade)

        # P&L = (10000 * 0.006) - (10000 * 0.005) - 0.05 - 0.06
        # = 60 - 50 - 0.11 = 9.89
        assert trade.realized_pnl == pytest.approx(9.89, rel=0.01)
        assert trade.fees_total == pytest.approx(0.11, rel=0.01)

    def test_stats(self):
        pool = MagicMock(spec=ExchangePool)
        pool.active_exchanges = [ExchangeId.GATE, ExchangeId.BINGX]

        engine = ArbEngine(pool, EngineConfig(dry_run=True))
        stats = engine.get_stats()

        assert stats["running"] is False
        assert stats["dry_run"] is True
        assert stats["total_trades"] == 0
        assert stats["total_pnl_usdt"] == 0
