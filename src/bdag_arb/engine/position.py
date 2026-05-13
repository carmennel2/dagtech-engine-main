"""Per-venue inventory tracker.

Tracks BDAG and USDT balances per venue. In paper mode these are fictional.
In live mode (Phase 5) these get reconciled against real balance endpoints.

Exposes `can_afford(trade)` — the primary gate before a signal becomes a trade.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


ZERO = Decimal("0")


@dataclass
class VenueBalance:
    venue: str
    base: Decimal = ZERO       # BDAG
    quote: Decimal = ZERO      # USDT

    def value_usd(self, mid_price: Decimal) -> Decimal:
        return self.base * mid_price + self.quote


@dataclass
class PositionBook:
    balances: dict[str, VenueBalance] = field(default_factory=dict)

    def ensure(self, venue: str) -> VenueBalance:
        if venue not in self.balances:
            self.balances[venue] = VenueBalance(venue=venue)
        return self.balances[venue]

    def seed(self, venue: str, base: Decimal, quote: Decimal) -> None:
        b = self.ensure(venue)
        b.base = base
        b.quote = quote

    def can_afford_buy(self, venue: str, cost_usdt: Decimal) -> bool:
        return self.ensure(venue).quote >= cost_usdt

    def can_afford_sell(self, venue: str, size_base: Decimal) -> bool:
        return self.ensure(venue).base >= size_base

    def apply_buy(self, venue: str, size_base: Decimal, cost_usdt: Decimal) -> None:
        b = self.ensure(venue)
        b.base += size_base
        b.quote -= cost_usdt

    def apply_sell(self, venue: str, size_base: Decimal, proceeds_usdt: Decimal) -> None:
        b = self.ensure(venue)
        b.base -= size_base
        b.quote += proceeds_usdt

    def total_value_usd(self, mid_prices: dict[str, Decimal]) -> Decimal:
        total = ZERO
        for venue, bal in self.balances.items():
            mid = mid_prices.get(venue, ZERO)
            total += bal.value_usd(mid)
        return total

    def snapshot(self) -> dict[str, dict[str, str]]:
        return {
            v: {"base": str(b.base), "quote": str(b.quote)}
            for v, b in self.balances.items()
        }
