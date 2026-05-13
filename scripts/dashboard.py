"""Phase 3 monitoring dashboard — read-only snapshot of the paper-trading engine.

Reads data/bdag_arb.db in read-only mode (WAL-friendly, no lock contention
with the running engine) and writes a single self-contained HTML file with
embedded JSON + Chart.js from CDN.

Usage:
    python scripts/dashboard.py                         # one-shot
    python scripts/dashboard.py --watch 30              # regenerate every 30s
    python scripts/dashboard.py --db data/bdag_arb.db --out dashboard.html

Open dashboard.html in a browser. In --watch mode the page auto-refreshes
itself via a <meta http-equiv="refresh"> tag so you can leave the tab open.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


# ---------- paper-gate criteria (mirrors config/thresholds.yaml) ----------
GATE = {
    "min_hours_running": 48,
    "min_signals_accepted": 10,
    "max_pnl_loss_usd": 5,      # P&L must be > -5
    "max_execution_errors": 3,
}


def open_ro(db_path: str) -> tuple[sqlite3.Connection, str]:
    """Snapshot DB to a temp file via SQLite's online backup API.

    We can't always open the live DB directly — on some cross-mount filesystems
    sqlite's shared-memory file (DB-shm) can't be mmap'd from a sandbox process,
    which yields "disk I/O error". And raw file copy of an actively-written
    WAL-mode DB gives an inconsistent snapshot that reads as "malformed".

    The online backup API is the correct way: it reads logically from a live
    source (handling WAL itself) and writes a self-contained destination.
    Returns (conn, tempdir) so the caller can clean up.
    """
    src = Path(db_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"DB not found: {src}")
    tmpdir = tempfile.mkdtemp(prefix="bdag_dash_")
    dst = Path(tmpdir) / "snapshot.db"
    # Open source read-only and back up to destination. Using URI mode so
    # the source doesn't try to create SHM files in the source dir.
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dst))
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.close()
    finally:
        src_conn.close()
    conn = sqlite3.connect(str(dst), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn, tmpdir


def q_all(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def q_one(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def gather(conn: sqlite3.Connection) -> dict:
    now_ms = int(time.time() * 1000)
    day_ms = 24 * 3600 * 1000

    # ----- signals -----
    sig_totals = q_one(
        conn,
        "SELECT COUNT(*) AS total, "
        "       SUM(CASE WHEN accepted=1 THEN 1 ELSE 0 END) AS accepted, "
        "       MIN(ts_ms) AS first_ts, MAX(ts_ms) AS last_ts "
        "FROM signals",
    ) or {}

    recent_signals = q_all(
        conn,
        "SELECT signal_id, ts_ms, buy_venue, sell_venue, buy_price, sell_price, "
        "       size_usd, gross_edge_bps, fees_bps, slippage_bps, net_edge_bps, "
        "       expected_pnl_usd, accepted, rejected_reason "
        "FROM signals ORDER BY ts_ms DESC LIMIT 50",
    )

    # signal histogram by 10-minute bucket for last 6h
    since_6h = now_ms - 6 * 3600 * 1000
    hist = q_all(
        conn,
        "SELECT (ts_ms/600000)*600000 AS bucket_ms, "
        "       COUNT(*) AS n, "
        "       SUM(CASE WHEN accepted=1 THEN 1 ELSE 0 END) AS n_accepted, "
        "       AVG(net_edge_bps) AS avg_net_bps "
        "FROM signals WHERE ts_ms >= ? GROUP BY bucket_ms ORDER BY bucket_ms",
        (since_6h,),
    )

    # ----- paper trades -----
    trade_totals = q_one(
        conn,
        "SELECT COUNT(*) AS n, "
        "       COALESCE(SUM(realized_pnl_usd), 0) AS total_pnl, "
        "       COALESCE(AVG(realized_pnl_usd), 0) AS avg_pnl, "
        "       COALESCE(AVG(realized_edge_bps), 0) AS avg_edge_bps, "
        "       COALESCE(SUM(size_usd), 0) AS volume_usd "
        "FROM paper_trades",
    ) or {}

    pnl_curve = q_all(
        conn,
        "SELECT ts_ms, realized_pnl_usd FROM paper_trades ORDER BY ts_ms",
    )
    # cumulative
    cum = 0.0
    for r in pnl_curve:
        cum += r["realized_pnl_usd"] or 0.0
        r["cum_pnl"] = cum

    recent_trades = q_all(
        conn,
        "SELECT signal_id, ts_ms, buy_venue, sell_venue, buy_price, sell_price, "
        "       size_usd, realized_pnl_usd, realized_edge_bps "
        "FROM paper_trades ORDER BY ts_ms DESC LIMIT 30",
    )

    # ----- safety events -----
    safety_events = q_all(
        conn,
        "SELECT ts_ms, event_type, details FROM safety_events "
        "ORDER BY ts_ms DESC LIMIT 20",
    )
    exec_errors = q_one(
        conn,
        "SELECT COUNT(*) AS n FROM safety_events WHERE event_type='execution_error'",
    ) or {"n": 0}

    # ----- per-venue tick rate (last hour) -----
    since_1h = now_ms - 3600 * 1000
    venue_ticks = q_all(
        conn,
        "SELECT venue, COUNT(*) AS n, MAX(ts_received_ms) AS last_ms, "
        "       AVG(spread_bps) AS avg_spread_bps "
        "FROM ticks WHERE ts_received_ms >= ? GROUP BY venue ORDER BY venue",
        (since_1h,),
    )

    # ----- gate progress -----
    first_ts = sig_totals.get("first_ts") or now_ms
    hours_running = max(0.0, (now_ms - first_ts) / 3600_000.0)
    accepted_count = sig_totals.get("accepted") or 0
    total_pnl = float(trade_totals.get("total_pnl") or 0.0)
    errors = int(exec_errors.get("n") or 0)

    gate_status = {
        "hours_running": round(hours_running, 2),
        "hours_target": GATE["min_hours_running"],
        "hours_ok": hours_running >= GATE["min_hours_running"],

        "signals_accepted": accepted_count,
        "signals_target": GATE["min_signals_accepted"],
        "signals_ok": accepted_count >= GATE["min_signals_accepted"],

        "pnl_usd": round(total_pnl, 4),
        "pnl_floor": -GATE["max_pnl_loss_usd"],
        "pnl_ok": total_pnl > -GATE["max_pnl_loss_usd"],

        "errors": errors,
        "errors_max": GATE["max_execution_errors"],
        "errors_ok": errors <= GATE["max_execution_errors"],
    }
    gate_status["all_ok"] = all(
        gate_status[k] for k in ("hours_ok", "signals_ok", "pnl_ok", "errors_ok")
    )

    return {
        "generated_at_ms": now_ms,
        "generated_at_iso": datetime.now(timezone.utc).isoformat(),
        "gate": gate_status,
        "signals": {
            "total": sig_totals.get("total") or 0,
            "accepted": accepted_count,
            "first_ts": first_ts,
            "last_ts": sig_totals.get("last_ts"),
            "histogram_6h": hist,
            "recent": recent_signals,
        },
        "trades": {
            "count": trade_totals.get("n") or 0,
            "total_pnl_usd": round(total_pnl, 4),
            "avg_pnl_usd": round(float(trade_totals.get("avg_pnl") or 0.0), 4),
            "avg_edge_bps": round(float(trade_totals.get("avg_edge_bps") or 0.0), 2),
            "volume_usd": round(float(trade_totals.get("volume_usd") or 0.0), 2),
            "pnl_curve": pnl_curve,
            "recent": recent_trades,
        },
        "venues": venue_ticks,
        "safety_events": safety_events,
    }


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>bdag-arb · phase 2 dashboard</title>
{refresh_meta}
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --bg: #0b0d10; --fg: #e6e6e6; --muted: #8a94a0;
    --card: #151a20; --border: #222a33;
    --ok: #4ade80; --warn: #fbbf24; --bad: #f87171; --accent: #60a5fa;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; font:14px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
         background:var(--bg); color:var(--fg); }}
  header {{ padding:14px 20px; border-bottom:1px solid var(--border);
           display:flex; justify-content:space-between; align-items:center; }}
  header h1 {{ margin:0; font-size:18px; font-weight:600; }}
  header .ts {{ color:var(--muted); font-size:12px; }}
  .grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:14px; padding:14px 20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:8px;
          padding:14px; }}
  .card h3 {{ margin:0 0 8px 0; font-size:11px; font-weight:600; letter-spacing:0.08em;
             color:var(--muted); text-transform:uppercase; }}
  .big {{ font-size:26px; font-weight:600; }}
  .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .ok  {{ color:var(--ok); }}
  .bad {{ color:var(--bad); }}
  .warn {{ color:var(--warn); }}
  .row {{ padding:0 20px 20px; }}
  .row h2 {{ font-size:13px; font-weight:600; letter-spacing:0.05em; color:var(--muted);
            text-transform:uppercase; margin:18px 0 8px; }}
  .chart-wrap {{ background:var(--card); border:1px solid var(--border);
                border-radius:8px; padding:12px; height:260px; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card);
          border:1px solid var(--border); border-radius:8px; overflow:hidden; }}
  th,td {{ padding:8px 10px; text-align:left; border-bottom:1px solid var(--border);
          font-size:12px; font-variant-numeric: tabular-nums; }}
  th {{ background:#0f1419; color:var(--muted); font-weight:600;
       text-transform:uppercase; letter-spacing:0.05em; font-size:10px; }}
  tr:last-child td {{ border-bottom:none; }}
  .pill {{ display:inline-block; padding:2px 8px; border-radius:4px; font-size:11px;
          font-weight:600; }}
  .pill.ok {{ background:rgba(74,222,128,0.15); color:var(--ok); }}
  .pill.bad {{ background:rgba(248,113,113,0.15); color:var(--bad); }}
  .pill.warn {{ background:rgba(251,191,36,0.15); color:var(--warn); }}
  .mono {{ font-family: ui-monospace, Menlo, Monaco, monospace; }}
  .scroll {{ max-height:360px; overflow-y:auto; }}
</style>
</head>
<body>
<header>
  <h1>bdag-arb · phase 2 paper gate</h1>
  <div class="ts">generated <span id="genTs"></span></div>
</header>

<div class="grid">
  <div class="card">
    <h3>Gate status</h3>
    <div class="big" id="gateBig"></div>
    <div class="sub" id="gateSub"></div>
  </div>
  <div class="card">
    <h3>Runtime</h3>
    <div class="big" id="hoursBig"></div>
    <div class="sub" id="hoursSub"></div>
  </div>
  <div class="card">
    <h3>Paper P&amp;L</h3>
    <div class="big" id="pnlBig"></div>
    <div class="sub" id="pnlSub"></div>
  </div>
  <div class="card">
    <h3>Signals accepted</h3>
    <div class="big" id="sigBig"></div>
    <div class="sub" id="sigSub"></div>
  </div>
</div>

<div class="row">
  <h2>Cumulative P&amp;L</h2>
  <div class="chart-wrap"><canvas id="pnlChart"></canvas></div>
</div>

<div class="row">
  <h2>Signal rate (10-minute buckets, last 6h)</h2>
  <div class="chart-wrap"><canvas id="sigChart"></canvas></div>
</div>

<div class="row">
  <h2>Venues (last hour)</h2>
  <table id="venueTable">
    <thead><tr><th>venue</th><th>ticks/hr</th><th>avg spread bps</th><th>last tick</th></tr></thead>
    <tbody></tbody>
  </table>
</div>

<div class="row">
  <h2>Recent paper trades</h2>
  <div class="scroll">
    <table id="tradeTable">
      <thead><tr>
        <th>time</th><th>buy</th><th>sell</th><th>size $</th>
        <th>edge bps</th><th>pnl $</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </div>
</div>

<div class="row">
  <h2>Recent signals</h2>
  <div class="scroll">
    <table id="signalTable">
      <thead><tr>
        <th>time</th><th>buy</th><th>sell</th><th>gross</th>
        <th>fees</th><th>slip</th><th>net</th><th>exp pnl</th><th>status</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </div>
</div>

<div class="row">
  <h2>Safety events</h2>
  <div class="scroll">
    <table id="safetyTable">
      <thead><tr><th>time</th><th>event</th><th>details</th></tr></thead>
      <tbody></tbody>
    </table>
  </div>
</div>

<script>
const DATA = {data_json};

function fmtTime(ms) {{
  if (!ms) return "-";
  const d = new Date(ms);
  return d.toLocaleString();
}}
function fmtHMS(ms) {{
  if (!ms) return "-";
  const d = new Date(ms);
  return d.toLocaleTimeString();
}}
function pill(ok) {{ return `<span class="pill ${{ok?'ok':'bad'}}">${{ok?'PASS':'FAIL'}}</span>`; }}

// --- header cards ---
const g = DATA.gate;
document.getElementById("genTs").textContent = fmtTime(DATA.generated_at_ms);
document.getElementById("gateBig").innerHTML = g.all_ok
  ? '<span class="ok">UNLOCKED</span>'
  : '<span class="warn">BAKING</span>';
document.getElementById("gateSub").innerHTML =
  `${{pill(g.hours_ok)}} hours · ${{pill(g.signals_ok)}} signals · ` +
  `${{pill(g.pnl_ok)}} pnl · ${{pill(g.errors_ok)}} errors`;

document.getElementById("hoursBig").textContent = g.hours_running.toFixed(2) + " h";
document.getElementById("hoursSub").textContent =
  `target ${{g.hours_target}}h · ${{(g.hours_target - g.hours_running).toFixed(2)}}h remaining`;

const pnlCls = g.pnl_ok ? (g.pnl_usd >= 0 ? "ok" : "warn") : "bad";
document.getElementById("pnlBig").innerHTML =
  `<span class="${{pnlCls}}">$${{g.pnl_usd.toFixed(2)}}</span>`;
document.getElementById("pnlSub").textContent =
  `floor $${{g.pnl_floor}} · ${{DATA.trades.count}} fills · avg $${{DATA.trades.avg_pnl_usd.toFixed(3)}}`;

document.getElementById("sigBig").textContent = g.signals_accepted;
document.getElementById("sigSub").textContent =
  `target ${{g.signals_target}} · ${{DATA.signals.total}} total detected · ${{g.errors}} errors`;

// --- cumulative pnl chart ---
const pnl = DATA.trades.pnl_curve || [];
new Chart(document.getElementById("pnlChart"), {{
  type: "line",
  data: {{
    labels: pnl.map(p => fmtHMS(p.ts_ms)),
    datasets: [{{
      label: "cum pnl $",
      data: pnl.map(p => p.cum_pnl),
      borderColor: "#60a5fa",
      backgroundColor: "rgba(96,165,250,0.1)",
      fill: true, tension: 0.2, pointRadius: 0, borderWidth: 2,
    }}],
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ ticks: {{ color: "#8a94a0", maxTicksLimit: 10 }}, grid: {{ color: "#222a33" }} }},
      y: {{ ticks: {{ color: "#8a94a0" }}, grid: {{ color: "#222a33" }} }},
    }},
    plugins: {{ legend: {{ labels: {{ color: "#e6e6e6" }} }} }},
  }},
}});

// --- signal histogram ---
const hist = DATA.signals.histogram_6h || [];
new Chart(document.getElementById("sigChart"), {{
  type: "bar",
  data: {{
    labels: hist.map(h => fmtHMS(h.bucket_ms)),
    datasets: [
      {{ label: "accepted", data: hist.map(h => h.n_accepted),
        backgroundColor: "#4ade80" }},
      {{ label: "rejected", data: hist.map(h => h.n - h.n_accepted),
        backgroundColor: "#f87171" }},
    ],
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ stacked: true, ticks: {{ color: "#8a94a0", maxTicksLimit: 12 }}, grid: {{ color: "#222a33" }} }},
      y: {{ stacked: true, ticks: {{ color: "#8a94a0" }}, grid: {{ color: "#222a33" }} }},
    }},
    plugins: {{ legend: {{ labels: {{ color: "#e6e6e6" }} }} }},
  }},
}});

// --- tables ---
function fillTable(id, rows, mapper) {{
  const tb = document.querySelector(`#${{id}} tbody`);
  tb.innerHTML = rows.map(mapper).join("") || `<tr><td colspan="9" style="color:#8a94a0">(none)</td></tr>`;
}}

fillTable("venueTable", DATA.venues, v => `
  <tr>
    <td class="mono">${{v.venue}}</td>
    <td>${{v.n}}</td>
    <td>${{(v.avg_spread_bps||0).toFixed(1)}}</td>
    <td>${{fmtHMS(v.last_ms)}}</td>
  </tr>`);

fillTable("tradeTable", DATA.trades.recent, t => {{
  const cls = t.realized_pnl_usd >= 0 ? "ok" : "bad";
  return `
  <tr>
    <td>${{fmtHMS(t.ts_ms)}}</td>
    <td class="mono">${{t.buy_venue}} @ ${{t.buy_price.toFixed(6)}}</td>
    <td class="mono">${{t.sell_venue}} @ ${{t.sell_price.toFixed(6)}}</td>
    <td>${{t.size_usd.toFixed(2)}}</td>
    <td>${{t.realized_edge_bps.toFixed(1)}}</td>
    <td class="${{cls}}">${{t.realized_pnl_usd.toFixed(4)}}</td>
  </tr>`;
}});

fillTable("signalTable", DATA.signals.recent, s => {{
  const status = s.accepted
    ? `<span class="pill ok">ACCEPT</span>`
    : `<span class="pill warn">${{s.rejected_reason || 'reject'}}</span>`;
  return `
  <tr>
    <td>${{fmtHMS(s.ts_ms)}}</td>
    <td class="mono">${{s.buy_venue}}</td>
    <td class="mono">${{s.sell_venue}}</td>
    <td>${{s.gross_edge_bps.toFixed(1)}}</td>
    <td>${{s.fees_bps.toFixed(1)}}</td>
    <td>${{s.slippage_bps.toFixed(1)}}</td>
    <td>${{s.net_edge_bps.toFixed(1)}}</td>
    <td>${{s.expected_pnl_usd.toFixed(3)}}</td>
    <td>${{status}}</td>
  </tr>`;
}});

fillTable("safetyTable", DATA.safety_events, e => `
  <tr>
    <td>${{fmtTime(e.ts_ms)}}</td>
    <td class="mono bad">${{e.event_type}}</td>
    <td class="mono">${{e.details || ''}}</td>
  </tr>`);
</script>
</body>
</html>
"""


