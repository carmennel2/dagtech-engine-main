# Carmen Integration Guide — DagTech Settlement API

> **Last updated:** 2026-04-22
> **Engine version:** 1.0.0
> **Base URL:** `http://13.220.31.241:8080`

---

## Overview

The DagTech Settlement API is the integration surface between the trading engine
(arbitrage + copy bots) and the DAG Evolution smart contracts. Carmen's platform
calls this API to:

1. Register bots when users purchase via `BotSale` contract
2. Query bot status, cap usage, and portfolio NAV
3. Fetch settlement events for on-chain posting via `BotProfitDistributor`
4. Monitor outbox health and trigger manual settlements

---

## Authentication

All endpoints (except `/api/v1/health` and `/api/v1/tiers`) require a Bearer token:

```
Authorization: Bearer <DAGTECH_API_TOKEN>
```

The token is a shared secret set in the engine's `.env` file. Carmen's backend
stores this as an environment variable and includes it in every request.

---

## Response Envelope

Every response follows this structure:

```json
{
  "ok": true,
  "data": { ... },
  "error": null
}
```

On error:
```json
{
  "ok": false,
  "data": null,
  "error": "Human-readable error message"
}
```

HTTP status codes: 200 (success), 400 (bad request), 401/403 (auth), 404 (not found), 500 (server error).

---

## Endpoints

### 1. Health Check

```
GET /api/v1/health
```

No auth required. Returns engine status, active bot count, and outbox stats.

**Response:**
```json
{
  "ok": true,
  "data": {
    "status": "healthy",
    "timestamp": 1745337600,
    "active_bots": 42,
    "outbox": {
      "counts": { "pending": 0, "delivered": 158 },
      "total": 158,
      "circuit_state": "closed",
      "oldest_pending_age_secs": null
    }
  }
}
```

---

### 2. List Bot Tiers (Public)

```
GET /api/v1/tiers
```

Returns all available bot tiers with pricing and yield parameters.

**Response:**
```json
{
  "ok": true,
  "data": {
    "tiers": [
      {
        "tier": "Core",
        "costUsd": 101.0,
        "maxLoadUsd": 202.0,
        "lifespanYieldPct": 365.0,
        "dailyCapPct": 1.0,
        "dailyCapUsd": 2.02
      }
    ]
  }
}
```

---

### 3. Register Bot

```
POST /api/v1/bots
Content-Type: application/json
Authorization: Bearer <token>
```

**Call this when:** `BotSale` contract emits a purchase event.

