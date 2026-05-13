"""Cap Enforcer — applies daily 1% cap per bot, routes surplus to company.

Per the DAG Evolution spec:
  - Each bot earns up to 1% of its max_load per day
  - Surplus above the cap routes to the company wallet
  - The cap resets at 00:00 UTC daily
  - Cap is applied at settlement time (every 12h)

Example:
  Core Arb bot, max_load $202
  Daily cap = 1% × $202 = $2.02/day
  If engine earns $3.50 for this bot in a day:
    → $2.02 goes to bot owner (capped)
    → $1.48 surplus goes to company
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from .bot_registry import BotInstance, BotRegistry, TIER_CONFIGS, BotTier, ZERO

log = logging.getLogger(__name__)

BPS = Decimal("10000")


@dataclass
class CappedResult:
    """Result of applying the daily cap to a bot's gross P&L."""
    bot_id: str
    gross_pnl_usd: Decimal
    capped_pnl_usd: Decimal       # what the owner gets
    surplus_usd: Decimal           # what the company gets
    yield_bps: int                 # yield earned in bps of max_load
    is_capped: bool
    remaining_daily_allowance_usd: Decimal


class CapEnforcer:
    """Enforces the 1% daily cap per bot and tracks daily usage."""

    def __init__(self, registry: BotRegistry):
        self.registry = registry
        # In-memory daily tracking: {bot_id: earned_today_usd}
        # Resets at UTC midnight
        self._daily_earned: dict[str, Decimal] = {}
        self._current_day: Optional[str] = None

    def _check_day_reset(self):
        """Reset daily counters at UTC midnight."""
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if today != self._current_day:
            self._daily_earned.clear()
            self._current_day = today
            log.info("Daily cap counters reset for %s", today)

    def apply_cap(self, bot: BotInstance, gross_pnl_usd: Decimal) -> CappedResult:
        """Apply the 1% daily cap to a bot's gross P&L.

        Returns a CappedResult with the split between owner and company.
        Negative P&L (losses) pass through uncapped — losses are the owner's.
        """
        self._check_day_reset()

        # Losses pass through uncapped
        if gross_pnl_usd <= ZERO:
            yield_bps = 0
            if bot.tier_config.max_load_usd > ZERO:
                yield_bps = int((gross_pnl_usd / bot.tier_config.max_load_usd) * BPS)
            return CappedResult(
                bot_id=bot.bot_id,
                gross_pnl_usd=gross_pnl_usd,
                capped_pnl_usd=gross_pnl_usd,
                surplus_usd=ZERO,
                yield_bps=yield_bps,
                is_capped=False,
                remaining_daily_allowance_usd=self._remaining_allowance(bot),
            )

        daily_cap = bot.daily_cap_usd
        already_earned = self._daily_earned.get(bot.bot_id, ZERO)
        remaining = max(ZERO, daily_cap - already_earned)

        if gross_pnl_usd <= remaining:
            # Under cap — full amount to owner
            capped = gross_pnl_usd
            surplus = ZERO
            is_capped = False
        else:
            # Over cap — split
            capped = remaining
            surplus = gross_pnl_usd - remaining
            is_capped = True
            log.info("Bot %s HIT DAILY CAP: gross $%.4f, capped $%.4f, surplus $%.4f",
                     bot.bot_id, gross_pnl_usd, capped, surplus)

        # Update daily tracker
        self._daily_earned[bot.bot_id] = already_earned + capped

        # Calculate yield in bps of max_load
        yield_bps = 0
        if bot.tier_config.max_load_usd > ZERO:
            yield_bps = int((capped / bot.tier_config.max_load_usd) * BPS)

        return CappedResult(
            bot_id=bot.bot_id,
            gross_pnl_usd=gross_pnl_usd,
            capped_pnl_usd=capped,
            surplus_usd=surplus,
            yield_bps=yield_bps,
            is_capped=is_capped,
            remaining_daily_allowance_usd=max(ZERO, daily_cap - self._daily_earned.get(bot.bot_id, ZERO)),
        )

    def _remaining_allowance(self, bot: BotInstance) -> Decimal:
        already = self._daily_earned.get(bot.bot_id, ZERO)
        return max(ZERO, bot.daily_cap_usd - already)

    def check_lifespan(self, bot: BotInstance, additional_yield_bps: int) -> bool:
        """Check if adding this yield would exceed the bot's lifespan cap.

        Returns True if the bot should be RETIRED after this yield is applied.
        """
        new_total = bot.cumulative_yield_bps + additional_yield_bps
        return new_total >= bot.tier_config.lifespan_yield_bps

    def get_daily_summary(self, bot_id: str) -> dict:
        """Get today's cap usage for a bot."""
        self._check_day_reset()
        earned = self._daily_earned.get(bot_id, ZERO)
        return {
            "bot_id": bot_id,
            "date": self._current_day,
            "earned_today_usd": float(earned),
        }
