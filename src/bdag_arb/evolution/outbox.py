"""Outbox — reliable delivery of settlement events to on-chain / Carmen's API.

Per DAG Evolution spec (Q2.3):
  - Settlement events queued in SQLite outbox
  - Exponential backoff: 1s → 5s → 30s
  - Worker retries every 5 minutes
  - Alert at 6 hours stale
  - Circuit break at 1000 pending events OR oldest > 2 hours

This module:
  1. Persists settlement events to an outbox table
  2. Runs a background worker that drains the outbox
  3. Delivers events via HTTP POST to Carmen's BotProfitDistributor endpoint
  4. Tracks delivery attempts, backoff, and circuit-breaker state
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from .settlement import SettlementEvent

log = logging.getLogger(__name__)

# Backoff schedule per spec: 1s, 5s, 30s, then 30s forever
BACKOFF_SCHEDULE = [1, 5, 30]
MAX_BACKOFF = 30

# Circuit breaker thresholds (spec Q2.3)
CIRCUIT_BREAK_MAX_PENDING = 1000
CIRCUIT_BREAK_MAX_AGE_SECS = 2 * 3600  # 2 hours
ALERT_STALE_SECS = 6 * 3600            # 6 hours

# Worker interval
WORKER_INTERVAL_SECS = 300  # 5 minutes


class OutboxStatus(str, Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"         # permanent failure after max retries
    CIRCUIT_BROKEN = "circuit_broken"


class CircuitState(str, Enum):
    CLOSED = "closed"         # normal operation
    OPEN = "open"             # circuit broken — stop delivering
    HALF_OPEN = "half_open"   # testing recovery


@dataclass
class OutboxEntry:
    """A single outbox row."""
    id: int
    event_id: str
    bot_id: str
    payload_json: str
    status: str
    attempts: int
    next_retry_at: float
    created_at: float
    last_attempt_at: Optional[float]
    delivered_at: Optional[float]
    error_message: Optional[str]


class SettlementOutbox:
    """SQLite-backed outbox with retry and circuit breaker."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        delivery_fn: Optional[Callable[[dict], bool]] = None,
        max_retries: int = 10,
    ):
        self._conn = conn
        self._delivery_fn = delivery_fn
        self._max_retries = max_retries
        self._circuit_state = CircuitState.CLOSED
        self._circuit_opened_at: Optional[float] = None
        self._lock = threading.Lock()
        self._worker_thread: Optional[threading.Thread] = None
        self._running = False
        self._init_schema()

    def _init_schema(self):
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS settlement_outbox (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id        TEXT NOT NULL UNIQUE,
                bot_id          TEXT NOT NULL,
                payload_json    TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                attempts        INTEGER NOT NULL DEFAULT 0,
                next_retry_at   REAL NOT NULL,
                created_at      REAL NOT NULL,
                last_attempt_at REAL,
                delivered_at    REAL,
                error_message   TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_outbox_status ON settlement_outbox(status, next_retry_at);
            CREATE INDEX IF NOT EXISTS ix_outbox_event ON settlement_outbox(event_id);
        """)

    # ── Enqueue ──────────────────────────────────────────────────────

    def enqueue(self, event: SettlementEvent) -> int:
        """Add a settlement event to the outbox. Idempotent on event_id."""
        now = time.time()
        payload = event.to_json()

        try:
            cursor = self._conn.execute(
                "INSERT INTO settlement_outbox"
                "(event_id, bot_id, payload_json, status, attempts, next_retry_at, created_at) "
                "VALUES(?, ?, ?, 'pending', 0, ?, ?)",
                (event.event_id, event.bot_id, payload, now, now),
            )
            self._conn.commit()
            outbox_id = cursor.lastrowid
            log.info("Outbox: enqueued event %s (outbox_id=%d)", event.event_id, outbox_id)
            return outbox_id
        except sqlite3.IntegrityError:
            # Duplicate event_id — idempotent no-op
            log.debug("Outbox: event %s already enqueued (idempotent)", event.event_id)
            row = self._conn.execute(
                "SELECT id FROM settlement_outbox WHERE event_id=?",
                (event.event_id,),
            ).fetchone()
            return row[0] if row else -1

    # ── Drain / Deliver ──────────────────────────────────────────────

    def drain(self) -> dict:
        """Process all pending events that are ready for retry.

        Returns a summary dict with counts.
        """
        if self._circuit_state == CircuitState.OPEN:
            if not self._should_half_open():
                log.warning("Outbox: circuit OPEN — skipping drain")
                return {"skipped": True, "reason": "circuit_open"}
            else:
                self._circuit_state = CircuitState.HALF_OPEN
                log.info("Outbox: circuit transitioning to HALF_OPEN")

        now = time.time()
        rows = self._conn.execute(
            "SELECT id, event_id, bot_id, payload_json, status, attempts, "
            "next_retry_at, created_at, last_attempt_at, delivered_at, error_message "
            "FROM settlement_outbox "
            "WHERE status='pending' AND next_retry_at <= ? "
            "ORDER BY created_at ASC LIMIT 50",
            (now,),
        ).fetchall()

        delivered = 0
        failed = 0
        retried = 0

        for row in rows:
            entry = OutboxEntry(*row)

            # Circuit breaker check
            if self._check_circuit_break():
                log.error("Outbox: CIRCUIT BREAK triggered during drain")
                break

            success = self._attempt_delivery(entry)
            if success:
                delivered += 1
                if self._circuit_state == CircuitState.HALF_OPEN:
                    self._circuit_state = CircuitState.CLOSED
                    log.info("Outbox: circuit recovered → CLOSED")
            else:
                if entry.attempts + 1 >= self._max_retries:
                    failed += 1
                else:
                    retried += 1

        # Check for stale alerts
        self._check_stale_alerts()

        return {
            "processed": len(rows),
            "delivered": delivered,
            "failed": failed,
            "retried": retried,
            "circuit_state": self._circuit_state.value,
        }

    def _attempt_delivery(self, entry: OutboxEntry) -> bool:
        """Attempt to deliver a single event. Returns True on success."""
        now = time.time()
        attempt_num = entry.attempts + 1

        try:
            payload = json.loads(entry.payload_json)

            if self._delivery_fn is None:
                # No delivery function configured — log and mark delivered (dev mode)
                log.warning("Outbox: no delivery_fn — auto-delivering event %s", entry.event_id)
                success = True
            else:
                success = self._delivery_fn(payload)

            if success:
                self._conn.execute(
                    "UPDATE settlement_outbox SET status='delivered', "
                    "attempts=?, last_attempt_at=?, delivered_at=?, error_message=NULL "
                    "WHERE id=?",
                    (attempt_num, now, now, entry.id),
                )
                self._conn.commit()
                log.info("Outbox: delivered event %s on attempt %d", entry.event_id, attempt_num)
                return True
            else:
                raise RuntimeError("Delivery function returned False")

        except Exception as e:
            error_msg = str(e)[:500]
            next_retry = now + self._backoff_seconds(attempt_num)

            if attempt_num >= self._max_retries:
                self._conn.execute(
                    "UPDATE settlement_outbox SET status='failed', "
                    "attempts=?, last_attempt_at=?, error_message=? "
                    "WHERE id=?",
                    (attempt_num, now, error_msg, entry.id),
                )
                log.error("Outbox: event %s PERMANENTLY FAILED after %d attempts: %s",
                          entry.event_id, attempt_num, error_msg)
            else:
                self._conn.execute(
                    "UPDATE settlement_outbox SET "
                    "attempts=?, last_attempt_at=?, next_retry_at=?, error_message=? "
                    "WHERE id=?",
                    (attempt_num, now, next_retry, error_msg, entry.id),
                )
                log.warning("Outbox: event %s attempt %d failed, retry at +%.0fs: %s",
                            entry.event_id, attempt_num, next_retry - now, error_msg)

            self._conn.commit()
            return False

    def _backoff_seconds(self, attempt: int) -> float:
        """Exponential backoff per spec: 1s, 5s, 30s."""
        idx = min(attempt - 1, len(BACKOFF_SCHEDULE) - 1)
        return BACKOFF_SCHEDULE[idx]

    # ── Circuit Breaker ──────────────────────────────────────────────

    def _check_circuit_break(self) -> bool:
        """Check circuit breaker conditions. Opens circuit if triggered."""
        # Count pending events
        row = self._conn.execute(
            "SELECT COUNT(*), MIN(created_at) FROM settlement_outbox WHERE status='pending'"
        ).fetchone()
        pending_count = row[0] or 0
        oldest_created = row[1]

        now = time.time()

        if pending_count >= CIRCUIT_BREAK_MAX_PENDING:
            log.error("CIRCUIT BREAK: %d pending events (threshold %d)",
                      pending_count, CIRCUIT_BREAK_MAX_PENDING)
            self._open_circuit()
            return True

        if oldest_created and (now - oldest_created) >= CIRCUIT_BREAK_MAX_AGE_SECS:
            age_mins = (now - oldest_created) / 60
            log.error("CIRCUIT BREAK: oldest event %.0f min old (threshold %.0f min)",
                      age_mins, CIRCUIT_BREAK_MAX_AGE_SECS / 60)
            self._open_circuit()
            return True

        return False

    def _open_circuit(self):
        self._circuit_state = CircuitState.OPEN
        self._circuit_opened_at = time.time()
        # Mark all pending as circuit_broken
        self._conn.execute(
            "UPDATE settlement_outbox SET status='circuit_broken' WHERE status='pending'"
        )
        self._conn.commit()

    def _should_half_open(self) -> bool:
        """After 5 minutes in OPEN, try one delivery."""
        if self._circuit_opened_at is None:
            return True
        return (time.time() - self._circuit_opened_at) >= 300

    def _check_stale_alerts(self):
        """Log alert if any event is older than 6 hours and still pending."""
        row = self._conn.execute(
            "SELECT COUNT(*), MIN(created_at) FROM settlement_outbox WHERE status='pending'"
        ).fetchone()
        if row[0] and row[1]:
            age = time.time() - row[1]
            if age >= ALERT_STALE_SECS:
                log.critical("STALE ALERT: %d events pending, oldest %.1f hours old",
                             row[0], age / 3600)

    # ── Background Worker ────────────────────────────────────────────

    def start_worker(self):
        """Start the background drain worker (runs every 5 min)."""
        if self._running:
            return
        self._running = True
        self._worker_thread = threading.Thread(
            target=self._worker_loop, daemon=True, name="outbox-worker"
        )
        self._worker_thread.start()
        log.info("Outbox worker started (interval=%ds)", WORKER_INTERVAL_SECS)

    def stop_worker(self):
        """Signal the worker to stop."""
        self._running = False
        if self._worker_thread:
            self._worker_thread.join(timeout=10)
            log.info("Outbox worker stopped")

    def _worker_loop(self):
        while self._running:
            try:
                result = self.drain()
                if result.get("delivered", 0) > 0 or result.get("failed", 0) > 0:
                    log.info("Outbox worker drain: %s", result)
            except Exception as e:
                log.error("Outbox worker error: %s", e)
            # Sleep in 1s increments so we can stop quickly
            for _ in range(WORKER_INTERVAL_SECS):
                if not self._running:
                    return
                time.sleep(1)

    # ── Status / Queries ─────────────────────────────────────────────

    def get_stats(self) -> dict:
        """Get outbox statistics."""
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM settlement_outbox GROUP BY status"
        ).fetchall()
        stats = {r[0]: r[1] for r in rows}

        oldest_row = self._conn.execute(
            "SELECT MIN(created_at) FROM settlement_outbox WHERE status='pending'"
        ).fetchone()
        oldest_age = None
        if oldest_row[0]:
            oldest_age = time.time() - oldest_row[0]

        return {
            "counts": stats,
            "total": sum(stats.values()),
            "circuit_state": self._circuit_state.value,
            "oldest_pending_age_secs": oldest_age,
        }

    def get_pending_events(self, limit: int = 50) -> list[dict]:
        """Get pending events for monitoring."""
        rows = self._conn.execute(
            "SELECT event_id, bot_id, status, attempts, created_at, "
            "last_attempt_at, error_message "
            "FROM settlement_outbox WHERE status='pending' "
            "ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "event_id": r[0],
                "bot_id": r[1],
                "status": r[2],
                "attempts": r[3],
                "created_at": r[4],
                "last_attempt_at": r[5],
                "error_message": r[6],
            }
            for r in rows
        ]

    def reset_circuit_breaker(self):
        """Manual circuit breaker reset — re-queues circuit_broken events."""
        with self._lock:
            now = time.time()
            self._conn.execute(
                "UPDATE settlement_outbox SET status='pending', next_retry_at=? "
                "WHERE status='circuit_broken'",
                (now,),
            )
            self._conn.commit()
            self._circuit_state = CircuitState.CLOSED
            self._circuit_opened_at = None
            log.info("Outbox: circuit breaker manually reset")