def render(data: dict, refresh_seconds: int | None) -> str:
    refresh_meta = (
        f'<meta http-equiv="refresh" content="{refresh_seconds}">'
        if refresh_seconds else ""
    )
    return HTML_TEMPLATE.format(
        refresh_meta=refresh_meta,
        data_json=json.dumps(data, default=str),
    )


def write_once(db_path: str, out_path: str, refresh_seconds: int | None) -> dict:
    conn, tmpdir = open_ro(db_path)
    try:
        data = gather(conn)
    finally:
        conn.close()
        shutil.rmtree(tmpdir, ignore_errors=True)
    html = render(data, refresh_seconds)
    Path(out_path).write_text(html, encoding="utf-8")
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description="bdag-arb phase 2 dashboard")
    ap.add_argument("--db", default="data/bdag_arb.db", help="path to sqlite db")
    ap.add_argument("--out", default="dashboard.html", help="output html file")
    ap.add_argument("--watch", type=int, default=0,
                    help="seconds between regenerations (0 = one-shot)")
    args = ap.parse_args()

    refresh_seconds = args.watch if args.watch > 0 else None

    try:
        data = write_once(args.db, args.out, refresh_seconds)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    g = data["gate"]
    print(f"wrote {args.out}  "
          f"gate={'UNLOCKED' if g['all_ok'] else 'baking'}  "
          f"hours={g['hours_running']:.2f}/{g['hours_target']}  "
          f"signals={g['signals_accepted']}/{g['signals_target']}  "
          f"pnl=${g['pnl_usd']:.2f}  errors={g['errors']}/{g['errors_max']}")

    if args.watch > 0:
        try:
            while True:
                time.sleep(args.watch)
                data = write_once(args.db, args.out, refresh_seconds)
                g = data["gate"]
                print(f"[{datetime.now().strftime('%H:%M:%S')}] "
                      f"hours={g['hours_running']:.2f} "
                      f"signals={g['signals_accepted']} "
                      f"pnl=${g['pnl_usd']:.2f} "
                      f"errors={g['errors']}")
        except KeyboardInterrupt:
            print("\nstopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
