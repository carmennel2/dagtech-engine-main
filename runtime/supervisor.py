"""Supervisor — runs the Settlement API + Trading Orchestrator side by side.

Two processes:
  1. Settlement API  (on :8080)  — serves Carmen integration endpoints
  2. Trading Engine  (asyncio orchestrator) — arb engine + settlement worker

Both are restarted with exponential backoff on crash.
KILLSWITCH file stops all respawning.
Output goes to stdout/stderr so CloudWatch can capture it.
"""
import subprocess, time, sys, os, signal, threading

RUNTIME = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(RUNTIME)
MAX_BACKOFF = 300

# API uses its own __main__ entrypoint (factory pattern, not module-level app)
API_CMD = [
    sys.executable, "-m", "bdag_arb.evolution.api_server",
    "--db", "/app/data/bdag_arb.db",
    "--host", "0.0.0.0",
    "--port", "8080",
]
TRADING_CMD = [sys.executable, "-m", "bdag_arb.trading.orchestrator"]


def _ensure_deps():
    """Self-heal: install required packages if the sandbox has been recycled."""
    try:
        import ccxt, aiohttp, yaml, web3  # noqa: F401
    except ImportError:
        print("[supervisor] deps missing — installing", flush=True)
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--break-system-packages", "-q",
             "ccxt", "aiohttp", "pyyaml", "web3"],
            check=False,
        )


def _base_env():
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{ROOT}/src"
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("DATABASE_URL", f"sqlite:///app/data/bdag_arb.db")
    env.setdefault("LOG_DIR", "/app/logs")
    env.setdefault("DAGTECH_HOST", "0.0.0.0")
    env.setdefault("DAGTECH_PORT", "8080")
    env.setdefault("DAGTECH_DB_PATH", "/app/data/bdag_arb.db")
    env.setdefault("DRY_RUN", "true")  # safe default: paper trading
    return env


def _watchdog(name, cmd, env):
    """Run a subprocess in a restart loop with exponential backoff.
    Output goes to stdout/stderr for CloudWatch visibility."""
    backoff = 5
    while True:
        if os.path.exists(f"{RUNTIME}/KILLSWITCH"):
            print(f"[supervisor:{name}] KILLSWITCH — not starting", flush=True)
            return

        print(f"[supervisor:{name}] starting (backoff={backoff}s)", flush=True)
        proc = subprocess.Popen(
            cmd, cwd=ROOT, env=env,
            stdout=sys.stdout, stderr=sys.stderr,
        )
        proc.wait()
        code = proc.returncode

        print(f"[supervisor:{name}] exited code={code}", flush=True)

        if os.path.exists(f"{RUNTIME}/KILLSWITCH"):
            print(f"[supervisor:{name}] KILLSWITCH — not respawning", flush=True)
            return

        time.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF)


def run():
    _ensure_deps()
    os.makedirs("/app/data", exist_ok=True)
    os.makedirs("/app/logs", exist_ok=True)

    env = _base_env()

    # Start both processes in threads
    api_thread = threading.Thread(
        target=_watchdog,
        args=("api", API_CMD, env),
        daemon=True,
    )
    trading_thread = threading.Thread(
        target=_watchdog,
        args=("trading", TRADING_CMD, env),
        daemon=True,
    )

    api_thread.start()
    trading_thread.start()

    print("[supervisor] both processes started", flush=True)

    # Wait for SIGTERM/SIGINT
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    stop.wait()
    print("[supervisor] shutting down", flush=True)

    # Create killswitch to prevent respawns
    open(f"{RUNTIME}/KILLSWITCH", "w").close()


if __name__ == "__main__":
    run()
