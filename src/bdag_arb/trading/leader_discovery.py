"""Leader Discovery — fetches and ranks top traders from BingX leaderboard.

BingX exposes a public copy-trading leaderboard. This module:
  1. Fetches the leaderboard (top traders by ROI / PnL / win rate)
  2. Ranks them using a composite score
  3. Caches rankings for a configurable TTL
  4. Provides a clean interface for the CopyEngine to pick leaders

The BingX copy-trade API endpoints used:
  - GET /openApi/copyTrading/v1/trace/topTraderList  (public leaderboard)
  - GET /openApi/copyTrading/v1/trace/traderDetail    (trader stats)
  - GET /openApi/copyTrading/v1/trace/currentTrack     (open positions)
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import aiohttp

log = logging.getLogger(__name__)


class SortMetric(str, Enum):
    ROI = "roi"
    PNL = "pnl"
    WIN_RATE = "winRate"
    COPIERS = "copiers"


@dataclass
class LeaderProfile:
    """A ranked trader from the BingX leaderboard."""
    trader_id: str
    nickname: str
    roi_pct: float             # 30-day ROI %
    pnl_usd: float             # 30-day total PnL
    win_rate_pct: float        # win rate %
    total_trades: int
    copier_count: int
    aum_usd: float             # assets under management
    max_drawdown_pct: float
    avg_holding_hours: float
    composite_score: float = 0.0  # our ranking score
    last_updated_ms: int = 0


@dataclass
class LeaderPosition:
    """An open position held by a leader trader."""
    symbol: str
    side: str            # "Long" or "Short"
    entry_price: float
    mark_price: float
    size_usd: float
    leverage: int
    unrealized_pnl: float
    timestamp_ms: int


@dataclass
class DiscoveryConfig:
    """Configuration for leader discovery."""
    bingx_api_base: str = "https://open-api.bingx.com"
    refresh_interval_secs: float = 300.0   # re-fetch every 5 min
    top_n: int = 50                        # fetch top 50 traders
    min_roi_pct: float = 10.0              # minimum 30d ROI to qualify
    min_win_rate_pct: float = 55.0         # minimum win rate
    min_trades: int = 20                   # minimum trades in period
    max_drawdown_pct: float = 30.0         # max acceptable drawdown
    # Composite score weights (must sum to 1.0)
    weight_roi: float = 0.35
    weight_win_rate: float = 0.25
    weight_pnl: float = 0.20
    weight_drawdown: float = 0.10
    weight_consistency: float = 0.10


class LeaderDiscovery:
    """Discovers and ranks top traders from BingX copy-trading leaderboard."""

    def __init__(self, config: DiscoveryConfig | None = None):
        self.config = config or DiscoveryConfig()
        self._leaders: list[LeaderProfile] = []
        self._last_refresh: float = 0
        self._session: Optional[aiohttp.ClientSession] = None
        self._running = False

    async def start(self):
        """Start the discovery background loop."""
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)
        )
        self._running = True
        log.info("Leader discovery started (refresh every %.0fs)", self.config.refresh_interval_secs)
        while self._running:
            try:
                await self._refresh_leaderboard()
            except Exception as e:
                log.error("Leader discovery refresh failed: %s", e)
            await asyncio.sleep(self.config.refresh_interval_secs)

    async def stop(self):
        self._running = False
        if self._session:
            await self._session.close()
        log.info("Leader discovery stopped")

    async def _refresh_leaderboard(self):
        """Fetch the BingX leaderboard and compute rankings."""
        raw_leaders = await self._fetch_leaderboard()
        if not raw_leaders:
            log.warning("No leaders returned from BingX leaderboard")
            return

        # Filter by minimum criteria
        qualified = [
            l for l in raw_leaders
            if l.roi_pct >= self.config.min_roi_pct
            and l.win_rate_pct >= self.config.min_win_rate_pct
            and l.total_trades >= self.config.min_trades
            and l.max_drawdown_pct <= self.config.max_drawdown_pct
        ]

        # Compute composite scores
        for leader in qualified:
            leader.composite_score = self._compute_score(leader, qualified)

        # Sort by composite score descending
        qualified.sort(key=lambda l: l.composite_score, reverse=True)
        self._leaders = qualified
        self._last_refresh = time.time()

        log.info(
            "Leader discovery: %d qualified out of %d fetched. Top: %s (%.1f)",
            len(qualified), len(raw_leaders),
            qualified[0].nickname if qualified else "N/A",
            qualified[0].composite_score if qualified else 0,
        )

    async def _fetch_leaderboard(self) -> list[LeaderProfile]:
        """Fetch top traders from BingX copy-trading API."""
        if not self._session:
            return []

        url = f"{self.config.bingx_api_base}/openApi/copyTrading/v1/trace/topTraderList"
        params = {
            "pageNo": 1,
            "pageSize": self.config.top_n,
            "sortType": "ROI",        # sort by ROI initially
            "statisticsCycle": "30D",  # 30-day window
        }

        try:
            async with self._session.get(url, params=params) as resp:
                if resp.status != 200:
                    log.error("BingX leaderboard API returned %d", resp.status)
                    return []
                data = await resp.json()
        except Exception as e:
            log.error("BingX leaderboard fetch error: %s", e)
            return []

        # Parse the response — BingX returns { "code": 0, "data": { "list": [...] } }
        if data.get("code") != 0:
            log.error("BingX API error: %s", data.get("msg", "unknown"))
            return []

        traders_list = data.get("data", {}).get("list", [])
        leaders = []
        now_ms = int(time.time() * 1000)

        for t in traders_list:
            try:
                leaders.append(LeaderProfile(
                    trader_id=str(t.get("portfolioId", t.get("uid", ""))),
                    nickname=t.get("nickName", t.get("nickname", "Unknown")),
                    roi_pct=float(t.get("roi", 0)) * 100,  # API returns decimal
                    pnl_usd=float(t.get("pnl", 0)),
                    win_rate_pct=float(t.get("winRate", 0)) * 100,
                    total_trades=int(t.get("tradeCount", t.get("totalCount", 0))),
                    copier_count=int(t.get("copierCount", t.get("followerCount", 0))),
                    aum_usd=float(t.get("aum", t.get("marginBalance", 0))),
                    max_drawdown_pct=float(t.get("maxDrawdown", t.get("mdd", 0))) * 100,
                    avg_holding_hours=float(t.get("avgHoldingTime", 0)),
                    last_updated_ms=now_ms,
                ))
            except (ValueError, TypeError) as e:
                log.debug("Skipping malformed trader entry: %s", e)
                continue

        return leaders

    async def get_leader_positions(self, trader_id: str) -> list[LeaderPosition]:
        """Fetch a leader's current open positions."""
        if not self._session:
            return []

        url = f"{self.config.bingx_api_base}/openApi/copyTrading/v1/trace/currentTrack"
        params = {"portfolioId": trader_id}

        try:
            async with self._session.get(url, params=params) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
        except Exception as e:
            log.error("Failed to fetch positions for %s: %s", trader_id, e)
            return []

        if data.get("code") != 0:
            return []

        positions_data = data.get("data", [])
        if isinstance(positions_data, dict):
            positions_data = positions_data.get("list", [])

        positions = []
        for p in positions_data:
            try:
                positions.append(LeaderPosition(
                    symbol=p.get("symbol", ""),
                    side=p.get("positionSide", "Long"),
                    entry_price=float(p.get("entryPrice", 0)),
                    mark_price=float(p.get("markPrice", p.get("lastPrice", 0))),
                    size_usd=float(p.get("positionValue", p.get("positionAmt", 0))),
                    leverage=int(p.get("leverage", 1)),
                    unrealized_pnl=float(p.get("unRealizedProfit", 0)),
                    timestamp_ms=int(p.get("updateTime", time.time() * 1000)),
                ))
            except (ValueError, TypeError):
                continue

        return positions

    def _compute_score(self, leader: LeaderProfile, pool: list[LeaderProfile]) -> float:
        """Compute composite ranking score (0-100)."""
        cfg = self.config

        # Normalize each metric relative to the pool
        max_roi = max(l.roi_pct for l in pool) or 1
        max_pnl = max(l.pnl_usd for l in pool) or 1
        max_wr = max(l.win_rate_pct for l in pool) or 1

        roi_score = min(leader.roi_pct / max_roi, 1.0)
        pnl_score = min(leader.pnl_usd / max_pnl, 1.0) if leader.pnl_usd > 0 else 0
        wr_score = leader.win_rate_pct / max_wr

        # Drawdown: lower is better (invert)
        dd_score = max(0, 1.0 - (leader.max_drawdown_pct / cfg.max_drawdown_pct))

        # Consistency: more trades = more reliable signal
        consistency_score = min(leader.total_trades / 100, 1.0)

        composite = (
            cfg.weight_roi * roi_score
            + cfg.weight_pnl * pnl_score
            + cfg.weight_win_rate * wr_score
            + cfg.weight_drawdown * dd_score
            + cfg.weight_consistency * consistency_score
        ) * 100

        return round(composite, 2)

    def get_rankings(self, top_n: int = 20) -> list[LeaderProfile]:
        """Return the current top-N ranked leaders."""
        return self._leaders[:top_n]

    def get_leader(self, trader_id: str) -> Optional[LeaderProfile]:
        """Look up a specific leader by ID."""
        for l in self._leaders:
            if l.trader_id == trader_id:
                return l
        return None

    def get_stats(self) -> dict:
        return {
            "total_qualified": len(self._leaders),
            "last_refresh": self._last_refresh,
            "top_3": [
                {"id": l.trader_id, "name": l.nickname, "score": l.composite_score}
                for l in self._leaders[:3]
            ],
        }
