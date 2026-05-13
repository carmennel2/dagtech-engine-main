"""Thin SQLite wrapper — append-only writes, indexed time-range reads.

Using the stdlib sqlite3 module for zero dependencies. The schema file lives
at db/schema.sql and is executed at init time if tables don't exist.
"""
from __future__ import annotations
import logging
import os
import sqlite3
from pathlib import Path
from typing import Iterable

from ..models import Ticker, Signal

log = logging.getLogger(__name__)


class SqliteStore:
    def __init__(self, database_url: str):
        # Accept both "sqlite:///path" and a bare path
        if database_url.startswith("sqlite:///"):
            self.path = database_url.replace("sqlite:///", "", 1)
        else:
            self.path = database_url
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,  # autocommit; we batch manually if needed
        )
        # Journal mode is overridable via BDAG_JOURNAL_MODE. Use DELETE when the
        # DB lives on a cross-mount filesystem where SQLite cannot mmap the WAL
        # SHM file (e.g. a 9p/WSL bind mount from inside a sandbox). WAL is the
        # default and preferred when the path is on a native filesystem.
        jmode = os.environ.get("BDAG_JOURNAL_MODE", "WAL").upper()
        self._conn.execute(f"PRAGMA journal_mode={jmode}")
        self._conn.execute("PRAGMA synchronous=NORMAL")

    def init_schema(self, schema_path: str | Path = "db/schema.sql") -> None:
        p = Path(schema_path)
        if not p.exists():
            log.warning("Schema file %s not found; skipping init", p)
            return
        sql = p.read_text()
        self._conn.executescript(sql)
        # schema.sql hardcodes `PRAGMA journal_mode = WAL`; re-apply override.
        jmode = os.environ.get("BDAG_JOURNAL_MODE", "WAL").upper()
        self._conn.execute(f"PRAGMA journal_mode={jmode}")
        log.info("Schema initialized from %s (journal_mode=%s)", p, jmode)

    # ---------- writes ----------

    def record_ticker(self, t: Ticker) -> None:
        try:
            self._conn.execute(
                "INSERT INTO ticks(venue, symbol, ts_venue_ms, ts_received_ms, "
                " bid, ask, bid_size, ask_size, spread_bps) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    t.venue, t.symbol, t.timestamp_ms, t.received_ms,
                    float(t.bid), float(t.ask),
                    float(t.bid_size), float(t.ask_size),
                    float(t.spread_bps),
                ),
            )
        except Exception as e:
            log.error("record_ticker failed for %s: %s", t.venue, e)

    def record_signal(self, s: Signal) -> None:
        try:
            self._conn.execute(
                "INSERT OR IGNORE INTO signals(signal_id, ts_ms, symbol, "
                " buy_venue, sell_venue, buy_price, sell_price, size_usd, "
                " gross_edge_bps, fees_bps, slippage_bps, net_edge_bps, "
                " expected_pnl_usd, accepted, rejected_reason) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    s.id, s.timestamp_ms, s.symbol, s.buy_venue, s.sell_venue,
                    float(s.buy_price), float(s.sell_price), float(s.size_usd),
                    float(s.gross_edge_bps), float(s.fees_bps),
                    float(s.slippage_bps), float(s.net_edge_bps),
                    float(s.expected_pnl_usd),
                    1 if s.actionable else 0,
                    s.rejected_reason,
                ),
            )
        except Exception as e:
            log.error("record_signal failed for %s: %s", s.id, e)

    def record_paper_trade(self, fill) -> None:
        """Accepts a PaperFill; imported lazily to avoid engine<->storage cycle."""
        if getattr(fill, "rejected", False):
            return
        try:
            realized_edge_bps = 0.0
            if float(fill.buy_price) > 0:
                realized_edge_bps = (
                    (float(fill.sell_price) - float(fill.buy_price))
                    / float(fill.buy_price)
                ) * 10_000.0
            size_usd = float(fill.size_base) * float(fill.buy_price)
            self._conn.execute(
                "INSERT INTO paper_trades(signal_id, ts_ms, symbol, buy_venue, "
                " sell_venue, buy_price, sell_price, size_usd, realized_pnl_usd, "
                " realized_edge_bps, notes) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fill.signal_id, fill.timestamp_ms, fill.symbol,
                    fill.buy_venue, fill.sell_venue,
                    float(fill.buy_price), float(fill.sell_price),
                    size_usd,
                    float(fill.net_pnl_usd),
                    realized_edge_bps,
                    None,
                ),
            )
        except Exception as e:
            log.error("record_paper_trade failed: %s", e)

    def record_safety_event(self, event_type: str, details: str = "") -> None:
        import time
        try:
            self._conn.execute(
                "INSERT INTO safety_events(ts_ms, event_type, details) VALUES(?, ?, ?)",
                (int(time.time() * 1000), event_type, details),
            )
        except Exception as e:
            log.error("record_safety_event failed: %s", e)

    # ---------- reads ----------

    def recent_ticks(self, venue: str, seconds: int = 60) -> Iterable[tuple]:
        import time
        cutoff = int(time.time() * 1000) - seconds * 1000
        return self._conn.execute(
            "SELECT ts_received_ms, bid, ask, spread_bps FROM ticks "
            "WHERE venue=? AND ts_received_ms>=? ORDER BY ts_received_ms DESC",
            (venue, cutoff),
        ).fetchall()

    def ticker_count_by_venue(self, seconds: int = 3600) -> dict[str, int]:
        import time
        cutoff = int(time.time() * 1000) - seconds * 1000
        rows = self._conn.execute(
            "SELECT venue, COUNT(*) FROM ticks WHERE ts_received_ms>=? GROUP BY venue",
            (cutoff,),
        ).fetchall()
        return dict(rows)

    def close(self) -> None:
        self._conn.close()
