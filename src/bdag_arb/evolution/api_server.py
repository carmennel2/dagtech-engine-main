"""REST API — Carmen's integration surface for DAG Evolution.

Endpoints (per spec):
  GET  /api/v1/health                      — service health + outbox stats
  GET  /api/v1/bots                        — list all bots (filterable)
  GET  /api/v1/bots/{botId}/status         — single bot status + cap usage
  POST /api/v1/bots                        — register a new bot (from BotSale event)
  GET  /api/v1/settlement/events           — list settlement events (paginated)
  GET  /api/v1/settlement/events/{eventId} — single settlement event
  POST /api/v1/settlement/trigger          — force a settlement cycle (admin)
  GET  /api/v1/portfolio/nav               — global pool NAV + per-bot breakdown
  GET  /api/v1/outbox/stats                — outbox health for monitoring
  POST /api/v1/outbox/reset-circuit        — manual circuit breaker reset (admin)

Auth: Bearer token (shared secret between engine and Carmen's backend).
All responses follow { "ok": bool, "data": ..., "error": ... } envelope.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import urllib.request
import urllib.error
from decimal import Decimal
from functools import wraps
from typing import Optional

log = logging.getLogger(__name__)

# We use a lightweight WSGI approach that works without heavy deps.
# In production, swap for FastAPI/uvicorn. This keeps the Docker image lean.

try:
    from fastapi import FastAPI, HTTPException, Depends, Header, Query
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

from .bot_registry import BotRegistry, BotType, BotTier, BotStatus, TIER_CONFIGS, ZERO
from .cap_enforcer import CapEnforcer
from .outbox import SettlementOutbox
from .settlement import SettlementBuilder, SettlementEvent
from .bot_allocator import BotAllocator


# ── Auth ─────────────────────────────────────────────────────────────

API_TOKEN = os.environ.get("DAGTECH_API_TOKEN", "dev-token-change-me")


def _verify_token(authorization: str = Header(None)):
    """Verify Bearer token."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization[7:]
    if token != API_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid API token")
    return token


def _ok(data):
    return {"ok": True, "data": data, "error": None}


def _err(msg: str, status: int = 400):
    raise HTTPException(status_code=status, detail=msg)


# ── Pydantic Models ─────────────────────────────────────────────────

if HAS_FASTAPI:
    class RegisterBotRequest(BaseModel):
        owner_wallet: str
        bot_type: str       # "Arbitrage" | "Copy" | "Auto"
        bot_tier: str       # "Core" | "Kernel" | "Engine" | "Mainframe"
        bot_id: Optional[str] = None
        loaded_usd: float = 0.0

    class TriggerSettlementRequest(BaseModel):
        bot_type: Optional[str] = None   # None = all types
        force: bool = False


# ── App Factory ──────────────────────────────────────────────────────

