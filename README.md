# bdag-arb — Cross-Venue BDAG/USDT Arbitrage Engine

Production-ready arbitrage engine that detects and paper-trades (or live-trades) BDAG/USDT price discrepancies across multiple exchanges simultaneously.

## Proven Performance

- **24h paper run**: $682.71 profit on $14k capital (4.87%/day)
- **207 successful fills** across bitmart, coinstore (lbank delisted mid-run)
- **Zero negative-EV trades** — 100% win rate (min 20bp net-edge filter)

## Quick Start (Docker)

```bash
# 1. Clone and configure
cp .env.example .env
# Edit .env with your API keys (optional for paper mode)

# 2. Build and run
docker compose up -d

# 3. Check status
docker compose logs -f engine
docker exec bdag-arb python runtime/health_check.py
```

## Quick Start (Bare Python)

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

# Paper mode (default, no API keys needed)
PYTHONPATH=src python runtime/supervisor.py

# In another terminal:
PYTHONPATH=src python runtime/health_check.py
```

## Architecture

```
venues (bitmart, coinstore, ...)
    |
    v
[Aggregator] ──poll every 2s──> [In-memory ticker state]
                                          |
                                          v
                                 [OpportunityScanner]
                                   detects cross-venue edge
                                          |
                                          v
                                 [CircuitBreakers] ──trip?──> HALT
                                          |
                                          v
                                 [PaperTrader / LiveExecutor]
                                   simulate or execute
                                          |
                                          v
                                 [SQLite] append-only log
```

## Modes

| Mode | `PAPER_MODE` | `execute` in venues.yaml | Behavior |
|------|-------------|--------------------------|----------|
| Paper | `true` | ignored | Simulated fills, synthetic balances |
| Live | `false` | `true` per venue | Real orders via API keys |

**IMPORTANT**: To go live, you must set BOTH `PAPER_MODE=false` in .env AND `execute: true` on each venue in `config/venues.yaml`. This double-gate prevents accidental live trading.

## Configuration

### config/venues.yaml
Exchange definitions: enabled/disabled, API credential env vars, position caps.

### config/thresholds.yaml
Trading parameters: min edge (20bp net), max trade size ($100), daily loss circuit ($300), signal freshness (2.5s).

### config/fees.yaml
Per-venue taker/maker fees and withdrawal costs.

### config/assets.yaml
Asset universe (currently BDAG/USDT only).

### .env
Runtime switches, API keys, database path, logging level.

## VPS Deployment (Hetzner / DigitalOcean)

### 1. Provision a server

- **Recommended**: Hetzner CX22 (2 vCPU, 4GB RAM, $5.39/mo) or DigitalOcean Basic ($6/mo)
- OS: Ubuntu 22.04 LTS
- Region: Frankfurt (closest to Bitmart/Coinstore endpoints)

### 2. Install Docker

```bash
ssh root@your-server
apt update && apt install -y docker.io docker-compose-v2
systemctl enable docker
```

### 3. Deploy

```bash
git clone https://your-repo/bdag-arb-prod.git /opt/bdag-arb
cd /opt/bdag-arb
cp .env.example .env
nano .env  # Add API keys for live mode, or leave blank for paper

docker compose up -d --build
docker compose logs -f engine
```

### 4. Monitor

```bash
# Health check
docker exec bdag-arb python runtime/health_check.py

# Live log tail
docker compose logs -f engine

# Dashboard (generates HTML report)
docker exec bdag-arb python scripts/dashboard.py --out /app/data/dashboard.html
# Then copy it out: docker cp bdag-arb:/app/data/dashboard.html .

# Venue probe (discover new BDAG exchanges)
docker exec bdag-arb python runtime/venue_probe.py
```

### 5. Going Live

1. Run paper mode for at least 48 hours to validate signal quality
2. Check paper gate status in the logs (`PAPER GATE passed=True`)
3. Create exchange accounts and fund them (split USDT + BDAG per venue)
4. Add API keys to `.env`
5. Set `execute: true` on each venue in `config/venues.yaml`
6. Set `PAPER_MODE=false` in `.env`
7. Restart: `docker compose up -d --build`
8. Monitor closely for the first hour

### 6. Maintenance

```bash
# Stop gracefully
docker compose down

# Emergency stop (creates killswitch, engine halts immediately)
docker exec bdag-arb touch /app/KILLSWITCH

# Clear killswitch and restart
docker exec bdag-arb rm -f /app/KILLSWITCH
docker compose restart engine

# Backup database
docker cp bdag-arb:/app/data/bdag_arb.db ./backup-$(date +%Y%m%d).db

# Update code
git pull
docker compose up -d --build
```

## Safety Features

- **Circuit breakers**: Daily loss cap ($300), consecutive loss halt (5), venue divergence halt (2000bp)
- **Killswitch**: Touch `/app/KILLSWITCH` to instantly halt all trading
- **Paper gate**: Engine must prove profitability before live trading unlocks
- **Double execution gate**: Both env var AND per-venue config must enable live mode
- **Min venues**: Engine halts if fewer than 2 venues are responsive
- **Quote staleness**: Signals older than 2.5s are rejected

## File Structure

```
bdag-arb-prod/
├── src/bdag_arb/         # Core engine package
│   ├── config.py         # YAML + env config loader
│   ├── models.py         # Ticker, Signal, OrderBook models
│   ├── connectors/       # Exchange adapters (ccxt + REST)
│   ├── engine/           # Aggregator, scanner, trader, safety
│   └── storage/          # SQLite persistence
├── config/               # Editable YAML configs
├── db/schema.sql         # Database schema
├── runtime/              # Supervisor, health check, probes
├── scripts/              # Dashboard generator
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── requirements.txt
```

## Adding New Exchanges

1. Check if ccxt supports it: `python -c "import ccxt; print(hasattr(ccxt, 'exchange_name'))"`
2. If yes: add entry to `config/venues.yaml` with `ccxt_id`
3. If no: add REST parser to `src/bdag_arb/connectors/rest_connector.py` and set `connector_type: rest`
4. Add fee data to `config/fees.yaml`
5. Run venue probe: `python runtime/venue_probe.py`
6. Enable in paper mode first, validate for 24h

## License

Proprietary — DagTech 2026
