-- bdag-arb SQLite schema
-- Designed for append-only writes + indexed time-range reads.
-- Migrate to Postgres by s/INTEGER PRIMARY KEY AUTOINCREMENT/SERIAL/.

PRAGMA journal_mode = WAL;
PRAGMA synchronous  = NORMAL;

-- Every quote ever received from any venue.
-- Large table — prune older than 7 days via scripts/prune_ticks.py.
CREATE TABLE IF NOT EXISTS ticks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    venue         TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    ts_venue_ms   INTEGER NOT NULL,
    ts_received_ms INTEGER NOT NULL,
    bid           REAL NOT NULL,
    ask           REAL NOT NULL,
    bid_size      REAL,
    ask_size      REAL,
    spread_bps    REAL
);
CREATE INDEX IF NOT EXISTS ix_ticks_venue_time ON ticks(venue, ts_received_ms);
CREATE INDEX IF NOT EXISTS ix_ticks_symbol_time ON ticks(symbol, ts_received_ms);

-- Every arbitrage signal the engine emitted (accepted or rejected).
CREATE TABLE IF NOT EXISTS signals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id       TEXT UNIQUE NOT NULL,
    ts_ms           INTEGER NOT NULL,
    symbol          TEXT NOT NULL,
    buy_venue       TEXT NOT NULL,
    sell_venue      TEXT NOT NULL,
    buy_price       REAL NOT NULL,
    sell_price      REAL NOT NULL,
    size_usd        REAL NOT NULL,
    gross_edge_bps  REAL NOT NULL,
    fees_bps        REAL NOT NULL,
    slippage_bps    REAL NOT NULL,
    net_edge_bps    REAL NOT NULL,
    expected_pnl_usd REAL NOT NULL,
    accepted        INTEGER NOT NULL DEFAULT 0,
    rejected_reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_signals_time ON signals(ts_ms);

-- Paper trades (Phase 4). Mirror of signals that were "executed" simulated.
CREATE TABLE IF NOT EXISTS paper_trades (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id       TEXT NOT NULL,
    ts_ms           INTEGER NOT NULL,
    symbol          TEXT NOT NULL,
    buy_venue       TEXT NOT NULL,
    sell_venue      TEXT NOT NULL,
    buy_price       REAL NOT NULL,
    sell_price      REAL NOT NULL,
    size_usd        REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL,
    realized_edge_bps REAL NOT NULL,
    notes           TEXT
);
CREATE INDEX IF NOT EXISTS ix_paper_trades_time ON paper_trades(ts_ms);

-- Live trades (Phase 5). Populated only when ENABLED=true and paper-gate passed.
CREATE TABLE IF NOT EXISTS live_trades (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id       TEXT NOT NULL,
    ts_ms           INTEGER NOT NULL,
    symbol          TEXT NOT NULL,
    buy_venue       TEXT NOT NULL,
    sell_venue      TEXT NOT NULL,
    buy_order_id    TEXT,
    sell_order_id   TEXT,
    buy_price       REAL NOT NULL,
    sell_price      REAL NOT NULL,
    size_usd        REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL,
    realized_edge_bps REAL NOT NULL,
    buy_fill_status TEXT,
    sell_fill_status TEXT,
    notes           TEXT
);
CREATE INDEX IF NOT EXISTS ix_live_trades_time ON live_trades(ts_ms);

-- Safety events (circuit breakers, halts, killswitch activations)
CREATE TABLE IF NOT EXISTS safety_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms        INTEGER NOT NULL,
    event_type   TEXT NOT NULL,
    details      TEXT
);