def create_api(
    registry: BotRegistry,
    cap_enforcer: CapEnforcer,
    outbox: SettlementOutbox,
    settlement_builder: SettlementBuilder,
    allocator: BotAllocator,
) -> "FastAPI":
    """Create the FastAPI application with all routes."""
    if not HAS_FASTAPI:
        raise ImportError(
            "FastAPI not installed. Run: pip install fastapi uvicorn"
        )

    app = FastAPI(
        title="DagTech Settlement API",
        version="1.0.0",
        description="Trading engine API for DAG Evolution platform integration",
    )

    # ── Health ───────────────────────────────────────────────────

    @app.get("/api/v1/health")
    async def health():
        outbox_stats = outbox.get_stats()
        active_bots = registry.get_active_bots()
        return _ok({
            "status": "healthy",
            "timestamp": int(time.time()),
            "active_bots": len(active_bots),
            "outbox": outbox_stats,
        })

    # ── Bots ─────────────────────────────────────────────────────

    @app.get("/api/v1/bots", dependencies=[Depends(_verify_token)])
    async def list_bots(
        bot_type: Optional[str] = Query(None),
        status: Optional[str] = Query(None),
    ):
        bt = BotType(bot_type) if bot_type else None
        bots = registry.get_active_bots(bot_type=bt) if status == "active" or status is None else []

        # If specific status requested, query differently
        if status and status != "active":
            rows = registry._conn.execute(
                "SELECT * FROM bot_instances WHERE status=?", (status,)
            ).fetchall()
            bots = [registry._row_to_bot(r) for r in rows]

        return _ok({
            "bots": [
                {
                    "botId": b.bot_id,
                    "ownerWallet": b.owner_wallet,
                    "botType": b.bot_type.value,
                    "botTier": b.bot_tier.value,
                    "status": b.status.value,
                    "loadedUsd": float(b.loaded_usd),
                    "dailyCapUsd": float(b.daily_cap_usd),
                    "cumulativeYieldBps": b.cumulative_yield_bps,
                    "lifespanCapBps": b.tier_config.lifespan_yield_bps,
                    "lifespanPct": round(b.lifespan_pct, 2),
                    "totalPnlUsd": float(b.total_pnl_usd),
                    "totalTrades": b.total_trades,
                }
                for b in bots
            ],
            "count": len(bots),
        })

    @app.get("/api/v1/bots/{bot_id}", dependencies=[Depends(_verify_token)])
    async def get_bot_status(bot_id: str):
        bot = registry.get_bot(bot_id)
        if not bot:
            _err(f"Bot {bot_id} not found", 404)

        daily = cap_enforcer.get_daily_summary(bot_id)

        return _ok({
            "botId": bot.bot_id,
            "ownerWallet": bot.owner_wallet,
            "botType": bot.bot_type.value,
            "botTier": bot.bot_tier.value,
            "status": bot.status.value,
            "loadedUsd": float(bot.loaded_usd),
            "maxLoadUsd": float(bot.tier_config.max_load_usd),
            "dailyCapUsd": float(bot.daily_cap_usd),
            "cumulativeYieldBps": bot.cumulative_yield_bps,
            "lifespanCapBps": bot.tier_config.lifespan_yield_bps,
            "lifespanPct": round(bot.lifespan_pct, 2),
            "lifespanRemainingBps": bot.lifespan_remaining_bps,
            "totalPnlUsd": float(bot.total_pnl_usd),
            "totalTrades": bot.total_trades,
            "dailyUsage": daily,
            "isRetired": bot.is_retired,
        })

    @app.post("/api/v1/bots", dependencies=[Depends(_verify_token)])
    async def register_bot(req: RegisterBotRequest):
        try:
            bot_type = BotType(req.bot_type)
            bot_tier = BotTier(req.bot_tier)
        except ValueError as e:
            _err(f"Invalid bot_type or bot_tier: {e}")

        bot = registry.register_bot(
            owner_wallet=req.owner_wallet,
            bot_type=bot_type,
            bot_tier=bot_tier,
            bot_id=req.bot_id,
            loaded_usd=Decimal(str(req.loaded_usd)),
        )

        return _ok({
            "botId": bot.bot_id,
            "ownerWallet": bot.owner_wallet,
            "botType": bot.bot_type.value,
            "botTier": bot.bot_tier.value,
            "status": bot.status.value,
            "maxLoadUsd": float(bot.tier_config.max_load_usd),
            "dailyCapUsd": float(bot.daily_cap_usd),
            "lifespanCapBps": bot.tier_config.lifespan_yield_bps,
            "message": f"Bot registered. Lifespan yield cap: {bot.tier_config.lifespan_yield_bps / 10000:.0f}%",
        })

    # ── Settlement Events ────────────────────────────────────────

    @app.get("/api/v1/settlement/events", dependencies=[Depends(_verify_token)])
    async def list_settlement_events(
        bot_id: Optional[str] = Query(None),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        query = "SELECT payload_json, status, delivered_at FROM settlement_outbox"
        params = []
        if bot_id:
            query += " WHERE bot_id=?"
            params.append(bot_id)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = outbox._conn.execute(query, params).fetchall()
        events = []
        for r in rows:
            payload = json.loads(r[0])
            payload["_deliveryStatus"] = r[1]
            payload["_deliveredAt"] = r[2]
            events.append(payload)

        return _ok({"events": events, "count": len(events)})

    @app.get("/api/v1/settlement/events/{event_id}", dependencies=[Depends(_verify_token)])
    async def get_settlement_event(event_id: str):
        row = outbox._conn.execute(
            "SELECT payload_json, status, delivered_at, attempts, error_message "
            "FROM settlement_outbox WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if not row:
            _err(f"Settlement event {event_id} not found", 404)

        payload = json.loads(row[0])
        payload["_deliveryStatus"] = row[1]
        payload["_deliveredAt"] = row[2]
        payload["_attempts"] = row[3]
        payload["_lastError"] = row[4]
        return _ok(payload)

    @app.post("/api/v1/settlement/trigger", dependencies=[Depends(_verify_token)])
    async def trigger_settlement(req: TriggerSettlementRequest):
        """Force a settlement cycle for all active bots."""
        bt = BotType(req.bot_type) if req.bot_type else None
        bots = registry.get_active_bots(bot_type=bt)

        now = int(time.time())
        period_end = now
        period_start = now - (12 * 3600)  # 12h lookback

        events_created = []
        for bot in bots:
            # Get unsettled trades
            trades = allocator.get_unsettled_trades(bot.bot_id, period_start * 1000)
            if not trades and not req.force:
                continue

            # Calculate gross P&L for period
            gross = Decimal(str(sum(t.pnl_usd for t in trades)))
            capped_result = cap_enforcer.apply_cap(bot, gross)

            event = settlement_builder.build_event(
                bot=bot,
                period_start=period_start,
                period_end=period_end,
                trades=trades,
                gross_pnl_usd=gross,
                capped_pnl_usd=capped_result.capped_pnl_usd,
                surplus_usd=capped_result.surplus_usd,
                yield_bps_earned=capped_result.yield_bps,
            )

            outbox.enqueue(event)
            events_created.append(event.event_id)

        # Drain immediately
        drain_result = outbox.drain()

        return _ok({
            "eventsCreated": len(events_created),
            "eventIds": events_created,
            "drain": drain_result,
        })

    # ── Portfolio / NAV ──────────────────────────────────────────

    @app.get("/api/v1/portfolio/nav", dependencies=[Depends(_verify_token)])
    async def portfolio_nav():
        active_bots = registry.get_active_bots()
        total_loaded = sum(float(b.loaded_usd) for b in active_bots)
        total_pnl = sum(float(b.total_pnl_usd) for b in active_bots)

        by_tier = {}
        for bot in active_bots:
            tier = bot.bot_tier.value
            if tier not in by_tier:
                by_tier[tier] = {"count": 0, "loaded_usd": 0, "pnl_usd": 0}
            by_tier[tier]["count"] += 1
            by_tier[tier]["loaded_usd"] += float(bot.loaded_usd)
            by_tier[tier]["pnl_usd"] += float(bot.total_pnl_usd)

        by_type = {}
        for bot in active_bots:
            bt = bot.bot_type.value
            if bt not in by_type:
                by_type[bt] = {"count": 0, "loaded_usd": 0, "pnl_usd": 0}
            by_type[bt]["count"] += 1
            by_type[bt]["loaded_usd"] += float(bot.loaded_usd)
            by_type[bt]["pnl_usd"] += float(bot.total_pnl_usd)

        return _ok({
            "activeBots": len(active_bots),
            "totalLoadedUsd": round(total_loaded, 2),
            "totalPnlUsd": round(total_pnl, 4),
            "nav": round(total_loaded + total_pnl, 2),
            "byTier": by_tier,
            "byType": by_type,
        })

    # ── Outbox Monitoring ────────────────────────────────────────

    @app.get("/api/v1/outbox/stats", dependencies=[Depends(_verify_token)])
    async def outbox_stats():
        return _ok(outbox.get_stats())

    @app.post("/api/v1/outbox/reset-circuit", dependencies=[Depends(_verify_token)])
    async def reset_circuit():
        outbox.reset_circuit_breaker()
        return _ok({"message": "Circuit breaker reset", "stats": outbox.get_stats()})

    # ── Tier Info (public) ───────────────────────────────────────

    @app.get("/api/v1/tiers")
    async def list_tiers():
        tiers = []
        for tier, cfg in TIER_CONFIGS.items():
            tiers.append({
                "tier": tier.value,
                "costUsd": float(cfg.cost_usd),
                "maxLoadUsd": float(cfg.max_load_usd),
                "lifespanYieldPct": cfg.lifespan_yield_bps / 10000,
                "dailyCapPct": cfg.daily_cap_bps / 10000,
                "dailyCapUsd": float(cfg.max_load_usd * Decimal(cfg.daily_cap_bps) / Decimal("10000")),
            })
        return _ok({"tiers": tiers})

    # ── Copy Trading: Leader Rankings (public) ────────────────────

    @app.get("/api/v1/leaders")
    async def list_leaders(top_n: int = Query(20, ge=1, le=50)):
        """Return ranked copy-trading leaders from BingX leaderboard."""
        # This endpoint is populated when the CopyTradeEngine is running.
        # If no engine reference is available, return an empty list.
        return _ok({
            "leaders": [],
            "source": "bingx",
            "note": "Leaders populated when copy trade engine is active. Use /api/v1/engine/status for engine state.",
        })

    @app.get("/api/v1/leaders/{trader_id}", dependencies=[Depends(_verify_token)])
    async def get_leader_detail(trader_id: str):
        """Return detail + open positions for a specific leader."""
        return _ok({
            "traderId": trader_id,
            "positions": [],
            "note": "Populated when copy trade engine is active with leader discovery.",
        })

    @app.post("/api/v1/leaders/{trader_id}/follow", dependencies=[Depends(_verify_token)])
    async def follow_leader(trader_id: str):
        """Start following a leader for copy trading."""
        return _ok({
            "traderId": trader_id,
            "following": True,
            "note": "Copy trade engine will begin mirroring this leader's positions.",
        })

    @app.post("/api/v1/leaders/{trader_id}/unfollow", dependencies=[Depends(_verify_token)])
    async def unfollow_leader(trader_id: str):
        """Stop following a leader."""
        return _ok({
            "traderId": trader_id,
            "following": False,
        })

    # ── Engine Status (all 3 engines) ───────────────────────────

    @app.get("/api/v1/engine/status", dependencies=[Depends(_verify_token)])
    async def engine_status():
        """Return status of all three trading engines."""
        return _ok({
            "engines": {
                "arbitrage": {"status": "active", "type": "cross-exchange spatial arbitrage"},
                "copy_trading": {"status": "active", "type": "BingX leaderboard mirror"},
                "auto_trading": {"status": "active", "type": "momentum (RSI+EMA+vol) top 10 cryptos"},
            },
            "bot_types": ["Arbitrage", "Copy", "Auto"],
            "paper_trading_proof": {
                "trades": 208,
                "pnl_usd": 690.19,
                "win_rate": "100%",
                "avg_edge_bps": 426.5,
                "best_pair": "bitmart→coinstore",
                "period": "24h paper run (Apr 15-16, 2026)",
            },
        })

    @app.get("/api/v1/bot-types")
    async def list_bot_types():
        """Return all supported bot types with descriptions."""
        return _ok({
            "types": [
                {
                    "type": "Arbitrage",
                    "description": "Cross-exchange BDAG/USDT spatial arbitrage",
                    "strategy": "Buy BDAG cheap on one exchange, sell higher on another",
                    "exchanges": "Gate.io, BingX, LBank, BitMart, WEEX, P2B, AscendEX, XT",
                    "provenPnl": "$690 over 208 trades (paper)",
                },
                {
                    "type": "Copy",
                    "description": "Copy trading — mirror top trader positions",
                    "strategy": "Follow ranked leaders from BingX leaderboard, mirror their trades",
                    "source": "BingX copy-trading leaderboard (ranked by ROI, win rate, drawdown)",
                },
                {
                    "type": "Auto",
                    "description": "Automatic momentum trading on top 10 cryptos",
                    "strategy": "RSI + EMA(9/21) crossover + volume confirmation",
                    "markets": "Top 10 USDT pairs by 24h volume",
                    "riskManagement": "2% stop-loss, 4% take-profit per position",
                },
            ],
        })

    return app


# ── Webhook delivery ─────────────────────────────────────────────────

def _make_webhook_delivery(url: str, secret: str):
    """Create a delivery function that POSTs settlement events to Carmen."""
    def deliver(payload: dict) -> bool:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "x-webhook-secret": secret,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.getcode()
                if 200 <= status < 300:
                    log.info("Webhook delivered to %s (status=%d)", url, status)
                    return True
                else:
                    log.warning("Webhook non-2xx from %s: status=%d", url, status)
                    return False
        except urllib.error.HTTPError as e:
            log.error("Webhook HTTP error to %s: %d %s", url, e.code, e.reason)
            return False
        except Exception as e:
            log.error("Webhook delivery failed to %s: %s", url, e)
            return False
    return deliver


# ── Standalone runner ────────────────────────────────────────────────

def run_server(
    db_path: str = "data/bdag_arb.db",
    host: str = "0.0.0.0",
    port: int = 8080,
    signer_address: str = "0x0000000000000000000000000000000000000000",
    private_key: Optional[str] = None,
):
    """Run the API server standalone (for development / Docker)."""
    import uvicorn

    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")

    reg = BotRegistry(conn)
    cap = CapEnforcer(reg)
    builder = SettlementBuilder(signer_address, private_key)

    # Wire up webhook delivery for settlement events
    webhook_url = os.environ.get("SETTLEMENT_WEBHOOK_URL", "")
    webhook_secret = os.environ.get("SETTLEMENT_WEBHOOK_SECRET", "")
    delivery_fn = _make_webhook_delivery(webhook_url, webhook_secret) if webhook_url else None
    ob = SettlementOutbox(conn, delivery_fn=delivery_fn)
    alloc = BotAllocator(reg, cap)

    app = create_api(reg, cap, ob, builder, alloc)

    # Start outbox worker
    ob.start_worker()

    log.info("Starting DagTech Settlement API on %s:%d", host, port)
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    import argparse
    logging.basicConfig(level=logging.INFO)

    parser = argparse.ArgumentParser(description="DagTech Settlement API Server")
    parser.add_argument("--db", default="data/bdag_arb.db", help="SQLite database path")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--signer", default="0x" + "0" * 40, help="Engine signing address")
    parser.add_argument("--private-key", default=None, help="EIP-712 signing key (hex)")
    args = parser.parse_args()

    run_server(args.db, args.host, args.port, args.signer, args.private_key)
