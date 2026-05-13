"""Opportunity engine — scans cross-venue quotes and emits Signals.

Core math (inventory-mode arb, fees only, no transfers per trade):

    gross_edge_bps = (sell_price - buy_price) / buy_price * 1e4
    fees_bps       = taker(buy) + taker(sell)        # from FeeBook
    slippage_bps   = slippage(buy, BUY) + slippage(sell, SELL)
    net_edge_bps   = gross - fees - slippage

A Signal is "actionable" iff:
    - net_edge_bps >= signal.min_net_edge_bps
    - gross_edge_bps >= signal.min_gross_edge_bps
    - both quotes fresher than signal.max_quote_age_ms
    - depth supports the trade size (spread to size-adjusted top level <= signal.min_depth_bps)

Otherwise we still emit the signal but `actionable=False` and set `rejection_reason`
so the paper-gate/metrics layer can see what was rejected and why.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Optional

from ..config import SignalThresholds, ExecutionThresholds
from ..models import Side, Signal, Ticker
from .fees import FeeBook
from .slippage import slippage_bps_from_ticker

ZERO = Decimal("0")
BPS = Decimal("10000")


@dataclass
class OpportunityConfig:
    signal: SignalThresholds
    execution: ExecutionThresholds
    fee_book: FeeBook


def _now_ms() -> int:
    return int(time.time() * 1000)


def _quote_age_ms(t: Ticker, now_ms: int) -> int:
    return max(0, now_ms - t.received_ms)


def _size_base_for_trade(buy_ticker: Ticker, trade_usd: Decimal) -> Decimal:
    mid = buy_ticker.mid
    if mid <= ZERO:
        return ZERO
    return trade_usd / mid


def _D(x) -> Decimal:
    return Decimal(str(x))


def _build_signal(
    buy: Ticker,
    sell: Ticker,
    cfg: OpportunityConfig,
    trade_usd: Decimal,
) -> Signal:
    now_ms = _now_ms()

    buy_price = buy.ask
    sell_price = sell.bid

    if buy_price <= ZERO or sell_price <= ZERO:
        return _rejected(buy, sell, trade_usd, "zero_price", now_ms)

    gross_edge_bps = (sell_price - buy_price) / buy_price * BPS
    fees_bps = cfg.fee_book.round_trip_fee_bps(buy.venue, sell.venue)

    size_base = _size_base_for_trade(buy, trade_usd)
    if size_base <= ZERO:
        return _rejected(buy, sell, trade_usd, "zero_size", now_ms)

    slip_buy = slippage_bps_from_ticker(buy, Side.BUY, size_base)
    slip_sell = slippage_bps_from_ticker(sell, Side.SELL, size_base)
    slippage_bps = slip_buy + slip_sell

    net_edge_bps = gross_edge_bps - fees_bps - slippage_bps
    expected_pnl_usd = (net_edge_bps / BPS) * trade_usd

    # Freshness + depth checks — config values are floats, promote to Decimal
    buy_age = _quote_age_ms(buy, now_ms)
    sell_age = _quote_age_ms(sell, now_ms)
    min_net = _D(cfg.signal.min_net_edge_bps)
    min_gross = _D(cfg.signal.min_gross_edge_bps)
    min_depth = _D(cfg.signal.min_depth_bps)

    rejection: Optional[str] = None
    if buy_age > cfg.signal.max_quote_age_ms or sell_age > cfg.signal.max_quote_age_ms:
        rejection = f"stale_quote(buy={buy_age}ms,sell={sell_age}ms)"
    elif gross_edge_bps < min_gross:
        rejection = f"gross_below_min({gross_edge_bps:.1f}bp)"
    elif net_edge_bps < min_net:
        rejection = f"net_below_min({net_edge_bps:.1f}bp)"
    elif slippage_bps > min_depth:
        rejection = f"depth_insufficient(slip={slippage_bps:.1f}bp)"

    # Confidence decays with quote age — stale quotes get 0.5-1.0 confidence
    oldest_age = max(buy_age, sell_age)
    confidence = max(0.2, 1.0 - (oldest_age / max(1, cfg.signal.max_quote_age_ms)))

    return Signal(
        id=str(uuid.uuid4())[:12],
        timestamp_ms=now_ms,
        symbol=buy.symbol,
        buy_venue=buy.venue,
        sell_venue=sell.venue,
        buy_price=buy_price,
        sell_price=sell_price,
        size_usd=trade_usd,
        gross_edge_bps=gross_edge_bps,
        fees_bps=fees_bps,
        slippage_bps=slippage_bps,
        net_edge_bps=net_edge_bps,
        expected_pnl_usd=expected_pnl_usd,
        confidence=confidence,
        rejected_reason=rejection,
    )


def _rejected(buy: Ticker, sell: Ticker, trade_usd: Decimal, why: str, now_ms: int) -> Signal:
    return Signal(
        id=str(uuid.uuid4())[:12],
        timestamp_ms=now_ms,
        symbol=buy.symbol,
        buy_venue=buy.venue,
        sell_venue=sell.venue,
        buy_price=buy.ask,
        sell_price=sell.bid,
        size_usd=trade_usd,
        gross_edge_bps=ZERO,
        fees_bps=ZERO,
        slippage_bps=ZERO,
        net_edge_bps=ZERO,
        expected_pnl_usd=ZERO,
        confidence=0.0,
        rejected_reason=why,
    )


class OpportunityScanner:
    """Given a fresh map of tickers, produces the best scored signal (or None)."""

    def __init__(self, cfg: OpportunityConfig):
        self.cfg = cfg

    def scan(self, tickers: Mapping[str, Ticker]) -> Optional[Signal]:
        if len(tickers) < 2:
            return None

        trade_usd = Decimal(str(self.cfg.execution.max_trade_usd))

        best: Optional[Signal] = None
        for buy_venue, buy in tickers.items():
            for sell_venue, sell in tickers.items():
                if buy_venue == sell_venue:
                    continue
                if buy.ask <= ZERO or sell.bid <= ZERO:
                    continue
                if sell.bid <= buy.ask:
                    continue  # no gross edge, skip

                sig = _build_signal(buy, sell, self.cfg, trade_usd)
                if best is None or sig.net_edge_bps > best.net_edge_bps:
                    best = sig
        return best
