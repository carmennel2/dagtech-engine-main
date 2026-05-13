"""Bot Registry — manages bot instances with per-bot identity and tier config.

Each bot purchase on-chain triggers a registration here (via the API).
The registry maps botId → owner, tier, max_load, lifespan cap, and status.

Bot tiers and their parameters (from DAG Evolution Product Guide):
  Core Arb:       cost $101,   max_load $202,   lifespan yield 365%
  Kernel Arb:     cost $505,   max_load $1010,  lifespan yield 520%
  Engine Arb:     cost $2525,  max_load $5050,  lifespan yield 730%
  Mainframe Arb:  cost $12625, max_load $25250, lifespan yield 1080%
  Core Copy:      cost $101,   max_load $202,   lifespan yield 365%
  Kernel Copy:    cost $505,   max_load $1010,  lifespan yield 520%
  Engine Copy:    cost $2525,  max_load $5050,  lifespan yield 730%
  Mainframe Copy: cost $12625, max_load $25250, lifespan yield 1080%
"""
from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Optional

log = logging.getLogger(__name__)

ZERO = Decimal("0")
BPS_100 = Decimal("10000")  # 100% in bps


class BotType(str, Enum):
    ARBITRAGE = "Arbitrage"
    COPY = "Copy"
    AUTO = "Auto"


class BotTier(str, Enum):
    CORE = "Core"
    KERNEL = "Kernel"
    ENGINE = "Engine"
    MAINFRAME = "Mainframe"


class BotStatus(str, Enum):
    ACTIVE = "active"
    RETIRED = "retired"      # lifespan cap reached
    SUSPENDED = "suspended"  # admin action
    PENDING = "pending"      # registered but not yet funded


@dataclass
class TierConfig:
    """Immutable tier parameters — matches product guide."""
    cost_usd: Decimal
    max_load_usd: Decimal          # 2x cost
    lifespan_yield_bps: int        # 365% = 3_650_000 bps
    daily_cap_bps: int = 100       # 1% = 100 bps (of max_load)


# Tier configs — these are IMMUTABLE per spec (no admin override at contract level)
TIER_CONFIGS: dict[BotTier, TierConfig] = {
    BotTier.CORE: TierConfig(
        cost_usd=Decimal("101"),
        max_load_usd=Decimal("202"),
        lifespan_yield_bps=3_650_000,   # 365%
        daily_cap_bps=100,              # 1%/day of max_load
    ),
    BotTier.KERNEL: TierConfig(
        cost_usd=Decimal("505"),
        max_load_usd=Decimal("1010"),
        lifespan_yield_bps=5_200_000,   # 520%
        daily_cap_bps=100,
    ),
    BotTier.ENGINE: TierConfig(
        cost_usd=Decimal("2525"),
        max_load_usd=Decimal("5050"),
        lifespan_yield_bps=7_300_000,   # 730%
        daily_cap_bps=100,
    ),
    BotTier.MAINFRAME: TierConfig(
        cost_usd=Decimal("12625"),
        max_load_usd=Decimal("25250"),
        lifespan_yield_bps=10_800_000,  # 1080%
        daily_cap_bps=100,
    ),
}


@dataclass
class BotInstance:
    """A single bot owned by a user."""
    bot_id: str
    owner_wallet: str
    bot_type: BotType
    bot_tier: BotTier
    tier_config: TierConfig
    status: BotStatus = BotStatus.ACTIVE
    created_at_ms: int = 0
    loaded_usd: Decimal = ZERO      # user's deposited capital
    cumulative_yield_bps: int = 0   # running total vs lifespan cap
    total_pnl_usd: Decimal = ZERO
    total_trades: int = 0

    @property
    def lifespan_remaining_bps(self) -> int:
        return max(0, self.tier_config.lifespan_yield_bps - self.cumulative_yield_bps)

    @property
    def lifespan_pct(self) -> float:
        if self.tier_config.lifespan_yield_bps == 0:
            return 100.0
        return (self.cumulative_yield_bps / self.tier_config.lifespan_yield_bps) * 100.0

    @property
    def is_retired(self) -> bool:
        return self.cumulative_yield_bps >= self.tier_config.lifespan_yield_bps

    @property
    def daily_cap_usd(self) -> Decimal:
        """1% of max_load per day."""
        return self.tier_config.max_load_usd * Decimal(self.tier_config.daily_cap_bps) / BPS_100


