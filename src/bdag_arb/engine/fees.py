"""Fee calculator — per-venue taker fees in basis points.

Reads config/fees.yaml. Assumes TAKER fills for arb (we're crossing the spread).
Maker fees are irrelevant for signal scoring — if we ever convert to maker-only,
that's a whole separate strategy with its own adverse-selection profile.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class VenueFees:
    venue: str
    taker: Decimal            # as a fraction, e.g. 0.002 = 20 bps
    maker: Decimal
    bdag_withdrawal: Decimal  # in BDAG units
    usdt_withdrawal: Decimal  # in USDT units
    transfer_minutes: int

    @property
    def taker_bps(self) -> Decimal:
        return self.taker * Decimal("10000")


class FeeBook:
    """Wraps the fees.yaml config for quick per-venue lookups."""

    def __init__(self, per_venue: dict[str, VenueFees]):
        self._venues = per_venue

    def get(self, venue: str) -> VenueFees:
        if venue not in self._venues:
            raise KeyError(f"no fee schedule for venue '{venue}'")
        return self._venues[venue]

    def round_trip_fee_bps(self, buy_venue: str, sell_venue: str) -> Decimal:
        """Total fees in bps for a buy+sell round trip (ignores transfer fees).

        For inventory-mode arb we pre-position capital on both legs so there's no
        on-chain transfer per trade — only the two taker fees.
        """
        return self.get(buy_venue).taker_bps + self.get(sell_venue).taker_bps

    @classmethod
    def from_yaml_dict(cls, data: dict) -> "FeeBook":
        per_venue: dict[str, VenueFees] = {}
        for venue, cfg in (data.get("venues") or {}).items():
            per_venue[venue] = VenueFees(
                venue=venue,
                taker=Decimal(str(cfg.get("taker", "0.002"))),
                maker=Decimal(str(cfg.get("maker", "0.001"))),
                bdag_withdrawal=Decimal(str(cfg.get("bdag_withdrawal", "0"))),
                usdt_withdrawal=Decimal(str(cfg.get("usdt_withdrawal", "1"))),
                transfer_minutes=int(cfg.get("transfer_minutes", 30)),
            )
        return cls(per_venue)
