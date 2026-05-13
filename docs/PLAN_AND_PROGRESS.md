# DagTech Trading Bots — Refresh Plan & Progress

**Started:** 2026-05-09  
**Author:** Claude (autonomous mode while Boss is away)  
**Project root:** `C:\Users\Dawie\Documents\BDAG-Project\`  
**GitHub:** `https://github.com/MyIslandDream/dagtech-engine.git` (private)  
**This doc updates as I progress — Boss reads top to bottom for the latest.**

---

## Headline status (latest update wins)

🟢 **Engine triage complete + security commit landed on GitHub.** Operator key redacted from `.env.example` (commits c873b78, 2b930bd) on `main`.  
🟢 **Docker build verified clean.** `dagtech-engine:smoke-test` 485 MB, builds end-to-end after the 17-day freeze. No code rot.  
🟢 **StrategyVault confirmed live on BlockDAG testnet.** UUPS proxy at `0xe3ea19cC83138B15448E5074AdA5da98A5622dFa`, epoch 3, with a small test deposit. Settlement loop is healthy.  
🟢 **Day-3 cutover runbook + Bots-2/3 paper-window plan written.** See `LIVE_CUTOVER_PREP.md` and `PAPER_WINDOWS.md`.  
🟢 **Watchdog scheduled tasks fixed.** `bdag-arb-24h-keepalive` retired (24h run already complete). `bdag-engine-health` repointed to engine-prod, daily 9am, no auto-launch.  
🔴 **AWS deploy still blocked** on `aws configure` — Boss action.  
🔴 **Operator key still needs rotation** — the historical commit retains it.  
⚪ **Live cutover** stays advisor-mode (Boss clicks send on real-money actions).

---

## What I confirmed exists

