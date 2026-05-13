"""DAG Evolution engine extensions — per-bot attribution, caps, settlements.

Modules:
  bot_registry   — Bot instance management with SQLite persistence
  cap_enforcer   — Daily 1% cap enforcement with surplus routing
  settlement     — EIP-712 signed settlement event builder
  outbox         — Reliable delivery with retry and circuit breaker
  bot_allocator  — Splits pooled engine P&L across active bots
  api_server     — REST API for Carmen's platform integration
"""
from .bot_registry import BotRegistry, BotInstance, BotType, BotTier, BotStatus, TierConfig, TIER_CONFIGS
from .cap_enforcer import CapEnforcer, CappedResult
from .settlement import SettlementBuilder, SettlementEvent, TradeDigest
from .outbox import SettlementOutbox
from .bot_allocator import BotAllocator, AllocationResult

__all__ = [
    "BotRegistry", "BotInstance", "BotType", "BotTier", "BotStatus",
    "TierConfig", "TIER_CONFIGS",
    "CapEnforcer", "CappedResult",
    "SettlementBuilder", "SettlementEvent", "TradeDigest",
    "SettlementOutbox",
    "BotAllocator", "AllocationResult",
]