class BotRegistry:
    """Persistent bot registry backed by SQLite."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._init_schema()

    def _init_schema(self):
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS bot_instances (
                bot_id          TEXT PRIMARY KEY,
                owner_wallet    TEXT NOT NULL,
                bot_type        TEXT NOT NULL,
                bot_tier        TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'active',
                created_at_ms   INTEGER NOT NULL,
                loaded_usd      REAL NOT NULL DEFAULT 0,
                cumulative_yield_bps INTEGER NOT NULL DEFAULT 0,
                total_pnl_usd   REAL NOT NULL DEFAULT 0,
                total_trades    INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS ix_bots_owner ON bot_instances(owner_wallet);
            CREATE INDEX IF NOT EXISTS ix_bots_status ON bot_instances(status);

            CREATE TABLE IF NOT EXISTS bot_trades (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id          TEXT NOT NULL,
                signal_id       TEXT NOT NULL,
                ts_ms           INTEGER NOT NULL,
                symbol          TEXT NOT NULL,
                buy_venue       TEXT NOT NULL,
                sell_venue      TEXT NOT NULL,
                buy_price       REAL NOT NULL,
                sell_price      REAL NOT NULL,
                size_usd        REAL NOT NULL,
                gross_pnl_usd   REAL NOT NULL,
                capped_pnl_usd  REAL NOT NULL,
                surplus_usd     REAL NOT NULL DEFAULT 0,
                FOREIGN KEY (bot_id) REFERENCES bot_instances(bot_id)
            );
            CREATE INDEX IF NOT EXISTS ix_bot_trades_bot ON bot_trades(bot_id, ts_ms);
        """)

    def register_bot(
        self,
        owner_wallet: str,
        bot_type: BotType,
        bot_tier: BotTier,
        bot_id: Optional[str] = None,
        loaded_usd: Decimal = ZERO,
    ) -> BotInstance:
        """Register a new bot instance. Called when BotSale event is received."""
        if bot_id is None:
            bot_id = f"0x{uuid.uuid4().hex}"
        now_ms = int(time.time() * 1000)
        tier_cfg = TIER_CONFIGS[bot_tier]

        # Enforce max_load
        if loaded_usd > tier_cfg.max_load_usd:
            loaded_usd = tier_cfg.max_load_usd

        self._conn.execute(
            "INSERT INTO bot_instances(bot_id, owner_wallet, bot_type, bot_tier, "
            "status, created_at_ms, loaded_usd) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (bot_id, owner_wallet.lower(), bot_type.value, bot_tier.value,
             BotStatus.ACTIVE.value, now_ms, float(loaded_usd)),
        )
        log.info("Registered bot %s: %s %s for %s (loaded $%.2f)",
                 bot_id, bot_type.value, bot_tier.value, owner_wallet, loaded_usd)

        return BotInstance(
            bot_id=bot_id,
            owner_wallet=owner_wallet.lower(),
            bot_type=bot_type,
            bot_tier=bot_tier,
            tier_config=tier_cfg,
            status=BotStatus.ACTIVE,
            created_at_ms=now_ms,
            loaded_usd=loaded_usd,
        )

    def get_bot(self, bot_id: str) -> Optional[BotInstance]:
        row = self._conn.execute(
            "SELECT bot_id, owner_wallet, bot_type, bot_tier, status, "
            "created_at_ms, loaded_usd, cumulative_yield_bps, total_pnl_usd, total_trades "
            "FROM bot_instances WHERE bot_id=?", (bot_id,)
        ).fetchone()
        if not row:
            return None
        return self._row_to_bot(row)

    def get_active_bots(self, bot_type: Optional[BotType] = None) -> list[BotInstance]:
        if bot_type:
            rows = self._conn.execute(
                "SELECT * FROM bot_instances WHERE status='active' AND bot_type=?",
                (bot_type.value,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM bot_instances WHERE status='active'"
            ).fetchall()
        return [self._row_to_bot(r) for r in rows]

    def update_bot_pnl(self, bot_id: str, pnl_usd: Decimal, yield_bps: int, trades: int = 1):
        """Update cumulative P&L and yield after a settlement period."""
        self._conn.execute(
            "UPDATE bot_instances SET total_pnl_usd = total_pnl_usd + ?, "
            "cumulative_yield_bps = cumulative_yield_bps + ?, "
            "total_trades = total_trades + ? "
            "WHERE bot_id=?",
            (float(pnl_usd), yield_bps, trades, bot_id),
        )
        # Check retirement
        row = self._conn.execute(
            "SELECT cumulative_yield_bps, bot_tier FROM bot_instances WHERE bot_id=?",
            (bot_id,)
        ).fetchone()
        if row:
            cum_yield, tier_str = row
            tier = BotTier(tier_str)
            if cum_yield >= TIER_CONFIGS[tier].lifespan_yield_bps:
                self._conn.execute(
                    "UPDATE bot_instances SET status='retired' WHERE bot_id=?",
                    (bot_id,),
                )
                log.info("Bot %s RETIRED — cumulative yield %d >= cap %d",
                         bot_id, cum_yield, TIER_CONFIGS[tier].lifespan_yield_bps)

    def record_bot_trade(
        self, bot_id: str, signal_id: str, ts_ms: int,
        symbol: str, buy_venue: str, sell_venue: str,
        buy_price: float, sell_price: float, size_usd: float,
        gross_pnl: float, capped_pnl: float, surplus: float,
    ):
        self._conn.execute(
            "INSERT INTO bot_trades(bot_id, signal_id, ts_ms, symbol, buy_venue, "
            "sell_venue, buy_price, sell_price, size_usd, gross_pnl_usd, "
            "capped_pnl_usd, surplus_usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (bot_id, signal_id, ts_ms, symbol, buy_venue, sell_venue,
             buy_price, sell_price, size_usd, gross_pnl, capped_pnl, surplus),
        )

    def retire_bot(self, bot_id: str):
        self._conn.execute(
            "UPDATE bot_instances SET status='retired' WHERE bot_id=?", (bot_id,))

    def _row_to_bot(self, row) -> BotInstance:
        bot_tier = BotTier(row[3])
        return BotInstance(
            bot_id=row[0],
            owner_wallet=row[1],
            bot_type=BotType(row[2]),
            bot_tier=bot_tier,
            tier_config=TIER_CONFIGS[bot_tier],
            status=BotStatus(row[4]),
            created_at_ms=row[5],
            loaded_usd=Decimal(str(row[6])),
            cumulative_yield_bps=row[7],
            total_pnl_usd=Decimal(str(row[8])),
            total_trades=row[9],
        )
