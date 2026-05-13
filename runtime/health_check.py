"""Health check — runs from persistent location. Safe across sandbox wipes."""
import sqlite3, subprocess, json, os
from collections import defaultdict

RUNTIME = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(RUNTIME, "data", "bdag_arb.db")

def procs():
    out = subprocess.check_output(["ps", "-ef"], text=True)
    counts = defaultdict(int)
    for line in out.splitlines():
        if "supervisor.py" in line and "grep" not in line:
            counts["supervisor.py"] += 1
        if "phase2" in line and "grep" not in line:
            counts["phase2"] += 1
        if "divergence_logger" in line and "grep" not in line:
            counts["divergence_logger"] += 1
    return dict(counts)

def db_stats():
    if not os.path.exists(DB):
        print("no db yet"); return
    conn = sqlite3.connect(DB)
    c = conn.cursor()
    try:
        c.execute("SELECT COUNT(*), MIN(ts_received_ms), MAX(ts_received_ms) FROM ticks")
        n, mn, mx = c.fetchone()
        span = (mx - mn) / 60000 if mn and mx else 0
        rate = n / (span * 60) if span > 0 else 0
        print(f"ticks: {n}  span={span:.1f}min  rate={rate:.2f}/s")
    except Exception as e:
        print(f"ticks: error {e}")
    try:
        c.execute("SELECT COUNT(*), SUM(realized_pnl_usd) FROM paper_trades")
        nt, pnl = c.fetchone()
        pnl = pnl or 0
        print(f"paper: {nt} trades  pnl=${pnl:.4f}")
        c.execute("""SELECT buy_venue||'->'||sell_venue,COUNT(*),SUM(realized_pnl_usd),AVG(realized_edge_bps)
                     FROM paper_trades GROUP BY 1 ORDER BY 3 DESC""")
        for pair, n, p, a in c.fetchall():
            print(f"  {pair:25s} n={n:4d}  pnl=${p:.4f}  avg={a:.1f}bp")
    except Exception as e:
        print(f"paper: error {e}")
    conn.close()

def divergence_stats():
    path = f"{RUNTIME}/divergence.jsonl"
    if not os.path.exists(path):
        print("divergence: no data"); return
    rows = []
    with open(path) as f:
        for line in f:
            try: rows.append(json.loads(line))
            except: pass
    if rows:
        last = rows[-1]
        print(f"divergence samples: {len(rows)}  us_premium={last.get('us_premium_bp','?')} com_premium={last.get('com_premium_bp','?')}")

print(f"procs: {procs()}")
db_stats()
divergence_stats()