**Request body:**
```json
{
  "owner_wallet": "0xabc123...",
  "bot_type": "Arbitrage",
  "bot_tier": "Core",
  "bot_id": "0x<optional-specify-or-auto-generated>",
  "loaded_usd": 202.0
}
```

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `owner_wallet` | string | Yes | User's wallet address (0x...) |
| `bot_type` | string | Yes | `"Arbitrage"` or `"Copy"` |
| `bot_tier` | string | Yes | `"Core"`, `"Kernel"`, `"Engine"`, `"Mainframe"` |
| `bot_id` | string | No | If omitted, engine generates a UUID-based ID |
| `loaded_usd` | number | No | Deposit amount (capped at tier's max_load) |

**Response:**
```json
{
  "ok": true,
  "data": {
    "botId": "0xabc123...",
    "ownerWallet": "0xabc123...",
    "botType": "Arbitrage",
    "botTier": "Core",
    "status": "active",
    "maxLoadUsd": 202.0,
    "dailyCapUsd": 2.02,
    "lifespanCapBps": 3650000,
    "message": "Bot registered. Lifespan yield cap: 365%"
  }
}
```

---

### 4. Get Bot Status

```
GET /api/v1/bots/{botId}
Authorization: Bearer <token>
```

Returns full status including daily cap usage and lifespan tracking.

**Response:**
```json
{
  "ok": true,
  "data": {
    "botId": "0xabc123...",
    "ownerWallet": "0xdef456...",
    "botType": "Arbitrage",
    "botTier": "Core",
    "status": "active",
    "loadedUsd": 202.0,
    "maxLoadUsd": 202.0,
    "dailyCapUsd": 2.02,
    "cumulativeYieldBps": 150000,
    "lifespanCapBps": 3650000,
    "lifespanPct": 4.11,
    "lifespanRemainingBps": 3500000,
    "totalPnlUsd": 30.30,
    "totalTrades": 45,
    "dailyUsage": {
      "bot_id": "0xabc123...",
      "date": "2026-04-22",
      "earned_today_usd": 1.85
    },
    "isRetired": false
  }
}
```

---

### 5. List Bots

```
GET /api/v1/bots?bot_type=Arbitrage&status=active
Authorization: Bearer <token>
```

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `bot_type` | string | all | Filter: `"Arbitrage"` or `"Copy"` |
| `status` | string | active | Filter: `"active"`, `"retired"`, `"suspended"`, `"pending"` |

---

### 6. List Settlement Events

```
GET /api/v1/settlement/events?bot_id=0xabc&limit=50&offset=0
Authorization: Bearer <token>
```

Returns settlement events from the outbox, newest first.

**Response (single event in array):**
```json
{
  "eventId": "0x...",
  "botId": "0xabc123...",
  "ownerWallet": "0xdef456...",
  "botType": "Arbitrage",
  "botTier": "Core",
  "periodStart": 1745294400,
  "periodEnd": 1745337600,
  "grossRevenueUsdtE6": 3500000,
  "cappedRevenueUsdtE6": 2020000,
  "surplusAboveCapUsdtE6": 1480000,
  "lifespanYieldEarnedBps": 150000,
  "lifespanYieldCapBps": 3650000,
  "tradesCount": 12,
  "tradesMerkleRoot": "0x...",
  "signerAddress": "0x...",
  "signature": "0x...",
  "_deliveryStatus": "delivered",
  "_deliveredAt": 1745337605.123
}
```

**Carmen's contract mapping:**
- `eventId` → `BotProfitDistributor.postSettlement(bytes32 eventId, ...)`
- `cappedRevenueUsdtE6` → goes to user's claimable balance
- `surplusAboveCapUsdtE6` → goes to company wallet via `CommissionSplitter`
- `tradesMerkleRoot` → stored on-chain for audit trail
- `signature` → verified against `signerAddress` on-chain

---

### 7. Get Single Settlement Event

```
GET /api/v1/settlement/events/{eventId}
Authorization: Bearer <token>
```

Same fields as above, plus `_attempts` and `_lastError` for debugging.

---

### 8. Trigger Settlement (Admin)

```
POST /api/v1/settlement/trigger
Authorization: Bearer <token>
Content-Type: application/json
```

**Request:**
```json
{
  "bot_type": "Arbitrage",
  "force": false
}
```

Forces a settlement cycle outside the normal 12h schedule. Set `force: true`
to create events even for bots with zero trades in the period.

---

### 9. Portfolio NAV

```
GET /api/v1/portfolio/nav
Authorization: Bearer <token>
```

**Response:**
```json
{
  "ok": true,
  "data": {
    "activeBots": 42,
    "totalLoadedUsd": 25000.00,
    "totalPnlUsd": 1250.50,
    "nav": 26250.50,
    "byTier": {
      "Core": { "count": 30, "loaded_usd": 6060.0, "pnl_usd": 450.0 },
      "Kernel": { "count": 10, "loaded_usd": 10100.0, "pnl_usd": 600.0 }
    },
    "byType": {
      "Arbitrage": { "count": 25, "loaded_usd": 15000.0, "pnl_usd": 900.0 },
      "Copy": { "count": 17, "loaded_usd": 10000.0, "pnl_usd": 350.0 }
    }
  }
}
```

---

### 10. Outbox Stats (Monitoring)

```
GET /api/v1/outbox/stats
Authorization: Bearer <token>
```

```
POST /api/v1/outbox/reset-circuit
Authorization: Bearer <token>
```

---

## Integration Flow

### Bot Purchase → Registration

```
User buys bot on-chain
  → BotSale contract emits event
  → Carmen's backend listens for event
  → Carmen calls POST /api/v1/bots with wallet, type, tier
  → Engine registers bot, begins attributing trades
```

### Settlement Cycle (Every 12 Hours)

```
Engine runs 12h settlement cycle
  → Aggregates per-bot trades since last settlement
  → Applies 1% daily cap per bot
  → Builds Merkle tree of trade hashes
  → Signs with EIP-712
  → Queues in outbox

Carmen polls GET /api/v1/settlement/events
  → For each new "delivered" event:
    → Calls BotProfitDistributor.postSettlement(event)
    → Updates user's claimable balance on-chain
    → User calls claim() to withdraw (pays own gas)
```

### eventId Construction

```
eventId = keccak256(botId, tradeCount, periodEnd, venuePair, nonce)
```

Events are idempotent — posting the same `eventId` twice on-chain is a no-op.

---

## Contract ↔ API Field Mapping

| API Field | Solidity Type | Contract Param |
|-----------|--------------|----------------|
| `eventId` | `bytes32` | `_eventId` |
| `botId` | `bytes32` | `_botId` |
| `ownerWallet` | `address` | `_owner` |
| `periodEnd` | `uint256` | `_periodEnd` |
| `cappedRevenueUsdtE6` | `uint256` | `_cappedRevenue` |
| `surplusAboveCapUsdtE6` | `uint256` | `_surplus` |
| `lifespanYieldEarnedBps` | `uint256` | `_lifespanYield` |
| `tradesMerkleRoot` | `bytes32` | `_merkleRoot` |
| `signature` | `bytes` | `_signature` |

**USDT amounts** are in 6-decimal integer format (e.g., `$2.02` = `2020000`).
**Yield** is in basis points (e.g., `1%` = `10000` bps, `365%` = `3650000` bps).

---

## Deployment

The engine runs as two Docker containers on AWS (ECS Fargate or EC2):

1. **arb-engine** — trades + paper trading (no exposed ports)
2. **settlement-api** — REST API on port 8080

Both share the SQLite database via EFS volume mount.

**Carmen's backend connects to:**
```
https://<ALB-DNS>:8080/api/v1/...
```

The ALB should be configured with:
- HTTPS termination (ACM certificate)
- Target group → port 8080 on the settlement-api container
- Security group: allow Carmen's backend IP range only

---

## Quick-Start (Local Development)

```bash
cd engine-prod/
cp .env.example .env
# Edit .env with your API token

docker compose up --build

# Test health
curl http://localhost:8080/api/v1/health

# Register a test bot
curl -X POST http://localhost:8080/api/v1/bots \
  -H "Authorization: Bearer change-me-in-production" \
  -H "Content-Type: application/json" \
  -d '{"owner_wallet":"0xtest","bot_type":"Arbitrage","bot_tier":"Core","loaded_usd":202}'

# Check bot status
curl http://localhost:8080/api/v1/bots/0x<bot-id> \
  -H "Authorization: Bearer change-me-in-production"

# Trigger settlement
curl -X POST http://localhost:8080/api/v1/settlement/trigger \
  -H "Authorization: Bearer change-me-in-production" \
  -H "Content-Type: application/json" \
  -d '{"force":true}'
```
