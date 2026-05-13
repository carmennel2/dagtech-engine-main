"""Slippage estimation via order book walk.

Two modes:
  1. Full depth walk — if we have an OrderBook, walk it until we've filled size.
  2. Top-of-book heuristic — if we only have a Ticker, apply a configurable
     penalty based on quote size vs. trade size.

Slippage is returned in BPS (positive = cost to us).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable

from ..models import OrderBook, OrderBookLevel, Side, Ticker


ZERO = Decimal("0")


def walk_book(levels: Iterable[OrderBookLevel], target_base: Decimal) -> tuple[Decimal, Decimal]:
    """Walk a side of the book until filled. Returns (avg_price, filled_base).

    If the book is thinner than target_base, returns whatever we could fill.
    """
    remaining = target_base
    cost = ZERO
    filled = ZERO
    for lvl in levels:
        if remaining <= ZERO:
            break
        take = min(lvl.size, remaining)
        cost += take * lvl.price
        filled += take
        remaining -= take
    if filled <= ZERO:
        return ZERO, ZERO
    return cost / filled, filled


def slippage_bps_from_book(book: OrderBook, side: Side, size_base: Decimal) -> tuple[Decimal, Decimal]:
    """Estimate slippage bps relative to top-of-book for a given trade size.

    side=BUY walks asks (we lift), side=SELL walks bids (we hit).
    Returns (slippage_bps, filled_base).
    """
    if side is Side.BUY:
        levels = book.asks
    else:
        levels = book.bids
    if not levels:
        return Decimal("9999"), ZERO

    top_price = levels[0].price
    avg_price, filled = walk_book(levels, size_base)

    if filled < size_base:
        # We'd blow past the book — penalise heavily and cap
        return Decimal("9999"), filled
    if top_price <= ZERO:
        return Decimal("9999"), filled

    if side is Side.BUY:
        # We pay more than top — positive slippage cost
        drift = (avg_price - top_price) / top_price
    else:
        # We receive less than top — positive slippage cost
        drift = (top_price - avg_price) / top_price
    return drift * Decimal("10000"), filled


def slippage_bps_from_ticker(
    ticker: Ticker,
    side: Side,
    size_base: Decimal,
    top_penalty_bps: Decimal = Decimal("5"),
) -> Decimal:
    """Fallback when we only have a top-of-book ticker.

    Penalty scales with trade size vs. quoted size at the top level:
        ratio = size / quoted_size
        slippage = top_penalty * max(1, ratio)
    Capped at 200 bps so a tiny quoted size doesn't nuke the signal.
    """
    if side is Side.BUY:
        quoted = ticker.ask_size
    else:
        quoted = ticker.bid_size
    if quoted <= ZERO:
        return Decimal("200")
    ratio = size_base / quoted
    if ratio <= Decimal("1"):
        return top_penalty_bps
    est = top_penalty_bps * ratio
    return min(est, Decimal("200"))
