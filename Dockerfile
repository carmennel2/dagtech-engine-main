FROM python:3.11-slim

LABEL maintainer="DagTech <dawie.s.nel@gmail.com>" \
      description="DagTech Trading Engine v2: 3-engine crypto trading system (Arb + Copy + Auto) + Settlement API"

WORKDIR /app

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl procps && \
    rm -rf /var/lib/apt/lists/*

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code
COPY src/ src/
COPY config/ config/
COPY db/ db/
COPY runtime/ runtime/
COPY scripts/ scripts/

# Data dirs (mounted as volumes in production)
RUN mkdir -p /app/data /app/logs

# Environment defaults (override in .env or docker-compose)
ENV ENABLED=true \
    DRY_RUN=true \
    DATABASE_URL=sqlite:///app/data/bdag_arb.db \
    LOG_DIR=/app/logs \
    LOG_LEVEL=INFO \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    DAGTECH_API_TOKEN=change-me-in-production \
    DAGTECH_SIGNER_ADDRESS=0x8022a323a43C11cC587EB1b59926077c858c9d8a \
    DAGTECH_DB_PATH=/app/data/bdag_arb.db \
    DAGTECH_HOST=0.0.0.0 \
    DAGTECH_PORT=8080 \
    SCAN_INTERVAL=2.0 \
    ORDER_TIMEOUT=10.0 \
    MAX_CONCURRENT_TRADES=2 \
    MIN_SPREAD_PCT=0.15 \
    MAX_SINGLE_TRADE=2000 \
    MAX_EXPOSURE=25000 \
    DAILY_LOSS_LIMIT=500 \
    VAULT_ADDRESS=0xe3ea19cC83138B15448E5074AdA5da98A5622dFa \
    BLOCKDAG_RPC_URL=https://rpc.awakening.bdagscan.com/ \
    BLOCKDAG_CHAIN_ID=1043 \
    EPOCH_INTERVAL=43200 \
    COPY_ENGINE_ENABLED=true \
    COPY_SCAN_INTERVAL=5.0 \
    COPY_MAX_POSITION_USD=500 \
    COPY_MAX_LEADERS=5 \
    AUTO_ENGINE_ENABLED=true \
    AUTO_SCAN_INTERVAL=30.0 \
    AUTO_MAX_POSITIONS=5 \
    AUTO_POSITION_SIZE_USD=100 \
    AUTO_STOP_LOSS_PCT=2.0 \
    AUTO_TAKE_PROFIT_PCT=4.0

EXPOSE 8080

# Health check targets the Settlement API
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -sf http://localhost:8080/api/v1/health || exit 1

# Default: run supervisor (engine + API are started together)
CMD ["python", "-u", "runtime/supervisor.py"]