**Three trading bots, one codebase**, at `C:\Users\Dawie\Documents\BDAG-Project\engine-prod\src\bdag_arb\trading\`:

| # | Bot | Strategy | Paper history |
|---|-----|----------|---------------|
| 1 | `arb_engine.py` | Cross-exchange arb (BDAG/USDT, bitmart↔coinstore) | ✅ +$682.71 / 207 fills over 24h, ended 2026-04-22 |
| 2 | `copy_trade_engine.py` | Mirrors top-50 BingX leaderboard traders, polls every 5s | ❌ Zero |
| 3 | `auto_trade_engine.py` | RSI(14)+EMA(9/21)+vol-spike, top-10 cryptos, 5m candles | ❌ Zero |

All three boot from one orchestrator at `src/bdag_arb/trading/orchestrator.py`. The supervisor (`runtime/supervisor.py`) runs both the trading orchestrator and the Settlement API (port 8080) under a watchdog with exponential-backoff restart, gated by a `KILLSWITCH` file.

**Marketplace dapp** at `BDAG-Project\dag-evolution-platform\` — NestJS storefront where customers buy bot tiers (Core $101 / Kernel / Engine / Mainframe $12,625). The `bdag_arb/evolution/` subpackage is the multi-tenant attribution wrapper.

**Two AWS regions in play:**
- `us-east-1` — `dagtech-engine` ECS service (the trading engine + Settlement API), per `scripts/deploy-aws.sh`
- `af-south-1` — `dagtech-dapp` ECS service (the marketplace storefront), per the developer handoff doc

---

## Day-by-day plan (Boss's 4-step request, hardened)

### Step 1 — Locate history & state ✅
- Read prior cowork sessions, scheduled tasks, runtime tree.
- Discovery report saved to memory (`memory/dagtech_bots_state_2026-05-09.md`).

### Step 2 — Engine triage 🟢 (in progress)
- KILLSWITCH at `runtime\KILLSWITCH` is empty (just a marker), set by the keepalive watchdog 2026-04-22.
- Watchdog scheduled tasks (`bdag-engine-health`, `bdag-arb-24h-keepalive`) reference a stale Linux-sandbox path that doesn't exist anymore — will be repointed.
- Engine-prod orchestrator gracefully goes idle if no exchange API keys are present.
- Two AWS deploys in different regions; deploy script targets the engine in us-east-1.

### Step 3 — Refresh & re-launch paper trading 🟡 (queued)
- Bot 1 (arb): re-run paper for 24-72h to confirm strategy still works post-refresh.
- Bots 2 & 3: each get their own 7-14 day paper window. Zero history = no live capital.

### Step 4 — Day-3 live cutover 🔵 (advisor mode confirmed)
- Bot 1 only on Day 3 — the only one with paper-validated edge.
- I prepare every step (live config, swap quotes, signed-but-unsubmitted txns, monitoring); **Boss clicks send on every real-money action**.
- 1M BDAG move and any USDT swap stays in Boss's hands.

---

## Open items requiring Boss

These are blocking work I can't progress without you:

| # | What | Why | What I need |
|---|------|-----|-------------|
| B1 | **Rotate operator private key** | The key in `.env.example` is in commit `e152efc` on the public-cached GitHub repo. Anyone with read access to the repo has it. | Boss generates a new operator wallet, funds it, updates the on-chain vault to recognize it, gives me the new pubkey for `.env`. The old key stays burned. |
| B2 | **AWS CLI credentials** | `aws sts get-caller-identity` returns "NoCredentials". Cannot push to ECR or update ECS without IAM keys. | Boss runs `aws configure` with IAM access key/secret for account 525934673282 (af-south-1 + us-east-1). |
| B3 | **Exchange API keys** | Even paper mode needs auth on most CCXT venues. The orchestrator goes idle without them. | Boss provides Bitmart + Coinstore (minimum) read+trade keys for `.env`, OR confirms paper-only-readonly is acceptable. |
| B4 | **Browser pick for any Chrome work** | Two browsers connected ("THIS ONE!" and "monster"). Tooling requires explicit user pick before browser actions. | Boss picks one when he's back; until then I avoid browser-driven work. |

I'll add to this list as I find more, and will dispatch a Windows toast for anything urgent.

---

## What I'm doing autonomously right now (no Boss action needed)

- [x] Memory updated with project state, GitHub account, and "autonomous when away" feedback.
- [x] Engine triage report (no infrastructure broken; engine will boot when given keys).
- [ ] Sanitize `.env.example` — replace the real operator key with a placeholder.
- [ ] Add `runtime/*-killswitch-noop.md` to `.gitignore` to stop tracking watchdog noop reports.
- [ ] Test that the Docker image still builds locally (smoke check).
- [ ] Commit & push the sanitization to GitHub via cached PowerShell git creds. Fall back to Chrome only if needed.
- [ ] Update the two stale scheduled tasks (`bdag-engine-health`, `bdag-arb-24h-keepalive`) to point at the real runtime path and shift their behavior from "noop polling" to "verify engine container health + restart if needed".
- [ ] Audit the dag-evolution-platform dapp source.
- [ ] Build a Day-3 live-cutover prep package (checklist + scripted steps Boss can dry-run).

---

## Hard policy boundaries (won't change while Boss is away)

- I will **not** initiate real trades, send transactions, or move funds. Any real-money step waits for Boss in advisor mode.
- I will **not** push secrets to GitHub. If I find more, I'll redact and dispatch.
- I will **not** "go live" autonomously even if the engine is technically ready — the live gate is a Boss decision.

---

## Append-only progress log

(Most recent at top)

### 2026-05-13 — Bots LIVE in paper mode

`Arb engine starting. Exchanges: ['bitmart', 'ascendex', 'lbank']. Dry run: True`
`[paper] synthetic capital injected — $12500.00 USDT + 10000000 BDAG split across 3 venues`
`Starting capital: $12500.00 USDT, 10000000.0000 BDAG`
`Boot complete. 1/3 engines active. Starting...`

Engine running locally via `docker compose` from `engine-prod\`. `dagtech-engine` + `dagtech-divergence` containers Healthy. Settlement API serving on `http://localhost:8080/api/v1/health`. WAL growing — sqlite is recording ticks. Copy + Auto explicitly disabled per Boss's instruction to keep unproven engines parked.

**Two code patches pushed to `MyIslandDream/dagtech-engine` main:**

- `901de2c` — orchestrator injects keyless venue configs in DRY_RUN when no API keys present. CCXT public endpoints don't need auth.
- `0d66b14` — arb_engine rebuilds balances list with synthetic capital from `PAPER_USDT_TOTAL` / `PAPER_BDAG_TOTAL` env vars when the pool returns empty in dry_run.

This means anyone with the repo can clone, `docker compose up`, and have a paper-trading engine alive in a minute. No API keys required for paper.

**Real keys still recommended** because: (a) eventually we want real balance reporting in dry_run for accurate sizing, (b) Day-3 live cutover obviously needs them. But they're no longer a blocker for "wake the bots up".

### 2026-05-13 — Boot attempt #1

Boss said "wake up the damn bots". Started the boot sequence:

- KILLSWITCH at `engine-prod\runtime\KILLSWITCH` removed.
- Confirmed all venues in `config\venues.yaml` are `execute: false` (paper safety still on).
- Created a minimal `.env` (1078 bytes, ASCII) with `DRY_RUN=true`, `PAPER_MODE=true`, copy + auto engines disabled for first boot (their paper windows come later), settlement disabled (vault address + operator key both blank because the key is still compromised). No real exchange API keys.
- **Blocker:** Docker Desktop service `com.docker.service` is Stopped and my PowerShell session lacks admin to start it. Backend processes (`com.docker.backend`) launch but the Linux engine pipe (`//./pipe/dockerDesktopLinuxEngine`) never comes up. Need Boss to right-click the Docker tray icon → Start, or open Docker Desktop from the Start menu and approve the UAC prompt.
- Notification dispatched. Resuming boot the moment the engine is up. Once Docker is alive: `docker compose up -d` from `engine-prod\`, then tail logs to verify supervisor + Settlement API are running and the orchestrator reports "Trading engine idle — waiting for exchange API keys" (which is the expected state without keys in `.env`).
- **Code-level finding:** The engine-prod orchestrator's `_load_exchange_configs` requires BOTH `api_key` AND `secret` to be set for any venue to be activated (`if api_key and secret`). Without keys, the engine boots but goes idle — no ticker fetches, no signals, no trades. To actually paper-trade with real BDAG/USDT prices we either need (a) read-only exchange keys from Boss for Bitmart + Coinstore, or (b) a code patch to enable keyless public-CCXT ticker fetching in dry-run mode. Easier path is (a).

### 2026-05-09 — Wrap-up of autonomous session

- Docker smoke build PASSED — `dagtech-engine:smoke-test` 485 MB, clean. Engine is deployable as soon as Boss configures AWS.
- `PAPER_WINDOWS.md` written for Bots 2 & 3 — 14-day paper windows each, with day-by-day gates and capital ramps.
- All 10 tasks closed out: 1, 2, 4, 5, 6, 8, 10 completed; 3 blocked (AWS creds), 7 held pending Boss approval to restart, 9 surface-only (marketplace dapp not a Day-3 dependency).
- Workspace folder now contains: `DagTech_Developer_Handoff.docx` (Boss's original), `PLAN_AND_PROGRESS.md` (this), `LIVE_CUTOVER_PREP.md` (Day-3 runbook), `PAPER_WINDOWS.md` (Bots 2/3 plan).
- Two Windows toasts dispatched today: (1) operator-key + AWS-creds at start, (2) wrap-up summary at end.

### 2026-05-09 — Initial autonomous push while Boss away

- Discovered + audited the project tree. 3 bots in `engine-prod\` (arb, copy, auto). Marketplace dapp in `dag-evolution-platform\`. Vault contracts in `dapp\contracts\src\`.
- **Pushed to `MyIslandDream/dagtech-engine`**: commits c873b78 (security: redact `OPERATOR_PRIVATE_KEY` from `.env.example`) and 2b930bd (gitignore watchdog cruft).
- **CONFIRMED LIVE on BlockDAG testnet (chain 1043):** `StrategyVault` at `0xe3ea19cC83138B15448E5074AdA5da98A5622dFa` is a UUPS proxy at epoch 3, totalSupply ≈ 5e9 raw shares (small test deposit). Settlement loop is functional — Boss already used it.
- **Updated scheduled tasks:** `bdag-arb-24h-keepalive` disabled (24h run completed 2026-04-22). `bdag-engine-health` repointed to engine-prod path, switched to daily 9am, prompt rewritten to be a no-auto-launch project monitor.
- **Wrote `LIVE_CUTOVER_PREP.md`** — your Day-3 runbook. Pre-flight gate, capital plan, flip steps, kill switches, rollback. Read it at the bottom of the workspace folder.
- **Blockers logged** for when you return: B1 (rotate operator key — old key is in commit history), B2 (`aws configure` on this Windows machine — currently NoCredentials), B3 (Bitmart + Coinstore API keys for `.env`), B4 (pick a Chrome browser if I need browser actions).
- **Notification dispatched** at the top of the work for the operator-key + AWS items.
- **Tasks status:** 1, 2, 4 complete. 6 in progress (engine-prod pushed; full repo audit pending). 3, 5, 7, 8, 9, 10 pending.


2026-05-10 09:00 — KILLSWITCH still set. Git in sync with origin/main (0 behind), 1 local mod (FINAL_24H_REPORT.md). No dagtech Docker container running. AWS creds still NoCredentials. arb.db 0 bytes — no paper trades. State unchanged vs 2026-05-09.

2026-05-11 09:00 — KILLSWITCH still set. Git in sync with origin/main (0 behind), same 1 local mod (FINAL_24H_REPORT.md). No dagtech Docker container. AWS creds still NoCredentials. arb.db 0 bytes — no paper trades. State unchanged vs 2026-05-10.

2026-05-12 09:00 — KILLSWITCH still set. Git in sync with origin/main (0 ahead, 0 behind), same 1 local mod (FINAL_24H_REPORT.md). No dagtech Docker container. AWS creds still NoCredentials. arb.db 0 bytes — no paper trades. State unchanged vs 2026-05-11.
2026-05-13 09:00 — KILLSWITCH still set. Git in sync with origin/main (0 ahead, 0 behind), same 1 local mod (FINAL_24H_REPORT.md). No dagtech Docker container. AWS creds still NoCredentials. arb.db 0 bytes — no paper trades. State unchanged vs 2026-05-12.